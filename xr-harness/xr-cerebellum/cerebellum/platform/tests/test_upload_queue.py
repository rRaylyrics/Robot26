#!/usr/bin/env python3
"""platform/upload_queue.py 单测。

覆盖：
1. 入队幂等（同 package_dir+bag_name 同一条；不同目录不合并）；
2. enqueue_pending 只扫 *.tar；
3. drain 计数 + limit + done 不再重试；
4. 指数退避 next_attempt_ms、cap 封顶、未到期不重试；
5. 达 max_attempts 转 failed，显式 enqueue 可 requeue；
6. 文件大小变化触发重置 attempts 重传（断点续传）；
7. uploader 抛异常吞成 last_error，worker 线程不死；
8. worker 线程 stop_event 后退出；
9. 持久化后重建实例恢复 pending/done/failed，uploading 崩溃恢复为 pending；
10. 截断坏行忽略、reset、环境变量覆盖。
"""

import json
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

import upload_queue as uq  # noqa: E402

_NL = chr(10)


class _FakeUploader:
    """按队列弹出的 outcome 返回；outcome 为异常则抛出。"""

    def __init__(self, outcomes=None, default=None):
        self.calls = []
        self._outcomes = list(outcomes or [])
        self._default = default if default is not None else {"ok": True}

    def __call__(self, package_dir, bag_name):
        self.calls.append((package_dir, bag_name))
        outcome = self._outcomes.pop(0) if self._outcomes else self._default
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class UploadQueueTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pkg = self.root / "pkg"
        self.pkg.mkdir()
        self.qdir = self.root / "queue"
        self.clock = [1_000_000]

    def tearDown(self):
        self._tmp.cleanup()

    # -------------------------------------------------------------- helpers
    def _clock_ms(self):
        return self.clock[0]

    def _queue(self, **kwargs):
        kwargs.setdefault("queue_dir", str(self.qdir))
        kwargs.setdefault("clock_ms", self._clock_ms)
        return uq.UploadQueue(**kwargs)

    def _write_tar(self, bag_name, payload=b"tar-bytes-123"):
        path = self.pkg / (bag_name + ".tar")
        path.write_bytes(payload)
        return path

    def _read_lines(self):
        path = Path(self.qdir) / "upload_queue.jsonl"
        if not path.is_file():
            return []
        return [line for line in path.read_text().splitlines() if line.strip()]

    def _one(self, queue, bag_name):
        items = [r for r in queue.status()["items"] if r["bag_name"] == bag_name]
        self.assertEqual(len(items), 1, items)
        return items[0]

    # -------------------------------------------------------------- 1. 幂等
    def test_enqueue_is_idempotent_per_package_and_bag(self):
        self._write_tar("cerebellum_run-a")
        queue = self._queue()

        first = queue.enqueue(str(self.pkg), "cerebellum_run-a", task_id="t-1")
        second = queue.enqueue(str(self.pkg), "cerebellum_run-a")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(queue.status()["total"], 1)
        self.assertEqual(queue.status()["pending"], 1)
        self.assertEqual(len(self._read_lines()), 1)
        # 显式 task_id 补进既有记录
        self.assertEqual(second["task_id"], "t-1")

        other_pkg = self.root / "pkg-other"
        other_pkg.mkdir()
        third = queue.enqueue(str(other_pkg), "cerebellum_run-a")
        self.assertNotEqual(first["id"], third["id"])
        self.assertEqual(queue.status()["total"], 2)

    # -------------------------------------------------------------- 2. enqueue_pending
    def test_enqueue_pending_scans_only_tar(self):
        self._write_tar("bag-a")
        self._write_tar("bag-b")
        (self.pkg / "notes.jsonl").write_text("{}" + _NL, encoding="utf-8")
        (self.pkg / "sub.tar").mkdir()  # 目录不算文件

        queue = self._queue()
        queued = queue.enqueue_pending(str(self.pkg), task_id="task-7")
        self.assertEqual(sorted(r["bag_name"] for r in queued), ["bag-a", "bag-b"])
        self.assertTrue(all(r["task_id"] == "task-7" for r in queued))
        self.assertEqual(queue.status()["pending"], 2)
        # 再扫一次不重复入队
        queue.enqueue_pending(str(self.pkg))
        self.assertEqual(queue.status()["total"], 2)

    # -------------------------------------------------------------- 3. drain
    def test_drain_count_limit_and_done_not_retried(self):
        for name in ("bag-a", "bag-b", "bag-c"):
            self._write_tar(name)
        queue = self._queue()
        queue.enqueue_pending(str(self.pkg))
        fake = _FakeUploader()

        self.assertEqual(queue.drain_once(limit=2, uploader=fake), 2)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(queue.status()["done"], 2)
        self.assertEqual(queue.status()["pending"], 1)

        self.assertEqual(queue.drain_once(uploader=fake), 1)
        self.assertEqual(queue.status()["done"], 3)
        self.assertEqual(queue.status()["pending"], 0)
        # done 不再重试
        self.assertEqual(queue.drain_once(uploader=fake), 0)
        self.assertEqual(len(fake.calls), 3)

    def test_success_records_remote(self):
        self._write_tar("bag-a")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-a")
        fake = _FakeUploader([{"ok": True, "remote": "oss://bucket/key"}])
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["state"], "done")
        self.assertEqual(rec["remote"], "oss://bucket/key")
        self.assertEqual(rec["last_error"], "")
        self.assertEqual(rec["attempts"], 1)

    # -------------------------------------------------------------- 4. 退避
    def test_exponential_backoff_schedule(self):
        self._write_tar("bag-a")
        queue = self._queue(max_attempts=10, backoff_base_s=2.0,
                            backoff_cap_s=100.0)
        fake = _FakeUploader([
            {"ok": False, "error": "e1"},
            {"ok": False, "error": "e2"},
            {"ok": False, "error": "e3"},
        ])
        queue.enqueue(str(self.pkg), "bag-a")

        start = self.clock[0]
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["state"], "pending")
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(rec["next_attempt_ms"], start + 2000)
        self.assertEqual(rec["last_error"], "e1")

        # 未到期：不重试
        self.assertEqual(queue.drain_once(uploader=fake), 0)

        self.clock[0] = start + 2000
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["attempts"], 2)
        self.assertEqual(rec["next_attempt_ms"], self.clock[0] + 4000)

        self.clock[0] += 4000
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["attempts"], 3)
        self.assertEqual(rec["next_attempt_ms"], self.clock[0] + 8000)

    def test_backoff_cap_clamps(self):
        self._write_tar("bag-a")
        queue = self._queue(max_attempts=10, backoff_base_s=10.0,
                            backoff_cap_s=15.0)
        fake = _FakeUploader(default={"ok": False, "error": "net"})
        queue.enqueue(str(self.pkg), "bag-a")

        start = self.clock[0]
        queue.drain_once(uploader=fake)
        self.assertEqual(self._one(queue, "bag-a")["next_attempt_ms"],
                         start + 10000)
        self.clock[0] = start + 10000
        queue.drain_once(uploader=fake)
        # 10 * 2 = 20 -> cap 15
        self.assertEqual(self._one(queue, "bag-a")["next_attempt_ms"],
                         start + 25000)
        self.clock[0] = start + 25000
        queue.drain_once(uploader=fake)
        self.assertEqual(self._one(queue, "bag-a")["next_attempt_ms"],
                         start + 40000)

    # -------------------------------------------------------------- 5. 上限
    def test_max_attempts_failed_then_requeue(self):
        self._write_tar("bag-a")
        queue = self._queue(max_attempts=3, backoff_base_s=0.0)
        fake = _FakeUploader(default={"ok": False, "error": "boom"})
        queue.enqueue(str(self.pkg), "bag-a")

        for _ in range(3):
            self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["state"], "failed")
        self.assertEqual(rec["attempts"], 3)
        self.assertEqual(rec["last_error"], "boom")
        self.assertEqual(rec["next_attempt_ms"], 0)
        # failed 不再自动重试
        self.assertEqual(queue.drain_once(uploader=fake), 0)

        # 显式 enqueue = requeue：清零 attempts 回 pending
        requeued = queue.enqueue(str(self.pkg), "bag-a")
        self.assertEqual(requeued["state"], "pending")
        self.assertEqual(requeued["attempts"], 0)
        self.assertEqual(requeued["last_error"], "")

        winner = _FakeUploader([{"ok": True, "remote": "r"}])
        self.assertEqual(queue.drain_once(uploader=winner), 1)
        self.assertEqual(self._one(queue, "bag-a")["state"], "done")

    # -------------------------------------------------------------- 6. 断点续传
    def test_size_change_resets_attempts_and_reuploads(self):
        self._write_tar("bag-a")
        queue = self._queue(max_attempts=2, backoff_base_s=0.0)
        fake = _FakeUploader([
            {"ok": False, "error": "net"},
            {"ok": True, "remote": "r2"},
        ])
        queue.enqueue(str(self.pkg), "bag-a", size_bytes=13)
        queue.drain_once(uploader=fake)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(rec["state"], "pending")

        # 文件被重写：大小变化 -> 清零 attempts 后按新文件重传
        self._write_tar("bag-a", b"tar-bytes-123-CHANGED")
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["state"], "done")
        self.assertEqual(rec["attempts"], 1)  # 被重置为 0 后再 +1
        self.assertEqual(rec["size_bytes"], len(b"tar-bytes-123-CHANGED"))
        self.assertEqual(rec["remote"], "r2")

    def test_missing_tar_fails_without_calling_uploader(self):
        queue = self._queue(max_attempts=1, backoff_base_s=0.0)
        queue.enqueue(str(self.pkg), "ghost")
        fake = _FakeUploader()
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        self.assertEqual(fake.calls, [])
        rec = self._one(queue, "ghost")
        self.assertEqual(rec["state"], "failed")
        self.assertIn("missing", rec["last_error"])

    # -------------------------------------------------------------- 7. 异常
    def test_uploader_exception_is_swallowed(self):
        self._write_tar("bag-a")
        queue = self._queue(max_attempts=1, backoff_base_s=0.0)
        queue.enqueue(str(self.pkg), "bag-a")
        fake = _FakeUploader([RuntimeError("network blew up")])
        self.assertEqual(queue.drain_once(uploader=fake), 1)
        rec = self._one(queue, "bag-a")
        self.assertEqual(rec["state"], "failed")
        self.assertIn("RuntimeError", rec["last_error"])
        self.assertIn("network blew up", rec["last_error"])

    def test_non_dict_outcome_is_truthy_success(self):
        self._write_tar("bag-a")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-a")
        fake = _FakeUploader([True])
        queue.drain_once(uploader=fake)
        self.assertEqual(self._one(queue, "bag-a")["state"], "done")

    def test_default_uploader_reuses_standard_bag_upload(self):
        self._write_tar("bag-a")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-a")
        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               return_value={"ok": True, "remote": "r"}) as mocked:
            self.assertEqual(queue.drain_once(), 1)
        mocked.assert_called_once()
        args, _kwargs = mocked.call_args
        self.assertEqual(args[0], str(self.pkg))
        self.assertEqual(args[1], "bag-a")
        self.assertEqual(self._one(queue, "bag-a")["state"], "done")

    # -------------------------------------------------------------- 8. worker
    def test_worker_thread_stops_on_event(self):
        self._write_tar("bag-a")
        fake = _FakeUploader(default={"ok": True})
        queue = self._queue(uploader=fake)
        queue.enqueue(str(self.pkg), "bag-a")

        stop = threading.Event()
        thread = threading.Thread(
            target=queue.run_worker,
            kwargs={"stop_event": stop, "interval_s": 0.01}, daemon=True)
        thread.start()
        deadline = time.time() + 3.0
        while time.time() < deadline and queue.status()["done"] < 1:
            time.sleep(0.005)
        self.assertEqual(queue.status()["done"], 1)

        stop.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())

    def test_worker_survives_uploader_exceptions(self):
        self._write_tar("bag-a")
        fake = _FakeUploader([RuntimeError("first"), RuntimeError("second")],
                             default={"ok": False, "error": "x"})
        queue = self._queue(uploader=fake, max_attempts=99,
                            backoff_base_s=0.0)
        queue.enqueue(str(self.pkg), "bag-a")

        stop = threading.Event()
        thread = threading.Thread(
            target=queue.run_worker,
            kwargs={"stop_event": stop, "interval_s": 0.01}, daemon=True)
        thread.start()
        deadline = time.time() + 3.0
        while time.time() < deadline and self._one(queue, "bag-a")["attempts"] < 2:
            time.sleep(0.005)
        self.assertTrue(thread.is_alive())  # 异常不击穿 worker
        stop.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())

    # -------------------------------------------------------------- 9. 持久化
    def test_reload_recovers_pending_done_failed(self):
        for name in ("bag-a", "bag-b", "bag-c"):
            self._write_tar(name)
        queue = self._queue(max_attempts=1, backoff_base_s=0.0)
        queue.enqueue(str(self.pkg), "bag-a")
        queue.enqueue(str(self.pkg), "bag-b")
        queue.enqueue(str(self.pkg), "bag-c")
        fake = _FakeUploader([
            {"ok": True, "remote": "ra"},
            {"ok": False, "error": "nb"},
            {"ok": False, "error": "nc"},
        ])
        queue.drain_once(uploader=fake)
        before = queue.status()
        self.assertEqual(before["done"], 1)
        self.assertEqual(before["failed"], 2)

        reloaded = self._queue()
        after = reloaded.status()
        self.assertEqual(after["total"], 3)
        self.assertEqual(after["done"], 1)
        self.assertEqual(after["failed"], 2)
        self.assertEqual(
            {(r["bag_name"], r["id"]) for r in before["items"]},
            {(r["bag_name"], r["id"]) for r in after["items"]})
        done_rec = self._one(reloaded, "bag-a")
        self.assertEqual(done_rec["remote"], "ra")

    def test_reload_recovers_uploading_as_pending(self):
        self._write_tar("bag-a")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-a")
        rec = self._one(queue, "bag-a")
        rec["state"] = uq.STATE_UPLOADING
        with open(queue.queue_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + _NL)

        reloaded = self._queue()
        status = reloaded.status()
        self.assertEqual(status["pending"], 1)
        self.assertEqual(status["uploading"], 0)

    def test_truncated_last_line_is_ignored(self):
        self._write_tar("bag-a")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-a")
        with open(queue.queue_path, "a", encoding="utf-8") as handle:
            handle.write('{"broken": ')

        reloaded = self._queue()
        self.assertEqual(reloaded.status()["total"], 1)
        self.assertEqual(reloaded.status()["pending"], 1)

    # -------------------------------------------------------------- 10. 其余
    def test_reset_clears_memory_and_file(self):
        self._write_tar("bag-a")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-a")
        queue.reset()
        self.assertEqual(queue.status()["total"], 0)
        self.assertEqual(self._read_lines(), [])
        self.assertEqual(self._queue().status()["total"], 0)

    def test_env_overrides(self):
        env = {
            "CEREBELLUM_UPLOAD_QUEUE_DIR": str(self.root / "envq"),
            "CEREBELLUM_UPLOAD_MAX_ATTEMPTS": "9",
            "CEREBELLUM_UPLOAD_BACKOFF_BASE_S": "1.5",
            "CEREBELLUM_UPLOAD_BACKOFF_CAP_S": "42",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            queue = uq.UploadQueue(clock_ms=self._clock_ms)
        self.assertEqual(queue.queue_dir, str(self.root / "envq"))
        self.assertEqual(queue.queue_path,
                         str(self.root / "envq" / "upload_queue.jsonl"))
        self.assertEqual(queue.max_attempts, 9)
        self.assertAlmostEqual(queue.backoff_base_s, 1.5)
        self.assertAlmostEqual(queue.backoff_cap_s, 42.0)

    def test_constructor_args_override_env(self):
        env = {
            "CEREBELLUM_UPLOAD_MAX_ATTEMPTS": "9",
            "CEREBELLUM_UPLOAD_BACKOFF_BASE_S": "9",
            "CEREBELLUM_UPLOAD_BACKOFF_CAP_S": "9",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            queue = self._queue(max_attempts=2, backoff_base_s=0.5,
                                backoff_cap_s=3.0)
        self.assertEqual(queue.max_attempts, 2)
        self.assertAlmostEqual(queue.backoff_base_s, 0.5)
        self.assertAlmostEqual(queue.backoff_cap_s, 3.0)


class UploadProgressTests(unittest.TestCase):
    """进度透传（2026-09-16 前端「正在传的进度%」）：默认 uploader 的
    progress_cb 把分片字节写回内存记录；状态可见、落盘只在状态变更。"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self.tmp.name) / "pkg"
        self.pkg.mkdir()
        tar = self.pkg / "bag-a.tar"
        tar.write_bytes(b"x" * 2048)
        self.queue = uq.UploadQueue(queue_dir=str(Path(self.tmp.name) / "q"))
        self.queue.enqueue(str(self.pkg), "bag-a")

    def tearDown(self):
        self.tmp.cleanup()

    def _capture_cb(self):
        captured = {}

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            size = os.path.getsize(os.path.join(package_dir, bag_name + ".tar"))
            if progress_cb:
                progress_cb(0, size)
                progress_cb(size // 2, size)
                progress_cb(size, size)
            captured["cb"] = progress_cb
            return {"ok": True, "remote": "oss://b/bag-a.tar"}

        return fake_upload, captured

    def test_progress_bytes_flow_to_status_and_done_completes(self):
        fake, captured = self._capture_cb()
        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake):
            self.assertEqual(self.queue.drain_once(), 1)
        self.assertIsNotNone(captured["cb"])
        item = self.queue.status()["items"][0]
        self.assertEqual(item["state"], "done")
        # done 时进度钉在 size_bytes（100%）。
        self.assertEqual(item["progress_bytes"], 2048)
        self.assertEqual(item["size_bytes"], 2048)

    def test_progress_visible_while_uploading(self):
        release = threading.Event()

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            if progress_cb:
                progress_cb(1024, 2048)
            release.wait(timeout=5)
            return {"ok": True}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            worker = threading.Thread(target=self.queue.drain_once, daemon=True)
            worker.start()
            deadline = time.time() + 3
            seen = None
            while time.time() < deadline:
                item = self.queue.status()["items"][0]
                if item["state"] == "uploading" and item.get("progress_bytes"):
                    seen = item
                    break
                time.sleep(0.005)
            release.set()
            worker.join(timeout=5)
        self.assertIsNotNone(seen, "uploading 期间应能看到 progress_bytes")
        self.assertEqual(seen["progress_bytes"], 1024)

    def test_injected_uploader_keeps_two_arg_signature(self):
        self.queue.reset()
        self.queue.enqueue(str(self.pkg), "bag-a")
        calls = []

        def plain_uploader(package_dir, bag_name):
            calls.append((package_dir, bag_name))
            return {"ok": True}

        self.queue.drain_once(uploader=plain_uploader)
        self.assertEqual(calls, [(str(self.pkg), "bag-a")])


class ResumeCancelPauseTests(unittest.TestCase):
    """断点续传账本 + 取消回 pending + 全局暂停（2026-09-16）。"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self.tmp.name) / "pkg"
        self.pkg.mkdir()
        (self.pkg / "bag-a.tar").write_bytes(b"y" * 4096)
        self.queue = uq.UploadQueue(queue_dir=str(Path(self.tmp.name) / "q"))

    def tearDown(self):
        self.tmp.cleanup()

    def _item(self):
        return self.queue.status()["items"][0]

    def test_cancel_keeps_ledger_and_returns_pending(self):
        self.queue.enqueue(str(self.pkg), "bag-a")
        ledger = {"upload_id": "uid-1", "parts": [[1, "e1"]],
                  "consumed_bytes": 2048}
        gate = {"cancelled": False}

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            gate["cancelled"] = True   # 模拟用户中途取消
            return {"ok": False, "cancelled": True, "error": "已取消（可续传）",
                    "resume_state": ledger}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            self.queue.drain_once()
        item = self._item()
        self.assertEqual(item["state"], "pending")
        self.assertTrue(item["held"])               # 人工扣住：worker 不自动捞
        self.assertEqual(item["attempts"], 0)      # 取消不计失败
        self.assertEqual(item["resume"], ledger)   # 账本留存
        self.assertEqual(item["progress_bytes"], 2048)

    def test_held_item_not_auto_drained_but_manual_enqueue_resumes(self):
        """取消 vs 暂停的差异（用户 2026-09-16 定调）：取消是单项人工扣住——
        worker 再跑也不传；人工入队（续传按钮）解扣立刻可传；收尾自动入队
        路径绝不复活被取消的项。"""
        self.queue.enqueue(str(self.pkg), "bag-a")

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            return {"ok": False, "cancelled": True, "error": "已取消",
                    "resume_state": {"upload_id": "u", "parts": [[1, "e"]],
                                     "consumed_bytes": 1024}}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            self.queue.drain_once()
        self.assertTrue(self._item()["held"])
        # worker 再 drain：held 不被捞起。
        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag") as m:
            self.assertEqual(self.queue.drain_once(), 0)
            m.assert_not_called()
        # 收尾自动入队（enqueue_pending）也不复活。
        self.queue.enqueue_pending(str(self.pkg))
        self.assertTrue(self._item()["held"])
        # 人工「续传」：显式入队解扣。
        self.queue.enqueue(str(self.pkg), "bag-a")
        self.assertFalse(self._item()["held"])
        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               return_value={"ok": True}) as m:
            self.assertEqual(self.queue.drain_once(), 1)
        self.assertEqual(self._item()["state"], "done")

    def test_resume_ledger_passed_to_uploader_and_cleared_on_done(self):
        self.queue.enqueue(str(self.pkg), "bag-a")
        ledger = {"upload_id": "uid-1", "parts": [[1, "e1"]],
                  "consumed_bytes": 2048}
        rec = self.queue._records[self.queue._index[
            (uq._normalize_dir(str(self.pkg)), "bag-a")]]
        rec["resume"] = ledger
        seen = {}

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            seen["resume"] = resume
            return {"ok": True, "remote": "oss://b/x"}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            self.queue.drain_once()
        self.assertEqual(seen["resume"], ledger)
        item = self._item()
        self.assertEqual(item["state"], "done")
        self.assertIsNone(item["resume"])

    def test_failure_with_ledger_keeps_it_for_retry(self):
        self.queue.enqueue(str(self.pkg), "bag-a")

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            return {"ok": False, "error": "net down",
                    "resume_state": {"upload_id": "u", "parts": [[1, "e"]],
                                     "consumed_bytes": 1024}}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            self.queue.drain_once()
        item = self._item()
        self.assertEqual(item["state"], "pending")   # 未到上限回 pending
        self.assertEqual(item["resume"]["upload_id"], "u")

    def test_pause_blocks_drain_and_persists(self):
        self.queue.enqueue(str(self.pkg), "bag-a")
        called = []

        def fake_upload(*a, **k):
            called.append(1)
            return {"ok": True}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            self.assertTrue(self.queue.pause())
            self.assertTrue(self.queue.status()["paused"])
            self.assertEqual(self.queue.drain_once(), 0)   # 暂停不取任务
            self.assertEqual(called, [])
            self.assertTrue(self.queue.resume())
            self.assertFalse(self.queue.status()["paused"])
            self.assertEqual(self.queue.drain_once(), 1)
        self.assertEqual(self._item()["state"], "done")

    def test_pause_persists_across_reload(self):
        self.queue.pause()
        reloaded = uq.UploadQueue(queue_dir=self.queue.queue_dir)
        self.assertTrue(reloaded.paused)
        reloaded.resume()
        self.assertFalse(os.path.isfile(
            os.path.join(self.queue.queue_dir, "PAUSED")))

    def test_enqueue_force_requeues_done_default_keeps_it(self):
        """「重传」语义（2026-09-16 实测点重传无反应的根因修复）：
        缺省 enqueue 对 done 幂等不动；force=True 清零回 pending 重走全程。"""
        self.queue.enqueue(str(self.pkg), "bag-a")
        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               return_value={"ok": True, "remote": "r"}):
            self.queue.drain_once()
        item = self._item()
        self.assertEqual(item["state"], "done")
        # 缺省：done 原样返回（自动入队路径零变化）。
        kept = self.queue.enqueue(str(self.pkg), "bag-a")
        self.assertEqual(kept["state"], "done")
        # force：清零回 pending，进度归零、地址清空。
        reset = self.queue.enqueue(str(self.pkg), "bag-a", force=True)
        self.assertEqual(reset["state"], "pending")
        self.assertEqual(reset["attempts"], 0)
        self.assertEqual(reset["progress_bytes"], 0)
        self.assertEqual(reset["remote"], "")
        # 随后 drain 重新上传。
        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               return_value={"ok": True}) as mocked:
            self.assertEqual(self.queue.drain_once(), 1)
        mocked.assert_called_once()
        self.assertEqual(self._item()["state"], "done")

    def test_cancel_active_matches_task_and_returns_false_when_idle(self):
        self.assertFalse(self.queue.cancel_active())
        self.queue.enqueue(str(self.pkg), "bag-a", task_id="run-x")
        release = threading.Event()

        def fake_upload(package_dir, bag_name, progress_cb=None,
                        cancel_check=None, resume=None):
            release.wait(timeout=5)
            return {"ok": False, "cancelled": bool(cancel_check()),
                    "error": "已取消（可续传）"}

        with mock.patch.object(uq.standard_bag_upload, "upload_standard_bag",
                               side_effect=fake_upload):
            worker = threading.Thread(target=self.queue.drain_once, daemon=True)
            worker.start()
            deadline = time.time() + 3
            while time.time() < deadline and not self.queue.status()["uploading"]:
                time.sleep(0.005)
            self.assertFalse(self.queue.cancel_active(task_id="run-other"))
            self.assertTrue(self.queue.cancel_active(task_id="run-x"))
            release.set()
            worker.join(timeout=5)
        self.assertEqual(self._item()["state"], "pending")


