"""Public goal API lifecycle, native submission fences and structured plan evidence."""
import contextlib
import io
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import plan
import server
from client.http_api import create_server
from data_sources import json_store
from domains import agent_runs
from domains.agent_run_planner import Model, PlanningError, parse_response, plan_goal
from watcher.judge_text_mixin import JudgeTextMixin

TOKEN = b"fixture-token-agent-a"
OTHER = b"fixture-token-agent-b"
MODEL = Model("http://model.invalid/v1", "fixture", "fake-model-key")
BODY = {"goal": "Move the cup to the tray", "profile_id": "bench", "mode": "plan_only"}
STEPS = [
    {"instruction": "Put the cup in the tray", "success_condition": "The cup rests in the tray",
     "effect": {"cup location": "in tray"}},
    {"instruction": "Put the cap on the cup", "success_condition": "The cap is on the cup in the tray",
     "effect": {"cap location": "on cup"}},
]
RESULT = {"ready": True, "evidence": "Cup, cap and tray are visible", "steps": STEPS}


@pytest.fixture
def api(tmp_path, monkeypatch):
    host = SimpleNamespace(
        _state_lock=threading.Lock(), _active={}, _stop_epoch=0,
        _run_file=lambda task_id, name: str(tmp_path / task_id / name),
        _watch_verdict=lambda task_id: None,
        _control_guarded=lambda *args, **kwargs: contextlib.nullcontext(),
        _settings_snapshot=lambda: {"rtc": True, "home_on_stop": True},
        _submit_run_unlocked=Mock(return_value=({"accepted": True}, 202)),
        _stop_payload=Mock(return_value={"ok": True, "terminal": True}),
    )
    profiles = {
        "bench": agent_runs.Profile("robot", TOKEN, MODEL, "wallx", 7, MODEL, MODEL, True),
        "readonly": agent_runs.Profile("robot", OTHER, MODEL),
    }
    service = agent_runs.AgentRuns(host, profiles, tmp_path / "agent.sqlite")
    source = agent_runs.DeviceSource.capture(machine_id="robot", motion_addr="fixture:1",
                                             media_stream_base="", profile={})
    monkeypatch.setattr(service, "observe", lambda *_: (source, None, [], [], time.monotonic()))
    monkeypatch.setattr(service, "generations", lambda *_: [])
    monkeypatch.setattr(agent_runs, "plan_goal", lambda *_: parse_response(RESULT))
    yield service, source
    service.workers.shutdown(wait=True)


def wait_state(service, run_id, expected):
    for _ in range(300):
        job, status = service.get("bench", run_id)
        assert status == 200
        if job["state"] == expected:
            return job
        time.sleep(.01)
    pytest.fail(f"Expected {expected}, got {job}")


