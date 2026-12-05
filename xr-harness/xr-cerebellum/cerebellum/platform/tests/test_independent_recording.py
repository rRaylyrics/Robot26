"""Independent recording lifecycle and HTTP route ordering (fake recorder)."""
import io
import json
import sys
import threading
from pathlib import Path

import pytest

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import independent_recording  # noqa: E402
import recordings  # noqa: E402


class _Recorder:
    def __init__(self):
        self.stopped = 0

    def metadata(self):
        return {"sample_count": 4, "error_count": 0}

    def stop(self):
        self.stopped += 1
        return self.metadata()


class _Gateway:
    def __init__(self):
        self.observers = []

    def add_action_observer(self, observer):
        self.observers.append(observer)
        return observer

    def remove_action_observer(self, observer):
        if observer in self.observers:
            self.observers.remove(observer)


class _CommandService:
    def __init__(self):
        self.gateway = _Gateway()


class _Registry:
    def __init__(self, connections):
        self.connections = connections
        self.probe_error = None

    def probe(self, connection, fetch_descriptor):
        if self.probe_error:
            raise self.probe_error
        return {
            "descriptor": {
                "runtime_id": "runtime-" + str(connection.get("id")),
                "kind": "robot",
                "native_view": {"devices": []},
                "rap_capabilities": [],
            }
        }


class _Server:
    def __init__(self, endpoint="127.0.0.1:9000", active=None, gateway=False,
                 registry=None, default_machine=None, default_error=None):
        self.endpoint = endpoint
        self._active = active or {}
        self._command_service = _CommandService() if gateway else None
        self.SYSTEM0_REGISTRY = registry
        self._default_machine = default_machine
        self._default_error = default_error

    def _system0_motion_addr(self):
        return self.endpoint

    def _system0_media_stream_base(self):
        return ""

    def _system0_selected_id(self):
        return "legacy-machine"

    def _native_context_default_machine_id(self):
        if self._default_error:
            raise self._default_error
        return self._default_machine


@pytest.fixture
def fake_recording(tmp_path, monkeypatch):
    state = {"start_calls": [], "freeze_calls": 0, "finish_calls": 0,
             "finish_error": None, "manifest": None}

    def start(**kwargs):
        state["start_calls"].append(kwargs)
        task_id = kwargs["task_id"]
        package = tmp_path / task_id
        package.mkdir()
        return {
            "task_id": task_id,
            "package_dir": str(package),
            "started_ms": 1234567890,
            "motion_addr": kwargs.get("motion_addr"),
            "platform_recorder": _Recorder(),
            "record_skip": {},
        }

    def freeze(ctx):
        state["freeze_calls"] += 1
        return 1234569000

    def finish(ctx, *args, **kwargs):
        state["finish_calls"] += 1
        if state["finish_error"]:
            raise state["finish_error"]
        manifest = {"status": "ready", "errors": [],
                    "replay": {"samples": 7},
                    "platform_recording": {"sample_count": 7}}
        state["manifest"] = manifest
        Path(ctx["package_dir"], "manifest.json").write_text(
            json.dumps(manifest))
        return manifest

    def read_manifest(package_dir):
        return state["manifest"] or {"status": "recording"}

    monkeypatch.setattr(recordings, "_recording_start", start)
    monkeypatch.setattr(recordings, "_recording_freeze", freeze)
    monkeypatch.setattr(recordings, "_recording_finish", finish)
    monkeypatch.setattr(recordings, "_recording_manifest", read_manifest)
    return state


def _manager(server, monkeypatch):
    monkeypatch.setattr(independent_recording, "_srv", lambda: server)
    return independent_recording.IndependentRecordingManager()


def test_inactive_status_is_deterministic(monkeypatch):
    _manager(_Server(), monkeypatch)
    payload, code = independent_recording.status_payload()
    assert code == 200
    session = payload["session"]
    assert payload["active"] is False
    assert session["active"] is False
    assert session["session_id"] is None
    assert session["artifact_url"] is None
    assert session["finalizing"] is False
    assert session["skip_action_wait"] is False


