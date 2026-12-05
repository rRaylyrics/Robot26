"""Unified extension registry/profile: selection, isolation, compatibility."""
from __future__ import annotations

import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_ROOT = CEREBELLUM_ROOT / "platform"
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))
if str(PLATFORM_ROOT) not in sys.path:
    sys.path.insert(0, str(PLATFORM_ROOT))

import plugins  # noqa: E402
from plugins import motion_providers  # noqa: E402
from plugins.extensions import (  # noqa: E402
    PROFILE_ENV,
    EXTENSION_KINDS,
    ExtensionError,
    ExtensionRegistry,
    ExtensionSpec,
    build_registry,
)
from plugins.shadow_watchers.profile import MAX_PLUGINS  # noqa: E402
from plugins.shadow_watchers.service import ShadowWatcherService  # noqa: E402


def _profile(*entries, schema=1, **extra):
    data = {"schema": schema, "extensions": list(entries)}
    data.update(extra)
    return json.dumps(data)


def _telemetry(root: Path, name: str, *, body: str | None = None, **manifest):
    child = root / name
    child.mkdir(parents=True)
    data = {"name": name, "version": "1.2.3", "kind": "telemetry-source",
            "enabled": True, "entry": "plugin:create"}
    data.update(manifest)
    lines = [f"{key}: {json.dumps(value)}" for key, value in data.items()]
    (child / "plugin.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (child / "plugin.py").write_text(body or (
        "def create(m):\n"
        "    return _P()\n"
        "class _P:\n"
        "    name = 'demo'\n"
        "    def start(self):\n"
        "        return None\n"
        "    def health(self):\n"
        "        return {'status': 'running'}\n"), encoding="utf-8")


def _sample(**overrides):
    state = {"timestamp_unix_ms": 999_800, "backend": "rap", "busy": False,
             "left_joints": 7, "right_joints": 7, "left_pose": 7, "right_pose": 7}
    state.update(overrides.pop("state", {}))
    sample = {"observed_at_ms": 1_000_000, "run_id": "run-1",
              "source": "system0:state", "state": state}
    sample.update(overrides)
    return sample


def _write_shadow(root: Path, plugin_id: str) -> None:
    package = root / plugin_id
    package.mkdir(parents=True, exist_ok=True)
    (package / "manifest.json").write_text(json.dumps({
        "schema": 1, "id": plugin_id, "version": "0.0.1",
        "kind": "shadow-watcher-evaluator", "protocol": "stdin-json-v1",
        "entry": "evaluator.py", "timeout_ms": 500,
    }), encoding="utf-8")
    (package / "evaluator.py").write_text(
        "print('{}')\n", encoding="utf-8")


def _shadow_service(registry):
    return ShadowWatcherService(
        sample=lambda: _sample(), profile=registry.shadow_profile(),
        now_ms=lambda: 1_000_000)


def test_default_keeps_manifest_selection_and_inventory_is_safe():
    registry = build_registry({})
    assert registry.profile_source == "default"
    specs = {item.id: item for item in registry.specs("telemetry")}
    assert specs["host_monitor"].enabled is True
    assert specs["host_monitor"].source == "manifest"
    assert specs["system_monitor"].enabled is False
    assert {item.name for item in registry.telemetry_manifests()} >= {
        "host_monitor", "host_watchdog"}
    assert "system_monitor" not in {item.name for item in registry.telemetry_manifests()}
    assert registry.shadow_profile().enabled is False

    inventory = registry.inventory()
    dumped = json.dumps(inventory)
    assert "/Users/" not in dumped and "plugin.py" not in dumped
    assert inventory["source"] == "default"
    kinds = {item["kind"]: item for item in inventory["kinds"]}
    assert set(kinds) == set(EXTENSION_KINDS)
    assert kinds["telemetry"]["wired"] is True
    assert kinds["shadow-watcher"]["wired"] is True
    assert kinds["watcher"]["wired"] is True
    assert kinds["monitor"]["wired"] is True
    for item in inventory["extensions"]:
        assert "target" not in item and "path" not in item

    # The built-in launch table is mirrored into the one catalog, not copied
    # into a second selection branch.
    assert {item.id for item in registry.selected("watcher")} == {
        "agent", "human", "link", "none", "rules", "wallbrain_choice"}
    assert {item.id for item in registry.selected("monitor")} == {
        "mid_term", "none"}