class AutoUploadGateContractTests(unittest.TestCase):
    """Automatic upload is opt-in and respects an operator's held item."""

    def test_finalize_gate_requires_auto_upload_and_never_unholds(self):
        import bag_export_queue
        import recordings

        manifest = {"standard_bag": {"bag_name": "fixture"}}
        ctx = {"package_dir": "/fixture", "task_id": "run-example", "defer_standard_bag": True}
        with (mock.patch.object(recordings.standard_bag_upload, "resolve_upload_config",
                                return_value=({"mode": "oss"}, None)) as resolve,
              mock.patch.object(bag_export_queue, "request") as enqueue):
            recordings._queue_automatic_recording_upload(ctx, manifest)
            resolve.assert_not_called()
            enqueue.assert_not_called()
            ctx["auto_upload"] = True
            recordings._queue_automatic_recording_upload(ctx, manifest)
            enqueue.assert_called_once_with("run-example", "/fixture", manifest,
                                            upload=True, unhold=False)
        with mock.patch.object(uq, "default_queue") as queue:
            bag_export_queue._enqueue_upload("/fixture", "run-example",
                                             manifest["standard_bag"], False, False)
            queue.return_value.enqueue.assert_called_once_with(
                "/fixture", "fixture", task_id="run-example", force=False, unhold=False)

    def test_registry_declares_auto_upload_default_off(self):
        import param_registry
        spec = param_registry.PARAM_REGISTRY["auto_upload"]
        self.assertEqual(spec.kind, "bool")
        self.assertIs(spec.default, False, "默认关：只有打开才自动上传")
        self.assertTrue(spec.settings, "保存默认链（settings=True）")
        # PAGE_SECTIONS 结构：(key, title, 格式, groups)，系统设置分组里紧随录制。
        found = any(
            "auto_upload" in group[2]
            for section in param_registry.PAGE_SECTIONS
            if section[0] == "system-settings"
            for group in section[3])
        self.assertTrue(found, "auto_upload 要进设置页分组（录制旁）")

    def test_sanitize_persists_auto_upload(self):
        """清洗链回归：auto_upload 建制时漏登 _sanitize_settings 分支——注册
        进了 SETTINGS_KEYS 却被静默丢弃（开关刷新即回关）。"""
        import data_sources.settings_store as settings_store
        out = settings_store._sanitize_settings({"auto_upload": True})
        self.assertIs(out.get("auto_upload"), True,
                      "auto_upload 要落平台持久默认，不得被清洗链丢弃")
        self.assertFalse(
            settings_store._sanitize_settings({"auto_upload": False})
            ["auto_upload"])


