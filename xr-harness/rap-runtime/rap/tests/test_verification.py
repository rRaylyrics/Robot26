import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import grpc
import pytest

from rap.tests.support.mock import MockAdapter
from rap.contracts import declare
from rap.declarations import binding_digest
from rap.model import dictionary, struct
from rap.protocol import rap_pb2 as pb
from rap.verification import assess, current_conditions
from rap.tests.test_runtime import running


NOW = datetime(2026, 11, 11, tzinfo=timezone.utc)
SUITE = 'rap://example/conformance/axis/v1'


def subject():
    cap = deepcopy(MockAdapter().capabilities[0])
    cap.identity.CopyFrom(pb.Identity(scope='serial-1', local_id='axis/capability/set_position'))
    cap.binding.CopyFrom(pb.BindingIdentity(implementation='test.Axis', revision='v1'))
    contract = declare(cap, suite=SUITE)
    cap.binding_digest = binding_digest(cap)
    return cap, contract


def evidence(cap, now=NOW, **changes):
    value = dict(subject_digest=cap.binding_digest, suite=SUITE, verdict='passed',
        tested_at=(now-timedelta(hours=1)).isoformat(), valid_until=(now+timedelta(hours=1)).isoformat(),
        artifact='artifacts/result.json', artifact_digest='sha256:'+'a'*64,
        conditions=struct(current_conditions(cap)), invalidated_by=['binding','parameters'])
    value.update(changes)
    return pb.VerificationEvidence(**value)


def test_evidence_is_current_only_within_its_exact_scope_and_time_window():
    cap, contract = subject()
    cap.evidence.append(evidence(cap))
    assert assess(cap, contract, now=NOW).status == 'current'
    assert assess(cap, contract, now=NOW+timedelta(hours=1)).status == 'expired'
    cap.binding.revision = 'v2'
    cap.binding_digest = binding_digest(cap)
    assert assess(cap, contract, now=NOW).status == 'invalidated'


@pytest.mark.parametrize('changes', [
    {'conditions': struct({})}, {'valid_until': ''}, {'artifact': ''},
    {'artifact_digest': 'not a digest'}, {'verdict': 'skipped'},
    {'tested_at': '2026-11-11T01:00:00Z'}, {'tested_at': '2026-11-10T23:00:00'},
    {'invalidated_by': ['unmeasured_firmware']},
])
def test_empty_skipped_unbounded_or_unobservable_reports_cannot_pass(changes):
    cap, contract = subject()
    cap.evidence.append(evidence(cap, **changes))
    assert assess(cap, contract, now=NOW).status == 'invalid'


def test_same_implementation_on_another_robot_cannot_reuse_evidence():
    cap, contract = subject()
    cap.evidence.append(evidence(cap))
    cap.identity.scope = 'serial-2'
    assert assess(cap, contract, now=NOW).status == 'invalidated'
    assert 'identity' in assess(cap, contract, now=NOW).reason


def test_newer_failure_and_equal_time_conflicts_override_passes():
    cap, contract = subject()
    passed = evidence(cap)
    failed = evidence(cap, verdict='failed', tested_at=NOW.isoformat())
    cap.evidence.extend([passed, failed])
    assert assess(cap, contract, now=NOW).status == 'failed'
    passed.tested_at = failed.tested_at
    for records in ([passed, failed], [failed, passed]):
        del cap.evidence[:]
        cap.evidence.extend(records)
        assert assess(cap, contract, now=NOW).status == 'failed'


def test_undeclared_suite_does_not_become_conformant_from_a_report():
    cap, contract = subject()
    cap.evidence.append(evidence(cap))
    contract.conformance_suite = ''
    assert assess(cap, contract, now=NOW).status == 'unverified'


def test_describe_rechecks_expiry_and_opt_in_write_rejects_before_effect(monkeypatch):
    import rap.verification as verification
    class Clock(datetime):
        value = NOW
        @classmethod
        def now(cls, tz=None): return cls.value
    monkeypatch.setattr(verification, 'datetime', Clock)
    async def run():
        adapter = MockAdapter()
        # This test declares one synthetic axis contract; no physical conformance claim.
        adapter.capabilities = adapter.capabilities[:1]
        adapter.contracts = [declare(adapter.capabilities[0], suite=SUITE)]
        async with running(adapter) as (runtime, _, client):
            cap = runtime.io.capabilities['axis1.set_position']
            cap.evidence.append(evidence(cap))
            pin = cap.binding_digest
            first = await client.describe()
            public = next(c for c in first.capabilities if c.capability == 'set_position')
            assert public.verification_status.status == 'current'
            Clock.value = NOW + timedelta(hours=1)
            second = await client.describe()
            public = next(c for c in second.capabilities if c.capability == 'set_position')
            assert public.verification_status.status == 'expired'
            assert public.binding_digest == pin
            request = pb.WriteInput(request_id='must-reject', sequence=1, targets=[pb.WriteTarget(
                instance_id='axis1', capability='set_position', values={'position':.1},
                require_current_evidence=True)])
            with pytest.raises(grpc.aio.AioRpcError) as error:
                async for event in client.write(iter([request])):
                    assert event.type == 'failed' and event.operation.status == 'failed'
            assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert adapter.executions == 0
            # Existing callers can use a draft/simulated capability without claiming certification.
            request.request_id = 'explicit-no-evidence-requirement'
            request.targets[0].require_current_evidence = False
            async for event in client.write(iter([request])): pass
            assert event.operation.status == 'succeeded' and adapter.executions == 1
    asyncio.run(run())