def test_skip_true_requires_gateway_before_starting(fake_recording, monkeypatch):
    manager = _manager(_Server(), monkeypatch)
    payload, code = manager.start({"skip_action_wait": True})
    assert code == 409
    assert payload["code"] == "observer_unavailable"
    assert fake_recording["start_calls"] == []
    assert manager.status()["ok"] is True


def test_skip_true_starts_action_buffer_and_attaches_observer(
        fake_recording, monkeypatch):
    server = _Server(gateway=True)
    manager = _manager(server, monkeypatch)
    payload, code = manager.start({"skip_action_wait": True})
    assert code == 200
    session = payload["session"]
    assert session["skip_action_wait"] is True
    assert session["degraded"] is True
    assert session["physical_motion_detected"] is False
    assert len(server._command_service.gateway.observers) == 1
    started = fake_recording["start_calls"][0]
    assert started["record_skip"] == {"vla_wait": True}
    assert started["action_buffer"] is not None
    manager.stop({"session_id": session["session_id"]})
    manager.wait_for_finalize(timeout=3.0)
    assert server._command_service.gateway.observers == []


def test_continuous_start_status_stop_and_artifact(fake_recording, monkeypatch):
    server = _Server()
    manager = _manager(server, monkeypatch)
    payload, code = manager.start({"skip_action_wait": False, "name": "agent-a"})
    assert code == 200
    session = payload["session"]
    assert session["active"] is True
    assert session["skip_action_wait"] is False
    assert session["endpoint"] == server.endpoint
    assert session["samples"] == 4
    assert len(fake_recording["start_calls"]) == 1
    started = fake_recording["start_calls"][0]
    assert started["record_video"] is True
    assert started["capture_replay"] is False
    assert started["motion_addr"] == server.endpoint
    assert started["record_skip"] == {}

    duplicate, code = manager.start({"skip_action_wait": False})
    assert code == 409 and duplicate["code"] == "session_active"
    assert len(fake_recording["start_calls"]) == 1

    wrong, code = manager.stop({"session_id": "rec-00000000-deadbeef"})
    assert code == 409 and wrong["code"] == "stale_session"

    stopped, code = manager.stop({"session_id": session["session_id"]})
    assert code == 200
    assert stopped["session"]["finalizing"] is True
    assert stopped["session"]["active"] is False
    manager.wait_for_finalize(timeout=3.0)
    final = manager.status()["session"]
    assert final["active"] is False
    assert final["finalizing"] is False
    assert final["state"] == "ready"
    assert final["artifact_url"].endswith("/download")
    assert final["samples"] == 7
    assert fake_recording["finish_calls"] == 1

    again, code = manager.stop({})
    assert code == 200 and again["stopped"] is True
    assert fake_recording["finish_calls"] == 1

    # A completed session no longer blocks the next independent start.
    restarted, code = manager.start({"skip_action_wait": False})
    assert code == 200
    assert restarted["session"]["active"] is True
    assert len(fake_recording["start_calls"]) == 2
    manager.stop({"session_id": restarted["session"]["session_id"]})
    manager.wait_for_finalize(timeout=3.0)


def test_active_run_does_not_block_independent_capture(fake_recording, monkeypatch):
    manager = _manager(_Server(active={"task_id": "run-1"}), monkeypatch)
    payload, code = manager.start({"skip_action_wait": False})
    assert code == 200
    assert payload["session"]["active"] is True
    manager.stop({})
    manager.wait_for_finalize(timeout=3.0)


def test_missing_endpoint_is_rejected(fake_recording, monkeypatch):
    manager = _manager(_Server(endpoint=""), monkeypatch)
    payload, code = manager.start({"skip_action_wait": False})
    assert code == 409 and payload["code"] == "no_registered_endpoint"


