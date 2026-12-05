"""MCP 三块工具面的契约测试（platform_mcp.py）。

这里冻结的是 Agent 实际看到的形状：

* 默认只有 5 个 compact wire 工具（platform/motion/look/rap/pipeline）——工具数
  是上下文预算，「页面能看的一切」由 platform(op="snapshot"/"read") 覆盖；
* 每个核心调用只发一个 HTTP 请求，且参数按语义落到正确的端点；
* RAP 动态工具按设备 Describe 派生（≤ limit），compat 层只回迁移提示；
* 密钥永不出现在适配器输出里。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import platform_mcp  # noqa: E402

CORE_TOOLS = ("platform", "motion", "look", "rap", "pipeline")


class _Response:
    status = 200

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, _limit=-1):
        return self._body

    def getcode(self):
        return self.status


class _Opener:
    def __init__(self, payload=None):
        self.payload = payload or {"ok": True}
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        return _Response(self.payload)


def _client(opener):
    return platform_mcp.ControlPlaneClient(
        "http://127.0.0.1:5006", owner="agent-a", actor="agent", opener=opener)


def _body(request):
    return json.loads(request.data.decode("utf-8"))


def test_platform_read_sends_one_aggregated_request():
    opener = _Opener({"ok": True, "sections": {}})
    _client(opener).read({"sections": "settings,rap", "detail": "full"})
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "GET"
    assert "/agent-surface" in request.full_url
    assert "sections=settings%2Crap" in request.full_url or "sections=settings,rap" in request.full_url


def test_platform_read_maps_arguments_to_the_query():
    opener = _Opener({"ok": True})
    _client(opener).read({"sections": "mail", "scope": "all", "limit": 5,
                          "task_id": "run-1"})
    url = opener.requests[0].full_url
    assert "sections=mail" in url and "scope=all" in url and "task_id=run-1" in url


def test_platform_write_posts_changes_once():
    opener = _Opener({"ok": True, "changed": []})
    _client(opener).write({"changes": [{"path": "settings.cycles", "value": 5}]})
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "POST"
    assert request.full_url.endswith("/agent-surface/write")
    assert _body(request)["changes"][0]["path"] == "settings.cycles"


def test_motion_run_infer_never_sends_confirm():
    opener = _Opener({"ok": True, "action_id": "act-" + "1" * 32})
    _client(opener).motion_run({"mode": "infer", "instruction": "pick", "rounds": 1,
                                "execute": False})
    body = _body(opener.requests[0])
    assert opener.requests[0].full_url.endswith("/api/v1/action/run")
    assert "confirm" not in body
    assert body["mode"] == "infer" and body["execute"] is False


def test_motion_run_execute_uses_a_long_timeout():
    seen = {}

    class _SlowOpener(_Opener):
        def __call__(self, request, timeout=None, context=None):
            seen["timeout"] = timeout
            return super().__call__(request, timeout=timeout, context=context)

    opener = _SlowOpener({"ok": True})
    _client(opener).motion_run({"mode": "action", "rounds": 3, "confirm": True})
    assert seen["timeout"] >= 600


def test_motion_run_tool_builds_the_platform_body():
    opener = _Opener({"ok": True})
    client = _client(opener)
    seen = {}

    def fake(body, *, actor="", timeout_s=None):
        seen.update(body)
        return {"ok": True}

    client.motion_run = fake  # type: ignore[assignment]
    # 模块级工具函数通过注入的默认客户端工作（build_mcp 会设置它）。
    platform_mcp._DEFAULT_CLIENT = client
    try:
        platform_mcp.motion_run(mode="execute", chunks=[[0.0] * 14],
                                action_id="act-" + "4" * 32,
                                request_id="idem-req-1", dry_run=True)
    finally:
        platform_mcp._DEFAULT_CLIENT = None
    assert seen["mode"] == "execute"
    assert seen["dry_run"] is True and "confirm" not in seen
    assert seen["chunks"] == [[0.0] * 14]
    assert seen["request_id"] == "idem-req-1"


def test_motion_run_schema_accepts_request_id_for_idempotent_replay():
    spec = next(item for item in platform_mcp.CORE_TOOL_SPECS
                if item["name"] == "motion_run")
    assert "request_id" in spec["schema"]["properties"]


def test_queue_mode_without_confirm_is_a_preview_only():
    opener = _Opener({"ok": True})
    result = _client(opener).queue_run({"instructions": ["a"]}, confirm=False)
    assert result["accepted"] is False and result["preview"] is True
    assert opener.requests == []


def test_queue_mode_with_confirm_posts_run():
    opener = _Opener({"ok": True, "task_id": "run-1"})
    result = _client(opener).queue_run({"instructions": ["a"]}, confirm=True)
    assert result["accepted"] is True and result["task_id"] == "run-1"
    assert opener.requests[0].full_url.endswith("/run")


def test_core_tools_are_exactly_the_documented_set():
    class _Fake(platform_mcp.ControlPlaneClient):
        def rap(self, op, params, **kwargs):
            return {"ok": True, "tools": []}

    mcp = platform_mcp.build_mcp(_Fake("http://127.0.0.1:5006"))
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert tuple(tools) == CORE_TOOLS
    assert tools["platform"].inputSchema["properties"]["op"]["enum"] == list(
        platform_mcp.mcp_wire.PLATFORM_WIRE_OPS)
    assert tools["motion"].inputSchema["properties"]["op"]["enum"] == ["run", "action"]


def test_rap_dynamic_tools_follow_describe_and_limit():
    class _Fake(platform_mcp.ControlPlaneClient):
        def rap(self, op, params, **kwargs):
            return {"ok": True, "tools": [{
                "name": "rap_follow_trajectory",
                "capability": "follow_trajectory",
                "profile": "rap://motion/arm-ee-trajectory/v1",
                "summary": "双臂末端轨迹",
                "runtime": "desk",
                "input_schema": {"type": "object", "properties": {"steps": {"type": "array"}},
                                 "required": ["steps"]},
                "instances": [{"instance_id": "slave_left", "verification": "verified"},
                              {"instance_id": "slave_right", "verification": "verified"}],
            }]}

    mcp = platform_mcp.build_mcp(_Fake("http://127.0.0.1:5006"))
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert "rap_follow_trajectory" in tools
    schema = tools["rap_follow_trajectory"].inputSchema
    assert "$defs" in schema and "oneOf" in schema["properties"]["targets"]["items"]
    variants = schema["properties"]["targets"]["items"]["oneOf"]
    assert {v["properties"]["instance_id"]["const"] for v in variants} == {"slave_left",
                                                                          "slave_right"}


def test_no_rap_tools_flag_skips_device_tools():
    class _Fake(platform_mcp.ControlPlaneClient):
        def rap(self, op, params, **kwargs):
            raise AssertionError("must not query RAP when rap_tools=False")

    mcp = platform_mcp.build_mcp(_Fake("http://127.0.0.1:5006"), rap_tools=False)
    names = [tool.name for tool in asyncio.run(mcp.list_tools())]
    assert tuple(names) == CORE_TOOLS


def test_compat_layer_registers_historical_names_with_migration_hints():
    class _Fake(platform_mcp.ControlPlaneClient):
        def rap(self, op, params, **kwargs):
            return {"ok": True, "tools": []}

    mcp = platform_mcp.build_mcp(_Fake("http://127.0.0.1:5006"), compat=True)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert set(CORE_TOOLS) <= names
    assert {"action_infer", "platform_settings_set", "ui_snapshot"} <= names
    result = asyncio.run(mcp.call_tool("action_infer", {"instruction": "x"}))
    text = result[0].text if isinstance(result, (list, tuple)) else str(result)
    payload = json.loads(text)
    assert payload["code"] == "migrated" and "motion_run" in payload["error"]


def test_compat_aliases_cover_every_historical_tool():
    # 旧面 60 个名字（platform_control 是新旧同名，不进别名表）。
    assert len(platform_mcp.COMPAT_ALIASES) == 60
    assert "platform_control" not in platform_mcp.COMPAT_ALIASES


def test_redaction_never_leaks_api_keys():
    assert platform_mcp.redact_secrets({"vlm_api_key": "sk-secret"})["vlm_api_key"] == "***"
    nested = platform_mcp.redact_secrets({"registries": {"model": {"password": "p"}}})
    assert nested["registries"]["model"]["password"] == "***"
