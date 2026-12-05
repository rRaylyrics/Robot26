"""sysmon（系统级性能监视）纯逻辑回归：分类器/瓶颈判定/环形缓冲/事件沿/落盘回读。

采样本体读 /proc（真值），差分只在同一进程内两轮之间有意义——测试手工连打
_sample_once 两次拿有 CPU% 的第二帧；probe 全 mock，不触 server。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sysmon  # noqa: E402

from unittest import mock  # noqa: E402


class ClassifyTests(unittest.TestCase):
    def test_known_categories(self):
        cases = [
            ("python", "/opt/xr/py_env/bin/python /opt/xr-cerebellum/platform/record_finalize.py /tmp/job.json /tmp/r.json", "finalize"),
            ("python", "python /opt/xr-cerebellum/motion/server.py --port 50054", "motion"),
            ("python", "python /opt/xr-cerebellum/platform/server.py", "platform"),
            ("teleoperation", "", "vendor_ctrl"),
            ("x2robot_control", "", "vendor_ctrl"),
            ("databridge", "", "vendor_ctrl"),
            ("recorder", "", "vendor_ctrl"),
            ("firefox", "/usr/lib/firefox/firefox", "browser"),
            ("Isolated Web Co", "", "browser"),
            ("pt_main_thread", "python -m vllm.entrypoints.openai.api_server", "inference"),
            ("[kworker/0:1]", "", "kernel"),
            ("mystery", "", "other"),
        ]
        for comm, cmd, want in cases:
            with self.subTest(comm=comm):
                self.assertEqual(sysmon.classify_process(comm, cmd), want)


class BottleneckTests(unittest.TestCase):
    def _sample(self, **kw):
        base = {"cores": 10, "cpu_busy": 30.0, "load1": 2.0,
                "obs": {"age_ms": 60.0, "last_capture_ms": 5.0, "max_age_ms": 750},
                "top": [], "psi": {}}
        base.update(kw)
        return base

    def test_ok_when_quiet(self):
        verdict = sysmon.bottleneck_of(self._sample())
        self.assertEqual(verdict["kind"], "ok")
        self.assertEqual(verdict["issues"], [])

    def test_cpu_saturated_and_dominant_excludes_vendor_floor(self):
        # 厂商控制环是常驻底载——主导类别应跳过它报真正的大头（浏览器/收尾等）。
        verdict = sysmon.bottleneck_of(self._sample(
            cpu_busy=92.0,
            top=[{"cls": "vendor_ctrl", "cpu": 200.0},
                 {"cls": "browser", "cpu": 60.0}],
        ))
        self.assertEqual(verdict["kind"], "cpu_saturated")
        self.assertTrue(any("CPU" in s for s in verdict["issues"]))
        self.assertEqual(verdict["dominant"]["category"], "browser")

    def test_load_and_psi_lines(self):
        verdict = sysmon.bottleneck_of(self._sample(
            load1=11.0, psi={"cpu_some10": 75.0}))
        self.assertEqual(verdict["kind"], "cpu_saturated")
        joined = " ".join(verdict["issues"])
        self.assertIn("load1", joined)
        self.assertIn("PSI", joined)

    def test_obs_lines_independent_of_cpu(self):
        verdict = sysmon.bottleneck_of(self._sample(
            obs={"age_ms": 900.0, "last_capture_ms": 240.0, "max_age_ms": 750}))
        self.assertEqual(verdict["kind"], "obs_capture")
        joined = " ".join(verdict["issues"])
        self.assertIn("观测抓取", joined)
        self.assertIn("观测年龄", joined)


class MonitorTests(unittest.TestCase):
    def test_ring_and_now_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = sysmon.SystemMonitor(
                probe=lambda: {"run_busy": True, "task_id": "t1",
                               "takeover_phase": "active", "teleop_active": True,
                               "obs": {"age_ms": 40.0, "last_capture_ms": 3.0,
                                       "max_age_ms": 750}},
                storage_dir=tmp)
            with mock.patch.object(sysmon, "_iter_procs", return_value={}),                     mock.patch.object(sysmon, "_read_cpu_times",
                                      return_value=None):
                mon._sample_once()
                mon._sample_once()
                mon._flush(force=True)
            latest = mon.latest()
            self.assertTrue(latest["run_busy"])
            self.assertEqual(latest["takeover_phase"], "active")
            payload = mon.now_payload()
            self.assertTrue(payload["ok"])
            kinds = [ev["kind"] for ev in payload["events"]]
            self.assertIn("run_start", kinds)
            self.assertIn("teleop_start", kinds)
            self.assertIn("takeover", kinds)

    def test_series_downsample_and_event_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            base = int(time.time() * 1000) - 120_000
            for i in range(120):
                with mon._lock:
                    mon._samples.append({
                        "t_ms": base + i * 1000, "load1": 1.0, "cpu_busy": 10.0,
                        "obs": {"age_ms": 30.0, "last_capture_ms": 2.0},
                        "run_busy": i % 2 == 0, "top": [],
                        "bottleneck": {"kind": "ok", "issues": [], "dominant": None},
                    })
            out = mon.series(minutes=5, max_points=10)
            self.assertLessEqual(out["count"], 10)
            self.assertEqual(out["samples"][0]["t_ms"], base)
            self.assertEqual(out["window_end_ms"] - out["window_start_ms"], 300_000)
            self.assertLess(out["window_start_ms"], out["from_ms"])
            with mock.patch.object(mon, "_iter_disk_samples", wraps=mon._iter_disk_samples) as disk:
                longer = mon.series(minutes=60, max_points=10)
                self.assertEqual(longer["window_end_ms"] - longer["window_start_ms"], 3_600_000)
                self.assertEqual(longer["samples"], out["samples"])
                disk.assert_not_called()
            out2 = mon.series(minutes=0.5, max_points=100)
            self.assertTrue(all(s["t_ms"] >= base + 90_000 for s in out2["samples"]))

    def test_disk_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            with mon._lock:
                mon._samples.append({
                    "t_ms": int(time.time() * 1000), "cores": 10, "load1": 1.0,
                    "cpu_busy": 5.0, "top": [], "bottleneck": {"kind": "ok"},
                })
                mon._pending_flush.append(dict(mon._samples[-1]))
            mon._flush(force=True)
            path = mon._disk_path()   # 按天轮转 sysmon-YYYYMMDD.jsonl
            self.assertTrue(os.path.exists(path))
            # 新实例从磁盘回读历史。
            mon2 = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            self.assertIsNotNone(mon2.latest())

    def test_retention_sweep_deletes_files_older_than_limit(self):
        # 用户明确要求（2026-09-14）：常驻监测、但历史最多留 N 天，过期的日
        # 文件必须自动消失——按文件名日期判（mtime 被截尾续写刷新，不可信）。
        with tempfile.TemporaryDirectory() as tmp:
            day_names = {}
            for offset in (0, 1, 2, 3, 6):
                day = time.strftime("%Y%m%d", time.localtime(
                    time.time() - offset * 86400))
                day_names[offset] = f"sysmon-{day}.jsonl"
                with open(os.path.join(tmp, day_names[offset]), "w") as handle:
                    handle.write('{"t_ms":1,"load1":0}\n')
            # 默认保留 3 天：构造即清扫一次——6 天前文件应在此消失，3 天内全保。
            mon = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            self.assertFalse(os.path.exists(os.path.join(tmp, day_names[6])))
            for offset in (0, 1, 2, 3):
                self.assertTrue(os.path.exists(os.path.join(tmp, day_names[offset])))
            # 收紧到 2 天后再扫：3 天前文件消失，2 天内（含边界当日）保留。
            with mock.patch.object(sysmon, "_RETENTION_DAYS", 2):
                removed = mon._sweep_old_logs()
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(os.path.join(tmp, day_names[3])))
            for offset in (0, 1, 2):
                self.assertTrue(os.path.exists(os.path.join(tmp, day_names[offset])))
            kinds = [ev["kind"] for ev in mon.now_payload()["events"]]
            self.assertIn("retention_sweep", kinds)

    def test_series_backfills_from_daily_files_beyond_memory_window(self):
        # 内存窗只保 6h——老于内存窗的查询自动从按天落盘文件补读（3 天内的
        # 历史时刻 top 进程照样点开可查）。
        with tempfile.TemporaryDirectory() as tmp:
            mon = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            now_ms = int(time.time() * 1000)
            old_ms = now_ms - 25 * 3600 * 1000  # 25h 前（出内存窗，在保留期内）
            day = mon._day_of(old_ms)
            with open(mon._disk_path(day), "a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "t_ms": old_ms, "load1": 9.0, "cpu_busy": 99.0,
                    "obs": {"age_ms": 10.0, "last_capture_ms": 200.0},
                    "top": [{"pid_name": "record_finalize", "cpu": 88.0,
                             "rss_mb": 100.0, "cls": "finalize", "cmd": ""}],
                    "bottleneck": {"kind": "cpu_saturated", "issues": [],
                                   "dominant": None},
                }) + "\n")
            with mon._lock:
                mon._samples.append({
                    "t_ms": now_ms, "load1": 1.0, "cpu_busy": 10.0,
                    "obs": {"age_ms": 30.0, "last_capture_ms": 2.0},
                    "top": [], "bottleneck": {"kind": "ok"},
                })
            out = mon.series(minutes=26 * 60, max_points=0)
            ts = [s["t_ms"] for s in out["samples"]]
            self.assertEqual(len(ts), 2)
            self.assertEqual(ts[0], old_ms)     # 磁盘段在前
            self.assertEqual(ts[-1], now_ms)
            self.assertEqual(out["samples"][0]["top"][0]["cls"], "finalize")
            self.assertEqual(out["samples"][0]["obs_capture_ms"], 200.0)

    def test_flush_writes_into_daily_rotation_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            now_ms = int(time.time() * 1000)
            prev_ms = now_ms - 86400 * 1000
            with mon._lock:
                for t in (prev_ms, now_ms):
                    sample = {"t_ms": t, "load1": 1.0, "top": []}
                    mon._samples.append(sample)
                    mon._pending_flush.append(dict(sample))
            mon._flush(force=True)
            self.assertTrue(os.path.exists(mon._disk_path(mon._day_of(prev_ms))))
            self.assertTrue(os.path.exists(mon._disk_path(mon._day_of(now_ms))))

    def test_finalize_edge_from_process_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames = iter([
                {},
                {7: {"name": "python", "cmd": "python record_finalize.py a b",
                     "ticks": 10, "rss_kb": 100, "cls": "finalize", "cpu": 50.0}},
                {},
            ])
            mon = sysmon.SystemMonitor(probe=lambda: {}, storage_dir=tmp)
            processes = "_macos_processes" if sys.platform == "darwin" else "_iter_procs"
            with mock.patch.object(sysmon, processes, side_effect=lambda: next(frames, {})):
                mon._sample_once()
                mon._sample_once()
                mon._sample_once()
            kinds = [ev["kind"] for ev in mon.now_payload()["events"]]
            self.assertIn("finalize_start", kinds)
            self.assertIn("finalize_end", kinds)


class IncidentSignalTests(unittest.TestCase):
    """2026-09-15 生产站点 事故信号：内存/swap/收尾风暴/磁盘。

    事故当天 swap 100%、MemAvailable 218MB、PSI mem full 72.9%、收尾 worker 19、
    根分区 86% 已用。这些就是面板要「一眼认出事故」的判据。"""

    def _sample(self, **kw):
        base = {"cores": 12, "cpu_busy": 30.0, "load1": 6.0, "top": [],
                "obs": {"age_ms": 60.0, "last_capture_ms": 5.0,
                        "max_age_ms": 750}, "psi": {}}
        base.update(kw)
        return base

    def test_swap_full_is_mem_pressure(self):
        verdict = sysmon.bottleneck_of(self._sample(
            mem_available_mb=218.0, swap_used_pct=100.0, commit_pct=273.0))
        self.assertEqual(verdict["kind"], "mem_pressure")
        joined = " ".join(verdict["issues"])
        self.assertIn("swap", joined)
        self.assertIn("commit", joined)

    def test_psi_mem_full_is_mem_pressure(self):
        verdict = sysmon.bottleneck_of(self._sample(
            mem_available_mb=800.0, psi={"mem_full10": 72.9}))
        self.assertEqual(verdict["kind"], "mem_pressure")
        self.assertTrue(any("PSI mem" in s for s in verdict["issues"]))

    def test_finalize_storm_when_otherwise_quiet(self):
        verdict = sysmon.bottleneck_of(self._sample(
            mem_available_mb=8000.0,
            finalize={"count": 19, "rss_mb": 27000.0, "orphans": 5}))
        self.assertEqual(verdict["kind"], "finalize_storm")
        joined = " ".join(verdict["issues"])
        self.assertIn("19", joined)
        self.assertIn("孤儿", joined)

    def test_disk_low_signal(self):
        verdict = sysmon.bottleneck_of(self._sample(
            mem_available_mb=8000.0, disk_free_pct=5.0))
        self.assertEqual(verdict["kind"], "disk_low")

    def test_meminfo_extended_parses_swap_and_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "meminfo")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("MemAvailable:     218632 kB\n"
                             "SwapTotal:       4194300 kB\n"
                             "SwapFree:             28 kB\n"
                             "Committed_AS:   53957292 kB\n"
                             "CommitLimit:    19763200 kB\n"
                             "Dirty:              756 kB\n")
            out = sysmon._read_meminfo_extended(path)
        self.assertEqual(out["mem_available_mb"], round(218632 / 1024, 1))
        self.assertEqual(out["swap_used_pct"], 100.0)
        self.assertGreater(out["commit_pct"], 200.0)

    def test_disk_free_pct_is_bounded(self):
        value = sysmon._disk_free_pct("/")
        self.assertIsNotNone(value)
        self.assertGreaterEqual(value, 0.0)
        self.assertLessEqual(value, 100.0)


if __name__ == "__main__":
    unittest.main()


def test_platform_ranking_includes_own_descendants_but_excludes_siblings_and_host():
    fields = dict(name="Python", cmd="worker", rss_kb=1024, cls="other")
    processes = {
        11: dict(fields, ppid=1, cpu=5),
        12: dict(fields, ppid=11, cpu=1),
        13: dict(fields, ppid=12, cpu=0),
        14: dict(fields, ppid=1, cpu=200),
        15: dict(fields, ppid=14, cpu=300),
    }
    rows = sysmon._platform_process_rows(processes, 11, 5)
    assert [row["pid_name"] for row in rows] == ["Cerebellum", "Python · 12", "Python · 13"]


def test_workload_cpu_counts_scoped_work_and_owned_children_over_real_intervals():
    monitor = sysmon.SystemMonitor(storage_dir="")
    root = os.getpid()
    control_pid, helper_pid, unrelated_pid = root + 1, root + 2, root + 3
    processes = {
        root: {"cpu_ns": 220_000_000},
        control_pid: {"ppid": root, "cpu_ns": 100_000_000, "worker_role": "control"},
        helper_pid: {"ppid": control_pid, "cpu_ns": 30_000_000},
        unrelated_pid: {"ppid": None, "cpu_ns": 900_000_000, "worker_role": "control"},
    }
    owned = sysmon._platform_owned(processes, root)

    def sample(at, period, recording, observation):
        return monitor._sample_workloads(processes, owned, period, at, {
            "scoped_cpu_ns": {"recording": recording, "observation": observation},
        })

    assert sample(0, None, 0, 0) is None
    first = sample(1, 1, 80_000_000, 20_000_000)
    assert first["recording"] == 8
    assert first["control"] == 13
    assert first["observation"] == 2
    assert first["other"] == 12

    # A slower sample contributes its real elapsed time, and expired samples
    # do not influence the latest breakdown.
    second = sample(4, 3, 80_000_000, 80_000_000)
    assert second["recording"] == 2
    assert second["observation"] == 2
    assert sample(9, 5, 80_000_000, 80_000_000)["recording"] == 0
    assert monitor._sample_workloads(processes, owned, 1, 10, {}) is None
    assert sample(11, 1, 80_000_000, 80_000_000) is None


def test_nested_cpu_scopes_charge_each_segment_once():
    import cpu_accounting

    with mock.patch.object(cpu_accounting, "_totals", {}), mock.patch.object(
        cpu_accounting, "thread_time_ns", side_effect=[0, 5, 19, 23],
    ):
        with cpu_accounting.cpu_scope("recording"):
            with cpu_accounting.cpu_scope("recording"):
                with cpu_accounting.cpu_scope("observation"):
                    pass

        assert cpu_accounting.snapshot() == {"recording": 9, "observation": 14}
