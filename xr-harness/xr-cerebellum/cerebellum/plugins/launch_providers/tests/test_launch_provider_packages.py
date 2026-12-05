"""Data-only watcher/monitor provider packages + production selection."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[3]
PLATFORM_ROOT = CEREBELLUM_ROOT / "platform"
for _path in (str(CEREBELLUM_ROOT), str(PLATFORM_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from plugins.extensions import PROFILE_ENV, build_registry  # noqa: E402
from plugins.launch_providers import (  # noqa: E402
    MANIFEST_ROOT,
    LaunchProviderPackageError,
    candidates,
    discover,
    parse_manifest,
)
from plugins.launch_providers.catalog import PROFILE_EXAMPLE  # noqa: E402


def _manifest(root: Path, package_id: str, **overrides):
    root.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "kind": "watcher",
        "id": package_id,
        "version": "1",
        "protocol": "launch-provider-v1",
        "base": "link",
        "overrides": {"judge_interval_s": 1.5},
    }
    data.update(overrides)
    path = root / f"{package_id}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _profile(entries):
    return json.dumps({"schema": 1, "extensions": list(entries)})


def test_default_discovery_ships_inert_examples():
    packages, errors = discover()
    assert errors == ()
    ids = {(item.kind, item.id) for item in packages}
    assert ids == {
        ("watcher", "quiet_link"),
        ("watcher", "strict_rules"),
        ("monitor", "wide_monitor"),
    }
    specs, spec_errors = candidates()
    assert spec_errors == ()
    assert all(spec.enabled is False for spec in specs)
    assert all(spec.source == "launch-provider-package" for spec in specs)
    # The manifests contain no executable entry point, host/secret field or
    # host-safety override: examples must not demo a silent safety downgrade.
    forbidden = {"entry", "module", "target", "argv", "command", "stop_file",
                 "api_key", "env", "path"}
    host_safety = {"enforce_stop", "watcher_states", "motion_judge_enabled",
                   "motion_judge_timeout_s", "home_judge_enabled",
                   "thinking", "thinking_judge", "eff_link_confirm_n",
                   "eff_human_confirm_n", "eff_link_confirm_window",
                   "mistake_confirm_n", "correction_cycles",
                   "max_corrections_per_step", "watcher_scheme",
                   "watcher_type", "execution_scheme", "motion_addr"}
    for path in MANIFEST_ROOT.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert not (set(data) & forbidden), (path.name, set(data) & forbidden)
        manifest_overrides = set(data.get("overrides") or {})
        assert not (manifest_overrides & forbidden), (
            path.name, manifest_overrides & forbidden)
        assert not (manifest_overrides & host_safety), (
            path.name, manifest_overrides & host_safety)


def test_default_registry_keeps_the_builtin_catalog_and_examples_disabled():
    registry = build_registry({})
    assert {item.id for item in registry.selected("watcher")} == {
        "agent", "human", "link", "none", "rules", "wallbrain_choice"}
    assert {item.id for item in registry.selected("monitor")} == {
        "mid_term", "none"}
    quiet = registry.resolve("watcher", "quiet_link")
    assert quiet is not None and quiet.enabled is False
    wide = registry.resolve("monitor", "wide_monitor")
    assert wide is not None and wide.enabled is False


def test_structured_example_profile_selects_packages():
    registry = build_registry({PROFILE_ENV: PROFILE_EXAMPLE})
    assert registry.profile_source == "unified"
    assert registry.inventory()["diagnostics"] == []
    watcher = registry.resolve("watcher", "quiet_link")
    monitor = registry.resolve("monitor", "wide_monitor")
    assert watcher is not None and watcher.enabled is True
    assert watcher.source == "unified-profile"
    assert monitor is not None and monitor.enabled is True
    assert monitor.source == "unified-profile"


def test_bad_override_is_diagnosed_at_discovery_and_selection_fails_closed(tmp_path):
    packages = tmp_path / "manifests"
    _manifest(packages, "escape_link", overrides={"stop_file": "/tmp/escape"})
    _manifest(packages, "good_link")
    specs, errors = candidates(packages)
    assert [spec.id for spec in specs] == ["good_link"]
    assert any("escape_link" in item and "unsupported watcher override" in item
               for item in errors)

    registry = build_registry(
        {PROFILE_ENV: _profile([
            {"kind": "watcher", "id": "escape_link"}])},
        launch_provider_root=packages)
    assert registry.is_blocked("watcher") is True
    assert any("escape_link" in item for item in registry.inventory()["diagnostics"])


def test_manifest_rejects_code_paths_and_secret_fields(tmp_path):
    for key, value in (
        ("entry", "plugin:build"),
        ("target", "/tmp/runner.py"),
        ("argv", ["/bin/sh"]),
        ("stop_file", "/tmp/stop"),
        ("api_key", "secret"),
    ):
        data = {
            "schema": 1, "kind": "watcher", "id": "bad", "base": "link",
            key: value,
        }
        with pytest.raises(LaunchProviderPackageError, match="unsupported"):
            parse_manifest(data, fallback_id="bad")


def test_manifest_id_must_match_file_and_base_must_not_be_no_process(tmp_path):
    packages = tmp_path / "manifests"
    _manifest(packages, "file_name", id="other_name")
    _manifest(packages, "agent_wrap", base="agent")
    _packages, errors = discover(packages)
    assert _packages == ()
    assert any("file_name" in item and "does not match" in item for item in errors)
    assert any("agent_wrap" in item and "no-process" in item for item in errors)


def test_package_diagnostics_redact_configurable_root(tmp_path):
    packages = tmp_path / "private-root"
    packages.mkdir()
    path = packages / "broken.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0)
    try:
        _packages, errors = discover(packages)
    finally:
        path.chmod(0o600)
    dumped = json.dumps(errors)
    assert errors
    assert str(packages) not in dumped
    assert "<path>" in dumped


def test_manifest_can_use_plugin_package_layout_and_enabled_metadata(tmp_path):
    package = tmp_path / "manifests" / "nested_link"
    package.mkdir(parents=True)
    (package / "manifest.json").write_text(json.dumps({
        "schema": 1, "kind": "watcher", "id": "nested_link",
        "version": "1", "base": "link", "enabled": True,
        "overrides": {"judge_interval_s": 1.5},
    }), encoding="utf-8")
    packages, errors = discover(package.parent)
    assert errors == ()
    assert [(item.kind, item.id, item.enabled) for item in packages] == [
        ("watcher", "nested_link", True)]
    # Even enabled metadata is inert until a unified profile selects it.
    specs, spec_errors = candidates(package.parent)
    assert spec_errors == ()
    assert specs[0].enabled is False


def test_host_safety_overrides_fail_closed_with_value_free_diagnostics(tmp_path):
    packages = tmp_path / "manifests"
    cases = [
        ("enforce_stop", False),
        ("watcher_states", ["complete"]),
        ("motion_judge_enabled", False),
        ("thinking_judge", False),
        ("mistake_confirm_n", 0),
        ("watcher_scheme", "rules"),
        ("motion_addr", "/tmp/secret-device"),
    ]
    for index, (key, value) in enumerate(cases):
        _manifest(packages, f"unsafe_{index}", overrides={key: value})
    _manifest(packages, "good_link")

    specs, errors = candidates(packages)
    assert [spec.id for spec in specs] == ["good_link"]
    assert len(errors) == len(cases)
    dumped = json.dumps(errors)
    for key, value in cases:
        matching = [item for item in errors if key in item]
        assert matching, (key, errors)
        assert all("host safety field" in item for item in matching)
        # The declared value/path never leaks into that package's diagnostic.
        assert repr(value) not in "\n".join(matching)
    assert "secret-device" not in dumped
    assert str(packages) not in dumped

    registry = build_registry(
        {PROFILE_ENV: _profile([
            {"kind": "watcher", "id": "unsafe_0"}])},
        launch_provider_root=packages)
    assert registry.is_blocked("watcher") is True
    assert any(
        "host safety field" in item
        for item in registry.inventory()["diagnostics"])
