"""Startup attribution for the SDK RTC submit path.

The first submit is the slow one.  These tests pin the attribution contract
(one Describe at most, one chunk write, monotonic split) without changing the
load/ACK semantics or the failure receipt.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cerebellum_robot import rap_transport as transport_module  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from cerebellum_robot.rap_transport import (  # noqa: E402
    RapTransport,
    _RapRtcSession,
    struct,
)


class _EmptyCall:
    def __init__(self):
        self.cancelled = False

    def __iter__(self):
        return iter(())

    def cancel(self):
        self.cancelled = True


class _FakeSession:
    """Registered session whose write result is controlled by the test."""

    def __init__(self, *, event=None, error=None):
        self.session_id = "session"
        self.request_id = "session"
        self.sequence = 1
        self.last_chunk_request_id = ""
        self.last_load_steps = 0
        self.last_load_authoritative = False
        self.accepted_start = 0
        self.accepted_end = 0
        self.control_dt_s = 0.0
        self.interpolation = 1
        self.terminal_event = False
        self.terminal_status = None
        self.status = None
        self.event = event
        self.error = error
        self.writes = 0
        self.first_call = None

    def write_chunk(self, targets, *, timing=None, **kwargs):
        self.writes += 1
        if self.first_call is None:
            self.first_call = kwargs
            self.first_targets = targets
        if timing is not None:
            timing["queue_ms"] = 0.01
            timing["ack_wait_ms"] = 2.5
        if self.error is not None:
            raise self.error
        return self.event

    def terminal_proof(self):
        return None

    def published_steps(self):
        return 0

    def drain_chunk_windows(self):
        return []


def _loaded_event(*, rows_total=3, interpolation=2):
    end = 1 + rows_total * interpolation
    payload = {
        "admitted": True, "loaded": True, "sequence": 1,
        "origin_published_steps": 0, "prefix_steps": 0,
        "interpolation": interpolation, "load_published_steps": 0,
        "skip_steps": 0, "accepted_start": 1, "accepted_end": end,
        "remaining_steps": end - 1,
    }
    return pb.ActionEvent(type="chunk_loaded", action=pb.ActionStatus(
        request_id="session", status="running",
        accepted_sequence=1, executing_sequence=1, published_steps=0,
        result=struct(payload)))


def _transport(session=None, *, dense=True, caps_loaded=True):
    transport = object.__new__(RapTransport)
    transport._rtc_lock = threading.Lock()
    transport._rtc_sessions = {} if session is None else {"session": session}
    transport._rtc_finished = {}
    transport._rtc_finished_windows = {}
    transport._gripper_bounds = {}
    transport._dense_rtc = (
        {arm: {"version": 1, "prefix_unit": "control_ticks"}
         for arm in ("slave_left", "slave_right")}
        if dense else {}
    )
    transport._capabilities_loaded = caps_loaded
    transport._projected = None
    transport._tx_map = {}
    transport._tx_actions = {}

    def unexpected_describe(timeout=3):
        raise AssertionError("submit issued an unexpected Describe")

    transport.describe = unexpected_describe
    return transport


def _submit(transport, *, first_chunk=False):
    return transport.submit_rtc_chunk(
        [[0.0] * 14] * 3, session_id="session", request_id="request",
        instruction="move", anchor=[0.0] * 14, control_dt_s=0.01,
        interpolation=2, first_chunk=first_chunk,
    )


@pytest.mark.parametrize("supported,expected", [
    ({"slave_left", "slave_right"}, "background"), ({"slave_left"}, None)])
def test_first_chunk_negotiates_recording_for_both_targets(supported, expected):
    session = _FakeSession(event=_loaded_event())
    transport = _transport(session)
    transport._background_recording = supported
    _submit(transport, first_chunk=True)
    assert len(session.first_targets) == 2
    for target in session.first_targets:
        assert dict(target.action).get("recording_completion") == expected


def test_write_chunk_attributes_queue_and_ack_wait():
    transport = RapTransport.__new__(RapTransport)
    transport.motion = SimpleNamespace(ExecuteAction=lambda iterator: _EmptyCall())
    session = _RapRtcSession(transport, "session")
    sentinel = object()

    def ack(sequence, timeout, *, require_load=False, queued_at=None, timing=None):
        time.sleep(0.005)
        return sentinel

    session.next_chunk_ack = ack
    timing = {}
    assert session.write_chunk(
        [], replace_pending=False, prefix_steps=0,
        origin_published_steps=0, control_dt_s=0.01, interpolation=1,
        timing=timing) is sentinel
    assert timing["queue_ms"] >= 0
    assert timing["ack_wait_ms"] >= 4.0
    assert session.sequence == 1
    assert session._outgoing.get_nowait().sequence == 1
    session.shutdown()


def test_first_submit_reports_stage_timing_and_one_write(monkeypatch):
    session = _FakeSession(event=_loaded_event())
    transport = _transport(None, caps_loaded=True)
    monkeypatch.setattr(
        transport_module, "_RapRtcSession",
        lambda _transport, _session_id: session)

    receipt = _submit(transport, first_chunk=True)

    assert receipt["ok"] is True
    assert receipt["accepted_start"] == 1
    assert receipt["accepted_end"] == 1 + 3 * 2
    assert session.writes == 1
    assert session.first_call["replace_pending"] is False
    timings = receipt["timings_ms"]
    assert set(timings) >= {
        "describe_ms", "describe_calls", "prepare_ms", "session_ms",
        "session_created", "queue_ms", "ack_wait_ms", "total_ms", "ack_type",
    }
    assert timings["describe_calls"] == 0  # capability cache was warm
    assert timings["session_created"] is True
    assert timings["queue_ms"] >= 0
    assert timings["ack_wait_ms"] >= 0
    assert timings["total_ms"] >= timings["prepare_ms"]
    assert timings["ack_type"] == "chunk_loaded"


def test_cold_capability_cache_costs_exactly_one_describe():
    session = _FakeSession(event=_loaded_event())
    transport = _transport(session, caps_loaded=False)
    calls = []

    def describe(timeout=3):
        calls.append(timeout)
        transport._capabilities_loaded = True
        transport._gripper_bounds = {}
        return pb.Description()

    transport.describe = describe
    receipt = _submit(transport)

    assert len(calls) == 1
    assert receipt["timings_ms"]["describe_calls"] == 1
    assert receipt["timings_ms"]["describe_ms"] >= 0
    assert session.writes == 1


def test_slow_simulation_extends_wall_ack_budget_without_changing_command_dt():
    session = _FakeSession(event=_loaded_event())
    transport = _transport(session)
    transport._simulation_time_scale = .001
    _submit(transport)
    assert session.first_call['control_dt_s'] == .01
    assert session.first_call['timeout'] == 11
    assert session.first_call['input_timeout_ms'] == 31000


def test_write_failure_keeps_timing_and_active_unknown_contract():
    session = _FakeSession(error=TimeoutError("RTC chunk load ACK timed out"))
    transport = _transport(session)
    receipt = _submit(transport)

    assert receipt["ok"] is False
    assert receipt["active"] is True
    assert "ACK timed out" in receipt["error"]
    assert receipt["published_steps"] == 0
    assert receipt["terminal_event"] is False
    assert session.writes == 1
    timings = receipt["timings_ms"]
    assert timings["ack_wait_ms"] >= 0
    assert timings["session_created"] is False
    assert timings["describe_calls"] == 0


def test_stop_accepting_race_still_never_writes_after_close():
    """Attribution must not widen the admission window."""
    session = _FakeSession(event=_loaded_event())
    session.accepting = False
    session.write_lock = threading.Lock()
    seen = []

    def write_chunk(targets, **kwargs):
        with session.write_lock:
            if not session.accepting:
                raise RuntimeError("RTC session is closing")
        seen.append(kwargs)

    session.write_chunk = write_chunk
    transport = _transport(session)
    receipt = _submit(transport)

    assert receipt["ok"] is False and receipt["active"] is True
    assert "closing" in receipt["error"]
    assert seen == []
