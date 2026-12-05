"""激活 503 必须带出适配器原始 error（相机停更/后端未起等），不能只说 not ready。

复现 2026-10-26 线上报障：相机快照停更 9 小时，Health 详因被吞，前端只见
"target adapter is not ready or is busy"，无从排查。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CEREBELLUM_SYSTEM0_LEGACY", "1")

import grpc  # noqa: E402
from domains import system0 as dsys  # noqa: E402


class _FakeRegistry:
    def __init__(self):
        self.connections = {"m1": {"motion_addr": "10.0.0.1:1"}}


class _FakeSrv:
    grpc = grpc

    def __init__(self, health):
        import threading
        self.SYSTEM0_LOCK = threading.Lock()
        self.SYSTEM0_BY_ID = {"m1": {"id": "m1", "kind": "dual", "descriptor": {},
                                     "scenes": ()}}
        self.SYSTEM0_REGISTRY = _FakeRegistry()
        self._active = {}
        self._teleop_state = {}
        self._run_lock = None
        self._health = health

    def _discover_system0(self, system0_id):
        return self.SYSTEM0_BY_ID[system0_id]

    def _system0_deps(self, system0_id):
        return {"health": lambda: self._health}


class ActivateErrorDetailTests(unittest.TestCase):
    def _activate(self, health):
        fake = _FakeSrv(health)
        with mock.patch.object(dsys, "_srv", lambda: fake):
            return dsys._system0_activate_payload("m1")

    def test_unhealthy_adapter_detail_is_surfaced(self):
        health = {"healthy": False, "robot_ready": False, "busy": False,
                  "error": "camera.front.rgb: timed out waiting for a fresh "
                           "synchronized camera snapshot: camera_front=age:33631350.6ms"}
        payload, code = self._activate(health)
        self.assertEqual(code, 503)
        self.assertFalse(payload["ok"])
        self.assertIn("not ready or is busy", payload["error"])
        self.assertIn("camera.front.rgb: timed out", payload["error"])

    def test_busy_adapter_detail_is_surfaced(self):
        health = {"healthy": True, "robot_ready": True, "busy": True,
                  "error": "teleop session holds the adapter"}
        payload, code = self._activate(health)
        self.assertEqual(code, 503)
        self.assertIn("teleop session holds the adapter", payload["error"])

    def test_detail_truncated_to_400_chars(self):
        health = {"healthy": False, "robot_ready": False, "busy": False,
                  "error": "x" * 5000}
        payload, code = self._activate(health)
        self.assertEqual(code, 503)
        suffix = payload["error"].split("not ready or is busy: ", 1)[1]
        self.assertLessEqual(len(suffix), 400)

    def test_no_error_keeps_plain_reason(self):
        health = {"healthy": False, "robot_ready": False, "busy": False, "error": ""}
        payload, code = self._activate(health)
        self.assertEqual(code, 503)
        self.assertEqual(payload["error"],
                         "System0 activation failed: target adapter is not ready or is busy")


if __name__ == "__main__":
    unittest.main()


class SceneResetStatusTests(unittest.TestCase):
    def test_expected_pool_suspension_is_loading_but_other_errors_stay_visible(self):
        from observations import ObservationError
        from cerebellum_robot.platform_observations import ObservationClientError
        fake = _FakeSrv({})
        fake.SYSTEM0_BY_ID['m1']['scene_switch_mode'] = 'hot'
        for error_type in (ObservationError, ObservationClientError):
            for code, detail, expected in (
                ('device_suspended', 'environment reset', 'loading'),
                ('device_suspended', 'maintenance', 'unavailable'),
                ('source_replaced', 'environment reset', 'unavailable'),
            ):
                with self.subTest(error_type=error_type, code=code, detail=detail):
                    with mock.patch.object(dsys, '_srv', lambda: fake), mock.patch.object(
                            dsys, '_adapter_scene_call', side_effect=error_type(code, detail)):
                        value = dsys._scene_runtime('m1')
                    self.assertEqual(value['scene_state'], expected)
                    self.assertEqual('error' in value, expected != 'loading')


class SceneSwitchAdmissionTests(unittest.TestCase):
    def test_cached_scene_profile_avoids_media_discovery_and_retains_target_checks(self):
        import threading, time
        fake = _FakeSrv({})
        fake._run_lock = threading.Lock()
        fake.SYSTEM0_LOCK = threading.Lock()
        fake._system0 = {'scene_by_system0': {}}
        fake.time = time
        fake._system0_execution_id = lambda: 'm1'
        fake._system0_snapshot = lambda: {'ok': True}
        fake._invalidate_system0_observations = mock.Mock()
        fake._discover_system0 = mock.Mock(side_effect=AssertionError('media warming; no rediscovery'))
        fake.SYSTEM0_BY_ID['m1'].update(scene_switch_mode='hot', scene_seed_available=True,
                                       scenes=[{'id': 'flowers', 'available': True}])
        with mock.patch.object(dsys, '_srv', lambda: fake), mock.patch.object(
                dsys, '_system0_execution_id', lambda: fake._system0_execution_id()), mock.patch(
                'trajectory_replay.is_busy', return_value=False), mock.patch.object(
                dsys, '_adapter_scene_call', return_value={'ok': True, 'ready': True}) as command:
            result, code = dsys._system0_activate_payload('m1', scene='flowers', seed=21)
            self.assertEqual(code, 202, result)
            import time
            for _ in range(100):
                if not fake._run_lock.locked(): break
                time.sleep(.001)
            command.assert_called_once_with('m1', 'SelectScene', {'scene': 'flowers', 'seed': 21})
            fake._discover_system0.assert_not_called()
            self.assertFalse(fake._run_lock.locked())
            command.reset_mock()
            self.assertEqual(dsys._system0_activate_payload('m1', scene='missing')[1], 400)
            fake._system0_execution_id = lambda: 'other'
            self.assertEqual(dsys._system0_activate_payload('m1', scene='flowers')[1], 409)
            command.assert_not_called()
