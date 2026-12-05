"""Managed extension profile: boot composition, HTTP contract, migration seed."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

PLATFORM_DIR = Path(__file__).resolve().parents[1]
CEREBELLUM_DIR = PLATFORM_DIR.parent
REPO_ROOT = CEREBELLUM_DIR.parent
for candidate in (PLATFORM_DIR, CEREBELLUM_DIR,
                  CEREBELLUM_DIR / "robot" / "src",
                  CEREBELLUM_DIR / "motion"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from plugins.extensions import (  # noqa: E402
    PROFILE_ENV,
    build_registry,
    legacy_profile_seed,
    validate_managed_profile,
)


def _write_telemetry(root: Path, name: str, *, enabled: bool = True,
                     requires: dict | None = None) -> None:
    child = root / name
    child.mkdir(parents=True)
    lines = [
        f"name: {json.dumps(name)}",
        "version: '1.2.3'",
        "kind: telemetry-source",
        f"enabled: {str(enabled).lower()}",
        "entry: plugin:create",
        f"requires: {json.dumps(requires or {'ros': False})}",
    ]
    (child / "plugin.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (child / "plugin.py").write_text(
        "def create(m):\n    return _P()\n"
        "class _P:\n    name = 'demo'\n"
        "    def start(self):\n        return None\n"
        "    def health(self):\n        return {'status': 'running'}\n",
        encoding="utf-8")


def _write_panel(root: Path, panel_id: str, *, enabled: bool) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{panel_id}.json").write_text(json.dumps({
        "schema": 1, "id": panel_id, "slot": "sysmon.after-header",
        "version": "0.1.0", "protocol": "panel-manifest-v1",
        "enabled": enabled,
    }), encoding="utf-8")


def _ids(registry, kind):
    return [spec.id for spec in registry.selected(kind)]


def _host_telemetry_ids(registry):
    """The legacy host filter applied by start_background_services."""
    out = []
    for spec in registry.selected("telemetry"):
        requires = (getattr(spec.target, "raw", {}) or {}).get("requires") or {}
        if requires.get("ros") or requires.get("sdk"):
            continue
        out.append(spec.id)
    return out


def _post_handler():
    from routes.api_v1_post_mixin import ApiV1PostMixin

    class Handler(ApiV1PostMixin):
        def __init__(self, raw):
            self.rfile = io.BytesIO(raw)
            self.headers = {"Content-Length": str(len(raw))}
            self.sent = None

        def _send(self, status, payload):
            self.sent = (status, payload)

    return Handler


def _get_handler():
    from routes.api_v1_get_mixin import ApiV1GetMixin

    class Handler(ApiV1GetMixin):
        def __init__(self):
            self.sent = None

        def _send(self, status, payload):
            self.sent = (status, payload)

    return Handler


def _post(raw: bytes):
    handler = _post_handler()(raw)
    assert handler._post_api_v1("/api/v1/extensions/manage", raw) is True
    return handler.sent


def _get_manage():
    import server  # noqa: F401 - server is replaced by client.runtime

    handler = _get_handler()()
    assert handler._get_api_v1("/api/v1/extensions/manage", "") is True
    return handler.sent


@pytest.fixture
def management(tmp_path, monkeypatch):
    import server  # noqa: F401 - ensure sys.modules["server"] is runtime
    from client import runtime

    data_root = tmp_path / "data"
    data_root.mkdir()
    path = data_root / "extension_profile.json"
    monkeypatch.setenv("CEREBELLUM_DATA_ROOT", str(data_root))
    monkeypatch.setattr(runtime, "_extension_registry", build_registry({}))

    def boot(authority="legacy", *, legacy_shadow=False):
        monkeypatch.setattr(runtime, "_EXTENSION_PROFILE_BOOT", {
            "authority": authority,
            "managed_path": str(path),
            "injected": authority == "managed",
            "legacy_shadow_override": legacy_shadow,
        })

    boot()
    return types.SimpleNamespace(
        runtime=runtime,
        data_root=data_root,
        path=path,
        boot=boot,
    )


def test_legacy_seed_matches_default_selection_without_ros_sdk_rows(tmp_path):
    telemetry = tmp_path / "telemetry"
    _write_telemetry(telemetry, "normal_telemetry")
    _write_telemetry(telemetry, "ros_gated", requires={"ros": True})
    _write_telemetry(telemetry, "sdk_gated", requires={"sdk": "yes"})
    _write_telemetry(telemetry, "off_telemetry", enabled=False)
    panels = tmp_path / "panels"
    _write_panel(panels, "enabled_panel", enabled=True)
    _write_panel(panels, "off_panel", enabled=False)
    shadow = tmp_path / "shadow"

    legacy = build_registry({}, telemetry_root=telemetry, panel_root=panels,
                            shadow_root=shadow)
    seed = legacy_profile_seed(legacy)

    by_kind = {}
    for entry in seed["extensions"]:
        by_kind.setdefault(entry["kind"], []).append(entry["id"])
    assert by_kind["telemetry"] == ["normal_telemetry"]
    assert by_kind["panel"] == ["enabled_panel"]
    assert sorted(by_kind["watcher"]) == [
        "agent", "human", "link", "none", "rules"]
    assert sorted(by_kind["monitor"]) == ["mid_term", "none"]
    assert by_kind["action"] == ["action.builtin"]
    assert by_kind["teleop"] == ["teleop.builtin"]
    assert not (set(by_kind) & {"vla", "rap", "mcp-toolset", "human-input"})
    assert all("version" not in entry for entry in seed["extensions"])
    assert seed["sample_interval_s"] == 10.0

    migrated = build_registry({PROFILE_ENV: json.dumps(seed)},
                              telemetry_root=telemetry, panel_root=panels,
                              shadow_root=shadow)
    for kind in ("panel", "watcher", "monitor",
                 "action", "teleop", "vla", "rap"):
        assert _ids(migrated, kind) == _ids(legacy, kind), kind
    # The registry keeps ROS/SDK rows installed; the host filter decides what
    # starts.  The seed must reproduce only the host-effective selection.
    assert _ids(migrated, "telemetry") == _host_telemetry_ids(legacy)
    assert migrated.sample_interval_s == legacy.sample_interval_s
    assert not migrated.shadow_profile().enabled


def test_legacy_shadow_profile_is_carried_into_the_seed():
    legacy_env = {
        "CEREBELLUM_SHADOW_WATCHER_PROFILE":
            "plugins/shadow_watchers/profiles/demo.json"}
    legacy = build_registry(legacy_env)
    seed = legacy_profile_seed(legacy)
    shadow = [entry for entry in seed["extensions"]
              if entry["kind"] == "shadow-watcher"]
    assert [entry["id"] for entry in shadow] == ["demo_system0_observer"]
    assert seed["sample_interval_s"] == 10.0

    migrated = build_registry({PROFILE_ENV: json.dumps(seed)})
    assert _ids(migrated, "shadow-watcher") == ["demo_system0_observer"]
    assert _ids(legacy, "shadow-watcher") == _ids(migrated, "shadow-watcher")


@pytest.mark.parametrize("profile, needle", [
    ({"schema": 1, "extensions": [
        {"kind": "telemetry", "id": "does-not-exist"}]}, "unknown extension"),
    ({"schema": 1, "extensions": [
        {"kind": "watcher", "id": "link"},
        {"kind": "watcher", "id": "link"}]}, "duplicate extension"),
    ({"schema": 1, "extensions": [
        {"kind": "watcher", "id": "link", "protocol": "wrong-v9"}]},
     "incompatible protocol"),
    ({"schema": 1, "extensions": [
        {"kind": "watcher", "id": "link", "params": {}}]}, "unsupported keys"),
    ({"schema": 1, "extensions": [
        {"kind": "action", "id": "action.builtin"},
        {"kind": "action", "id": "action.bounded-dt"}]},
     "multiple enabled action providers"),
    ({"schema": 1, "extensions": [
        {"kind": "watcher", "id": "link"},
        {"kind": "watcher", "id": "quiet_link"}]}, "ambiguous selection"),
])
def test_managed_validation_rejects_unusable_profiles(profile, needle):
    diagnostics = validate_managed_profile(profile)
    assert any(needle in item for item in diagnostics), diagnostics


def test_managed_validation_allows_intentional_disable_and_full_legacy_seed():
    assert validate_managed_profile({
        "schema": 1,
        "extensions": [{"kind": "action", "id": "action.bounded-dt",
                        "enabled": False}],
    }) == ()
    seed = legacy_profile_seed(build_registry({}))
    assert validate_managed_profile(seed) == ()


def test_manage_get_exposes_candidates_and_management(management):
    status, payload = _get_manage()
    assert status == 200
    for key in ("schema", "ok", "source", "kinds", "extensions",
                "diagnostics", "candidates", "management"):
        assert key in payload
    management_payload = payload["management"]
    assert management_payload["authority"] == "legacy"
    assert management_payload["writable"] is True
    assert management_payload["active_profile"] is None
    assert management_payload["saved_profile"] is None
    assert management_payload["draft_profile"]["schema"] == 1
    assert management_payload["legacy_shadow_override"] is False
    assert management_payload["pending_restart"] is False

    allowed = {"kind", "id", "version", "protocol", "source",
               "detail", "base"}
    assert payload["candidates"]
    for candidate in payload["candidates"]:
        assert set(candidate) <= allowed
        assert "target" not in candidate and "path" not in candidate
        if candidate["kind"] in ("watcher", "monitor"):
            assert candidate["base"]
    dumped = json.dumps(payload)
    assert str(REPO_ROOT) not in dumped
    assert "/Users/" not in dumped
    for item in payload["extensions"]:
        expected = ("runtime" if item["kind"] in (
            "telemetry", "shadow-watcher") else "selection")
        assert item["status_scope"] == expected


def test_manage_post_saves_only_and_preserves_boot_selection(management):
    body = {
        "schema": 1,
        "extensions": [
            {"kind": "telemetry", "id": "host_monitor"},
            {"kind": "watcher", "id": "link"},
        ],
    }
    boot_registry = management.runtime.extension_registry()
    before = [spec.id for spec in boot_registry.selected("watcher")]
    status, payload = _post(json.dumps(body).encode())
    assert status == 200, payload
    assert payload["ok"] is True
    assert payload["application"] == "restart-required"
    assert payload["management"]["saved_profile"] == body
    assert payload["management"]["pending_restart"] is True
    assert management.path.read_text(encoding="utf-8") == (
        json.dumps(body, ensure_ascii=False, indent=2) + "\n")

    assert management.runtime.extension_registry() is boot_registry
    assert [spec.id for spec in boot_registry.selected("watcher")] == before

    status, refreshed = _get_manage()
    assert status == 200
    assert refreshed["management"]["pending_restart"] is True
    assert refreshed["management"]["draft_profile"] == body


def test_manage_post_rejects_invalid_profiles_without_touching_bytes(management):
    original = {
        "schema": 1,
        "extensions": [{"kind": "telemetry", "id": "host_monitor"}],
    }
    status, _payload = _post(json.dumps(original).encode())
    assert status == 200
    before = management.path.read_bytes()

    invalid = [
        {"schema": 1, "extensions": [
            {"kind": "telemetry", "id": "no_such_extension"}]},
        {"schema": 1, "extensions": [
            {"kind": "watcher", "id": "link"},
            {"kind": "watcher", "id": "link"}]},
        {"schema": 1, "extensions": [
            {"kind": "watcher", "id": "link", "protocol": "nope"}]},
        {"schema": 1, "extensions": [
            {"kind": "watcher", "id": "link", "endpoint": "http://secret"}]},
    ]
    for body in invalid:
        status, payload = _post(json.dumps(body).encode())
        assert status == 400, payload
        assert payload["ok"] is False and payload["diagnostics"]
        assert management.path.read_bytes() == before

    status, payload = _post(b"{not-json")
    assert status == 400 and payload["diagnostics"] == ["invalid json"]
    assert management.path.read_bytes() == before

    huge = (b'{"schema":1,"extensions":[],"pad":"'
            + b"x" * (64 * 1024) + b'"}')
    status, payload = _post(huge)
    assert status == 400
    assert "64 KiB" in payload["diagnostics"][0]
    assert management.path.read_bytes() == before


def test_manage_post_is_conflict_when_external_env_owns_the_profile(management):
    management.boot("env")
    management.path.write_text(json.dumps({"schema": 1, "extensions": []}),
                               encoding="utf-8")
    before = management.path.read_bytes()
    status, payload = _post(json.dumps({
        "schema": 1,
        "extensions": [{"kind": "watcher", "id": "link"}],
    }).encode())
    assert status == 409
    assert payload["ok"] is False
    assert management.path.read_bytes() == before


def test_manage_post_legacy_seed_reports_unchanged(management):
    seed = management.runtime._extension_management_state()["draft_profile"]
    status, payload = _post(json.dumps(seed).encode())
    assert status == 200, payload
    assert payload["application"] == "unchanged"
    assert payload["management"]["pending_restart"] is False
    assert payload["management"]["saved_profile"] == seed


def test_manage_post_write_failure_is_500_without_partial_file(management,
                                                              monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("disk is full")

    monkeypatch.setattr(management.runtime.json_store, "write_json", boom)
    status, payload = _post(json.dumps({
        "schema": 1,
        "extensions": [{"kind": "watcher", "id": "link"}],
    }).encode())
    assert status == 500
    assert payload["ok"] is False
    assert payload["diagnostics"] == ["extension profile write failed"]
    assert not management.path.exists()


def test_manage_get_does_not_show_corrupt_file_as_all_off(management):
    management.boot("managed")
    management.path.write_text("{not-json", encoding="utf-8")
    status, payload = _get_manage()
    assert status == 200
    result = payload["management"]
    assert result["authority"] == "managed"
    assert result["pending_restart"] is True
    assert result["active_profile"] is None
    assert result["saved_profile"] is None
    assert "error" in result
    assert result["draft_profile"]["extensions"]


@pytest.mark.parametrize("raw", [
    {"schema": 1, "extensions": [], "operator_secret": "secret-value-123"},
    {"schema": 1, "extensions": [
        {"kind": "watcher", "id": "link", "params": {"secret": "value"}}]},
])
def test_manage_get_keeps_structural_damage_out_of_the_response(management,
                                                                raw):
    management.boot("managed")
    management.path.write_text(json.dumps(raw), encoding="utf-8")
    status, payload = _get_manage()
    assert status == 200
    result = payload["management"]
    assert result["active_profile"] is None
    assert result["saved_profile"] is None
    assert result["draft_profile"]["extensions"]
    assert "error" in result
    dumped = json.dumps(payload)
    assert "secret-value-123" not in dumped
    assert '"params"' not in dumped


def test_semantic_drift_keeps_saved_profile_and_only_bad_entries_are_dropped(
        management, monkeypatch):
    """Unknown candidates/version drift must stay editable, not be replaced.

    The saved document remains the draft; other custom entries and constraints
    survive an upgrade.  POST still rejects the invalid document, but accepts
    it after the maintenance edit and the next boot applies the remainder.
    """
    invalid = {
        "schema": 1,
        "sample_interval_s": 7,
        "extensions": [
            {"kind": "telemetry", "id": "host_monitor"},
            {"kind": "monitor", "id": "mid_term",
             "protocol": "launch-provider-v1", "version": "999"},
            {"kind": "watcher", "id": "missing_watcher"},
            {"kind": "shadow-watcher", "id": "demo_system0_observer"},
        ],
    }
    management.path.write_text(json.dumps(invalid), encoding="utf-8")
    monkeypatch.setattr(
        management.runtime, "_extension_registry",
        build_registry({PROFILE_ENV: json.dumps(invalid)}))
    management.boot("managed")

    status, payload = _get_manage()
    assert status == 200
    result = payload["management"]
    assert result["authority"] == "managed"
    assert "error" in result
    assert "missing_watcher" in result["error"]
    assert result["saved_profile"] == {
        "schema": 1,
        "sample_interval_s": 7.0,
        "extensions": [
            {"kind": "telemetry", "id": "host_monitor"},
            {"kind": "monitor", "id": "mid_term",
             "protocol": "launch-provider-v1", "version": "999"},
            {"kind": "watcher", "id": "missing_watcher"},
            {"kind": "shadow-watcher", "id": "demo_system0_observer"},
        ],
    }
    assert result["draft_profile"] == result["saved_profile"]
    active_ids = {(entry["kind"], entry["id"])
                  for entry in result["active_profile"]["extensions"]}
    assert active_ids == {
        ("telemetry", "host_monitor"),
        ("shadow-watcher", "demo_system0_observer"),
    }
    assert result["active_profile"]["sample_interval_s"] == 7.0
    assert result["pending_restart"] is True
    before = management.path.read_bytes()

    status, rejected = _post(json.dumps(invalid).encode())
    assert status == 400
    assert rejected["ok"] is False
    assert management.path.read_bytes() == before

    corrected = {
        "schema": 1,
        "sample_interval_s": 7,
        "extensions": [
            {"kind": "telemetry", "id": "host_monitor"},
            {"kind": "monitor", "id": "mid_term",
             "protocol": "launch-provider-v1", "version": "1"},
            {"kind": "shadow-watcher", "id": "demo_system0_observer"},
        ],
    }
    status, saved = _post(json.dumps(corrected).encode())
    assert status == 200, saved
    assert saved["ok"] is True
    assert json.loads(management.path.read_text(encoding="utf-8")) == corrected

    status, refreshed = _get_manage()
    assert status == 200
    fixed = refreshed["management"]
    assert "error" not in fixed
    assert fixed["saved_profile"] == fixed["draft_profile"]
    assert fixed["saved_profile"]["sample_interval_s"] == 7.0
    assert any(entry.get("version") == "1"
               for entry in fixed["saved_profile"]["extensions"])

    booted = _boot_child(management.data_root)
    assert booted["authority"] == "managed"
    assert booted["error"] is None
    assert booted["pending"] is False
    assert booted["sample_interval_s"] == 7.0
    assert booted["selected"]["telemetry"] == ["host_monitor"]
    assert booted["selected"]["monitor"] == ["mid_term"]
    assert booted["selected"]["shadow-watcher"] == ["demo_system0_observer"]
    assert booted["selected"]["watcher"] == []


def test_panel_all_off_keeps_the_management_contract(management):
    status, payload = _post(json.dumps({
        "schema": 1, "extensions": []}).encode())
    assert status == 200, payload
    status, refreshed = _get_manage()
    assert status == 200
    assert refreshed["management"]["saved_profile"]["extensions"] == []
    assert refreshed["management"]["draft_profile"]["extensions"] == []
    panel_kind = [item for item in refreshed["kinds"]
                  if item["kind"] == "panel"][0]
    assert panel_kind["wired"] is True
    assert any(candidate["kind"] == "panel"
               for candidate in refreshed["candidates"])
    # Saving is not a hot apply: the boot registry still has the legacy panel.
    assert [spec.id for spec in
            management.runtime.extension_registry().selected("panel")] == [
        "shadow-watchers"]


def _boot_child(data_root: Path, extra_env=None) -> dict:
    env = dict(os.environ)
    for key in (PROFILE_ENV, "CEREBELLUM_SHADOW_WATCHER_PROFILE"):
        env.pop(key, None)
    env.update({
        "PYTHONPATH": os.pathsep.join([
            str(PLATFORM_DIR), str(CEREBELLUM_DIR),
            str(CEREBELLUM_DIR / "robot" / "src"),
            str(CEREBELLUM_DIR / "motion"),
        ]),
        "CEREBELLUM_DATA_ROOT": str(data_root),
        "CEREBELLUM_SYSTEM0_LEGACY": "1",
    })
    env.update(extra_env or {})
    code = """
