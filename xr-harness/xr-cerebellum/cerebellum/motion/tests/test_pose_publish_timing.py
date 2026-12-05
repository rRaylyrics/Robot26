#!/usr/bin/env python3
"""发布节奏台账（2026-09-11「连续快起快停第二轮开始卡」归因）单测。

事故链：每轮 run 收尾的编码子进程与下一轮活动 run 重叠 → motion 进程里的
160Hz 位姿发布线程拿不到 GIL/CPU → 发布间隔从 6.26ms 变成 8.8ms 均值、p99
25-33ms、321 帧里 107-118 帧被 newest-wins 顶替从未上总线 → 机械臂走走停停。
投递台账只说「有没有送到」，本台账说「送得匀不匀」——它必须是一份可信的
证据，所以分位口径、首帧剔除、run_delay 抽采都在这里钉死。
"""
import ast
import os
import sys
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

MOTION_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MOTION_ROOT))

import backend as backend_mod  # noqa: E402  (motion/backend.py 兼容壳)
from backend.core import _percentile  # noqa: E402
from backend.pose_mixin import PoseMixin  # noqa: E402


def _fake_pose_module():
    """geometry_msgs.msg 替身：_publish_pose 只按属性读写 PoseStamped。"""

    class _Pose:
        def __init__(self):
            self.position = SimpleNamespace(x=0.0, y=0.0, z=0.0)
            self.orientation = SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0)

    class _Stamped:
        def __init__(self):
            self.header = SimpleNamespace(stamp=None)
            self.pose = _Pose()

    return SimpleNamespace(PoseStamped=_Stamped)


class PercentileTest(unittest.TestCase):
    def test_empty_is_zero(self):
        self.assertEqual(_percentile([], 0.95), 0.0)

    def test_nearest_neighbour_without_interpolation(self):
        values = [1.0, 2.0, 3.0, 4.0, 100.0]
        self.assertEqual(_percentile(values, 0.0), 1.0)
        self.assertEqual(_percentile(values, 0.5), 3.0)
        self.assertEqual(_percentile(values, 0.95), 100.0)
        self.assertEqual(_percentile(values, 1.0), 100.0)

    def test_quantile_is_clamped(self):
        self.assertEqual(_percentile([5.0, 7.0], -1.0), 5.0)
        self.assertEqual(_percentile([5.0, 7.0], 2.0), 7.0)


class PublishTimingLedgerTest(unittest.TestCase):
    """_note_pose_publish / pose_publish_timing 的记账语义。"""

    def _harness(self):
        harness = object.__new__(PoseMixin)
        harness._pose_publish_samples = __import__("collections").deque(
            maxlen=8192)
        harness._pose_publish_lock = threading.Lock()
        harness._pose_publish_last_mono = 0.0
        harness._pose_publish_frame_index = 0
        harness._pose_run_delay_last_ns = 0
        return harness

    def test_first_frame_gap_is_excluded(self):
        harness = self._harness()
        harness._note_pose_publish(
            enqueued_mono=time.monotonic(), build_ms=0.2, publish_ms=0.3)
        timing = harness.pose_publish_timing()
        self.assertEqual(timing["timing_frames"], 1)
        # 首帧没有上一帧可比：不产生 gap 分位，也不污染 max。
        self.assertNotIn("gap_max_ms", timing)
        self.assertEqual(timing["gap_over_12ms"], 0)

    def test_gap_relay_and_segment_stats(self):
        harness = self._harness()
        now = time.monotonic()
        # 上一帧发布完成于 50ms 前 → 本帧 gap≈50ms；入队于 10ms 前 → relay≈10ms。
        harness._pose_publish_last_mono = now - 0.05
        harness._note_pose_publish(
            enqueued_mono=time.monotonic() - 0.01,
            build_ms=0.4, publish_ms=0.6)
        timing = harness.pose_publish_timing()
        self.assertAlmostEqual(timing["gap_max_ms"], 50.0, delta=12.0)
        self.assertAlmostEqual(timing["gap_p50_ms"], 50.0, delta=12.0)
        self.assertEqual(timing["gap_over_12ms"], 1)
        self.assertAlmostEqual(timing["relay_max_ms"], 10.0, delta=12.0)
        self.assertEqual(timing["build_p95_ms"], 0.4)
        self.assertEqual(timing["publish_max_ms"], 0.6)

    def test_timing_read_clears_the_ledger(self):
        harness = self._harness()
        harness._note_pose_publish(
            enqueued_mono=time.monotonic(), build_ms=0.1, publish_ms=0.1)
        self.assertTrue(harness.pose_publish_timing())
        self.assertEqual(harness.pose_publish_timing(), {})

    def test_run_delay_sampled_every_n_frames(self):
        harness = self._harness()
        harness._read_pose_thread_run_delay_ms = mock.Mock(return_value=4.0)
        for _ in range(15):
            harness._note_pose_publish(
                enqueued_mono=time.monotonic(), build_ms=0.0, publish_ms=0.0)
        self.assertEqual(harness._read_pose_thread_run_delay_ms.call_count, 0)
        harness._note_pose_publish(
            enqueued_mono=time.monotonic(), build_ms=0.0, publish_ms=0.0)
        self.assertEqual(harness._read_pose_thread_run_delay_ms.call_count, 1)
        timing = harness.pose_publish_timing()
        self.assertEqual(timing["run_delay_total_ms"], 4.0)
        self.assertEqual(timing["run_delay_max_ms"], 4.0)

    def test_run_delay_reads_own_schedstat(self):
        """真读一次 /proc/self/task/<tid>/schedstat：只要求不抛且非负。"""
        harness = self._harness()
        self.assertGreaterEqual(
            harness._read_pose_thread_run_delay_ms(), 0.0)


