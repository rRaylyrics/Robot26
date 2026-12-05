"""return_home 自研归零回归：抓夹「轻微松开」而非全开；夹爪「张开→保持→闭合」
全程与关节归零同窗并行——关节到零位时夹爪已重新闭合完毕，到位后没有串行
闭合段（用户定调 2026-10-06）；且抓夹侧诊断失败不阻断关节归零。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

from backend import MockBackend  # noqa: E402
from controller import (  # noqa: E402
    ActionController,
    SafetyConfig,
)


class ReturnHomeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = SafetyConfig(
            log_path=str(Path(self.tmp.name) / "actions.jsonl"),
            replay_root=str(Path(self.tmp.name) / "replay"),
            replay_autostart=False,
            control_dt_default_s=0.05,
            home_gripper_open_delta=0.4,
            home_gripper_open_max=1.5,
        )
        # 结束时夹爪闭合（gripper=0.0），模拟「刚放完物体/还夹着」的常态。
        self.backend = MockBackend(left_gripper=0.0, right_gripper=0.0)
        with mock.patch.dict(
            os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}
        ):
            self.controller = ActionController(self.backend, config)
        self.addCleanup(self.controller.close)

    def _home(self, **kw):
        defaults = dict(
            lease_token="",
            request_id="test-home",
            duration_s=1.0,
            gripper_open_position=0.0,
            gripper_open_duration_s=0.2,
        )
        defaults.update(kw)
        with mock.patch("time.sleep", return_value=None):
            return self.controller.return_home(**defaults)

    def test_return_home_yields_to_a_new_action(self):
        """归零在飞时新任务进场：立刻收手，且不 request_stop、不闭合夹爪。

        用户定调（2026-09-11）：归零过程中来了新任务要「直接开始」——旧行为是
        新 chunk 撞上 _action_lock 直接 busy 被拒（上层重试），操作员看到「点了
        运行机械臂不理人」。让路后：保持当前位姿 → 释放锁 → 新动作毫秒级接上。
        """
        import threading

        calls = {"n": 0}
        real = self.backend.send_end_pose

        def ticking(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] >= 3:
                self.controller._home_preempt.set()
            return real(*args, **kwargs)

        self.backend.send_end_pose = ticking
        stop_before = self.controller._stop_pending
        result = self._home()
        self.assertTrue(result.get("preempted"), result)
        self.assertFalse(result.get("ok"))
        self.assertIn("preempted", str(result.get("error")))
        # 归零行程没有跑完（1.0s / 0.05s = 20 步，让路发生在第 3 步）。
        self.assertLess(calls["n"], 10)
        # 不 request_stop：stop_pending 会把新动作的 _begin_motion 直接拒掉。
        self.assertEqual(self.controller._stop_pending, stop_before)
        # 不闭合夹爪：新任务自己决定夹爪目标（闭合目标 0.0 不该出现）。
        commanded = {round(left, 2) for left, _ in self.backend.gripper_commands}
        self.assertNotIn(0.0, commanded)
        self.assertFalse(self.controller._home_active)

    def test_yield_helper_is_a_noop_when_not_homing(self):
        self.assertFalse(self.controller._yield_homing_for_new_action(wait_s=0.1))

    def test_yield_helper_preempts_and_takes_the_lock(self):
        import threading

        self.controller._action_lock.acquire()  # 模拟在场归零持有动作锁
        self.controller._home_active = True
        release_lock = threading.Timer(
            0.05, lambda: (
                setattr(self.controller, "_home_active", False),
                self.controller._action_lock.release(),
            ))
        release_lock.daemon = True
        release_lock.start()
        try:
            self.assertTrue(
                self.controller._yield_homing_for_new_action(wait_s=1.0))
            self.assertTrue(self.controller._home_preempt.is_set())
        finally:
            if self.controller._action_lock.locked():
                self.controller._action_lock.release()

    def test_gripper_target_is_delta_based_not_full_open(self):
        result = self._home()
        self.assertTrue(result.get("ok"), result)
        # 关节归零确实跑过（send_end_pose 被调用多次）。
        self.assertGreater(self.backend.arm_command_count, 0)
        # 抓夹张开目标 = 0 + 0.4 = 0.4（封顶 1.5），绝不是 3.9 全开。
        commanded = {round(l, 2) for l, r in self.backend.gripper_commands}
        self.assertIn(0.4, commanded)
        self.assertNotIn(3.9, commanded)
        # 闭合已编入归零行程末段（不再有 PCHIP 串行闭合段、不依赖 scipy）：
        # 归零完成的同一拍夹爪已回到全闭（0.0）。
        self.assertEqual(self.backend._left_gripper, 0.0)
        self.assertEqual(self.backend._right_gripper, 0.0)

    def test_gripper_open_close_ride_inside_the_home_window(self):
        """夹爪「张开→保持→闭合」全程与归零同拍推进（用户要求）：第一拍就同时
        给出位姿与「这一步」的开度，**最后一拍**的夹爪命令已是闭合位——关节到
        零位时夹爪重新闭合完毕，到位后没有任何串行闭合段。

        旧实现先阻塞 gripper_open_duration_s 把夹爪张开、关节才动；上个版本
        把张开并进了归零循环，但闭合仍在到位之后走一段 PCHIP（多等一个松夹
        时长）。现在三段都在归零循环内（单一写者），本测试用逐拍台账锁住整个
        剖面。"""
        journal: list[tuple[int, float]] = []

        class _JournalingBackend(MockBackend):
            def send_end_pose(self, left_pose, right_pose, left_gripper, right_gripper):
                journal.append((self.arm_command_count, float(left_gripper)))
                super().send_end_pose(
                    left_pose, right_pose, left_gripper, right_gripper)

        backend = _JournalingBackend(left_gripper=0.0, right_gripper=0.0)
        config = self.controller.config
        with mock.patch.dict(
            os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}
        ):
            controller = ActionController(backend, config)
        self.addCleanup(controller.close)
        with mock.patch.object(
            controller, "_execute_gripper_trajectory"
        ) as sequential_helper, mock.patch("time.sleep", return_value=None):
            result = controller.return_home(
                lease_token="", request_id="parallel-open-close",
                duration_s=1.0, gripper_open_position=0.0,
                gripper_open_duration_s=0.2,
            )
        self.assertTrue(result.get("ok"), result)
        # ① 第一拍就带着「部分张开」的夹爪值：不是 0（没动）也不是 0.4（已跳到目标）。
        self.assertGreater(journal[0][1], 0.0)
        self.assertLess(journal[0][1], 0.4)
        # ② 同一拍既有位姿也有夹爪（并行起步，不是串行两段）。
        self.assertEqual(journal[0][0], 0)
        # ③ 张开段 = 0.2s / dt(0.05) = 4 步走完（k=4 到目标 0.4），中段保持。
        #    行程共 20 步：k=1..4 张开、k=5..16 保持、k=17..20 闭合。
        self.assertEqual(len(journal), 20)
        self.assertAlmostEqual(journal[3][1], 0.4, places=6)   # k=4：张开到位
        self.assertAlmostEqual(journal[15][1], 0.4, places=6)  # k=16：仍在保持
        # ④ 闭合段在行程末 4 步内推进，最后一拍（k=20）恰落在闭合位 0.0。
        self.assertGreater(journal[16][1], 0.0)
        self.assertLess(journal[16][1], 0.4)
        self.assertAlmostEqual(journal[-1][1], 0.0, places=6)
        self.assertEqual(backend._left_gripper, 0.0)
        self.assertEqual(backend._right_gripper, 0.0)
        # ⑤ 到位后没有任何串行闭合段（旧实现的 0.4s 尾巴已删除）。
        sequential_helper.assert_not_called()

    def test_gripper_close_state_check_failure_does_not_abort_home(self):
        # 闭合已编入归零循环（同窗推进），不再有任何串行闭合执行路径；这里
        # 守的是到位后那条 best-effort 终态诊断——读状态抛异常也不许改
        # 「关节已归零」的终局。
        real_get_state = self.backend.get_state
        calls = {"n": 0}

        def flaky_get_state():
            calls["n"] += 1
            # 第 1 次 = 归零起步前的初始读数；第 2 次 = 到位后的终态诊断
            # （_motion_guard 已被 mock 掉，不消耗读数）。
            if calls["n"] == 2:
                raise RuntimeError("state read failed")
            return real_get_state()

        with mock.patch.object(
            self.controller, "_motion_guard", return_value=(0, 0)
        ), mock.patch.object(
            self.backend, "get_state", side_effect=flaky_get_state
        ):
            result = self._home()
        self.assertTrue(result.get("ok"), result)
        # 关节归零仍照常执行。
        self.assertGreater(self.backend.arm_command_count, 0)

    def test_explicit_gripper_position_still_wins(self):
        # 显式固定开度（>0）仍按显式值走，保持 RPC 兼容。
        result = self._home(gripper_open_position=1.0)
        self.assertTrue(result.get("ok"), result)
        commanded = {round(l, 2) for l, r in self.backend.gripper_commands}
        self.assertIn(1.0, commanded)


if __name__ == "__main__":
    unittest.main()
