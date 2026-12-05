"""Mail node P0 tests: durable mailbox, retry queue, and shared vectors."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))

from mail import Mailer, RetryQueue, normalize_envelope  # noqa: E402
from data_sources.mail_store import Mailbox  # noqa: E402

VECTORS = Path(__file__).resolve().parent / "vectors" / "xr-mail-v1.jsonl"


def _load_vectors():
    cases = []
    for line in VECTORS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


class SharedVectorTests(unittest.TestCase):
    """The canonical xr-mail v1 envelope vectors — both hosts must agree."""

    def test_vectors_normalize_and_parse(self):
        for case in _load_vectors():
            with self.subTest(vector=case["name"]):
                out = normalize_envelope(dict(case["input"]))
                expect = case["expect"]
                for key, value in expect.items():
                    if key == "cc_absent":
                        self.assertNotIn("cc", out)
                    elif key == "level_absent":
                        self.assertNotIn("level", out)
                    elif key == "thread_is_nonempty_string":
                        self.assertIsInstance(out["thread_id"], str)
                        self.assertTrue(out["thread_id"])
                    else:
                        self.assertEqual(out.get(key), value, key)


class MailboxTests(unittest.TestCase):
    def test_deliver_list_mark_cur_fetch(self):
        with tempfile.TemporaryDirectory() as root:
            box = Mailbox(root)
            first = normalize_envelope({
                "message_id": "<a@cerebellum>", "from": "cerebellum:inst1",
                "to": "brain:main", "event": "long_memory_update",
                "memory_scope": "demo", "ts_unix_ms": 1000,
            })
            second = normalize_envelope({
                "message_id": "<b@brain>", "from": "brain:main",
                "to": "cerebellum:platform", "event": "long_memory_update",
                "thread_id": "memory:demo", "ts_unix_ms": 2000,
            })
            name_a = box.deliver(first)
            box.deliver(second)
            self.assertEqual([m["message_id"] for m in box.list("new")],
                             ["<a@cerebellum>", "<b@brain>"])
            self.assertEqual(box.list("cur"), [])
            # fetch spans folders and filters by thread/correlation
            self.assertEqual(len(box.fetch()), 2)
            self.assertEqual([m["message_id"]
                              for m in box.fetch(thread_id="memory:demo")],
                             ["<b@brain>"])
            self.assertTrue(box.mark_cur(name_a))
            self.assertEqual([m["message_id"] for m in box.list("new")],
                             ["<b@brain>"])
            self.assertEqual([m["message_id"] for m in box.list("cur")],
                             ["<a@cerebellum>"])
            self.assertFalse(box.mark_cur("../escape.json"))

    def test_torn_entry_does_not_blind_listing(self):
        with tempfile.TemporaryDirectory() as root:
            box = Mailbox(root)
            box.deliver({"message_id": "<ok@x>", "from": "a", "to": "b",
                         "event": "progress", "ts_unix_ms": 1})
            (Path(root) / "new" / "0000000000002_x_broken.json").write_text(
                "{torn", encoding="utf-8")
            self.assertEqual([m["message_id"] for m in box.list("new")],
                             ["<ok@x>"])


class RetryQueueTests(unittest.TestCase):
    def _queue(self, root, poster, **kw):
        kw.setdefault("base_delay_s", 0.01)
        kw.setdefault("max_attempts", 3)
        kw.setdefault("interval_s", 0.01)
        return RetryQueue(root, poster, **kw)

    def test_failed_send_enqueues_and_recovers_after_restart(self):
        attempts = []

        with tempfile.TemporaryDirectory() as root:
            def failing(url, mail):
                attempts.append((url, mail))
                raise OSError("connection refused")

            queue = self._queue(Path(root) / "retry", failing)
            outbox = Path(root) / "out.jsonl"
            mailer = Mailer(str(outbox), "http://127.0.0.1:1/mail", retry=queue)
            # No live recipient: the first POST fails fast (port 1) and the
            # send reports the failure while queueing a durable retry.
            result = mailer.send({"from": "cerebellum:platform",
                                  "to": "brain:main", "event": "task_result",
                                  "task_id": "<req@brain>", "verdict": "error"})
            self.assertTrue(result["status"].startswith("send_failed"))
            self.assertTrue(result["retry_queued"])
            self.assertEqual(queue.pending_count(), 1)
            # cc stays best-effort and is never enqueued
            self.assertEqual(result["cc_status"], [])

            # Simulate process restart: a fresh queue over the same root must
            # resume the pending entry and deliver it once the peer is back.
            delivered = []

            def working(url, mail):
                delivered.append((url, mail))

            time.sleep(0.02)  # let next_at come due
            restarted = self._queue(Path(root) / "retry", working)
            restarted.tick()
            self.assertEqual(restarted.pending_count(), 0)
            self.assertEqual(len(delivered), 1)
            url, mail = delivered[0]
            self.assertEqual(url, "http://127.0.0.1:1/mail")
            self.assertEqual(mail["message_id"], result["mail"]["message_id"])

    def test_backoff_advances_and_entry_dies_after_max_attempts(self):
        calls = []

        def failing(url, mail):
            calls.append(1)
            raise OSError("down")

        with tempfile.TemporaryDirectory() as root:
            queue = self._queue(Path(root) / "retry", failing)
            queue.enqueue("http://127.0.0.1:1/mail", {"message_id": "<x@c>"})
            for expected_pending in (1, 1):
                time.sleep(0.03)
                queue.tick()
                self.assertEqual(queue.pending_count(), expected_pending)
            self.assertEqual(queue.dead_count(), 0)
            time.sleep(0.1)
            queue.tick()
            self.assertEqual(queue.pending_count(), 0)
            self.assertEqual(queue.dead_count(), 1)
            # attempts: initial tick failures (2) + final one = max_attempts
            self.assertEqual(len(calls), 3)

    def test_worker_thread_lifecycle(self):
        delivered = []

        def working(url, mail):
            delivered.append(mail)

        with tempfile.TemporaryDirectory() as root:
            queue = self._queue(Path(root) / "retry", working)
            queue.start()
            queue.start()  # idempotent
            queue.enqueue("http://x/mail", {"message_id": "<w@c>"})
            deadline = time.time() + 5
            while queue.pending_count() and time.time() < deadline:
                time.sleep(0.02)
            queue.stop()
            queue.stop()
            self.assertEqual(queue.pending_count(), 0)
            self.assertEqual(len(delivered), 1)

    def test_success_without_retry_reports_flag_false(self):
        with tempfile.TemporaryDirectory() as root:
            queue = self._queue(Path(root) / "retry", lambda u, m: None)
            mailer = Mailer(str(Path(root) / "out.jsonl"), None, retry=queue)
            result = mailer.send({"from": "a", "to": "b", "event": "progress"})
            self.assertEqual(result["status"], "spooled")
            self.assertFalse(result["retry_queued"])
            self.assertEqual(queue.pending_count(), 0)


class LongMemorySplitTests(unittest.TestCase):
    """The validate/apply split keeps the combined _memory_long_mail byte-identical."""

    def _mail(self, **over):
        base = {
            "message_id": "<req-1@brain>", "from": "brain:main",
            "to": "cerebellum:platform", "event": "long_memory_update",
            "protocol": "xr-mail", "protocol_version": 1,
            "memory_scope": "scope-a", "text": "权威长期记忆正文",
        }
        base.update(over)
        return base

    def test_validate_rejections_match_combined_entry(self):
        import long_memory
        for bad in ({"event": "unknown"}, {"event": "long_memory_update"},
                    self._mail(protocol="other"), self._mail(protocol_version=2),
                    self._mail(memory_scope="../escape"), self._mail(text="  ")):
            combined = long_memory._memory_long_mail(bad)
            rejected = long_memory._memory_long_mail_validate(bad)
            self.assertIsNotNone(rejected)
            self.assertEqual(combined, rejected)

    def test_apply_matches_combined_entry_and_increments_seq(self):
        import long_memory
        with tempfile.TemporaryDirectory() as root:
            original = long_memory.LONG_MEMORY_ROOT
            long_memory.LONG_MEMORY_ROOT = root
            try:
                combined = long_memory._memory_long_mail(self._mail())
                self.assertIsNone(long_memory._memory_long_mail_validate(self._mail()))
                applied = long_memory._memory_long_mail_apply(self._mail())
                # 同一封重发（幂等重写）：seq 续递增，其余键一致
                self.assertEqual(applied[1], 200)
                self.assertEqual(combined[1], 200)
                self.assertEqual(applied[0]["seq"], combined[0]["seq"] + 1)
                for key in ("ok", "message_id", "memory_scope", "scope", "updated_by"):
                    self.assertEqual(applied[0][key], combined[0][key])
            finally:
                long_memory.LONG_MEMORY_ROOT = original


if __name__ == "__main__":
    unittest.main()
