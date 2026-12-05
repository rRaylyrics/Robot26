"""Async Agent watcher: true MCP wire + reducer/credential regressions.

The live tests start the real platform Handler on a random loopback port and
drive ``POST /mcp`` (JSON-RPC) exactly as a host does.  Robot/VLA/admission
side effects are replaced by a focused fake launcher, so the real HTTP + MCP
two-hop path, run admission, runtime registry, run_context projection and
ControlPlane dispatch are all exercised without touching hardware or 5006.

Covered here:
* chosen mode/default resolution;
* queue returns promptly, has canonical hints, and Agent observe/judge can
  advance then end a multi-step run;
* wrong/observe-only/foreign/stale/repeated decisions have no effect;
* passive ``none`` and human routes are unchanged;
* fallback mail never claims success when the Agent disconnects.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402,F401  (must precede server)
import server  # noqa: E402
import agent_watcher  # noqa: E402
import agent_tool_profiles  # noqa: E402
import run_request  # noqa: E402
import platform_mcp  # noqa: E402
import runtime_authority  # noqa: E402
import watcher_registry  # noqa: E402
from client.maintenance import Maintenance
from mcp_result_view import ReceiptStore  # noqa: E402
from domains import runtime_ops  # noqa: E402


def _post_json(url: str, body: dict, headers: dict | None = None) -> tuple[dict, int]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response), response.status
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8") or "{}"), exc.code


def _mcp_tool(base: str, name: str, arguments: dict) -> tuple[dict, bool, int]:
    response, status = _post_json(f"{base}/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    assert status == 200, response
    result = response["result"]
    text = result["content"][0]["text"]
    return json.loads(text), bool(result.get("isError")), status


def _fake_launch(**kwargs):
    """Create the canonical run artifacts without spawning robot processes."""
    task_id = kwargs["task_id"]
    scheme = kwargs.get("watcher_scheme")
    steps = len(kwargs.get("instructions") or []) or 1
    server._runtime_for_task(
        task_id, total_steps=steps,
        takeover_on_error=bool(kwargs.get("takeover_on_error")),
        mistake_confirm_n=max(1, int(kwargs.get("mistake_confirm_n") or 1)),
        correction_budget=max(1, int(kwargs.get("max_corrections_per_step")
                                    or kwargs.get("correction_cycles") or 3)),
        create=True,
    )
    os.makedirs(server._run_dir(task_id), exist_ok=True)
    server._run_meta_patch(task_id, {
        "status": "running",
        "started_at": time.time(),
        "instruction": kwargs.get("instruction") or "",
        "run_mode": kwargs.get("run_mode"),
        "source": kwargs.get("source"),
        "watcher_scheme": scheme,
        "watcher_type": kwargs.get("watcher_type"),
        "watcher_backend": kwargs.get("watcher_backend"),
        "watcher_states": kwargs.get("watcher_states"),
        "recording": False,
    })
    server._active.update({
        "task_id": task_id,
        "busy": True,
        "watcher_scheme": scheme,
        "watcher_type": kwargs.get("watcher_type"),
        "watcher_backend": kwargs.get("watcher_backend"),
        "instruction": kwargs.get("instruction"),
    })
    startup = {"done": threading.Event(), "started": True, "error": ""}
    startup["done"].set()
    return startup


@pytest.fixture()
def live_agent_server(monkeypatch):
    monkeypatch.setattr(server, "_active", copy.deepcopy(server._active))
    monkeypatch.setattr(server, "_runtime_registry", {})
    server._runtime_live.clear()
    monkeypatch.setattr(server, "_run_lock", threading.Lock())
    monkeypatch.setattr(server, "_home_operation", None)
    monkeypatch.setattr(server, "_teleop_state", copy.deepcopy(server._teleop_state))
    server._teleop_state["active"] = False
    monkeypatch.setattr(server, "_takeover", copy.deepcopy(server._takeover))
    monkeypatch.setattr(server, "_human_dialog", copy.deepcopy(server._human_dialog))
    monkeypatch.setattr(server, "RUN_FAST_ACCEPT", True)
    monkeypatch.setattr(server, "_preflight_robot_state", lambda **kwargs: None)
    monkeypatch.setattr(server, "_system0_vla_backend",
                        lambda *args, **kwargs: "mock-vla")
    monkeypatch.setattr(run_request, "_vla_backends", lambda: {
        "default": "mock-vla",
        "by_id": {"mock-vla": {"id": "mock-vla", "uri": "mock://vla"}},
    })
    monkeypatch.setattr(server, "_recording_start", lambda **kwargs: {
        "package_dir": tempfile.mkdtemp(prefix="xr-agent-rec-"),
        "record_video": False,
        "auto_upload": False,
    })
    monkeypatch.setattr(server, "_recording_attach_grounding",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_recording_enqueue_finish",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_launch_run", _fake_launch)
    with mock.patch.object(server.Handler, "log_message", lambda *args: None):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.maintenance = Maintenance(httpd)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)
            if server._run_lock.locked():
                server._run_lock.release()


def _queue(base: str, scheme: str, plan=("first step", "second step"),
           overrides: dict | None = None) -> dict:
    selected = {"watcher_scheme": scheme}
    selected.update(overrides or {})
    payload, is_error, _status = _mcp_tool(base, "motion", {
        "op": "run",
        "params": {
            "mode": "queue",
            "plan": list(plan),
            "overrides": selected,
            "confirm": True,
        },
    })
    assert not is_error, payload
    assert payload["accepted"] is True and payload["started"] is True, payload
    return payload


def _run_context(base: str, task_id: str) -> dict:
    payload, is_error, _status = _mcp_tool(base, "platform", {
        "op": "run_context", "params": {"task_id": task_id}})
    assert not is_error, payload
    context = (payload.get("sections") or {}).get("run_context") or {}
    assert context.get("found") is True, payload
    return context


def _judge(base: str, task_id: str, token: str, state: str, revision: int,
           step: int, decision_id: str, **extra) -> tuple[dict, bool]:
    body = {
        "domain": "watcher",
        "operation": "judge",
        "payload": {
            "task_id": task_id,
            "watcher_token": token,
            "state": state,
            "expected_revision": revision,
            "expected_step": step,
            "decision_id": decision_id,
            "reason": "pytest",
            **extra,
        },
    }
    payload, is_error, _status = _mcp_tool(base, "platform", {
        "op": "control", "params": body})
    return payload, is_error


def _snapshot(task_id: str) -> dict:
    runtime = server._runtime_for_task(task_id, create=False)
    assert runtime is not None
    return runtime.snapshot().as_dict()


class TestCredential:
    def test_issue_verify_scope_and_revoke(self, tmp_path):
        path = str(tmp_path / "agent-watcher.json")
        receipt = agent_watcher.issue(path, task_id="run-cred", scopes=("observe",))
        assert receipt["credential"] and receipt["scopes"] == ["observe"]
        assert agent_watcher.verify(
            path, receipt["credential"], task_id="run-cred",
            scope=agent_watcher.SCOPE_OBSERVE)
        assert not agent_watcher.verify(
            path, receipt["credential"], task_id="run-cred",
            scope=agent_watcher.SCOPE_JUDGE)
        assert not agent_watcher.verify(
            path, receipt["credential"], task_id="run-other",
            scope=agent_watcher.SCOPE_OBSERVE)
        # The plaintext token never lands on disk.
        raw = pathlib.Path(path).read_text(encoding="utf-8")
        assert receipt["credential"] not in raw
        assert mask_mode(path) & 0o077 == 0
        assert agent_watcher.revoke(path) is True
        assert not agent_watcher.verify(
            path, receipt["credential"], task_id="run-cred",
            scope=agent_watcher.SCOPE_OBSERVE)

    def test_resolution_preserves_defaults_and_adds_external_modes(self):
        assert watcher_registry.resolve_watcher_judge({})[:3] == (
            "link", "vlm", "kimi")
        assert watcher_registry.resolve_watcher_judge(
            {"watcher_scheme": "human"})[:3] == ("human", "human", "kimi")
        assert watcher_registry.resolve_watcher_judge(
            {"watcher_scheme": "agent"})[:3] == ("agent", "agent", "none")
        assert watcher_registry.resolve_watcher_judge(
            {"watcher_scheme": "none"})[:3] == ("none", "none", "none")


def mask_mode(path: str) -> int:
    return os.stat(path).st_mode


def test_wire_catalog_stays_five_and_advertises_watcher_judge(live_agent_server):
    base = live_agent_server
    response, status = _post_json(f"{base}/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert status == 200, response
    tools = response["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names[:5] == ["platform", "motion", "look", "rap", "pipeline"]
    platform = next(tool for tool in tools if tool["name"] == "platform")
    schema = json.dumps(platform["inputSchema"], ensure_ascii=False)
    assert "domain=\\\"watcher\\\"" in schema or "domain=\"watcher\"" in schema
    assert "expected_revision" in schema and "decision_id" in schema
    # The root tool vocabulary did not gain a watcher-specific tool.
    assert "watcher" not in names


def test_queue_observe_judge_advances_and_ends_multi_step_run(live_agent_server):
    base = live_agent_server
    queue = _queue(base, "agent")
    task_id = queue["task_id"]
    receipt = queue["watcher"]
    assert receipt["mode"] == "agent"
    token = receipt["credential"]
    assert token and receipt["scheme"] == "agent"
    assert receipt["judge"]
    assert queue["observe"]["context"].startswith('platform(op="run_context"')
    serialized = json.dumps(queue, ensure_ascii=False)
    assert "platform_read(" not in serialized
    assert "platform_control(" not in serialized

    ctx = _run_context(base, task_id)
    watcher = ctx["watcher"]
    assert watcher["mode"] == "agent"
    assert watcher["judgeable"] is True
    assert watcher["step"] == 1 and watcher["total_steps"] == 2
    assert watcher["authority"] == "ai"
    revision = watcher["revision"]
    assert token not in json.dumps(ctx, ensure_ascii=False)
    run_dir = server._run_dir(task_id)
    for name in os.listdir(run_dir):
        path = os.path.join(run_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as handle:
            assert token not in handle.read(), f"credential leaked into {name}"

    observed, is_error, _ = _mcp_tool(base, "platform", {
        "op": "control",
        "params": {"domain": "watcher", "operation": "observe",
                   "payload": {"task_id": task_id}},
    })
    assert not is_error and observed["watcher"]["mode"] == "agent"

    # 1) Wrong token, no mutation.
    bad, is_error = _judge(base, task_id, token + "x", "complete", revision, 1, "bad-token")
    assert is_error and bad["status"] == 403, bad
    assert _snapshot(task_id)["revision"] == revision

    # 2) Observe-only credential cannot submit.
    path = server._run_file(task_id, agent_watcher.CREDENTIAL_FILENAME)
    readonly = agent_watcher.issue(
        path, task_id=task_id, scopes=(agent_watcher.SCOPE_OBSERVE,))
    bad, is_error = _judge(
        base, task_id, readonly["credential"], "complete", revision, 1, "readonly")
    assert is_error and bad["status"] == 403, bad
    assert _snapshot(task_id)["revision"] == revision

    # 3) A credential bound to another run is foreign.
    foreign = agent_watcher.issue(
        path, task_id="run-foreign", scopes=(agent_watcher.SCOPE_JUDGE,))
    bad, is_error = _judge(
        base, task_id, foreign["credential"], "complete", revision, 1, "foreign")
    assert is_error and bad["status"] == 403, bad
    assert _snapshot(task_id)["revision"] == revision

    token = agent_watcher.issue(path, task_id=task_id)["credential"]

    # 4) Stale revision and wrong step are fenced before effects.
    bad, is_error = _judge(base, task_id, token, "complete", revision + 9, 1, "stale")
    assert is_error and bad["status"] == 409, bad
    bad, is_error = _judge(base, task_id, token, "complete", revision, 2, "wrong-step")
    assert is_error and bad["status"] == 409, bad
    assert _snapshot(task_id)["revision"] == revision

    # 5) Confirmed step 1 advances; replaying the same decision id cannot
    # advance step 2.
    first, is_error = _judge(base, task_id, token, "complete", revision, 1, "dec-1")
    assert not is_error and first["accepted"] is True, first
    after_first = _snapshot(task_id)
    assert after_first["current_step"] == 2
    assert after_first["phase"] == "running"
    repeated, is_error = _judge(
        base, task_id, token, "complete", after_first["revision"], 2, "dec-1")
    assert is_error, repeated
    assert _snapshot(task_id)["revision"] == after_first["revision"]

    # 6) Human takeover wins; the Agent cannot write until release.
    runtime = server._runtime_for_task(task_id, create=False)
    runtime.takeover(require_confirmation=False, reason="pytest takeover")
    server._runtime_persist(task_id, runtime)
    human_ctx = _run_context(base, task_id)
    blocked, is_error = _judge(
        base, task_id, token, "complete", human_ctx["watcher"]["revision"],
        human_ctx["watcher"]["step"], "dec-human",
        authority_epoch=human_ctx["watcher"]["authority_epoch"])
    assert is_error and blocked["status"] == 409, blocked
    assert blocked["code"] == "human_authority_active", blocked
    runtime.release_takeover(reason="pytest release")
    server._runtime_persist(task_id, runtime)

    # 7) After a human epoch, an epoch-less decision is fenced before effects.
    released_ctx = _run_context(base, task_id)
    no_epoch, is_error = _judge(
        base, task_id, token, "complete",
        released_ctx["watcher"]["revision"], released_ctx["watcher"]["step"],
        "dec-no-epoch")
    assert is_error and no_epoch["status"] == 428, no_epoch
    assert no_epoch["code"] == "authority_epoch_required", no_epoch
    assert _snapshot(task_id)["revision"] == released_ctx["watcher"]["revision"]

    # 8) Final complete ends the run with the Agent-attributed event.
    final, is_error = _judge(
        base, task_id, token, "complete",
        released_ctx["watcher"]["revision"], released_ctx["watcher"]["step"],
        "dec-2", authority_epoch=released_ctx["watcher"]["authority_epoch"])
    assert not is_error and final["accepted"] is True, final
    ended = _snapshot(task_id)
    assert ended["phase"] == "stopped"
    assert ended["watcher_state"] == "complete"
    watcher_events = [event for event in final["events"]
                      if event["kind"] == "watcher_state"]
    assert watcher_events and watcher_events[-1]["source"] == "agent"

    final_ctx = _run_context(base, task_id)
    assert final_ctx["watcher"]["judgeable"] is False
    assert final_ctx["watcher"]["state"] == "complete"
    assert final_ctx["watcher"]["step"] == 2

    # 7) Late duplicate cannot mutate anything.
    late, is_error = _judge(
        base, task_id, token, "complete", ended["revision"], 2, "dec-3")
    assert is_error and late["status"] == 409, late
    assert _snapshot(task_id)["phase"] == "stopped"


def test_agent_cannot_submit_a_state_not_selected_by_the_run(live_agent_server):
    base = live_agent_server
    queue = _queue(base, "agent", plan=("only step",),
                   overrides={"watcher_states": ["complete"]})
    task_id = queue["task_id"]
    token = queue["watcher"]["credential"]
    ctx = _run_context(base, task_id)
    watcher = ctx["watcher"]
    rejected, is_error = _judge(
        base, task_id, token, "error", watcher["revision"], watcher["step"],
        "not-enabled")
    assert is_error and rejected["status"] == 409, rejected
    assert rejected["code"] == "watcher_state_not_enabled", rejected
    assert _snapshot(task_id)["revision"] == watcher["revision"]


def test_generic_runtime_watcher_path_is_closed_on_agent_run(live_agent_server):
    base = live_agent_server
    queue = _queue(base, "agent", plan=("only step",))
    task_id = queue["task_id"]
    revision = _snapshot(task_id)["revision"]
    payload, status = server._runtime_operation_payload(
        task_id, "watcher",
        {"state": "complete", "expected_revision": revision, "source": "ai"})
    assert status == 403, (payload, status)
    assert payload["code"] == "scoped_watcher_required", payload
    assert _snapshot(task_id)["revision"] == revision


def test_passive_none_receipt_has_no_credential_or_verdict(live_agent_server):
    base = live_agent_server
    queue = _queue(base, "none", plan=("only step",))
    task_id = queue["task_id"]
    watcher = queue["watcher"]
    assert watcher["mode"] == "none"
    assert watcher.get("credential") is None
    assert watcher["judge"] is None
    assert "passive" in json.dumps(watcher, ensure_ascii=False).lower() or \
        "被动" in json.dumps(watcher, ensure_ascii=False)
    ctx = _run_context(base, task_id)
    assert ctx["watcher"]["mode"] == "none"
    assert ctx["watcher"]["judgeable"] is False
    assert ctx["watcher"]["credential_required"] is False


def test_human_route_receipt_is_unchanged(live_agent_server):
    base = live_agent_server
    queue = _queue(base, "human", plan=("only step",))
    watcher = queue["watcher"]
    assert watcher["mode"] == "human"
    assert watcher.get("credential") is None
    assert watcher["judge"] is None
    assert watcher["backend"] is None
    assert queue["effective"]["watcher_scheme"] == "human"
    observed, is_error, _ = _mcp_tool(base, "platform", {
        "op": "control",
        "params": {"domain": "watcher", "operation": "observe",
                   "payload": {"task_id": queue["task_id"]}},
    })
    assert not is_error and observed["watcher"]["mode"] == "human"
    assert observed["watcher"]["judgeable"] is False
    rejected, is_error, _ = _mcp_tool(base, "platform", {
        "op": "control",
        "params": {"domain": "watcher", "operation": "judge",
                   "payload": {"task_id": queue["task_id"],
                               "watcher_token": "not-a-token",
                               "state": "complete"}},
    })
    assert is_error and rejected["status"] == 409, rejected


def test_fallback_mail_never_fabricates_success_without_agent_verdict(
        monkeypatch, tmp_path):
    sent = []

    class _Mailer:
        def __init__(self, *args, **kwargs):
            pass

        def send(self, payload):
            sent.append(payload)
            return {"status": "spooled"}

    monkeypatch.setattr(server, "Mailer", _Mailer)
    monkeypatch.setattr(server, "mail_node", lambda: (None, None))
    monkeypatch.setattr(server, "MAIL_OUTBOX", str(tmp_path / "mail.jsonl"))

    for scheme, expected_verdict, expected_reason in (
            ("agent", "incomplete", "agent_no_verdict"),
            ("none", "incomplete", "no_judgement")):
        task_id = f"run-fallback-{scheme}"
        runtime = server._runtime_for_task(task_id, total_steps=1, create=True)
        snap = runtime.snapshot()
        runtime.stop(source="ai", reason="budget", authority_epoch=snap.authority_epoch)
        server._runtime_persist(task_id, runtime)
        server._send_fallback_result(
            "", "", task_id, "instruction", 0, time.time(),
            run_mode="joint", watcher_scheme=scheme)
        payload = sent[-1]
        assert payload["verdict"] == expected_verdict, payload
        assert payload["stopped_by"] == expected_reason, payload

    task_id = "run-fallback-agent-complete"
    runtime = server._runtime_for_task(task_id, total_steps=1, create=True)
    revision = runtime.snapshot().revision
    accepted, _events = runtime.submit_watcher(
        "agent", "complete", step=1, decision_id="fallback-dec", actor="pytest")
    assert accepted is True
    _srv = server
    _srv._runtime_persist(task_id, runtime)
    server._send_fallback_result(
        "", "", task_id, "instruction", 0, time.time(),
        run_mode="joint", watcher_scheme="agent")
    payload = sent[-1]
    assert payload["verdict"] == "complete", payload
    assert payload["stopped_by"] == "agent_judgment", payload


def test_decision_id_duplicate_and_agent_source_attribution():
    runtime = runtime_authority.RuntimeCoordinator("run-unit", total_steps=2)
    accepted, events = runtime.submit_watcher(
        "agent", "complete", step=1, decision_id="unit-1", actor="agent-a")
    assert accepted and events[-1].source == "agent"
    assert runtime.snapshot().current_step == 2
    revision = runtime.snapshot().revision
    accepted, events = runtime.submit_watcher(
        "agent", "complete", step=2, decision_id="unit-1", actor="agent-a")
    assert accepted is False
    assert events[-1].payload["reason"] == "duplicate_decision"
    assert runtime.snapshot().revision == revision
    # Agent mistake is advisory: no correction hold / phase change.
    accepted, _ = runtime.submit_watcher(
        "agent", "mistake", step=2, decision_id="unit-2", actor="agent-a")
    assert accepted
    assert runtime.snapshot().phase == "running"
    assert runtime.snapshot().pending_correction is False


def test_motion_top_level_watcher_scheme_is_normalized_into_queue(
        live_agent_server):
    base = live_agent_server
    payload, is_error, _status = _mcp_tool(base, "motion", {
        "op": "run",
        "params": {"mode": "queue", "plan": ["only step"],
                   "watcher_scheme": "agent", "confirm": True},
    })
    assert not is_error, payload
    assert payload["accepted"] is True and payload["started"] is True, payload
    assert payload["watcher"]["mode"] == "agent"
    assert payload["watcher"]["credential"]
    # The top-level shortcut reached /run, not just the local preview.
    assert server._runtime_watcher_scheme(payload["task_id"]) == "agent"


def test_http_tools_call_queue_cycles_dispatches_once_and_bad_budget_never(
        live_agent_server, monkeypatch):
    """The canonical HTTP path must accept ``cycles`` exactly once.

    The unit route tests above bypass ``agent_mcp._call_tool``; this drives the
    real ``POST /mcp`` JSON-RPC endpoint so the frozen legacy motion_run schema
    (which has no top-level ``cycles``) is part of the regression.
    """
    base = live_agent_server
    launched = []

    def _counting_launch(**kwargs):
        launched.append(dict(kwargs))
        return _fake_launch(**kwargs)

    monkeypatch.setattr(server, "_launch_run", _counting_launch)
    payload, is_error, _status = _mcp_tool(base, "motion", {
        "op": "run",
        "params": {"mode": "queue", "instruction": "cycles=2 once",
                   "cycles": 2, "watcher_scheme": "human", "confirm": True},
    })
    assert not is_error, payload
    assert payload["accepted"] is True and payload["started"] is True, payload
    assert payload["effective"]["cycles"] == 2
    assert len(launched) == 1, launched
    assert launched[0]["cycles"] == 2

    for bad in (
            {"mode": "queue", "instruction": "conflict",
             "cycles": 2, "rounds": 3, "watcher_scheme": "human",
             "confirm": True},
            {"mode": "queue", "instruction": "bool",
             "cycles": True, "watcher_scheme": "human", "confirm": True}):
        rejected, is_error, _status = _mcp_tool(
            base, "motion", {"op": "run", "params": bad})
        assert is_error, rejected
        assert rejected["code"] == "validation_failed", rejected
        assert rejected["outcome"] == "not_dispatched", rejected
        assert rejected["dispatched"] is False, rejected
    assert len(launched) == 1, "a rejected budget must never reach _launch_run"


def test_generic_source_agent_keeps_legacy_ai_alias_but_is_fenced(
        live_agent_server):
    base = live_agent_server
    task_id = _queue(base, "human", plan=("only step",))["task_id"]
    runtime = server._runtime_for_task(task_id, create=False)
    revision = runtime.snapshot().revision

    paused, status = server._runtime_operation_payload(
        task_id, "pause",
        {"source": "agent", "expected_revision": revision})
    assert status == 200, (paused, status)
    assert paused["events"][-1]["source"] == "ai"
    assert paused["events"][-1]["kind"] == "paused"

    resumed, status = server._runtime_operation_payload(
        task_id, "resume",
        {"source": "agent", "expected_revision": paused["runtime"]["revision"]})
    assert status == 200, (resumed, status)
    assert resumed["events"][-1]["source"] == "ai"

    runtime = server._runtime_for_task(task_id, create=False)
    runtime.takeover(require_confirmation=False, reason="pytest takeover")
    server._runtime_persist(task_id, runtime)
    fenced, status = server._runtime_operation_payload(
        task_id, "pause",
        {"source": "agent", "expected_revision": runtime.snapshot().revision})
    assert status == 409, (fenced, status)
    assert _snapshot(task_id)["phase"] == "human_active"


def test_generic_source_aliases_still_map_to_ai_and_human(live_agent_server):
    base = live_agent_server
    task_id = _queue(base, "human", plan=("only step",))["task_id"]
    for alias in ("model", "autonomous"):
        revision = _snapshot(task_id)["revision"]
        payload, status = server._runtime_operation_payload(
            task_id, "pause", {"source": alias,
                               "expected_revision": revision})
        assert status == 200, (payload, status)
        assert payload["events"][-1]["source"] == "ai"
        revision = _snapshot(task_id)["revision"]
        payload, status = server._runtime_operation_payload(
            task_id, "resume", {"source": alias,
                                "expected_revision": revision})
        assert status == 200, (payload, status)
        assert payload["events"][-1]["source"] == "ai"
    for alias in ("operator", "manual", "person"):
        revision = _snapshot(task_id)["revision"]
        payload, status = server._runtime_operation_payload(
            task_id, "pause", {"source": alias,
                               "expected_revision": revision})
        assert status == 200, (payload, status)
        assert payload["events"][-1]["source"] == "human"


def test_generic_external_watcher_rejects_spoofed_human_source(
        live_agent_server):
    base = live_agent_server
    task_id = _queue(base, "agent", plan=("only step",))["task_id"]
    revision = _snapshot(task_id)["revision"]
    payload, status = server._runtime_operation_payload(
        task_id, "decision",
        {"state": "complete", "expected_revision": revision, "step": 1,
         "source": "human"})
    assert status == 403, (payload, status)
    assert payload["code"] == "scoped_watcher_required", payload
    assert _snapshot(task_id)["revision"] == revision


def test_frozen_platform_control_profile_allows_only_the_watcher_domain():
    allowed = {"domain": "watcher", "operation": "judge",
               "payload": {"task_id": "run-1", "watcher_token": "t"}}
    agent_tool_profiles._platform_control_allowed(allowed)
    agent_tool_profiles._platform_control_allowed(
        {"domain": "watcher", "operation": "observe"})
    agent_tool_profiles.operation_allowed(
        "platform_control", allowed,
        {"platform": ["platform_control"], "robot": []})
    for arguments in (
            {"domain": "watcher", "operation": "write"},
            {"domain": "runtime", "operation": "write"},
            {"domain": "policy", "operation": "set"}):
        with pytest.raises(PermissionError):
            agent_tool_profiles._platform_control_allowed(arguments)
    # An observe-only frozen profile never receives platform_control at all.
    with pytest.raises(PermissionError):
        agent_tool_profiles.operation_allowed(
            "platform_control", allowed,
            {"platform": ["platform_read"], "robot": []})


def test_agent_judge_rejects_a_forged_review_source(live_agent_server):
    base = live_agent_server
    queue = _queue(base, "agent", plan=("only step",))
    task_id = queue["task_id"]
    token = queue["watcher"]["credential"]
    revision = _snapshot(task_id)["revision"]
    rejected, is_error = _judge(
        base, task_id, token, "complete", revision, 1, "forged-review",
        review_event_id="human-review-1")
    assert is_error and rejected["status"] == 403, rejected
    assert rejected["code"] == "review_source_not_agent", rejected
    assert _snapshot(task_id)["revision"] == revision


def test_plan_close_conflict_is_checked_before_runtime_persistence(
        live_agent_server):
    base = live_agent_server
    queue = _queue(base, "agent", plan=("only step",))
    task_id = queue["task_id"]
    token = queue["watcher"]["credential"]
    plan_path = server._run_file(task_id, "plan.json")
    server.instruction_plan.create(plan_path, task="goal",
                                   instructions=["only step"], has_motion=True)
    document = server.instruction_plan.load(plan_path)
    server.instruction_plan.close_step(
        plan_path, document, "complete", advance=False,
        evidence={"step_id": 1, "task_id": task_id, "judge": "human"})
    server._active["plan_file"] = plan_path
    revision = _snapshot(task_id)["revision"]
    rejected, is_error = _judge(
        base, task_id, token, "complete", revision, 1, "blocked-by-close")
    assert is_error and rejected["status"] == 409, rejected
    assert rejected["code"] == "plan_close_conflict", rejected
    snap = _snapshot(task_id)
    assert snap["revision"] == revision
    assert snap["current_step"] == 1


def test_stale_persisted_agent_run_is_rejected_after_restart(
        live_agent_server, monkeypatch):
    base = live_agent_server
    queue = _queue(base, "agent", plan=("only step",))
    task_id = queue["task_id"]
    token = queue["watcher"]["credential"]
    revision = _snapshot(task_id)["revision"]
    # Simulate a crash/restart: the token digest and runtime.json (phase=running)
    # survive, but this process no longer owns or publishes the run.
    monkeypatch.setattr(server, "_runtime_registry", {})
    server._runtime_mark_inactive(task_id)
    server._active.clear()
    rejected, is_error = _judge(
        base, task_id, token, "complete", revision, 1, "after-restart")
    assert is_error and rejected["status"] == 409, rejected
    assert rejected["code"] == "run_not_live", rejected
    assert _snapshot(task_id)["revision"] == revision


def test_compact_receipt_archive_redacts_one_time_watcher_credentials(tmp_path):
    store = ReceiptStore(str(tmp_path))
    value = {
        "ok": True,
        "watcher": {"mode": "agent", "credential": "tok-live-secret",
                    "credential_type": "run_scoped_bearer"},
        "payload": {"watcher_token": "tok-second-secret"},
        "task_id": "run-receipt",
    }
    archived = store.read(store.save(value))
    encoded = json.dumps(archived, ensure_ascii=False)
    assert "tok-live-secret" not in encoded
    assert "tok-second-secret" not in encoded
    assert archived["watcher"]["credential"].startswith("[redacted")
    assert archived["payload"]["watcher_token"].startswith("[redacted")
    # The rest of the private queue receipt is preserved, not dropped.
    assert archived["task_id"] == "run-receipt"
    assert archived["watcher"]["credential_type"] == "run_scoped_bearer"


def test_human_watcher_receipt_backend_matches_effective_without_raw_kimi():
    receipt = platform_mcp._watcher_receipt(
        {"watcher_scheme": "human", "watcher_backend": "kimi"}, "run-human")
    assert receipt["mode"] == "human"
    assert receipt["backend"] is None
    receipt = platform_mcp._watcher_receipt(
        {"watcher_scheme": "human", "watcher_backend": "kimi",
         "watcher_backend_effective": None}, "run-human")
    assert receipt["backend"] is None


def test_failed_start_receipt_withholds_the_watcher_credential():
    payload = {
        "ok": False, "accepted": True, "started": False,
        "watcher_scheme": "agent", "watcher_backend": "none",
        "agent_watcher": {"credential": "tok-must-not-escape",
                          "credential_type": "run_scoped_bearer",
                          "scopes": ["observe", "judge"]},
    }
    receipt = platform_mcp._watcher_receipt(payload, "run-failed")
    assert receipt["credential"] is None
    result = {"ok": False, "watcher": receipt}
    platform_mcp._drop_watcher_credential(result)
    assert result["watcher"]["credential"] is None
    assert result["watcher"]["judge"] is None
