"""Full platform -> real RapTransport -> local Runtime/Desktop dense RTC tests.

No network, hardware, service or browser is used: the RAP runtime and Desktop
controller run in-process on a loopback gRPC port and the backend records the
commands it actually receives.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import traceback
import threading
import time
from pathlib import Path

import grpc
import pytest

CEREBELLUM = Path(__file__).resolve().parents[2]
REPO = CEREBELLUM.parent
LEGACY_RAP = os.environ.get("RAP_V2_COMPAT_ROOT", "").strip()
if not LEGACY_RAP or not Path(LEGACY_RAP).is_dir():
    pytest.skip("Legacy v2 RTC integration requires an explicit external RAP_V2_COMPAT_ROOT checkout", allow_module_level=True)
LEGACY_RAP = Path(LEGACY_RAP)
for path in (LEGACY_RAP / "src", LEGACY_RAP,
             CEREBELLUM / "robot" / "src", CEREBELLUM):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import rtc_stream  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from cerebellum_robot.rap_transport import RapTransport, struct  # noqa: E402
from machine.desktop.adapter import Desktop  # noqa: E402
from machine.desktop.driver.controller import ActionController, SafetyConfig  # noqa: E402
from rap.runtime import Runtime  # noqa: E402
from rap.server import start_server  # noqa: E402
from tests.desktop.desktop_fake import MockBackend  # noqa: E402


METADATA = {"cb_rtc": {
    "version": 1, "enabled": True, "r_repr": "master", "pin": "row",
    "execution_requires": "dense_rtc_v1", "training_d_includes_row_zero": True,
    "mode": "training_time", "action_dt_s": 0.015,
}}


def _pred(rows: int) -> list[list[float]]:
    return [[index * .01, 0, 0, 0, 0, 0, 1] * 2 for index in range(rows)]


def _result(pred, *, context=None, delay: int = 0) -> dict:
    guided = bool(context)
    return {
        "action_pred": pred,
        "rtc_stream_context": context or {},
        "rtc_sent": guided,
        "rtc_mode": "training_time" if guided else "",
        "rtc_inference_delay": delay,
        "rtc_validation": {
            "checked": True, "ok": True, "protocol": "cb_rtc_v1",
            "effective_delay": delay,
            "prefix_rows": delay + 1 if guided else 0,
            "source_phase_ns": 0, "valid_rows": len(pred) - 1,
        },
    }


class RecordingMockBackend(MockBackend):
    """Record real arm commands and freeze one for deterministic supersession."""

    def __init__(self, *, block_at: int | None = None):
        super().__init__(
            left_pose=(0, -.04, .25, 0, 0, 0, 1),
            right_pose=(0, .03, .25, 0, 0, 0, 1),
            left_gripper=.6, right_gripper=.7)
        self.block_at = block_at
        self.blocked = threading.Event()
        self.release = threading.Event()
        self._blocked_once = False
        self.begin_calls = 0
        self.end_calls = 0

    def begin_control(self, client_id):
        self.begin_calls += 1
        super().begin_control(client_id)

    def end_control(self, reason=""):
        self.end_calls += 1
        super().end_control(reason)

    def _set_arm_end_pose(self, left_pose, right_pose):
        super()._set_arm_end_pose(left_pose, right_pose)
        if (self.block_at is not None and not self._blocked_once
                and self.arm_command_count == self.block_at):
            self._blocked_once = True
            self.blocked.set()
            assert self.release.wait(5), "test did not release the frozen command"


def _controller(tmp: Path, backend: RecordingMockBackend) -> ActionController:
    return ActionController(backend, SafetyConfig(
        log_path=str(tmp / "actions.jsonl"),
        control_dt_default_s=.005, control_dt_min_s=.001,
        interpolation_default=1, interpolation_max=10,
        hold_duration_s=.001,
    ))


class LocalRuntime:
    def __init__(self, adapter):
        self.runtime = Runtime(adapter.capabilities, adapter, adapter,
                               devices=adapter.devices)
        self.ready = threading.Event()
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._stop = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())
        self._loop.close()

    async def _serve(self):
        self._stop = asyncio.Event()
        server, self.port = await start_server(self.runtime)
        self.ready.set()
        await self._stop.wait()
        await server.stop(0)
        await self.runtime.close()

    def start(self) -> str:
        self._thread.start()
        assert self.ready.wait(5), "local RAP runtime did not start"
        return f"127.0.0.1:{self.port}"

    def close(self):
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.002)
    return False


def _session(transport, log) -> rtc_stream.ContinuousRtcSession:
    session = rtc_stream.ContinuousRtcSession(
        transport, log, trigger_steps=1, max_delay=12, initial_delay=1,
        capture_offset_ticks=0)
    session.configure({"metadata": METADATA}, control_dt_s=.005, interpolation=3)
    return session


def _record_submits(transport):
    original = transport.submit_rtc_chunk
    calls = []

    def recording(actions, **kwargs):
        ack = original(actions, **kwargs)
        calls.append((list(actions), dict(kwargs), dict(ack)))
        return ack

    transport.submit_rtc_chunk = recording
    return calls


def test_dense_handoff_skips_exact_34_tick_noninteger_overlap_without_anchor_tick(tmp_path):
    backend = RecordingMockBackend(block_at=35)  # activation hold + 34 future ticks
    controller = _controller(tmp_path, backend)
    adapter = Desktop(controller)
    server = LocalRuntime(adapter)
    channel = None
    transport = None
    session = None
    try:
        address = server.start()
        channel = grpc.insecure_channel(address)
        transport = RapTransport(channel)
        calls = _record_submits(transport)
        session = _session(transport, lambda *a, **k: None)
        pred = _pred(25)  # row 0 anchor + 24 future rows, 3 ticks each
        session.submit_and_wait(_result(pred), "move")
        assert backend.blocked.wait(3), "first chunk did not reach the overlap tick"

        session_id = session.session_id()
        source = session._plan["request_id"]
        context = {
            "session_id": session_id, "source_request_id": source,
            "origin": 0, "observation_published_steps": 0,
            "prefix_steps": 12 * 3,
        }
        second_result = _result(pred, context=context, delay=12)
        second: list[dict] = []
        errors: list[BaseException] = []

        def submit_second():
            try:
                second.append(session.submit_and_wait(second_result, "move"))
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=submit_second)
        thread.start()
        assert _wait(lambda: server.runtime.active is not None
                     and server.runtime.active.context.superseded.is_set(), 2)
        backend.release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert errors == [], errors
        assert second, "second submit returned no result"
        assert len(calls) == 2, "each platform chunk must produce exactly one load"
        # The healthy supersede keeps the same vendor control owner.
        assert backend.begin_calls == 1
        assert backend.end_calls == 0
        assert backend.control_active

        # First anchor is row zero and is never published.  The activation hold
        # is a safety command, not a dense tick.
        first_ack = calls[0][2]
        assert first_ack["ok"] and first_ack["load_authoritative"]
        # Real RapTransport -> runtime path must populate the attribution
        # without changing the dense load window.
        first_timing = first_ack["timings_ms"]
        assert first_timing["session_created"] is True
        assert first_timing["ack_type"] == "chunk_loaded"
        assert first_timing["prepare_ms"] >= 0
        assert first_timing["ack_wait_ms"] >= 0
        assert first_timing["total_ms"] >= first_timing["prepare_ms"]
        assert first_ack["load_published_steps"] == 0
        assert first_ack["skip_steps"] == 0
        assert first_ack["accepted_start"] == 1
        assert first_ack["accepted_end"] == 1 + 24 * 3
        assert first_ack["remaining_steps"] == 24 * 3

        second_ack = calls[1][2]
        assert second_ack["ok"] and second_ack["load_authoritative"]
        assert second_ack["load_published_steps"] == 34
        assert second_ack["skip_steps"] == 34
        assert second_ack["accepted_start"] == 35
        assert second_ack["accepted_end"] == 1 + 24 * 3
        assert second_ack["remaining_steps"] == 1 + 24 * 3 - 35

        emitted = backend.arm_commands[1:]
        assert len(emitted) >= 34
        assert emitted[0][0][0] == pytest.approx(.01 / 3)
        assert emitted[33][0][0] == pytest.approx(34 * .01 / 3)
        first_new = backend.arm_commands[1 + 34]
        assert first_new[0][0] == pytest.approx(35 * .01 / 3)
        assert first_new[0][0] > emitted[33][0][0]
    finally:
        if session is not None:
            session.close()
        if transport is not None:
            transport.close()
        if channel is not None:
            channel.close()
        server.close()
        controller.close()


def test_expired_prefix_replaces_nothing_and_stops_unmanaged_control(tmp_path):
    backend = RecordingMockBackend(block_at=41)  # hold + 40 already-published ticks
    controller = _controller(tmp_path, backend)
    adapter = Desktop(controller)
    server = LocalRuntime(adapter)
    channel = None
    transport = None
    session = None
    try:
        address = server.start()
        channel = grpc.insecure_channel(address)
        transport = RapTransport(channel)
        calls = _record_submits(transport)
        session = _session(transport, lambda *a, **k: None)
        pred = _pred(25)
        session.submit_and_wait(_result(pred), "move")
        assert backend.blocked.wait(3)
        session_id = session.session_id()
        context = {
            "session_id": session_id,
            "source_request_id": session._plan["request_id"],
            "origin": 0, "observation_published_steps": 0,
            "prefix_steps": 12 * 3,
        }
        errors: list[BaseException] = []

        def submit_late():
            try:
                session.submit_and_wait(
                    _result(pred, context=context, delay=12), "move")
            except BaseException as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        thread = threading.Thread(target=submit_late)
        thread.start()
        # The overlap is only knowable once the old sender has quiesced, so the
        # validly-admitted replacement supersedes first and is then rejected at
        # the actual load cursor.
        assert _wait(lambda: server.runtime.active is not None
                     and server.runtime.active.context.superseded.is_set(), 2)
        backend.release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert errors, "expired prefix was not rejected"
        assert "prefix expired" in str(errors[0]).lower(), "".join(
            traceback.format_exception(errors[0]))
        assert calls and calls[-1][2]["ok"] is False
        rejection = calls[-1][2]
        assert rejection["published_authoritative"] is True
        assert rejection["published_steps"] >= 40
        assert rejection["load_published_steps"] == 0  # first accepted load
        assert list(session._tick_history)[-1] == rejection["published_steps"]
        assert _wait(lambda: not backend.control_active, 3)
        assert not controller._backend_control_active
    finally:
        if session is not None:
            session.close()
        if transport is not None:
            transport.close()
        if channel is not None:
            channel.close()
        server.close()
        controller.close()


def test_chunk_timebase_mismatch_rejected_before_any_motion(tmp_path):
    backend = RecordingMockBackend()
    controller = _controller(tmp_path, backend)
    adapter = Desktop(controller)
    server = LocalRuntime(adapter)
    channel = None
    transport = None
    try:
        address = server.start()
        channel = grpc.insecure_channel(address)
        transport = RapTransport(channel)
        rows = [[.01 * index, 0, 0, 0, 0, 0, 1] * 2 for index in range(1, 5)]
        targets = [
            pb.ActionTarget(
                instance_id=arm, capability="follow_trajectory",
                action=struct({
                    "steps": [row[offset:offset + 7] for row in rows],
                    "control_dt_s": .01, "interpolation": 3,
                    "completion": "commands_sent",
                }))
            for arm, offset in (("slave_left", 0), ("slave_right", 7))
        ]
        request = pb.ActionInput(
            request_id="timebase-mismatch", sequence=1, input_timeout_ms=2000,
            targets=targets,
            chunk=pb.ActionChunk(stream_id="timebase-mismatch",
                                 control_dt_s=.02, interpolation=3),
        )
        def inputs():
            yield request

        call = transport.motion.ExecuteAction(inputs())
        events = []
        errors = []

        def read_all():
            try:
                for event in call:
                    events.append(event)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=read_all)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
        assert errors == [], errors
        assert events and events[-1].type == "failed", events
        assert "control_dt_s" in events[-1].action.error
        assert backend.arm_command_count == 0
        assert not backend.control_active
        assert not controller._backend_control_active
    finally:
        if transport is not None:
            transport.close()
        if channel is not None:
            channel.close()
        server.close()
        controller.close()
