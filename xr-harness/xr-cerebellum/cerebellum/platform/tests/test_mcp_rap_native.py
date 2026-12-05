"""MCP exposure of the registered native RAP alias.

The actual registered ``rap`` tool, its published schema and dispatcher are
exercised.  Only the domain boundary is stubbed so no transport/SDK write
happens here; the 16 real IPC/gateway regressions cover that path separately.
"""
from __future__ import annotations

import copy

import pytest

import platform_mcp
import mcp_wire
from domains import rap as rap_domain

NATIVE = {
    "machine_id": "arm2",
    "instance_id": "probe",
    "capability": "sample_once",
    "input": {"temperature": 42.5, "nested": {"raw": [1, "x"]}},
    "confirm": True,
    "request_id": "req-mcp-native",
}


class _Client:
    """Adapter double: records the MCP wire payload and reaches the domain."""

    def __init__(self):
        self.wire = []

    def rap(self, op, params, **kwargs):
        self.wire.append((op, copy.deepcopy(dict(params)), dict(kwargs)))
        return self._domain(op, params, **kwargs)

    def call(self, domain, operation, payload, **kwargs):
        self.wire.append((domain, copy.deepcopy(dict(payload)), dict(kwargs)))
        if domain == "rap":
            return self._domain(operation, payload, **kwargs)
        raise AssertionError(f"unexpected domain {domain}")

    @staticmethod
    def _domain(op, params, **kwargs):
        body, _status = rap_domain.control_rap_operation(
            op, copy.deepcopy(dict(params)),
            actor=str(kwargs.get("actor") or ""))
        return body


def test_registered_rap_tool_publishes_native_alias_and_forwards_raw(monkeypatch):
    client = _Client()
    seen = []

    def domain_stub(operation, payload, *, actor="", confirm=False):
        seen.append((operation, copy.deepcopy(dict(payload)), actor, confirm))
        return {"ok": True, "executed": False, "targets": []}, 200

    monkeypatch.setattr(rap_domain, "control_rap_operation", domain_stub)
    monkeypatch.setattr(platform_mcp, "_DEFAULT_CLIENT", client, raising=False)
    monkeypatch.setattr(platform_mcp, "_client", lambda: client, raising=False)
    if hasattr(mcp_wire, "_client"):
        monkeypatch.setattr(mcp_wire, "_client", lambda: client, raising=False)

    mcp = platform_mcp.build_mcp(client, rap_tools=False)
    tool = mcp._tool_manager.get_tool("rap")
    assert tool is not None, "the existing rap MCP tool must stay registered"

    # Published schema: params is the free-form native input envelope.
    schema = tool.parameters
    assert schema["type"] == "object"
    params_schema = schema["properties"]["params"]
    assert params_schema.get("type", "object") == "object"
    assert params_schema.get("additionalProperties") is not False

    # The actual registered tool description names the native alias.
    description = tool.description or ""
    assert "machine_id" in description
    assert "input" in description

    # Dispatch through the exact function FastMCP registered (no helper call).
    result = tool.fn(op="call", params=copy.deepcopy(NATIVE), confirm=True)

    assert result["ok"] is True
    assert seen, "the MCP dispatcher must reach the existing domain operation"
    operation, payload, _actor, _confirm = seen[-1]
    assert operation == "call"
    assert payload["machine_id"] == NATIVE["machine_id"]
    assert payload["instance_id"] == NATIVE["instance_id"]
    assert payload["capability"] == NATIVE["capability"]
    assert payload["input"] == NATIVE["input"], "native input object must stay raw"
    assert payload["confirm"] is True, "preview/confirm must be unchanged"
    assert payload["request_id"] == NATIVE["request_id"]

    # The wire adapter, when used, saw the same alias keys (nothing renamed).
    if client.wire:
        wire_op, wire_payload, _kwargs = client.wire[-1]
        assert wire_op == "call"
        for key in ("machine_id", "instance_id", "capability", "input", "request_id"):
            assert wire_payload[key] == NATIVE[key]


def test_registered_agent_describe_template_roundtrips_to_preview(monkeypatch):
    class Registry:
        connections = {"fixture": {"id": "fixture", "motion_addr": "localhost:12345"}}
    calls = []
    public = {"protocol_version": "3", "runtime_id": "native", "capabilities": [
        {"instance_id": "sensor", "capability": "configure", "definition": {
            "kind": "service", "access": "write", "input": {
                "type": "object", "properties": {"scale": {"type": "number"}},
                "required": ["scale"]}}}]}

    def describe(connection, timeout):
        calls.append(connection["id"])
        return None, public, ""

    monkeypatch.setattr(rap_domain, "_system0_registry", lambda: Registry())
    monkeypatch.setattr(rap_domain, "_select_runtime", lambda payload: Registry.connections["fixture"])
    monkeypatch.setattr(rap_domain, "_describe_once", describe)
    monkeypatch.setattr(rap_domain, "_execute_rap_call",
                        lambda *a, **k: pytest.fail("template attempted to execute"))
    client = _Client()
    monkeypatch.setattr(platform_mcp, "_client", lambda: client)
    tool = platform_mcp.build_mcp(client, rap_tools=False)._tool_manager.get_tool("rap")
    assert "view" in tool.description
    manifest = tool.fn(op="describe", params={"view": "agent", "machine_id": "fixture"})
    assert manifest["runtime"] == "fixture" and calls == ["fixture"]
    template = manifest["capabilities"][0]["call_template"]
    assert template["tool"] == "rap"
    call = template["arguments"]
    call["params"]["targets"][0]["action"] = {"scale": 0.5}
    preview = tool.fn(**call)
    assert preview["ok"] and preview["preview"] and not preview["executed"]
    assert [op for op, *_ in client.wire] == ["describe", "call"]


def test_stdio_dynamic_tool_rejects_wrong_instance_contract_before_forwarding(monkeypatch):
    import asyncio

    class Client:
        def __init__(self):
            self.calls = []

        def rap(self, op, body, **kwargs):
            if op == "dynamic_tools":
                return {"tools": [{"name": "rap_sample", "capability": "sample",
                    "runtime": "fixture", "instances": [
                        {"instance_id": "probe", "input_schema": {
                            "type": "object", "required": ["sensors"]}}]}]}
            self.calls.append(body)
            return {"ok": True, "preview": body["dry_run"]}

    client = Client()
    server = platform_mcp.build_mcp(client, rap_tools=True)
    def call(target):
        return asyncio.run(server.call_tool("rap_sample", {"targets": [target]}))

    bad = call({"instance_id": "probe", "capability": "sample", "action": {}})
    assert "invalid_arguments" in str(bad)
    assert client.calls == []
    call({"instance_id": "probe", "capability": "sample", "action": {"sensors": []}})
    assert len(client.calls) == 1 and client.calls[0]["dry_run"]


def test_unresolved_device_contract_returns_validation_error():
    import agent_mcp

    schema = {"$ref": "#/$defs/missing"}
    problem = agent_mcp._argument_error("rap_sample", schema, {})
    assert problem["ok"] is False and problem["code"] == "tool_schema_unavailable"
    ok, error = rap_domain._schema_ok(schema, {})
    assert not ok and error
