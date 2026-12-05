"""自适应时间轴（VLA 原生动作间隔 -> model_control_hz/interpolation）单元测试。

覆盖 2610 服务端 metadata 的两种字段形态、老后端无 metadata 的回退、
慢模型插值上限与快模型（无法满足 RAP 命令间隔）的回退。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import motion_loop  # noqa: E402


class ResolveTimebaseTest(unittest.TestCase):
    def test_model_metadata_cannot_raise_the_selected_rap_driver_interpolation_limit(self):
        hz,count,source,dt=motion_loop.resolve_timebase({'action_dt':.0337},fallback_hz=10,
            fallback_interpolation=1,max_interpolation=1,target_command_hz=176)
        self.assertEqual(count,1)
        self.assertEqual(source,'vla_metadata')
        self.assertAlmostEqual(hz,1/.0337,places=3)

    def test_2610_metadata_uses_native_rate(self):
        hz, interpolation, source, dt = motion_loop.resolve_timebase(
            {"action_dt": 0.0337, "action_horizon": 32},
            fallback_hz=16.0,
            fallback_interpolation=10,
        )
        self.assertEqual(source, "vla_metadata")
        self.assertAlmostEqual(dt, 0.0337, places=6)
        self.assertAlmostEqual(hz, 29.674, places=3)
        self.assertEqual(interpolation, 6)
        command_hz = motion_loop.dense_command_control_hz(hz, interpolation)
        self.assertAlmostEqual(command_hz, 178.04, places=2)
        self.assertLessEqual(command_hz, 200.0)

    def test_dense_duration_preserves_model_time(self):
        for dt in (0.0337, 0.0625, 0.1):
            hz, count, _, _ = motion_loop.resolve_timebase(
                {"action_dt": dt}, fallback_hz=16, fallback_interpolation=10)
            duration = 32 * count / motion_loop.dense_command_control_hz(hz, count)
            self.assertAlmostEqual(duration, 32 * dt, places=4)

    def test_nested_cb_rtc_action_dt(self):
        hz, interpolation, source, _ = motion_loop.resolve_timebase(
            {"cb_rtc": {"action_dt_s": 0.0337}},
            fallback_hz=16.0,
            fallback_interpolation=10,
        )
        self.assertEqual(source, "vla_metadata")
        self.assertEqual(interpolation, 6)
        self.assertGreater(hz, 29.0)

    def test_string_value_accepted(self):
        _, interpolation, source, _ = motion_loop.resolve_timebase(
            {"action_dt_s": "0.0337"},
            fallback_hz=16.0,
            fallback_interpolation=10,
        )
        self.assertEqual(source, "vla_metadata")
        self.assertEqual(interpolation, 6)

    def test_missing_metadata_keeps_config(self):
        for metadata in (None, {}, {"model": "wall-x", "action_horizon": 32}):
            hz, interpolation, source, dt = motion_loop.resolve_timebase(
                metadata, fallback_hz=16.0, fallback_interpolation=10
            )
            self.assertEqual((hz, interpolation, source, dt), (16.0, 10, "config", None))

    def test_invalid_metadata_keeps_config(self):
        for metadata in (
            {"action_dt": 0.0},
            {"action_dt": -0.0337},
            {"action_dt": float("nan")},
            {"action_dt": "not-a-number"},
            {"action_dt": 2.0},
        ):
            hz, interpolation, source, _ = motion_loop.resolve_timebase(
                metadata, fallback_hz=16.0, fallback_interpolation=10
            )
            self.assertEqual((hz, interpolation, source), (16.0, 10, "config"))

    def test_slow_model_interpolation_grows(self):
        hz, interpolation, source, _ = motion_loop.resolve_timebase(
            {"action_dt": 0.1}, fallback_hz=16.0, fallback_interpolation=10
        )
        self.assertEqual(source, "vla_metadata")
        self.assertAlmostEqual(hz, 10.0, places=3)
        self.assertEqual(interpolation, 18)
        self.assertLessEqual(motion_loop.dense_command_control_hz(hz, interpolation), 200.0)

    def test_fast_model_cannot_fit_command_floor(self):
        # 500Hz 模型即使 interpolation=1 也要 500Hz 命令率，超过 RAP 的 0.005s 下限。
        hz, interpolation, source, _ = motion_loop.resolve_timebase(
            {"action_dt": 0.002}, fallback_hz=16.0, fallback_interpolation=10
        )
        self.assertEqual((hz, interpolation, source), (16.0, 10, "config"))

    def test_custom_target_changes_interpolation(self):
        hz, interpolation, source, _ = motion_loop.resolve_timebase(
            {"action_dt": 0.0337},
            fallback_hz=16.0,
            fallback_interpolation=10,
            target_command_hz=150.0,
        )
        self.assertEqual(source, "vla_metadata")
        self.assertEqual(interpolation, 5)  # round(150/29.674) = 5
        self.assertLessEqual(
            motion_loop.dense_command_control_hz(hz, interpolation), 200.0
        )


if __name__ == "__main__":
    unittest.main()
