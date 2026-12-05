"""Exercise real motion CLI validation before any robot/model connection."""
from pathlib import Path
import subprocess
import sys
import unittest

LOOP = Path(__file__).resolve().parents[2] / 'platform' / 'motion_loop.py'


class MotionLoopStartupTests(unittest.TestCase):
    def test_packaged_default_robot_configuration_loads(self):
        code = """
import os, runpy, sys
os.environ.pop('CEREBELLUM_ROBOT_CONFIG', None)
namespace = runpy.run_path(sys.argv[1], run_name='motion_config_check')
config = namespace['load_config']()
assert config.source.is_file()
assert config.source.name == 'robot.yaml'
"""
        result = subprocess.run([sys.executable, '-c', code, str(LOOP)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def check_cli_error(self, args, message):
        result = subprocess.run([sys.executable, str(LOOP), 'validation only', *args],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_default_timing_reaches_cycle_budget_validation(self):
        self.check_cli_error(['--cycles', '0'], '--cycles must be in [1, 2000]')

    def test_invalid_timing_is_rejected_without_launching(self):
        for args in (['--model-control-hz', 'nan'], ['--model-control-hz', 'inf'],
                     ['--model-control-hz', '0'], ['--interpolation', '21']):
            with self.subTest(args=args):
                self.check_cli_error(args, 'invalid model-control-hz or interpolation')

    def test_invalid_action_horizon_is_rejected_without_launching(self):
        for value in ('0', '257'):
            with self.subTest(value=value):
                self.check_cli_error(
                    ['--max-action-steps', value],
                    '--max-action-steps must be in [1, 256]',
                )


if __name__ == '__main__':
    unittest.main()
