"""Persisted provider selection must never silently become another robot."""
from __future__ import annotations

import copy
import grpc
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import data_sources.json_store as json_store  # noqa: E402
import data_sources.system0_registry as system0_registry  # noqa: E402
import system0  # noqa: E402

# Importing the run domain needs these server defaults even though every test
# injects an isolated fake server below.
_import_server = types.ModuleType("server")
_import_server.RUN_MODE_DEFAULT = "joint"
_import_server.WATCHER_TYPE_DEFAULT = "vlm"
_import_server.WATCHER_BACKEND_DEFAULT = "kimi"
_import_server._AUTO_HOME_TRIGGER_DEFAULTS = ("complete", "error", "terminate")
_previous_server = sys.modules.get("server")
sys.modules["server"] = _import_server
try:
    from domains import (  # noqa: E402
        action_ops, run_admission, system0 as domain_system0)
finally:
    if _previous_server is None:
        sys.modules.pop("server", None)
    else:
        sys.modules["server"] = _previous_server
from plugins import device_providers  # noqa: E402
from plugins.extensions import ExtensionRegistry  # noqa: E402


class PersistedProviderSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = Path(self.tmpdir.name) / "system0.json"
        with mock.patch.object(
                system0_registry, "_DEVICE_PROVIDER_REGISTRY",
                ExtensionRegistry()):
            self.registry = system0_registry.Registry()
        self.provider_connection = {
            "id": "lab-rap",
            "motion_addr": "192.0.2.20:50055",
            "label": "Lab RAP",
        }
        self.registry.connections["lab-rap"] = dict(self.provider_connection)
        self.registry._provider_ids = {"lab-rap"}
        self.base_profile = copy.deepcopy(
            system0.PROFILE_BY_ID[system0.DEFAULT_SYSTEM0_ID])
        self.base_profile.update(
            id="base", label="Base RAP",
            connection={"configured": True, "motion_addr": "192.0.2.10:50055"},
            discovery_error=None, status="deployed", kind="dual_arm")
        self.provider_profile = copy.deepcopy(self.base_profile)
        self.provider_profile.update(
            id="lab-rap", label="Lab RAP",
            connection={"configured": True,
                        "motion_addr": "192.0.2.20:50055"})
        self.fake = types.ModuleType("server")
        self.fake.SYSTEM0_PATH = str(self.path)
        self.fake.SYSTEM0_REGISTRY = self.registry
        self.fake.SYSTEM0_BY_ID = {
            "base": self.base_profile,
            "lab-rap": self.provider_profile,
        }
        self.fake.SYSTEM0_FLAGS = dict.fromkeys(system0_registry.FLAGS, False)
        self.fake.SYSTEM0_LOCK = threading.RLock()
        self.fake.SYSTEM0_SELECTION_ERROR = None
        self.fake.json_store = json_store
        self.fake.os = os
        self.fake.time = time
        self.fake.grpc = grpc
        self.fake.DEFAULT_SYSTEM0_ID = system0.DEFAULT_SYSTEM0_ID
        self.fake.CEREBELLUM_MOTION_ADDR = "127.0.0.1:60001"
        self.fake.CEREBELLUM_MANAENV_MOTION_ADDR = "127.0.0.1:60002"
        self.fake._system0 = {
            "system0": "lab-rap", "gripper_reverse": False,
            "scene_by_system0": {}, "updated_at": 1.0,
        }
        self.fake._run_lock = threading.Lock()
        self.fake._active = {}
        self.fake._teleop_state = {}
        self.fake._settings = {}
        self.fake.SETTINGS_LOCK = threading.RLock()
        self.fake._settings_snapshot = lambda: {}
        self.fake._write_settings = lambda value: None
        self.fake._takeover_replay_axis_sender_stop = lambda: None
        self.fake._invalidate_system0_observations = lambda: None
        self.fake._install_adapter_profile = self._install_profile
        self.fake._discover_system0 = lambda key: self.fake.SYSTEM0_BY_ID[key]
        self.fake._system0_deps = lambda key: {
            "health": lambda: {
                "healthy": True, "robot_ready": True, "busy": False,
                "error": "",
            },
        }
        self.fake._system0_save_legacy_payload = (
            domain_system0._system0_save_legacy_payload)
        self.fake._system0_snapshot = lambda: {
            "ok": True, "selected": self.fake._system0["system0"],
            "selection_error": self.fake.SYSTEM0_SELECTION_ERROR,
        }
        self.fake._system0_public_profile = system0.public_profile
        self.fake._system0_profiles_payload = lambda: [
            system0.public_profile(profile)
            for profile in self.fake.SYSTEM0_BY_ID.values()]
        self.fake._system0_machine_snapshot = system0.machine_snapshot
        self.fake._system0_vla_backend = lambda *args, **kwargs: None
        self.fake._system0_vla_options = lambda *args, **kwargs: []
        self.fake._vla_backends = lambda: {'options': []}
        self.fake._system0_teleop_features = lambda devices: {}
        self.fake._system0_selected_id = lambda: self.fake._system0["system0"]
        self.fake._system0_motion_addr = domain_system0._system0_motion_addr
        self.fake._system0_media_stream_base = (
            domain_system0._system0_media_stream_base)
        self.fake._system0_camera_streams = domain_system0._system0_camera_streams
        self.fake._system0_selected_scene = domain_system0._system0_selected_scene
        self.fake._system0_scene_options = domain_system0._system0_scene_options
        self.fake._media_relay = None
        self.fake.motion_client = types.SimpleNamespace(
            reset=lambda *args: None,
            stub=lambda *args: (_ for _ in ()).throw(
                AssertionError("no RPC in fail-closed read paths")))
        patcher = mock.patch.dict(sys.modules, {"server": self.fake})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _install_profile(self, profile):
        self.fake.SYSTEM0_BY_ID[profile["id"]] = dict(profile)

    def _write_record(self, marker=True):
        record = {
            "system0": "lab-rap",
            "gripper_reverse": False,
            "scene_by_system0": {},
            "updated_at": 1.0,
        }
        if marker:
            record["provider"] = self.registry.provider_selection_marker(
                "lab-rap")
        json_store.write_json(str(self.path), record, fsync=True)
        return record

    def _load(self):
        self.fake._system0 = domain_system0._load_system0()
        return self.fake._system0

    def _assert_fail_closed(self, needle):
        state = self._load()
        error = self.fake.SYSTEM0_SELECTION_ERROR
        self.assertEqual(state["system0"], "lab-rap")
        self.assertTrue(error)
        self.assertIn(needle, error)
        self.assertEqual(
            self.fake.SYSTEM0_BY_ID["lab-rap"]["descriptor_source"],
            "unavailable")
        self.assertIn(error, self.fake.SYSTEM0_BY_ID["lab-rap"]["discovery_error"])
        self.assertEqual(domain_system0._system0_motion_addr(), "")
        self.assertEqual(domain_system0._system0_media_stream_base(), "")
        # Health/selftest closures remain available so the existing activate
        # entry can probe a candidate during recovery (no motion gate here).
        self.assertIn("health", domain_system0._system0_deps("base"))

        snapshot = domain_system0._system0_snapshot()
        self.assertEqual(snapshot["selected"], "lab-rap")
        self.assertEqual(snapshot["selection_error"], error)
        self.assertEqual(snapshot["motion_addr"], "")

        payload, code = run_admission._submit_run_unlocked({})
        self.assertEqual(code, 409)
        self.assertEqual(payload["code"], "system0_selection_invalid")
        self.assertIn(needle, payload["error"])

        with mock.patch.object(
                action_ops, "_robot_symbols",
                side_effect=AssertionError("must not open RPC")):
            with self.assertRaises(action_ops.ActionError) as caught:
                action_ops._open_rpc({})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "system0_selection_invalid")

    def test_removed_provider_keeps_selection_and_fails_closed(self):
        self._write_record()
        self.registry.connections.pop("lab-rap")
        self.registry._provider_ids = set()
        self._assert_fail_closed("no longer the selected provider")

    def test_disabled_provider_matches_removed_provider(self):
        self._write_record()
        self.registry.connections.pop("lab-rap")
        self.registry._provider_ids = set()
        self.fake.SYSTEM0_BY_ID.pop("lab-rap", None)
        self._assert_fail_closed("no longer the selected provider")

    def test_changed_endpoint_is_a_cross_device_identity_error(self):
        self._write_record()
        self.registry.connections["lab-rap"] = {
            **self.provider_connection,
            "motion_addr": "192.0.2.99:50055",
        }
        self.registry._provider_ids = {"lab-rap"}
        self._assert_fail_closed("endpoint/identity changed")
        self.assertEqual(
            self.registry.connections["lab-rap"]["motion_addr"],
            "192.0.2.99:50055")
        # The read path still must not expose the new/changed endpoint.
        self.assertEqual(domain_system0._system0_motion_addr(), "")

    def test_same_id_persistent_user_row_does_not_inherit_selection(self):
        self._write_record()
        self.registry.connections["lab-rap"] = {
            **self.provider_connection,
            "motion_addr": "192.0.2.40:50055",
        }
        self.registry._provider_ids = set()  # now a user/persistent row
        self._assert_fail_closed("no longer the selected provider")

    def test_legacy_user_file_without_marker_is_unchanged(self):
        self.registry.connections = {"base": {
            "id": "base", "motion_addr": "192.0.2.10:50055"}}
        self.registry._provider_ids = set()
        self._write_record(marker=False)
        self.path.write_text(json.dumps({
            "system0": "base", "gripper_reverse": False,
            "scene_by_system0": {}, "updated_at": 1.0,
        }), encoding="utf-8")
        state = self._load()
        self.assertEqual(state["system0"], "base")
        self.assertIsNone(self.fake.SYSTEM0_SELECTION_ERROR)
        self.assertEqual(
            domain_system0._system0_motion_addr(), "192.0.2.10:50055")

    def test_manual_activate_clears_fault_and_rewrites_marker(self):
        self._write_record()
        self.registry.connections.pop("lab-rap")
        self.registry._provider_ids = set()
        self._assert_fail_closed("no longer the selected provider")
        self.registry.connections["base"] = {
            "id": "base", "motion_addr": "192.0.2.10:50055"}
        payload, code = domain_system0._system0_activate_payload("base")
        self.assertEqual(code, 200, payload)
        self.assertIsNone(self.fake.SYSTEM0_SELECTION_ERROR)
        self.assertEqual(self.fake._system0["system0"], "base")
        self.assertNotIn("provider", self.fake._system0)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["system0"], "base")
        self.assertNotIn("provider", saved)
        self.assertEqual(
            domain_system0._system0_motion_addr(), "192.0.2.10:50055")

    def test_explicit_candidate_health_is_readable_while_motion_remains_fenced(self):
        self.fake.SYSTEM0_SELECTION_ERROR = "stale provider fingerprint"
        self.fake.HealthRequest = lambda: None
        seen = []
        health = types.SimpleNamespace(healthy=True, robot_ready=True,
            busy=False, error="", version="3", backend="native")
        self.fake.motion_client.stub = lambda address: (
            seen.append(address) or types.SimpleNamespace(Health=lambda *a, **kw: health))
        deps = domain_system0._system0_deps("lab-rap")
        self.assertTrue(deps["health"]()["healthy"])
        self.assertEqual(seen, ["192.0.2.20:50055"])
        self.assertEqual(domain_system0._system0_motion_addr(), "")
        self.assertEqual(self.fake.SYSTEM0_SELECTION_ERROR, "stale provider fingerprint")


