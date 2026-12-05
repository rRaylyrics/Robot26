"""GET /mails（直播收发件箱）路由护航。

数据层语义在 test_mail_view.py；这里只钉「路由把 query 递对了、wire 形状没变」：

- ``GET /mails?task_id=&scope=`` 与 ``GET /api/v1/mails?...`` 同一份载荷（两处挂载点
  是历史原因，WebUI 走顶层、MCP/外部模块走 /api/v1）；
- 非法 task_id → 400（与 /logs 同一套白名单，task_id 会成为路径分量）；
- 未指定 task_id → 回落 active_task_id（空闲时如实给 null，不猜）；
- 件数与 wire 上限如实分账（matched/listed/omitted 恒在）。

域函数直测 + 独一份临时根：server 的全局 MAIL_OUTBOX / MAILBOX_ROOT /
RUNS_ROOT 与增量缓存用 mock.patch 指向本类的 TemporaryDirectory——测试套件
共享同一个已 import 的 server 模块，读写真实账本的用例必须自成一册。
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import mail_view  # noqa: E402
import server  # noqa: E402


def _envelope(run, seq):
    return {
        "message_id": f"<{run}-{seq}@cerebellum>",
        "from": "cerebellum:cerebellum", "to": "brain:main",
        "in_reply_to": run, "thread_id": run, "correlation_id": run,
        "event": "progress", "tier": "mid", "summary": "静止",
        "level": 3, "ts_unix_ms": 1_700_000_000_000 + seq,
        "protocol": "xr-mail", "protocol_version": 1,
    }


class MailsEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._root = tempfile.TemporaryDirectory()
        base = Path(cls._root.name)
        cls.runs = base / "runs"
        cls.outbox = base / "cerebellum_mail.jsonl"
        cls.mailbox = base / "cerebellum_mailbox"
        cls.runs.mkdir(parents=True, exist_ok=True)
        (cls.runs / "run-endpoint-a").mkdir(parents=True, exist_ok=True)
        with (cls.runs / "run-endpoint-a" / "monitor_inbox.jsonl").open(
                "w", encoding="utf-8") as f:
            f.write(json.dumps(_envelope("run-endpoint-a", 2)) + "\n")
        with cls.outbox.open("w", encoding="utf-8") as f:
            f.write(json.dumps(_envelope("run-endpoint-a", 2)) + "\n")
            f.write(json.dumps(_envelope("run-endpoint-other", 1)) + "\n")
        cls._patches = [
            mock.patch.object(server, "RUNS_ROOT", str(cls.runs)),
            mock.patch.object(server, "MAIL_OUTBOX", str(cls.outbox)),
            mock.patch.object(server, "MAILBOX_ROOT", str(cls.mailbox)),
            mock.patch.object(server, "_MAIL_VIEW_CACHE", mail_view.JsonlCache()),
        ]
        for patch in cls._patches:
            patch.start()
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._log.stop()
        for patch in cls._patches:
            patch.stop()
        cls._root.cleanup()

    @staticmethod
    def _get(path):
        with urllib.request.urlopen(MailsEndpointTests.base + path, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_top_level_route_returns_both_boxes(self):
        status, payload = self._get("/mails?task_id=run-endpoint-a&scope=run")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["task_id"], "run-endpoint-a")
        self.assertEqual(payload["scope"], "run")
        self.assertEqual(len(payload["out"]), 1)
        self.assertEqual(len(payload["in"]), 1)
        self.assertEqual(payload["out"][0]["direction"], "out")
        self.assertEqual(payload["in"][0]["direction"], "in")
        self.assertEqual(payload["in"][0]["deliveries"], ["cc_self"])
        for box in ("out", "in"):
            self.assertEqual(
                sorted(k for k in payload["sources"][box]
                       if k in ("matched", "listed", "omitted")),
                ["listed", "matched", "omitted"])

    def test_scope_all_widens_the_same_route(self):
        status, payload = self._get("/mails?task_id=run-endpoint-a&scope=all")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["out"]), 2)
        self.assertEqual(payload["sources"]["out"]["matched"], 2)

    def test_api_v1_mount_serves_the_same_payload(self):
        _, top = self._get("/mails?task_id=run-endpoint-a&scope=run")
        _, versioned = self._get("/api/v1/mails?task_id=run-endpoint-a&scope=run")
        self.assertEqual(versioned, top)

    def test_bad_task_id_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/mails?task_id=../../etc/passwd")
        self.assertEqual(ctx.exception.code, 400)

    def test_missing_task_id_falls_back_to_active_task(self):
        with mock.patch.object(server, "_snapshot",
                               lambda: {"active_task_id": "run-endpoint-a"}):
            status, payload = self._get("/mails?scope=run")
        self.assertEqual(status, 200)
        self.assertEqual(payload["task_id"], "run-endpoint-a")
        self.assertEqual(len(payload["out"]), 1)


if __name__ == "__main__":
    unittest.main()
