"""收尾串行闸：反复快速起停不许把多个编码子进程叠在一起。

现场（2026-09-11）：连续「跑 1s → 终止 → 立刻再跑」几下，从第二跑起机械臂
走走停停——三路 MP4 编码的收尾子进程同时在跑（nice(10) 也压不住），活动 run 的
160Hz 位姿发布被挤掉帧，cycle 记录里 `superseded` 从 1–3 飙到 85–108。

本文件钉住修复后的语义：同一时刻只有一个收尾在跑（flock），其余排队但**绝不
被丢掉**（等到超时照样跑）。
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import record_finalize  # noqa: E402


class FinalizeSerialLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.package_dir = os.path.join(self.tmp.name, "task_packages", "run-x")
        os.makedirs(self.package_dir)

    def _lock_path(self):
        return os.path.join(os.path.dirname(self.package_dir),
                            record_finalize._LOCK_NAME)

    def test_first_holder_gets_the_slot_immediately(self):
        started = time.monotonic()
        handle, acquired = record_finalize._acquire_finalize_slot(self.package_dir)
        self.assertTrue(acquired)
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertTrue(os.path.exists(self._lock_path()))
        handle.close()

    def test_second_holder_waits_then_runs_anyway(self):
        first, acquired = record_finalize._acquire_finalize_slot(self.package_dir)
        self.assertTrue(acquired)
        try:
            with mock.patch.object(record_finalize, "_LOCK_WAIT_S", 0.3):
                started = time.monotonic()
                second, second_acquired = record_finalize._acquire_finalize_slot(
                    self.package_dir)
                waited = time.monotonic() - started
            self.assertFalse(second_acquired,
                             "第一个还持锁时第二个不许拿到")
            self.assertGreaterEqual(waited, 0.3, "必须等满等待预算而不是自旋")
            self.assertIsNotNone(second, "超时也要返回句柄——收尾绝不许丢")
            second.close()
        finally:
            first.close()

    def test_slot_is_reusable_once_released(self):
        first, _ = record_finalize._acquire_finalize_slot(self.package_dir)
        first.close()
        started = time.monotonic()
        third, acquired = record_finalize._acquire_finalize_slot(self.package_dir)
        self.assertTrue(acquired, "释放后必须立刻能拿到")
        self.assertLess(time.monotonic() - started, 0.2)
        third.close()

    def test_unwritable_lock_path_never_blocks_the_finalize(self):
        missing = os.path.join(self.tmp.name, "nope", "run-y")
        handle, acquired = record_finalize._acquire_finalize_slot(missing)
        self.assertIsNone(handle)
        self.assertFalse(acquired)


if __name__ == "__main__":
    unittest.main()
