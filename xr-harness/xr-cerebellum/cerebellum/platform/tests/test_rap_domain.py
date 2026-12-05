"""RAP 注册机与能力转发域（domains/rap.py）的契约测试。

这些测试**不连真机**：Describe/RapTransport 全部替换为假实现，验证的是
平台的边界纪律——

* 目录只来自当前 System0 注册表里的 RAP 连接；
* 「投递」是纯本地策略（enabled / allow / deny / limit / runtime 开关），
  上限与排序稳定，超出部分必须列入 not_exposed 而不是悄悄丢；
* call 默认只预览，confirm=true 才发 RPC；未声明的能力不发任何 RPC；
* motion_action 的语义动作在能力缺失时回 capability_unavailable。
"""
from __future__ import annotations

import pathlib
import sys
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import data_sources.json_store as json_store  # noqa: E402
from domains import rap  # noqa: E402


def _action(instance, capability, profile, verification="verified", summary="s"):
    return {
        "instance_id": instance,
        "capability": capability,
        "verification": verification,
        "definition": {
            "profile": profile,
            "kind": "action",
            "summary": summary,
            "semantics": {"layout": "xyz_rpy_gripper"},
            "input": {"type": "object", "properties": {"steps": {"type": "array"}},
                      "required": ["steps"]},
            "output": {"type": "object"},
        },
    }


DESKTOP = {
    "protocol_version": "2",
    "runtime_id": "runtime-desktop",
    "capabilities": [
        _action("slave_left", "follow_trajectory", "rap://motion/arm-ee-trajectory/v1"),
        _action("slave_right", "follow_trajectory", "rap://motion/arm-ee-trajectory/v1"),
        _action("slave_left", "return_home", "rap://motion/desktop-four-arm-home/v1",
                verification="simulated"),
        {
            "instance_id": "slave_left",
            "capability": "state",
            "verification": "verified",
            "definition": {
                "profile": "rap://state/arm/v1",
                "kind": "state",
                "summary": "关节状态",
                "semantics": {},
                "input": {},
                "output": {},
            },
        },
    ],
}


class _Registry:
    def __init__(self, connections):
        self.connections = connections
        self.errors = {}


class _Server:
    SYSTEM0_REGISTRY = _Registry({
        "desk": {"id": "desk", "label": "桌面机", "motion_addr": "127.0.0.1:50055"},
    })

    @staticmethod
    def _system0_selected_id():
        return "desk"


@pytest.fixture()
def fake_platform(monkeypatch, tmp_path):
    """Install a fake server module and a private delivery registry."""
    monkeypatch.setitem(sys.modules, "server", _Server())
    monkeypatch.setattr(rap, "RAP_REGISTRY_PATH", str(tmp_path / "rap_capabilities.json"))
    rap._CATALOG.update(at=0.0, value=None, key="")
    monkeypatch.setattr(rap, "_describe_once",
                        lambda connection, timeout=5.0: (object(), DESKTOP, ""))
    rap.control_rap_operation("dynamic_tools", {"enabled": True})
    return _Server


@pytest.mark.parametrize("policy", [{"enabled": False}, {"enabled": True, "dynamic_tool_limit": 0}])
def test_mcp_discovery_skips_describe_when_no_tools_can_be_delivered(
        fake_platform, monkeypatch, policy):
    import agent_mcp

    rap._save_registry(rap._normalize_registry(policy))

    def unexpected_describe(*args, **kwargs):
        pytest.fail("MCP listed disabled device tools")

    monkeypatch.setattr(rap, "_describe_once", unexpected_describe)
    assert [row["name"] for row in agent_mcp.tool_catalog()] == list(agent_mcp.mcp_wire.WIRE_TOOL_NAMES)


@pytest.mark.parametrize("online", [True, False])
def test_parallel_mcp_discovery_shares_one_describe(fake_platform, monkeypatch, online):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import agent_mcp

    rap._save_registry(rap._normalize_registry({"enabled": True}))
    describe = mock.Mock(return_value=(None, DESKTOP, "") if online else (None, None, "offline"))
    monkeypatch.setattr(rap, "_describe_once", describe)
    start = Barrier(6)

    def list_tools():
        start.wait(timeout=5)
        return [row["name"] for row in agent_mcp.tool_catalog()]

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = [pool.submit(list_tools) for _ in range(6)]
    names = list(agent_mcp.mcp_wire.WIRE_TOOL_NAMES)
    if online:
        names.append("rap_follow_trajectory")
    assert all(response.result() == names for response in responses)
    describe.assert_called_once()
    rap._save_registry(rap._normalize_registry({"enabled": False}))
    assert agent_mcp._rap_tools() == []