def test_http_plan_execute_and_idempotency(api, monkeypatch):
    service, _ = api
    monkeypatch.setattr(agent_runs, "_service", lambda host: service)
    monkeypatch.setattr(server.Handler, "log_message", lambda *args: None)
    with create_server("127.0.0.1", 0) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def request(path, body=None, token=TOKEN, key="example-key"):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                f"http://127.0.0.1:{httpd.server_port}{path}", data=data,
                headers={"Authorization": "Bearer " + token.decode(),
                         "Idempotency-Key": key, "Content-Type": "application/json"})
            try:
                reply = urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                reply = exc
            with reply:
                assert reply.headers["Cache-Control"] == "no-store"
                return json.load(reply), reply.code

        try:
            assert request(agent_runs.PATH, BODY, token=b"bad")[1] == 401
            receipt, code = request(agent_runs.PATH, BODY)
            assert code == 202
            run_id, url = receipt["run_id"], receipt["status_url"]
            assert request(agent_runs.PATH, BODY) == (receipt, 202)
            assert request(agent_runs.PATH, {**BODY, "goal": "Other"})[1] == 409
            assert wait_state(service, run_id, "planned")["plan"]["steps"] == STEPS
            assert request(url)[0]["state"] == "planned"
            assert request(url, token=OTHER)[1] == 404
            assert request(url + "/events")[0]["events"][-1]["kind"] == "planned"
            receipt, status = request(agent_runs.PATH, {**BODY, "rtc": True}, key="plan-with-rtc")
            assert status == 202
            assert "rtc_requested" not in wait_state(service, receipt["run_id"], "planned")
            assert request(agent_runs.PATH, {**BODY, "profile_id": "readonly", "mode": "execute"},
                           token=OTHER)[1] == 403
            service.host._submit_run_unlocked.assert_not_called()

            execute = {**BODY, "mode": "execute"}
            for invalid in (None, 0, "false"):
                error, status = request(agent_runs.PATH, {**execute, "rtc": invalid}, key="execute")
                assert status == 400 and error["code"] == "invalid_rtc"
            receipt, status = request(agent_runs.PATH, {**execute, "rtc": False}, key="execute")
            assert status == 202
            assert request(agent_runs.PATH, {**execute, "rtc": False}, key="execute") == (receipt, 202)
            assert request(agent_runs.PATH, {**execute, "rtc": True}, key="execute")[1] == 409
            assert request(agent_runs.PATH, execute, key="execute")[1] == 409
            wait_state(service, receipt["run_id"], "starting")
            job, status = request(receipt["status_url"])
            assert status == 200 and job["rtc_requested"] is False
            service.host._submit_run_unlocked.assert_called_once()
            assert service.host._submit_run_unlocked.call_args.args[0]["rtc"] is False
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def test_execute_builds_native_plan_and_scoped_stop(api):
    service, source = api
    host = service.host

    def submit(request, *, admission_check, cancelled, **kwargs):
        assert not cancelled()
        admission_check(source)
        assert request["instructions"] == [step["instruction"] for step in STEPS]
        assert request["step_meta"][1]["effect"] == STEPS[1]["effect"]
        assert request["watcher_scheme"] == "link" and request["correction"] is True
        assert request["monitor"] == "mid_term" and request["cycles"] == 7
        assert request["home_on_stop"] is False and kwargs["settings_snapshot"] == {}
        return {"accepted": True}, 202

    host._submit_run_unlocked.side_effect = submit
    receipt, code = service.create("bench", "execute", {**BODY, "mode": "execute"})
    assert code == 202
    run_id = receipt["run_id"]
    wait_state(service, run_id, "starting")
    host._stop_payload.return_value = {"ok": False, "terminal": False, "code": "stop_unconfirmed"}
    result, code = service.stop("bench", run_id)
    assert (result["state"], result["stop_confirmed"], code) == ("stop_unconfirmed", False, 503)
    # For an active native run an unconfirmed stop can be retried.
    path = service.host._run_file(run_id, "run.json")
    Path(path).parent.mkdir()
    json_store.write_json(path, {"status": "running", "startup_state": "ready"})
    host._active["task_id"] = run_id
    host._stop_payload.return_value = {"ok": True, "terminal": True}
    result, code = service.stop("bench", run_id)
    assert (result["state"], result["stop_confirmed"], code) == ("stopped", True, 200)
    host._stop_payload.assert_called_with("agent API stop", task_id=run_id, wait_s=5)


def test_cancel_pending_plan_and_reject_scene_change(api, monkeypatch):
    service, source = api
    entered, release = threading.Event(), threading.Event()

    def slow_plan(*args):
        entered.set()
        assert release.wait(5)
        return parse_response(RESULT)

    monkeypatch.setattr(agent_runs, "plan_goal", slow_plan)
    body = {**BODY, "mode": "execute"}
    receipt, _ = service.create("bench", "cancel", body)
    assert entered.wait(5)
    try:
        result, code = service.stop("bench", receipt["run_id"])
        assert (result["state"], code) == ("cancelled", 200)
    finally:
        release.set()
    replacement = agent_runs.DeviceSource.capture(machine_id="robot", motion_addr="different:2",
                                                  media_stream_base="", profile=source.profile)

    def submit(request, *, admission_check, **kwargs):
        admission_check(replacement)

    service.host._submit_run_unlocked.side_effect = submit
    receipt, _ = service.create("bench", "changed", body)
    assert wait_state(service, receipt["run_id"], "failed")["error"]["code"] == "scene_changed"
    assert service.host._submit_run_unlocked.call_count == 1


