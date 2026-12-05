#!/usr/bin/env python3
"""摄取侧 CPU 修复（2026-09-11 线程普查定位）单测。

普查（SIGUSR2 → 每线程累计 CPU）实测 motion 进程空转 ~70% 核，两个主犯都在
ROS2 摄取侧：
  agent-control-state-ros2  38%  —— 状态节点 8 条订阅、1540 msg/s 的 dispatch
  agent-control-ros2        23%  —— SDK 任务节点**没有任何订阅**却 20Hz 空转
发布线程每帧只用几百微秒 GIL，却被这两条线饿到 30-42ms 的断口。本文件钉住
后者的修复与发布线程的同进程优先级：

1. _task_spin 只在有在飞调用时 spin（窗口外等事件，不再空转）；
2. _task_call 进出在飞窗口成对（异常路径也必须清）；
3. _raise_publish_thread_priority 的边界（-5 及以上不动、失败静默）。
"""

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

MOTION_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MOTION_ROOT))

import backend as backend_mod  # noqa: E402
from backend.pose_mixin import PoseMixin  # noqa: E402
from backend.sdk_task_mixin import SdkTaskMixin  # noqa: E402


class TaskSpinGatingTest(unittest.TestCase):
    def _harness(self, inflight: bool, bridge: bool = False):
        harness = object.__new__(SdkTaskMixin)
        harness._task_stop = threading.Event()
        harness._task_inflight = threading.Event()
        harness._task_bridge_demand = threading.Event()
        if inflight:
            harness._task_inflight.set()
        if bridge:
            harness._task_bridge_demand.set()
        harness._task_executor = SimpleNamespace(spin_once=mock.Mock())
        return harness

    def test_idle_loop_does_not_spin(self):
        harness = self._harness(inflight=False)
        thread = threading.Thread(target=harness._task_spin, daemon=True)
        thread.start()
        # 空闲期（在飞事件未置位）：一次 spin_once 都不许发生——这正是 23% 空转
        # 的来源。等停止之后再置位唤醒，避免把「退出前那一拍」算进空闲期。
        time.sleep(0.3)
        idle_calls = harness._task_executor.spin_once.call_count
        harness._task_stop.set()
        harness._task_inflight.set()  # 让 wait 立刻返回，线程尽快退出
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(idle_calls, 0)

    def test_inflight_call_keeps_spinning(self):
        harness = self._harness(inflight=True)
        thread = threading.Thread(target=harness._task_spin, daemon=True)
        thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if harness._task_executor.spin_once.call_count:
                break
            time.sleep(0.02)
        harness._task_stop.set()
        thread.join(timeout=2.0)
        self.assertGreaterEqual(harness._task_executor.spin_once.call_count, 1)


class SubscriptionDemandSpinTest(unittest.TestCase):
    """订阅在用（接管桥主臂位姿 / 控制会话夹爪反馈）也必须 spin。

    2026-09-11 事故：初版只按「在飞 service 调用」spin，接管桥的主臂位姿回调被
    一起饿死 → 接管在 vendor_start 阶段 DEADLINE_EXCEEDED「主臂位姿数据未就绪，
    未启动接管桥」（takeover.jsonl 有据），而主臂话题实测 200 Hz 一直在发。
    """

    def _run_briefly(self, harness, seconds: float = 0.3) -> int:
        thread = threading.Thread(target=harness._task_spin, daemon=True)
        thread.start()
        time.sleep(seconds)
        calls = harness._task_executor.spin_once.call_count
        harness._task_stop.set()
        harness._task_inflight.set()          # 唤醒（老实现）/ 让循环尽快退出
        thread.join(timeout=2.0)
        return calls

    def test_bridge_demand_keeps_spinning(self):
        harness = TaskSpinGatingTest()._harness(inflight=False, bridge=True)
        self.assertGreater(self._run_briefly(harness), 0)

    def test_no_demand_at_all_keeps_the_loop_asleep(self):
        """三类需求全消失后必须彻底不 spin（2026-09-11 资源审计后的不变量）。

        审计实测：控制会话（含 600s 热待机）期间本线程恒定 23% 核，因为夹爪
        反馈订阅被登记成了需求，而那份订阅与状态线程订的是同两条 400Hz topic。
        订阅删掉、需求标志一并消失，本组钉住「没有任何需求 = 一次都不 spin」。"""
        harness = TaskSpinGatingTest()._harness(inflight=False)
        self.assertEqual(self._run_briefly(harness, seconds=0.3), 0)


