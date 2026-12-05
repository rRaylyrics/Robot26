#!/usr/bin/env python3
"""宿主看门狗单测：解析、阈值判定、失联区间、落盘与保留。

看门狗是整机假死时唯一活着的取证设施，本文件钉住它的两条纪律：
1. 任何一次读失败都只丢字段、绝不中断采样、绝不上抛；
2. 字段名是事故复盘的对账坐标（mem/psi/finalize/top_*），改名等于把证据拆散。

2026-09-16 起新增的行为面（阈值边界抖动把磁盘刷爆、计划重启谎报失联的教训）：
3. 事故落盘由 IncidentGate 限速：进场一份、持续每 recap_s 一份、reset_s 健康
   后重新进场；
4. 容量切段保留全部段落（不再覆盖上一段）；incident/ 与采样同享保留期；
5. SIGTERM 落 clean-stop 标记，计划内停机不再产生 freeze 记录。
运行：python3 xr-cerebellum/cerebellum/plugins/host_watchdog/host/test_watchdog.py（或 pytest 同目录）
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("xr_harness_watchdog",
                                              HERE / "xr-harness-watchdog.py")
wd = importlib.util.module_from_spec(spec)
sys.modules["xr_harness_watchdog"] = wd
spec.loader.exec_module(wd)

_RUN_KW = {"signal_handlers": False, "log": lambda *a: None}


class ParseTest(unittest.TestCase):
    def test_pressure_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "mem")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("some avg10=14.87 avg60=22.31 avg300=25.25 total=9\n"
                             "full avg10=72.90 avg60=0.00 avg300=0.00 total=0\n")
            parsed = wd.read_pressure(path)
        self.assertEqual(parsed["some_avg10"], 14.87)
        self.assertEqual(parsed["full_avg10"], 72.9)

    def test_missing_pressure_is_empty(self):
        self.assertEqual(wd.read_pressure("/proc/pressure/nope"), {})

    def test_meminfo_subset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "meminfo")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("MemTotal:       15856104 kB\n"
                             "MemAvailable:     218632 kB\n"
                             "SwapTotal:       4194300 kB\n"
                             "SwapFree:             28 kB\n"
                             "Unrelated:           999 kB\n")
            mem = wd.read_meminfo(path)
        self.assertEqual(mem["MemTotal"], 15856104)
        self.assertEqual(mem["MemAvailable"], 218632)
        self.assertEqual(mem["SwapFree"], 28)
        self.assertNotIn("Unrelated", mem)


class SamplingTest(unittest.TestCase):
    def test_sample_shape_and_serialisable(self):
        sample, current = wd.build_sample(None, 1.0, seed=0)
        for key in ("wall_ms", "iso", "seq", "load1", "mem", "psi", "disk",
                    "finalize", "top_cpu", "top_rss", "cores"):
            self.assertIn(key, sample)
        self.assertIn("MemAvailable_mb", sample["mem"])
        self.assertIn("swap_used_pct", sample["mem"])
        self.assertIsInstance(sample["finalize"]["count"], int)
        json.dumps(sample)  # 必须可序列化
        self.assertIn(os.getpid(), current)

    def test_garbage_pressure_files_do_not_raise(self):
        self.assertEqual(wd.read_pressure("/proc/does-not-exist"), {})
        self.assertEqual(wd.read_thermal("/sys/does-not-exist"), [])
        self.assertIsNone(wd.read_disk("/definitely/not/here"))

    def test_dmesg_tail_never_blocks(self):
        # 回归：曾经用 open("/dev/kmsg")+deque 读，root 下永久阻塞——采样线程
        # 命中一次事故阈值就再也不出下一拍（装完只写 1 行）。
        import time as _time
        started = _time.monotonic()
        rows = wd.dmesg_tail(5)
        self.assertLess(_time.monotonic() - started, 12.0)
        self.assertIsInstance(rows, list)

    def test_top_by_cpu_skips_first_sight(self):
        prev = {1: {"ticks": 0.0, "pid": 1}}
        cur = {1: {"ticks": 50.0, "pid": 1, "ppid": 0, "comm": "x", "cmd": "",
                   "state": "R", "rss_kb": 1},
               99: {"ticks": 500.0, "pid": 99, "ppid": 0, "comm": "y", "cmd": "",
                    "state": "R", "rss_kb": 1}}
        rows = wd.top_by_cpu(prev, cur, 1.0)
        self.assertEqual([r["pid"] for r in rows], [1])

    def test_finalize_section_counts_orphans(self):
        procs = {
            10: {"pid": 10, "ppid": 1, "cmd": "python record_finalize.py a b",
                 "rss_kb": 1024 * 100, "comm": "python", "state": "D"},
            11: {"pid": 11, "ppid": 5, "cmd": "python record_finalize.py a b",
                 "rss_kb": 1024 * 200, "comm": "python", "state": "S"},
        }
        section = wd.finalize_section(procs)
        self.assertEqual(section["count"], 2)
        self.assertEqual(section["orphans"], 1)
        self.assertAlmostEqual(section["rss_mb"], 300.0, places=1)


class ThresholdTest(unittest.TestCase):
    def _sample(self, **overrides):
        sample = {"cores": 12, "load1": 1.0,
                  "mem": {"MemAvailable_mb": 8000.0, "swap_used_pct": 0.0},
                  "psi": {"mem_full10": 0.0}, "finalize": {"count": 0},
                  "disk": {"/": {"free_pct": 80.0}}}
        sample.update(overrides)
        return sample

    def test_healthy_sample_has_no_hits(self):
        self.assertEqual(wd.pressure_hits(self._sample()), [])

    def test_each_signal_fires(self):
        self.assertTrue(any("MemAvailable" in h for h in wd.pressure_hits(
            self._sample(mem={"MemAvailable_mb": 218.0,
                              "swap_used_pct": 0.0}))))
        self.assertTrue(any("swap" in h for h in wd.pressure_hits(
            self._sample(mem={"MemAvailable_mb": 8000.0,
                              "swap_used_pct": 100.0}))))
        self.assertTrue(any("PSI mem" in h for h in wd.pressure_hits(
            self._sample(psi={"mem_full10": 72.9}))))
        self.assertTrue(any("load1" in h for h in wd.pressure_hits(
            self._sample(load1=600.0))))
        self.assertTrue(any("finalize" in h for h in wd.pressure_hits(
            self._sample(finalize={"count": 19}))))
        self.assertTrue(any("disk" in h for h in wd.pressure_hits(
            self._sample(disk={"/": {"free_pct": 5.0}}))))


class IncidentGateTest(unittest.TestCase):
    def test_entry_then_recap_cadence(self):
        gate = wd.IncidentGate(recap_s=300.0, reset_s=30.0)
        self.assertTrue(gate.should_write(True, 100.0))    # 进场即录
        self.assertFalse(gate.should_write(True, 101.0))   # 持续中不重复
        self.assertTrue(gate.should_write(True, 401.0))    # 到点补录一份

    def test_boundary_flap_does_not_storm(self):
        # 阈值边界每秒翻转一次、抖 10 分钟：旧实现会写 ~300 份事故包。
        gate = wd.IncidentGate(recap_s=300.0, reset_s=30.0)
        writes = sum(1 for i in range(600)
                     if gate.should_write(i % 2 == 0, float(i)))
        self.assertEqual(writes, 2)  # 只有进场 + 一次补录

    def test_healthy_gap_rearms_entry(self):
        gate = wd.IncidentGate(recap_s=300.0, reset_s=30.0)
        self.assertTrue(gate.should_write(True, 0.0))
        for i in range(1, 40):
            gate.should_write(False, float(i))
        self.assertTrue(gate.should_write(True, 100.0))  # 新事故重新进场即录


class FreezeDetectionTest(unittest.TestCase):
    def test_gap_across_boot_is_a_freeze(self):
        now = 1_800_000_000_000
        boot = now - 60_000            # 60s 前开机
        last = {"wall_ms": boot - 1555_000, "iso": "2026-09-15T15:11:18"}
        freeze = wd.detect_freeze(last, boot, now)
        self.assertIsNotNone(freeze)
        self.assertAlmostEqual(freeze["gap_s"], 1555.0, places=0)

    def test_heartbeat_after_boot_is_only_a_restart(self):
        now = 1_800_000_000_000
        boot = now - 600_000
        last = {"wall_ms": now - 10_000, "iso": "x"}
        self.assertIsNone(wd.detect_freeze(last, boot, now))

    def test_missing_last_sample_is_not_a_freeze(self):
        self.assertIsNone(wd.detect_freeze(None, 1, 2))

    def test_clean_stop_marker_suppresses_freeze(self):
        now = 1_800_000_000_000
        boot = now - 600_000                          # 10 分钟前开机
        last = {"wall_ms": boot - 3_600_000, "iso": "a"}  # 心跳停在开机前 1 小时
        # 但心跳停下那一刻进程被礼貌 SIGTERM（计划关机/停服务）→ 不是失联
        self.assertIsNone(wd.detect_freeze(
            last, boot, now, clean_stop_ms=last["wall_ms"] + 900))

    def test_clean_stop_marker_roundtrip_is_single_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd.write_clean_stop(tmp)
            value = wd.read_clean_stop(tmp)
            self.assertIsInstance(value, float)
            # 读完即删：只对紧接着的一次开机生效
            self.assertFalse(os.path.exists(
                os.path.join(tmp, ".clean-stop.json")))
            self.assertIsNone(wd.read_clean_stop(tmp))


class RotationTest(unittest.TestCase):
    def _write(self, path: str, body: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)

    def test_rotation_keeps_all_prior_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "watchdog-20260916.jsonl")
            self._write(path, "x" * 2048)
            wd.rotate_if_needed(path, 1024)
            self._write(path, "y" * 2048)
            wd.rotate_if_needed(path, 1024)
            segs = [n for n in os.listdir(tmp)
                    if n != "watchdog-20260916.jsonl"]
            self.assertEqual(len(segs), 2)
            bodies = set()
            for name in segs:
                with open(os.path.join(tmp, name), encoding="utf-8") as h:
                    bodies.add(h.read())
            # 第一段证据没有被第二段销毁（旧实现只有固定的 .1 代，会互相覆盖）
            self.assertEqual(bodies, {"x" * 2048, "y" * 2048})

    def test_rotation_under_cap_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "watchdog-20260916.jsonl")
            self._write(path, "small")
            wd.rotate_if_needed(path, 1024)
            self.assertEqual(os.listdir(tmp), ["watchdog-20260916.jsonl"])


class SweepTest(unittest.TestCase):
    def test_sweep_old_removes_expired_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "watchdog-20000101.jsonl")
            with open(old, "w", encoding="utf-8") as handle:
                handle.write("{}\n")
            os.utime(old, (time.time() - 30 * 86400,) * 2)
            fresh = os.path.join(tmp, "watchdog-20990101.jsonl")
            with open(fresh, "w", encoding="utf-8") as handle:
                handle.write("{}\n")
            removed = wd.sweep_old(tmp, retention_days=7)
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(fresh))

    def test_sweep_all_covers_incident_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "watchdog")
            incident = os.path.join(tmp, "incident")
            os.makedirs(root)
            os.makedirs(incident)
            aged = time.time() - 30 * 86400
            old_pack = os.path.join(incident, "incident-20200101T000000.json")
            old_log = os.path.join(root, "watchdog-20000101.jsonl")
            fresh_pack = os.path.join(incident, "freeze-20990101T000000.json")
            for path in (old_pack, old_log, fresh_pack):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("{}\n")
            os.utime(old_pack, (aged,) * 2)
            os.utime(old_log, (aged,) * 2)
            removed = wd.sweep_all(root, incident, 7)
            self.assertEqual(removed, 2)
            self.assertFalse(os.path.exists(old_pack))
            self.assertFalse(os.path.exists(old_log))
            self.assertTrue(os.path.exists(fresh_pack))


class PersistenceTest(unittest.TestCase):
    def test_run_writes_jsonl_and_detects_nothing_bad(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "watchdog")
            incident = os.path.join(tmp, "incident")
            rc = wd.run(root, incident, 0.02, 7.0, 1024 * 1024,
                        max_samples=2, **_RUN_KW)
            self.assertEqual(rc, 0)
            day = time.strftime("%Y%m%d")
            with open(os.path.join(root, f"watchdog-{day}.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            self.assertGreaterEqual(len(rows), 2)
            self.assertEqual(rows[-1]["seq"], 1)

    def test_run_periodic_sweep_catches_runtime_arrivals(self):
        """sweep 不只跑在开机：循环间隔到了必须把运行期冒出来的过期文件收走。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "watchdog")
            incident = os.path.join(tmp, "incident")
            os.makedirs(root)
            arrivals = os.path.join(root, "watchdog-20000101.jsonl")
            real_sweep = wd.sweep_all
            calls = {"n": 0}

            def planting_sweep(r, i, days):
                calls["n"] += 1
                if calls["n"] == 2:
                    # 开机那次 sweep 之后才出现的过期文件，只能靠循环内
                    # 周期 sweep 收走；种下的当次就应收掉。
                    with open(arrivals, "w", encoding="utf-8") as handle:
                        handle.write("{}\n")
                    os.utime(arrivals, (time.time() - 30 * 86400,) * 2)
                return real_sweep(r, i, days)

            with mock.patch.object(wd, "sweep_all", side_effect=planting_sweep):
                rc = wd.run(root, incident, 0.02, 7.0, 1024 * 1024,
                            max_samples=6, sweep_interval_s=0.05, **_RUN_KW)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(calls["n"], 2)  # 循环内确实又跑了 sweep
            self.assertFalse(os.path.exists(arrivals))

    def test_read_last_sample_reads_the_newest_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "watchdog-20260915.jsonl"), "w",
                      encoding="utf-8") as handle:
                handle.write('{"wall_ms": 1, "iso": "a"}\n')
                handle.write('{"wall_ms": 2, "iso": "b"}\n')
            last = wd.read_last_sample(tmp)
        self.assertEqual(last["wall_ms"], 2)

    def test_file_vanishing_between_listdir_and_stat_is_skipped(self):
        """清理作业恰好在开窗期删文件：跳过，绝不上抛（不再 FileNotFoundError）。"""
        with tempfile.TemporaryDirectory() as tmp:
            good = os.path.join(tmp, "watchdog-20260915.jsonl")
            with open(good, "w", encoding="utf-8") as handle:
                handle.write('{"wall_ms": 7, "iso": "g"}\n')
            ghost = os.path.join(tmp, "watchdog-20260916.jsonl")
            with open(ghost, "w", encoding="utf-8") as handle:
                handle.write('{"wall_ms": 9, "iso": "x"}\n')
            real_getmtime = os.path.getmtime

            def racy(path):
                if path == ghost:
                    raise FileNotFoundError(ghost)
                return real_getmtime(path)

            with mock.patch.object(os.path, "getmtime", side_effect=racy):
                last = wd.read_last_sample(tmp)
        self.assertEqual(last["wall_ms"], 7)


if __name__ == "__main__":
    unittest.main()
