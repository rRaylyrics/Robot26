"""Precise RTC stop-confirmation races without a robot or gRPC socket."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from cerebellum_robot import rap_transport as rap_transport_module
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import RapTransport, _RapRtcSession, struct


class FakeCall:
    """ExecuteAction stream with a terminal event after a release gate."""

    def __init__(self, session_id="session"):
        self.status = pb.ActionStatus(
            request_id=session_id, action_id="action-" + session_id,
            status="running", accepted_sequence=1)
        self.release = threading.Event()
        self.returned = threading.Event()
        self.cancelled = False

    def __iter__(self):
        yield pb.ActionEvent(type="accepted", action=self.status)
        yield pb.ActionEvent(type="chunk_accepted", action=self.status)
        if not self.release.wait(3):
            raise RuntimeError("test did not release the terminal event")
        self.status.status = "cancelled"
        yield pb.ActionEvent(type="cancelled", action=self.status)
        self.returned.set()

    def cancel(self):
        self.cancelled = True
        self.release.set()


def _transport(session_id="session", *, call=None):
    call = call or FakeCall(session_id)
    transport = object.__new__(RapTransport)
    transport._rtc_lock = threading.Lock()
    transport._rtc_sessions = {}
    transport._rtc_finished = {}
    transport._rtc_finished_windows = {}
    transport._gripper_bounds = {"slave_left": (-1.0, 1.0),
                                 "slave_right": (-1.0, 1.0)}
    transport._projected = None
    transport._tx_map = {}
    transport._tx_actions = {}
    transport.motion = SimpleNamespace(
        ExecuteAction=lambda iterator: call)
    session = _RapRtcSession(transport, session_id)
    transport._rtc_sessions[session_id] = session
    return transport, session, call


def _rows(count=2):
    return [[0.0] * 14 for _ in range(count)]


def test_unconfirmed_cancel_retains_session_and_blocks_new_chunk():
    transport, session, call = _transport()
    control_calls = 0

    def control(command, query, timeout):
        nonlocal control_calls
        control_calls += 1
        if control_calls == 1:
            # The scoped cancel RPC fails, but the runtime stream is still open
            # and may yet publish its terminal event.
            raise RuntimeError("cancel RPC timed out")
        call.release.set()
        return pb.ActionStatus(request_id=session.request_id, status="cancelled")

    transport.control = control
    real_wait = session.wait_terminal
    waits = 0

    def wait(timeout):
        nonlocal waits
        waits += 1
        if waits == 1:
            raise TimeoutError("terminal not observed yet")
        return real_wait(timeout)

    session.wait_terminal = wait

    receipt = transport.finish_rtc_stream("session")
    assert receipt["ok"] is False
    assert receipt["active"] is True
    assert transport._rtc_session("session") is session
    assert "session" not in transport._rtc_finished
    assert session.accepting is False

    before = session.sequence
    late = transport.submit_rtc_chunk(
        _rows(), session_id="session", request_id="late",
        instruction="", anchor=[0.0] * 14,
        control_dt_s=0.01, interpolation=1, first_chunk=False,
    )
    assert late["ok"] is False and late["active"] is True
    assert session.sequence == before  # no chunk reached the queue

    # A later finish can still confirm the same retained session.
    receipt = transport.finish_rtc_stream("session")
    assert receipt["ok"] is True and receipt["active"] is False
    assert transport._rtc_session("session") is None
    assert transport._rtc_finished["session"]["ok"] is True
    assert not session.reader.is_alive()


def test_concurrent_drain_and_cancel_close_once_without_hanging():
    transport, session, call = _transport()

    def control(command, query, timeout):
        call.release.set()
        return pb.ActionStatus(request_id=session.request_id, status="cancelled")

    transport.control = control
    with ThreadPoolExecutor(2) as pool:
        draining = pool.submit(transport.finish_rtc_stream, "session", drain=True)
        # Let drain reach wait_terminal before the concurrent cancellation.
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if not session.accepting:
                break
            time.sleep(0.005)
        cancelled = pool.submit(transport.finish_rtc_stream, "session")
        drain_receipt = draining.result(3)
        cancel_receipt = cancelled.result(3)

    assert drain_receipt["active"] is False
    assert cancel_receipt["active"] is False
    # The drain observed a cancelled terminal, so it must not claim success.
    assert drain_receipt["ok"] is False
    assert cancel_receipt["ok"] is True
    assert transport._rtc_session("session") is None
    assert "session" in transport._rtc_finished
    assert not session.reader.is_alive()


class WindowFakeCall(FakeCall):
    """Emit the final measured chunk window only after finish starts."""

    def __iter__(self):
        yield pb.ActionEvent(type="accepted", action=self.status)
        yield pb.ActionEvent(type="chunk_accepted", action=self.status)
        if not self.release.wait(3):
            raise RuntimeError("test did not release the final window")
        window = pb.ActionStatus(
            request_id=self.status.request_id, action_id=self.status.action_id,
            status="running", executing_sequence=1)
        window.result.CopyFrom(struct({
            "request_id": "chunk-final",
            "first_command_unix_ms": 1_700_000_000_000,
            "last_command_unix_ms": 1_700_000_000_120,
            "executed_steps": 3,
        }))
        yield pb.ActionEvent(type="chunk_window", action=window)
        self.status.status = "cancelled"
        yield pb.ActionEvent(type="cancelled", action=self.status)
        self.returned.set()


def test_final_chunk_window_arriving_during_finish_survives_tombstone():
    call = WindowFakeCall()
    transport, session, _ = _transport(call=call)

    def control(command, query, timeout):
        call.release.set()
        return pb.ActionStatus(request_id=session.request_id, status="cancelled")

    transport.control = control
    receipt = transport.finish_rtc_stream("session")
    assert receipt["ok"] is True and receipt["active"] is False
    windows = transport.drain_rtc_chunk_windows("session")
    assert len(windows) == 1, windows
    assert windows[0]["request_id"] == "chunk-final"
    assert windows[0]["sequence"] == 1
    assert windows[0]["first_command_unix_ms"] == 1_700_000_000_000
    assert windows[0]["last_command_unix_ms"] == 1_700_000_000_120
    assert windows[0]["executed_steps"] == 3
    assert transport.drain_rtc_chunk_windows("session") == []


class _HookAfterReleaseLock:
    """Lock wrapper that parks the finisher after one lock release.

    This schedules the old lookup/tombstone gap deterministically: the finish
    lookup has released _rtc_lock, and a concurrent first chunk gets to run
    before the finisher continues to its (old) second critical section.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.finish_thread = None
        self.on_release = None
        self.fired = False
        self.released = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if timeout is None or timeout < 0:
            return self._lock.acquire(blocking)
        return self._lock.acquire(blocking, timeout)

    def release(self):
        self._lock.release()
        if not self.fired and threading.current_thread() is self.finish_thread:
            self.fired = True
            self.released.set()
            if self.on_release is not None:
                self.on_release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def test_unknown_finish_is_atomic_with_concurrent_first_chunk(monkeypatch):
    transport = object.__new__(RapTransport)
    transport._rtc_sessions = {}
    transport._rtc_finished = {}
    transport._rtc_finished_windows = {}
    transport._gripper_bounds = {}
    transport._projected = None
    transport._tx_map = {}
    transport._tx_actions = {}

    class DummySession:
        def __init__(self, owner, session_id):
            self.owner = owner
            self.session_id = session_id

    monkeypatch.setattr(rap_transport_module, "_RapRtcSession", DummySession)
    lookup_released = threading.Event()
    created = threading.Event()
    errors = []
    results = []
    created_sessions = []

    lock = _HookAfterReleaseLock()

    def on_release():
        lookup_released.set()
        if not created.wait(2):
            errors.append("concurrent first chunk did not run")

    lock.on_release = on_release
    transport._rtc_lock = lock

    def create_first_chunk():
        if not lookup_released.wait(2):
            errors.append("finish lookup never released the lock")
            return
        created_sessions.append(transport._rtc_session("race", create=True))
        created.set()

    def finish():
        results.append(transport.finish_rtc_stream("race"))

    finish_thread = threading.Thread(target=finish)
    lock.finish_thread = finish_thread
    finish_thread.start()
    creator = threading.Thread(target=create_first_chunk)
    creator.start()
    finish_thread.join(3)
    creator.join(3)

    assert not finish_thread.is_alive() and not creator.is_alive()
    assert not errors
    assert results and results[0]["active"] is False
    assert created_sessions == [None]
    assert transport._rtc_sessions == {}
    assert "race" in transport._rtc_finished