def test_invalid_skip_type_is_rejected(fake_recording, monkeypatch):
    manager = _manager(_Server(), monkeypatch)
    payload, code = manager.start({"skip_action_wait": "yes"})
    assert code == 400 and payload["code"] == "invalid_argument"
    assert fake_recording["start_calls"] == []


def test_start_failure_clears_starting_and_is_observable(monkeypatch):
    manager = _manager(_Server(), monkeypatch)
    monkeypatch.setattr(
        recordings, "_recording_start",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("obs unavailable")))
    payload, code = manager.start({"skip_action_wait": False})
    assert code == 503 and payload["code"] == "start_failed"
    assert manager._starting is None
    assert manager._session is None
    status = manager.status()["session"]
    assert status["active"] is False
    assert status["state"] == "error"
    assert "obs unavailable" in status["error"]


def test_name_validation(fake_recording, monkeypatch):
    manager = _manager(_Server(), monkeypatch)
    payload, code = manager.start({"skip_action_wait": False, "name": "../evil"})
    assert code == 400 and payload["code"] == "invalid_argument"
    assert fake_recording["start_calls"] == []


def test_active_selection_change_does_not_drift_pinned_target(fake_recording, monkeypatch):
    server = _Server(endpoint="127.0.0.1:9000")
    manager = _manager(server, monkeypatch)
    payload, _ = manager.start({"skip_action_wait": False})
    sid = payload["session"]["session_id"]
    pinned = payload["session"]["target"]
    server.endpoint = "127.0.0.1:9001"
    status = manager.status()["session"]
    assert status["active"] is True
    assert status["target"] == pinned
    assert status["target"]["rap_addr"] == "127.0.0.1:9000"
    assert status["degraded"] is False
    stopped, code = manager.stop({"session_id": sid})
    assert code == 200
    manager.wait_for_finalize(timeout=3.0)
    assert manager.status()["session"]["state"] == "ready"


def test_recorder_health_marks_degraded(fake_recording, monkeypatch):
    class BadRecorder(_Recorder):
        def metadata(self):
            return {"sample_count": 2, "error_count": 1,
                    "last_error": "camera gap"}
    original = recordings._recording_start

    def start(**kwargs):
        ctx = original(**kwargs)
        ctx["platform_recorder"] = BadRecorder()
        return ctx
    monkeypatch.setattr(recordings, "_recording_start", start)
    manager = _manager(_Server(), monkeypatch)
    payload, code = manager.start({"skip_action_wait": False})
    assert code == 200
    session = payload["session"]
    assert session["degraded"] is True
    assert session["error"] == "camera gap"
    manager.stop({})
    manager.wait_for_finalize(timeout=3.0)


def test_finalize_failure_is_recorded_and_does_not_leak(fake_recording, monkeypatch):
    fake_recording["finish_error"] = RuntimeError("encode exploded")
    manager = _manager(_Server(), monkeypatch)
    payload, _ = manager.start({"skip_action_wait": False})
    sid = payload["session"]["session_id"]
    manager.stop({"session_id": sid})
    manager.wait_for_finalize(timeout=3.0)
    status = manager.status()["session"]
    assert status["state"] == "error"
    assert "encode exploded" in status["error"]
    assert status["active"] is False
    assert status["finalizing"] is False


