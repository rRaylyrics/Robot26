"""A shifted model grid must retain absolute command and remaining-time meaning."""
import threading

import grpc
import pytest

from test_rtc_dense_prefix_integration import (
    Desktop, LocalRuntime, RecordingMockBackend, RapTransport,
    _controller, _pred, _record_submits, _result, _session, _wait,
)


def test_nonzero_origin_keeps_future_commands_and_remaining_count(tmp_path):
    backend = RecordingMockBackend(block_at=35)
    controller = _controller(tmp_path, backend)
    server = LocalRuntime(Desktop(controller))
    channel = grpc.insecure_channel(server.start())
    transport = RapTransport(channel)
    session = _session(transport, lambda *a, **k: None)
    calls = _record_submits(transport)
    thread = None
    errors = []
    try:
        pred = _pred(25)
        session.submit_and_wait(_result(pred), "A")
        assert backend.blocked.wait(3)
        context = dict(session_id=session.session_id(),
                       source_request_id=session._plan["request_id"],
                       origin=24, observation_published_steps=24, prefix_steps=12)
        def replace():
            try:
                session.submit_and_wait(_result(pred[8:], context=context, delay=4), "B")
            except BaseException as exc:
                errors.append(exc)
        thread = threading.Thread(target=replace)
        thread.start()
        assert _wait(lambda: server.runtime.active.context.superseded.is_set())
        backend.release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert errors == []
        ack = calls[-1][2]
        assert ack["load_published_steps"] == 34
        assert ack["accepted_start"] == 11
        assert ack["accepted_end"] == 49
        assert backend.arm_commands[35][0][0] == pytest.approx(35 * .01 / 3)
        assert backend.begin_calls == 1 and backend.end_calls == 0
        status = transport.get_rtc_state(session.session_id())
        assert status["remaining_steps"] == max(0, 24 + 48 - status["published_steps"])
    finally:
        backend.release.set()
        if thread is not None:
            thread.join(5)
        session.close()
        transport.close()
        channel.close()
        server.close()
        controller.close()


@pytest.mark.parametrize("dt,interpolation", [(.01, 3), (.005, 4)])
def test_runtime_rejects_timebase_change_before_replacement_load(tmp_path, dt, interpolation):
    backend = RecordingMockBackend(block_at=5)
    controller = _controller(tmp_path, backend)
    server = LocalRuntime(Desktop(controller))
    channel = grpc.insecure_channel(server.start())
    transport = RapTransport(channel)
    session = _session(transport, lambda *a, **k: None)
    thread = None
    replies = []
    try:
        pred = _pred(25)
        session.submit_and_wait(_result(pred), "A")
        assert backend.blocked.wait(3)
        thread = threading.Thread(target=lambda: replies.append(transport.submit_rtc_chunk(
            pred[1:], anchor=pred[0], session_id=session.session_id(), request_id="bad-clock",
            first_chunk=False, origin_published_steps=0, prefix_steps=36,
            control_dt_s=dt, interpolation=interpolation)))
        thread.start()
        assert _wait(lambda: server.runtime.active.context.cancelled.is_set())
        assert not server.runtime.active.context.superseded.is_set()
        backend.release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert replies and not replies[0]["ok"]
        assert "timebase changed" in replies[0]["error"]
        assert _wait(lambda: not backend.control_active)
        assert backend.begin_calls == 1
    finally:
        backend.release.set()
        if thread is not None:
            thread.join(5)
        session.close()
        transport.close()
        channel.close()
        server.close()
        controller.close()
