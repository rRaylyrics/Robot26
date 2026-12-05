"""Host-level assembly of VLA/RAP device providers through one registry.

Unlike ``test_device_providers.py`` (consumer fallbacks), these tests start at
the production host entry points: ``plugins.extensions.build_registry`` with an
isolated trusted manifest root, ``plugins.device_providers.install_registry``,
``data_sources.vla_registry.vla_backends`` and a real ``System0 Registry``.
No network is used; addresses are fake and Describe is injected.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PLATFORM = HERE.parent
CEREBELLUM = PLATFORM.parent
for candidate in (CEREBELLUM, PLATFORM):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import data_sources.system0_registry as system0_registry  # noqa: E402
import data_sources.vla_registry as vla_registry  # noqa: E402
from data_sources.system0_registry import CONTRACT, Registry  # noqa: E402
from plugins import device_providers  # noqa: E402
from plugins.extensions import (  # noqa: E402
    KIND_PROTOCOLS,
    PROFILE_ENV,
    ExtensionSpec,
    build_registry,
)


def _descriptor(key):
    return {
        "schema_version": 1,
        "id": key,
        "kind": "simulation",
        "motion_contract": CONTRACT,
        "interfaces": ["Health", "GetState", "GetObs", "ExecuteActionChunk",
                       "SafeStop", "Reset"],
        "capabilities": {},
        "execution": {},
        "cameras": [{"id": "camera_front"}],
        "scene_switch_mode": "none",
        "scenes": [],
    }


def _manifest(kind, extension_id, target):
    return {
        "schema": 1,
        "kind": kind,
        "id": extension_id,
        "version": "1",
        "protocol": device_providers.DEVICE_PROTOCOLS[kind],
        "target": target,
    }


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


class DeviceRegistryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="device-registry-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.provider_root = self.root / "providers"
        self.provider_root.mkdir()
        self.vla_path = self.root / "vla_backends.json"
        self.connections_path = self.root / "connections.json"
        self.base_vla = {
            "id": "base", "label": "Base", "uri": "ws://192.0.2.1:1"}
        self.base_connection = {
            "id": "base", "motion_addr": "192.0.2.10:50055"}
        _write_json(self.vla_path, {
            "version": 2, "default": "base", "backends": [self.base_vla]})
        _write_json(self.connections_path, {
            "schema_version": 1, "connections": [self.base_connection]})
        old_vla_path = vla_registry.VLA_BACKENDS_PATH
        self.addCleanup(setattr, vla_registry, "VLA_BACKENDS_PATH", old_vla_path)
        vla_registry.VLA_BACKENDS_PATH = str(self.vla_path)
        self.addCleanup(device_providers.install_registry, None)
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None

    def _package(self):
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA",
                "uri": "ws://192.0.2.2:2",
                "transport": "wallx-unified",
            }))
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {
                "motion_addr": "192.0.2.20:50055",
                "label": "Lab RAP",
            }))

    def _profile(self, *entries):
        return json.dumps({"schema": 1, "extensions": list(entries)})

    def _host_registry(self, *entries):
        env = {}
        if entries:
            env[PROFILE_ENV] = self._profile(*entries)
        return build_registry(env, device_root=self.provider_root)

    def _install(self, registry):
        device_providers.install_registry(registry)
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None

    def test_one_registry_lists_selects_and_feeds_both_real_entrypoints(self):
        self._package()
        registry = self._host_registry(
            {"kind": "vla", "id": "lab-vla"},
            {"kind": "rap", "id": "lab-rap"},
        )
        self.assertEqual(
            [item.id for item in registry.selected("vla")], ["lab-vla"])
        self.assertEqual(
            [item.id for item in registry.selected("rap")], ["lab-rap"])
        self.assertEqual(KIND_PROTOCOLS["vla"], "vla-registry-v1")
        self.assertEqual(KIND_PROTOCOLS["rap"], "rap-connection-v1")
        kinds = {item["kind"]: item for item in registry.inventory()["kinds"]}
        self.assertTrue(kinds["vla"]["wired"])
        self.assertTrue(kinds["rap"]["wired"])
        self.assertNotIn("target", json.dumps(registry.inventory()))

        self._install(registry)
        self.assertIs(vla_registry._DEVICE_PROVIDER_REGISTRY, registry)
        self.assertIs(system0_registry._DEVICE_PROVIDER_REGISTRY, registry)
        # The consumers must consume registry.selected only; a second catalog
        # scan or profile parse would call discover here.
        with mock.patch.object(device_providers, "discover",
                               side_effect=AssertionError("double discovery")):
            data = vla_registry.vla_backends()
            connections = Registry(self.connections_path)
        self.assertIn("lab-vla", data["by_id"])
        self.assertEqual(data["default"], "base")
        self.assertIn("lab-rap", connections.connections)

        calls = []

        def fetch(connection):
            calls.append(connection)
            return _descriptor("lab-rap")

        profile = connections.resolve("lab-rap", {}, fetch=fetch)
        self.assertEqual(calls[0]["motion_addr"], "192.0.2.20:50055")
        self.assertEqual(profile["descriptor_source"], "adapter")

    def test_default_and_bad_profiles_keep_persistent_rows_and_stay_sanitized(self):
        self._package()
        # Unset profile: manifests are candidates, not an implicit selection.
        self._install(self._host_registry())
        self.assertEqual(set(vla_registry.vla_backends()["by_id"]), {"base"})
        self.assertEqual(
            set(Registry(self.connections_path).connections), {"base"})
        self.assertEqual(vla_registry.provider_inventory_diagnostics(), ())

        _write_json(self.vla_path, {
            "version": 2, "default": "base", "backends": [self.base_vla]})
        _write_json(self.connections_path, {
            "schema_version": 1, "connections": [self.base_connection]})
        bad = build_registry(
            {PROFILE_ENV: "{not-json"}, device_root=self.provider_root)
        self._install(bad)
        data = vla_registry.vla_backends()
        connections = Registry(self.connections_path)
        self.assertEqual(set(data["by_id"]), {"base"})
        self.assertEqual(set(connections.connections), {"base"})
        diagnostics = bad.inventory()["diagnostics"]
        self.assertTrue(any("not valid JSON" in item for item in diagnostics))
        self.assertNotIn(
            str(device_providers.CEREBELLUM_ROOT), json.dumps(diagnostics))
        self.assertEqual(
            json.loads(self.vla_path.read_text())["backends"], [self.base_vla])
        self.assertEqual(
            json.loads(self.connections_path.read_text())["connections"],
            [self.base_connection])

        # Explicit disable is visible but never selected and never persisted.
        disabled = self._host_registry(
            {"kind": "vla", "id": "lab-vla", "enabled": False},
            {"kind": "rap", "id": "lab-rap", "enabled": False},
        )
        self.assertFalse(disabled.selected("vla"))
        self.assertFalse(disabled.selected("rap"))
        self.assertIsNotNone(disabled.resolve("vla", "lab-vla"))
        self._install(disabled)
        self.assertEqual(set(vla_registry.vla_backends()["by_id"]), {"base"})
        self.assertEqual(
            set(Registry(self.connections_path).connections), {"base"})
        self.assertEqual(
            json.loads(self.vla_path.read_text())["backends"], [self.base_vla])
        self.assertEqual(
            json.loads(self.connections_path.read_text())["connections"],
            [self.base_connection])

    def test_persistent_conflicts_are_visible_in_inventory_and_never_written(self):
        self._package()
        _write_json(self.vla_path, {
            "version": 2, "default": "base",
            "backends": [self.base_vla, {
                "id": "lab-vla", "label": "Operator entry",
                "uri": "ws://192.0.2.4:4"}]})
        _write_json(self.connections_path, {
            "schema_version": 1,
            "connections": [self.base_connection, {
                "id": "lab-rap", "motion_addr": "192.0.2.40:50055"}]})
        before_vla = self.vla_path.read_text()
        before_rap = self.connections_path.read_text()
        data_root = self.root / "data"
        data_root.mkdir(exist_ok=True)
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": os.pathsep.join([
                str(PLATFORM), str(CEREBELLUM),
                str(CEREBELLUM / "robot" / "src"),
                str(CEREBELLUM / "motion"),
            ]),
            "CEREBELLUM_DATA_ROOT": str(data_root),
            "CEREBELLUM_SYSTEM0_LEGACY": "1",
            "CEREBELLUM_SYSTEM0_REGISTRY": str(self.connections_path),
            "CEREBELLUM_SYSTEM0_PATH": str(self.root / "system0.json"),
            "VLA_BACKENDS_PATH": str(self.vla_path),
            PROFILE_ENV: self._profile(
                {"kind": "vla", "id": "lab-vla"},
                {"kind": "rap", "id": "lab-rap"}),
        })
        script = (
            "import copy, json\n"
            "from pathlib import Path\n"
            "import plugins.device_providers as providers\n"
            f"providers.DEVICE_PROVIDERS_ROOT = Path({str(self.provider_root)!r})\n"
            "import system0 as profile_mod\n"
            "from domains import system0 as domain_system0\n"
            "template = copy.deepcopy(profile_mod.PROFILE_BY_ID[profile_mod.DEFAULT_SYSTEM0_ID])\n"
            "def fake_discover(key):\n"
            "    profile = copy.deepcopy(template)\n"
            "    profile.update(id=key, label=key, kind='dual_arm', status='deployed',\n"
            "                   discovery_error=None,\n"
            "                   connection={'configured': True, 'motion_addr': '192.0.2.99:1'})\n"
            "    profile_mod.install_adapter_profile(profile)\n"
            "    return profile\n"
            "domain_system0._discover_system0 = fake_discover\n"
            "from client import runtime\n"
            "import data_sources.vla_registry as vla\n"
            "vla.vla_backends()\n"
            "print(json.dumps(runtime._extensions_payload()))\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], cwd=str(PLATFORM), env=env,
            capture_output=True, text=True, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        diagnostics = " ".join(payload["provider_diagnostics"])
        self.assertIn("conflicts with existing backend", diagnostics)
        self.assertIn("conflicts with existing System0 connection", diagnostics)
        self.assertNotIn(str(device_providers.CEREBELLUM_ROOT),
                         json.dumps(payload))
        self.assertEqual(self.vla_path.read_text(), before_vla)
        self.assertEqual(self.connections_path.read_text(), before_rap)

    def test_provider_never_becomes_the_implicit_vla_default(self):
        self._package()
        registry = self._host_registry({"kind": "vla", "id": "lab-vla"})
        self._install(registry)

        # Empty user registry: a provider row is listed but cannot be selected
        # by sorted-id fallback.
        _write_json(self.vla_path, {
            "version": 2, "default": "", "backends": []})
        data = vla_registry.vla_backends()
        self.assertIn("lab-vla", data["by_id"])
        self.assertEqual(data["default"], "")

        # Only an explicit file default may name the provider.
        _write_json(self.vla_path, {
            "version": 2, "default": "lab-vla", "backends": []})
        data = vla_registry.vla_backends()
        self.assertEqual(data["default"], "lab-vla")

        # The user's own default still wins over provider lexicographic order.
        _write_json(self.vla_path, {
            "version": 2, "default": "base", "backends": [self.base_vla]})
        data = vla_registry.vla_backends()
        self.assertEqual(data["default"], "base")

        # Explicit env selection is also allowed.
        _write_json(self.vla_path, {
            "version": 2, "default": "", "backends": []})
        with mock.patch.dict(os.environ, {"VLA_BACKEND": "lab-vla"}):
            vla_registry.refresh_device_providers()
            data = vla_registry.vla_backends()
        self.assertEqual(data["default"], "lab-vla")

    def test_host_keeps_write_permission_and_provider_rows_stay_in_memory(self):
        self._package()
        registry = self._host_registry(
            {"kind": "vla", "id": "lab-vla"},
            {"kind": "rap", "id": "lab-rap"},
        )
        self._install(registry)
        vla_registry.vla_backends()
        connections = Registry(self.connections_path)

        with self.assertRaises(ValueError):
            vla_registry.upsert_vla_backend({
                "id": "lab-vla", "label": "hijack",
                "uri": "ws://192.0.2.9:9"})
        updated = vla_registry.upsert_vla_backend({
            "id": "host-vla", "label": "Host VLA",
            "uri": "ws://192.0.2.11:11"})

        self.assertEqual(updated["id"], "host-vla")
        saved_vla = json.loads(self.vla_path.read_text())["backends"]
        self.assertEqual(
            {item["id"] for item in saved_vla}, {"base", "host-vla"})

        with self.assertRaises(ValueError):
            connections.upsert({"id": "lab-rap",
                                "motion_addr": "192.0.2.99:1"})
        connections.upsert({"id": "host-rap",
                            "motion_addr": "192.0.2.30:50055"})
        connections.remove("host-rap")
        saved_rap = json.loads(self.connections_path.read_text())["connections"]
        self.assertEqual(
            {item["id"] for item in saved_rap}, {"base"})
        self.assertIn("lab-rap", connections.connections)
        connections.remove("lab-rap")
        rebooted = Registry(self.connections_path)
        self.assertNotIn("lab-rap", rebooted.connections)
        self.assertEqual(json.loads(self.connections_path.read_text())["connections"],
                         saved_rap)

    def test_refresh_swaps_only_provider_rows_and_preserves_other_state(self):
        self._package()
        registry = self._host_registry(
            {"kind": "rap", "id": "lab-rap"})
        self._install(registry)
        connections = Registry(self.connections_path)
        connections.connections["in-memory-device"] = {
            "id": "in-memory-device", "motion_addr": "192.0.2.60:50055"}
        connections.errors["base"] = "cached discovery error"
        identity = id(connections)

        connections.refresh_device_providers(registry)
        self.assertIs(
            system0_registry._DEVICE_PROVIDER_REGISTRY, registry)
        connections.refresh_device_providers()
        self.assertEqual(id(connections), identity)
        self.assertEqual(
            set(connections.connections),
            {"base", "lab-rap", "in-memory-device"})
        self.assertEqual(
            connections.errors["base"], "cached discovery error")
        self.assertEqual(set(connections._provider_ids), {"lab-rap"})

    def test_runtime_import_boots_the_registry_before_system0_capture(self):
        self._package()
        profile = self._profile(
            {"kind": "vla", "id": "lab-vla"},
            {"kind": "rap", "id": "lab-rap"},
        )
        data_root = self.root / "data"
        data_root.mkdir()
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": os.pathsep.join([
                str(PLATFORM), str(CEREBELLUM),
                str(CEREBELLUM / "robot" / "src"),
                str(CEREBELLUM / "motion"),
            ]),
            "CEREBELLUM_DATA_ROOT": str(data_root),
            "CEREBELLUM_SYSTEM0_LEGACY": "1",
            "CEREBELLUM_SYSTEM0_REGISTRY": str(self.connections_path),
            "VLA_BACKENDS_PATH": str(self.vla_path),
            PROFILE_ENV: profile,
        })
        script = (
            "import copy, json, os\n"
            "from pathlib import Path\n"
            "import plugins.device_providers as providers\n"
            f"providers.DEVICE_PROVIDERS_ROOT = Path({str(self.provider_root)!r})\n"
            "import system0 as profile_mod\n"
            "from domains import system0 as domain_system0\n"
            "template = copy.deepcopy(profile_mod.PROFILE_BY_ID[profile_mod.DEFAULT_SYSTEM0_ID])\n"
            "def fake_discover(key):\n"
            "    profile = copy.deepcopy(template)\n"
            "    profile.update(id=key, label=key, kind='dual_arm', status='deployed',\n"
            "                   discovery_error=None,\n"
            "                   connection={'configured': True, 'motion_addr': '192.0.2.99:1'})\n"
            "    profile_mod.install_adapter_profile(profile)\n"
            "    return profile\n"
            "domain_system0._discover_system0 = fake_discover\n"
            "from client import runtime\n"
            "import data_sources.vla_registry as vla\n"
            "import data_sources.system0_registry as system0\n"
            "assert runtime._extension_registry is not None\n"
            "boot_registry = runtime._extension_registry\n"
            "assert vla._DEVICE_PROVIDER_REGISTRY is boot_registry\n"
            "assert system0._DEVICE_PROVIDER_REGISTRY is boot_registry\n"
            "assert 'lab-rap' in runtime.SYSTEM0_REGISTRY.connections\n"
            "assert 'lab-vla' in vla.vla_backends()['by_id']\n"
            "os.environ['CEREBELLUM_EXTENSION_PROFILE'] = json.dumps({\n"
            "    'schema': 1, 'extensions': []})\n"
            "refreshed = runtime._extensions_registry(refresh=True)\n"
            "assert refreshed is not boot_registry\n"
            "assert vla._DEVICE_PROVIDER_REGISTRY is boot_registry\n"
            "assert system0._DEVICE_PROVIDER_REGISTRY is boot_registry\n"
            "assert [s.id for s in refreshed.specs('vla')] == ['lab-vla']\n"
            "assert [s.id for s in refreshed.specs('rap')] == ['lab-rap']\n"
            "assert any('startup-bound' in d for d in\n"
            "           refreshed.inventory()['diagnostics'])\n"
            "assert 'lab-rap' in runtime.SYSTEM0_REGISTRY.connections\n"
            "assert 'lab-vla' in vla.vla_backends()['by_id']\n"
            "print('runtime-boot-ok')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], cwd=str(PLATFORM), env=env,
            capture_output=True, text=True, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("runtime-boot-ok", completed.stdout)

    def test_ambiguous_device_candidate_blocks_the_kind(self):
        self._package()

        class ConflictSource:
            name = "test:device-conflict"
            diagnostics = ()

            def candidates(self):
                return [ExtensionSpec(
                    kind="vla", id="lab-vla", version="1",
                    protocol="vla-registry-v1", enabled=True,
                    source="test")]

        registry = build_registry(
            {PROFILE_ENV: self._profile(
                {"kind": "vla", "id": "lab-vla"})},
            device_root=self.provider_root,
            candidate_sources=[ConflictSource()],
        )
        self.assertTrue(registry.is_blocked("vla"))
        self.assertEqual(registry.selected("vla"), ())
        self.assertIn("candidate conflict",
                      " ".join(registry.inventory()["diagnostics"]))


if __name__ == "__main__":
    unittest.main()
