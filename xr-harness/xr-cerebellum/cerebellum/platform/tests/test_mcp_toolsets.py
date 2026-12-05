"""Trusted MCP toolset provider: both production entries, default-off safety.

The sample is selected through the existing unified extension document; the
tests intentionally exercise the real entry points (``agent_mcp.rpc`` for
HTTP ``/mcp`` and ``platform_mcp.build_mcp`` for stdio/streamable-HTTP), not
just the candidate catalog.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import threading
import time

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
CEREBELLUM = PLATFORM.parent
for entry in (str(PLATFORM), str(CEREBELLUM)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import agent_mcp  # noqa: E402
import mcp_toolsets  # noqa: E402
import platform_mcp  # noqa: E402


def _profile(*entries, schema=1):
    return json.dumps({"schema": schema, "extensions": list(entries)})


def _clear_profiles(monkeypatch):
    for name in ("CEREBELLUM_EXTENSION_PROFILE", "CEREBELLUM_TOOL_PROFILE",
                 "CEREBELLUM_MCP_LEGACY_TOOLS"):
        monkeypatch.delenv(name, raising=False)
    # No loopback HTTP and no device RAP discovery in unit tests.
    monkeypatch.setattr(agent_mcp, "_rap_tools", lambda client, actor="": [])
    monkeypatch.setattr(agent_mcp, "_in_process_client", lambda actor="": None)


@pytest.fixture()
def toolset_off(monkeypatch):
    _clear_profiles(monkeypatch)
    return monkeypatch


@pytest.fixture()
def sample_enabled(monkeypatch):
    _clear_profiles(monkeypatch)
    monkeypatch.setenv(mcp_toolsets.PROFILE_ENV, _profile(
        {"kind": "mcp-toolset", "id": mcp_toolsets.SAMPLE_ID}))
    return monkeypatch


DEMO_ID = "demo.readonly"
DEMO_TOOL = "toolset_demo_readonly_describe"
CORE_NAMES = {"platform", "motion", "look", "rap", "pipeline"}


def _rpc(method, params=None, **kwargs):
    message = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    response, status = agent_mcp.rpc(message, **kwargs)
    assert status == 200
    return response


def _text(response):
    return "\n".join(block["text"] for block in response["result"]["content"]
                     if block["type"] == "text")


def test_default_is_unchanged_and_sample_is_off(toolset_off):
    names = [tool["name"] for tool in agent_mcp.tool_catalog()]
    assert names.count("platform") == 1
    assert set(names) == {"platform", "motion", "look", "rap", "pipeline"}
    assert not any(name.startswith("toolset_") for name in names)

    response = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_DESCRIBE, "arguments": {}})
    assert response["result"]["isError"] is True
    assert "toolset_not_enabled" in _text(response)

    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(client, rap_tools=False)
    assert app.registered_tool_names == ["platform", "motion", "look", "rap",
                                         "pipeline"]


def test_legacy_xr_opt_in_listing_is_unchanged(toolset_off):
    toolset_off.setenv("CEREBELLUM_MCP_LEGACY_TOOLS", "1")
    names = [tool["name"] for tool in agent_mcp.tool_catalog()]
    assert {"platform", "motion", "look", "rap", "pipeline"} <= set(names)
    assert any(name.startswith("xr.") for name in names)
    assert not any(name.startswith("toolset_") for name in names)


def test_http_entry_lists_and_calls_the_same_sample(sample_enabled):
    tools = {tool["name"]: tool for tool in _rpc("tools/list")["result"]["tools"]}
    assert {mcp_toolsets.SAMPLE_DESCRIBE, mcp_toolsets.SAMPLE_ECHO} <= set(tools)
    assert set(tools) == {"platform", "motion", "look", "rap", "pipeline",
                          mcp_toolsets.SAMPLE_DESCRIBE,
                          mcp_toolsets.SAMPLE_ECHO}

    describe = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_DESCRIBE, "arguments": {}})
    payload = json.loads(_text(describe))
    assert payload["ok"] is True
    assert payload["read_only"] is True
    assert payload["toolset"] == mcp_toolsets.SAMPLE_ID
    assert payload["source"] == "pure-data"

    echo = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO, "arguments": {"message": "hello"}})
    assert json.loads(_text(echo))["message"] == "hello"
    # The advertised schema came from the trusted descriptor, not a wrapper.
    assert tools[mcp_toolsets.SAMPLE_ECHO]["inputSchema"]["additionalProperties"] is False


def test_stdio_entry_lists_and_calls_the_same_sample(sample_enabled):
    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(client, rap_tools=False)
    names = list(app.registered_tool_names)
    assert len(names) == len(set(names))
    assert set(names) == {"platform", "motion", "look", "rap", "pipeline",
                          mcp_toolsets.SAMPLE_DESCRIBE,
                          mcp_toolsets.SAMPLE_ECHO}

    tool = app._tool_manager.get_tool(mcp_toolsets.SAMPLE_DESCRIBE)
    payload = asyncio.run(tool.run({}))
    assert payload["ok"] is True
    assert payload["toolset"] == mcp_toolsets.SAMPLE_ID
    echo = app._tool_manager.get_tool(mcp_toolsets.SAMPLE_ECHO)
    assert asyncio.run(echo.run({"message": "stdio"}))["message"] == "stdio"

    # Both entries consume one provider; repeating the projection must not
    # duplicate a tool name.
    http_names = [tool["name"] for tool in agent_mcp.tool_catalog()]
    assert len(http_names) == len(set(http_names))
    assert set(http_names) & {mcp_toolsets.SAMPLE_DESCRIBE,
                              mcp_toolsets.SAMPLE_ECHO} == set(names) & {
        mcp_toolsets.SAMPLE_DESCRIBE, mcp_toolsets.SAMPLE_ECHO}


def test_disabled_entry_is_not_listed_and_cannot_be_called(monkeypatch):
    _clear_profiles(monkeypatch)
    monkeypatch.setenv(mcp_toolsets.PROFILE_ENV, _profile({
        "kind": "mcp-toolset", "id": mcp_toolsets.SAMPLE_ID, "enabled": False}))
    lookup = mcp_toolsets.profile_lookup()
    assert lookup(mcp_toolsets.KIND, mcp_toolsets.SAMPLE_ID) is None
    assert mcp_toolsets.ToolsetProvider(lookup=lookup).specs() == []
    names = {tool["name"] for tool in agent_mcp.tool_catalog()}
    assert not any(name.startswith("toolset_") for name in names)


def test_duplicate_profile_entry_is_rejected_with_diagnostic():
    entry = {"kind": "mcp-toolset", "id": mcp_toolsets.SAMPLE_ID}
    lookup = mcp_toolsets.profile_lookup({
        mcp_toolsets.PROFILE_ENV: _profile(entry, entry)})
    assert lookup(mcp_toolsets.KIND, mcp_toolsets.SAMPLE_ID) is None
    assert any("duplicate mcp-toolset" in item for item in lookup.diagnostics)
    assert mcp_toolsets.ToolsetProvider(lookup=lookup).specs() == []


def test_catalog_rejects_duplicate_id_with_diagnostic():
    catalog = mcp_toolsets.candidate_catalog()
    with pytest.raises(mcp_toolsets.ToolsetError, match="duplicate mcp-toolset id"):
        catalog.add(mcp_toolsets._sample_descriptor())


def test_unrelated_unified_profile_keeps_toolset_off():
    lookup = mcp_toolsets.profile_lookup({
        mcp_toolsets.PROFILE_ENV: _profile(
            {"kind": "telemetry", "id": "host_monitor"})})
    assert lookup(mcp_toolsets.KIND, mcp_toolsets.SAMPLE_ID) is None
    assert mcp_toolsets.ToolsetProvider(lookup=lookup).specs() == []


@pytest.mark.parametrize("name", [
    "platform", "rap_camera", "xr.robot.state", "toolset_health",
    "toolset_other_namespace_describe",
])
def test_naming_rule_rejects_core_alias_device_and_foreign_names(name):
    descriptor = mcp_toolsets.ToolsetDescriptor(
        id="test.names", version="1.0.0", protocol=mcp_toolsets.PROTOCOL,
        enabled=False, tools=(mcp_toolsets.ToolSpec(
            name=name, description="bad",
            inputSchema={"type": "object", "properties": {}},
            handler=lambda arguments: {"ok": True}),))
    catalog = mcp_toolsets.ToolsetCatalog()
    with pytest.raises(mcp_toolsets.ToolsetError):
        catalog.add(descriptor)


def test_identity_arguments_are_rejected_through_the_http_entry(sample_enabled):
    response = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO,
        "arguments": {"message": "x", "actor": "operator"}})
    assert response["result"]["isError"] is True
    assert "identity" in _text(response).lower()


def _timeout_catalog():
    fast = mcp_toolsets.ToolSpec(
        name="toolset_test_slow_fast", description="fast",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=lambda arguments: {"ok": True, "value": "fast"})
    slow = mcp_toolsets.ToolSpec(
        name="toolset_test_slow_slow", description="slow",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=lambda arguments: (time.sleep(0.2), {"ok": True})[1])
    descriptor = mcp_toolsets.ToolsetDescriptor(
        id="test.slow", version="1.0.0", protocol=mcp_toolsets.PROTOCOL,
        enabled=True, tools=(fast, slow))
    catalog = mcp_toolsets.ToolsetCatalog()
    catalog.add(descriptor)
    return descriptor, catalog


def test_timeout_and_identity_failure_only_affect_one_tool():
    descriptor, catalog = _timeout_catalog()
    lookup = lambda kind, extension_id: (  # noqa: E731 - tiny test lookup
        descriptor if kind == mcp_toolsets.KIND and extension_id == descriptor.id
        else None)
    provider = mcp_toolsets.ToolsetProvider(
        lookup, timeout_s=0.05, catalog=catalog)
    assert {spec["name"] for spec in provider.specs()} == {
        "toolset_test_slow_fast", "toolset_test_slow_slow"}

    timed_out = provider.call("toolset_test_slow_slow", {})
    assert timed_out["ok"] is False
    assert timed_out["code"] == "toolset_timeout"
    # The sibling tool still works in the same provider instance.
    assert provider.call("toolset_test_slow_fast", {})["ok"] is True

    spoofed = provider.call("toolset_test_slow_fast", {"actor": "operator"})
    assert spoofed["code"] == "identity_rejected"


def test_one_handler_exception_does_not_remove_the_other_tool():
    good = mcp_toolsets.ToolSpec(
        name="toolset_test_failure_good", description="good",
        inputSchema={"type": "object", "properties": {}},
        handler=lambda arguments: {"ok": True})
    bad = mcp_toolsets.ToolSpec(
        name="toolset_test_failure_bad", description="bad",
        inputSchema={"type": "object", "properties": {}},
        handler=lambda arguments: (_ for _ in ()).throw(RuntimeError("boom")))
    descriptor = mcp_toolsets.ToolsetDescriptor(
        id="test.failure", version="1.0.0", protocol=mcp_toolsets.PROTOCOL,
        enabled=True, tools=(good, bad))
    catalog = mcp_toolsets.ToolsetCatalog()
    catalog.add(descriptor)
    provider = mcp_toolsets.ToolsetProvider(
        lambda kind, extension_id: descriptor
        if kind == mcp_toolsets.KIND and extension_id == descriptor.id else None,
        catalog=catalog)
    failed = provider.call("toolset_test_failure_bad", {})
    assert failed["ok"] is False and failed["code"] == "toolset_error"
    assert provider.call("toolset_test_failure_good", {})["ok"] is True


def test_candidate_failure_is_isolated_to_its_toolset():
    class Catalog(mcp_toolsets.ToolsetCatalog):
        def descriptors(self):
            broken = mcp_toolsets.ToolsetDescriptor(
                id="test.broken", version="1.0.0",
                protocol=mcp_toolsets.PROTOCOL, enabled=True,
                tools=(mcp_toolsets.ToolSpec(
                    name="toolset_health", description="reserved",
                    inputSchema={"type": "object", "properties": {}},
                    handler=lambda arguments: {"ok": True}),))
            return (mcp_toolsets._sample_descriptor(), broken)

    broken = Catalog().descriptors()[1]

    def lookup(kind, extension_id):
        if kind != mcp_toolsets.KIND:
            return None
        if extension_id == mcp_toolsets.SAMPLE_ID:
            return mcp_toolsets._sample_descriptor()
        if extension_id == broken.id:
            return broken
        return None

    provider = mcp_toolsets.ToolsetProvider(lookup, catalog=Catalog())
    assert provider.specs() == []
    assert any("toolset_health" in item and "namespace" in item
               for item in provider.diagnostics)


def test_frozen_manifest_lists_and_allows_only_its_existing_specs(sample_enabled,
                                                                 monkeypatch):
    import system1_tool_profiles
    manifest = {
        "version": 2,
        "groups": {"platform": ["look"], "robot": []},
        "specs": [{
            "name": "look", "description": "look",
            "inputSchema": platform_mcp.WIRE_TOOL_SPECS[2]["schema"],
        }],
    }
    monkeypatch.setattr(system1_tool_profiles, "load_manifest",
                        lambda profile: manifest)

    listed = _rpc("tools/list", tool_profile="system1-tools-" + "a" * 24)
    assert [tool["name"] for tool in listed["result"]["tools"]] == ["look"]
    called = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_DESCRIBE, "arguments": {}},
        tool_profile="system1-tools-" + "a" * 24)
    assert called["result"]["isError"] is True
    assert "not enabled" in _text(called).lower()


def test_frozen_stdio_profile_is_not_widened(sample_enabled, monkeypatch):
    manifest = {
        "version": 2,
        "groups": {"platform": ["look"], "robot": []},
        "specs": [{
            "name": "look", "description": "look",
            "inputSchema": platform_mcp.WIRE_TOOL_SPECS[2]["schema"],
        }],
    }
    monkeypatch.setattr(platform_mcp, "_manifest_profile",
                        lambda: ("fixture", manifest))
    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(client, rap_tools=False)
    assert app.registered_tool_names == ["look"]


def test_extension_registry_bridge_uses_trusted_target():
    from plugins.extensions import ExtensionRegistry

    registry = ExtensionRegistry()
    assert mcp_toolsets.register_candidates(registry, enabled=True) == [
        "demo.readonly", mcp_toolsets.SAMPLE_ID]
    spec = registry.resolve(mcp_toolsets.KIND, mcp_toolsets.SAMPLE_ID)
    assert spec is not None and spec.enabled is True
    assert isinstance(spec.target, mcp_toolsets.ToolsetDescriptor)
    demo_spec = registry.resolve(mcp_toolsets.KIND, "demo.readonly")
    assert demo_spec is not None and isinstance(
        demo_spec.target, mcp_toolsets.ToolsetDescriptor)

    lookup = mcp_toolsets.lookup_from_extension_registry(registry)
    selected = lookup(mcp_toolsets.KIND, mcp_toolsets.SAMPLE_ID)
    assert selected is not None and selected.enabled is True
    provider = mcp_toolsets.ToolsetProvider(lookup)
    assert {spec["name"] for spec in provider.specs()} == {
        "toolset_demo_readonly_describe",
        mcp_toolsets.SAMPLE_DESCRIBE, mcp_toolsets.SAMPLE_ECHO}


def test_stdio_omitted_optional_field_matches_http(sample_enabled):
    """The sample's optional ``message`` must not become a sentinel on stdio."""
    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(client, rap_tools=False)
    echo = app._tool_manager.get_tool(mcp_toolsets.SAMPLE_ECHO)
    stdio_payload = asyncio.run(echo.run({}))
    assert stdio_payload["ok"] is True
    assert stdio_payload["message"] == ""

    http_payload = json.loads(_text(_rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO, "arguments": {}})))
    assert http_payload == stdio_payload


