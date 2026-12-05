#!/usr/bin/env python3
"""收尾并发硬闸与「延后不并排」语义（2026-09-15 生产站点 事故修复）。

现场：让路门 + flock 只保证「不同时开始」，挡不住风暴——backlog 跳门 + flock
等 900s 超时照跑，叠到 19 个 record_finalize 子进程；单进程 RSS 1.4GB、宿主
15GB 只剩 218MB、swap 100%、Chrome SIGTRAP 整页退出、整机假死硬重启。

本文件钉住修复后的语义：
1. 平台里同时存在的收尾 worker 有**不可绕过**的上限（默认 1）；
2. 子进程回报 deferred（flock 未拿到）时父进程排队重试，**不回退内联编码**；
3. record_finalize 拿不到 flock 时写 deferred 结果并返回 3，绝不编码；
4. 已 reparent 的孤儿收尾进程是要回收的对象（ppid==1 判据），回收只做一次。
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import recordings  # noqa: E402
import record_finalize  # noqa: E402


class MaxWorkersTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(recordings, "_finalize_sweep_done", False))
        self.enterContext(mock.patch.object(recordings, "_orphan_finalizer_pids", return_value=[]))

    def test_default_is_one_worker(self):
        self.assertEqual(recordings._FINALIZE_MAX_WORKERS, 1)
        self.assertIsInstance(recordings._finalize_workers_sem,
                              threading.BoundedSemaphore)

    def test_busy_slot_defers_instead_of_queueing_forever(self):
        """槽位被占且等待预算耗尽：如实报延后，不 spawn、不回退内联。"""
        ctx = {"task_id": "run-busy", "record_video": True,
               "instruction": "t", "started_ms": 1}
        with tempfile.TemporaryDirectory() as tmp:
            recordings._finalize_workers_sem.acquire()  # 占住唯一槽位
            try:
                with mock.patch.object(recordings, "_FINALIZE_WORKER_WAIT_S", 0.05), \
                     mock.patch.object(recordings.subprocess, "Popen") as popen:
                    videos, native, error = recordings._encode_videos_in_subprocess(
                        tmp, [], ctx, 2, idle_probe=None)
                popen.assert_not_called()
                self.assertIsNone(videos)
                self.assertIsNone(native)
                self.assertIn("busy", error)
            finally:
                recordings._finalize_workers_sem.release()

    def test_slot_is_released_after_a_normal_worker_run(self):
        ctx = {"task_id": "run-rel", "record_video": True,
               "instruction": "t", "started_ms": 1}
        result_path = {"value": None}

        class _FakeProc:
            returncode = 0
            pid = 1

            def poll(self):
                return 0

            def wait(self, timeout=None):
                with open(result_path["value"], "w", encoding="utf-8") as handle:
                    json.dump({"videos": {"front": "f.mp4"}, "native_episode": None,
                               "error": "", "threads": 1, "deferred": False}, handle)
                return 0

            def kill(self):
                pass

        def fake_popen(argv, **kwargs):
            result_path["value"] = argv[3]
            return _FakeProc()

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(recordings.subprocess, "Popen", fake_popen):
                recordings._encode_videos_in_subprocess(
                    tmp, [], ctx, 2, idle_probe=None)
            # 跑完必须把槽位还回来，否则下一次收尾会被永久延后。
            self.assertTrue(recordings._finalize_workers_sem.acquire(timeout=0.2))
            recordings._finalize_workers_sem.release()

    def test_deferred_worker_is_retried_and_never_inlined(self):
        """子进程报 deferred：重试，绝不用内联兜底（内联会把编码拉回平台进程）。"""
        ctx = {"task_id": "run-def", "record_video": True,
               "instruction": "t", "started_ms": 1}
        calls = {"n": 0}

        class _FakeProc:
            pid = 2

            def __init__(self, result_path):
                self.result_path = result_path
                self.returncode = 3

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                with open(self.result_path, "w", encoding="utf-8") as handle:
                    json.dump({"videos": {}, "native_episode": None,
                               "error": "slot busy", "deferred": True}, handle)
                return 3

            def kill(self):
                pass

        def fake_popen(argv, **kwargs):
            calls["n"] += 1
            return _FakeProc(argv[3])

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(recordings.subprocess, "Popen", fake_popen), \
                 mock.patch.object(recordings, "_FINALIZE_DEFER_RETRIES", 2), \
                 mock.patch.object(recordings, "_FINALIZE_DEFER_SLEEP_S", 0.0), \
                 mock.patch.object(recordings, "_encode_videos_inline",
                                   side_effect=AssertionError("must not inline")):
                videos, native, error = recordings._encode_videos_in_subprocess(
                    tmp, [], ctx, 2, idle_probe=None)
        self.assertEqual(calls["n"], 3)  # 1 次 + 2 次重试
        self.assertIsNone(videos)
        self.assertIn("deferred", error)


class OrphanReapTest(unittest.TestCase):
    def test_own_child_is_not_considered_an_orphan(self):
        """ppid 不是 1 的收尾进程绝不能被当成孤儿（否则会误杀在编 worker）。"""
        script = os.path.join(str(PLATFORM_DIR), "record_finalize.py")
        pids = recordings._orphan_finalizer_pids(script)
        self.assertNotIn(os.getpid(), pids)
        self.assertIsInstance(pids, list)

    def test_sweep_is_idempotent(self):
        saved = recordings._finalize_sweep_done
        recordings._finalize_sweep_done = False
        try:
            recordings._continue_orphan_finalizers()
            self.assertEqual(recordings._continue_orphan_finalizers(), 0)
        finally:
            recordings._finalize_sweep_done = saved


class RecordFinalizeDeferTest(unittest.TestCase):
    def test_defer_writes_a_deferred_result_and_exits_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_path = os.path.join(tmp, "result.json")
            rc = record_finalize._defer(result_path, "slot busy")
            self.assertEqual(rc, 3)
            with open(result_path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertTrue(payload["deferred"])
        self.assertEqual(payload["error"], "slot busy")
        self.assertEqual(payload["videos"], {})

    def test_sched_idle_is_off_by_default_and_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_FINALIZE_SCHED_IDLE", None)
            self.assertFalse(record_finalize._sched_idle_enabled())
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_FINALIZE_SCHED_IDLE": "1"}):
            self.assertTrue(record_finalize._sched_idle_enabled())

    def test_lock_contention_defers_without_touching_the_encoder(self):
        """拿到锁文件但等满预算：退出码 3，且不配线程/不绑核。"""
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = os.path.join(tmp, "run-def")
            os.makedirs(package_dir)
            job_path = os.path.join(tmp, "job.json")
            with open(job_path, "w", encoding="utf-8") as handle:
                json.dump({"package_dir": package_dir, "task_id": "run-def",
                           "samples": [], "record_video": False}, handle)
            lock_handle = open(os.path.join(tmp, ".finalize.lock"), "a+")
            self.addCleanup(lock_handle.close)
            calls = []

            def _slot(_package_dir):
                return lock_handle, False  # 拿到句柄但没拿到锁

            with mock.patch.object(record_finalize, "_apply_memory_cap", return_value=None), \
                 mock.patch.object(record_finalize, "_renice", return_value="test"), \
                 mock.patch.object(record_finalize, "_acquire_finalize_slot", _slot), \
                 mock.patch.object(record_finalize, "_limit_threads",
                                   lambda: calls.append("threads") or 1):
                rc = record_finalize.main(["record_finalize.py", job_path,
                                           os.path.join(tmp, "result.json")])
            self.assertEqual(rc, 3)
            self.assertEqual(calls, [])
            with open(os.path.join(tmp, "result.json"), encoding="utf-8") as fh:
                self.assertTrue(json.load(fh)["deferred"])


if __name__ == "__main__":
    unittest.main()