def test_cancel_during_admission_is_scoped(api):
    service, source = api
    entered, release = threading.Event(), threading.Event()

    def submit(request, *, admission_check, cancelled, **kwargs):
        admission_check(source)
        entered.set()
        assert release.wait(5) and cancelled()
        return {"accepted": True}, 202  # Published just before cancellation.

    service.host._submit_run_unlocked.side_effect = submit
    receipt, _ = service.create("bench", "late-stop", {**BODY, "mode": "execute"})
    assert entered.wait(5)
    try:
        result, code = service.stop("bench", receipt["run_id"])
        assert (result["state"], code) == ("stopping", 202)
    finally:
        release.set()
    wait_state(service, receipt["run_id"], "stopped")
    service.host._stop_payload.assert_called_once_with(
        "agent API stop", task_id=receipt["run_id"], wait_s=5)


def test_step_evidence_is_applied_only_after_a_close_receipt(tmp_path):
    path = str(tmp_path / "plan.json")
    metadata = [{key: step[key] for key in ("success_condition", "effect")} for step in STEPS]
    document = plan.create(path, "cup", [step["instruction"] for step in STEPS], True,
                           step_meta=plan.validate_step_meta(metadata, len(STEPS)))
    judge = JudgeTextMixin()
    assert "The cup rests in the tray" in judge._plan_evidence_context(document)
    assert plan.confirmed_effects(document) == {}
    plan.close_step(path, document, "complete", advance=True)
    assert plan.confirmed_effects(document) == {"cup location": "in tray"}
    assert "The cap is on the cup in the tray" in judge._plan_evidence_context(document)
    assert "in tray" in judge._plan_evidence_context(document)
    plan.edit(document, "update", instruction="Pick up the cap")
    assert "success_condition" not in document["steps"][1]
    assert "effect" not in document["steps"][1]


@pytest.mark.parametrize("thinking", [None, False])
def test_planner_calls_provider_once_with_images(monkeypatch, thinking):
    requests = []

    def open_request(request, *, timeout):
        requests.append(request)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(RESULT)}}]}).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    configured = Model(MODEL.base_url, MODEL.model, MODEL.key, thinking=thinking)
    result = plan_goal(configured, BODY["goal"], [{"stream_id": "front", "media_type": "image/jpeg", "base64": "abc"}])
    assert result["steps"] == STEPS
    assert len(requests) == 1 and requests[0].full_url.endswith("/v1/chat/completions")
    assert requests[0].get_header("Authorization") == "Bearer fake-model-key"
    wire = json.loads(requests[0].data)
    assert wire["store"] is False
    if thinking is None:
        assert "thinking" not in wire and "chat_template_kwargs" not in wire
    else:
        assert wire["thinking"] == {"type": "disabled"}
        assert wire["chat_template_kwargs"] == {"thinking": False}
    assert wire["messages"][1]["content"][-1]["image_url"]["url"] == "data:image/jpeg;base64,abc"


def test_garment_plan_passes_fold_and_sort_evidence_to_watcher(monkeypatch, tmp_path):
    goal = "把条纹茶巾对折，放到装其他条纹茶巾的绿色托盘里。"
    fold = {"instruction": "Fold the striped tea towel in half and release it on the table.",
            "success_condition": "The released striped tea towel holds a half-fold with aligned corners.",
            "effect": {"striped tea towel fold": "half-fold with aligned corners"}}
    sort = {"instruction": "Place the folded striped tea towel in the green tray, keeping it folded.",
            "success_condition": "The same folded tea towel rests entirely in the green striped-towel tray.",
            "effect": {"striped tea towel location": "green striped-towel tray"}}
    answer = {"ready": True, "evidence": "The striped tea towel and marked green tray are visible.",
              "steps": [fold, sort]}

    def open_request(request, *, timeout):
        messages = json.loads(request.data)["messages"]
        assert "Keep coordinated two-corner folding together" in " ".join(messages[0]["content"].split())
        assert "make both independently verifiable" in messages[0]["content"]
        assert "never infer unseen stack members or counts" in messages[0]["content"]
        assert json.loads(messages[1]["content"][0]["text"]) == {"goal": goal}
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    proposal = plan_goal(MODEL, goal, [{"stream_id": "front", "media_type": "image/jpeg", "base64": "abc"}])
    profile = agent_runs.Profile("robot", TOKEN, MODEL, "wallx", 7, MODEL)
    request = agent_runs._run_request("ar-garment", {**BODY, "goal": goal}, profile, proposal, rtc=False)
    path = str(tmp_path / "plan.json")
    document = plan.create(path, goal, request["instructions"], True, step_meta=request["step_meta"])
    judge = JudgeTextMixin()
    assert fold["success_condition"] in judge._plan_evidence_context(document)
    assert plan.confirmed_effects(document) == {}
    plan.close_step(path, document, "complete", advance=True)
    assert sort["success_condition"] in judge._plan_evidence_context(document)
    assert plan.confirmed_effects(document) == fold["effect"]