def test_ordinary_core_call_never_builds_toolset_provider(sample_enabled,
                                                           monkeypatch):
    """Even with a profile set, a core tools/call must not touch the provider."""
    def fail(*args, **kwargs):
        raise AssertionError("toolset provider built for an ordinary core call")

    monkeypatch.setattr(mcp_toolsets, "provider", fail)
    monkeypatch.setattr(platform_mcp, "CORE_TOOL_SPECS", [{
        "name": "fixture_core",
        "schema": {"type": "object", "properties": {},
                   "additionalProperties": False},
        "fn": lambda **arguments: {"ok": True, "fixture": True},
    }])

    result = agent_mcp._call_tool("fixture_core", {})
    assert result["isError"] is False
    assert json.loads(_text({"result": result}))["fixture"] is True


def test_frozen_manifest_never_builds_toolset_provider(toolset_off, monkeypatch):
    """A frozen call never consults the live toolset provider, even by name."""
    def fail(*args, **kwargs):
        raise AssertionError("toolset provider built for a frozen manifest call")

    monkeypatch.setattr(mcp_toolsets, "provider", fail)
    manifest = {
        "version": 2,
        "groups": {"platform": [], "robot": []},
        "specs": [{
            "name": mcp_toolsets.SAMPLE_ECHO,
            "description": "frozen sample name",
            "inputSchema": {"type": "object", "properties": {}},
        }],
    }
    result = agent_mcp._call_tool(
        mcp_toolsets.SAMPLE_ECHO, {}, tool_manifest=manifest)
    assert result["isError"] is True