class GripperFeedbackSingleSourceTest(unittest.TestCase):
    """夹爪反馈单源化：状态线程喂 _gripper_fb，任务节点不再重复订阅。

    同进程、同两条 400Hz topic 订两遍的代价 = SDK 任务节点常驻 23% 核
    （唤醒 ~800/s = 2 × 400Hz）。本组钉住数据来源与「不许再订回来」。
    """

    @staticmethod
    def _reader(sink):
        """裸构造 Ros2StateReader：__init__ 里会 import rclpy，测试环境没有。"""
        from backend.core import Ros2StateReader

        reader = object.__new__(Ros2StateReader)
        reader._gripper_sink = sink
        reader._condition = threading.Condition()
        reader._samples = {}
        reader._closed = False
        return reader

    @staticmethod
    def _gripper_message(value, effort=()):
        msg = SimpleNamespace(position=[value], header=SimpleNamespace(
            stamp=SimpleNamespace(sec=10, nanosec=0)))
        if effort:
            msg.effort = list(effort)
        return msg

    def test_state_reader_hands_the_value_to_the_sink(self):
        seen = []
        reader = self._reader(lambda side, value: seen.append((side, value)))
        reader._on_gripper("left", self._gripper_message(1.25))
        self.assertEqual(seen, [("left", 1.25)])
        # 2026-09-19 起样本为 (位置, 电机电流) 二元组：effort 缺字段/缺省记 0。
        self.assertEqual(reader._samples[("left", "gripper")][0], (1.25, 0.0))

    def test_state_reader_keeps_gripper_effort(self):
        reader = self._reader(None)
        reader._on_gripper("left", self._gripper_message(0.02, effort=[-0.73, 0.1]))
        self.assertEqual(reader._samples[("left", "gripper")][0], (0.02, -0.73))

    def test_broken_sink_never_breaks_the_state_path(self):
        def sink(side, value):
            raise RuntimeError("boom")

        reader = self._reader(sink)
        reader._on_gripper("right", self._gripper_message(2.5))
        self.assertEqual(reader._samples[("right", "gripper")][0], (2.5, 0.0))

    def test_pose_mixin_records_the_sink_value(self):
        harness = object.__new__(PoseMixin)
        harness._gripper_fb = {"left": None, "right": None}
        harness._gripper_fb_lock = threading.Lock()
        harness.note_gripper_feedback("left", 3.75)
        self.assertEqual(harness._gripper_fb["left"], 3.75)

    def test_gripper_topics_are_subscribed_only_by_the_state_reader(self):
        """源码级不变量：夹爪反馈只有一处订阅，且话题来自机器档案。

        2026-09-17（M1 通道层）后话题字面量搬到了
        `machine_profiles/desktop/bindings.yaml`：core.py 里再也不许出现
        `/left_gripper/joint_states`，读口键的形状仍留在 `_TOPICS` 里。
        """
        motion_root = MOTION_ROOT
        pose_src = (motion_root / "backend" / "pose_mixin.py").read_text(
            encoding="utf-8")
        # 整个 pose_mixin 不许再有订阅：夹爪反馈是它唯一订过的东西。
        self.assertNotIn("create_subscription", pose_src,
                         "夹爪反馈订阅不许加回任务节点（与状态线程重复，"
                         "代价是 23% 核常驻空转）")
        core_src = (motion_root / "backend" / "core.py").read_text(
            encoding="utf-8")
        # 话题字面量已迁出 motion：core.py 只保留读口键（值为空串兜底）。
        self.assertNotIn("/left_gripper/joint_states", core_src)
        self.assertNotIn("/right_gripper/joint_states", core_src)
        self.assertIn('("left", "gripper"): ""', core_src)
        # 唯一事实源：机器档案里必须有这两条绑定。
        bindings_src = (MOTION_ROOT.parent
                        / "machine_profiles" / "desktop" / "bindings.yaml"
                        ).read_text(encoding="utf-8")
        self.assertIn("/left_gripper/joint_states", bindings_src)
        self.assertIn("/right_gripper/joint_states", bindings_src)

    def test_control_demand_flag_is_gone(self):
        """控制会话不再登记订阅需求——需求没了，标志也该没了。"""
        motion_root = MOTION_ROOT
        for name in ("control_mixin.py", "sdk_task_mixin.py",
                     "session_mixin.py"):
            text = (motion_root / "backend" / name).read_text(encoding="utf-8")
            body = "\n".join(
                line for line in text.splitlines()
                if not line.lstrip().startswith("#"))
            self.assertNotIn("_task_control_demand", body, name)