def test_planner_distinguishes_a_response_truncated_by_thinking(monkeypatch):

    wire = {"choices": [{"finish_reason": "length",
                          "message": {"content": "", "reasoning_content": "a draft"}}]}
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(
        open=lambda *args, **kwargs: io.BytesIO(json.dumps(wire).encode())))
    with pytest.raises(PlanningError) as exc:
        plan_goal(MODEL, BODY["goal"], [])
    assert exc.value.code == "planner_truncated"


@pytest.mark.parametrize("payload,code", [
    ({"ready": False, "evidence": "cup occluded", "steps": []}, "scene_not_ready"),
    ({"ready": True, "evidence": "visible", "steps": [{}]}, "invalid_plan"),
    ({"ready": True, "evidence": "visible", "steps": [{**STEPS[0], "effect": {"x": []}}]}, "invalid_plan"),
])
def test_invalid_or_unready_plans_cannot_start(payload, code):
    with pytest.raises(PlanningError) as exc:
        parse_response(payload)
    assert exc.value.code == code


def test_goal_request_passes_native_parser(api, monkeypatch):
    import run_request

    service, _ = api
    monkeypatch.setattr(run_request, "_vla_backends", lambda: {
        "default": "wallx", "by_id": {"wallx": {"id": "wallx"}}})
    request = agent_runs._run_request("ar-fixture", BODY, service.profiles["bench"],
                                      parse_response(RESULT), rtc=True)
    parsed = run_request.parse_run_request(request, {})
    assert isinstance(parsed, run_request.RunSpec), parsed
    assert parsed.instructions == [step["instruction"] for step in STEPS]
    assert parsed.step_meta[0]["effect"] == STEPS[0]["effect"]
    assert parsed.monitor == "mid_term"
    assert parsed.rtc is True


@pytest.mark.parametrize(("site_settings", "request_rtc", "requested", "effective"), [
    ({"rtc": True}, None, True, True),
    ({"rtc": True}, None, True, False),
    ({"rtc": True}, False, False, False),
    ({"rtc": False}, True, True, True),
    ({}, None, False, False),
])
def test_execution_rtc_settings_and_native_status(api, site_settings, request_rtc, requested, effective):
    service, _ = api
    service.host._settings_snapshot = lambda: {**site_settings, "home_on_stop": True}

    body = {**BODY, "mode": "execute"}
    if request_rtc is not None:
        body["rtc"] = request_rtc
    receipt, status = service.create("bench", "rtc", body)
    assert status == 202
    run_id = receipt["run_id"]
    job = wait_state(service, run_id, "starting")
    assert job["rtc_requested"] is requested
    assert job["rtc_effective"] is None
    call = service.host._submit_run_unlocked.call_args
    assert call.args[0]["rtc"] is requested
    assert call.args[0]["home_on_stop"] is False
    assert call.kwargs["settings_snapshot"] == {}

    path = Path(service.host._run_file(run_id, "run.json"))
    path.parent.mkdir()
    json_store.write_json(path, {"startup_state": "ready", "rtc": effective})
    job = wait_state(service, run_id, "running")
    assert job["rtc_requested"] is requested
    assert job["rtc_effective"] is effective