def test_rpc_passes_one_injected_lookup_to_list_and_call(toolset_off,
                                                          monkeypatch):
    seen = {}
    lookup = object()

    def catalog(actor="", *, client=None, include_robot=False,
                toolset_lookup=None):
        seen["catalog"] = toolset_lookup
        return []

    def call(name, arguments, *, actor="", owner="", lock_token="",
             tool_manifest=None, toolset_lookup=None, **kwargs):
        seen["call"] = toolset_lookup
        return {"content": [], "isError": False}

    monkeypatch.setattr(agent_mcp, "tool_catalog", catalog)
    monkeypatch.setattr(agent_mcp, "_call_tool", call)
    _rpc("tools/list", toolset_lookup=lookup)
    _rpc("tools/call", {"name": "look", "arguments": {}},
         toolset_lookup=lookup)
    assert seen == {"catalog": lookup, "call": lookup}


def test_injected_lookup_avoids_reparsing_the_profile(toolset_off,
                                                      monkeypatch):
    """The startup lookup is authoritative for both list and call."""
    descriptor = mcp_toolsets._sample_descriptor()

    def lookup(kind, extension_id):
        if kind == mcp_toolsets.KIND and extension_id == descriptor.id:
            return mcp_toolsets.replace(descriptor, enabled=True)
        return None

    def fail(raw):
        raise AssertionError("profile reparsed despite an injected lookup")

    monkeypatch.setattr(mcp_toolsets, "_load_profile_document", fail)
    listed = _rpc("tools/list", toolset_lookup=lookup)
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert {mcp_toolsets.SAMPLE_DESCRIBE, mcp_toolsets.SAMPLE_ECHO} <= names
    called = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO, "arguments": {"message": "once"}},
        toolset_lookup=lookup)
    assert json.loads(_text(called))["message"] == "once"