def test_unified_profile_selects_both_production_consumers_and_wins_over_legacy():
    env = {
        PROFILE_ENV: _profile(
            {"kind": "telemetry", "id": "host_monitor"},
            {"kind": "shadow-watcher", "id": "demo_system0_observer",
             "protocol": "stdin-json-v1", "version": "0.1.0"}),
        # Legacy env must be ignored when the unified profile is set.
        "CEREBELLUM_SHADOW_WATCHER_PROFILE": "profiles/does-not-exist.json",
    }
    registry = build_registry(env)
    assert registry.profile_source == "unified"
    assert registry.inventory()["diagnostics"] == []
    assert [item.name for item in registry.telemetry_manifests()] == ["host_monitor"]
    assert [item.id for item in registry.selected("shadow-watcher")] == [
        "demo_system0_observer"]

    # Telemetry goes through the unchanged plugin lifecycle.
    manifest = registry.telemetry_manifests()[0]
    instance = plugins.load(manifest)
    assert instance.name == "host_monitor"
    assert callable(instance.stop)

    # Shadow goes through the unchanged bounded worker/profile.
    service = _shadow_service(registry)
    try:
        assert service.enabled is True
        assert service.profile.source.startswith("extensions:")
        service._sample_once()
        plugin = service.payload()["plugins"][0]
        assert plugin["id"] == "demo_system0_observer"
        assert plugin["status"] == "running"
        assert plugin["latest_evidence"]["source"] == "system0:state"
    finally:
        service.stop()


def test_legacy_shadow_env_is_preserved_when_unified_profile_is_unset():
    registry = build_registry({
        "CEREBELLUM_SHADOW_WATCHER_PROFILE":
            "plugins/shadow_watchers/profiles/demo.json"})
    assert registry.profile_source == "legacy"
    assert [item.name for item in registry.telemetry_manifests()] >= ["host_monitor"]
    shadow = registry.selected("shadow-watcher")
    assert [item.id for item in shadow] == ["demo_system0_observer"]
    assert shadow[0].source == "legacy-shadow-profile"
    assert [item.id for item in registry.shadow_profile().plugins] == [
        "demo_system0_observer"]


def test_selected_telemetry_uses_the_existing_loader(tmp_path):
    telemetry = tmp_path / "plugins"
    _telemetry(telemetry, "good_telemetry")
    registry = build_registry(
        {PROFILE_ENV: _profile({"kind": "telemetry", "id": "good_telemetry"})},
        telemetry_root=telemetry, shadow_root=tmp_path / "shadow")
    plugins.reset()
    try:
        started = plugins.start_enabled(
            background=False,
            manifests=list(registry.telemetry_manifests()))
        assert started == {"good_telemetry": "running"}
        assert plugins.instances()["good_telemetry"].name == "demo"
    finally:
        plugins.stop_all()
        plugins.reset()


def test_disabled_entries_are_inventory_visible_but_not_started():
    env = {PROFILE_ENV: _profile(
        {"kind": "telemetry", "id": "host_monitor", "enabled": False})}
    registry = build_registry(env)
    spec = registry.resolve("telemetry", "host_monitor")
    assert spec is not None and spec.enabled is False
    assert registry.telemetry_manifests() == ()
    assert registry.inventory()["extensions"][0]["status"] == "disabled"


@pytest.mark.parametrize("payload, needle", [
    (_profile({"kind": "telemetry", "id": "host_monitor"},
              {"kind": "telemetry", "id": "host_monitor"}),
     "duplicate extension"),
    (_profile({"kind": "telemetry", "id": "no_such_plugin"}),
     "unknown extension"),
    (_profile({"kind": "watcher", "id": "future_watcher"}),
     "unknown extension"),
    (_profile({"kind": "telemetry", "id": "host_monitor"}, schema=2),
     "unsupported extension profile schema"),
    (_profile({"kind": "nonsense", "id": "host_monitor"}),
     "unknown extension kind"),
    (_profile({"kind": "telemetry", "id": "host_monitor",
               "protocol": "wrong-v9"}),
     "incompatible protocol"),
    (_profile({"kind": "telemetry", "id": "host_monitor", "version": "0.0.0"}),
     "version mismatch"),
    (_profile({"kind": "telemetry", "id": "host_monitor", "params": {}}),
     "unsupported keys"),
])
def test_strict_profile_rejections_are_diagnosed(payload, needle):
    registry = build_registry({PROFILE_ENV: payload})
    assert registry.profile_source == "unified"
    assert any(needle in item for item in registry.inventory()["diagnostics"])
    if needle == "duplicate extension":
        assert len(registry.inventory()["extensions"]) == 1
    else:
        assert registry.inventory()["extensions"] == []


def test_unified_profile_selects_shipped_watcher_and_monitor():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "watcher", "id": "link", "protocol": "launch-provider-v1",
         "version": "1"},
        {"kind": "monitor", "id": "mid_term"},
    )})
    assert registry.inventory()["diagnostics"] == []
    watcher = registry.resolve("watcher", "link")
    monitor = registry.resolve("monitor", "mid_term")
    assert watcher is not None and watcher.enabled is True
    assert watcher.target.kind == "watcher" and watcher.target.id == "link"
    assert monitor is not None and monitor.enabled is True
    assert monitor.target.kind == "monitor" and monitor.target.id == "mid_term"
    assert "target" not in json.dumps(registry.inventory())