def test_status_requires_a_native_verdict_and_completed_plan(api):
    service, _ = api
    receipt, _ = service.create("bench", "finish", {**BODY, "mode": "execute"})
    run_id = receipt["run_id"]
    wait_state(service, run_id, "starting")
    path = service.host._run_file(run_id, "plan.json")
    Path(path).parent.mkdir()
    steps = [step["instruction"] for step in STEPS]
    meta = [{key: step[key] for key in ("success_condition", "effect")} for step in STEPS]
    document = plan.create(path, "cup", steps, True, step_meta=meta)
    run_path = service.host._run_file(run_id, "run.json")
    json_store.write_json(run_path, {"status": "finished", "verdict": "complete", "loop_rc": 0})
    assert service.get("bench", run_id)[0]["state"] == "incomplete"
    plan.close_step(path, document, "complete", advance=True)
    plan.close_step(path, document, "complete")
    job, _ = service.get("bench", run_id)
    assert job["state"] == "succeeded"
    assert job["confirmed_facts"] == {"cup location": "in tray", "cap location": "on cup"}


def test_restart_keeps_idempotency_without_replaying_submission(api):
    service, _ = api
    receipt, _ = service.create("bench", "durable", {**BODY, "mode": "execute"})
    run_id = receipt["run_id"]
    wait_state(service, run_id, "starting")
    assert service.transition(run_id, ("submitted",), "submitting")
    restarted = agent_runs.AgentRuns(service.host, service.profiles, service.database)
    try:
        assert restarted.create("bench", "durable", {**BODY, "mode": "execute"}) == (receipt, 202)
        assert restarted.get("bench", run_id)[0]["state"] == "submission_unknown"
        assert service.host._submit_run_unlocked.call_count == 1
    finally:
        restarted.workers.shutdown()


@pytest.fixture
def addressed(api, monkeypatch):
    service, _ = api
    host = service.host
    address = "robot.example:50055"
    host.SYSTEM0_BY_ID = {"robot": {
        "connection": {"motion_addr": address},
        "descriptor": {"runtime_id": "robot-actual"},
    }}
    host.SYSTEM0_REGISTRY = SimpleNamespace(
        connections={"robot": {"id": "robot", "motion_addr": address}},
        probe=Mock(return_value=host.SYSTEM0_BY_ID["robot"]),
    )
    host._system0_execution_id = Mock(side_effect=AssertionError("Do not consult global selection"))
    host._system0_save_payload = Mock(side_effect=AssertionError("Do not switch global selection"))
    monkeypatch.setattr(
        service, "observe",
        lambda profile, target: (
            agent_runs.DeviceSource.capture(
                machine_id=target.machine_id, motion_addr=target.endpoints["rap_addr"],
                media_stream_base=target.endpoints.get("media", ""), profile=target.profile),
            None, [], [], time.monotonic(),
        ),
    )
    return service, address


def test_addressed_existing_connection_reuses_registered_descriptor(addressed, monkeypatch):
    from cerebellum_robot import platform_observations

    service, address = addressed
    shared = SimpleNamespace(source_generations=Mock(return_value=[["front", "rgb", "epoch"]]))
    monkeypatch.setattr(platform_observations, "local_service", lambda: shared)

    def submit(request, *, admission_check, registered_target, **kwargs):
        assert registered_target.machine_id == "robot"
        assert registered_target.endpoints["rap_addr"] == address
        assert request["rtc"] is False
        admitted = agent_runs.DeviceSource.capture(
            machine_id=registered_target.machine_id, motion_addr=address,
            media_stream_base="", profile=registered_target.profile)
        admission_check(admitted)
        return {"accepted": True}, 202

    service.host._submit_run_unlocked.side_effect = submit
    body = {**BODY, "rap_address": address, "mode": "execute", "rtc": False}
    receipt, code = service.create("bench", "warm", body)
    assert code == 202
    job = wait_state(service, receipt["run_id"], "starting")
    assert job["device_connection"] == "reused"
    assert job["device_prepare_ms"] >= 0
    assert shared.source_generations.call_args.args == (address,)
    service.host.SYSTEM0_REGISTRY.probe.assert_not_called()
    service.host._system0_execution_id.assert_not_called()
    service.host._system0_save_payload.assert_not_called()
    events, _ = service.get("bench", receipt["run_id"], "events")
    assert "connecting" not in [event["kind"] for event in events["events"]]