class TaskCallInflightTest(unittest.TestCase):
    class _Future:
        def __init__(self, value):
            self._value = value
            self._done = False

        def done(self):
            return self._done

        def call_soon(self, value):
            self._value = value
            self._done = True

        def exception(self):
            return None

        def result(self):
            return self._value

    def _harness(self):
        harness = object.__new__(SdkTaskMixin)
        self.future = self._Future("ok")
        client = SimpleNamespace(
            wait_for_service=mock.Mock(return_value=True),
            call_async=mock.Mock(return_value=self.future),
        )
        harness._task_call_lock = threading.RLock()
        harness._ensure_task_executor_alive = mock.Mock()
        harness._task_stop = threading.Event()
        harness._task_thread = threading.current_thread()
        return harness, client

    def test_inflight_event_is_cleared_after_success(self):
        harness, client = self._harness()
        harness._task_inflight = threading.Event()
        watcher = threading.Thread(
            target=lambda: (time.sleep(0.05), self.future.call_soon("ok")),
            daemon=True)
        watcher.start()
        result = harness._task_call(client, object(), 2.0)
        self.assertEqual(result, "ok")
        self.assertFalse(harness._task_inflight.is_set())

    def test_inflight_event_is_cleared_after_timeout(self):
        harness, client = self._harness()
        harness._task_inflight = threading.Event()
        with self.assertRaises(RuntimeError):
            harness._task_call(client, object(), 0.05)
        self.assertFalse(harness._task_inflight.is_set())


class PublishThreadPriorityTest(unittest.TestCase):
    def test_raises_priority_below_process_level(self):
        harness = object.__new__(PoseMixin)
        with mock.patch.object(os, "setpriority") as setpriority:
            with mock.patch.dict(os.environ,
                                 {"CEREBELLUM_MOTION_POSE_PUBLISH_NICE": "-8"}):
                harness._raise_publish_thread_priority()
        setpriority.assert_called_once()
        self.assertEqual(setpriority.call_args[0][2], -8)

    def test_noop_when_not_below_process_level(self):
        harness = object.__new__(PoseMixin)
        with mock.patch.object(os, "setpriority") as setpriority:
            with mock.patch.dict(os.environ,
                                 {"CEREBELLUM_MOTION_POSE_PUBLISH_NICE": "-5"}):
                harness._raise_publish_thread_priority()
        setpriority.assert_not_called()

    def test_permission_error_is_swallowed(self):
        harness = object.__new__(PoseMixin)
        with mock.patch.object(os, "setpriority",
                               side_effect=PermissionError("no CAP_SYS_NICE")):
            with mock.patch.dict(os.environ,
                                 {"CEREBELLUM_MOTION_POSE_PUBLISH_NICE": "-8"}):
                harness._raise_publish_thread_priority()  # 不得上抛


if __name__ == "__main__":
    unittest.main()
