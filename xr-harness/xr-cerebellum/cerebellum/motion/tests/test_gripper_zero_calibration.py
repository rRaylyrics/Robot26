"""抓夹零点校准（独立维护操作）回归：RPC 控制器层语义。

背景：2026-09-19 右夹爪零点漂移事故（显示 -5% 实际未闭合）。用户定调：
例程 ~20s 太长、不并归位，平台设置页留专门按钮，经 CalibrateGripperZero
RPC 触发。本文件锁住控制器层契约：

- 成功：ok=True，双侧读数透传（backend 返回 stop_position/stop_effort）；
- 后端抛错：ok=False + 错误串，动作锁正常释放（下次可再来）；
- 闭合验证出带：ok=False 且错误串点名出带侧；
- 忙碌：动作锁被占时抛 ControllerBusy（与 set_grippers 同一纪律）；
- SafetyConfig：验收新旋钮、拒绝 v1 死字段（home_gripper_zero_* 已移除）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

from backend import MockBackend  # noqa: E402
from controller import (  # noqa: E402
    ActionController,
    ControllerBusy,
    SafetyConfig,
    load_config,
)


class GripperZeroCalibrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = SafetyConfig(
            log_path=str(Path(self.tmp.name) / "actions.jsonl"),
            replay_root=str(Path(self.tmp.name) / "replay"),
            replay_autostart=False,
        )
        self.backend = MockBackend(left_gripper=0.0, right_gripper=0.0)
        self.controller = ActionController(self.backend, self.config)
        self.addCleanup(self.controller.close)

    def test_success_returns_per_side_readings(self):
        result = self.controller.calibrate_gripper_zero(request_id="tz-1")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["request_id"], "tz-1")
        for side in ("left", "right"):
            self.assertIn("stop_position", result[side])
            self.assertIn("stop_effort", result[side])
            self.assertAlmostEqual(
                result[side]["stop_position"],
                self.config.home_gripper_close_position,
            )
        # 配置旋钮如实传给了后端（厂商例程判定归稳与闭合验证的判带）。
        self.assertEqual(len(self.backend.gripper_zero_calls), 1)
        call = self.backend.gripper_zero_calls[0]
        self.assertEqual(
            call["recal_timeout_s"], self.config.gripper_zero_recal_timeout_s)
        self.assertEqual(call["min_run_s"], self.config.gripper_zero_min_run_s)
        self.assertEqual(
            call["close_band_rad"], self.config.gripper_zero_close_band_rad)

    def test_backend_error_keeps_lock_released(self):
        self.backend.gripper_zero_error = RuntimeError("vendor trigger rejected")
        result = self.controller.calibrate_gripper_zero(request_id="tz-2")
        self.assertFalse(result["ok"])
        self.assertIn("vendor trigger rejected", result["error"])
        self.assertNotIn("left", result)
        # 锁已释放：紧接着可以再来一次（恢复后端）。
        self.backend.gripper_zero_error = None
        retry = self.controller.calibrate_gripper_zero(request_id="tz-2r")
        self.assertTrue(retry["ok"], retry)

    def test_out_of_band_reports_side(self):
        def fake(**_kw):
            return {
                "left": {
                    "stop_position": 0.004,
                    "stop_effort": -0.71,
                    "within_band": True,
                },
                "right": {
                    "stop_position": 0.33,
                    "stop_effort": -0.05,
                    "within_band": False,
                },
            }

        self.backend.calibrate_gripper_zero = fake
        result = self.controller.calibrate_gripper_zero(request_id="tz-3")
        self.assertFalse(result["ok"])
        self.assertIn("right", result["error"])
        self.assertIn("出带", result["error"])
        # 出带也把双侧读数带回来（运维要看的是数字，不是一句失败）。
        self.assertAlmostEqual(result["right"]["stop_position"], 0.33)
        self.assertAlmostEqual(result["left"]["stop_position"], 0.004)

    def test_busy_when_action_lock_held(self):
        self.controller._action_lock.acquire()
        self.addCleanup(self.controller._action_lock.release)
        started = time.monotonic()
        with self.assertRaises(ControllerBusy):
            self.controller.calibrate_gripper_zero(request_id="tz-4")
        # 非阻塞：busy 拒绝必须是立刻的（不能让面板卡住转圈）。
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(self.backend.gripper_zero_calls, [])

    def test_no_motion_session_started(self):
        """校准不建立运动会话：厂商例程全权管理夹爪。"""
        self.controller.calibrate_gripper_zero(request_id="tz-5")
        self.assertFalse(self.backend.control_active)
        self.assertEqual(self.backend.gripper_commands, [])


class GripperZeroConfigTest(unittest.TestCase):
    def test_defaults_validate(self):
        from controller.core import _validate_config

        _validate_config(SafetyConfig())

    def test_min_run_must_fit_timeout(self):
        from controller.core import _validate_config

        with self.assertRaises(ValueError):
            _validate_config(
                SafetyConfig(
                    gripper_zero_recal_timeout_s=20.0,
                    gripper_zero_min_run_s=20.0,
                )
            )
        with self.assertRaises(ValueError):
            _validate_config(SafetyConfig(gripper_zero_close_band_rad=0.0))

    def test_v1_field_names_are_dead(self):
        """v1 方案（回流归位末段）的字段不许借尸还魂。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"home_gripper_zero_probe": True}))
            with self.assertRaises(ValueError):
                load_config(str(path))

    def test_repo_config_json_loads(self):
        repo_config = RPC_ROOT / "config.json"
        config = load_config(str(repo_config))
        self.assertGreater(config.gripper_zero_recal_timeout_s, 0)


if __name__ == "__main__":
    unittest.main()