def test_dynamic_tools_only_expose_verified_action_capabilities(fake_platform):
    result = rap.rap_dynamic_tools()
    names = [tool["name"] for tool in result["tools"]]
    assert names == ["rap_follow_trajectory"]
    tool = result["tools"][0]
    assert {item["instance_id"] for item in tool["instances"]} == {"slave_left", "slave_right"}
    assert tool["input_schema"]["required"] == ["steps"]
    reasons = {item["key"]: item["reason"] for item in result["not_exposed"]}
    assert reasons["slave_left.return_home"] == "simulated"
    assert reasons["slave_left.state"] == "not_action"


def test_policy_update_during_describe_does_not_republish_revoked_tool(fake_platform, monkeypatch):
    # Invalidate the policy while the old discovery result is still being built.
    rap._save_registry(rap._normalize_registry({"enabled": True}))

    def revoke_during_describe(connection, timeout):
        rap._save_registry(rap._normalize_registry({
            "enabled": True, "deny_capabilities": ["follow_trajectory"]}))
        return None, DESKTOP, ""

    monkeypatch.setattr(rap, "_describe_once", revoke_during_describe)
    rap.delivered_mcp_tools()
    assert rap.delivered_mcp_tools() == []


def test_delivery_policy_is_a_local_registry(fake_platform, tmp_path):
    rap.control_rap_operation("register", {"deny_capabilities": ["follow_trajectory"]})
    assert rap.rap_dynamic_tools()["tools"] == []
    stored = json_store.read_dict(str(tmp_path / "rap_capabilities.json"))
    assert stored["deny_capabilities"] == ["follow_trajectory"]
    rap.control_rap_operation("unregister", {"runtime": "desk"})
    result = rap.rap_dynamic_tools()
    assert result["tools"] == []
    assert result["runtimes"][0]["delivered"] is False


def test_dynamic_tool_limit_and_disable_are_reported(fake_platform):
    rap.control_rap_operation("dynamic_tools", {"dynamic_tool_limit": 0})
    result = rap.rap_dynamic_tools()
    assert result["tools"] == []
    assert any(item["reason"] == "limit" for item in result["not_exposed"])
    rap.control_rap_operation("dynamic_tools", {"dynamic_tool_limit": 8, "enabled": False})
    result = rap.rap_dynamic_tools()
    assert result["enabled"] is False and result["tools"] == []


def test_profiles_include_registry_and_runtimes(fake_platform):
    payload, code = rap.control_rap_operation("profiles", {})
    assert code == 200 and payload["ok"]
    assert payload["runtimes"][0]["runtime_id"] == "runtime-desktop"
    assert payload["dynamic_tools"]["tools"][0]["name"] == "rap_follow_trajectory"


def test_call_previews_and_never_dispatches_without_confirm(fake_platform):
    executed = []

    def fail(*args, **kwargs):
        executed.append(args)
        raise AssertionError("must not open a RAP channel for a preview")

    with mock.patch.object(rap, "_transport", fail):
        payload, code = rap.control_rap_operation("call", {
            "targets": [{"instance_id": "slave_left", "capability": "follow_trajectory",
                         "action": {"steps": [[0.1, 0.0, 0.2, 0, 0, 0, 0.5]]}}],
        })
    assert code == 200
    assert payload["preview"] is True and payload["executed"] is False
    assert payload["targets"][0]["capability"] == "follow_trajectory"
    assert executed == []


def test_call_rejects_unknown_capability_and_bad_schema(fake_platform):
    payload, code = rap.control_rap_operation(
        "call", {"targets": [{"instance_id": "slave_left", "capability": "fly",
                             "action": {}}]})
    assert payload["ok"] is False
    assert payload["problems"]
    again = rap.control_rap_operation(
        "call", {"targets": [{"instance_id": "slave_left",
                             "capability": "follow_trajectory", "action": {}}]})
    assert again[0]["problems"], "missing required steps must be reported"