class RuntimeProviderBootTests(unittest.TestCase):
    def test_real_runtime_import_keeps_stale_selection_and_blocks_all_motion(self):
        with tempfile.TemporaryDirectory(prefix="provider-selection-") as tmp:
            root = Path(tmp)
            data_root = root / "data"
            data_root.mkdir()
            connections = root / "connections.json"
            connections.write_text(json.dumps({
                "schema_version": 1, "connections": []}), encoding="utf-8")
            selection = root / "system0.json"
            fingerprint = system0_registry.provider_connection_fingerprint({
                "id": "lab-rap", "motion_addr": "192.0.2.20:50055"})
            selection.write_text(json.dumps({
                "system0": "lab-rap",
                "gripper_reverse": False,
                "scene_by_system0": {},
                "provider": {
                    "source": system0_registry.PROVIDER_SELECTION_SOURCE,
                    "id": "lab-rap",
                    "fingerprint": fingerprint,
                },
                "updated_at": 1.0,
            }), encoding="utf-8")
            before = selection.read_text()
            env = dict(os.environ)
            env.update({
                "PYTHONPATH": os.pathsep.join([
                    str(ROOT), str(ROOT.parent),
                    str(ROOT.parent / "robot" / "src"),
                    str(ROOT.parent / "motion"),
                ]),
                "CEREBELLUM_DATA_ROOT": str(data_root),
                "CEREBELLUM_SYSTEM0_LEGACY": "1",
                "CEREBELLUM_SYSTEM0_REGISTRY": str(connections),
                "CEREBELLUM_SYSTEM0_PATH": str(selection),
            })
            env.pop("CEREBELLUM_EXTENSION_PROFILE", None)
            script = (
                "import json\n"
                "from client import runtime\n"
                "from domains import action_ops, run_admission\n"
                "out = {\n"
                "  'error': runtime.SYSTEM0_SELECTION_ERROR,\n"
                "  'selected': runtime._system0['system0'],\n"
                "  'motion_addr': runtime._system0_motion_addr(),\n"
                "}\n"
                "snap = runtime._system0_snapshot()\n"
                "out['snap_selected'] = snap['selected']\n"
                "out['snap_error'] = snap['selection_error']\n"
                "out['snap_addr'] = snap['motion_addr']\n"
                "payload, code = run_admission._submit_run_unlocked({})\n"
                "out['run'] = [code, payload.get('code'), payload.get('error')]\n"
                "try:\n"
                "    runtime._rap_control_plan()\n"
                "except Exception as exc:\n"
                "    out['teleop'] = type(exc).__name__ + ': ' + str(exc)\n"
                "try:\n"
                "    action_ops._open_rpc({})\n"
                "except action_ops.ActionError as exc:\n"
                "    out['rpc'] = [exc.status, exc.code, str(exc)]\n"
                "print(json.dumps(out))\n"
            )
            completed = subprocess.run(
                [sys.executable, "-c", script], cwd=str(ROOT),
                env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            out = json.loads(completed.stdout.strip().splitlines()[-1])
            self.assertEqual(out["selected"], "lab-rap")
            self.assertIn("no longer the selected provider", out["error"])
            self.assertEqual(out["motion_addr"], "")
            self.assertEqual(out["snap_selected"], "lab-rap")
            self.assertIn("no longer the selected provider", out["snap_error"])
            self.assertEqual(out["snap_addr"], "")
            self.assertEqual(out["run"][0], 409)
            self.assertEqual(out["run"][1], "system0_selection_invalid")
            self.assertIn("显式重选", out["teleop"])
            self.assertEqual(out["rpc"][0], 409)
            self.assertEqual(out["rpc"][1], "system0_selection_invalid")
            self.assertEqual(selection.read_text(), before)


    def test_real_runtime_import_disabled_provider_still_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="provider-disabled-") as tmp:
            root = Path(tmp)
            data_root = root / "data"
            data_root.mkdir()
            providers = root / "providers"
            providers.mkdir()
            (providers / "lab-rap.json").write_text(json.dumps({
                "schema": 1, "kind": "rap", "id": "lab-rap", "version": "1",
                "protocol": "rap-connection-v1",
                "target": {"motion_addr": "192.0.2.20:50055"},
            }), encoding="utf-8")
            connections = root / "connections.json"
            connections.write_text(json.dumps({
                "schema_version": 1, "connections": []}), encoding="utf-8")
            selection = root / "system0.json"
            fingerprint = system0_registry.provider_connection_fingerprint({
                "id": "lab-rap", "motion_addr": "192.0.2.20:50055"})
            selection.write_text(json.dumps({
                "system0": "lab-rap",
                "gripper_reverse": False,
                "scene_by_system0": {},
                "provider": {
                    "source": system0_registry.PROVIDER_SELECTION_SOURCE,
                    "id": "lab-rap",
                    "fingerprint": fingerprint,
                },
                "updated_at": 1.0,
            }), encoding="utf-8")
            env = dict(os.environ)
            env.update({
                "PYTHONPATH": os.pathsep.join([
                    str(ROOT), str(ROOT.parent),
                    str(ROOT.parent / "robot" / "src"),
                    str(ROOT.parent / "motion"),
                ]),
                "CEREBELLUM_DATA_ROOT": str(data_root),
                "CEREBELLUM_SYSTEM0_LEGACY": "1",
                "CEREBELLUM_SYSTEM0_REGISTRY": str(connections),
                "CEREBELLUM_SYSTEM0_PATH": str(selection),
                device_providers.PROFILE_ENV: json.dumps({
                    "schema": 1,
                    "extensions": [{
                        "kind": "rap", "id": "lab-rap", "enabled": False}],
                }),
            })
            script = (
                "from pathlib import Path\n"
                "import plugins.device_providers as providers\n"
                f"providers.DEVICE_PROVIDERS_ROOT = Path({str(providers)!r})\n"
                "from client import runtime\n"
                "from domains import run_admission\n"
                "print(runtime.SYSTEM0_SELECTION_ERROR)\n"
                "payload, code = run_admission._submit_run_unlocked({})\n"
                "print(code, payload.get('code'))\n"
            )
            completed = subprocess.run(
                [sys.executable, "-c", script], cwd=str(ROOT),
                env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            lines = completed.stdout.strip().splitlines()
            self.assertIn("no longer the selected provider", lines[0])
            self.assertEqual(lines[1], "409 system0_selection_invalid")


if __name__ == "__main__":
    unittest.main()
