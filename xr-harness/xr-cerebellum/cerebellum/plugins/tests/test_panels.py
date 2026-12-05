"""Trusted panel manifests + the reusable extension candidate catalog."""
from __future__ import annotations

import json
import sys
from pathlib import Path

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from plugins.extensions import (  # noqa: E402
    PROFILE_ENV,
    ExtensionCandidateCatalog,
    ExtensionError,
    ExtensionSpec,
    build_registry,
)
from plugins.panels import (  # noqa: E402
    PANEL_PROTOCOL,
    PanelManifest,
    discover_manifests,
)


def _profile(*entries, schema=1):
    return json.dumps({"schema": schema, "extensions": list(entries)})


def _manifest(root: Path, panel_id: str, **overrides) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "id": panel_id,
        "slot": "sysmon.after-header",
        "version": "0.1.0",
        "protocol": PANEL_PROTOCOL,
        "enabled": True,
    }
    data.update(overrides)
    path = root / f"{panel_id}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class _Source:
    def __init__(self, name, specs=(), diagnostics=()):
        self.name = name
        self._specs = tuple(specs)
        self.diagnostics = tuple(diagnostics)

    def candidates(self):
        return self._specs


class _BoomSource:
    name = "boom-source"

    def candidates(self):
        raise RuntimeError("private path /opt/secret")


def test_default_registry_advertises_trusted_panel_and_hides_target():
    registry = build_registry({})
    panel = registry.resolve("panel", "shadow-watchers")
    assert panel is not None
    assert panel.enabled is True
    assert panel.protocol == PANEL_PROTOCOL
    assert panel.source == "panel-manifest"
    assert isinstance(panel.target, PanelManifest)
    assert panel.target.slot == "sysmon.after-header"

    inventory = registry.inventory()
    kinds = {item["kind"]: item for item in inventory["kinds"]}
    assert kinds["panel"] == {
        "kind": "panel", "protocol": PANEL_PROTOCOL, "wired": True,
        "blocked": False}
    dumped = json.dumps(inventory)
    assert "target" not in dumped and "manifests/" not in dumped
    public = {item["id"]: item for item in inventory["extensions"]
              if item["kind"] == "panel"}
    assert public["shadow-watchers"] == {
        "kind": "panel", "id": "shadow-watchers", "version": "0.1.0",
        "protocol": PANEL_PROTOCOL, "enabled": True,
        "source": "panel-manifest", "status": "selected",
        "status_scope": "selection",
    }


def test_unified_profile_turns_panel_off_on_and_omitted_hides_it():
    on = build_registry({PROFILE_ENV: _profile(
        {"kind": "panel", "id": "shadow-watchers"})})
    spec = on.resolve("panel", "shadow-watchers")
    assert spec is not None and spec.enabled is True
    assert spec.source == "unified-profile"

    off = build_registry({PROFILE_ENV: _profile(
        {"kind": "panel", "id": "shadow-watchers", "enabled": False})})
    spec = off.resolve("panel", "shadow-watchers")
    assert spec is not None and spec.enabled is False
    assert spec.public()["enabled"] is False
    assert off.selected("panel") == ()

    omitted = build_registry({PROFILE_ENV: _profile(
        {"kind": "telemetry", "id": "host_monitor"})})
    assert omitted.selected("panel") == ()
    assert omitted.specs("panel") == ()


def test_bad_or_unknown_panel_manifest_is_diagnosed_without_hiding_good(tmp_path):
    panels = tmp_path / "panels"
    _manifest(panels, "good-panel")
    (panels / "broken-panel.json").write_text("{not json", encoding="utf-8")
    _manifest(panels, "unknown-slot", slot="main.sidebar")
    registry = build_registry({}, panel_root=panels)
    assert [item.id for item in registry.specs("panel")] == ["good-panel"]
    diagnostics = registry.inventory()["diagnostics"]
    assert any("broken-panel" in item and "JSON" in item for item in diagnostics)
    assert any("unknown-slot" in item and "slot" in item for item in diagnostics)

    selected = build_registry(
        {PROFILE_ENV: _profile({"kind": "panel", "id": "missing-panel"})},
        panel_root=panels)
    assert selected.specs("panel") == ()
    assert any("missing-panel" in item and "unknown extension" in item
               for item in selected.inventory()["diagnostics"])


def test_duplicate_profile_panel_entry_is_diagnosed_once():
    registry = build_registry({PROFILE_ENV: _profile(
        {"kind": "panel", "id": "shadow-watchers"},
        {"kind": "panel", "id": "shadow-watchers", "enabled": False})})
    assert len(registry.specs("panel")) == 1
    assert registry.resolve("panel", "shadow-watchers").enabled is True
    diagnostics = registry.inventory()["diagnostics"]
    assert any("duplicate extension panel/shadow-watchers" in item
               for item in diagnostics)