def test_delayed_running_status_after_terminal_still_confirms_stop():
    transport, session, call = _transport()
    query_started = threading.Event()

    def stale_action_status(query, timeout=3):
        query_started.set()
        if not session.terminal.wait(2):
            raise TimeoutError("terminal event was never observed")
        # This response is computed from the pre-terminal running state but
        # only delivered after the terminal event.
        return pb.ActionStatus(
            request_id=session.request_id, action_id=session.status.action_id,
            status="running", accepted_sequence=1)

    transport.action_status = stale_action_status
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(transport.get_rtc_state, "session")
        assert query_started.wait(2)
        call.release.set()
        state = pending.result(3)

    proof = session.terminal_proof()
    assert proof is not None and proof.status == "cancelled"
    assert state["ok"] is True and state["active"] is False
    receipt = transport.finish_rtc_stream("session")
    assert receipt["ok"] is True and receipt["active"] is False
    assert transport._rtc_session("session") is None
    assert transport._rtc_finished["session"]["ok"] is True


class ClosedWithoutTerminalCall(FakeCall):
    """The reader ends normally without a protocol terminal event."""

    def __iter__(self):
        yield pb.ActionEvent(type="accepted", action=self.status)
        yield pb.ActionEvent(type="chunk_accepted", action=self.status)
        if not self.release.wait(3):
            raise RuntimeError("test did not close the stream")
        self.returned.set()