def _gate_catalog():
    release = threading.Event()

    def blocking(arguments):
        release.wait(2.0)
        return {"ok": True, "released": True}

    fast = mcp_toolsets.ToolSpec(
        name="toolset_test_gate_fast", description="fast",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=lambda arguments: {"ok": True, "value": "fast"})
    slow = mcp_toolsets.ToolSpec(
        name="toolset_test_gate_slow", description="slow",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=blocking)
    descriptor = mcp_toolsets.ToolsetDescriptor(
        id="test.gate", version="1.0.0", protocol=mcp_toolsets.PROTOCOL,
        enabled=True, tools=(fast, slow))
    catalog = mcp_toolsets.ToolsetCatalog()
    catalog.add(descriptor)
    return release, descriptor, catalog


def _lookup_for(descriptor):
    return lambda kind, extension_id: (
        descriptor if kind == mcp_toolsets.KIND and extension_id == descriptor.id
        else None)


def test_inflight_limit_is_per_tool_and_counts_timed_out_workers(capsys):
    release, descriptor, catalog = _gate_catalog()
    provider = mcp_toolsets.ToolsetProvider(
        _lookup_for(descriptor), timeout_s=0.05, catalog=catalog,
        max_inflight_per_tool=1)

    timed_out = provider.call("toolset_test_gate_slow", {})
    assert timed_out["code"] == "toolset_timeout"
    # The timed-out worker is still blocked: its slot stays counted, and the
    # thread is attributable by tool name for the platform's SIGUSR2 census.
    assert provider.inflight_count("toolset_test_gate_slow") == 1
    assert any(thread.name == "mcp-toolset-call:toolset_test_gate_slow"
               for thread in threading.enumerate())
    err = capsys.readouterr().err
    assert "toolset_test_gate_slow" in err and "timed out" in err
    busy = provider.call("toolset_test_gate_slow", {})
    assert busy["code"] == "toolset_busy"
    assert busy["limit"] == 1
    # A different tool has its own slot and is unaffected.
    assert provider.call("toolset_test_gate_fast", {})["ok"] is True

    release.set()
    deadline = time.monotonic() + 2.0
    while provider.inflight_count("toolset_test_gate_slow") and time.monotonic() < deadline:
        time.sleep(0.005)
    assert provider.inflight_count("toolset_test_gate_slow") == 0
    assert provider.call("toolset_test_gate_slow", {})["ok"] is True