def test_explicitly_disabled_launch_provider_stays_visible_but_not_selected():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "watcher", "id": "link", "enabled": False},
        {"kind": "monitor", "id": "mid_term"},
    )})
    spec = registry.resolve("watcher", "link")
    assert spec is not None and spec.enabled is False
    assert registry.selected("watcher") == ()
    assert registry.is_blocked("watcher") is False


def test_duplicate_launch_entries_block_the_kind():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "watcher", "id": "link"},
        {"kind": "watcher", "id": "link"},
    )})
    assert registry.is_blocked("watcher") is True
    assert any("duplicate extension watcher/link" in item
               for item in registry.inventory()["diagnostics"])


def test_conflicting_launch_candidate_blocks_the_kind():
    from launch.providers import BUILTIN_PROVIDER_CATALOG

    class ConflictSource:
        name = "test:conflict"
        diagnostics = ()

        def candidates(self):
            return [ExtensionSpec(
                kind="watcher", id="link", version="1",
                protocol="launch-provider-v1", enabled=True,
                source="test", target=BUILTIN_PROVIDER_CATALOG["watcher"]["link"])]

    registry = build_registry({}, candidate_sources=[ConflictSource()])
    assert registry.is_blocked("watcher") is True
    assert registry.selected("watcher") == ()
    assert any("candidate conflict" in item
               for item in registry.inventory()["diagnostics"])


def test_malformed_unified_profile_blocks_launch_fallback():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "watcher", "id": "link"}, schema=2)})
    assert registry.is_blocked("watcher") is True
    assert registry.is_blocked("monitor") is True
    assert registry.selected("watcher") == ()
    assert registry.selected("monitor") == ()


def test_missing_dependency_is_isolated_from_a_good_plugin(tmp_path):
    telemetry = tmp_path / "plugins"
    _telemetry(telemetry, "good_telemetry")
    _telemetry(telemetry, "needs_missing", requires={
        "python": ["definitely_missing_extension_module"], "ros": False})
    registry = build_registry(
        {PROFILE_ENV: _profile(
            {"kind": "telemetry", "id": "good_telemetry"},
            {"kind": "telemetry", "id": "needs_missing"})},
        telemetry_root=telemetry, shadow_root=tmp_path / "shadow")
    assert [item.name for item in registry.telemetry_manifests()] == ["good_telemetry"]
    missing = registry.resolve("telemetry", "needs_missing")
    assert missing is not None and missing.enabled is False
    assert "missing dependency" in missing.detail
    assert any("definitely_missing_extension_module" in item
               for item in registry.inventory()["diagnostics"])


def test_bad_manifest_is_skipped_without_hiding_good_candidate(tmp_path):
    telemetry = tmp_path / "plugins"
    _telemetry(telemetry, "good_telemetry")
    _telemetry(telemetry, "bad_entry", entry="../escape:create")
    registry = build_registry(
        {PROFILE_ENV: _profile(
            {"kind": "telemetry", "id": "good_telemetry"},
            {"kind": "telemetry", "id": "bad_entry"})},
        telemetry_root=telemetry, shadow_root=tmp_path / "shadow")
    assert [item.name for item in registry.telemetry_manifests()] == ["good_telemetry"]
    diagnostics = registry.inventory()["diagnostics"]
    assert any("bad_entry" in item and "entry" in item for item in diagnostics)
    assert any("bad_entry" in item and "unknown extension" in item
               for item in diagnostics)


def test_registry_register_resolve_unregister_contract():
    registry = ExtensionRegistry()
    spec = ExtensionSpec(
        kind="telemetry", id="demo_plugin", version="1.0.0",
        protocol="plugin-manifest-v1", enabled=True, source="test")
    registry.register(spec)
    assert registry.resolve("telemetry", "demo_plugin") == spec
    with pytest.raises(ExtensionError):
        registry.register(spec)
    assert registry.unregister("telemetry", "demo_plugin") is True
    assert registry.resolve("telemetry", "demo_plugin") is None
    assert registry.unregister("telemetry", "demo_plugin") is False


