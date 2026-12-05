"""Controller `_obs_cached` TTL fan-out merge: one SDK round per window.
Concurrent consumers (VLA loop, watcher judge, memory lane, guard bridge, UI)
previously each waited through a full serial camera capture (~570ms × N).
Now within the TTL every caller shares a single batch; the TTL = max staleness."""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from controller import ActionController  # noqa: E402


def _bare_controller(ttl_s: float) -> ActionController:
    # Construct without __init__: the cache helper only touches these three fields;
    # the heavyweight backend/logger setup is irrelevant to the unit under test.
    ctlr = object.__new__(ActionController)
    ctlr._obs_cache_ttl_s = ttl_s
    ctlr._obs_cache = {}
    ctlr._obs_cache_mutex = threading.Lock()
    ctlr._obs_cache_locks = {}
    return ctlr


class ObsCacheTests(unittest.TestCase):
    def test_within_ttl_shares_one_capture(self):
        ctlr = _bare_controller(0.1)
        calls = []

        def producer():
            calls.append(time.monotonic())
            return {"frame": len(calls)}

        first = ctlr._obs_cached("obs", producer)
        second = ctlr._obs_cached("obs", producer)
        self.assertEqual(len(calls), 1)
        self.assertIs(first, second)  # same captured batch handed to both callers

        time.sleep(0.15)  # age out
        third = ctlr._obs_cached("obs", producer)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(first["frame"], third["frame"])

    def test_concurrent_consumers_collapse_to_one_refresh(self):
        ctlr = _bare_controller(0.5)
        calls = []

        def producer():
            calls.append(1)
            time.sleep(0.05)  # emulate the ~570ms vendor camera read
            return "batch"

        results = []
        threads = [threading.Thread(target=lambda: results.append(
            ctlr._obs_cached("obs", producer))) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, ["batch"] * 5)

    def test_ttl_zero_disables_cache(self):
        ctlr = _bare_controller(0.0)
        calls = []

        def producer():
            calls.append(1)
            return len(calls)

        ctlr._obs_cached("obs", producer)
        ctlr._obs_cached("obs", producer)
        self.assertEqual(len(calls), 2)

    def test_keys_are_independent(self):
        ctlr = _bare_controller(0.5)
        calls = []

        def producer():
            calls.append(1)
            return len(calls)

        self.assertEqual(ctlr._obs_cached("obs", producer), 1)
        # A different channel (rgb vs full obs) refreshes independently.
        self.assertEqual(ctlr._obs_cached("rgb", producer), 2)

    def test_slow_full_obs_does_not_block_the_rgb_sampler(self):
        """录制丢帧归因（2026-09-12 run-aba6fb1a280b）：回放采样读 "rgb"，
        绝不能被同时进行的一轮深度全量 GetObs（厂商串行摄像轮询 ~570ms，旧实现
        所有键共用一把锁且持锁跨 producer）按在节拍上。每键一把锁后：别人的慢轮
        与采样无关，采样即时返回。"""
        ctlr = _bare_controller(0.1)
        started = threading.Event()

        def slow_full():
            started.set()
            time.sleep(0.5)
            return "full-batch"

        class FakeBackend:
            def get_rgb_obs(self):
                return "rgb-batch"

        ctlr.backend = FakeBackend()
        slow = threading.Thread(target=lambda: ctlr._obs_cached(
            "obs_full", slow_full))
        slow.start()
        self.assertTrue(started.wait(1.0))
        began = time.monotonic()
        rgb = ctlr.get_rgb_obs()
        elapsed = time.monotonic() - began
        slow.join()
        self.assertEqual(rgb, "rgb-batch")
        self.assertLess(elapsed, 0.1)          # 不排队等那一轮

    def test_nowait_read_reuses_stale_batch_instead_of_queueing(self):
        """同一键有人正在抓时，wait=False 的采样读口复用上一批（可能过期），
        绝不排队——过期批次会在采样器的同帧去重里如实被跳过。"""
        ctlr = _bare_controller(0.1)
        # 一批早已过期的旧批次（TTL 0.1s，戳给了 1s 前）。
        ctlr._obs_cache["rgb"] = (time.monotonic() - 1.0, "old-batch")
        calls = []

        def producer():
            calls.append(1)
            return "fresh-batch"

        lock = ctlr._obs_lock("rgb")
        lock.acquire()                          # 模拟同键正在抓
        try:
            value = ctlr._obs_cached("rgb", producer, wait=False)
        finally:
            lock.release()
        self.assertEqual(value, "old-batch")    # 不排队、不抢抓
        self.assertEqual(calls, [])
        # 键空出来之后，下一次读就自己抓新的。
        self.assertEqual(ctlr._obs_cached("rgb", producer, wait=False),
                         "fresh-batch")
        self.assertEqual(len(calls), 1)

    def test_rgb_only_routes_flag_and_uses_own_cache_key(self):
        # get_obs(rgb_only=True) must forward include_depth=False to the backend
        # and never serve a depth-less batch from the full-observation slot.
        ctlr = _bare_controller(0.5)
        seen = []

        class FakeBackend:
            def get_obs(self, *, include_depth=True):
                seen.append(include_depth)
                return {"depth": include_depth}

        ctlr.backend = FakeBackend()
        full = ctlr.get_obs(rgb_only=False)
        lean = ctlr.get_obs(rgb_only=True)
        self.assertEqual(full["depth"], True)
        self.assertEqual(lean["depth"], False)
        # Both directions populated the cache independently → exactly two SDK rounds.
        self.assertEqual(seen, [True, False])
        # Follow-up hits are cached （不再回打 backend）.
        ctlr.get_obs(rgb_only=False)
        ctlr.get_obs(rgb_only=True)
        self.assertEqual(seen, [True, False])


if __name__ == "__main__":
    unittest.main()