def test_handler_exception_text_is_not_returned_and_base_exit_is_bounded():
    secret = "secret-token-must-not-leak"
    bad = mcp_toolsets.ToolSpec(
        name="toolset_test_redact_bad", description="bad",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=lambda arguments: (_ for _ in ()).throw(RuntimeError(secret)))
    exiting = mcp_toolsets.ToolSpec(
        name="toolset_test_redact_exit", description="exit",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=lambda arguments: (_ for _ in ()).throw(SystemExit(secret)))
    good = mcp_toolsets.ToolSpec(
        name="toolset_test_redact_good", description="good",
        inputSchema={"type": "object", "properties": {},
                     "additionalProperties": False},
        handler=lambda arguments: {"ok": True})
    descriptor = mcp_toolsets.ToolsetDescriptor(
        id="test.redact", version="1.0.0", protocol=mcp_toolsets.PROTOCOL,
        enabled=True, tools=(bad, exiting, good))
    catalog = mcp_toolsets.ToolsetCatalog()
    catalog.add(descriptor)
    provider = mcp_toolsets.ToolsetProvider(
        _lookup_for(descriptor), timeout_s=0.5, catalog=catalog)

    for name in ("toolset_test_redact_bad", "toolset_test_redact_exit"):
        result = provider.call(name, {})
        assert result["ok"] is False
        assert result["code"] == "toolset_error"
        assert secret not in json.dumps(result, ensure_ascii=False)
        assert "RuntimeError" not in json.dumps(result, ensure_ascii=False)
        assert "SystemExit" not in json.dumps(result, ensure_ascii=False)
    assert provider.call("toolset_test_redact_good", {})["ok"] is True


def test_diagnostics_are_reported_once_and_exposed_by_stdio(monkeypatch,
                                                            capsys):
    _clear_profiles(monkeypatch)
    monkeypatch.setenv(mcp_toolsets.PROFILE_ENV, _profile({
        "kind": "mcp-toolset", "id": mcp_toolsets.SAMPLE_ID,
        "protocol": "wrong-protocol"}))
    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(client, rap_tools=False)
    diagnostics = tuple(app.toolset_diagnostics)
    assert any("incompatible protocol" in item for item in diagnostics)
    err = capsys.readouterr().err
    assert "[mcp-toolsets]" in err
    assert "incompatible protocol" in err
    # A second read must not print the same diagnostic again.
    mcp_toolsets.report_diagnostics(diagnostics)
    assert "incompatible protocol" not in capsys.readouterr().err


# ── Production selection path: one ExtensionRegistry.selected(kind) ──────────

def _registry_lookup(entries):
    from plugins.extensions import PROFILE_ENV, build_registry

    registry = build_registry({PROFILE_ENV: _profile(*entries)})
    return registry, mcp_toolsets.lookup_from_extension_registry(registry)


def test_registry_selected_toolset_drives_http_and_standalone(toolset_off):
    entry = {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID}
    registry, lookup = _registry_lookup([entry])
    assert lookup.extension_ids == frozenset({mcp_toolsets.SAMPLE_ID})
    assert lookup.registry is registry

    tools = {tool["name"]: tool for tool in _rpc(
        "tools/list", toolset_lookup=lookup)["result"]["tools"]}
    assert set(tools) == {
        "platform", "motion", "look", "rap", "pipeline",
        mcp_toolsets.SAMPLE_DESCRIBE, mcp_toolsets.SAMPLE_ECHO,
    }
    # Omitted optional argument: the call still reaches the trusted handler and
    # the schema default is not materialized into a sentinel.
    called = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO, "arguments": {}},
        toolset_lookup=lookup)
    assert json.loads(_text(called))["message"] == ""

    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(
        client, rap_tools=False, toolset_lookup=lookup)
    assert app.toolset_registry is registry
    assert app.registered_tool_names.count(mcp_toolsets.SAMPLE_ECHO) == 1
    tool = app._tool_manager.get_tool(mcp_toolsets.SAMPLE_ECHO)
    assert asyncio.run(tool.run({}))["message"] == ""


def test_registry_lookup_builds_the_registry_once(toolset_off, monkeypatch):
    import plugins.extensions as extensions

    toolset_off.setenv(mcp_toolsets.PROFILE_ENV, _profile(
        {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID}))
    calls = []
    original = extensions.build_registry

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(extensions, "build_registry", counted)
    lookup = mcp_toolsets.registry_lookup()
    assert calls == [1]
    assert lookup.extension_ids == frozenset({mcp_toolsets.SAMPLE_ID})
    assert lookup.registry.selected(mcp_toolsets.KIND)


def test_registry_disabled_and_duplicate_toolsets_fail_closed(toolset_off):
    entry = {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID}
    _, disabled = _registry_lookup([{**entry, "enabled": False}])
    assert disabled.extension_ids == frozenset()
    assert mcp_toolsets.ToolsetProvider(disabled).specs() == []

    registry, duplicate = _registry_lookup([entry, entry])
    assert registry.is_blocked(mcp_toolsets.KIND) is True
    assert duplicate.extension_ids == frozenset()
    assert mcp_toolsets.ToolsetProvider(duplicate).specs() == []


