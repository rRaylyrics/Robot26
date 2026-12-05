"""motion/metrics.py 收集器与 server 链路聚合回归。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metrics  # noqa: E402


class RegistryTests(unittest.TestCase):
    def test_rpc_snapshot_shape_and_rates(self):
        reg = metrics.MetricsRegistry()
        for i in range(10):
            reg.record_rpc("GetState", 1.0 + i, ok=True)
        reg.record_rpc("GetState", 50.0, ok=False)
        reg.record_rpc("Health", 0.2, ok=True)
        snap = reg.snapshot()
        row = snap["rpc"]["GetState"]
        self.assertEqual(row["count"], 11)
        self.assertEqual(row["errors"], 1)
        self.assertEqual(row["max_ms"], 50.0)
        self.assertIsNotNone(row["p99_ms"])
        self.assertEqual(snap["rpc"]["Health"]["count"], 1)
        self.assertEqual(snap["schema"], 1)

    def test_windowed_rate_expires_old_calls(self):
        reg = metrics.MetricsRegistry()
        with mock.patch.object(metrics, "_RATE_WINDOW_S", 0.05):
            reg.record_rpc("GetObs", 1.0, ok=True)
            snap = reg.snapshot()
            self.assertGreater(snap["rpc"]["GetObs"]["rate_per_min"], 0)
            time.sleep(0.08)
            snap2 = reg.snapshot()
            self.assertEqual(snap2["rpc"]["GetObs"]["rate_per_min"], 0.0)
            # 总账不过期
            self.assertEqual(snap2["rpc"]["GetObs"]["count"], 1)

    def test_links_and_stale(self):
        reg = metrics.MetricsRegistry()
        reg.set_link("pose_publisher", {"publish_hz": 160.0})
        snap = reg.snapshot()
        self.assertEqual(snap["links"]["pose_publisher"]["publish_hz"], 160.0)
        self.assertLess(snap["link_age_s"]["pose_publisher"], 1.0)
        self.assertIsNone(reg.link_stale_s("never_seen"))

    def test_dump_thread_writes_atomic_json(self):
        reg = metrics.MetricsRegistry()
        reg.record_rpc("GetState", 2.0, ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "motion-stats.json")
            stop = metrics.start_dump_thread(reg, path=path, interval_s=0.05)
            time.sleep(0.2)
            stop.set()
            self.assertTrue(os.path.exists(path))
            data = json.load(open(path))
            self.assertIn("GetState", data["rpc"])
            self.assertIn("updated_ms", data)


class InterceptorTests(unittest.TestCase):
    def test_unary_method_timed_and_named(self):
        import grpc
        reg = metrics.MetricsRegistry()
        interceptor = metrics.make_interceptor(reg)
        seen = []

        def handler_fn(request, context):
            time.sleep(0.005)
            return "resp"

        def continuation(details):
            seen.append(details.method)
            return grpc.unary_unary_rpc_method_handler(
                handler_fn,
                request_deserializer=None,
                response_serializer=None)

        handler = interceptor.intercept_service(
            continuation, mock.Mock(method="/cerebellum.motion.v1.CerebellumMotion/GetState"))
        out = handler.unary_unary("req", None)
        self.assertEqual(out, "resp")
        self.assertEqual(seen, ["/cerebellum.motion.v1.CerebellumMotion/GetState"])
        snap = reg.snapshot()
        self.assertIn("GetState", snap["rpc"])
        self.assertGreater(snap["rpc"]["GetState"]["avg_ms"], 3.0)

    def test_error_recorded(self):
        import grpc
        reg = metrics.MetricsRegistry()
        interceptor = metrics.make_interceptor(reg)

        def boom(request, context):
            raise RuntimeError("nope")

        handler = interceptor.intercept_service(
            lambda details: grpc.unary_unary_rpc_method_handler(
                boom, request_deserializer=None, response_serializer=None),
            mock.Mock(method="/svc/DoThing"))
        with self.assertRaises(RuntimeError):
            handler.unary_unary("req", None)
        self.assertEqual(reg.snapshot()["rpc"]["DoThing"]["errors"], 1)


if __name__ == "__main__":
    unittest.main()
