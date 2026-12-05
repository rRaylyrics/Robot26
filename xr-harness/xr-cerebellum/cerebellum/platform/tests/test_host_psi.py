#!/usr/bin/env python3
"""宿主压力采样（host_psi）单测：字段形状、PSI 解析、开关与文件落点。

采样是诊断设施，唯一硬要求是「绝不打扰控制面」：解析失败给空、写失败只吞当
行、interval<=0 直接不起线程。本文件同时钉住字段名——它们要和 run 的 cycle
台账按时间轴对账，改名等于把两份证据拆散。
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import host_psi  # noqa: E402


class ReadPressureTest(unittest.TestCase):
    def test_parses_some_and_full_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cpu")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("some avg10=14.87 avg60=22.31 avg300=25.25 total=20464466933\n"
                             "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
            parsed = host_psi.read_pressure(path)
        self.assertEqual(parsed["some_avg10"], 14.87)
        self.assertEqual(parsed["some_avg300"], 25.25)
        self.assertEqual(parsed["full_avg10"], 0.0)

    def test_missing_file_is_empty_not_fatal(self):
        self.assertEqual(host_psi.read_pressure("/proc/pressure/nope"), {})

    def test_garbage_lines_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "io")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("nonsense\nsome avg10=oops total=1\n")
            parsed = host_psi.read_pressure(path)
        self.assertEqual(parsed, {"some_total": 1.0})


class SampleShapeTest(unittest.TestCase):
    def test_sample_has_the_reconciliation_fields(self):
        entry = host_psi.sample_once(active_task=lambda: "run-x")
        for key in ("ts", "iso", "load1", "load5", "load15", "procs",
                    "finalize_procs", "psi_cpu_some", "psi_io_some",
                    "psi_io_full", "psi_mem_some", "psi_mem_full",
                    "active_task"):
            self.assertIn(key, entry)
        self.assertEqual(entry["active_task"], "run-x")
        self.assertIsInstance(entry["procs"], int)
        self.assertGreaterEqual(entry["finalize_procs"], 0)
        self.assertGreaterEqual(entry["load1"], 0.0)
        json.dumps(entry)  # 必须可序列化（inf/NaN 会写坏 jsonl）

    def test_broken_active_task_probe_is_not_fatal(self):
        def probe():
            raise RuntimeError("nope")

        entry = host_psi.sample_once(active_task=probe)
        self.assertIsNone(entry["active_task"])


class StartSamplerTest(unittest.TestCase):
    def test_zero_interval_disables_sampling(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(host_psi.start_sampler(
                runs_root=tmp, interval_s=0.0))
            self.assertFalse(os.path.exists(host_psi.sampler_path(tmp)))

    def test_sampler_writes_lines_until_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            thread = host_psi.start_sampler(
                runs_root=tmp, interval_s=0.05, active_task=lambda: "run-y")
            self.assertIsNotNone(thread)
            deadline = time.monotonic() + 2.0
            path = host_psi.sampler_path(tmp)
            while time.monotonic() < deadline:
                if os.path.exists(path) and os.path.getsize(path) > 0:
                    break
                time.sleep(0.02)
            with open(path, encoding="utf-8") as handle:
                first = json.loads(handle.readline())
        self.assertEqual(first["active_task"], "run-y")
        self.assertIn("finalize_procs", first)

    def test_write_failure_is_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(host_psi, "sample_once",
                                   side_effect=RuntimeError("boom")):
                thread = host_psi.start_sampler(runs_root=tmp, interval_s=0.02)
                # 轮询 mock 至少被调到 2 次（首次异常被吞、采样循环仍在转的
                # 直接证据），上界沿用原死等 0.1s。
                deadline = time.monotonic() + 0.1
                while time.monotonic() < deadline:
                    if host_psi.sample_once.call_count >= 2:
                        break
                    time.sleep(0.005)
        self.assertIsNotNone(thread)  # 线程还活着，没把异常抛给控制面


class TopProcessesTest(unittest.TestCase):
    """按进程的 CPU 读数（2026-09-12 加）。

    现场：15:31–15:35 主机 cpu_some 63–73%、上下文切换 13 万次/秒、线程 2397，而
    容器里只有 0–2 个收尾进程、没有活动 run——只记总量与 PSI 时点不出是谁在抢。
    """

    def test_delta_becomes_percent(self):
        prev = {1: 10.0, 2: 5.0}
        cur = {1: 10.5, 2: 5.25}  # 一秒内各用 0.5s / 0.25s
        rows = host_psi.top_processes(prev, cur, 1.0)
        self.assertEqual([row["pid"] for row in rows], [1, 2])
        self.assertEqual(rows[0]["cpu_pct"], 50.0)
        self.assertEqual(rows[1]["cpu_pct"], 25.0)

    def test_elapsed_scales_the_percentage(self):
        rows = host_psi.top_processes({1: 0.0}, {1: 0.5}, 0.5)
        self.assertEqual(rows[0]["cpu_pct"], 100.0)

    def test_new_processes_are_skipped_on_first_sight(self):
        # 收尾 worker 刚启动那一拍：没有上一次读数，累计 CPU 会被当成「这一秒用了
        # 这么多」——最容易虚报的地方，直接跳过。
        rows = host_psi.top_processes({1: 0.0}, {1: 0.1, 99: 30.0}, 1.0)
        self.assertEqual([row["pid"] for row in rows], [1])

    def test_idle_processes_are_dropped(self):
        self.assertEqual(host_psi.top_processes({1: 5.0}, {1: 5.0}, 1.0), [])

    def test_limit_and_sorting(self):
        prev = {i: 0.0 for i in range(10)}
        cur = {i: float(i) for i in range(10)}
        rows = host_psi.top_processes(prev, cur, 1.0, limit=3)
        self.assertEqual([row["pid"] for row in rows], [9, 8, 7])

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "Linux procfs only")
    def test_read_proc_cpu_sees_self(self):
        snapshot = host_psi.read_proc_cpu()
        self.assertIn(os.getpid(), snapshot)
        self.assertGreaterEqual(snapshot[os.getpid()], 0.0)

    def test_proc_name_never_raises(self):
        self.assertTrue(host_psi.proc_name(os.getpid()))
        self.assertTrue(host_psi.proc_name(2 ** 30))  # 不存在的 pid → 占位符

    def test_sampler_rows_carry_top_procs(self):
        with tempfile.TemporaryDirectory() as tmp:
            host_psi.start_sampler(runs_root=tmp, interval_s=0.05)
            path = host_psi.sampler_path(tmp)
            rows: list = []
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    with open(path, encoding="utf-8") as handle:
                        rows = [json.loads(line) for line in handle if line.strip()]
                except OSError:
                    rows = []
                if rows:
                    break
                time.sleep(0.03)
            self.assertTrue(rows, "采样线程没写出任何行")
            self.assertIn("top_procs", rows[-1])
            self.assertIsInstance(rows[-1]["top_procs"], list)


if __name__ == "__main__":
    unittest.main()