def test_extra_arguments_fail_in_both_entries(toolset_off):
    _, lookup = _registry_lookup([{
        "kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID}])
    http = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO,
        "arguments": {"message": "x", "extra": 1},
    }, toolset_lookup=lookup)
    assert http["result"]["isError"] is True
    assert "invalid_arguments" in _text(http)

    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006")
    app = platform_mcp.build_mcp(
        client, rap_tools=False, toolset_lookup=lookup)
    tool = app._tool_manager.get_tool(mcp_toolsets.SAMPLE_ECHO)
    with pytest.raises(Exception) as excinfo:
        asyncio.run(tool.run({"message": "x", "extra": 1}))
    assert "extra" in str(excinfo.value).lower()


def test_frozen_profile_remains_authoritative_with_registry_lookup(
        toolset_off, monkeypatch):
    _, lookup = _registry_lookup([{
        "kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID}])
    import system1_tool_profiles
    manifest = {
        "version": 2,
        "groups": {"platform": ["look"], "robot": []},
        "specs": [{
            "name": "look", "description": "look",
            "inputSchema": platform_mcp.WIRE_TOOL_SPECS[2]["schema"],
        }],
    }
    monkeypatch.setattr(system1_tool_profiles, "load_manifest",
                        lambda profile: manifest)
    profile = "system1-tools-" + "a" * 24
    listed = _rpc("tools/list", tool_profile=profile, toolset_lookup=lookup)
    assert [tool["name"] for tool in listed["result"]["tools"]] == ["look"]
    called = _rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_DESCRIBE, "arguments": {}},
        tool_profile=profile, toolset_lookup=lookup)
    assert called["result"]["isError"] is True
    assert "not enabled" in _text(called).lower()


def test_runtime_assembly_builds_one_registry_then_reuses_it(
        toolset_off, monkeypatch):
    from client import runtime
    import plugins.extensions as extensions

    toolset_off.setenv(mcp_toolsets.PROFILE_ENV, _profile(
        {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID}))
    monkeypatch.setattr(runtime, "_extension_registry", None)
    monkeypatch.setattr(runtime, "_mcp_toolset_lookup", None)
    calls = []
    original = extensions.build_registry

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(extensions, "build_registry", counted)
    lookup = runtime._assemble_mcp_toolset_lookup()
    registry = runtime._extensions_registry()
    assert calls == [1]
    assert lookup.registry is registry
    assert lookup.extension_ids == frozenset({mcp_toolsets.SAMPLE_ID})


def test_runtime_mcp_assembly_reuses_the_existing_boot_snapshot(
        toolset_off, monkeypatch):
    """MCP must not refresh/parse a second registry after the process boot."""
    from client import runtime
    from plugins.extensions import PROFILE_ENV, build_registry

    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID})})
    monkeypatch.setattr(runtime, "_extension_registry", registry)
    monkeypatch.setattr(runtime, "_mcp_toolset_lookup", None)
    calls = []
    monkeypatch.setattr(
        runtime, "extension_registry",
        lambda **kwargs: calls.append(kwargs) or registry)

    lookup = runtime._assemble_mcp_toolset_lookup()
    assert calls == [{}], "MCP assembly must not request a refresh"
    assert lookup.registry is registry
    assert lookup.extension_ids == frozenset({mcp_toolsets.SAMPLE_ID})


def test_restart_rebuilds_inventory_but_keeps_boot_device_selection(
        toolset_off, monkeypatch):
    """stop/start may rebuild telemetry/MCP, never hot-swap device providers."""
    from client import runtime
    from plugins.extensions import ExtensionRegistry, ExtensionSpec

    boot = ExtensionRegistry()
    for kind, protocol in (("vla", "vla-registry-v1"),
                           ("rap", "rap-connection-v1")):
        boot.register(ExtensionSpec(
            kind=kind, id=f"lab-{kind}", version="1", protocol=protocol,
            enabled=True, source="test", target={"id": f"lab-{kind}"}))
    monkeypatch.setattr(runtime, "_device_provider_registry", boot)
    monkeypatch.setattr(runtime, "_extension_registry", None)
    monkeypatch.setattr(runtime, "_mcp_toolset_lookup", None)
    monkeypatch.setenv(
        "CEREBELLUM_EXTENSION_PROFILE", '{"schema":1,"extensions":[]}')

    restarted = runtime._extensions_registry()
    assert restarted is not boot
    assert runtime._device_provider_registry is boot
    assert [spec.id for spec in restarted.specs("vla")] == ["lab-vla"]
    assert [spec.id for spec in restarted.specs("rap")] == ["lab-rap"]
    assert any("startup-bound" in item
               for item in restarted.inventory()["diagnostics"])


def test_empty_registry_lookup_keeps_the_core_wire_shape(toolset_off):
    from plugins.extensions import build_registry
    registry = build_registry({})
    lookup = mcp_toolsets.lookup_from_extension_registry(registry)
    assert lookup.extension_ids == frozenset()
    names = [tool["name"] for tool in _rpc(
        "tools/list", toolset_lookup=lookup)["result"]["tools"]]
    assert set(names) == {"platform", "motion", "look", "rap", "pipeline"}

    toolset_off.setenv("CEREBELLUM_MCP_LEGACY_TOOLS", "1")
    names = [tool["name"] for tool in _rpc(
        "tools/list", toolset_lookup=lookup)["result"]["tools"]]
    assert {"platform", "motion", "look", "rap", "pipeline"} <= set(names)
    assert any(name.startswith("xr.") for name in names)
    assert not any(name.startswith("toolset_") for name in names)


# ── Plugin-package static contributions (demo.readonly) ─────────────────────

