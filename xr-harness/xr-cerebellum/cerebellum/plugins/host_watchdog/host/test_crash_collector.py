#!/usr/bin/env python3
"""崩溃取证单测：apport 头部解析 + 采集去重语义。

2026-09-15 现场那个 Chrome .crash 有 66MB（头部几百字节 + base64 core）。本文件
钉住「只读头部、绝不把 core 读进来」以及关键字段名（Signal/SignalName/VmRSS）。

去重语义（2026-09-16 起，此前 timer 每分钟把整个内核 ring 重放一遍、同路径
二次崩溃被文件名去重漏掉）：
  * 内核事件按行哈希去重，第二轮 collect 写 0 条；
  * 采集器自己 unit 的 "Finished ..." kmsg 行不算证据（自匹配死循环）；
  * crash 文件按 size:mtime_ns 指纹判重——同路径新崩溃必须重新落账。
运行：python3 xr-cerebellum/cerebellum/plugins/host_watchdog/host/test_crash_collector.py（或 pytest 同目录）
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "xr_crash_collector", HERE / "xr-crash-collector.py")
cc = importlib.util.module_from_spec(spec)
sys.modules["xr_crash_collector"] = cc
spec.loader.exec_module(cc)

SAMPLE = """ProblemType: Crash
Architecture: amd64
CrashCounter: 1
Date: Tue Sep 15 15:11:23 2026
ExecutablePath: /opt/google/chrome/chrome
ProcCmdline: /opt/google/chrome/chrome
ProcStatus:
 Name:\tchrome
 VmRSS:\t1442436 kB
Signal: 5
SignalName: SIGTRAP
CoreDump: base64
H4sIAAAAAAAAA+3BMQEAAADCoPVPbQ0PoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
"""

NO_KERNEL = mock.patch.object(cc, "read_kernel_events", return_value=[])


class CrashMetadataTest(unittest.TestCase):
    def test_extracts_the_fields_we_need(self):
        meta = cc.parse_crash_metadata(SAMPLE)
        self.assertEqual(meta["Signal"], "5")
        self.assertEqual(meta["SignalName"], "SIGTRAP")
        self.assertEqual(meta["ExecutablePath"], "/opt/google/chrome/chrome")
        self.assertEqual(meta["VmRSS_kB"], "1442436")
        self.assertNotIn("CoreDump", meta)

    def test_vmrss_line_cut_at_read_boundary_is_safe(self):
        # 读窗可能正好把行切剩裸 "VmRSS:"——不许 IndexError 炸掉整轮采集。
        meta = cc.parse_crash_metadata("ProblemType: Crash\nProcStatus:\n VmRSS:")
        self.assertNotIn("VmRSS_kB", meta)

    def test_reader_never_pulls_the_whole_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "chrome.crash")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(SAMPLE)
                handle.write("A" * 500_000)  # 模拟 core 附着体
            meta = cc.read_crash_header(path, max_bytes=4096)
        self.assertEqual(meta["SignalName"], "SIGTRAP")
        self.assertIn("size_mb", meta)

    def test_missing_file_reads_as_empty(self):
        # whoopsie 在 glob 与 stat 之间收走文件：返回空、不抛异常。
        self.assertEqual(cc.read_crash_header("/nonexistent-dir/x.crash"), {})


class KernelEventFilterTest(unittest.TestCase):
    def test_self_unit_lifecycle_lines_are_not_evidence(self):
        lines = [
            "[Wed Sep 16 09:30:00 2026] systemd[1]: Finished XR Harness crash "
            "kernel forensics collector.",
            "[Wed Sep 16 09:30:00 2026] systemd[1]: xr-crash-collector.service:"
            " Deactivated successfully.",
            "[Wed Sep 16 09:29:00 2026] Out of memory: Killed process 1897 "
            "(chrome) total-vm:1234kB",
        ]
        events = cc.match_kernel_lines(lines)
        self.assertEqual(len(events), 1)
        self.assertIn("Killed process", events[0]["line"])


class CollectDedupTest(unittest.TestCase):
    def _write_crash(self, path: str, counter: int = 1) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(SAMPLE.replace("CrashCounter: 1",
                                        f"CrashCounter: {counter}"))

    def test_collect_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "crash")
            crash = os.path.join(tmp, "x.crash")
            self._write_crash(crash)
            kernel = [{"kind": "kernel", "line": "[t] fake oom test line"}]
            with mock.patch.object(cc, "read_kernel_events",
                                   return_value=list(kernel)):
                first = cc.collect(out, now=1.0, crash_glob=crash)
                second = cc.collect(out, now=2.0, crash_glob=crash)
        self.assertEqual(first["events_written"], 2)  # 1 apport + 1 kernel
        self.assertEqual(second["events_written"], 0)  # 全部去重

    def test_same_path_new_crash_is_recollected(self):
        """apport 复用同一路径反复崩溃（CrashCounter 递增）：每次都要算新事件。"""
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "crash")
            crash = os.path.join(tmp, "x.crash")
            with NO_KERNEL:
                self._write_crash(crash, counter=1)
                os.utime(crash, ns=(1_100_000_000_000_000_000,
                                    1_100_000_000_000_000_000))
                first = cc.collect(out, now=1.0, crash_glob=crash)
                # 同一程序再崩溃：同路径、同长度内容，仅落盘时间不同
                self._write_crash(crash, counter=2)
                os.utime(crash, ns=(1_200_000_000_000_000_000,
                                    1_200_000_000_000_000_000))
                second = cc.collect(out, now=2.0, crash_glob=crash)
        self.assertEqual(first["events_written"], 1)
        self.assertEqual(second["events_written"], 1)

    def test_legacy_cursor_list_is_adopted_without_replaying(self):
        """旧版游标是纯文件名列表：在盘文件收编为当前指纹，不重复落账。"""
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "crash")
            crash = os.path.join(tmp, "x.crash")
            self._write_crash(crash)
            os.makedirs(out)
            with open(os.path.join(out, "_cursor.json"), "w",
                      encoding="utf-8") as handle:
                json.dump({"crash_files": ["x.crash"]}, handle)
            with NO_KERNEL:
                result = cc.collect(out, now=1.0, crash_glob=crash)
        self.assertEqual(result["events_written"], 0)

    def test_failed_kernel_write_does_not_advance_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "crash")
            kernel = [{"kind": "kernel", "line": "[t] fake hung task line"}]
            events_path = os.path.join(out, "crash-events.jsonl")
            real_append = cc._append_events

            def failing_append(path, events):
                if path == events_path and events and \
                        events[0].get("kind") == "kernel":
                    return False
                return real_append(path, events)

            empty_glob = os.path.join(tmp, "no-crashes-*.crash")
            with mock.patch.object(cc, "read_kernel_events",
                                   return_value=list(kernel)), \
                    mock.patch.object(cc, "_append_events",
                                      side_effect=failing_append):
                first = cc.collect(out, now=1.0, crash_glob=empty_glob)
                second = cc.collect(out, now=2.0, crash_glob=empty_glob)
            self.assertEqual(first["events_written"], 0)
            self.assertEqual(second["events_written"], 0)
            # 游标文件里不该把没落账成功的哈希吞掉
            with open(os.path.join(out, "_cursor.json"), encoding="utf-8") as h:
                self.assertNotIn("kernel_hashes", json.load(h))


if __name__ == "__main__":
    unittest.main()