class PublishPoseTimingTest(unittest.TestCase):
    """_publish_pose 返回 (构帧, DDS 调用) 两段耗时，且镜像行为不变。"""

    def setUp(self):
        self._saved = sys.modules.get("geometry_msgs.msg")
        sys.modules["geometry_msgs.msg"] = _fake_pose_module()

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("geometry_msgs.msg", None)
        else:
            sys.modules["geometry_msgs.msg"] = self._saved

    def _backend(self):
        be = object.__new__(PoseMixin)
        be._pose_pubs = {"left": mock.Mock()}
        be._master_pose_pubs = {}
        be._task_node = SimpleNamespace(get_clock=lambda: SimpleNamespace(
            now=lambda: SimpleNamespace(to_msg=lambda: None)))
        be._pose_message = lambda values: SimpleNamespace(
            position=SimpleNamespace(x=1, y=2, z=3),
            orientation=SimpleNamespace(x=0, y=0, z=0, w=1))
        return be

    def test_returns_two_segment_durations(self):
        be = self._backend()
        build_ms, publish_ms = be._publish_pose("left", [1, 2, 3, 0, 0, 0, 1])
        self.assertGreaterEqual(build_ms, 0.0)
        self.assertGreaterEqual(publish_ms, 0.0)
        self.assertLess(build_ms, 1000.0)

    def test_mirror_publish_is_included_in_publish_segment(self):
        be = self._backend()
        master_pub = mock.Mock()
        be._master_pose_pubs = {"left": master_pub}
        be._publish_pose("left", [1, 2, 3, 0, 0, 0, 1])
        master_pub.publish.assert_called_once()
        self.assertIs(be._pose_pubs["left"].publish.call_args[0][0],
                      master_pub.publish.call_args[0][0])


class DuplicateLedgerCopiesTest(unittest.TestCase):
    """pose_mixin 与 delivery_mixin 的同名台账方法是拆分遗留的重复实现，
    MRO 上 PoseMixin 在前——两份必须逐字一致，否则改一份等于没改。"""

    def _method_dump(self, filename: str, class_name: str,
                     method: str) -> str:
        tree = ast.parse((MOTION_ROOT / "backend" / filename).read_text(
            encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                for item in node.body:
                    if (isinstance(item, ast.FunctionDef)
                            and item.name == method):
                        return ast.dump(item)
        raise AssertionError(f"{filename}:{class_name}.{method} not found")

    def test_delivery_ledger_copies_do_not_drift(self):
        for method in ("_journal_pose_delivery", "pose_delivery_events",
                       "pose_delivery_stats"):
            self.assertEqual(
                self._method_dump("pose_mixin.py", "PoseMixin", method),
                self._method_dump("delivery_mixin.py", "DeliveryMixin", method),
                f"{method} 两份实现已漂移",
            )

    def test_publish_timing_lives_only_in_pose_mixin(self):
        """节奏台账单源：采样在发布线程里，重复一份只会是永不生效的副本。"""
        self.assertTrue(
            self._method_dump("pose_mixin.py", "PoseMixin",
                              "pose_publish_timing"))
        with self.assertRaises(AssertionError):
            self._method_dump("delivery_mixin.py", "DeliveryMixin",
                              "pose_publish_timing")


if __name__ == "__main__":
    unittest.main()
