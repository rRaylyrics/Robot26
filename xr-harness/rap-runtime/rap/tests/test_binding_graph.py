"""Resolved dependency/resource identities must participate in admission pins."""
import asyncio

import grpc
import pytest

from rap.tests.support.mock import MockAdapter
from rap.contracts import declare
from rap.io import CapabilityIO
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.verification import assess
from rap.tests.test_runtime import running
from rap.tests.test_verification import NOW, SUITE, evidence


def adapter(*, resource_id='bus-A', authority='arbiter-A', leaf_revision='v1'):
    backend = MockAdapter()
    backend.resources = [pb.ControlResource(key='motor-bus',
        identity=pb.Identity(scope='robot-serial', local_id=resource_id),
        authority=authority, sharing='exclusive')]
    command, state = backend.capabilities[:2]
    command.resources[:] = ['motor-bus']
    command.dependencies.add(target=pb.TargetRef(instance_id='axis1', capability='state'),
                             reason='Native measured feedback')
    state.dependencies.add(target=pb.TargetRef(instance_id='axis2', capability='state'),
                           reason='Test-only transitive source')
    for cap in backend.capabilities:
        cap.binding.CopyFrom(pb.BindingIdentity(implementation='test.FixedProvider', revision='v1'))
    backend.capabilities[3].binding.revision = leaf_revision
    command.definition.profile = 'rap://example/action/resolved-axis/v1'
    backend.contracts = [declare(command, suite=SUITE)]
    return backend


def resolve(backend):
    return CapabilityIO(Runtime(backend.capabilities, backend, backend, devices=backend.devices))


@pytest.mark.parametrize('change', [dict(resource_id='bus-B'), dict(authority='arbiter-B'),
                                  dict(leaf_revision='v2')])
def test_graph_change_invalidates_parent_pin_and_evidence_without_changing_contract(change):
    before, after = resolve(adapter()), resolve(adapter(**change))
    old = before.capabilities['axis1.set_position']
    new = after.capabilities['axis1.set_position']
    assert old.contract == new.contract
    assert old.binding.implementation == new.binding.implementation
    assert old.binding.revision == new.binding.revision
    old.evidence.append(evidence(old))
    body = before.public_model.catalogue.contracts[old.contract.uri]
    assert assess(old, body, now=NOW).status == 'current'
    new.evidence.extend(old.evidence)
    assert new.binding_digest != old.binding_digest
    assert assess(new, body, now=NOW).status == 'invalidated'
    # Unrelated capabilities do not inherit another branch's changes.
    assert before.capabilities['camera.rgb'].binding_digest == after.capabilities['camera.rgb'].binding_digest


def test_resolution_is_transitive_and_registration_order_independent():
    backend = adapter()
    first = resolve(backend)
    backend.capabilities.reverse()
    second = resolve(backend)
    assert {k:c.binding_digest for k,c in first.capabilities.items()} == {
        k:c.binding_digest for k,c in second.capabilities.items()}
    command = first.capabilities['axis1.set_position']
    state = first.capabilities['axis1.state']
    edge, = command.binding.dependencies
    assert edge.identity == state.identity and edge.contract == state.contract
    assert edge.binding_digest == state.binding_digest
    leaf, = state.binding.dependencies
    assert leaf.binding_digest == first.capabilities['axis2.state'].binding_digest
    resource, = command.binding.resources
    assert resource == first.public_model.resources['motor-bus']


@pytest.mark.parametrize('requirement', ['identity', 'contract'])
def test_explicit_dependency_requirement_rejected_before_backend_use(requirement):
    backend = adapter()
    expected = resolve(backend).capabilities['axis1.state']
    dependency = backend.capabilities[0].dependencies[0]
    dependency.expected_identity.CopyFrom(expected.identity)
    dependency.expected_contract.CopyFrom(expected.contract)
    resolve(backend)  # Exact requirements are accepted.
    if requirement == 'identity':
        dependency.expected_identity.scope = 'another-device'
    else:
        dependency.expected_contract.digest = 'sha256:' + '0' * 64
    with pytest.raises(ValueError, match='dependency .*mismatch'):
        resolve(backend)
    assert backend.executions == backend.stops == 0


def test_adapter_supplied_resolution_cannot_hide_real_resource_or_dependency():
    backend = adapter()
    original = resolve(backend).capabilities['axis1.set_position']
    backend.capabilities[0].binding.CopyFrom(original.binding)
    backend.capabilities[0].binding.dependencies[0].binding_digest = 'forged'
    backend.capabilities[0].binding.resources[0].authority = 'forged'
    current = resolve(backend).capabilities['axis1.set_position']
    assert current.binding == original.binding
    assert current.binding_digest == original.binding_digest


def test_resource_identity_change_rejects_old_write_pin_over_grpc_before_accepted():
    async def scenario():
        old = resolve(adapter()).capabilities['axis1.set_position']
        backend = adapter(resource_id='replacement-bus')
        async with running(backend) as (_, _, client):
            desc = await client.describe()
            public = next(c for c in desc.capabilities if c.instance_id=='axis1'
                          and c.capability=='set_position')
            assert public.binding.resources[0].identity.local_id == 'replacement-bus'
            request = pb.WriteInput(request_id='stale-resource', sequence=1,
                targets=[pb.WriteTarget(instance_id='axis1', capability='set_position',
                    expected_binding_digest=old.binding_digest, values={'position': .1})])
            with pytest.raises(grpc.aio.AioRpcError) as error:
                async for event in client.write(iter([request])):
                    assert event.type == 'failed' and event.operation.status == 'failed'
            assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert backend.executions == 0
    asyncio.run(scenario())