def test_extensions_get_route_is_read_only_200(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from routes.api_v1_get_mixin import ApiV1GetMixin

    class Handler(ApiV1GetMixin):
        def __init__(self):
            self.sent = None

        def _send(self, status, payload):
            self.sent = (status, payload)

    contract = {"ok": True, "schema": 1, "source": "default",
                "extensions": [], "diagnostics": []}
    fake = types.ModuleType("server")
    fake._extensions_payload = lambda: contract
    monkeypatch.setitem(sys.modules, "server", fake)
    handler = Handler()
    assert handler._get_api_v1("/api/v1/extensions", "") is True
    assert handler.sent == (200, contract)

    def boom():
        raise RuntimeError("TOPSECRET path /opt/private")

    fake._extensions_payload = boom
    handler._get_api_v1("/api/v1/extensions", "")
    status, payload = handler.sent
    assert status == 200
    assert payload["ok"] is True and payload["extensions"] == []
    assert "TOPSECRET" not in json.dumps(payload)


def test_runtime_shadow_service_uses_unified_selection(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime

    monkeypatch.setenv(PROFILE_ENV, _profile(
        {"kind": "shadow-watcher", "id": "demo_system0_observer"}))
    monkeypatch.setenv("CEREBELLUM_SHADOW_WATCHER_PROFILE",
                       "profiles/does-not-exist.json")
    monkeypatch.setattr(runtime, "_shadow_watchers", None)
    monkeypatch.setattr(runtime, "_extension_registry", None)
    service = runtime._shadow_watchers_service()
    try:
        assert service is not None
        assert service.profile.source.startswith("extensions:")
        assert [item.id for item in service.profile.plugins] == [
            "demo_system0_observer"]
        assert service.profile.profile_error is None
        payload = runtime._extensions_payload()
        assert payload["source"] == "unified"
        assert payload["ok"] is True
        assert "/Users/" not in json.dumps(payload)
    finally:
        if service is not None:
            service.stop()
        monkeypatch.setattr(runtime, "_shadow_watchers", None)
        monkeypatch.setattr(runtime, "_extension_registry", None)


def test_unified_shadow_selection_keeps_the_legacy_family_cap(tmp_path):
    root = tmp_path / "shadow"
    ids = [f"observer_{index:02d}" for index in range(MAX_PLUGINS + 1)]
    for plugin_id in ids:
        _write_shadow(root, plugin_id)
    registry = build_registry(
        {PROFILE_ENV: _profile(*[
            {"kind": "shadow-watcher", "id": plugin_id} for plugin_id in ids])},
        telemetry_root=tmp_path / "telemetry", shadow_root=root)
    assert len(registry.selected("shadow-watcher")) == MAX_PLUGINS
    assert any(f"more than {MAX_PLUGINS} shadow-watcher" in item
               for item in registry.inventory()["diagnostics"])


def test_ros_sdk_truthiness_matches_the_legacy_boot_filter(tmp_path, monkeypatch):
    import plugins.extensions as extensions_mod

    telemetry = tmp_path / "plugins"
    _telemetry(telemetry, "ros_truthy", requires={"ros": "yes", "sdk": 0})
    _telemetry(telemetry, "sdk_truthy", requires={"ros": False, "sdk": "yes"})
    monkeypatch.setattr(
        extensions_mod, "_module_available",
        lambda name: False if name == "rclpy" else True)
    registry = build_registry(
        {PROFILE_ENV: _profile(
            {"kind": "telemetry", "id": "ros_truthy"},
            {"kind": "telemetry", "id": "sdk_truthy"})},
        telemetry_root=telemetry, shadow_root=tmp_path / "shadow")
    ros = registry.resolve("telemetry", "ros_truthy")
    sdk = registry.resolve("telemetry", "sdk_truthy")
    assert ros is not None and ros.enabled is False
    assert "ros:rclpy" in ros.detail and "sdk" not in ros.detail
    assert sdk is not None and sdk.enabled is False
    assert "sdk" in sdk.detail and "ros:rclpy" not in sdk.detail


def test_public_diagnostics_redact_absolute_profile_paths():
    missing = "/tmp/cerebellum-missing-extension-profile.json"
    registry = build_registry({PROFILE_ENV: missing})
    text = json.dumps(registry.inventory())
    assert missing not in text
    assert "/tmp/" not in text
    assert "<path>" in text


def test_boot_registry_is_used_without_rebuild_and_keeps_status(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime

    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "telemetry", "id": "host_monitor"})})
    registry.set_status("telemetry", "host_monitor", "running")
    calls = []

    def boom(**kwargs):
        calls.append(kwargs)
        raise AssertionError("boot registry must be supplied")

    monkeypatch.setattr(runtime, "_shadow_watchers", None)
    monkeypatch.setattr(runtime, "_extensions_registry", boom)
    assert runtime._shadow_watchers_service(registry) is None
    assert calls == []
    assert registry.inventory()["extensions"][0]["status"] == "running"


