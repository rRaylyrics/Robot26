"""Per-run controls preserve task scope and the physical stop receipt."""
import json
import threading
import urllib.request
from types import SimpleNamespace
from unittest import mock

import pytest

import runtime_authority
from domains import run_control, runtime_ops


def host_for(task_id="current"):
    runtime = runtime_authority.RuntimeCoordinator("current")
    host = SimpleNamespace(
        _state_lock=threading.Lock(), _active={"task_id": task_id},
        _runtime_for_task=lambda task, create=False: runtime,
        _control_normalized_operation=lambda op: op,
        _runtime_persist=mock.Mock(), _stop_payload=mock.Mock(),
        _terminate_payload=mock.Mock(),
    )
    host._stop_payload.return_value = {"ok": True, "pending": True, "terminal": False}
    host._terminate_payload.return_value = ({"ok": True, "terminating": True}, 200)
    return host, runtime


@pytest.mark.parametrize("wait_s", [None, 0, 5])
@pytest.mark.parametrize("receipt", [
    {"ok": True, "pending": True, "terminal": False, "safe_stop": {"ok": None}},
    {"ok": True, "pending": False, "terminal": True, "safe_stop": {"ok": True}},
])
def test_runtime_stop_keeps_dictionary_receipt_and_task_scope(monkeypatch, receipt, wait_s):
    host, runtime = host_for()
    host._stop_payload.return_value = receipt
    monkeypatch.setattr(runtime_ops, "_srv", lambda: host)
    monkeypatch.setattr(runtime_ops, "_runtime_legacy_effects", lambda *args: [])
    payload, status = runtime_ops._runtime_operation_payload_locked(
        "current", "stop", {"expected_revision": runtime.snapshot().revision,
                            "reason": "stop this run", "wait_s": wait_s})
    assert status == 200, payload
    assert payload["legacy"] == receipt
    assert payload["legacy"]["terminal"] is receipt["terminal"]
    host._stop_payload.assert_called_once_with(
        "stop this run", task_id="current", wait_s=wait_s)
    host._runtime_persist.assert_called_once_with("current", runtime)


@pytest.mark.parametrize("code,status", [("stop_scope_expired", 409), ("stop_unconfirmed", 503)])
def test_runtime_stop_failure_is_not_reported_as_success(monkeypatch, code, status):
    host, runtime = host_for()
    receipt = {"ok": False, "pending": False, "terminal": False,
               "code": code, "error": "stop not confirmed", "dispatched": False}
    host._stop_payload.return_value = receipt
    monkeypatch.setattr(runtime_ops, "_srv", lambda: host)
    monkeypatch.setattr(runtime_ops, "_runtime_legacy_effects", lambda *args: [])
    payload, response_status = runtime_ops._runtime_operation_payload_locked(
        "current", "stop", {"expected_revision": runtime.snapshot().revision})
    assert response_status == status, payload
    assert payload["ok"] is False
    assert payload["legacy"] == receipt
    assert payload["code"] == code
    host._runtime_persist.assert_called_once_with("current", runtime)


@pytest.mark.parametrize("operation", ["stop", "terminate"])
def test_historical_runtime_control_does_not_touch_current_run(monkeypatch, operation):
    host, runtime = host_for(task_id="new-task")
    revision = runtime.snapshot().revision
    monkeypatch.setattr(runtime_ops, "_srv", lambda: host)
    monkeypatch.setattr(runtime_ops, "_runtime_legacy_effects", lambda *args: [])
    payload, status = runtime_ops._runtime_operation_payload_locked(
        "current", operation, {"expected_revision": revision})
    assert status == 409
    assert payload["ok"] is False
    host._stop_payload.assert_not_called()
    host._terminate_payload.assert_not_called()
    host._runtime_persist.assert_not_called()
    assert runtime.snapshot().revision == revision


def test_runtime_bounded_stop_waits_for_terminal_device_receipt(monkeypatch):
    host, runtime = host_for()
    host._stop_payload.return_value = {
        "ok": True, "pending": False, "terminal": True,
        "phases_ms": {"runtime_stop_rpc": 154, "terminal_proof_total": 33}}
    monkeypatch.setattr(runtime_ops, "_srv", lambda: host)
    monkeypatch.setattr(runtime_ops, "_runtime_legacy_effects", lambda *args: [])
    payload, status = runtime_ops._runtime_operation_payload_locked(
        "current", "stop", {"expected_revision": runtime.snapshot().revision,
                            "wait_s": 10})
    assert status == 200 and payload["legacy"]["terminal"] is True
    host._stop_payload.assert_called_once_with("stop", task_id="current", wait_s=10)


def test_runtime_terminate_forwards_expected_task(monkeypatch):
    host, runtime = host_for()
    host._terminate_payload.return_value = ({"ok": True, "terminating": True}, 200)
    monkeypatch.setattr(runtime_ops, "_srv", lambda: host)
    monkeypatch.setattr(runtime_ops, "_runtime_legacy_effects", lambda *args: [])
    payload, status = runtime_ops._runtime_operation_payload_locked(
        "current", "terminate", {"expected_revision": runtime.snapshot().revision})
    assert status == 200, payload
    host._terminate_payload.assert_called_once_with("terminate", expected_task_id="current")