def test_motion_action_fails_closed_for_missing_capabilities(fake_platform):
    payload, code = rap.control_rap_operation("action", {"action": "set_grippers"})
    assert code == 409 and payload["code"] == "capability_unavailable"
    payload, code = rap.control_rap_operation("action", {"action": "nope"})
    assert code == 400 and payload["code"] == "unsupported_action"


def test_register_unknown_runtime_is_stored_but_not_delivered(fake_platform):
    rap.control_rap_operation("register", {"runtime": "ghost", "enabled": False})
    registry = rap.rap_registry_payload()["registry"]
    assert registry["runtimes"]["ghost"] is False


def test_duplicate_capabilities_across_runtimes_use_one_tool_slot(fake_platform, monkeypatch):
    """同一台设备注册成多条 runtime 时，不能把同一能力投递两次。

    真实场景：`dual-arm-master-slave`（手选）与 `rap-xxxx`（自动发现）指向同一个
    motion_addr，能力清单完全相同。按 runtime 逐条投递会让工具名冲突、白占
    dynamic_tool_limit 配额，把真正不同的能力挤成「超出上限」。
    """
    import copy

    duplicated = copy.deepcopy(DESKTOP)
    duplicated["runtime_id"] = "runtime-second"
    calls = {"n": 0}

    def describe(connection, timeout=5.0):
        calls["n"] += 1
        return object(), duplicated, ""

    monkeypatch.setattr(rap, "_describe_once", describe)
    # 两个连接都指向同一台设备（selected 的是 desk）
    monkeypatch.setitem(
        fake_platform.SYSTEM0_REGISTRY.connections,
        "desk2",
        {"id": "desk2", "label": "自动发现", "motion_addr": "127.0.0.1:50055"},
    )
    rap._CATALOG.update(at=0.0, value=None, key="")
    result = rap.rap_dynamic_tools()
    names = [tool["name"] for tool in result["tools"]]
    assert len(names) == len(set(names)), names
    assert names == ["rap_follow_trajectory"]
    reasons = [item for item in result["not_exposed"]
               if item["reason"] == "duplicate_capability"]
    assert reasons, result["not_exposed"]
    # 保留的是 selected runtime（desk），不是字典序/插入序碰巧靠前的那条
    assert result["tools"][0]["runtime"] == "desk"


def test_limit_counts_unique_tools_not_runtime_copies(fake_platform, monkeypatch):
    import copy

    duplicated = copy.deepcopy(DESKTOP)
    duplicated["runtime_id"] = "runtime-second"
    monkeypatch.setattr(rap, "_describe_once",
                        lambda connection, timeout=5.0: (object(), duplicated, ""))
    monkeypatch.setitem(
        fake_platform.SYSTEM0_REGISTRY.connections,
        "desk2",
        {"id": "desk2", "label": "自动发现", "motion_addr": "127.0.0.1:50055"},
    )
    rap._CATALOG.update(at=0.0, value=None, key="")
    rap.control_rap_operation("dynamic_tools", {"dynamic_tool_limit": 1})
    result = rap.rap_dynamic_tools()
    assert len(result["tools"]) == 1
    assert result["candidate_count"] == 1, "候选数应只数唯一能力"



def test_action_status_without_identifier_reports_live_slot():
    """action_status 缺 action_id/request_id 时回「当前动作槽」现场（2026-10-27）。

    旧行为是 400「需要 action_id」——但「现在有没有动作在飞」本身就是最常问的
    问题，硬要 id 等于逼 Agent 去翻 10KB 的直驱台账反推。现在零参数回槽位现场：
    * 不发 RPC（纯读平台内存态），所以可以高频调用；
    * ``accepting_actions`` 直接回答「能不能再下发一条」。
    带 id 时仍然走真正的 GetActionStatus，行为不变（见 _action_status_payload）。
    """
    snapshot = {"busy": False, "active_task_id": None, "active_instruction": None,
                "active_plan_step": None, "active_source": None,
                "paused": False, "human_hold": False}
    import domains.status as status_domain
    with mock.patch.object(status_domain, "_snapshot", return_value=snapshot):
        payload, code = rap.control_rap_operation("action_status", {})
    assert code == 200
    assert payload["ok"] is True
    assert payload["scope"] == "live_slot"
    assert payload["busy"] is False
    assert payload["accepting_actions"] is True
    # 零参数形态绝不打机器人：回执里不该有 runtime/gRPC 痕迹
    assert "runtime" not in payload