class UploadPrefixSettingContractTests(unittest.TestCase):
    """「上传目标目录」平台默认（2026-09-16 建制）的声明与清洗契约：
    settings-only（不进卡片 groups）、页面紧随 auto_upload、清洗链放行合法
    前缀、空串清除、高危/无意义形态拒绝。"""

    def test_registry_and_page_layout(self):
        import param_registry
        spec = param_registry.PARAM_REGISTRY["upload_prefix"]
        self.assertEqual(spec.kind, "str")
        self.assertTrue(spec.settings, "平台持久默认链（settings=True）")
        self.assertFalse(spec.export, "settings-only：不进卡片 groups/导出")
        base = [group for section in param_registry.PAGE_SECTIONS
                if section[0] == "system-settings"
                for group in section[3] if group[0] == "base"][0]
        keys = base[2]
        self.assertEqual(keys[keys.index("auto_upload") + 1], "upload_prefix",
                         "页面分组里 upload_prefix 紧随 auto_upload")

    def test_sanitize_upload_prefix(self):
        import data_sources.settings_store as settings_store
        out = settings_store._sanitize_settings(
            {"upload_prefix": "team-x/run_1/"})
        self.assertEqual(out["upload_prefix"], "team-x/run_1",
                         "存规范形态：去首尾斜杠，尾斜杠由上传侧补")
        self.assertEqual(settings_store._sanitize_settings(
            {"upload_prefix": ""})["upload_prefix"], "",
            "空串 = 清除默认（上传时回落 bags_upload_config 的 prefix）")
        for bad in ("../etc", "a//b", "..", "x" * 101, "hello world",
                    ".", "a/./b", "中文/目录"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                settings_store._sanitize_settings({"upload_prefix": bad})


class HoldQueueTest(unittest.TestCase):
    """hold()（2026-09-18「取消排队」）：pending 项直接扣住；在传项发取消
    信号（分片边界停，drain 收尾回写 held）；未知 task 返回 None。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pkg = self.root / "pkg"
        self.pkg.mkdir()
        self.qdir = self.root / "queue"
        self.clock = [1_000_000]

    def tearDown(self):
        self._tmp.cleanup()

    def _clock_ms(self):
        return self.clock[0]

    def _queue(self, **kwargs):
        kwargs.setdefault("queue_dir", str(self.qdir))
        kwargs.setdefault("clock_ms", self._clock_ms)
        return uq.UploadQueue(**kwargs)

    def _write_tar(self, bag_name, payload=b"tar-bytes-123"):
        path = self.pkg / (bag_name + ".tar")
        path.write_bytes(payload)
        return path

    def _read_lines(self):
        path = Path(self.qdir) / "upload_queue.jsonl"
        if not path.is_file():
            return []
        return [line for line in path.read_text().splitlines() if line.strip()]

    def test_hold_pending_marks_held_and_worker_skips(self):
        self._write_tar("bag-p")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-p", task_id="t-p")
        rec = queue.hold("t-p")
        self.assertIsNotNone(rec)
        self.assertTrue(rec["held"])
        # held 项 drain 不取（_due_ids_locked 排除 held）。
        uploader = _FakeUploader()
        queue.drain_once(uploader=uploader)
        self.assertEqual(uploader.calls, [])
        self.assertEqual(queue.status()["pending"], 1,
                         "held 项仍是 pending 态（计数含它），只是 worker 不取")

    def test_hold_unknown_task_returns_none(self):
        queue = self._queue()
        self.assertIsNone(queue.hold("t-absent"))

    def test_hold_uploading_signals_cancel_and_drain_lands_held(self):
        self._write_tar("bag-u")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-u", task_id="t-u")

        gate = threading.Event()

        def slow_uploader(package_dir, bag_name):
            # 卡住上传，等 hold 的取消信号落地（Event.wait 确定性唤醒；上界沿用
            # 原 200×0.01s 死等 = 2s，信号永不到达时仍按原语义返回 ok）。
            if queue._cancel_event.wait(timeout=2.0):
                return {"ok": False, "cancelled": True, "error": "已取消",
                        "resume_state": {"upload_id": "up-1",
                                         "parts": [],
                                         "consumed_bytes": 5}}
            return {"ok": True}

        drain_t = threading.Thread(
            target=lambda: queue.drain_once(uploader=slow_uploader))
        drain_t.start()
        # 等 drain 把项置为 uploading。
        for _ in range(200):
            item = [r for r in queue.status()["items"]
                    if r["task_id"] == "t-u"][0]
            if item["state"] == "uploading":
                break
            time.sleep(0.01)
        rec = queue.hold("t-u")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["state"], "uploading",
                         "在传项 hold 返回当前快照（信号已发，回写由 drain 收尾）")
        self.assertTrue(queue._cancel_event.is_set())
        drain_t.join(timeout=5)
        item = [r for r in queue.status()["items"] if r["task_id"] == "t-u"][0]
        self.assertEqual(item["state"], "pending")
        self.assertTrue(item["held"], "drain 收尾把取消项落 held（人工扣住）")
        # 人工续传（enqueue unhold）解扣后 worker 可再取。
        queue.enqueue(str(self.pkg), "bag-u", task_id="t-u", unhold=True)
        uploader = _FakeUploader(default={"ok": True})
        queue.drain_once(uploader=uploader)
        item = [r for r in queue.status()["items"] if r["task_id"] == "t-u"][0]
        self.assertEqual(item["state"], "done", "解扣后正常传完")

    def test_hold_without_task_id_is_noop(self):
        queue = self._queue()
        self.assertIsNone(queue.hold(""))
        self.assertIsNone(queue.hold(None))

    def test_discard_pending_removes_record(self):
        self._write_tar("bag-d")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-d", task_id="t-d")
        removed = queue.discard("t-d")
        self.assertIsNotNone(removed)
        self.assertEqual(removed["task_id"], "t-d")
        self.assertEqual(queue.status()["total"], 0, "记录已从队列删除")
        self.assertEqual(self._read_lines(), [], "持久化文件同步清空（rewrite）")
        # 无此 task / 空 task_id。
        self.assertIsNone(queue.discard("t-absent"))
        self.assertIsNone(queue.discard(""))
        # 删除后再 enqueue = 全新记录（重传走这里）。
        queue.enqueue(str(self.pkg), "bag-d", task_id="t-d")
        self.assertEqual(queue.status()["pending"], 1)

    def test_discard_uploading_removes_after_cancel_boundary(self):
        self._write_tar("bag-du")
        queue = self._queue()
        queue.enqueue(str(self.pkg), "bag-du", task_id="t-du")

        def slow_uploader(package_dir, bag_name):
            # 卡住上传，等 discard 的取消信号落地（Event.wait 确定性唤醒；上界沿用
            # 原 300×0.01s 死等 = 3s，信号永不到达时仍按原语义返回 ok）。
            if queue._cancel_event.wait(timeout=3.0):
                return {"ok": False, "cancelled": True, "error": "已取消",
                        "resume_state": {"upload_id": "up-2",
                                         "parts": [],
                                         "consumed_bytes": 7}}
            return {"ok": True}

        drain_t = threading.Thread(
            target=lambda: queue.drain_once(uploader=slow_uploader))
        drain_t.start()
        for _ in range(200):
            item = [r for r in queue.status()["items"]
                    if r["task_id"] == "t-du"][0]
            if item["state"] == "uploading":
                break
            time.sleep(0.01)
        rec = queue.discard("t-du")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["state"], "uploading",
                         "在传项 discard 返回当前快照（删在 drain 收尾）")
        drain_t.join(timeout=5)
        self.assertEqual(queue.status()["total"], 0,
                         "drain 收尾把 discard 请求的记录删除（不落 pending/held）")
        # discard 登记位已清（不留悬空请求）。
        self.assertEqual(queue._discard_requests, {})

    def test_discard_held_or_failed_or_done_also_removes(self):
        for state, bag, task in (("held", "bag-h", "t-h"),
                                 ("failed", "bag-f", "t-f"),
                                 ("done", "bag-ok", "t-ok")):
            self._write_tar(bag)
            queue = self._queue()
            queue.enqueue(str(self.pkg), bag, task_id=task)
            with queue._lock:
                for r in queue._records.values():
                    if r["task_id"] == task:
                        r["state"] = {"held": uq.STATE_PENDING,
                                      "failed": uq.STATE_FAILED,
                                      "done": uq.STATE_DONE}[state]
                        if state == "held":
                            r["held"] = True
                        break
            removed = queue.discard(task)
            self.assertIsNotNone(removed, state)
            self.assertEqual(queue.status()["total"], 0, state)


if __name__ == "__main__":
    unittest.main()
