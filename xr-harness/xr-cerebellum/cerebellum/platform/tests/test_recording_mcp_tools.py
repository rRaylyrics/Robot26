"""Platform-independent recording MCP tools: discovery + dispatcher + HTTP seam.

The five compact wire names stay unchanged; independent recording is reached
through the existing ``platform`` umbrella op/help schema, plus the same core
functions as direct aliases.  These tests pin the real ``/mcp`` tools/list
schema, the dispatcher translation, the exact ControlPlaneClient request, and
that RAP ``motion_action(record_start)`` stays a separate device recording.
"""
from __future__ import annotations

import io
import json
import pathlib
import sys
from urllib.error import HTTPError

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import agent_mcp  # noqa: E402
import agent_tool_profiles  # noqa: E402
import mcp_wire  # noqa: E402
import platform_mcp  # noqa: E402


class _Response:
    def __init__(self, payload, status=200):
        self.status = status
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, _limit=-1):
        return self._body

    def getcode(self):
        return self.status


class _Opener:
    def __init__(self, payload=None, status=200):
        self.payload = payload if payload is not None else {"ok": True}
        self.status = status
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        body = json.dumps(self.payload).encode("utf-8")
        if self.status >= 400:
            raise HTTPError(request.full_url, self.status, "error", {},
                            io.BytesIO(body))
        return _Response(self.payload, self.status)


def _client(opener):
    return platform_mcp.ControlPlaneClient(
        "http://127.0.0.1:5006", owner="agent-a", actor="agent", opener=opener)


def _body(request):
    return json.loads(request.data.decode("utf-8"))


def _dispatch(monkeypatch, opener, name, arguments, *, metadata=None):
    """Call through agent_mcp's real tools/call dispatcher, not the spec table."""
    monkeypatch.delenv("CEREBELLUM_TOOL_PROFILE", raising=False)
    client = _client(opener)
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": client)
    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments, "_meta": metadata},
    })
    assert status == 200
    result = response["result"]
    return result, json.loads(result["content"][0]["text"])


def _dispatch_platform(monkeypatch, opener, op, params=None):
    return _dispatch(monkeypatch, opener, "platform", {
        "op": op, "params": params or {},
    })


def test_default_tools_list_advertises_recording_via_platform_schema(monkeypatch):
    opener = _Opener({"ok": True})
    client = _client(opener)
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": client)
    monkeypatch.setattr(agent_mcp, "_rap_tools", lambda client, actor="": [])

    response, status = agent_mcp.rpc({
        "jsonrpc": "2.0", "id": 1, "method": "tools/list",
    })
    assert status == 200
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}
    assert tuple(tools) == mcp_wire.WIRE_TOOL_NAMES
    schema = tools["platform"]["inputSchema"]
    ops = schema["properties"]["op"]["enum"]
    for op in ("recording_start", "recording_stop", "recording_status"):
        assert op in ops
    description = tools["platform"]["description"]
    assert "不依赖 run" in description
    assert "RAP 设备录像" in description
    examples = {example.get("op") for example in schema.get("examples", [])}
    assert {"recording_start", "recording_stop",
            "recording_status"} <= examples


def test_platform_umbrella_routes_recording_start_default_and_explicit_false(
        monkeypatch):
    opener = _Opener({"ok": True, "session": {"session_id": "rec-umbrella"}})
    _result, payload = _dispatch_platform(monkeypatch, opener, "recording_start")
    assert payload["ok"] is True
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "POST"
    assert request.full_url.endswith("/recordings/independent/start")
    assert _body(request) == {"skip_action_wait": True}

    _dispatch_platform(monkeypatch, opener, "recording_start", {
        "skip_action_wait": False, "name": "agent-a",
    })
    assert _body(opener.requests[1]) == {
        "skip_action_wait": False, "name": "agent-a",
    }


@pytest.mark.parametrize("pipeline", [False, True])
def test_brain_session_metadata_reaches_collection_start(monkeypatch, pipeline):
    opener = _Opener()
    params = {"op": "recording_start", "params": {"recording_mode": "collection"}}
    name = "pipeline" if pipeline else "platform"
    args = {"steps": [{"tool": "platform", "arguments": params}]} if pipeline else params
    _, result = _dispatch(monkeypatch, opener, name, args,
                          metadata={"xr/brain_session_id": "brain-test"})
    assert result["ok"], result
    assert _body(opener.requests[-1]) == {
        "recording_mode": "collection",
        "skip_action_wait": False,
        "brain_session_id": "brain-test",
    }
    _dispatch_platform(monkeypatch, opener, "recording_start")
    assert _body(opener.requests[-1]) == {"skip_action_wait": True}


def test_platform_umbrella_routes_recording_stop_and_status(monkeypatch):
    opener = _Opener({"ok": True, "stopped": True, "active": False,
                      "session": {"session_id": "rec-umbrella"}})
    _dispatch_platform(monkeypatch, opener, "recording_stop", {
        "session_id": "rec-umbrella",
    })
    _dispatch_platform(monkeypatch, opener, "recording_status")

    assert len(opener.requests) == 2
    stop, status = opener.requests
    assert stop.get_method() == "POST"
    assert stop.full_url.endswith("/recordings/independent/stop")
    assert _body(stop) == {"session_id": "rec-umbrella"}
    assert status.get_method() == "GET"
    assert status.full_url.endswith("/recordings/independent")
    assert status.data is None
    for request in (stop, status):
        for forbidden in ("/control-plane", "/api/v1/action", "/run", "/motion"):
            assert forbidden not in request.full_url


