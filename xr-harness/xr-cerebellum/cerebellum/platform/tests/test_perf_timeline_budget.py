#!/usr/bin/env python3
"""请求计时账的体积上限与探针过滤（2026-09-11 磁盘盘点）。

http-timing.jsonl 是「无 run 归属」请求的落点，控制台的 healthz 轮询 +
human-dialog 长轮询每秒几十次，实测 5 天涨到 4.4 GB / 1310 万行且没有上限；
其中约 1/3 是纯存活探针（延迟恒为亚毫秒）。本文件钉死：探针不记账、其余照记、
run 内 trace 不受过滤影响、到顶轮转且只留 _KEEP 份。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import perf_timeline  # noqa: E402


class PerfTimelineBudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name, value in (("_MAX_BYTES", 64 * 1024 * 1024), ("_KEEP", 3),
                            ("_SKIP_PATHS", {"/cerebellum/healthz", "/healthz"})):
            patcher = mock.patch.object(perf_timeline, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        root_patcher = mock.patch.object(perf_timeline, "_root",
                                         lambda: self.root)
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

    def _http_log(self) -> Path:
        return self.root / "http-timing.jsonl"

    def _lines(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_healthz_probe_is_not_recorded(self):
        sample = perf_timeline.record("http.response", path="/cerebellum/healthz",
                                      status=200)
        self.assertIsNone(sample)
        self.assertFalse(self._http_log().exists())

    def test_other_paths_are_still_recorded(self):
        perf_timeline.record("http.response", path="/cerebellum/state", status=200)
        lines = self._lines(self._http_log())
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["path"], "/cerebellum/state")

    def test_run_scoped_traces_ignore_the_probe_filter(self):
        perf_timeline.record("run.launch.enter", run_id="run-keep",
                             path="/cerebellum/healthz")
        run_log = self.root / "run-keep" / "timing.jsonl"
        self.assertEqual(len(self._lines(run_log)), 1)

    def test_empty_skip_list_records_everything(self):
        with mock.patch.object(perf_timeline, "_SKIP_PATHS", set()):
            perf_timeline.record("http.response", path="/cerebellum/healthz")
        self.assertEqual(len(self._lines(self._http_log())), 1)

    def test_rotation_keeps_only_the_configured_generations(self):
        with mock.patch.object(perf_timeline, "_MAX_BYTES", 512):
            for index in range(120):
                perf_timeline.record("http.response", path="/cerebellum/state",
                                     seq=index)
        names = sorted(p.name for p in self.root.iterdir())
        self.assertIn("http-timing.jsonl", names)
        self.assertIn("http-timing.jsonl.1", names)
        self.assertIn("http-timing.jsonl.3", names)
        self.assertNotIn("http-timing.jsonl.4", names)
        # 最新的样本在活动文件里（轮转只搬旧的）。
        self.assertEqual(self._lines(self._http_log())[-1]["seq"], 119)

    def test_rotation_disabled_keeps_one_growing_file(self):
        with mock.patch.object(perf_timeline, "_MAX_BYTES", 0):
            for index in range(60):
                perf_timeline.record("http.response", path="/cerebellum/state",
                                     seq=index)
        names = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(names, ["http-timing.jsonl"])
        self.assertEqual(len(self._lines(self._http_log())), 60)

    def test_disabled_recorder_writes_nothing(self):
        with mock.patch.dict(os.environ, {"XR_TIMING": "0"}):
            self.assertIsNone(
                perf_timeline.record("http.response", path="/cerebellum/state"))
        self.assertFalse(self._http_log().exists())


if __name__ == "__main__":
    unittest.main()