def test_home_template_is_schema_planned_not_a_fixed_timeout():
    """The old template always injected timeout_s, invalid on Desktop's schema.

    Home action fields now come from the selected runtime's Describe
    (``_home_plan``); the template itself must stay neutral.  The full
    preview/confirm behaviour is covered by test_mcp_motion_usability.py.
    """
    capability, build = rap.RAP_ACTION_TEMPLATES["home"]
    assert capability == "return_home"
    assert build({}) == {}
    assert build({"timeout_s": 90}) == {}


def test_dynamic_tools_are_opt_in_without_a_registry(fake_platform, tmp_path):
    pathlib.Path(rap.RAP_REGISTRY_PATH).unlink()
    result = rap.rap_dynamic_tools()
    assert result["enabled"] is False
    assert result["tools"] == []
    assert rap.rap_registry_payload()["defaults"]["enabled"] is False


def test_delivered_schema_validates_each_instances_own_contract(fake_platform, monkeypatch):
    import jsonschema
    import platform_mcp

    caps = []
    for name, unit in (("slide", "m"), ("hinge", "rad"), ("free", "")):
        row = _action(name, "position", f"rap://fixture/{name}")
        row["binding_digest"] = "binding-" + name
        row["contract"] = {"uri": row["definition"]["profile"], "digest": name}
        row["definition"]["semantics"] = {"position_unit": unit}
        row["definition"]["input"] = {
            "$defs": {"units": {"const": unit}},
            "type": "object", "properties": {"unit": {"$ref": "#/$defs/units"}},
            "required": ["unit"],
        } if unit else {}
        caps.append(row)
    monkeypatch.setattr(rap, "_describe_once", lambda connection, timeout:
                        (None, {"capabilities": caps}, ""))
    rap._CATALOG.update(at=0, value=None)
    tool, = rap.rap_dynamic_tools()["tools"]
    schema = platform_mcp._rap_tool_schema(tool)
    validator = jsonschema.Draft202012Validator(schema)

    def valid(instance, action):
        return validator.is_valid({"targets": [
            {"instance_id": instance, "capability": "position", "action": action}]})

    assert valid("slide", {"unit": "m"}) and not valid("slide", {"unit": "rad"})
    assert valid("hinge", {"unit": "rad"}) and not valid("hinge", {"unit": "m"})
    assert valid("free", {})
    variants = schema["properties"]["targets"]["items"]["oneOf"]
    assert variants[1]["x-rap-semantics"] == {"position_unit": "rad"}
    assert variants[1]["x-rap-contract"] == {"uri": "rap://fixture/hinge", "digest": "hinge"}
    assert variants[1]["x-rap-binding-digest"] == "binding-hinge"

    # Older platform catalogues only publish one tool-wide contract.
    old = {**tool, "instances": [{"instance_id": "slide"}]}
    old_validator = jsonschema.Draft202012Validator(platform_mcp._rap_tool_schema(old))
    assert not old_validator.is_valid({"targets": [
        {"instance_id": "slide", "capability": "position", "action": {}}]})


def test_read_only_action_is_discoverable_and_cannot_be_delivered_as_write(fake_platform, monkeypatch):
    item = _action("probe", "sample", "rap://fixture/sample")
    item["definition"]["access"] = "read"
    public = {"protocol_version": "3", "capabilities": [item],
              "status": {"capabilities": [{"instance_id": "probe", "capability": "sample",
                         "availability": "degraded", "reason": "warming up"}]}}
    monkeypatch.setattr(rap, "_describe_once", lambda connection, timeout: (None, public, ""))
    rap._CATALOG.update(at=0, value=None)
    catalog = rap.rap_dynamic_tools()
    assert catalog["tools"] == [] and catalog["not_exposed"] == [
        {"key": "probe.sample", "reason": "not_writable"}]
    manifest, _ = rap.control_rap_operation("describe", {"view": "agent"})
    row, = manifest["capabilities"]
    assert row["availability"] == "degraded" and row["call_template"]["arguments"]["op"] == "state"
    monkeypatch.setattr(rap, "_execute_rap_call", lambda *a, **k: pytest.fail("write dispatched"))
    body, status = rap.control_rap_operation("call", {"targets": [
        {"instance_id": "probe", "capability": "sample", "action": {"steps": []}}], "confirm": True})
    assert status == 400 and body["issues"][0]["code"] == "not_writable"
