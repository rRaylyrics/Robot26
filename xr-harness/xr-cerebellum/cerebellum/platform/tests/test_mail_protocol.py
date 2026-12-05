"""v1 xr-mail envelope and transport compatibility tests."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))

from mail import MAIL_PROTOCOL, MAIL_PROTOCOL_VERSION, Mailer, normalize_envelope  # noqa: E402


class MailEnvelopeTests(unittest.TestCase):
    def test_normalize_adds_thread_protocol_and_preserves_explicit_identity(self):
        out = normalize_envelope({
            "message_id": " <request@brain> ", "in_reply_to": "<parent@brain>",
            "task_id": "task-1", "from": "brain:main", "to": "cerebellum:platform",
            "event": "long_memory_update", "date": "2026-09-03T00:00:00+08:00",
            "ts_unix_ms": 123,
        })
        self.assertEqual(out["message_id"], "<request@brain>")
        self.assertEqual(out["thread_id"], "<parent@brain>")
        self.assertEqual(out["correlation_id"], "task-1")
        self.assertEqual(out["protocol"], MAIL_PROTOCOL)
        self.assertEqual(out["protocol_version"], MAIL_PROTOCOL_VERSION)
        self.assertEqual(out["date"], "2026-09-03T00:00:00+08:00")
        self.assertEqual(out["ts_unix_ms"], 123)

    def test_non_string_task_id_cannot_break_thread_normalization(self):
        out = normalize_envelope({
            "task_id": 7, "from": "cerebellum:platform", "to": "brain:main",
            "event": "progress",
        })
        self.assertIsInstance(out["thread_id"], str)
        self.assertTrue(out["thread_id"])
        self.assertEqual(out["correlation_id"], "7")

    def test_identity_cc_and_level_are_additive(self):
        # Monitor 方案邮件四件套（2026-09）：昵称/通讯地址、抄送列表、显式等级；
        # 老键 from/to 字符串形状不变，老收件方零感知。
        out = normalize_envelope({
            "from": "cerebellum:inst1", "to": "brain:main", "event": "monitor_alert",
            "from_name": "小脑监视·一号机", "from_addr": "https://10.0.0.1:5006/mail",
            "cc": [{"name": "小脑自留", "address": "self"},
                   {"address": "http://mod.local:9000/mail"},
                   {"name": "没地址"}, "http://other.local/mail"],
            "level": 1,
        })
        self.assertEqual(out["from_name"], "小脑监视·一号机")
        self.assertEqual(out["from_addr"], "https://10.0.0.1:5006/mail")
        self.assertEqual(out["cc"], [
            {"name": "小脑自留", "address": "self"},
            {"name": "http://mod.local:9000/mail",
             "address": "http://mod.local:9000/mail"},
            {"name": "http://other.local/mail",
             "address": "http://other.local/mail"},
        ])
        self.assertEqual(out["level"], 1)

    def test_invalid_cc_and_level_are_dropped(self):
        out = normalize_envelope({
            "from": "a", "to": "b", "event": "progress",
            "cc": [{"name": "只有昵称"}, 42], "level": 9,
        })
        self.assertNotIn("cc", out)
        self.assertNotIn("level", out)
        out = normalize_envelope({"from": "a", "to": "b", "event": "progress",
                                  "level": True, "from_name": "  "})
        self.assertNotIn("level", out)
        self.assertNotIn("from_name", out)


class MailTransportTests(unittest.TestCase):
    def test_send_posts_protocol_header_and_spools_same_envelope(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received.append((self.headers.get("X-XR-Mail-Protocol"), json.loads(self.rfile.read(length))))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as root:
                outbox = Path(root) / "mail.jsonl"
                url = f"http://127.0.0.1:{httpd.server_address[1]}/mail"
                result = Mailer(str(outbox), url).send({
                    "from": "cerebellum:platform", "to": "brain:main",
                    "event": "task_result", "task_id": "run-1",
                })
                self.assertEqual(result["status"], "sent")
                self.assertEqual(len(received), 1)
                header, remote = received[0]
                self.assertEqual(header, "xr-mail/1")
                self.assertEqual(remote["protocol"], "xr-mail")
                self.assertEqual(remote["thread_id"], "run-1")
                self.assertEqual(json.loads(outbox.read_text(encoding="utf-8"))["message_id"], remote["message_id"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


    def test_cc_self_files_local_inbox_and_cc_post_reaches_module(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        module_url = f"http://127.0.0.1:{httpd.server_address[1]}/mail"
        try:
            with tempfile.TemporaryDirectory() as root:
                outbox = Path(root) / "mail.jsonl"
                inbox = Path(root) / "monitor_inbox.jsonl"
                self_addr = "https://self.local:5006/mail"
                mailer = Mailer(str(outbox), None,
                                self_inbox=str(inbox), self_addr=self_addr)
                result = mailer.send({
                    "from": "cerebellum:inst1", "to": "brain:main",
                    "event": "progress", "tier": "mid", "level": 3,
                    "summary": "阶段性观察", "task_id": "run-2",
                    "cc": [{"name": "小脑自留", "address": "self"},
                           {"name": "外部模块", "address": module_url}],
                })
                self.assertEqual(result["status"], "spooled")
                statuses = {c["address"]: c["status"]
                            for c in result["cc_status"]}
                self.assertEqual(statuses["self"], "filed")
                self.assertEqual(statuses[module_url], "sent")
                # 自留信箱 = 与 outbox 同一枚盖章信封（message_id 一致）——
                # watcher 读的就是被抄送方收到的原件。
                filed = json.loads(inbox.read_text(encoding="utf-8"))
                posted = result["mail"]
                self.assertEqual(filed["message_id"], posted["message_id"])
                self.assertEqual(filed["summary"], "阶段性观察")
                self.assertEqual(received[0]["message_id"], posted["message_id"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_cc_failure_never_raises_and_own_address_matches_self_addr(self):
        with tempfile.TemporaryDirectory() as root:
            inbox = Path(root) / "inbox.jsonl"
            mailer = Mailer(str(Path(root) / "out.jsonl"), None,
                            self_inbox=str(inbox),
                            self_addr="https://me.local:5006/mail")
            result = mailer.send({
                "from": "a", "to": "b", "event": "monitor_alert", "level": 1,
                "cc": [{"name": "自己", "address": "https://me.local:5006/mail"},
                       {"name": "挂掉的模块",
                        "address": "http://127.0.0.1:1/mail"}],
            })
            statuses = {c["name"]: c["status"] for c in result["cc_status"]}
            self.assertEqual(statuses["自己"], "filed")
            self.assertTrue(statuses["挂掉的模块"].startswith("send_failed"))


if __name__ == "__main__":
    unittest.main()
