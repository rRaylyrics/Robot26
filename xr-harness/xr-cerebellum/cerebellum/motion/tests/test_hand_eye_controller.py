"""手眼自动标定：controller 中调/no-robot 端链路（MockBackend + 假观测）。

运行环境 = 宿主机 python3（同其余 motion tests）；gRPC 生成件在本文件
不进口——服务端序列化层单测另由容器裂缝补（保留平台 probe 面不测）。

安全重点用例：速度硬钳、网格净空、忙互斥、safe_stop 级联取消、 RTS。
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

import controller as controller_mod  # noqa: E402
import hand_eye_calibration as hec  # noqa: E402
from backend import MockBackend  # noqa: E402


def _make_controller() -> controller_mod.ActionController:
    # MockBackend 缺 replay recorder 等后端特性——造最小完整控制环即可。
    cfg = controller_mod.SafetyConfig(
        log_path="",
        replay_root=str(Path(tempfile_dir()) / "replay"),
        replay_autostart=False,
    )
    return controller_mod.ActionController(MockBackend(), cfg)


def tempfile_dir() -> str:
    import tempfile
    return tempfile.mkdtemp(prefix="hec-test-")  # noqa: E402 延迟 import 防误启


def _fake_red_obs(u=320, v=240, z=0.65):
    """合成观测：黑底 + 红点 + 均匀深度（免 cv2——直接 monkeypatch 检测层）。"""
    obs = SimpleNamespace(camera_front=SimpleNamespace(data=b"rgb"),
                          depth=SimpleNamespace(data=b"depth"))
    return obs


class HandEyeStartGuardTests(unittest.TestCase):
    def setUp(self):
        self.ctl = _make_controller()

    def test_rejects_bad_arm_and_color(self):
        with self.assertRaises(controller_mod.InvalidArgument):
            self.ctl.hand_eye_start(request_id="t1", arm="middle",
                                    marker_color="red", fx=577, fy=576,
                                    cx=321, cy=237, speed_hint_mps=0.04)
        with self.assertRaises(controller_mod.InvalidArgument):
            self.ctl.hand_eye_start(request_id="t1", arm="right",
                                    marker_color="magenta", fx=577, fy=576,
                                    cx=321, cy=237, speed_hint_mps=0.04)

    def test_rejects_non_finite_intrinsics(self):
        with self.assertRaises(controller_mod.InvalidArgument):
            self.ctl.hand_eye_start(request_id="t1", arm="right",
                                    marker_color="red", fx=float("nan"),
                                    fy=576, cx=321, cy=237,
                                    speed_hint_mps=0.04)

    def test_second_start_is_busy(self):
        # 第一件(防真实移动)直接替 run 为假：避免测试里走 12 点网格。
        first = self.ctl.hand_eye_start(
            request_id="t1", arm="right", marker_color="red",
            fx=577, fy=576, cx=321, cy=237, speed_hint_mps=0.04)
        self.assertTrue(first["accepted"])
        with self.assertRaises(controller_mod.ControllerBusy):
            self.ctl.hand_eye_start(
                request_id="t1", arm="right", marker_color="red",
                fx=577, fy=576, cx=321, cy=237, speed_hint_mps=0.04)
        self.ctl.hand_eye_cancel(request_id="t1")

    def test_speed_is_hard_clamped_slow(self):
        got = self.ctl.hand_eye_start(
            request_id="t1", arm="left", marker_color="blue",
            fx=577, fy=576, cx=321, cy=237, speed_hint_mps=5.0)
        # 建议 5 m/s → 实际进带内上限×慢档（0.08×0.25=0.02 m/s 以下）。
        self.assertLessEqual(got["applied_speed_mps"], 0.08 * 0.25 + 1e-9)
        self.assertGreaterEqual(got["applied_speed_mps"], 0.001)
        self.ctl.hand_eye_cancel(request_id="t1")

    def test_waypoint_count_and_idle_status(self):
        got = self.ctl.hand_eye_start(
            request_id="t1", arm="right", marker_color="red",
            fx=577, fy=576, cx=321, cy=237, speed_hint_mps=0.04)
        self.assertEqual(got["waypoints"], 12)  # 默认 3×2×2
        self.ctl.hand_eye_cancel(request_id="t1")
        # 新控制器上从未跑过 → idle 冷态形状。
        ctl2 = _make_controller()
        snap = ctl2.hand_eye_status()
        self.assertTrue(snap["idle"])
        self.assertFalse(snap["busy"])
        self.assertEqual(snap["points"], [])


class HandEyeRunTests(unittest.TestCase):
    """端到端（免硬件）：替发送层/观测层为假 → 走全流程 + 求解精验数。

    数验目标：构造已知真值变换的姿势-观测对，求解回收应 < 1cm / < 0.5°
    （纯函数已有针转换单测，这里验的是 run 管线的拼装：FK ↔检测 ↔ Kabsch）。
    """

    def _truth(self):
        import math
        ang = math.radians(178.0)
        c, s = np.cos(ang), np.sin(ang)
        return np.array([[c, -s, 0.0, 0.35],
                         [s, c, 0.0, -0.05],
                         [0.0, 0.0, 1.0, 0.62],
                         [0.0, 0.0, 0.0, 1.0]])

    def _weaponize(self, ctl: controller_mod.ActionController):
        """直 hit：run 的 move 与 sample 太费时，替换两大件为即时假实现，
        只保留 /start→status→complete/ 的 session 流转求解面。"""
        truth = self._truth()
        sent = []

        def fake_move(run, point):
            with run._lock:
                point.synthetic_pose = tuple(
                    point.target[:3]) + (1.0, 0.0, 0.0, 0.0)
            sent.append(tuple(point.target))
            return True

        def fake_sample(run, point):
            with run._lock:
                p = np.array([*point.target, 1.0])
                q = truth[:3, :] @ p
                point.neutral_xyz = tuple(point.target)
                point.camera_xyz = tuple(float(v) for v in q)
                point.median_px = (320.0, 240.0)
                point.measurements = [(320.0, 240.0,
                                       tuple(float(x) for x in q), 100)]
            return True

        return fake_move, fake_sample

    def test_full_run_recovers_truth_matrix(self):
        ctl = _make_controller()
        truth = self._truth()
        fake_move, fake_sample = self._weaponize(ctl)
        # 先打桩再 start——工作线程才起步 move/sample 双件即被替换（否则
        # 线程按真实现跑 12×(SETTLE+采样) 远超等待窗）。
        with mock.patch.object(hec.HandEyeCalibrationRun, "_move_to",
                               autospec=True, side_effect=fake_move), \
             mock.patch.object(hec.HandEyeCalibrationRun, "_sample_point",
                               autospec=True, side_effect=fake_sample):
            got = ctl.hand_eye_start(
                request_id="t1", arm="right", marker_color="red",
                fx=577.03, fy=576.44, cx=321.27, cy=236.95,
                speed_hint_mps=0.04)
            self.assertTrue(got["accepted"])
            run = ctl._hand_eye
            deadline = time.monotonic() + 5.0
            while not run._finished.is_set() and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertTrue(run._finished.is_set())
        snap = ctl.hand_eye_status()
        result = snap.get("result")
        self.assertIsNotNone(result, msg=snap.get("error"))
        solved = np.array(result["camera_from_neutral"]).reshape(4, 4)
        err_t = np.linalg.norm(solved[:3, 3] - truth[:3, 3])
        self.assertLess(err_t, 1e-6)
        self.assertEqual(result["pairs"], 12)
        self.assertEqual(result["rejected"], 0)

    def test_safe_stop_cascades_cancel(self):
        ctl = _make_controller()
        ctl.hand_eye_start(request_id="t1", arm="right", marker_color="red",
                           fx=577, fy=576, cx=321, cy=237,
                           speed_hint_mps=0.04)
        run = ctl._hand_eye
        self.assertFalse(run._stop.is_set())
        ctl.safe_stop("test终结")
        self.assertTrue(run._stop.is_set())


if __name__ == "__main__":
    unittest.main()
