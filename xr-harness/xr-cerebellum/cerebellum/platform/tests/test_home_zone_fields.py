"""「归位带」实时读数（_home_zone_fields）回归（2026-09，run-153b33d95792
实机上报）：

活动 run 闸门曾读 ``_active.get("busy")``——_active 从无此键——恒判闲，
快照 ``active_home_zone`` 恒 None，页面「归位带」恒「读数失败」。本文件
锁住三态：无 run → 全 None 且不动 motion RPC；有 run + 位姿球标定 → 按
球心距离分带（在位/远离）；GetState 失败 → 保持 None（不抛出）。
"""

from __future__ import annotations

import math
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

try:  # 开发机 Python 可能没装 robot 侧 grpc 依赖
    import server  # noqa: E402
except ImportError:  # pragma: no cover - minimal CI image
    server = None


def _fake_state(left_pose, right_pose):
    left = types.SimpleNamespace(end_pose=list(left_pose), joints_pos=[])
    right = types.SimpleNamespace(end_pose=list(right_pose), joints_pos=[])
    return types.SimpleNamespace(error="", left=left, right=right)


@unittest.skipIf(server is None, "platform runtime dependencies are not installed")
class HomeZoneFieldsTests(unittest.TestCase):
    LEFT_REF = [0.30, 0.10, 0.20]
    RIGHT_REF = [-0.30, 0.10, 0.20]

    def setUp(self):
        self._old_active = dict(server._active)
        self._old_cache = {k: (dict(v) if isinstance(v, dict) else v)
                           for k, v in server._home_zone_cache.items()}
        # 测试每步都绕开 0.8s TTL：真实时钟下 at=0 必然过期。
        server._home_zone_cache.update({"at": 0.0, "fields": {}})

    def tearDown(self):
        with server._state_lock:
            server._active.clear()
            server._active.update(self._old_active)
        server._home_zone_cache.update(self._old_cache)

    def _activate(self):
        with server._state_lock:
            server._active.update({
                "task_id": "run-home-zone",
                "instruction": "回收归位",
                "home_judge": True,
                "home_judge_ref_pos": list(self.LEFT_REF + self.RIGHT_REF),
                "home_judge_pos_tol_m": 0.05,
            })

    def _fields_at(self, left_pose, right_pose):
        stub = mock.Mock()
        stub.GetState.return_value = _fake_state(left_pose, right_pose)
        with mock.patch.object(server, "_stub", return_value=(stub, 0.6)):
            return server._home_zone_fields()

    def test_idle_never_calls_motion_rpc(self):
        with server._state_lock:
            server._active.update({"instruction": None, "home_judge": True})
        with mock.patch.object(server, "_stub") as stub:
            fields = server._home_zone_fields()
        stub.assert_not_called()
        self.assertIsNone(fields["active_home_zone"])
        self.assertIsNone(fields["active_home_ref"])

    def test_active_run_pos_ref_at_home_zone(self):
        self._activate()
        fields = self._fields_at(self.LEFT_REF, self.RIGHT_REF)
        self.assertEqual(fields["active_home_zone"], "at_home")
        self.assertTrue(fields["active_home_ref"])
        self.assertEqual(fields["active_home_pos_err_cm"], 0.0)
        self.assertEqual(fields["active_home_pos_tol_m"], 0.05)
        # 按臂分行（2026-10 用户定调：当前任务分别显示双臂归位状态与距离）。
        arms = fields["active_home_arms"]
        self.assertEqual([a["side"] for a in arms], ["left", "right"])
        for arm in arms:
            self.assertTrue(arm["valid"])
            self.assertTrue(arm["in_band"])
            self.assertEqual(arm["zone"], "at_home", arm)
            self.assertEqual(arm["distance_cm"], 0.0)
            self.assertEqual(arm["tolerance_cm"], 5.0)

    def test_active_run_pos_ref_far_zone(self):
        self._activate()
        far_left = [self.LEFT_REF[0] + 0.5, self.LEFT_REF[1], self.LEFT_REF[2]]
        fields = self._fields_at(far_left, self.RIGHT_REF)
        self.assertEqual(fields["active_home_zone"], "far")
        self.assertGreater(fields["active_home_pos_err_cm"], 15.0)
        arms = fields["active_home_arms"]
        self.assertEqual([(a["zone"], a["in_band"]) for a in arms],
                         [("far", False), ("at_home", True)])
        self.assertEqual(arms[1]["distance_cm"], 0.0)

    def test_joints_mode_per_arm_rows(self):
        """关节零位模式按臂分行：每臂 valid/in_band/zone/最偏电机/容差；
        聚合 zone 按双臂有效口径取最差。"""
        with server._state_lock:
            server._active.update({
                "task_id": "run-home-zone-joints",
                "instruction": "回收归位",
                "home_judge": True,
                "home_judge_ref_pos": None,
                "home_judge_pos_tol_m": None,
                "home_judge_tolerance_deg": 5.0,
            })
        left = types.SimpleNamespace(end_pose=[], joints_pos=[0.0, 0.0, 0.0])
        right = types.SimpleNamespace(end_pose=[],
                                      joints_pos=[0.0, math.radians(20.0), 0.0])
        stub = mock.Mock()
        stub.GetState.return_value = types.SimpleNamespace(
            error="", left=left, right=right)
        with mock.patch.object(server, "_stub", return_value=(stub, 0.6)):
            fields = server._home_zone_fields()
        self.assertFalse(fields["active_home_ref"])
        self.assertEqual(fields["active_home_zone"], "far")
        arms = fields["active_home_arms"]
        self.assertEqual([a["side"] for a in arms], ["left", "right"])
        self.assertTrue(arms[0]["in_band"])
        self.assertEqual(arms[0]["zone"], "at_home")
        self.assertEqual(arms[0]["max_dev_deg"], 0.0)
        self.assertFalse(arms[1]["in_band"])
        self.assertEqual(arms[1]["zone"], "far")
        self.assertEqual(arms[1]["worst_joint"], 2)
        self.assertEqual(arms[1]["max_dev_deg"], 20.0)
        self.assertEqual(arms[1]["tolerance_deg"], 5.0)

    def test_one_arm_missing_reading_no_aggregate_at_home(self):
        """2026-10 用户定调（与触发语义同源）：任一臂失联 = 归位证据不全——
        聚合行不给 at_home/tween/far（不随「可见臂」虚报），但失联臂分行
        如实标 valid=False / 读数失败。"""
        self._activate()
        fields = self._fields_at(self.LEFT_REF, [None, 0.1, 0.2])
        self.assertIsNone(fields["active_home_zone"])
        self.assertIsNone(fields["active_home_pos_err_cm"])
        arms = fields["active_home_arms"]
        self.assertEqual([(a["valid"], a["in_band"]) for a in arms],
                         [(True, True), (False, None)])
        self.assertIsNone(arms[1]["distance_cm"])
        self.assertIsNone(arms[1]["zone"])

    def test_getstate_failure_keeps_none_zone(self):
        self._activate()
        stub = mock.Mock()
        stub.GetState.side_effect = RuntimeError("motion down")
        with mock.patch.object(server, "_stub", return_value=(stub, 0.6)):
            fields = server._home_zone_fields()
        self.assertIsNone(fields["active_home_zone"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