def test_runtime_clean_stop_discards_service_and_reloads_profile(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime

    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.setenv("CEREBELLUM_SHADOW_WATCHER_PROFILE",
                       "plugins/shadow_watchers/profiles/demo.json")
    monkeypatch.setattr(runtime, "_shadow_watchers", None)
    monkeypatch.setattr(runtime, "_extension_registry", None)
    first = runtime._shadow_watchers_service()
    assert first is not None and first.profile.source != "extensions:" + PROFILE_ENV
    now = int(time.time() * 1000)
    monkeypatch.setattr(
        runtime, "_shadow_watcher_sample",
        lambda: _sample(observed_at_ms=now,
                        state={"timestamp_unix_ms": now - 200}))
    try:
        assert first.start() is True
        assert first.started is True
        runtime._stop_shadow_watchers()
        assert first.started is False
        assert runtime._shadow_watchers is None
        monkeypatch.setenv(PROFILE_ENV, _profile(
            {"kind": "shadow-watcher", "id": "demo_system0_observer"}))
        monkeypatch.delenv("CEREBELLUM_SHADOW_WATCHER_PROFILE", raising=False)
        second = runtime._shadow_watchers_service()
        assert second is not None and second is not first
        assert second.profile.source == "extensions:" + PROFILE_ENV
    finally:
        runtime._stop_shadow_watchers()
        monkeypatch.setattr(runtime, "_shadow_watchers", None)
        monkeypatch.setattr(runtime, "_extension_registry", None)


def test_runtime_slow_stop_retains_service_and_prevents_double_sampling(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime

    started = threading.Event()
    release = threading.Event()

    def sampler():
        started.set()
        release.wait(2)

    thread = threading.Thread(target=sampler, daemon=True, name="fake-shadow")
    thread.start()
    assert started.wait(1)
    stop = threading.Event()
    stop.set()

    class FakeService:
        def stop(self, timeout_s=None):
            return None

    fake = FakeService()
    fake._thread = thread
    fake._stop = stop
    monkeypatch.setattr(runtime, "_shadow_watchers", fake)
    calls = []

    def no_build(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(runtime, "_extensions_registry", no_build)
    try:
        runtime._stop_shadow_watchers()
        assert runtime._shadow_watchers is fake
        # A still-live old sampler wins over the new selection: no second
        # service and no registry rebuild while it is alive.
        assert runtime._shadow_watchers_service() is fake
        assert calls == []
    finally:
        release.set()
        thread.join(1)
        monkeypatch.setattr(runtime, "_shadow_watchers", fake)
        # Once the old thread is gone, a stopped service is discarded and the
        # supplied current registry is used.
        assert runtime._shadow_watchers_service(
            build_registry({PROFILE_ENV: _profile(
                {"kind": "telemetry", "id": "host_monitor"})})) is None
        assert runtime._shadow_watchers is None
        monkeypatch.setattr(runtime, "_shadow_watchers", None)
        monkeypatch.setattr(runtime, "_extension_registry", None)


def test_candidate_diagnostics_survive_broken_str_and_bool(monkeypatch):
    """A hostile source object must not abort the whole inventory pass."""
    from plugins.extensions import ExtensionCandidateCatalog

    class BadText:
        def __str__(self):
            raise RuntimeError("cannot render")

        def __bool__(self):
            raise RuntimeError("cannot test truth")

    class BadSource:
        name = BadText()

        def candidates(self):
            return [ExtensionSpec(
                kind=BadText(), id="bad", version="1",
                protocol="launch-provider-v1", enabled=True, source="test")]

    class GoodSource:
        name = "good-source"
        diagnostics = (BadText(),)

        def candidates(self):
            return [ExtensionSpec(
                kind="panel", id="good-panel", version="1",
                protocol="panel-manifest-v1", enabled=True, source="test")]

    catalog = ExtensionCandidateCatalog()
    assert catalog.add_source(BadSource()) == 0
    assert catalog.add_source(GoodSource()) == 1
    text = json.dumps(catalog.diagnostics)
    assert "candidate source failed" not in text
    assert "unprintable" in text
    assert any("good-source" in item for item in catalog.diagnostics)


def test_runtime_public_accessor_reuses_the_boot_registry(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime
    from plugins import extensions as extensions_mod

    calls = []
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "watcher", "id": "link"})})

    def build_once(**kwargs):
        calls.append(kwargs)
        return registry

    monkeypatch.setattr(runtime, "_extension_registry", None)
    monkeypatch.setattr(extensions_mod, "build_registry", build_once)
    assert runtime.extension_registry() is registry
    assert runtime.extensions_registry() is registry
    assert runtime.extension_registry() is registry
    assert calls == [{}]


