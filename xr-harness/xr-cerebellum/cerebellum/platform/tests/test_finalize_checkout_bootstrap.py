"""A checkout finalizer must work without an installed robot SDK wheel."""
import json
import os
from pathlib import Path
import subprocess
import sys


def test_fresh_finalizer_adds_checkout_sdk_before_importing_recordings(tmp_path):
    root = Path(__file__).resolve().parents[3]
    script = root / 'cerebellum/platform/record_finalize.py'
    sdk = root / 'cerebellum/robot/src'
    job = tmp_path / 'job.json'
    result = tmp_path / 'result.json'
    job.write_text(json.dumps({'package_dir': str(tmp_path), 'task_id': 'bootstrap',
        'samples': [], 'skip_encode': True, 'record_video': False, 'standard_bag_done': True}))
    # Test environments may have the SDK installed. Refuse that fallback so the
    # test reproduces the checkout-only deployment; retain real dependencies.
    probe = '''
import importlib.abc, sys, runpy
from pathlib import Path
script, sdk, job, result = sys.argv[1:]
class CheckoutOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'cerebellum_robot' and sdk not in sys.path:
            raise ModuleNotFoundError('checkout SDK is not on child sys.path')
sys.meta_path.insert(0, CheckoutOnly())
sys.path.insert(0, str(Path(script).parent))
sys.argv = [script, job, result]
runpy.run_path(script, run_name='__main__')
'''
    env = {**os.environ, 'PYTHONPATH': str(root / 'cerebellum'),
           'CEREBELLUM_DATA_ROOT': str(tmp_path)}
    process = subprocess.run([sys.executable, '-c', probe, str(script), str(sdk),
                              str(job), str(result)], env=env, cwd=tmp_path,
                             capture_output=True, text=True, timeout=30)
    assert process.returncode == 0, (result.read_text() if result.exists() else process.stderr)
    assert not json.loads(result.read_text()).get('error')
