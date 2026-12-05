import threading
import time
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from observation_cache import ObservationStreamCache


def _frame(seq):
    return {
        "observation_id": f"obs-{seq}",
        "captured_at_unix_ms": time.time() * 1000,
        "images": [{"stream_id": "camera_front", "frame_id": f"frame-{seq}",
                    "base64": "AA=="}],
        "error": "",
    }


class ObservationStreamCacheTests(unittest.TestCase):
    def test_warm_read_does_not_pay_capture_latency(self):
        calls = []
        ready = threading.Event()

        def capture():
            time.sleep(0.03)
            calls.append(time.perf_counter())
            ready.set()
            return _frame(len(calls))

        cache = ObservationStreamCache(capture, hz=2, max_age_s=1)
        try:
            self.assertTrue(cache.start())
            self.assertTrue(ready.wait(0.5))
            before = len(calls)
            started = time.perf_counter()
            payload = cache.get()
            elapsed_ms = (time.perf_counter() - started) * 1000
            self.assertLess(elapsed_ms, 10)
            self.assertEqual(len(calls), before)
            self.assertEqual(payload["cache"]["source"], "stream_cache")
            self.assertEqual(payload["images"][0]["stream_id"], "camera_front")
        finally:
            cache.stop()

    def test_transient_failure_does_not_return_stale_frame(self):
        calls = []

        def capture():
            calls.append(1)
            return (_frame(1) if len(calls) == 1 else
                    {"observation_id": None, "images": [], "error": "camera timeout"})

        cache = ObservationStreamCache(capture, hz=1, max_age_s=0,
                                       enabled=False)
        cache._refresh_once()
        cache._refresh_once()
        with patch.object(cache, "_enabled", True), patch.object(cache, "start"):
            payload = cache.get()
        self.assertIsNone(payload["observation_id"])
        self.assertEqual(payload["images"], [])
        self.assertTrue(payload["cache"]["stale"])
        self.assertIn("camera timeout", cache.stats()["last_error"])

    def test_force_fresh_bypasses_warm_value(self):
        calls = []

        def capture():
            calls.append(1)
            return _frame(len(calls))

        cache = ObservationStreamCache(capture, enabled=False)
        first = cache.get(force_fresh=True)
        second = cache.get(force_fresh=True)
        self.assertEqual(first["cache"]["source"], "direct_capture")
        self.assertEqual(second["observation_id"], "obs-2")
        self.assertEqual(len(calls), 2)

    def test_stale_cached_read_waits_for_refresh(self):
        calls = []

        def capture():
            calls.append(1)
            return _frame(len(calls))

        cache = ObservationStreamCache(capture, max_age_s=0.01)
        cache._refresh_once()
        time.sleep(0.02)
        with patch.object(cache, "start"):
            result = cache.get()
        self.assertEqual(result["observation_id"], "obs-2")
        self.assertEqual(len(calls), 2)

    def test_disabled_always_captures(self):
        calls = []
        def capture():
            calls.append(1)
            return _frame(len(calls))
        cache = ObservationStreamCache(capture, enabled=False)
        self.assertEqual(cache.get()["observation_id"], "obs-1")
        self.assertEqual(cache.get()["observation_id"], "obs-2")

    def test_failed_forced_capture_never_returns_previous_success(self):
        frames = iter([_frame(1), {"error": "offline", "images": []}])
        cache = ObservationStreamCache(lambda: next(frames), enabled=False)
        cache.get()
        failed = cache.get(force_fresh=True)
        self.assertIsNone(failed["observation_id"])
        self.assertEqual(failed["images"], [])
        self.assertTrue(failed["cache"]["stale"])
        self.assertIn("offline", failed["error"])

    def test_frozen_camera_timestamp_does_not_become_fresh_on_read(self):
        frame = _frame(1)
        frame["images"][0]["timestamp_unix_ms"] = (time.time() - 10) * 1000
        cache = ObservationStreamCache(lambda: frame, enabled=False)
        result = cache.get()
        self.assertTrue(result["cache"]["stale"])
        self.assertGreaterEqual(result["cache"]["age_ms"], 10000)
        with self.assertRaises(LookupError):
            cache.frame_bytes("camera_front")

    def test_concurrent_cold_reads_share_capture(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def capture():
            calls.append(1)
            entered.set()
            release.wait(2)
            return _frame(1)
        cache = ObservationStreamCache(capture, hz=0.1)
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                jobs = [pool.submit(cache.get) for _ in range(8)]
                self.assertTrue(entered.wait(1))
                release.set()
                self.assertTrue(all(j.result(2)["observation_id"] == "obs-1" for j in jobs))
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
            cache.stop()

    def test_timed_out_stop_cannot_duplicate_worker(self):
        entered, release = threading.Event(), threading.Event()
        def capture():
            entered.set()
            release.wait(2)
            return _frame(1)
        cache = ObservationStreamCache(capture)
        try:
            cache.start()
            self.assertTrue(entered.wait(1))
            original = cache._thread
            cache.stop(timeout_s=0)
            self.assertFalse(cache.start())
            self.assertIs(original, cache._thread)
        finally:
            release.set()
            cache.stop()
        self.assertFalse(cache.stats()["running"])

    def test_demand_worker_stops_after_idle_and_restarts(self):
        calls = []

        def capture():
            calls.append(1)
            return _frame(len(calls))

        cache = ObservationStreamCache(capture, hz=30, idle_timeout_s=0.08)
        try:
            self.assertEqual(cache.get()["observation_id"], "obs-1")
            deadline = time.monotonic() + 1
            while cache.stats()["running"] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(cache.stats()["running"])
            stopped_at = len(calls)
            time.sleep(0.1)
            self.assertEqual(len(calls), stopped_at)
            cache.get()
            self.assertTrue(cache.stats()["running"])
        finally:
            cache.stop()

    def test_frame_bytes_matches_observation(self):
        cache = ObservationStreamCache(lambda: _frame(1), enabled=False)
        data, payload = cache.frame_bytes("camera_front")
        self.assertEqual(data, b"\x00")
        self.assertEqual(payload["observation_id"], "obs-1")

    def test_frame_bytes_exact_identity_never_returns_newer_frame(self):
        cache = ObservationStreamCache(lambda: _frame(1), enabled=False)
        data, payload = cache.frame_bytes("camera_front", frame_id="frame-1")
        self.assertEqual(data, b"\x00")
        self.assertEqual(payload["observation_id"], "obs-1")
        with self.assertRaisesRegex(LookupError, "frame-2"):
            cache.frame_bytes("camera_front", frame_id="frame-2")


if __name__ == "__main__":
    unittest.main()


class DelayedBackgroundStartTests(unittest.TestCase):
    def test_first_background_tick_reuses_foreground_capture(self):
        release, refreshed = threading.Event(), threading.Event()
        calls=[]
        def capture():
            calls.append(1)
            return _frame(len(calls))
        cache=ObservationStreamCache(capture,hz=.1)
        original_loop=cache._loop
        original_refresh=cache._refresh_once
        def delayed_loop(*args):
            release.wait(2)
            original_loop(*args)
        def refresh(**kwargs):
            result=original_refresh(**kwargs)
            if threading.current_thread() is cache._thread:
                refreshed.set()
            return result
        try:
            with patch.object(cache,'_loop',delayed_loop), patch.object(cache,'_refresh_once',refresh):
                self.assertEqual(cache.get()['observation_id'],'obs-1')
                release.set()
                self.assertTrue(refreshed.wait(2))
                self.assertEqual(len(calls),1)
        finally:
            release.set();cache.stop()


def test_reset_loading_is_not_a_value_error_or_a_fresh_frame():
    frames = iter([_frame(1), {'observation_id': None, 'images': [], 'error': '',
        'state': 'loading', 'code': 'environment_reset', 'detail': 'reset in progress'}, _frame(2)])
    cache = ObservationStreamCache(lambda: next(frames), enabled=False)
    assert cache.get()['observation_id'] == 'obs-1'
    waiting = cache.get()
    assert waiting['state'] == 'loading' and waiting['error'] == ''
    assert waiting['cache']['stale'] and waiting['images'] == []
    assert cache.stats()['last_error'] is None and cache.stats()['sequence'] == 1
    assert cache._jpeg == {} and cache._payload is None
    assert cache.get()['observation_id'] == 'obs-2'
    assert cache.stats()['sequence'] == 2
