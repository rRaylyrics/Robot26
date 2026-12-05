"""Generic RAP installer coverage. The test never connects to the endpoint."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "cerebellum/tools" / "install_rap_provider.py"
LABEL = "RoboVerseMuJoCoFrankaB021"
ADDRESS = "127.0.0.1:19630"


class InstallRapProviderTests(unittest.TestCase):
    def _install(self, folder, backend, label=None, address="127.0.0.1:50055"):
        out = Path(folder) / f"{backend}.json"
        command = [sys.executable, str(TOOL), "--backend", backend,
                   "--id", "lab-rap", "--address", address, "--output", str(out)]
        if label is not None:
            command += ["--label", label]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return out, json.loads(out.read_text(encoding="utf-8")), json.loads(result.stdout)

    def test_generic_rap_manifest_is_validated_and_has_no_desktop_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            path, manifest, summary = self._install(folder, "rap", LABEL, ADDRESS)
            self.assertTrue(path.is_file())
            self.assertEqual(manifest["schema"], 1)
            self.assertEqual(manifest["kind"], "rap")
            self.assertEqual(manifest["id"], "lab-rap")
            self.assertEqual(manifest["protocol"], "rap-connection-v1")
            self.assertEqual(manifest["target"], {
                "id": "lab-rap", "motion_addr": ADDRESS, "label": LABEL})
            for field in ("role", "input_targets", "input_rate_hz"):
                self.assertNotIn(field, manifest["target"])
            self.assertEqual(summary, {"kind": "rap", "id": "lab-rap",
                                       "backend": "rap", "label": LABEL,
                                       "activated": False})

            from data_sources.system0_registry import Registry
            from plugins.device_providers import trusted_candidate, rap_connection
            spec = trusted_candidate("rap", extension_id=manifest["id"],
                                     version=manifest["version"],
                                     target=manifest["target"])
            Registry.validate_connection(rap_connection(spec))

    def test_legacy_desktop_manifest_is_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            _, manifest, summary = self._install(folder, "desktop")
            self.assertEqual(manifest["detail"], "desktop: RAP v3 endpoint")
            self.assertEqual(manifest["target"], {
                "id": "lab-rap",
                "motion_addr": "127.0.0.1:50055",
                "label": "Desktop · RAP V3",
                "role": "executor",
                "input_rate_hz": 20,
                "input_targets": [
                    {"instance_id": "master_left", "capability": "state"},
                    {"instance_id": "master_right", "capability": "state"},
                ],
            })
            self.assertEqual(summary, {"kind": "rap", "id": "lab-rap",
                                       "backend": "desktop", "activated": False})

    def test_legacy_labels_are_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            for backend, label in (("robodojo", "RoboDojo · RAP V3"),
                                   ("x2real", "X2Real · RAP V3")):
                _, manifest, _ = self._install(folder, backend)
                self.assertEqual(manifest["target"]["label"], label)
                for field in ("role", "input_targets", "input_rate_hz"):
                    self.assertNotIn(field, manifest["target"])

    def test_generic_requires_truthful_label(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "missing.json"
            result = subprocess.run(
                [sys.executable, str(TOOL), "--backend", "rap", "--id", "lab-rap",
                 "--address", ADDRESS, "--output", str(out)],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--label", result.stderr)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