def test_plugin_contribution_is_default_off_and_manifest_is_data_only(
        toolset_off):
    catalog = mcp_toolsets.candidate_catalog()
    assert not catalog.diagnostics
    demo = catalog.by_id(DEMO_ID)
    assert demo is not None
    assert demo.enabled is False
    assert demo.source == "plugin-contribution"
    assert demo.protocol == mcp_toolsets.PROTOCOL
    assert [tool.name for tool in demo.tools] == [DEMO_TOOL]
    assert demo.tools[0].inputSchema == {
        "type": "object", "properties": {}, "additionalProperties": False}

    manifest = (CEREBELLUM / "plugins" / "mcp_toolsets" / DEMO_ID
                / "manifest.json")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert set(data) == {"kind", "id", "version", "protocol", "enabled"}
    assert data == {
        "kind": mcp_toolsets.KIND, "id": DEMO_ID, "version": demo.version,
        "protocol": mcp_toolsets.PROTOCOL, "enabled": False,
    }

    names = {tool["name"] for tool in agent_mcp.tool_catalog()}
    assert names == CORE_NAMES


def test_plugin_contribution_and_sample_can_be_selected_together(monkeypatch):
    _clear_profiles(monkeypatch)
    monkeypatch.setenv(mcp_toolsets.PROFILE_ENV, _profile(
        {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID},
        {"kind": mcp_toolsets.KIND, "id": DEMO_ID}))
    names = {tool["name"] for tool in _rpc("tools/list")["result"]["tools"]}
    assert names == CORE_NAMES | {
        DEMO_TOOL, mcp_toolsets.SAMPLE_DESCRIBE,
        mcp_toolsets.SAMPLE_ECHO}

    demo = json.loads(_text(_rpc("tools/call", {
        "name": DEMO_TOOL, "arguments": {}})))
    assert demo["ok"] is True and demo["toolset"] == DEMO_ID
    assert demo["read_only"] is True
    sample = json.loads(_text(_rpc("tools/call", {
        "name": mcp_toolsets.SAMPLE_ECHO,
        "arguments": {"message": "parallel"}})))
    assert sample["message"] == "parallel"

    client = platform_mcp.ControlPlaneClient("http://127.0.0.1:9")
    app = platform_mcp.build_mcp(client, rap_tools=False)
    assert {DEMO_TOOL, mcp_toolsets.SAMPLE_DESCRIBE,
            mcp_toolsets.SAMPLE_ECHO} <= set(app.registered_tool_names)
    tool = app._tool_manager.get_tool(DEMO_TOOL)
    payload = asyncio.run(tool.run({}))
    assert payload["toolset"] == DEMO_ID and payload["read_only"] is True


def test_plugin_contribution_disabled_is_not_listed_or_callable(monkeypatch):
    _clear_profiles(monkeypatch)
    monkeypatch.setenv(mcp_toolsets.PROFILE_ENV, _profile({
        "kind": mcp_toolsets.KIND, "id": DEMO_ID, "enabled": False}))
    names = {tool["name"] for tool in _rpc("tools/list")["result"]["tools"]}
    assert names == CORE_NAMES
    response = _rpc("tools/call", {"name": DEMO_TOOL, "arguments": {}})
    assert response["result"]["isError"] is True
    assert "toolset_not_enabled" in _text(response)


def test_broken_plugin_contribution_does_not_hide_the_builtin_sample(
        monkeypatch):
    monkeypatch.setattr(
        mcp_toolsets, "_plugin_contributions",
        lambda: ((), ("demo_readonly: RuntimeError",)))
    catalog = mcp_toolsets.candidate_catalog()
    assert catalog.by_id(mcp_toolsets.SAMPLE_ID) is not None
    assert catalog.by_id(DEMO_ID) is None
    assert any("demo_readonly" in item for item in catalog.diagnostics)