def test_addressed_cold_connection_reports_connecting(addressed, monkeypatch):
    from cerebellum_robot import platform_observations

    service, address = addressed
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(platform_observations, "local_service", lambda: SimpleNamespace(
        source_generations=Mock(side_effect=agent_runs.ObservationError("source_unavailable"))))

    def probe(connection, fetch):
        assert connection["motion_addr"] == address
        entered.set()
        assert release.wait(3)
        return service.host.SYSTEM0_BY_ID["robot"]

    service.host.SYSTEM0_REGISTRY.probe.side_effect = probe
    body = {**BODY, "rap_address": address}
    receipt, code = service.create("bench", "cold", body)
    assert code == 202
    assert entered.wait(3)
    try:
        assert service.get("bench", receipt["run_id"])[0]["state"] == "connecting"
        assert service.create("bench", "cold", body) == (receipt, 202)
        assert service.create("bench", "cold", {**body, "rap_address": "other:50055"})[1] == 409
    finally:
        release.set()
    job = wait_state(service, receipt["run_id"], "planned")
    assert job["device_connection"] == "prepared"
    assert job["device_prepare_ms"] > 0
    service.host.SYSTEM0_REGISTRY.probe.assert_called_once()
    service.host._submit_run_unlocked.assert_not_called()


def test_address_cannot_target_another_registered_device_or_arbitrary_host(addressed):
    service, _ = addressed
    service.host.SYSTEM0_REGISTRY.connections["other"] = {"id": "other", "motion_addr": "other:50055"}
    for address in ("other:50055", "unknown:1234"):
        data, code = service.create("bench", "deny", {**BODY, "rap_address": address})
        assert data["code"] == "rap_address_not_authorized" and code == 403
    for address in ("https://robot.example:50055", "user@robot.example:50055", "robot.example"):
        data, code = service.create("bench", "deny", {**BODY, "rap_address": address})
        assert data["code"] == "invalid_rap_address" and code == 400
    service.host.SYSTEM0_REGISTRY.probe.assert_not_called()


def test_cold_cancellation_prevents_planning_and_execution(addressed, monkeypatch):
    from cerebellum_robot import platform_observations

    service, address = addressed
    monkeypatch.setattr(platform_observations, "local_service", lambda: None)
    entered, release = threading.Event(), threading.Event()

    def probe(*args):
        entered.set()
        assert release.wait(3)
        return service.host.SYSTEM0_BY_ID["robot"]

    service.host.SYSTEM0_REGISTRY.probe.side_effect = probe
    planner = Mock(side_effect=AssertionError("Cancelled jobs must not plan"))
    monkeypatch.setattr(agent_runs, "plan_goal", planner)
    body = {**BODY, "rap_address": address, "mode": "execute"}
    receipt, _ = service.create("bench", "cancel-cold", body)
    run_id = receipt["run_id"]
    assert entered.wait(3)
    try:
        result, code = service.stop("bench", run_id)
        assert (result["state"], code) == ("cancelled", 200)
    finally:
        release.set()
    service.workers.shutdown(wait=True)
    planner.assert_not_called()
    service.host._submit_run_unlocked.assert_not_called()


def test_address_reassignment_during_planning_is_rejected_at_admission(addressed, monkeypatch):
    service, address = addressed

    def plan_then_reassign(*args):
        service.host.SYSTEM0_REGISTRY.connections["robot"] = {
            "id": "robot", "motion_addr": "replacement.example:50055",
        }
        return parse_response(RESULT)

    def submit(request, *, admission_check, registered_target, **kwargs):
        admission_check(agent_runs.DeviceSource.capture(
            machine_id=registered_target.machine_id, motion_addr=address,
            media_stream_base="", profile=registered_target.profile))
        pytest.fail("Changed connection reached execution")

    service.host._submit_run_unlocked.side_effect = submit
    monkeypatch.setattr(agent_runs, "plan_goal", plan_then_reassign)
    receipt, code = service.create("bench", "target-reassigned", {
        **BODY, "rap_address": address, "mode": "execute",
    })
    assert code == 202
    result = wait_state(service, receipt["run_id"], "failed")
    assert result["error"]["code"] == "target_changed"
