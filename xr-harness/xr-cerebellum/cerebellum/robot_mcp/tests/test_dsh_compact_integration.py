"""Opt-in official DSH → MCP stdio → latest RAP adapter/runtime integration."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from compact_rap_fixture import running


@unittest.skipUnless(os.environ.get('DSH_INSTALL_ROOT') and os.environ.get('RAP_ROBODOJO_ROOT'),
    'set DSH_INSTALL_ROOT and RAP_ROBODOJO_ROOT for official DSH integration')
class DshIntegration(unittest.TestCase):
    def test_official_registry_discovery_and_dispatch(self):
        root = Path(__file__).parents[1]
        for extra in ([], ['policy_list']):
            with self.subTest(extra=extra), running() as endpoint, tempfile.TemporaryDirectory() as tmp:
                config = Path(tmp)/'mcp.json'
                config.write_text(json.dumps({'services': {'rap': endpoint}, 'mcp': {
                    'artifact_dir': tmp, 'log_path': str(Path(tmp)/'audit.jsonl'),
                    'policy_dir': str(root/'policies'), 'rap_extra_tools': extra}}))
                result = subprocess.run([os.environ.get('NODE_BINARY', 'node'),
                    str(root/'tests/dsh_compact_smoke.mjs'), str(config)],
                    env={**os.environ, 'MCP_TEST_PYTHON': sys.executable,
                         'MCP_TEST_SRC': str(root/'src'), 'TEST_EXTRA_POLICY': '1' if extra else '0'},
                    text=True, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stdout + '\n' + result.stderr)
                evidence = json.loads(result.stdout.strip().splitlines()[-1])
                self.assertEqual(evidence['status'], 'passed')
                self.assertEqual(len(evidence['tools']), 9 + len(extra))
                print(json.dumps(evidence))