def test_real_recording_finish_no_frames_reaches_ready(tmp_path):
    package = tmp_path / "rec-real"
    package.mkdir()
    (package / "manifest.json").write_text(json.dumps({
        "schema_version": 1, "task_id": "rec-real", "status": "recording",
        "recording": True, "record_video": False,
    }))

    class Recorder:
        def freeze(self):
            return {"freeze_ms": 1234569000}

        def finish(self):
            root = package / ".platform_capture" / "samples"
            root.mkdir(parents=True, exist_ok=True)
            return {"sample_root": str(root),
                    "sample_count": 0, "worker_stopped": True,
                    "committed_samples": [],
                    "action_capture": {
                        "physical_motion_detected": False,
                        "evidence_kind": "chunk_window",
                        "degraded": True,
                        "truncated": False,
                        "output_timeline": {"removed_ranges": []},
                    }}

    ctx = {
        "task_id": "rec-real", "package_dir": str(package),
        "started_ms": 1234567890, "record_video": False,
        "record_skip": {"vla_wait": True}, "platform_capture": False,
        "platform_recorder": Recorder(), "recording_generation": "",
    }
    recordings._recording_freeze(ctx)
    manifest = recordings._recording_finish(
        ctx, None, None, None, 0, lambda _task_id: {})
    assert manifest["status"] == "ready"
    assert manifest["duration_s"] >= 0
    assert manifest["action_execution"]["physical_motion_detected"] is False
    assert ctx["record_skip_windows"]["source"] == "action_gate"
    assert (package / "manifest.json").is_file()
    assert (package / "state.json").is_file()


def _target_server(**kwargs):
    registry = kwargs.pop("registry", None) or _Registry({
        "m1": {"id": "m1", "motion_addr": "10.0.0.1:9000",
               "media_stream_base": "http://media.example/live"},
        "m2": {"id": "m2", "motion_addr": "10.0.0.2:9000"},
    })
    server = _Server(registry=registry, **kwargs)
    server._system0 = {"system0": "legacy-machine", "slave": {"system0": "m1"}}
    return server, registry


def test_default_recording_pins_actual_slave_identity_with_its_endpoint(fake_recording, monkeypatch):
    server, registry = _target_server()
    server._system0 = {'system0': 'legacy-machine', 'slave': {'system0': 'm1'}}
    server.endpoint = registry.connections['m1']['motion_addr']
    manager = _manager(server, monkeypatch)
    payload, code = manager.start({'skip_action_wait': False})
    assert code == 200
    session = payload['session']
    assert session['machine_id'] == 'm1'
    assert session['target']['runtime_id'] == 'runtime-m1'
    assert session['target_source'] == 'selected_slave'
    assert fake_recording['start_calls'][0]['motion_addr'] == registry.connections['m1']['motion_addr']
    manager.stop({'session_id': session['session_id']})


def test_unbound_recording_does_not_consult_another_legacy_runtime(fake_recording, monkeypatch):
    from unittest.mock import Mock
    from domains import rap
    server = _Server(endpoint='')
    server._system0 = {'system0': 'legacy-machine', 'slave': {'system0': None}}
    manager = _manager(server, monkeypatch)
    fallback = Mock(return_value={'motion_addr': '10.0.0.99:9000'})
    monkeypatch.setattr(rap, '_select_runtime', fallback)
    result, code = manager.start({'skip_action_wait': False})
    assert code == 409 and result['code'] == 'no_registered_endpoint'
    fallback.assert_not_called()
    assert not fake_recording['start_calls']


def test_matching_machine_assertion_pins_system0_target_and_source(fake_recording, monkeypatch):
    server, registry = _target_server(gateway=True)
    manager = _manager(server, monkeypatch)
    payload, code = manager.start({
        "skip_action_wait": True, "machine_id": "m1"})
    assert code == 200
    session = payload["session"]
    assert session["machine_id"] == "m1"
    assert session["target"]["machine_id"] == "m1"
    assert session["target"]["rap_addr"] == "10.0.0.1:9000"
    assert session["target"]["media_declared"] is True
    assert session["pin"]["machine_id"] == "m1"
    assert session["target_source"] == "selected_slave"
    started = fake_recording["start_calls"][0]
    assert started["motion_addr"] == "10.0.0.1:9000"
    assert started["media_stream_base"] == "http://media.example/live"

    # Cached pin: a later registry outage does not prevent status/stop.
    registry.probe_error = RuntimeError("offline")
    status = manager.status(machine_id="m1")["session"]
    assert status["active"] is True
    assert status["target"]["machine_id"] == "m1"
    bad_active, code = manager.start(
        {"skip_action_wait": False, "machine_id": None})
    assert code == 400 and bad_active["code"] == "invalid_machine_id"
    bad_status, code = manager.status(machine_id="")
    assert code == 400 and bad_status["code"] == "invalid_machine_id"
    bad_stop, code = manager.stop({"session_id": session["session_id"],
                                   "machine_id": None})
    assert code == 400 and bad_stop["code"] == "invalid_machine_id"
    assert manager.status()["session"]["active"] is True
    wrong, code = manager.stop({"session_id": session["session_id"],
                                "machine_id": "m2"})
    assert code == 409 and wrong["code"] == "target_mismatch"
    stopped, code = manager.stop({"session_id": session["session_id"],
                                  "machine_id": "m1"})
    assert code == 200
    manager.wait_for_finalize(timeout=3.0)


