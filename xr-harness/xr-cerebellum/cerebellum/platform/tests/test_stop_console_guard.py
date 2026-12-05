"""Console safety-stop must not queue behind the run-domain execute lock."""
from __future__ import annotations

import contextlib
import pathlib
import sys
from types import SimpleNamespace
from unittest import mock

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import client.runtime as runtime  # noqa: E402
from domains import run_control  # noqa: E402


def test_console_stop_bypasses_run_guard_and_forwards_wait_s():
    seen = {}

    def stop_request(body):
        seen.update(body)
        return {"ok": True, "terminal": True, "pending": False}, 200

    with mock.patch.object(runtime, "Handler",
                           SimpleNamespace(_strip_api_prefix=lambda p: p),
                           create=True), \
            mock.patch.object(runtime, "_stop_request_payload", stop_request), \
            mock.patch.object(runtime.control_plane, "request_guard",
                              side_effect=AssertionError("stop must not take the run RLock")):
        result = runtime._control_command_dispatch({
            "action": "stop", "body": {"wait_s": 2, "reason": "console stop"}})

    assert result["status"] == 200
    assert result["body"]["terminal"] is True
    assert seen == {"wait_s": 2, "reason": "console stop"}


def test_console_pause_keeps_the_run_guard():
    called = []

    @contextlib.contextmanager
    def guard(*args, **kwargs):
        called.append((args, kwargs))
        yield

    with mock.patch.object(runtime, "Handler",
                           SimpleNamespace(_strip_api_prefix=lambda p: p),
                           create=True), \
            mock.patch.object(runtime.control_plane, "request_guard", guard), \
            mock.patch.object(runtime, "_pause_payload",
                              return_value=({"ok": True, "paused": True}, 200)):
        result = runtime._control_command_dispatch({"action": "pause"})

    assert result["status"] == 200
    assert called, "non-safety console commands must stay guarded"


def test_stop_request_payload_shares_bounded_wait_parsing():
    calls = []

    def stop_payload(reason, **kwargs):
        calls.append((reason, kwargs))
        return {"ok": True, "terminal": True, "pending": False}

    with mock.patch.object(run_control, "_stop_payload", stop_payload):
        payload, code = run_control._stop_request_payload(
            {"reason": "rest stop", "wait_s": 2})
        assert code == 200 and payload["terminal"] is True
        assert calls[-1] == ("rest stop", {"wait_s": 2.0})

        run_control._stop_request_payload({"reason": "fast stop"})
        assert calls[-1] == ("fast stop", {})

        bad, code = run_control._stop_request_payload({"wait_s": "not-a-number"})
        assert code == 400
        assert bad["code"] == "invalid_argument"
        assert bad["request_id"].startswith("stop-")


def test_rest_stop_route_uses_shared_wait_parser(monkeypatch):
    import routes.run_control_mixin as mixin

    captured = {}

    class Handler(mixin.RunControlMixin):
        def _send(self, code, payload):
            captured.update({"code": code, "payload": payload})

    fake = SimpleNamespace(
        _stop_request_payload=lambda body: ({"ok": True, "wait_s": body.get("wait_s")}, 200))
    monkeypatch.setattr(mixin, "_srv", lambda: fake)
    handled = Handler()._post_run_control(
        "/stop", {"wait_s": 2, "reason": "rest stop"}, False)
    assert handled is True
    assert captured == {"code": 200,
                        "payload": {"ok": True, "wait_s": 2}}