def test_broken_contribution_import_does_not_block_a_healthy_selection(
        monkeypatch, tmp_path):
    """One real static-import failure must stay local and redacted."""
    secret_path = tmp_path / "private" / "broken_contribution.py"
    secret_path.parent.mkdir()
    (tmp_path / "qa_broken_contribution.py").write_text(
        "raise ImportError('cannot import %s')\n" % secret_path,
        encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    from plugins.mcp_toolsets import _contrib

    def _load_broken():
        # This is a real import: the module raises ImportError at import time.
        from qa_broken_contribution import descriptors
        return descriptors

    def _load_healthy():
        from plugins.mcp_toolsets._contrib import demo_readonly
        return demo_readonly.descriptors

    monkeypatch.setattr(_contrib, "LOADERS", (_load_broken, _load_healthy))
    _clear_profiles(monkeypatch)

    from plugins.extensions import PROFILE_ENV, build_registry
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": mcp_toolsets.KIND, "id": DEMO_ID})})
    assert registry.is_blocked(mcp_toolsets.KIND) is False
    assert [spec.id for spec in registry.selected(mcp_toolsets.KIND)] == [
        DEMO_ID]

    diagnostics = registry.inventory()["diagnostics"]
    text = json.dumps(diagnostics)
    assert "contribution import failed (ImportError)" in text
    assert "qa_broken_contribution" not in text
    assert str(secret_path) not in text
    assert "cannot import" not in text


def test_plugin_contribution_diagnostic_text_is_redacted(monkeypatch):
    """Even an unexpected diagnostic string cannot leak a path or raw text."""
    import plugins.mcp_toolsets as plugin_package

    monkeypatch.setattr(
        plugin_package, "load_descriptors",
        lambda host: ((), ("/secret/path.py: boom",)))
    catalog = mcp_toolsets.candidate_catalog()
    assert catalog.by_id(mcp_toolsets.SAMPLE_ID) is not None
    text = json.dumps(catalog.diagnostics)
    assert "contribution unavailable (redacted)" in text
    assert "/secret/path.py" not in text
    assert "boom" not in text


def test_conflicting_plugin_tool_name_is_isolated(monkeypatch):
    conflicting = mcp_toolsets.ToolsetDescriptor(
        id="sample-readonly", version="1.0.0",
        protocol=mcp_toolsets.PROTOCOL, enabled=False,
        source="plugin-contribution",
        tools=(mcp_toolsets.ToolSpec(
            # Same normalized namespace/tool as sample.readonly -> collision.
            name=mcp_toolsets.SAMPLE_DESCRIBE, description="collision",
            inputSchema={"type": "object", "properties": {},
                         "additionalProperties": False},
            handler=lambda arguments: {"ok": True}),))
    monkeypatch.setattr(
        mcp_toolsets, "_plugin_contributions", lambda: ((conflicting,), ()))
    catalog = mcp_toolsets.candidate_catalog()
    assert catalog.by_id(mcp_toolsets.SAMPLE_ID) is not None
    assert catalog.by_id("sample-readonly") is None
    assert any("duplicate mcp-toolset tool" in item
               for item in catalog.diagnostics)


def test_hostile_plugin_descriptor_does_not_hide_the_builtin_sample(
        monkeypatch):
    class Hostile:
        @property
        def id(self):
            raise RuntimeError("hostile descriptor")

    monkeypatch.setattr(
        mcp_toolsets, "_plugin_contributions", lambda: ((Hostile(),), ()))
    catalog = mcp_toolsets.candidate_catalog()
    assert catalog.by_id(mcp_toolsets.SAMPLE_ID) is not None
    assert any("Hostile" in item or "RuntimeError" in item
               for item in catalog.diagnostics)


def test_missing_plugin_package_keeps_the_builtin_sample(monkeypatch,
                                                         tmp_path):
    # Simulate the minimal/older image: no plugins.mcp_toolsets package at all.
    # A truly missing optional root stays noise-free; the sample still works.
    monkeypatch.setitem(sys.modules, "plugins.mcp_toolsets", None)
    monkeypatch.setattr(mcp_toolsets, "_CEREBELLUM_ROOT", tmp_path)
    catalog = mcp_toolsets.candidate_catalog()
    assert [descriptor.id for descriptor in catalog.descriptors()] == [
        mcp_toolsets.SAMPLE_ID]
    assert catalog.names() == frozenset({
        mcp_toolsets.SAMPLE_DESCRIBE, mcp_toolsets.SAMPLE_ECHO})
    assert catalog.diagnostics == []


def test_toolset_namespace_collision_is_rejected_by_the_catalog():
    def descriptor(extension_id):
        return mcp_toolsets.ToolsetDescriptor(
            id=extension_id, version="1.0.0",
            protocol=mcp_toolsets.PROTOCOL, enabled=False,
            tools=(mcp_toolsets.ToolSpec(
                name="toolset_demo_one_ping", description="collision",
                inputSchema={"type": "object", "properties": {},
                             "additionalProperties": False},
                handler=lambda arguments: {"ok": True}),))

    catalog = mcp_toolsets.ToolsetCatalog()
    catalog.add(descriptor("demo.one"))
    # Both ids normalize to the same tool namespace; the second tool must be
    # rejected instead of silently shadowing the first.
    with pytest.raises(mcp_toolsets.ToolsetError,
                       match="duplicate mcp-toolset tool"):
        catalog.add(descriptor("demo-one"))


def test_registry_selects_demo_and_sample_in_parallel(toolset_off):
    registry, lookup = _registry_lookup([
        {"kind": mcp_toolsets.KIND, "id": mcp_toolsets.SAMPLE_ID},
        {"kind": mcp_toolsets.KIND, "id": DEMO_ID},
    ])
    assert lookup.extension_ids == frozenset({
        mcp_toolsets.SAMPLE_ID, DEMO_ID})
    assert registry.is_blocked(mcp_toolsets.KIND) is False
    names = {tool["name"] for tool in _rpc(
        "tools/list", toolset_lookup=lookup)["result"]["tools"]}
    assert names == CORE_NAMES | {
        DEMO_TOOL, mcp_toolsets.SAMPLE_DESCRIBE,
        mcp_toolsets.SAMPLE_ECHO}

    called = json.loads(_text(_rpc("tools/call", {
        "name": DEMO_TOOL, "arguments": {}}, toolset_lookup=lookup)))
    assert called["toolset"] == DEMO_ID


def test_registry_disabled_demo_is_visible_but_not_callable(toolset_off):
    registry, lookup = _registry_lookup([{
        "kind": mcp_toolsets.KIND, "id": DEMO_ID, "enabled": False}])
    assert lookup.extension_ids == frozenset()
    entry = next(item for item in registry.inventory()["extensions"]
                 if item["kind"] == mcp_toolsets.KIND)
    assert entry["status"] == "disabled"
    assert entry["callable"] is False
    assert entry["tools"] == []
    names = {tool["name"] for tool in _rpc("tools/list")["result"]["tools"]}
    assert names == CORE_NAMES


def test_unknown_plugin_toolset_blocks_the_kind(toolset_off):
    registry, lookup = _registry_lookup([
        {"kind": mcp_toolsets.KIND, "id": "demo.missing"}])
    assert registry.is_blocked(mcp_toolsets.KIND) is True
    assert lookup.extension_ids == frozenset()
    names = {tool["name"] for tool in _rpc("tools/list")["result"]["tools"]}
    assert names == CORE_NAMES