def test_system0_slave_overrides_unrelated_native_default_without_home_requirement(
        fake_recording, monkeypatch):
    server, _registry = _target_server(default_machine="m2")
    manager = _manager(server, monkeypatch)
    payload, code = manager.start({"skip_action_wait": False})
    assert code == 200
    assert payload["session"]["target_source"] == "selected_slave"
    assert payload["session"]["target"]["machine_id"] == "m1"
    assert payload["session"]["target"]["home_declared"] is False
    manager.stop({})
    manager.wait_for_finalize(timeout=3.0)


def test_bad_unknown_unavailable_and_default_failure_do_not_fall_back(
        fake_recording, monkeypatch):
    server, registry = _target_server()
    manager = _manager(server, monkeypatch)
    for bad in (None, "", 123):
        payload, code = manager.start({
            "skip_action_wait": False, "machine_id": bad})
        assert code == 400 and payload["code"] == "invalid_machine_id"
    payload, code = manager.start({
        "skip_action_wait": False, "machine_id": "missing"})
    assert code == 409 and payload["code"] == "system0_target_mismatch"
    registry.probe_error = RuntimeError("offline")
    payload, code = manager.start({
        "skip_action_wait": False, "machine_id": "m1"})
    assert code == 503 and payload["code"] == "source_unavailable"
    assert fake_recording["start_calls"] == []

    server2 = _Server(default_error=RuntimeError("bad config"))
    manager2 = _manager(server2, monkeypatch)
    payload, code = manager2.start({"skip_action_wait": False})
    assert code == 200 and payload["session"]["target_source"] == "legacy"
    manager2.stop({})
    manager2.wait_for_finalize(timeout=3.0)


def test_missing_id_uses_legacy_selected(fake_recording, monkeypatch):
    manager = _manager(_Server(), monkeypatch)
    payload, code = manager.start({"skip_action_wait": False})
    assert code == 200
    assert payload["session"]["target_source"] == "legacy"
    assert payload["session"]["target"]["rap_addr"] == "127.0.0.1:9000"
    manager.stop({})
    manager.wait_for_finalize(timeout=3.0)


class _FakeGet:
    def __init__(self, path):
        self.path = path
        self.responses = []

    def _strip_api_prefix(self, path):
        return path

    def _get_api_v1(self, path, query):
        return False

    def _send(self, code, payload):
        self.responses.append((code, payload))

    def _serve_static(self, path):
        return False


def _fake_get_server(monkeypatch):
    class Server:
        _control_ws_relay = lambda self, handler, path, query: False
        _xrh_ws_relay = lambda self, handler, path, query: False
        _proxy_brain = lambda self, handler, method, path, query: False

        def _recording_asset(self, path):
            return "error", (404, {"error": "asset"})

    import routes.get_dispatch_mixin as gdm
    monkeypatch.setattr(gdm, "_srv", lambda: Server())
    return Server


