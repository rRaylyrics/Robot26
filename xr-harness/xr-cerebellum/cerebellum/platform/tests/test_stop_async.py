"""停止响应即时性：停哨兵即时落地，软停（SafeStop）后台加固。

现场（2026-09-11 实测）：点击→真的停只要 13–590ms（runner 10ms 级轮询看到哨兵
就取消在飞动作段并就地保持），但 `POST /terminate` 的响应却要等运动服务的软停
——厂商模式切换慢的窗口里那次等了 **9.5s**（同时 runner 已经在 +149ms 停住了）。
界面在等一个它并不需要等的确认。

本文件钉住修复后的语义：
1. 只要哨兵写下去，`/stop`、`/terminate` 立即返回（软停再慢也不挡响应）；
2. 软停照做，落地后补一条带真实结果的事件（run.stop.safe_stop）；
3. 优雅关闭是唯一例外——它同步等软停落地（紧接着运动服务就退出）。
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

server = None


def setUpModule():
    global server
    import server as _server  # noqa: WPS433

    server = _server


class StopPayloadAsyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sentinel = str(Path(self.tmp.name) / "stop")
        self.events = []

    def _event(self, kind: str, *, timeout_s: float = 2.0):
        """等某个 kind 的事件出现（后台线程异步落账，不赌顺序）。"""

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for entry in self.events:
                if entry[0] == kind:
                    return entry
            time.sleep(0.02)
        return None

    def _patch(self, *, task_id="run-async", safe_stop):
        return [
            mock.patch.object(
                server, "_active", {"task_id": task_id}),
            mock.patch.object(
                server, "_sentinel_file", return_value=self.sentinel),
            mock.patch.object(
                server, "_motion_safe_stop", side_effect=safe_stop),
            mock.patch.object(
                server, "_emit_system_event",
                side_effect=lambda kind, text, **kw: self.events.append(
                    (kind, text, kw))),
        ]

    def test_slow_safe_stop_does_not_delay_the_reply(self):
        calls = []

        def slow_safe_stop(reason):
            calls.append(reason)
            time.sleep(0.6)          # 模拟厂商慢窗口里的软停
            return {"ok": True, "elapsed_ms": 600.0}

        patches = self._patch(safe_stop=slow_safe_stop)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        started = time.monotonic()
        payload = server._stop_payload("web console terminate")
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.2, "软停再慢也不许挡住 HTTP 响应")
        self.assertTrue(payload.get("ok"))
        self.assertTrue(payload.get("pending"))
        self.assertEqual(payload["safe_stop"], {"ok": None, "pending": True})
        self.assertTrue(payload["engine_stopped"], "停哨兵必须先落地")
        self.assertTrue(os.path.exists(self.sentinel))
        # 停止事件即时可读，并标明软停仍在后台。
        self.assertEqual(self.events[0][0], "run.stop")
        self.assertTrue(self.events[0][2].get("safe_stop_pending"))

        # 后台线程照常把软停做完，并补一条带结果的事件（按 kind 取，不赌顺序）。
        settled = self._event("run.stop.safe_stop", timeout_s=3.0)
        self.assertEqual(calls, ["web console terminate"])
        self.assertIsNotNone(settled, self.events)
        self.assertEqual([e[0] for e in self.events],
                         ["run.stop", "run.stop.safe_stop"], self.events)
        self.assertTrue(settled[2].get("safe_stop_ok"))
        self.assertEqual(settled[2].get("safe_stop_elapsed_ms"), 600.0)

    def test_idle_stop_still_dispatches_the_hold(self):
        calls = []

        def fast(r):
            calls.append(r)
            return {"ok": True, "elapsed_ms": 1.0}

        patches = self._patch(task_id=None, safe_stop=fast)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        payload = server._stop_payload("brain robot_stop")
        self.assertFalse(payload["engine_stopped"], "没有活跃任务就只发软停")
        self.assertIsNotNone(self._event("run.stop.safe_stop"), self.events)
        self.assertEqual(calls, ["brain robot_stop"])

    def test_background_stop_uses_captured_task_scope_not_global_stop(self):
        service = mock.Mock()
        service.task_owner.return_value = 'old-owner'
        service.gateway.prepare_stop.return_value = lambda: {
            'ok': False, 'skipped': True, 'error': 'stop_scope_expired'}
        for patch in self._patch(safe_stop=lambda reason: self.fail('unscoped stop')):
            patch.start()
            self.addCleanup(patch.stop)
        with mock.patch.object(server, '_command_service', service), \
             mock.patch.object(server, '_system0_motion_addr', return_value='robot'):
            server._stop_payload('old task stop')
            event = self._event('run.stop.safe_stop')
        service.gateway.prepare_stop.assert_called_once_with(
            'robot', 'old task stop', reservation='old-owner', require_reservation=True)
        self.assertTrue(event[2]['safe_stop_skipped'])
        self.assertFalse(event[2]['safe_stop_ok'])

    def test_scope_capture_failure_never_falls_back_to_global_stop(self):
        service = mock.Mock()
        service.gateway.prepare_stop.side_effect = RuntimeError('scope unavailable')
        for patch in self._patch(safe_stop=lambda reason: self.fail('unscoped fallback')):
            patch.start()
            self.addCleanup(patch.stop)
        with mock.patch.object(server, '_command_service', service), \
             mock.patch.object(server, '_system0_motion_addr', return_value='robot'):
            server._stop_payload('old task stop')
            event = self._event('run.stop.safe_stop')
        self.assertFalse(event[2]['safe_stop_ok'])
        self.assertIn('scope unavailable', event[2]['error'])

    def test_unscoped_stop_never_resolves_identity_after_the_lock(self):
        started = threading.Event()

        def safe_stop(reason):
            started.set()
            return {"ok": True}

        snapshot = mock.Mock(return_value={"active_task_id": "late-new-task"})
        patches = self._patch(task_id=None, safe_stop=safe_stop)
        patches.append(mock.patch.object(server, "_snapshot", snapshot))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        payload = server._stop_payload("idle stop")
        self.assertTrue(started.wait(1))
        snapshot.assert_not_called()
        self.assertIsNone(payload["task_id"])
        self.assertFalse(os.path.exists(self.sentinel))

    def test_scoped_stop_does_not_bump_epoch_or_retarget_new_task(self):
        started = threading.Event()

        def safe_stop(reason):
            started.set()
            return {"ok": True}

        old_epoch = server._stop_epoch
        old_sentinel = str(Path(self.tmp.name) / "old-stop")
        new_sentinel = str(Path(self.tmp.name) / "new-stop")
        try:
            with mock.patch.object(server, "_active", {"task_id": "new-task"}), \
                    mock.patch.object(
                        server, "_sentinel_file",
                        side_effect=lambda kind, task_id: old_sentinel
                        if task_id == "old-task" else new_sentinel), \
                    mock.patch.object(server, "_motion_safe_stop",
                                      side_effect=safe_stop), \
                    mock.patch.object(server, "_emit_system_event"):
                payload = server._stop_payload("old task", task_id="old-task")
                self.assertFalse(started.is_set())
                self.assertFalse(payload["ok"])
                self.assertFalse(payload["dispatched"])
                self.assertEqual(payload["code"], "stop_scope_expired")
            self.assertEqual(server._stop_epoch, old_epoch)
            self.assertFalse(os.path.exists(old_sentinel))
            self.assertFalse(os.path.exists(new_sentinel))
        finally:
            try:
                os.remove(old_sentinel)
            except OSError:
                pass

    def test_shutdown_waits_for_the_hold(self):
        """关闭服务是唯一同步等待的入口：紧接着运动服务就退出。"""
        def fast(r):
            return {"ok": True, "elapsed_ms": 2.0}

        patches = self._patch(safe_stop=fast)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        payload = server._stop_payload("web console shutdown", wait_safe_stop=True)
        self.assertNotIn("pending", payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["elapsed_ms"], 2.0)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0][0], "run.stop")
        self.assertTrue(self.events[0][2].get("safe_stop_ok"))

    def test_background_failure_is_logged_not_raised(self):
        def boom(r):
            raise RuntimeError("motion gone")

        patches = self._patch(safe_stop=boom)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        payload = server._stop_payload("terminate")
        self.assertTrue(payload["ok"])
        settled = self._event("run.stop.safe_stop")
        self.assertIsNotNone(settled, self.events)
        self.assertFalse(settled[2].get("safe_stop_ok"))
        self.assertIn("RuntimeError", settled[2].get("error") or "")
        # 线程不能把异常抛回主线程；到这里没炸即通过。
        self.assertFalse(any(
            t.name == "run-stop-safe-stop" and t.is_alive()
            for t in threading.enumerate() if t is not threading.current_thread()
        ), "后台软停线程必须已经结束")


if __name__ == "__main__":
    unittest.main()