def test_bounded_observe_stop_uses_current_idle_scope_without_worker_reservation(
        monkeypatch, tmp_path):
    """Observe has no worker reservation, but still needs physical stop+idle."""
    calls = []

    def prepare(address, reason, *, reservation, require_reservation, timeout):
        calls.append((address, reservation, require_reservation))
        return lambda: {'ok': True, 'elapsed_ms': 12}

    service = SimpleNamespace(
        gateway=SimpleNamespace(
            prepare_stop=prepare,
            snapshot=lambda address: {'owner': None, 'reservation': None,
                                      'blocked': ''}),
        task_owner=lambda task: 'observe-credential-without-device-reservation')
    host = SimpleNamespace(
        _state_lock=threading.Lock(),
        _active={'task_id': 'observe', 'execution_scheme': 'observe'},
        _system0_motion_addr=lambda: 'robot:1', _command_service=service,
        _sentinel_file=lambda kind, task: str(tmp_path / 'stop'),
        _emit_system_event=lambda *args, **kw: None)
    monkeypatch.setattr(run_control, '_srv', lambda: host)
    receipt = run_control._stop_payload('operator stop', task_id='observe', wait_s=5)
    assert receipt['ok'] is True and receipt['terminal'] is True
    assert calls == [('robot:1', 'observe-credential-without-device-reservation', False)]


def test_observe_stop_does_not_ignore_existing_device_reservation(
        monkeypatch, tmp_path):
    calls = []

    def prepare(address, reason, *, reservation, require_reservation, timeout):
        calls.append(require_reservation)
        return lambda: {'ok': False, 'skipped': True, 'error': 'stop_scope_expired'}

    service = SimpleNamespace(
        gateway=SimpleNamespace(
            prepare_stop=prepare,
            snapshot=lambda address: {'owner': None, 'reservation': 'other',
                                      'blocked': ''}),
        task_owner=lambda task: None)
    host = SimpleNamespace(
        _state_lock=threading.Lock(),
        _active={'task_id': 'observe', 'execution_scheme': 'observe'},
        _system0_motion_addr=lambda: 'robot:1', _command_service=service,
        _sentinel_file=lambda kind, task: str(tmp_path / 'stop'),
        _emit_system_event=lambda *args, **kw: None)
    monkeypatch.setattr(run_control, '_srv', lambda: host)
    receipt = run_control._stop_payload('operator stop', task_id='observe', wait_s=5)
    assert receipt['terminal'] is False and receipt['ok'] is False
    assert calls == [True]


@pytest.mark.parametrize("mode", ["background", "bounded", "legacy_sync"])
@pytest.mark.parametrize("gateway_present", [True, False])
@pytest.mark.parametrize("active_task", ["new-task", None])
def test_expired_scoped_stop_never_resolves_or_dispatches_current_target(
        monkeypatch, tmp_path, mode, gateway_present, active_task):
    host = SimpleNamespace(
        _state_lock=threading.Lock(), _stop_epoch=17,
        _active={"task_id": active_task},
        _system0_motion_addr=mock.Mock(side_effect=AssertionError("retargeted new run")),
        _command_service=mock.Mock() if gateway_present else None,
        _motion_safe_stop=mock.Mock(),
        _sentinel_file=mock.Mock(return_value=str(tmp_path / "old-task-stop")),
        _emit_system_event=mock.Mock(),
    )
    monkeypatch.setattr(run_control, "_srv", lambda: host)
    receipt = run_control._stop_payload(
        "late stop", task_id="old-task", wait_s=1 if mode == "bounded" else None,
        wait_safe_stop=mode == "legacy_sync")
    assert receipt["ok"] is False
    assert receipt["code"] == "stop_scope_expired"
    assert receipt["dispatched"] is False and receipt["terminal"] is False
    assert host._stop_epoch == 17
    host._system0_motion_addr.assert_not_called()
    host._sentinel_file.assert_not_called()
    host._motion_safe_stop.assert_not_called()
    if gateway_present:
        assert host._command_service.mock_calls == []


def test_stale_authority_rejects_before_stop_dispatch(monkeypatch):
    host, runtime = host_for()
    runtime.takeover(reason="operator owns run")
    monkeypatch.setattr(runtime_ops, "_srv", lambda: host)
    payload, status = runtime_ops._runtime_operation_payload_locked(
        "current", "stop", {"expected_revision": runtime.snapshot().revision,
                            "source": "ai", "authority_epoch": 0})
    assert status == 409 and payload["ok"] is False
    host._stop_payload.assert_not_called()


def test_api_v1_stop_returns_scoped_pending_receipt_over_http(monkeypatch):
    import server
    from client.http_api import create_server

    runtime = runtime_authority.RuntimeCoordinator("current")
    stop = mock.Mock(return_value={"ok": True, "pending": True, "terminal": False,
                                   "safe_stop": {"ok": None, "pending": True}})
    monkeypatch.setattr(server, "_active", {"task_id": "current"})
    monkeypatch.setattr(server, "_runtime_for_task", lambda *a, **k: runtime)
    monkeypatch.setattr(server, "_runtime_persist", mock.Mock())
    monkeypatch.setattr(server, "_stop_payload", stop)
    monkeypatch.setattr(runtime_ops, "_runtime_legacy_effects", lambda *args: [])
    monkeypatch.setattr(server.Handler, "log_message", lambda *args: None)
    httpd = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_port}/api/v1/runs/current/stop",
            data=json.dumps({"expected_revision": runtime.snapshot().revision}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.load(response)
            assert response.status == 200
        assert payload["ok"] is True
        assert payload["legacy"]["pending"] is True
        assert payload["legacy"]["terminal"] is False
        stop.assert_called_once_with("stop", task_id="current", wait_s=None)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