def test_build_registry_isolates_a_source_with_broken_diagnostics():
    class BadText:
        def __str__(self):
            raise RuntimeError("cannot render")

        def __bool__(self):
            raise RuntimeError("cannot test truth")

    class BadSource:
        name = BadText()
        diagnostics = (BadText(),)

        def candidates(self):
            raise RuntimeError(BadText())

    registry = build_registry({}, candidate_sources=[BadSource()])
    diagnostics = registry.inventory()["diagnostics"]
    text = json.dumps(diagnostics)
    assert any("candidate source failed" in item for item in diagnostics)
    assert "unprintable" in text
    # The fixed panel/telemetry inventory still exists.
    assert registry.resolve("panel", "shadow-watchers") is not None


# ── MCP toolset kind: one real plugins subdir, data-only, fail closed ─────────

def _mcp_entry(**overrides):
    entry = {"kind": "mcp-toolset", "id": "sample.readonly"}
    entry.update(overrides)
    return entry


def test_mcp_toolset_candidate_is_a_data_manifest_under_plugins():
    from plugins.extensions import (
        MCP_TOOLSET_ROOT,
        _MCPToolsetCandidateSource,
    )

    assert MCP_TOOLSET_ROOT == CEREBELLUM_ROOT / "plugins" / "mcp_toolsets"
    source = _MCPToolsetCandidateSource()
    candidates = tuple(source.candidates())
    by_id = {candidate.id: candidate for candidate in candidates}
    assert set(by_id) == {"demo.readonly", "sample.readonly"}
    candidate = by_id["sample.readonly"]
    assert candidate.source == "plugin-manifest"
    assert candidate.protocol == "mcp-toolset-v1"
    assert candidate.target.protocol == "mcp-toolset-v1"
    assert candidate.target.__class__.__name__ == "ToolsetDescriptor"
    # The plugin-package static contribution uses the same trusted type; the
    # manifest carries no module/path/code field.
    demo = by_id["demo.readonly"]
    assert demo.source == "plugin-manifest"
    assert demo.target.__class__.__name__ == "ToolsetDescriptor"
    assert [tool.name for tool in demo.target.tools] == [
        "toolset_demo_readonly_describe"]
    assert source.diagnostics == ()


def test_mcp_toolset_underscore_manifest_dir_is_not_skipped(
        tmp_path, monkeypatch):
    """Only ``_contrib``/``__pycache__`` are internal; other ids survive.

    The pre-contribution discovery skipped only dot-directories, so an id such
    as ``legacy_under.readonly`` was always a valid declarative candidate.
    """
    from plugins.extensions import _MCPToolsetCandidateSource
    import mcp_toolsets

    root = tmp_path / "mcp_toolsets"

    def _manifest(name, extension_id):
        child = root / name
        child.mkdir(parents=True)
        (child / "manifest.json").write_text(json.dumps({
            "kind": "mcp-toolset", "id": extension_id, "version": "1.0.0",
            "protocol": "mcp-toolset-v1", "enabled": False,
        }), encoding="utf-8")

    _manifest("legacy_under.readonly", "legacy_under.readonly")
    # A valid manifest in either internal directory must never be scanned.
    _manifest("_contrib", "_contrib")
    _manifest("__pycache__", "__pycache__")

    class Catalog:
        diagnostics = ()

        def by_id(self, extension_id):
            if extension_id == "legacy_under.readonly":
                return types.SimpleNamespace(
                    version="1.0.0", protocol="mcp-toolset-v1")
            return None

    monkeypatch.setattr(mcp_toolsets, "candidate_catalog", lambda: Catalog())
    source = _MCPToolsetCandidateSource(root)
    candidates = tuple(source.candidates())
    assert [candidate.id for candidate in candidates] == [
        "legacy_under.readonly"]
    assert source.diagnostics == ()


def test_unified_profile_wires_the_mcp_toolset_kind():
    registry = build_registry({PROFILE_ENV: _profile(_mcp_entry())})
    assert registry.is_blocked("mcp-toolset") is False
    selected = registry.selected("mcp-toolset")
    assert [spec.id for spec in selected] == ["sample.readonly"]
    assert selected[0].target.__class__.__name__ == "ToolsetDescriptor"

    payload = registry.inventory()
    kind = next(item for item in payload["kinds"]
                if item["kind"] == "mcp-toolset")
    assert kind["wired"] is True and kind["blocked"] is False
    entry = next(item for item in payload["extensions"]
                 if item["kind"] == "mcp-toolset")
    assert entry["status"] == "selected"
    assert entry["callable"] is True
    assert entry["tools"] == [
        "toolset_sample_readonly_describe",
        "toolset_sample_readonly_echo",
    ]