import json, os
from client import runtime
payload = runtime._extensions_manage_payload()
registry = runtime.extension_registry()
selected = {
    kind: [spec.id for spec in registry.selected(kind)]
    for kind in ("telemetry", "shadow-watcher", "panel", "watcher",
                 "monitor", "action", "teleop", "mcp-toolset",
                 "human-input", "vla", "rap")
}
print("RESULT:" + json.dumps({
    "source": payload.get("source"),
    "authority": payload["management"].get("authority"),
    "writable": payload["management"].get("writable"),
    "pending": payload["management"].get("pending_restart"),
    "active": payload["management"].get("active_profile"),
    "saved": payload["management"].get("saved_profile"),
    "draft": payload["management"].get("draft_profile"),
    "override": payload["management"].get("legacy_shadow_override"),
    "error": payload["management"].get("error"),
    "env_profile": os.environ.get("CEREBELLUM_EXTENSION_PROFILE"),
    "sample_interval_s": registry.sample_interval_s,
    "selected": selected,
    "kinds": [item["kind"] for item in payload.get("kinds", [])],
    "candidates": len(payload.get("candidates") or ()),
}, sort_keys=True))
"""
    completed = subprocess.run(
        [sys.executable, "-c", code], cwd=str(PLATFORM_DIR), env=env,
        capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr
    for line in completed.stdout.splitlines():
        if line.startswith("RESULT:"):
            return json.loads(line[len("RESULT:"):])
    raise AssertionError("child boot produced no RESULT line:\n"
                         + completed.stdout + completed.stderr)


def test_save_then_restart_applies_the_managed_profile(management):
    body = {
        "schema": 1,
        "extensions": [
            {"kind": "telemetry", "id": "host_monitor"},
            {"kind": "watcher", "id": "link"},
            {"kind": "action", "id": "action.builtin"},
            {"kind": "teleop", "id": "teleop.builtin"},
        ],
    }
    status, payload = _post(json.dumps(body).encode())
    assert status == 200, payload
    assert payload["management"]["pending_restart"] is True

    booted = _boot_child(management.data_root)
    assert booted["source"] == "unified"
    assert booted["authority"] == "managed"
    assert booted["writable"] is True
    assert booted["pending"] is False
    assert booted["saved"] == body
    assert json.loads(booted["env_profile"]) == body
    assert booted["selected"]["telemetry"] == ["host_monitor"]
    assert booted["selected"]["watcher"] == ["link"]
    assert booted["selected"]["monitor"] == []
    assert booted["selected"]["panel"] == []
    assert booted["selected"]["action"] == ["action.builtin"]
    assert booted["selected"]["teleop"] == ["teleop.builtin"]


def test_external_env_wins_over_the_managed_file(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "extension_profile.json").write_text(json.dumps({
        "schema": 1,
        "extensions": [{"kind": "telemetry", "id": "host_monitor"}],
    }), encoding="utf-8")
    external = json.dumps({
        "schema": 1,
        "extensions": [{"kind": "watcher", "id": "link"}],
    })
    booted = _boot_child(data_root, {PROFILE_ENV: external})
    assert booted["source"] == "unified"
    assert booted["authority"] == "env"
    assert booted["writable"] is False
    assert booted["pending"] is False
    assert booted["saved"] is None
    assert booted["env_profile"] == external
    assert booted["selected"]["telemetry"] == []
    assert booted["selected"]["watcher"] == ["link"]


def test_managed_file_takes_over_the_legacy_shadow_env(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "extension_profile.json").write_text(json.dumps({
        "schema": 1,
        "extensions": [{"kind": "telemetry", "id": "host_monitor"}],
    }), encoding="utf-8")
    booted = _boot_child(data_root, {
        "CEREBELLUM_SHADOW_WATCHER_PROFILE":
            "plugins/shadow_watchers/profiles/demo.json",
    })
    assert booted["authority"] == "managed"
    assert booted["override"] is True
    assert booted["selected"]["shadow-watcher"] == []


def test_legacy_boot_exposes_a_migration_seed_and_management_entry(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    booted = _boot_child(data_root)
    assert booted["authority"] == "legacy"
    assert booted["writable"] is True
    assert booted["active"] is None
    assert booted["saved"] is None
    assert booted["pending"] is False
    draft = booted["draft"]
    draft_ids = {}
    for entry in draft["extensions"]:
        draft_ids.setdefault(entry["kind"], []).append(entry["id"])
    assert sorted(draft_ids["watcher"]) == [
        "agent", "human", "link", "none", "rules"]
    assert sorted(draft_ids["monitor"]) == ["mid_term", "none"]
    assert "host_monitor" in draft_ids["telemetry"]
    assert "shadow-watchers" in draft_ids["panel"]
    assert draft_ids["action"] == ["action.builtin"]
    assert draft_ids["teleop"] == ["teleop.builtin"]
    assert not (set(draft_ids) & {"vla", "rap", "mcp-toolset", "human-input"})
    assert booted["selected"]["panel"] == ["shadow-watchers"]
    assert booted["candidates"] > 0


def test_empty_managed_profile_keeps_panel_off_and_management_available(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "extension_profile.json").write_text(json.dumps({
        "schema": 1, "extensions": []}), encoding="utf-8")
    booted = _boot_child(data_root)
    assert booted["authority"] == "managed"
    assert booted["selected"]["panel"] == []
    assert booted["pending"] is False
    assert booted["active"] == {
        "schema": 1, "extensions": [], "sample_interval_s": 10.0}
    assert "panel" in booted["kinds"]
    assert booted["candidates"] > 0
