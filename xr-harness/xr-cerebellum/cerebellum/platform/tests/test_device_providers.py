"""Trusted declarative VLA/RAP provider integration (production read paths)."""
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
from plugins.extensions import ExtensionRegistry  # noqa: E402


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


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _manifest(kind, extension_id, target, *, protocol=None, version="1"):
    return {
        "schema": 1,
        "kind": kind,
        "id": extension_id,
        "version": version,
        "protocol": protocol or device_providers.DEVICE_PROTOCOLS[kind],
        "target": target,
    }


class ProviderIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="device-providers-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.provider_root = self.root / "providers"
        self.provider_root.mkdir()
        self.addCleanup(setattr, device_providers, "DEVICE_PROVIDERS_ROOT",
                        device_providers.DEVICE_PROVIDERS_ROOT)
        device_providers.DEVICE_PROVIDERS_ROOT = self.provider_root
        self.addCleanup(setattr, vla_registry, "_DEVICE_PROVIDER_REGISTRY", None)
        self.addCleanup(setattr, system0_registry, "_DEVICE_PROVIDER_REGISTRY", None)
        old_path = vla_registry.VLA_BACKENDS_PATH
        self.addCleanup(setattr, vla_registry, "VLA_BACKENDS_PATH", old_path)
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None

    def _vla_registry(self, backends, default="base"):
        path = self.root / "vla_backends.json"
        _write_json(path, {"version": 2, "default": default,
                           "backends": backends})
        vla_registry.VLA_BACKENDS_PATH = str(path)
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None
        return path

    def _profile(self, *entries):
        return json.dumps({"schema": 1, "extensions": list(entries)})

    def test_vla_manifest_profile_and_conflict_without_writes(self):
        base = {"id": "base", "label": "Base", "uri": "ws://192.0.2.1:1",
                "transport": "harrix-msgpack"}
        path = self._vla_registry([base])
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA",
                "uri": "ws://192.0.2.2:2",
                "transport": "wallx-unified",
                "capabilities": ["rtc"],
            }))
        with mock.patch.dict(os.environ, {
                "CEREBELLUM_EXTENSION_PROFILE": self._profile(
                    {"kind": "vla", "id": "lab-vla"})}), \
                mock.patch("socket.create_connection",
                           side_effect=AssertionError("no network in tests")):
            data = vla_registry.vla_backends()
            self.assertIn("lab-vla", data["by_id"])
            self.assertEqual(data["default"], "base")
            self.assertEqual(vla_registry.provider_diagnostics(), ())
            # The persistent document (write path) is not migrated.
            self.assertNotIn(
                "lab-vla",
                {item["id"] for item in
                 vla_registry.load_vla_registry_document()["backends"]})
            with self.assertRaises(ValueError):
                vla_registry.upsert_vla_backend({
                    "id": "lab-vla", "label": "hijack",
                    "uri": "ws://192.0.2.9:9"})
        self.assertEqual(json.loads(path.read_text())["backends"], [base])

        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Different", "uri": "ws://192.0.2.3:3"}))
        existing = {"id": "lab-vla", "label": "Operator entry",
                    "uri": "ws://192.0.2.4:4"}
        path = self._vla_registry([existing, base])
        with mock.patch.dict(os.environ, {
                "CEREBELLUM_EXTENSION_PROFILE": self._profile(
                    {"kind": "vla", "id": "lab-vla"})}):
            data = vla_registry.vla_backends()
            self.assertEqual(data["by_id"]["lab-vla"]["label"],
                             "Operator entry")
            self.assertIn("conflicts with existing backend",
                          " ".join(vla_registry.provider_diagnostics()))
        self.assertEqual(json.loads(path.read_text())["backends"],
                         [existing, base])

    def test_rap_manifest_profile_describe_and_no_persistence(self):
        path = self.root / "connections.json"
        _write_json(path, {"schema_version": 1, "connections": [
            {"id": "base", "motion_addr": "192.0.2.10:50055"}]})
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {
                "motion_addr": "192.0.2.20:50055",
                "label": "Lab RAP",
            }))
        with mock.patch.dict(os.environ, {
                "CEREBELLUM_EXTENSION_PROFILE": self._profile(
                    {"kind": "rap", "id": "lab-rap"})}):
            registry = Registry(path)
            self.assertIn("lab-rap", registry.connections)
            self.assertEqual(registry.connections["lab-rap"]["motion_addr"],
                             "192.0.2.20:50055")
            calls = []

            def fetch(connection):
                calls.append(connection)
                return _descriptor("lab-rap")

            profile = registry.resolve("lab-rap", {}, fetch=fetch)
            self.assertEqual(calls[0]["id"], "lab-rap")
            self.assertEqual(profile["descriptor_source"], "adapter")
            self.assertFalse(profile["takeover_replay_available"])
            with self.assertRaises(ValueError):
                registry.upsert({"id": "lab-rap",
                                 "motion_addr": "192.0.2.99:1"})
            registry.upsert({"id": "new", "motion_addr": "192.0.2.30:1"})
        saved = json.loads(path.read_text())["connections"]
        self.assertEqual({item["id"] for item in saved}, {"base", "new"})
        self.assertNotIn("lab-rap", {item["id"] for item in saved})

    def test_remove_provider_persists_across_boot_without_editing_manifest(self):
        path = self.root / "connections.json"
        _write_json(path, {"schema_version": 1, "connections": []})
        manifest = self.provider_root / "lab-rap.json"
        _write_json(manifest, _manifest(
            "rap", "lab-rap", {"motion_addr": "192.0.2.20:50055"}))
        original = manifest.read_bytes()
        with mock.patch.dict(os.environ, {
                "CEREBELLUM_EXTENSION_PROFILE": self._profile(
                    {"kind": "rap", "id": "lab-rap"})}):
            registry = Registry(path)
            selection = {"system0": "lab-rap",
                         "provider": registry.provider_selection_marker("lab-rap")}
            registry.remove("lab-rap")
            self.assertNotIn("lab-rap", registry.connections)
            self.assertFalse(registry.is_provider_owned("lab-rap"))
            self.assertIn("no longer", registry.provider_selection_error(selection))
            registry.refresh_device_providers()
            self.assertNotIn("lab-rap", registry.connections)
            boot = Registry(path)
            self.assertNotIn("lab-rap", boot.connections)
            self.assertEqual(manifest.read_bytes(), original)
            self.assertEqual(json.loads(path.read_text())["connections"], [])
            # An explicit re-registration is local and does not inherit the
            # trusted provider identity or silently select any endpoint.
            boot.upsert({"id": "lab-rap", "motion_addr": "192.0.2.21:50055"})
            replacement = Registry(path)
            self.assertEqual(replacement.connections["lab-rap"]["motion_addr"],
                             "192.0.2.21:50055")
            self.assertFalse(replacement.is_provider_owned("lab-rap"))
            self.assertIn("no longer", replacement.provider_selection_error(selection))

    def test_failed_provider_remove_keeps_current_registry_and_ownership(self):
        path = self.root / "connections.json"
        _write_json(path, {"schema_version": 1, "connections": []})
        specs = ExtensionRegistry()
        specs.register(device_providers.trusted_candidate(
            "rap", extension_id="fake-rap", version="7", target={
                "motion_addr": "192.0.2.51:50055"}))
        system0_registry._DEVICE_PROVIDER_REGISTRY = specs
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_EXTENSION_PROFILE", None)
            registry = Registry(path)
            before = path.read_bytes()
            with mock.patch.object(Path, "replace", side_effect=OSError("disk failure")):
                with self.assertRaisesRegex(OSError, "disk failure"):
                    registry.remove("fake-rap")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(registry.is_provider_owned("fake-rap"))
            self.assertIn("fake-rap", registry.connections)
            registry.refresh_device_providers()
            self.assertIn("fake-rap", registry.connections)

    def test_rap_conflict_is_rejected_and_user_connection_wins(self):
        path = self.root / "connections.json"
        _write_json(path, {"schema_version": 1, "connections": [
            {"id": "lab-rap", "motion_addr": "192.0.2.40:50055"}]})
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {"motion_addr": "192.0.2.41:50055"}))
        with mock.patch.dict(os.environ, {
                "CEREBELLUM_EXTENSION_PROFILE": self._profile(
                    {"kind": "rap", "id": "lab-rap"})}):
            registry = Registry(path)
        self.assertEqual(registry.connections["lab-rap"]["motion_addr"],
                         "192.0.2.40:50055")
        self.assertIn("conflicts with existing System0 connection",
                      registry.provider_diagnostics()["lab-rap"])

    def test_fake_registry_injection_drives_both_production_paths(self):
        base = {"id": "base", "label": "Base", "uri": "ws://192.0.2.1:1"}
        self._vla_registry([base])
        vla_specs = ExtensionRegistry()
        vla_specs.register(device_providers.trusted_candidate(
            "vla", extension_id="fake-vla", version="7", target={
                "label": "Fake VLA", "uri": "ws://192.0.2.50:1"}))
        vla_registry._DEVICE_PROVIDER_REGISTRY = vla_specs
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_EXTENSION_PROFILE", None)
            data = vla_registry.vla_backends()
        self.assertIn("fake-vla", data["by_id"])

        rap_specs = ExtensionRegistry()
        rap_specs.register(device_providers.trusted_candidate(
            "rap", extension_id="fake-rap", version="7", target={
                "motion_addr": "192.0.2.51:50055"}))
        system0_registry._DEVICE_PROVIDER_REGISTRY = rap_specs
        registry = Registry()
        self.assertEqual(registry.connections["fake-rap"]["motion_addr"],
                         "192.0.2.51:50055")
        with self.assertRaises(ValueError):
            registry.remove("fake-rap")

    def test_malformed_profile_fails_closed_and_keeps_persistent_rows(self):
        base = {"id": "base", "label": "Base", "uri": "ws://192.0.2.1:1"}
        path = self._vla_registry([base])
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {"motion_addr": "192.0.2.20:50055"}))
        connections = self.root / "connections.json"
        _write_json(connections, {"schema_version": 1, "connections": [
            {"id": "base", "motion_addr": "192.0.2.10:50055"}]})

        with mock.patch.dict(os.environ, {
                "CEREBELLUM_EXTENSION_PROFILE": "{not-json"}):
            data = vla_registry.vla_backends()
            self.assertEqual(set(data["by_id"]), {"base"})
            self.assertNotIn("lab-vla", data["by_id"])
            diagnostics = vla_registry.provider_diagnostics()
            self.assertTrue(any("not valid JSON" in item
                                for item in diagnostics), diagnostics)
            self.assertNotIn(str(device_providers.CEREBELLUM_ROOT),
                             " ".join(diagnostics))

            # The exact client.runtime startup import point (Registry
            # construction) must survive the same explicit bad profile.
            registry = Registry(connections)
            self.assertEqual(set(registry.connections), {"base"})
            self.assertNotIn("lab-rap", registry.connections)
            self.assertTrue(any(
                "not valid JSON" in item
                for item in registry.provider_diagnostics().values()))

        self.assertEqual(json.loads(path.read_text())["backends"], [base])

        # Unset is the default, not an error: manifests on disk are inert until
        # a profile explicitly selects them, and no diagnostic is fabricated.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(device_providers.PROFILE_ENV, None)
            vla_registry.refresh_device_providers()
            data = vla_registry.vla_backends()
        self.assertNotIn("lab-vla", data["by_id"])
        self.assertEqual(vla_registry.provider_diagnostics(), ())

    def test_catalog_io_failure_fails_closed(self):
        with mock.patch.object(device_providers, "discover",
                               side_effect=OSError("catalog boom")):
            specs, errors = device_providers.selected_providers(
                "vla", env={})
        self.assertEqual(specs, ())
        self.assertTrue(any("catalog unavailable" in item
                            for item in errors), errors)

    def test_bad_profile_does_not_break_client_runtime_import(self):
        env = dict(os.environ)
        env.pop("VLA_BACKENDS_PATH", None)
        env.pop("CEREBELLUM_SYSTEM0_REGISTRY", None)
        env.update({
            "PYTHONPATH": os.pathsep.join([
                str(PLATFORM), str(CEREBELLUM),
                str(CEREBELLUM / "robot" / "src"),
                str(CEREBELLUM / "motion"),
            ]),
            "CEREBELLUM_DATA_ROOT": str(self.root / "data"),
            "CEREBELLUM_SYSTEM0_LEGACY": "1",
            "CEREBELLUM_EXTENSION_PROFILE": "{not-json",
        })
        completed = subprocess.run(
            [sys.executable, "-c",
             "import client.runtime; print('runtime-import-ok')"],
            cwd=str(PLATFORM), env=env, capture_output=True, text=True,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("runtime-import-ok", completed.stdout)

    def test_mixed_profile_has_no_cross_kind_diagnostics(self):
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {"motion_addr": "192.0.2.20:50055"}))
        profile = self._profile(
            {"kind": "vla", "id": "lab-vla"},
            {"kind": "rap", "id": "lab-rap"},
        )
        vla_specs, vla_errors = device_providers.selected_providers(
            "vla", env={device_providers.PROFILE_ENV: profile})
        rap_specs, rap_errors = device_providers.selected_providers(
            "rap", env={device_providers.PROFILE_ENV: profile})
        self.assertEqual([spec.id for spec in vla_specs], ["lab-vla"])
        self.assertEqual([spec.id for spec in rap_specs], ["lab-rap"])
        self.assertEqual(vla_errors, ())
        self.assertEqual(rap_errors, ())

        self._vla_registry([{"id": "base", "uri": "ws://192.0.2.1:1"}])
        connections = self.root / "connections.json"
        _write_json(connections, {"schema_version": 1, "connections": [
            {"id": "base", "motion_addr": "192.0.2.10:50055"}]})
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            data = vla_registry.vla_backends()
            vla_diagnostics = " ".join(vla_registry.provider_diagnostics())
            registry = Registry(connections)
        rap_diagnostics = " ".join(
            registry.provider_diagnostics().values())
        self.assertNotIn("rap/lab-rap: unknown trusted provider",
                         vla_diagnostics)
        self.assertNotIn("vla/lab-vla: unknown trusted provider",
                         rap_diagnostics)
        self.assertIn("lab-vla", data["by_id"])
        self.assertIn("lab-rap", registry.connections)

    def test_vla_manifest_dot_id_reports_the_real_cause(self):
        self._vla_registry([{"id": "base", "uri": "ws://192.0.2.1:1"}])
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab.vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        profile = self._profile({"kind": "vla", "id": "lab.vla"})
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            specs, errors = device_providers.selected_providers("vla")
            self.assertEqual(specs, ())
            self.assertTrue(any("VLA provider id" in item
                                for item in errors), errors)
            data = vla_registry.vla_backends()
            diagnostics = " ".join(vla_registry.provider_diagnostics())
        self.assertNotIn("lab.vla", data["by_id"])
        self.assertIn("VLA provider id", diagnostics)
        self.assertIn("no '.'", diagnostics)
        self.assertNotIn("no effective ws:// endpoint", diagnostics)
        with self.assertRaises(device_providers.DeviceProviderError):
            device_providers.trusted_candidate(
                "vla", extension_id="lab.vla", version="1",
                target={"label": "Lab", "uri": "ws://192.0.2.2:2"})

    def test_upsert_cannot_shadow_provider_but_conflicting_user_row_is_editable(
            self):
        base = {"id": "base", "label": "Base", "uri": "ws://192.0.2.1:1"}
        path = self._vla_registry([base])
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        profile = self._profile({"kind": "vla", "id": "lab-vla"})
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            vla_registry.vla_backends()
            # No explicit id: sanitize mints "lab-vla" from the label.  The
            # post-sanitize ownership check must still block the write.
            with self.assertRaises(ValueError) as caught:
                vla_registry.upsert_vla_backend({
                    "label": "Lab Vla", "uri": "ws://192.0.2.9:9"})
            self.assertIn("可信 provider", str(caught.exception))
        self.assertEqual(json.loads(path.read_text())["backends"], [base])

        # A persisted user row with the same id wins the read-path conflict.
        # It must stay editable instead of being locked by the provider.
        existing = {"id": "lab-vla", "label": "Operator entry",
                    "uri": "ws://192.0.2.4:4"}
        path = self._vla_registry([base, existing])
        vla_registry.refresh_device_providers()
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            data = vla_registry.vla_backends()
            self.assertEqual(data["by_id"]["lab-vla"]["label"],
                             "Operator entry")
            self.assertIn("conflicts with existing backend",
                          " ".join(vla_registry.provider_diagnostics()))
            updated = vla_registry.upsert_vla_backend({
                "label": "Lab Vla", "uri": "ws://192.0.2.6:6"})
        self.assertEqual(updated["id"], "lab-vla")
        self.assertEqual(updated["uri"], "ws://192.0.2.6:6")
        saved = json.loads(path.read_text())["backends"]
        self.assertEqual({item["id"] for item in saved},
                         {"base", "lab-vla"})
        self.assertEqual(
            next(item for item in saved if item["id"] == "lab-vla")["uri"],
            "ws://192.0.2.6:6")

    def test_rap_conflicting_user_connection_remains_editable(self):
        path = self.root / "connections.json"
        _write_json(path, {"schema_version": 1, "connections": [
            {"id": "lab-rap", "motion_addr": "192.0.2.40:50055"}]})
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {"motion_addr": "192.0.2.41:50055"}))
        profile = self._profile({"kind": "rap", "id": "lab-rap"})
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            registry = Registry(path)
            self.assertEqual(registry.connections["lab-rap"]["motion_addr"],
                             "192.0.2.40:50055")
            registry.upsert({"id": "lab-rap",
                             "motion_addr": "192.0.2.42:50055"})
        saved = json.loads(path.read_text())["connections"]
        self.assertEqual(saved, [{"id": "lab-rap",
                                  "motion_addr": "192.0.2.42:50055"}])

    def test_registry_injection_and_refresh_rebuild_the_vla_cache(self):
        base = {"id": "base", "label": "Base", "uri": "ws://192.0.2.1:1"}
        self._vla_registry([base])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(device_providers.PROFILE_ENV, None)
            self.assertNotIn("fake-vla",
                             vla_registry.vla_backends()["by_id"])
            injected = ExtensionRegistry()
            injected.register(device_providers.trusted_candidate(
                "vla", extension_id="fake-vla", version="1", target={
                    "label": "Fake VLA", "uri": "ws://192.0.2.50:1"}))
            vla_registry.set_device_provider_registry(injected)
            self.addCleanup(vla_registry.set_device_provider_registry, None)
            self.assertIn("fake-vla",
                          vla_registry.vla_backends()["by_id"])

        # The public refresh hook rebuilds after a profile/manifest edit even
        # when the registry file's mtime/size key did not change.
        vla_registry.set_device_provider_registry(None)
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        profile = self._profile({"kind": "vla", "id": "lab-vla"})
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            vla_registry.refresh_device_providers()
            data = vla_registry.vla_backends()
        self.assertIn("lab-vla", data["by_id"])

    def test_provider_inputs_rebuild_the_vla_cache_without_manual_refresh(self):
        self._vla_registry([{"id": "base", "uri": "ws://192.0.2.1:1"}])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(device_providers.PROFILE_ENV, None)
            self.assertNotIn("lab-vla",
                             vla_registry.vla_backends()["by_id"])
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        profile = self._profile({"kind": "vla", "id": "lab-vla"})
        with mock.patch.dict(os.environ, {
                device_providers.PROFILE_ENV: profile}):
            # No refresh call: the selection token notices both edits.
            data = vla_registry.vla_backends()
        self.assertIn("lab-vla", data["by_id"])

    def test_standalone_bad_entry_blocks_whole_device_kind(self):
        _write_json(self.provider_root / "lab-vla.json", _manifest(
            "vla", "lab-vla", {
                "label": "Lab VLA", "uri": "ws://192.0.2.2:2"}))
        _write_json(self.provider_root / "lab-rap.json", _manifest(
            "rap", "lab-rap", {"motion_addr": "192.0.2.20:50055"}))
        profile = self._profile(
            {"kind": "vla", "id": "typo-vla"},
            {"kind": "vla", "id": "lab-vla"},
            {"kind": "rap", "id": "lab-rap"},
        )
        vla_specs, vla_errors = device_providers.selected_providers(
            "vla", env={device_providers.PROFILE_ENV: profile})
        self.assertEqual(vla_specs, ())
        self.assertTrue(any("unknown trusted provider" in item
                            for item in vla_errors), vla_errors)
        # The other device kind is independent, matching the host's per-kind
        # block rather than skipping only the bad entry.
        rap_specs, rap_errors = device_providers.selected_providers(
            "rap", env={device_providers.PROFILE_ENV: profile})
        self.assertEqual([spec.id for spec in rap_specs], ["lab-rap"])
        self.assertEqual(rap_errors, ())

    def test_public_diagnostics_is_sanitized_and_deduplicated(self):
        root = str(device_providers.CEREBELLUM_ROOT)
        text = device_providers.sanitize_diagnostic(
            f"oops\x00 {root}/plugins/lab.json ")
        self.assertNotIn("\x00", text)
        self.assertNotIn(root, text)
        self.assertIn("plugins/lab.json", text)
        self.assertEqual(
            device_providers.public_diagnostics(["a", "a", "", None, "b"]),
            ("a", "b"))
        self.assertEqual(
            len(device_providers.sanitize_diagnostic("x" * 500)),
            device_providers.DIAGNOSTIC_TEXT_MAX)
        self.assertEqual(device_providers.sanitize_diagnostic(""),
                         "unknown error")


if __name__ == "__main__":
    unittest.main()