def test_recording_tools_pass_optional_machine_id_without_null(monkeypatch):
    opener = _Opener({"ok": True, "session": {"session_id": "rec-m"}})
    _dispatch_platform(monkeypatch, opener, "recording_start", {
        "skip_action_wait": False, "machine_id": "m1",
    })
    assert _body(opener.requests[-1]) == {
        "skip_action_wait": False, "machine_id": "m1",
    }
    _dispatch_platform(monkeypatch, opener, "recording_stop", {
        "session_id": "rec-m", "machine_id": "m1",
    })
    assert _body(opener.requests[-1]) == {
        "session_id": "rec-m", "machine_id": "m1",
    }
    _dispatch_platform(monkeypatch, opener, "recording_status", {
        "machine_id": "m1",
    })
    assert opener.requests[-1].full_url.endswith(
        "/recordings/independent?machine_id=m1")


def test_system1_profiles_discover_recording_without_new_wire_tools():
    platform_groups = agent_tool_profiles.split_selection(
        {"profile": "system1-platform-v1"})
    platform_schema = mcp_wire.spec_for("platform", platform_groups)["inputSchema"]
    assert {"recording_start", "recording_stop",
            "recording_status"} <= set(platform_schema["properties"]["op"]["enum"])
    assert mcp_wire.wire_names_for_groups(platform_groups) == list(
        mcp_wire.WIRE_TOOL_NAMES)
    agent_tool_profiles.operation_allowed(
        "recording_start", {}, platform_groups)

    observe_groups = agent_tool_profiles.split_selection(
        {"profile": "system1-observe-v1"})
    observe_schema = mcp_wire.spec_for("platform", observe_groups)["inputSchema"]
    observe_ops = set(observe_schema["properties"]["op"]["enum"])
    assert "recording_status" in observe_ops
    assert "recording_start" not in observe_ops
    assert "recording_stop" not in observe_ops
    with pytest.raises(PermissionError):
        agent_tool_profiles.operation_allowed(
            "recording_start", {}, observe_groups)


def test_recording_start_defaults_to_skip_action_wait_true(monkeypatch):
    opener = _Opener({"ok": True, "session": {"session_id": "rec-default"}})
    result, payload = _dispatch(monkeypatch, opener, "recording_start", {})

    assert result["isError"] is False
    assert payload == {"ok": True, "session": {"session_id": "rec-default"}}
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "POST"
    assert request.full_url.endswith("/recordings/independent/start")
    assert _body(request) == {"skip_action_wait": True}
    assert "/control-plane" not in request.full_url
    assert "/api/v1/action" not in request.full_url


def test_recording_start_explicit_false_and_optional_name(monkeypatch):
    opener = _Opener({"ok": True, "session": {"session_id": "rec-continuous"}})
    _result, _payload = _dispatch(monkeypatch, opener, "recording_start", {
        "skip_action_wait": False, "name": "agent-a",
    })

    assert len(opener.requests) == 1
    assert opener.requests[0].full_url.endswith(
        "/recordings/independent/start")
    assert _body(opener.requests[0]) == {
        "skip_action_wait": False, "name": "agent-a",
    }


def test_recording_stop_hits_only_the_independent_route(monkeypatch):
    opener = _Opener({"ok": True, "stopped": True,
                      "session": {"session_id": "rec-stop"}})
    _result, payload = _dispatch(monkeypatch, opener, "recording_stop", {
        "session_id": "rec-stop",
    })

    assert payload["stopped"] is True
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "POST"
    assert request.full_url.endswith("/recordings/independent/stop")
    assert _body(request) == {"session_id": "rec-stop"}
    # Stopping a recording must never become a run/VLA/robot stop or a RAP call.
    for forbidden in ("/control-plane", "/api/v1/action", "/run", "/motion"):
        assert forbidden not in request.full_url


def test_recording_stop_without_session_id_sends_empty_body(monkeypatch):
    opener = _Opener({"ok": True, "stopped": True})
    _dispatch(monkeypatch, opener, "recording_stop", {})

    assert len(opener.requests) == 1
    assert _body(opener.requests[0]) == {}


def test_recording_status_is_a_get_on_the_independent_route(monkeypatch):
    opener = _Opener({"ok": True, "active": False, "session": {}})
    _result, payload = _dispatch(monkeypatch, opener, "recording_status", {})

    assert payload == {"ok": True, "active": False, "session": {}}
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "GET"
    assert request.full_url.endswith("/recordings/independent")
    assert request.data is None


def test_recording_http_error_is_passed_through_without_traceback(monkeypatch):
    opener = _Opener({
        "ok": False, "code": "session_active",
        "error": "已有独立录制会话；先 stop 再 start，不做双 writer",
        "session_id": "rec-existing",
    }, status=409)
    result, payload = _dispatch(monkeypatch, opener, "recording_start", {})

    assert result["isError"] is True
    assert payload["ok"] is False
    assert payload["status"] == 409
    assert payload["code"] == "session_active"
    assert payload["details"]["session_id"] == "rec-existing"
    assert "platform HTTP 409" in payload["error"]


def test_recording_tools_are_core_not_rap_motion(monkeypatch):
    names = {spec["name"]: spec for spec in platform_mcp.CORE_TOOL_SPECS}
    for name in ("recording_start", "recording_stop", "recording_status"):
        assert name in names
        assert names[name]["fn"] not in (
            platform_mcp._core_motion_action, platform_mcp._core_motion_run)
    assert names["recording_start"]["schema"]["properties"][
        "recording_mode"]["enum"] == ["collection", "log"]

    opener = _Opener({"ok": True})
    _result, _payload = _dispatch(monkeypatch, opener, "motion", {
        "op": "action", "params": {"action": "record_start", "dry_run": True},
    })

    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.full_url.endswith("/control-plane")
    body = _body(request)
    assert body["domain"] == "rap" and body["operation"] == "action"
    assert body["payload"]["action"] == "record_start"
    assert "/recordings/independent" not in request.full_url
