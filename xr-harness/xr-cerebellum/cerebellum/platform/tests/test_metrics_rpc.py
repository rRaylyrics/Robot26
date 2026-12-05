"""metrics_rpc（平台→motion RPC 客户端侧打点）与 sysmon motion 段集成。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metrics_rpc  # noqa: E402
import sysmon  # noqa: E402


class ClientMetricsTests(unittest.TestCase):
    def test_record_and_snapshot(self):
        reg = metrics_rpc.ClientRpcMetrics()
        reg.record("GetObs", 3.0, ok=True)
        reg.record("GetObs", 9.0, ok=False)
        snap = reg.snapshot()
        row = snap["GetObs"]
        self.assertEqual(row["count"], 2)
        self.assertEqual(row["errors"], 1)
        self.assertEqual(row["max_ms"], 9.0)
        self.assertEqual(row["avg_ms"], 6.0)

    def test_stats_stub_transparent_and_timed(self):
        class FakeInner:
            def GetState(self, req, timeout=None):
                return "state"

            not_a_callable = 42

            def StreamState(self, req, timeout=None):
                yield "s1"
                yield "s2"

        reg = metrics_rpc.ClientRpcMetrics()
        stub = metrics_rpc.StatsStub(FakeInner(), reg)
        self.assertEqual(stub.GetState("req", timeout=1.0), "state")
        self.assertEqual(stub.not_a_callable, 42)      # 非方法属性透传
        self.assertEqual(list(stub.StreamState("req")), ["s1", "s2"])  # 流消费打点
        snap = reg.snapshot()
        self.assertEqual(snap["GetState"]["count"], 1)
        self.assertEqual(snap["StreamState"]["count"], 1)

    def test_stats_stub_records_error(self):
        class Boom:
            def Teleoperation(self, req, timeout=None):
                raise RuntimeError("down")

        reg = metrics_rpc.ClientRpcMetrics()
        stub = metrics_rpc.StatsStub(Boom(), reg)
        with self.assertRaises(RuntimeError):
            stub.Teleoperation("req", timeout=1.0)
        self.assertEqual(reg.snapshot()["Teleoperation"]["errors"], 1)


class MotionSectionTests(unittest.TestCase):
    def _write_json(self, path, data):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def test_motion_stats_read_and_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "motion-stats.json")
            self.assertIsNone(sysmon._read_motion_stats(path))
            self._write_json(path, {
                "updated_ms": int(time.time() * 1000),
                "rpc": {"GetObs": {"count": 5, "errors": 0,
                                   "rate_per_min": 30.0, "avg_ms": 2.0,
                                   "p99_ms": 3.0, "max_ms": 3.0}},
                "links": {"pose_publisher": {"publish_hz": 160.0}},
                "link_age_s": {"pose_publisher": 0.5}})
            data = sysmon._read_motion_stats(path)
            self.assertFalse(data["stale"])
            self.assertIn("GetObs", data["rpc"])
            # 5s 以上的旧文件 → stale（motion 进程可能死了）。
            self._write_json(path, {
                "updated_ms": int((time.time() - 60) * 1000)})
            self.assertTrue(sysmon._read_motion_stats(path)["stale"])

    def test_top_rpc_rows_sorted_and_capped(self):
        rpc = {f"m{i}": {"count": i, "errors": 0,
                         "rate_per_min": float(i), "avg_ms": 1.0,
                         "p99_ms": 1.0, "max_ms": 1.0}
               for i in range(10)}
        rows = sysmon._top_rpc_rows(rpc, limit=3)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["method"], "m9")
        self.assertNotIn("count", rows[0])  # 裁剪：总账不进落盘样本

    def test_sample_section_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "motion-stats.json")
            self._write_json(path, {
                "updated_ms": int(time.time() * 1000),
                "rpc": {"GetState": {"count": 1, "errors": 0,
                                     "rate_per_min": 6.0, "avg_ms": 1.0,
                                     "p99_ms": 1.0, "max_ms": 1.0}},
                "links": {"state_reader": {"pose_hz": 400.0}},
                "link_age_s": {"state_reader": 0.2}})
            with mock.patch.object(sysmon, "_MOTION_STATS_PATH", path):
                section = sysmon._motion_section()
            self.assertEqual(section["links"]["state_reader"]["pose_hz"], 400.0)
            self.assertEqual(section["rpc_top"][0]["method"], "GetState")


if __name__ == "__main__":
    unittest.main()
