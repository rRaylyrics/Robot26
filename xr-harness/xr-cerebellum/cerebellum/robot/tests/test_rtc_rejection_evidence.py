"""RTC rejection receipts must expose only proven progress.

A failed load must not report the previous successful load as the current
cursor, must not mutate the last accepted load/window, and must stay
active/unknown when the terminal event is missing (socket loss).
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from cerebellum_robot.rap_transport import RapTransport, _RapRtcSession  # noqa: E402


def _status(status="running", published=0, error=""):
    return pb.ActionStatus(status=status, published_steps=published,
                           error=error)


class _FailureSession:
    """Registered session whose next chunk write fails before any load ACK."""

    def __init__(self, *, terminal=None, last_load=1754):
        self.lock = threading.Lock()
        self.session_id = "session"
        self.request_id = "session"
        self.sequence = 7
        self.last_chunk_request_id = "accepted-request"
        self.last_load_steps = last_load
        self.last_load_authoritative = True
        self.accepted_start = 19
        self.accepted_end = 249
        self.control_dt_s = 0.01
        self.interpolation = 1
        self.terminal_event = terminal is not None
        self.terminal_status = terminal
        self.status = terminal if terminal is not None else _status(published=last_load)
        self.write_error = RuntimeError(
            "RTC prefix expired: actual overlap 33 exceeds 32")
        self.writes = 0

    def terminal_proof(self):
        with self.lock:
            if not self.terminal_event or self.terminal_status is None:
                return None
            proof = pb.ActionStatus()
            proof.CopyFrom(self.terminal_status)
            return proof

    def published_steps(self):
        with self.lock:
            status = (self.terminal_status
                      if self.terminal_event and self.terminal_status is not None
                      else self.status)
            return int(getattr(status, "published_steps", 0) or 0)

    def write_chunk(self, targets, **kwargs):
        self.writes += 1
        raise self.write_error


def _transport(session):
    transport = object.__new__(RapTransport)
    transport._rtc_lock = threading.Lock()
    transport._rtc_sessions = {"session": session}
    transport._rtc_finished = {}
    transport._rtc_finished_windows = {}
    transport._gripper_bounds = {}
    transport._dense_rtc = {
        arm: {"version": 1, "prefix_unit": "control_ticks"}
        for arm in ("slave_left", "slave_right")
    }
    transport._capabilities_loaded = True
    transport._projected = None
    transport._tx_map = {}
    transport._tx_actions = {}
    return transport


def _submit(transport):
    return transport.submit_rtc_chunk(
        [[0.0] * 14], session_id="session", request_id="rejected-request",
        instruction="", anchor=[0.0] * 14, control_dt_s=0.01,
        interpolation=1, first_chunk=False,
        origin_published_steps=1824, prefix_steps=32,
    )


def test_local_preload_rejection_is_explicit_zero_execution_proof():
    session = _FailureSession()
    transport = _transport(session)

    receipt = transport.submit_rtc_chunk(
        [], session_id="session", request_id="local-reject",
        instruction="", anchor=[0.0] * 14, control_dt_s=0.01,
        interpolation=1, first_chunk=False,
        origin_published_steps=1824, prefix_steps=32,
    )

    assert receipt["ok"] is False and receipt["active"] is False
    assert receipt["preload_rejected"] is True
    assert receipt["published_steps_known"] is False
    assert receipt["published_authoritative"] is False
    assert receipt["terminal_event"] is False
    assert session.writes == 0


def test_rejection_receipt_uses_terminal_cursor_not_previous_load():
    terminal = _status("failed", 1857, "RTC prefix expired: actual overlap 33 > 32")
    session = _FailureSession(terminal=terminal)
    before = (session.last_load_steps, session.accepted_start,
              session.accepted_end, session.last_load_authoritative)

    receipt = _submit(_transport(session))

    assert receipt["ok"] is False and receipt["active"] is True
    assert receipt["published_steps"] == 1857
    assert receipt["published_steps_known"] is True
    assert receipt["published_authoritative"] is True
    assert receipt["terminal_event"] is True
    assert receipt["stream_status"] == "failed"
    assert receipt["load_published_steps"] == 1754
    # A failed load must not pretend it became the accepted plan/load.
    assert (session.last_load_steps, session.accepted_start,
            session.accepted_end, session.last_load_authoritative) == before
    assert receipt["accepted_start"] == before[1]
    assert receipt["accepted_end"] == before[2]


def test_socket_loss_without_terminal_keeps_cursor_unknown_and_session_active():
    session = _FailureSession(terminal=None)
    session.write_error = RuntimeError("RAP ExecuteAction stream ended")
    before = (session.last_load_steps, session.accepted_start,
              session.accepted_end)

    receipt = _submit(_transport(session))

    assert receipt["ok"] is False
    assert receipt["active"] is True and receipt["queue_drained"] is False
    # The previous successful load is not the current cursor and must not be
    # offered to budget learning as one.
    assert receipt["published_steps"] == 0
    assert receipt["published_steps_known"] is False
    assert receipt["published_authoritative"] is False
    assert receipt["terminal_event"] is False
    assert receipt["load_published_steps"] == 1754
    assert (session.last_load_steps, session.accepted_start,
            session.accepted_end) == before


def _bare_session(status, terminal=None):
    session = object.__new__(_RapRtcSession)
    session.lock = threading.Lock()
    session.status = status
    session.terminal_event = terminal is not None
    session.terminal_status = terminal
    return session


def test_terminal_proof_copy_is_immutable_and_drives_published_cursor():
    session = _bare_session(_status("running", 1754),
                            _status("failed", 1857, "rejected"))

    proof = session.terminal_proof()
    assert proof is not None
    proof.published_steps = 1
    proof.status = "running"
    proof.error = "forged"

    fresh = session.terminal_proof()
    assert fresh is not None
    assert (fresh.published_steps, fresh.status, fresh.error) == (
        1857, "failed", "rejected")
    # A stale running snapshot left in status may not move the cursor back.
    session.status = _status("running", 1754)
    assert session.published_steps() == 1857


def test_without_terminal_proof_the_live_status_is_still_the_cursor():
    session = _bare_session(_status("running", 1754))

    assert session.terminal_proof() is None
    assert session.published_steps() == 1754


def test_recent_unchanged_stream_feedback_avoids_blocking_status_poll():
    session = _FailureSession()
    session.progress = threading.Condition(session.lock)
    session.status.executing_sequence = 7
    session.last_feedback_at = time.monotonic()
    transport = _transport(session)
    def unexpected_poll(*args, **kwargs):
        raise AssertionError("recent feedback should serve this cursor")
    transport.action_status = unexpected_poll
    state = transport.get_rtc_state("session", progress_after=(7, 1754))
    assert state["ok"] and state["published_steps"] == 1754


def test_managed_progress_read_timeout_uses_concurrent_feedback_or_reports_unknown():
    from cerebellum_robot.platform_observations import ObservationClientError

    session = _FailureSession()
    session.progress = threading.Condition(session.lock)
    session.last_feedback_at = 0
    session.status.executing_sequence = 7
    transport = _transport(session)

    def deadline(query, timeout):
        raise ObservationClientError("status_deadline_exceeded", "read timed out")

    transport.action_status = deadline
    state = transport.get_rtc_state("session", progress_after=(7, 1754))
    assert state["progress_read_timeout"] and not state["ok"] and not state["queue_drained"]

    def push_then_timeout(query, timeout):
        session.last_feedback_at = time.monotonic()
        session.status.published_steps += 1
        deadline(query, timeout)

    transport.action_status = push_then_timeout
    state = transport.get_rtc_state("session", progress_after=(7, 1754))
    assert state["ok"] and state["published_steps"] == 1755


def test_poll_failure_without_terminal_state_is_unknown_not_stopped():
    session = _FailureSession(terminal=None)
    transport = _transport(session)

    def lost_socket(query, timeout=3):
        raise RuntimeError("socket lost")

    transport.action_status = lost_socket

    state = transport.get_rtc_state("session")

    assert state["ok"] is False
    assert state["active"] is True
    assert state["queue_drained"] is False
    assert state["published_authoritative"] is False
    assert state["published_steps"] == 1754
    assert "socket lost" in state["error"]


class _TerminalOnLock:
    """Arrive terminal at the moment a stale poll would store its snapshot."""

    def __init__(self, session):
        self._lock = threading.Lock()
        self.session = session

    def __enter__(self):
        self._lock.acquire()
        if self.session.arm_terminal_on_lock:
            self.session.arm_terminal_on_lock = False
            self.session.terminal_status = self.session.pending_terminal
            self.session.terminal_event = True
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False


class _LatePollSession:
    def __init__(self):
        self.lock = _TerminalOnLock(self)
        self.session_id = "session"
        self.request_id = "session"
        self.last_chunk_request_id = "accepted-request"
        self.control_dt_s = 0.01
        self.last_load_steps = 1754
        self.last_load_authoritative = True
        self.accepted_start = 19
        self.accepted_end = 249
        self.status = _status("running", 1754)
        self.terminal_event = False
        self.terminal_status = None
        self.arm_terminal_on_lock = False
        self.pending_terminal = _status("failed", 1857, "rejected")

    def terminal_proof(self):
        if not self.terminal_event or self.terminal_status is None:
            return None
        proof = pb.ActionStatus()
        proof.CopyFrom(self.terminal_status)
        return proof

    def published_steps(self):
        status = (self.terminal_status
                  if self.terminal_event and self.terminal_status is not None
                  else self.status)
        return int(getattr(status, "published_steps", 0) or 0)


def test_stale_poll_delivered_after_terminal_cannot_replace_cursor():
    session = _LatePollSession()
    transport = _transport(session)

    def stale_poll(query, timeout=3):
        # Computed while running, but delivered after the terminal event.
        session.arm_terminal_on_lock = True
        return _status("running", 1754)

    transport.action_status = stale_poll

    state = transport.get_rtc_state("session")

    assert state["ok"] is True
    assert state["active"] is False
    assert state["queue_drained"] is True
    assert state["published_steps"] == 1857
    assert state["observation_published_steps"] == 1857
    assert state["stream_status"] == "failed"
    assert session.terminal_event is True