def test_disabled_mcp_toolset_is_visible_but_not_callable():
    registry = build_registry({PROFILE_ENV: _profile(
        _mcp_entry(enabled=False))})
    assert registry.selected("mcp-toolset") == ()
    entry = next(item for item in registry.inventory()["extensions"]
                 if item["kind"] == "mcp-toolset")
    assert entry["status"] == "disabled"
    assert entry["callable"] is False
    assert entry["tools"] == []


def test_duplicate_mcp_toolset_entries_block_the_kind():
    registry = build_registry({PROFILE_ENV: _profile(
        _mcp_entry(), _mcp_entry())})
    assert registry.is_blocked("mcp-toolset") is True
    assert registry.selected("mcp-toolset") == ()
    entry = next(item for item in registry.inventory()["extensions"]
                 if item["kind"] == "mcp-toolset")
    assert entry["callable"] is False
    assert entry["tools"] == []


def test_unknown_mcp_toolset_entry_blocks_the_kind():
    registry = build_registry({PROFILE_ENV: _profile(
        _mcp_entry(id="sample.missing"))})
    assert registry.is_blocked("mcp-toolset") is True
    assert registry.selected("mcp-toolset") == ()


def test_declarative_mcp_toolset_manifest_cannot_carry_code(tmp_path):
    root = tmp_path / "mcp_toolsets"
    child = root / "sample.readonly"
    child.mkdir(parents=True)
    (child / "manifest.json").write_text(json.dumps({
        "kind": "mcp-toolset", "id": "sample.readonly",
        "version": "1.0.0", "protocol": "mcp-toolset-v1",
        "enabled": False, "entry": "evil:run",
    }), encoding="utf-8")
    registry = build_registry(
        {PROFILE_ENV: _profile(_mcp_entry())}, mcp_toolset_root=root)
    assert registry.is_blocked("mcp-toolset") is True
    diagnostics = registry.inventory()["diagnostics"]
    assert any("unsupported manifest keys" in item for item in diagnostics)


def test_default_registry_keeps_every_mcp_toolset_off():
    registry = build_registry({})
    assert registry.selected("mcp-toolset") == ()
    assert registry.is_blocked("mcp-toolset") is False


# --------------------------------------------------------- motion providers ---

def test_default_registers_builtin_action_and_teleop():
    registry = build_registry({})
    kinds = {item["kind"]: item for item in registry.inventory()["kinds"]}
    assert kinds["action"]["wired"] is True
    assert kinds["action"]["protocol"] == "action-policy-v1"
    assert kinds["teleop"]["wired"] is True
    assert kinds["teleop"]["protocol"] == "teleop-mapping-v1"
    for kind in ("action", "teleop"):
        spec = registry.resolve(kind, motion_providers.BUILTIN_IDS[kind])
        assert spec is not None and spec.enabled is True
        resolved, provider, selected = motion_providers.resolve(registry, kind)
        assert selected is False
        assert resolved.id == motion_providers.BUILTIN_IDS[kind]
        assert provider is motion_providers.BUILTIN_PROVIDERS[kind]


def test_unified_profile_selects_shipped_action_and_teleop_examples():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.bounded-dt"},
        {"kind": "teleop", "id": "teleop.gripper-safe"})})
    assert registry.profile_source == "unified"
    assert [item.id for item in registry.selected("action")] == [
        "action.bounded-dt"]
    assert [item.id for item in registry.selected("teleop")] == [
        "teleop.gripper-safe"]
    action_spec, action_provider, action_selected = motion_providers.resolve(
        registry, "action")
    teleop_spec, teleop_provider, teleop_selected = motion_providers.resolve(
        registry, "teleop")
    assert action_selected is True and teleop_selected is True
    assert action_spec.id == "action.bounded-dt"
    assert teleop_spec.id == "teleop.gripper-safe"
    assert isinstance(action_provider, motion_providers.BoundedActionPolicy)
    assert isinstance(
        teleop_provider, motion_providers.GripperSafeTeleopAdapter)
    dumped = json.dumps(registry.inventory())
    assert "target" not in dumped and "module" not in dumped
    # The profile only names IDs; no arbitrary code/import field is accepted.
    assert not any("reserved but not wired" in item
                   for item in registry.inventory()["diagnostics"])


def test_shipped_motion_profile_example_selects_both_kinds():
    profile = CEREBELLUM_ROOT / "plugins/profiles/motion-providers.json"
    registry = build_registry({PROFILE_ENV: str(profile)})
    assert registry.profile_source == "unified"
    assert [item.id for item in registry.selected("action")] == [
        "action.bounded-dt"]
    assert [item.id for item in registry.selected("teleop")] == [
        "teleop.gripper-safe"]
    for kind in ("action", "teleop"):
        _spec, _provider, selected = motion_providers.resolve(registry, kind)
        assert selected is True


