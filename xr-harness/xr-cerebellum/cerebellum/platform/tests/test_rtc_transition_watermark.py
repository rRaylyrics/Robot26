"""Late callbacks must not resurrect an instruction after its cancellation."""
import pytest

from rtc_stream import ContinuousRtcSession
from test_continuous_rtc_client import FakeRpc, result


@pytest.mark.parametrize("request_b_first", [True, False])
def test_latest_desired_revision_survives_revert_or_metadata_update(request_b_first):
    rpc = FakeRpc()
    events = []
    session = ContinuousRtcSession(
        rpc, lambda phase, **fields: events.append((phase, fields)), trigger_steps=1)
    a = dict(instruction="A", mode="step", goal_id="g", step_id=1,
             correction_episode=None, revision=1)
    b = {**a, "instruction": "B", "revision": 2}
    latest_a = {**a, "revision": 3}
    session.configure(result(), control_dt_s=.00674, interpolation=5)
    try:
        session.submit_and_wait(result(), "A", identity=a)
        if request_b_first:
            session.request_transition(b, reason="instruction_changed")
        session.request_transition(latest_a, reason="instruction_reverted")
        assert session.pending_transition() is None
        # A callback which read B before the revision-3 revert arrives late.
        session.request_transition(b, reason="instruction_changed", source="delayed_monitor")
        assert session.pending_transition() is None
        assert session.desired_identity()["revision"] == 3
        assert not rpc.finishes
    finally:
        session.close()