def test_stream_closure_without_terminal_never_confirms_stop():
    call = ClosedWithoutTerminalCall()
    transport, session, _ = _transport(call=call)

    def control(command, query, timeout):
        # A late status query answering "cancelled" is still not stream proof.
        call.release.set()
        return pb.ActionStatus(request_id=session.request_id, status="cancelled")

    transport.control = control
    receipt = transport.finish_rtc_stream("session")
    assert receipt["ok"] is False
    assert receipt["active"] is True
    assert session.terminal_proof() is None
    assert session.accepting is False
    assert transport._rtc_session("session") is session
    assert "session" not in transport._rtc_finished


def test_running_open_stream_with_consumed_chunk_is_drained():
    transport, session, _ = _transport()
    status = pb.ActionStatus(
        request_id=session.request_id, action_id="action-session",
        status="running", published_steps=100,
        accepted_sequence=2, executed_sequence=2,
        executing_sequence=2, queue_depth=0)
    transport.action_status = lambda query: status

    state = transport.get_rtc_state("session")
    assert state["active"] is True
    assert state["queue_drained"] is True
    assert state["executed_sequence"] == 2
    assert state["accepted_sequence"] == 2

    # Active playback keeps executed < accepted; cold startup keeps a queued
    # or not-yet-complete chunk. Neither may look drained.
    status.executed_sequence = 1
    status.queue_depth = 1
    assert transport.get_rtc_state("session")["queue_drained"] is False
    status.accepted_sequence = 1
    status.executed_sequence = 0
    status.queue_depth = 1
    assert transport.get_rtc_state("session")["queue_drained"] is False


class FailedFakeCall(FakeCall):
    """Terminal action failure after cancel, as from a safety rejection."""

    def __iter__(self):
        yield pb.ActionEvent(type="accepted", action=self.status)
        yield pb.ActionEvent(type="chunk_accepted", action=self.status)
        if not self.release.wait(3):
            raise RuntimeError("test did not release the failed terminal event")
        self.status.status = "failed"
        self.status.error = (
            "InvalidArgument: right action 25 chunk rotation span "
            "1.061 rad exceeds 1.050 rad")
        yield pb.ActionEvent(type="failed", action=self.status)
        self.returned.set()


def test_cancel_receipt_reports_terminal_action_failure():
    call = FailedFakeCall()
    transport, session, _ = _transport(call=call)

    def control(command, query, timeout):
        call.release.set()
        return pb.ActionStatus(request_id=session.request_id, status="cancelled")

    transport.control = control
    receipt = transport.finish_rtc_stream("session")
    assert receipt["ok"] is False
    assert receipt["active"] is False
    assert "rotation span" in receipt["error"]
    assert receipt["action_status"] == "failed"
    assert transport._rtc_finished["session"]["ok"] is False