def test_explicitly_disabled_motion_entry_refuses_without_fallback():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.bounded-dt", "enabled": False})})
    spec = registry.resolve("action", "action.bounded-dt")
    assert spec is not None and spec.enabled is False
    assert registry.selected("action") == ()
    with pytest.raises(motion_providers.MotionProviderError) as raised:
        motion_providers.resolve(registry, "action")
    assert "explicitly disabled" in str(raised.value)
    # The other motion kind was not configured, so it still uses builtin.
    resolved, _provider, selected = motion_providers.resolve(registry, "teleop")
    assert selected is False and resolved.id == "teleop.builtin"


def test_unknown_action_id_blocks_only_that_kind():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.no-such"},
        {"kind": "teleop", "id": "teleop.gripper-safe"})})
    assert registry.is_blocked("action") is True
    assert registry.is_blocked("teleop") is False
    with pytest.raises(motion_providers.MotionProviderError):
        motion_providers.resolve(registry, "action")
    _spec, _provider, selected = motion_providers.resolve(registry, "teleop")
    assert selected is True


def test_duplicate_motion_entry_blocks_the_kind():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.bounded-dt"},
        {"kind": "action", "id": "action.bounded-dt"})})
    assert registry.is_blocked("action") is True
    assert any("duplicate extension action/action.bounded-dt" in item
               for item in registry.inventory()["diagnostics"])
    with pytest.raises(motion_providers.MotionProviderError):
        motion_providers.resolve(registry, "action")


def test_motion_entry_rejects_arbitrary_code_or_path_keys():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.bounded-dt",
         "module": "evil.action_policy", "entry": "create"})})
    assert registry.is_blocked("action") is True
    diagnostics = registry.inventory()["diagnostics"]
    assert any("unsupported keys" in item and "module" in item
               for item in diagnostics)
    with pytest.raises(motion_providers.MotionProviderError):
        motion_providers.resolve(registry, "action")


def test_motion_entry_with_reserved_channel_blocks_instead_of_fallback():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.bounded-dt",
         "channel": "operator_input"},
        {"kind": "teleop", "id": "teleop.gripper-safe",
         "channel": "operator_input"})})
    diagnostics = registry.inventory()["diagnostics"]
    assert sum(
        item.startswith("extensions[")
        and "channel is only valid for human-input" in item
        for item in diagnostics) == 2
    for kind in ("action", "teleop"):
        assert registry.is_blocked(kind) is True
        assert registry.selected(kind) == ()
        # The explicit selection must refuse, never resolve the builtin.
        with pytest.raises(motion_providers.MotionProviderError):
            motion_providers.resolve(registry, kind)


def test_reserved_channel_on_best_effort_kind_stays_a_diagnostic():
    class _PanelSource:
        name = "test-panel"
        diagnostics = ()

        def candidates(self):
            return (ExtensionSpec(
                kind="panel", id="demo", version="1",
                protocol="panel-manifest-v1", enabled=True, source="test"),)

    registry = build_registry(
        {PROFILE_ENV: _profile(
            {"kind": "panel", "id": "demo", "channel": "operator_input"})},
        candidate_sources=(_PanelSource(),))
    assert registry.is_blocked("panel") is False
    assert registry.selected("panel") == ()
    assert any("channel is only valid for human-input" in item
               for item in registry.inventory()["diagnostics"])


def test_unknown_profile_kind_blocks_motion_kinds():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "nonsense", "id": "whatever"})})
    assert registry.is_blocked("action") is True
    assert registry.is_blocked("teleop") is True
    for kind in ("action", "teleop"):
        with pytest.raises(motion_providers.MotionProviderError):
            motion_providers.resolve(registry, kind)


def test_malformed_profile_blocks_motion_kinds():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "action", "id": "action.bounded-dt"}, schema=2)})
    assert registry.is_blocked("action") is True
    assert registry.is_blocked("teleop") is True


def test_conflicting_motion_candidate_blocks_the_kind():
    class ConflictSource:
        name = "test:action-conflict"
        diagnostics = ()

        def candidates(self):
            return [ExtensionSpec(
                kind="action", id="action.builtin", version="1",
                protocol="action-policy-v1", enabled=True, source="test",
                target=motion_providers.BUILTIN_PROVIDERS["action"])]

    registry = build_registry({}, candidate_sources=[ConflictSource()])
    assert registry.is_blocked("action") is True
    assert registry.selected("action") == ()
    assert any("candidate conflict" in item
               for item in registry.inventory()["diagnostics"])
    with pytest.raises(motion_providers.MotionProviderError):
        motion_providers.resolve(registry, "action")
    # Teleop has no conflict and keeps its built-in default.
    _spec, _provider, selected = motion_providers.resolve(registry, "teleop")
    assert selected is False