def test_candidate_catalog_is_typed_diagnoses_conflicts_and_failures():
    catalog = ExtensionCandidateCatalog()
    original = ExtensionSpec(
        kind="panel", id="shadow-watchers", version="0.1.0",
        protocol=PANEL_PROTOCOL, enabled=True, source="builtin")
    assert catalog.add(original, origin="builtin") is True
    assert catalog.add(original, origin="external") is False
    assert any("candidate conflict" in item for item in catalog.diagnostics)

    bad = ExtensionSpec(
        kind="panel", id="bad-protocol", version="0.1.0",
        protocol="wrong-v1", enabled=True, source="test")
    assert catalog.add(bad, origin="bad") is False
    assert any("incompatible protocol" in item for item in catalog.diagnostics)

    assert catalog.add_source(_BoomSource()) == 0
    assert any("candidate source failed" in item
               and "RuntimeError" in item for item in catalog.diagnostics)
    assert all(str(CEREBELLUM_ROOT) not in item for item in catalog.diagnostics)


def test_source_cannot_bypass_protocol_or_builtin_panel():
    # A trusted source still has to match the wired protocol.  A wrong protocol
    # is a fail-closed candidate, not a "reserved/future kind" promotion.
    future = ExtensionSpec(
        kind="vla", id="future_vla", version="0.1.0",
        protocol="vla-v1", enabled=True, source="test")
    conflict = ExtensionSpec(
        kind="panel", id="shadow-watchers", version="0.1.0",
        protocol=PANEL_PROTOCOL, enabled=False, source="test")
    registry = build_registry(
        {PROFILE_ENV: _profile(
            {"kind": "vla", "id": "future_vla"},
            {"kind": "panel", "id": "shadow-watchers"})},
        candidate_sources=(_Source("future-family", (future, conflict),
                                   ("source warning",)),))
    assert registry.specs("vla") == ()
    assert registry.is_blocked("vla") is True
    diagnostics = registry.inventory()["diagnostics"]
    assert any("incompatible protocol" in item for item in diagnostics)
    assert not any("reserved but not wired" in item for item in diagnostics)
    assert any("candidate conflict" in item and "shadow-watchers" in item
               for item in diagnostics)
    assert any("source warning" in item for item in diagnostics)
    panel = registry.resolve("panel", "shadow-watchers")
    assert panel is not None and panel.enabled is True  # built-in manifest won


def test_panel_manifest_loader_is_data_only_and_closed(tmp_path):
    panels = tmp_path / "panels"
    _manifest(panels, "good-panel")
    path = _manifest(panels, "extra-key")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["script"] = "server-delivered.js"
    path.write_text(json.dumps(data), encoding="utf-8")
    manifests, errors = discover_manifests(panels)
    assert [item.id for item in manifests] == ["good-panel"]
    assert any("extra-key" in item and "unsupported" in item for item in errors)


def test_panel_manifest_errors_redact_a_configurable_root(tmp_path):
    panels = tmp_path / "private-panel-root"
    panels.mkdir()
    # A directory named like a manifest makes read_text raise an OSError that
    # carries the absolute configured path.
    (panels / "bad-panel.json").mkdir()
    manifests, errors = discover_manifests(panels)
    assert manifests == ()
    dumped = json.dumps(errors)
    assert str(panels) not in dumped
    assert "<path>" in dumped


def test_panel_diagnostics_survive_broken_str_and_bool():
    from plugins.panels import _safe_text

    class BadText:
        def __str__(self):
            raise RuntimeError("cannot render")

        def __bool__(self):
            raise RuntimeError("cannot test truth")

    text = _safe_text(BadText())
    assert "unprintable" in text
    assert "cannot" not in text


def test_compiled_panel_contributions_match_backend_manifests():
    """Every `definePanel` contribution needs the same id+slot manifest.

    Mirrors the frontend contract test from the Python side, so a backend-only
    CI run still catches a contribution added/renamed without its data row.
    """
    import re

    root = CEREBELLUM_ROOT.parent / "web" / "src" / "panels" / "contributions"
    if not root.is_dir():
        import pytest
        pytest.skip("frontend sources are not present in this checkout")
    pattern = re.compile(
        r"definePanel\(\{\s*id:\s*'([^']+)',\s*slot:\s*'([^']+)'", re.MULTILINE)
    compiled = {}
    for path in sorted(root.glob("*.ts")):
        matches = pattern.findall(path.read_text(encoding="utf-8"))
        assert len(matches) == 1, f"{path.name} 应当恰好声明一个 definePanel"
        panel_id, slot = matches[0]
        assert panel_id not in compiled, f"重复的前端面板 id {panel_id}"
        compiled[panel_id] = slot
    manifests, errors = discover_manifests()
    assert errors == ()
    backend = {item.id: item.slot for item in manifests}
    assert compiled == backend
