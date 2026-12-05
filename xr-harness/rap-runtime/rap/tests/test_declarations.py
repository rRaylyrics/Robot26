from rap.tests.support.client_helpers import collect_write
"""Device-owned metadata, pre-effect rejection and v3 gRPC workflows."""
import asyncio
from copy import deepcopy

import grpc
import pytest

from rap.tests.support.mock import MockAdapter
from rap.declarations import binding_digest
from rap.model import RapError
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.tests.test_runtime import action, running


def dependency(device, capability="state"):
    return pb.CapabilityDependency(target=pb.TargetRef(instance_id=device, capability=capability),
                                   reason="Measured feedback required for this implementation")


def registered(adapter):
    return Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices)


@pytest.mark.parametrize("case,match", [
    ("missing", "unknown dependency"), ("empty_target", "unknown dependency"),
    ("reason", "reason is required"), ("duplicate", "duplicate dependency"),
    ("self", "cycle"), ("cycle", "cycle"),
    ("resource", "unknown resource"), ("resource_duplicate", "duplicate resource"),
    ("read_resource", "read capabilities"),
])
def test_bad_declarations_rejected_at_registration(case, match):
    adapter = MockAdapter()
    command, state = adapter.capabilities[:2]
    if case == "missing":
        command.dependencies.append(dependency("unknown"))
    elif case == "empty_target":
        command.dependencies.add(reason="missing identity")
    elif case == "reason":
        command.dependencies.add(target=pb.TargetRef(instance_id="axis1", capability="state"))
    elif case == "duplicate":
        command.dependencies.extend([dependency("axis1"), dependency("axis1")])
    elif case == "self":
        command.dependencies.append(dependency("axis1", "set_position"))
    elif case == "cycle":
        command.dependencies.append(dependency("axis1"))
        state.dependencies.append(dependency("axis1", "set_position"))
    elif case == "resource":
        command.resources.append("not-a-device")
    elif case == "resource_duplicate":
        command.resources.append("axis1")
    else:
        state.resources.append("axis1")
    with pytest.raises(ValueError, match=match):
        registered(adapter)


def test_contract_fingerprint_is_stable_and_pins_binding_changes():
    adapter = MockAdapter()
    command = adapter.capabilities[0]
    command.dependencies.extend([dependency("axis1"), dependency("axis2")])
    command.resources.append("axis2")
    baseline = binding_digest(command)
    reordered = deepcopy(command)
    reordered.dependencies.reverse()
    reordered.resources.reverse()
    # Struct insertion order is not contract identity.
    schema = {"properties": {"x": {"type": "number"}}, "type": "object"}
    reordered.definition.input.Clear()
    reordered.definition.input.update(schema)
    command.definition.input.Clear()
    command.definition.input.update(dict(reversed(list(schema.items()))))
    assert binding_digest(command) == binding_digest(reordered)
    reordered = deepcopy(adapter.capabilities[0])
    baseline = binding_digest(reordered)
    reordered.verification = "changed-evidence-only"
    reordered.channels.add(endpoint="http://changed-preview-address")
    assert binding_digest(reordered) == baseline
    for edit in (lambda c: c.definition.semantics.update({"unit": "degrees"}),
                 lambda c: c.resources.pop(), lambda c: c.dependencies.pop(),
                 lambda c: setattr(c, "dependencies_complete", True)):
        changed = deepcopy(reordered)
        edit(changed)
        assert binding_digest(changed) != baseline


def test_registration_snapshots_adapter_declarations():
    adapter = MockAdapter()
    runtime = registered(adapter)
    original = runtime.capabilities["axis1.set_position"].binding_digest
    adapter.capabilities[0].definition.semantics.update({"unit": "changed"})
    adapter.capabilities[0].resources.append("camera")
    assert binding_digest(runtime.capabilities["axis1.set_position"]) == original
    assert binding_digest(adapter.capabilities[0]) != original


def test_resource_overlap_rejected_without_backend_validation_and_disjoint_batch_works():
    class Backend(MockAdapter):
        validations = 0

        def validate(self, targets):
            self.validations += 1
            super().validate(targets)

    async def scenario():
        backend = Backend()
        backend.capabilities[0].resources.append("axis2")
        async with running(backend) as (_, backend, client):
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await collect_write(client, action())
            assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            assert "two batch writers" in exc.value.details()
            assert backend.executions == backend.validations == 0
        async with running(Backend()) as (_, backend, client):
            # One batch is validated by the backend exactly once.
            assert (await collect_write(client, action())).status == "succeeded"
            assert backend.executions == backend.validations == 1
    asyncio.run(scenario())


def test_pin_cannot_change_within_stream_or_on_request_id_replay():
    async def scenario():
        async with running() as (runtime, backend, client):
            payload = action()
            for target in payload:
                target["expected_binding_digest"] = runtime.capabilities[
                    target["instance_id"] + "." + target["capability"]].binding_digest
            first = pb.WriteInput(request_id="stream", sequence=1, targets=[
                pb.WriteTarget(instance_id=t["instance_id"], capability=t["capability"],
                    values=t["values"], expected_binding_digest=t["expected_binding_digest"]) for t in payload])
            second = deepcopy(first)
            second.sequence = 2
            second.targets[0].expected_binding_digest = ""
            with pytest.raises(RapError, match="identity"):
                runtime.io.validate(second, first, 2)
            assert (await collect_write(client, payload, request_id="retry")).status == "succeeded"
            with pytest.raises(grpc.aio.AioRpcError) as exc:
                await collect_write(client, action(), request_id="retry")
            assert exc.value.code() == grpc.StatusCode.ALREADY_EXISTS
            assert backend.executions == 1
    asyncio.run(scenario())
