"""JSON gzip 响应（2026-09-16）：>4KB 且客户端声明 Accept-Encoding: gzip 才压。

背景：网页日传输 5.7GB 里 JSON 轮询（系统监视 series 单次 600-700KB × 5s
轮询）占 5.5GB。收口在 response_mixin._send，全端点统一生效。

钉的行为：
- 带 Accept-Encoding: gzip 的大响应 → Content-Encoding: gzip + 解压后等于原 JSON；
- 小响应（≤4KB）不压（头开销不划算）；
- 不声明 gzip 的客户端（urllib/旧脚本）拿原样字节——零破坏。
"""

import gzip
import json
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402


class GzipResponseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def _get(self, path, accept_gzip):
        req = urllib.request.Request(self.base + path)
        if accept_gzip:
            req.add_header("Accept-Encoding", "gzip")
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.headers.get("Content-Encoding"), raw

    def test_big_response_gzipped_when_client_asks(self):
        # 测试机历史为空 → patch 一个 >4KB 的 /tasks 载荷触发阈值。
        from unittest import mock
        big = {"tasks": [{"pad": "A" * 20000}]}
        with mock.patch.object(server, "_tasks_payload", return_value=big):
            enc, raw = self._get("/cerebellum/tasks", True)
        self.assertEqual(enc, "gzip")
        payload = json.loads(gzip.decompress(raw))
        self.assertEqual(payload, big)

    def test_small_response_not_gzipped(self):
        enc, raw = self._get("/cerebellum/healthz", True)
        self.assertIsNone(enc)
        payload = json.loads(raw)
        self.assertIn("ok", payload)

    def test_legacy_client_gets_plain_body(self):
        from unittest import mock
        big = {"tasks": [{"pad": "A" * 20000}]}
        with mock.patch.object(server, "_tasks_payload", return_value=big):
            enc, raw = self._get("/cerebellum/tasks", False)
        self.assertIsNone(enc)
        payload = json.loads(raw)
        self.assertEqual(payload, big)


if __name__ == "__main__":
    unittest.main()
