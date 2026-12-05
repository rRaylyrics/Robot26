"""The multi-endpoint candidate checker validates and never touches production."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "cerebellum/tools" / "check_rap_registry.py"


class RapRegistryToolTests(unittest.TestCase):
    def test_accepts_bare_and_object_endpoints_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "endpoints.json"
            out = root / "manifests"
            source.write_text(json.dumps({"schema": 1, "endpoints": [
                "198.51.100.64:50120",
                {"id": "desktop2", "address": "192.0.2.132:50055"},
                {"id": "bad", "address": "not an address"},
            ]}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(TOOL), "--input", str(source),
                 "--output-dir", str(out)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual((report["accepted"], report["rejected"]), (2, 1))
            manifest = json.loads((out / "desktop2.json").read_text())
            self.assertEqual(manifest["kind"], "rap")
            self.assertEqual(manifest["target"]["motion_addr"],
                             "192.0.2.132:50055")
            self.assertFalse((out / "bad.json").exists())


if __name__ == "__main__":
    unittest.main()