def test_get_exact_independent_route_precedes_download_wildcard(
        fake_recording, monkeypatch):
    from routes.get_dispatch_mixin import GetDispatchMixin

    _fake_get_server(monkeypatch)
    calls = []
    original_status = independent_recording.status_payload

    def status(machine_id=None):
        calls.append(machine_id)
        return original_status(machine_id=machine_id)

    monkeypatch.setattr(independent_recording, "status_payload", status)
    handler = _FakeGet("/recordings/independent")
    GetDispatchMixin.do_GET(handler)
    assert handler.responses[0][0] == 200
    assert handler.responses[0][1]["session"]["active"] is False
    handler = _FakeGet("/recordings/independent?machine_id=m1")
    GetDispatchMixin.do_GET(handler)
    assert calls == [None, "m1"]
    assert handler.responses[0][0] == 200

    # The wildcard must still serve package assets, not the status payload.
    handler = _FakeGet("/recordings/task-1/download")
    GetDispatchMixin.do_GET(handler)
    assert handler.responses == [(404, {"error": "asset"})]


def test_post_exact_independent_routes_are_reached(monkeypatch):
    from routes.post_dispatch_mixin import PostDispatchMixin

    calls = []

    def start(body, actor=""):
        calls.append(("start", body, actor))
        return {"ok": True, "session": {"active": True}}, 200

    def stop(body, actor=""):
        calls.append(("stop", body, actor))
        return {"ok": True, "stopped": True}, 200

    class Server:
        _proxy_brain = lambda self, handler, method, path, query: False
        _recording_asset = lambda self, path: (None, None)

    import routes.post_dispatch_mixin as pdm
    monkeypatch.setattr(pdm, "_srv", lambda: Server())
    monkeypatch.setattr(independent_recording, "start_session", start)
    monkeypatch.setattr(independent_recording, "stop_session", stop)

    body = b'{"skip_action_wait": false}'
    handler = PostDispatchMixin()
    handler.headers = {"Content-Length": str(len(body)),
                       "X-Control-Actor": "agent"}
    handler.rfile = io.BytesIO(body)
    handler.path = "/recordings/independent/start"
    handler._send = lambda code, payload: calls.append(("send", code, payload))
    handler._strip_api_prefix = lambda path: path
    handler._do_POST_unlocked()
    assert calls[0][0] == "start"
    assert calls[0][1] == {"skip_action_wait": False}
    assert calls[1][0] == "send" and calls[1][1] == 200

    stop_body = b'{"session_id": "rec-00000000-deadbeef"}'
    handler.headers = {"Content-Length": str(len(stop_body)),
                       "X-Control-Actor": "agent"}
    handler.rfile = io.BytesIO(stop_body)
    handler.path = "/recordings/independent/stop"
    handler._do_POST_unlocked()
    assert calls[2][0] == "stop"
    assert calls[2][1] == {"session_id": "rec-00000000-deadbeef"}
    assert calls[3][0] == "send" and calls[3][1] == 200


def test_independent_recording_cannot_override_selected_system0(fake_recording, monkeypatch):
    server, _ = _target_server(default_machine='m2')
    manager = _manager(server, monkeypatch)
    payload, code = manager.start({'skip_action_wait': False, 'machine_id': 'm2'})
    assert code == 409 and payload['code'] == 'system0_target_mismatch'
    assert payload['machine_id'] == 'm1'
    assert not fake_recording['start_calls']
    accepted, code = manager.start({'skip_action_wait': False})
    assert code == 200 and accepted['session']['machine_id'] == 'm1'
    server._system0['slave']['system0'] = 'm2'
    assert manager.status()['session']['machine_id'] == 'm1'
    manager.stop({})
    manager.wait_for_finalize(timeout=3.0)
    accepted, code = manager.start({'skip_action_wait': False})
    assert code == 200 and accepted['session']['machine_id'] == 'm2'
    manager.stop({})
    manager.wait_for_finalize(timeout=3.0)
