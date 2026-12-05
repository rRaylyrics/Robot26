"""大脑反向代理护航（/xbrain/* 同源接入大脑对话服务、/xbrain-ctl/* 接拉起器）。

Run:  python3 -m unittest tests.test_brain_proxy -v   (from cerebellum/platform/)

手法同 test_http_range.py：真平台 Handler + 随机端口回环监听，上游另起一台
同样的 ThreadingHTTPServer 当大脑夹具（记录每个请求的 method/path/headers/body，
按路径回固定应答或 close 定界流）。逐条钉：

1. 路由与前缀剥离：/xbrain/events?x=1 → 上游 /events?x=1；裸 /xbrain → /；
   /xbrain-ctl/* 走拉起器目标同一套剥离规则；
2. 鉴权注入：客户端没带 Authorization 时补 env/文件解析出的 Bearer，带了一律
   透传不覆盖；无 token 可解析 = 不加头（大脑可能开放跑）；
3. POST body 与 Content-Length 原样上行，响应 JSON 透传；
4. 无 Content-Length 的流式应答（SSE 形态）→ 代理不发 Content-Length、close
   定界原样转发字节（self.close_connection=True 是任务书钦定的 HTTP/1.0
   语义路径）；
5. 回源拒连 → 502 {"ok": False, "error": "<大脑服务|大脑拉起器> 不可达:..."}；
6. https 回源自签证书可通：HTTPSConnection 派发带 unverified context（mock
   接线钉）+ openssl 现签证书的真握手端到端（openssl 缺席自动 skip）；
7. 纯函数件：_brain_proxy_target 路径映射矩阵、_brain_token 的
   env > env 文件 > 默认候选 优先级与惰性缓存。

逐用例复位 _BRAIN_TOKEN_CACHE（惰性一次性缓存）并重绑 _BRAIN_TOKEN_FILES_DEFAULT，
保证本机 /data、/home 下真实 token 文件绝不泄漏进断言。
"""

from __future__ import annotations

import http.client
import io
import json
import os
import os.path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent

# env 重定向必须在 import server 之前生效（runs/recordings root 常量 import 时求值）。
_ROOTS = tempfile.TemporaryDirectory()
os.environ["CEREBELLUM_RUNS_ROOT"] = str(Path(_ROOTS.name) / "runs")
os.environ["CEREBELLUM_RECORDINGS_ROOT"] = str(Path(_ROOTS.name) / "packages")

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402
from client.http_api import create_server  # noqa: E402


class WebDistResolutionTests(unittest.TestCase):
    """Static serving survives a stale/empty Docker bind mount."""

    def test_uses_persistent_fallback_when_configured_mount_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html>xr</html>", encoding="utf-8")
            with mock.patch.object(server, "WEB_DIST", str(root / "empty")), \
                    mock.patch.object(server, "WEB_DIST_FALLBACKS", (str(root),)):
                self.assertEqual(server._web_dist_root(), os.path.realpath(root))


class _UpstreamState:
    """大脑夹具的请求台账（跨 handler 线程共享，append 即可）。"""

    requests = []


class _UpstreamHandler(BaseHTTPRequestHandler):
    """大脑夹具：记录请求，按路径回固定应答；/stream 回 close 定界 SSE 形态。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        _UpstreamState.requests.append({
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "host_values": self.headers.get_all("Host") or [],
            "body": body,
        })
        if self.path.startswith("/?bootstrap=1"):
            if "token=current-launch" in self.path:
                self.send_response(303)
                self.send_header("Location", "./")
                self.send_header("Set-Cookie", "dsh-auth=fixture; Path=/; HttpOnly")
            elif self.headers.get("Cookie") == "dsh-auth=fixture":
                self.send_response(200)
            else:
                self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/stream"):
            # 无 Content-Length + Connection: close：body 以连接关闭定界，
            # 模拟大脑 /events 的 SSE 常驻流（这里发两行即关）。
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"data: one\n\n")
            self.wfile.flush()
            self.wfile.write(b"data: two\n\n")
            self.wfile.flush()
            return
        if self.path == "/":
            # The v2 public launcher serves its finite HTML shell at root and
            # commonly uses chunked/close-delimited transfer.  The platform
            # must buffer this one document so /xxrh can rewrite its mount.
            payload = (
                b'<html><head><base href="/">'
                b'<link rel="icon" href="/xr/favicon.svg"></head>'
                b'<body>XR-Harness</body></html>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "dsh-auth=fixture; Path=/; HttpOnly")
            self.send_header("Location", "/")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(payload)
            self.wfile.flush()
            return
        payload = json.dumps({
            "ok": True, "upstream": True, "echo": self.path,
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        # 上游自发的 CORS 头必须被代理换成平台自己的（断言见用例 4）。
        self.send_header("Access-Control-Allow-Origin", "http://upstream.invalid")
        self.send_header("X-Upstream-Marker", "brain-fixture")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _handle
    do_POST = _handle


class BrainProxyHttpTests(unittest.TestCase):
    """真 Handler 对真夹具的端到端代理行为。"""

    @classmethod
    def setUpClass(cls):
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        cls.httpd = create_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        cls.upstream_base = f"http://127.0.0.1:{cls.upstream.server_address[1]}"
        cls.upstream_thread = threading.Thread(
            target=cls.upstream.serve_forever, daemon=True)
        cls.upstream_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.upstream.shutdown()
        cls.upstream.server_close()
        cls.upstream_thread.join(timeout=5)
        cls._log.stop()

    def setUp(self):
        _UpstreamState.requests.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # token 缓存逐用例复位（惰性一次性解析）；默认文件候选重绑进临时目录
        # 的不存在路径——本机真实 /data、/home 下的 token 不影响断言。
        server._BRAIN_TOKEN_CACHE.update(resolved=False, value="")
        self._files = mock.patch.object(server, "_BRAIN_TOKEN_FILES_DEFAULT", (
            str(Path(self.tmp.name) / "no-such-brain-token"),
            str(Path(self.tmp.name) / "no-such-brain-token-2"),
        ))
        self._files.start()
        self.addCleanup(self._files.stop)
        # 回源目标逐用例指向大脑夹具（env 逐请求解析，热改生效）。
        self._env = mock.patch.dict(os.environ, {
            "CEREBELLUM_BRAIN_URL": self.upstream_base,
            "CEREBELLUM_BRAIN_CTL_URL": self.upstream_base,
            "CEREBELLUM_XRH_HARNESS_URL": self.upstream_base,
            "CEREBELLUM_XRH_PUBLIC_ORIGIN": "",
            "CEREBELLUM_XRH_LAUNCH_LOG": "",
            "CEREBELLUM_BRAIN_TOKEN": "",
            "CEREBELLUM_BRAIN_TOKEN_FILE": "",
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def _set_token(self, value):
        os.environ["CEREBELLUM_BRAIN_TOKEN"] = value
        server._BRAIN_TOKEN_CACHE.update(resolved=False, value="")

    def _raw(self, method, path, body=None, headers=None):
        """http.client 裸客户端（urllib 会吞掉部分头细节；断言 Content-Length
        有无与 Authorization 透传都要裸通道）。返回 (status, headers, body)。"""
        host, port = self.base.split("://", 1)[1].rsplit(":", 1)
        conn = http.client.HTTPConnection(host, int(port), timeout=10)
        conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        payload = resp.read()
        result = (resp.status, dict(resp.getheaders()), payload)
        conn.close()
        return result

    # ── 1. 路径剥离 + query 原样 ──

    def test_managed_harness_bootstraps_without_a_browser_token(self):
        log = Path(self.tmp.name) / "harness.log"
        log.write_text(f"dsh web: {self.upstream_base}/?token=old-launch\n"
                       f"dsh web: {self.upstream_base}/?token=current-launch\n")
        os.environ["CEREBELLUM_XRH_LAUNCH_LOG"] = str(log)
        status, headers, _ = self._raw("GET", "/xxrh/?bootstrap=1")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/xxrh/")
        self.assertIn("Path=/xxrh/", headers["Set-Cookie"])
        self.assertNotIn("current-launch", str(headers))
        self.assertEqual(_UpstreamState.requests[-1]["path"],
                         "/?bootstrap=1&token=current-launch")
        before = len(_UpstreamState.requests)
        status, _, _ = self._raw("GET", "/xxrh/?bootstrap=1", headers={"Cookie": "dsh-auth=fixture"})
        self.assertEqual(status, 200)
        self.assertEqual(len(_UpstreamState.requests), before + 1)
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/?bootstrap=1")

    def test_managed_harness_keeps_explicit_login_and_api_requests(self):
        log = Path(self.tmp.name) / "harness.log"
        log.write_text(f"dsh web: {self.upstream_base}/?token=current-launch\n")
        os.environ["CEREBELLUM_XRH_LAUNCH_LOG"] = str(log)
        status, _, _ = self._raw("GET", "/xxrh/?bootstrap=1&token=operator-token")
        self.assertEqual(status, 401)
        self.assertEqual(len(_UpstreamState.requests), 1)
        self._raw("POST", "/xxrh/api/session/list", body=b"{}")
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/api/session/list")

    def test_get_strips_prefix_and_keeps_query(self):
        status, headers, body = self._raw("GET", "/xbrain/events?session=abc")
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["method"], "GET")
        self.assertEqual(_UpstreamState.requests[-1]["path"],
                         "/events?session=abc")
        self.assertTrue(json.loads(body)["ok"])
        # 上游普通应答带 Content-Length → 代理读满后重发，字节原样。
        self.assertIn("Content-Length", headers)
        self.assertEqual(int(headers["Content-Length"]), len(body))

    def test_bare_xbrain_maps_to_root(self):
        status, _, _ = self._raw("GET", "/xbrain")
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/")

    def test_xbrain_trailing_slash_also_maps_to_root(self):
        status, _, _ = self._raw("GET", "/xbrain/")
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/")

    def test_xbrain_ctl_strips_its_own_prefix(self):
        status, _, _ = self._raw("GET", "/xbrain-ctl/status")
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/status")
        status, _, _ = self._raw("POST", "/xbrain-ctl")
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/")

    def test_xrh_root_rewrites_close_delimited_html_and_cookie_scope(self):
        status, headers, body = self._raw("GET", "/xxrh")
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["path"], "/")
        html = body.decode("utf-8")
        self.assertIn('<base href="/xxrh/">', html)
        self.assertIn('href="/xxrh/xr/favicon.svg"', html)
        self.assertIn("__DSH_BASE_PATH__='/xxrh'", html)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        self.assertEqual(headers["Location"], "/xxrh/")
        self.assertIn("Path=/xxrh/", headers["Set-Cookie"])

    def test_xrh_api_path_is_stripped_and_has_no_brain_bearer(self):
        body = b'{"type":"client-request"}'
        status, _, payload = self._raw(
            "POST", "/xxrh/api/session/create", body=body,
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        seen = _UpstreamState.requests[-1]
        self.assertEqual(seen["path"], "/api/session/create")
        self.assertEqual(seen["body"], body)
        self.assertNotIn("authorization", seen["headers"])
        self.assertTrue(json.loads(payload)["ok"])

    # ── 1b. Opt-in public authority for the local DSH companion ──

    def _public(self, value="http://127.0.0.1:5006"):
        return mock.patch.dict(os.environ, {
            "CEREBELLUM_XRH_PUBLIC_ORIGIN": value,
        })

    def test_xrh_public_authority_forwards_exact_host_once_and_cookies(self):
        cookie = "dsh-auth=fixture; Path=/"
        with self._public():
            status, headers, _ = self._raw(
                "GET", "/xxrh/health",
                headers={"Host": "127.0.0.1:5006",
                         "Origin": "http://127.0.0.1:5006",
                         "Cookie": cookie})
        self.assertEqual(status, 200)
        seen = _UpstreamState.requests[-1]
        self.assertEqual(seen["host_values"], ["127.0.0.1:5006"])
        self.assertEqual(seen["headers"]["host"], "127.0.0.1:5006")
        self.assertEqual(seen["headers"]["origin"], "http://127.0.0.1:5006")
        self.assertEqual(seen["headers"]["cookie"], cookie)
        # The upstream cookie is still rewritten into the /xxrh mount.
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertNotIn("Set-Cookie", headers)

    def test_xrh_public_authority_accepts_absent_origin(self):
        with self._public():
            status, _, _ = self._raw(
                "GET", "/xxrh/health", headers={"Host": "127.0.0.1:5006"})
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["host_values"],
                         ["127.0.0.1:5006"])

    def test_xrh_public_authority_rejects_cross_origin(self):
        with self._public():
            status, _, body = self._raw(
                "GET", "/xxrh/health",
                headers={"Host": "127.0.0.1:5006",
                         "Origin": "http://127.0.0.1:5007"})
        self.assertEqual(status, 403)
        self.assertFalse(json.loads(body)["ok"])
        self.assertEqual(_UpstreamState.requests, [])

    def test_xrh_public_authority_rejects_host_mismatch(self):
        with self._public():
            status, _, _ = self._raw(
                "GET", "/xxrh/health",
                headers={"Host": "127.0.0.1:5007",
                         "Origin": "http://127.0.0.1:5006"})
        self.assertEqual(status, 403)
        self.assertEqual(_UpstreamState.requests, [])

    def test_xrh_public_authority_rejects_non_loopback_config(self):
        with self._public("http://10.0.0.9:5006"):
            status, _, body = self._raw(
                "GET", "/xxrh/health", headers={"Host": "127.0.0.1:5006"})
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(body)["ok"])
        self.assertEqual(_UpstreamState.requests, [])

    def test_xrh_public_authority_is_opt_in_and_leaves_xbrain_alone(self):
        # Disabled: legacy upstream Host is unchanged even if the browser sends
        # the public Host/Origin pair.
        with self._public(""):
            status, _, _ = self._raw(
                "GET", "/xxrh/health",
                headers={"Host": "127.0.0.1:5006",
                         "Origin": "http://127.0.0.1:5006"})
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["headers"]["host"],
                         self.upstream_base.split("://", 1)[1])
        # Enabled for /xxrh must not alter /xbrain routing or Host.
        with self._public():
            status, _, _ = self._raw(
                "GET", "/xbrain/health",
                headers={"Host": "127.0.0.1:5006",
                         "Origin": "http://127.0.0.1:5006"})
        self.assertEqual(status, 200)
        self.assertEqual(_UpstreamState.requests[-1]["headers"]["host"],
                         self.upstream_base.split("://", 1)[1])

    def test_unrelated_path_is_not_intercepted(self):
        status, _, body = self._raw("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertIn("ok", json.loads(body))
        self.assertEqual(_UpstreamState.requests, [])

    # ── 2. 鉴权注入 ──

    def test_bearer_injected_when_client_sends_none(self):
        self._set_token("tok-env-1")
        self._raw("GET", "/xbrain/health")
        self.assertEqual(_UpstreamState.requests[-1]["headers"].get(
            "authorization"), "Bearer tok-env-1")

    def test_client_authorization_is_never_overwritten(self):
        self._set_token("tok-env-1")
        self._raw("GET", "/xbrain/health",
                  headers={"Authorization": "Bearer client-one"})
        self.assertEqual(_UpstreamState.requests[-1]["headers"].get(
            "authorization"), "Bearer client-one")

    def test_no_token_resolved_sends_no_authorization(self):
        self._raw("GET", "/xbrain/health")
        self.assertNotIn("authorization", _UpstreamState.requests[-1]["headers"])

    def test_ctl_requests_get_no_injection(self):
        # 拉起器链路不在鉴权注入纪律内：即使 token 已解析也不补头。
        self._set_token("tok-env-1")
        self._raw("GET", "/xbrain-ctl/status")
        self.assertNotIn("authorization", _UpstreamState.requests[-1]["headers"])

    def test_token_resolved_from_env_file(self):
        token_file = Path(self.tmp.name) / "brain-token"
        token_file.write_text("  tok-from-file\n", encoding="utf-8")
        os.environ["CEREBELLUM_BRAIN_TOKEN_FILE"] = str(token_file)
        server._BRAIN_TOKEN_CACHE.update(resolved=False, value="")
        self._raw("GET", "/xbrain/health")
        self.assertEqual(_UpstreamState.requests[-1]["headers"].get(
            "authorization"), "Bearer tok-from-file")

    # ── 3. POST body 上行 + JSON 透传 ──

    def test_post_body_forwarded_with_content_length(self):
        body = json.dumps({"text": "/stop"}).encode()
        status, headers, payload = self._raw(
            "POST", "/xbrain/chat", body=body,
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        seen = _UpstreamState.requests[-1]
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["path"], "/chat")
        self.assertEqual(seen["body"], body)
        self.assertEqual(seen["headers"].get("content-length"), str(len(body)))
        self.assertEqual(seen["headers"].get("content-type"), "application/json")
        self.assertTrue(json.loads(payload)["ok"])

    # ── 4. 流式应答（无 Content-Length）与响应头过滤 ──

    def test_streaming_body_close_delimited_without_content_length(self):
        status, headers, body = self._raw("GET", "/xbrain/stream")
        self.assertEqual(status, 200)
        self.assertNotIn("Content-Length", headers)
        self.assertEqual(body, b"data: one\n\ndata: two\n\n")

    def test_response_header_filtering(self):
        status, headers, body = self._raw("GET", "/xbrain/health")
        self.assertEqual(status, 200)
        # 平台自发的 CORS 顶掉上游的（单值、且不是上游那台）。
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        # 业务头透传。
        self.assertEqual(headers.get("X-Upstream-Marker"), "brain-fixture")
        self.assertTrue(json.loads(body)["upstream"])

    # ── 5. 回源不可达 → 502 ──

    def _dead_port(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        return port

    def test_managed_harness_refusal_is_502(self):
        os.environ["CEREBELLUM_XRH_HARNESS_URL"] = f"http://127.0.0.1:{self._dead_port()}"
        status, _, body = self._raw("GET", "/xxrh/health")
        self.assertEqual(status, 502)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertIn("XR-Harness", payload["error"])
        self.assertIn("不可达", payload["error"])

    def test_brain_refusal_is_502_with_label(self):
        os.environ["CEREBELLUM_BRAIN_URL"] = f"http://127.0.0.1:{self._dead_port()}"
        status, _, body = self._raw("GET", "/xbrain/health")
        self.assertEqual(status, 502)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertIn("大脑服务", payload["error"])
        self.assertIn("不可达", payload["error"])

    def test_ctl_refusal_is_502_with_label(self):
        os.environ["CEREBELLUM_BRAIN_CTL_URL"] = (
            f"http://127.0.0.1:{self._dead_port()}")
        status, _, body = self._raw("POST", "/xbrain-ctl/start")
        self.assertEqual(status, 502)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertIn("大脑拉起器", payload["error"])
        self.assertIn("不可达", payload["error"])

    # ── 6. https 回源：自签证书必须能通（unverified-context TLS 客户端）──

    def test_https_scheme_dispatches_unverified_tls_client(self):
        """https 目标走 HTTPSConnection + 不校验上下文（内网自签部署面；
        mock 只钉接线，真实握手见下一条 openssl 夹具）。"""
        os.environ["CEREBELLUM_BRAIN_URL"] = f"https://127.0.0.1:{self._dead_port()}"
        captured = {}

        def fake_https(host, port, timeout=0, **kwargs):
            captured.update(kwargs)
            raise OSError("fixture: no real https upstream")

        with mock.patch.object(server.http.client, "HTTPSConnection",
                               side_effect=fake_https):
            status, _, body = self._raw("GET", "/xbrain/health")
        self.assertEqual(status, 502)
        self.assertIn("大脑服务", json.loads(body)["error"])
        context = captured.get("context")
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)

    @unittest.skipUnless(shutil.which("openssl"), "openssl 不在场，跳过真自签回源")
    def test_https_self_signed_upstream_roundtrip(self):
        """openssl 现签一张自签证书起真 https 大脑夹具：代理必须完成握手并
        原样拿到应答（http 与 https 两种回源形态由此都有端到端护航）。"""
        cert = Path(self.tmp.name) / "cert.pem"
        key = Path(self.tmp.name) / "key.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ], check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        tls_upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        tls_upstream.socket = context.wrap_socket(
            tls_upstream.socket, server_side=True)
        thread = threading.Thread(target=tls_upstream.serve_forever, daemon=True)
        thread.start()
        try:
            os.environ["CEREBELLUM_BRAIN_URL"] = (
                f"https://127.0.0.1:{tls_upstream.server_address[1]}")
            status, _, body = self._raw("GET", "/xbrain/health?tls=1")
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["ok"])
            self.assertEqual(_UpstreamState.requests[-1]["path"], "/health?tls=1")
        finally:
            tls_upstream.shutdown()
            tls_upstream.server_close()
            thread.join(timeout=5)


class _FakeWsSocket:
    def __init__(self, response):
        self.response = response
        self.sent = b""
        self.closed = False

    def settimeout(self, _value):
        pass

    def sendall(self, data):
        self.sent += data

    def recv(self, _size):
        if self.response:
            data, self.response = self.response, b""
            return data
        return b""

    def shutdown(self, *_args):
        pass

    def close(self):
        self.closed = True


class _FakeWsHandler:
    def __init__(self, headers):
        message = Message()
        for key, value in headers.items():
            message[key] = value
        self.headers = message
        self.rfile = io.BytesIO()
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.status = None
        self.payload = None
        self.logs = []

    def _send(self, status, payload):
        self.status = status
        self.payload = payload

    def log_request(self, *args):
        self.logs.append(args)


class XrhWebSocketPublicAuthorityTests(unittest.TestCase):
    """The WS relay must use the same validated public authority as HTTP."""

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {
            "CEREBELLUM_XRH_HARNESS_URL": "http://127.0.0.1:5999",
            "CEREBELLUM_XRH_PUBLIC_ORIGIN": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _handler(self, origin="http://127.0.0.1:5006"):
        headers = {
            "Host": "127.0.0.1:5006",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": "fixture-key",
            "Sec-WebSocket-Version": "13",
            "Origin": origin,
            "Cookie": "dsh-auth=fixture",
        }
        return _FakeWsHandler(headers)

    def _response(self):
        return (b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")

    def test_ws_forwards_public_host_once_and_cookie(self):
        os.environ["CEREBELLUM_XRH_PUBLIC_ORIGIN"] = "http://127.0.0.1:5006"
        fake = _FakeWsSocket(self._response())
        handler = self._handler()
        with mock.patch.object(server.socket, "create_connection",
                               return_value=fake):
            self.assertTrue(server._xrh_ws_relay(
                handler, "/xxrh/api/remote.mux", ""))
        self.assertIsNone(handler.status)
        self.assertEqual(fake.sent.count(b"Host:"), 1)
        self.assertIn(b"Host: 127.0.0.1:5006\r\n", fake.sent)
        self.assertIn(b"Origin: http://127.0.0.1:5006\r\n", fake.sent)
        self.assertIn(b"Cookie: dsh-auth=fixture\r\n", fake.sent)

    def test_ws_rejects_cross_origin_before_dial(self):
        os.environ["CEREBELLUM_XRH_PUBLIC_ORIGIN"] = "http://127.0.0.1:5006"
        handler = self._handler(origin="http://127.0.0.1:5007")
        with mock.patch.object(server.socket, "create_connection",
                               side_effect=AssertionError("must not dial")):
            self.assertTrue(server._xrh_ws_relay(
                handler, "/xxrh/api/remote.mux", ""))
        self.assertEqual(handler.status, 403)

    def test_ws_legacy_host_when_opt_in_disabled(self):
        fake = _FakeWsSocket(self._response())
        handler = self._handler()
        with mock.patch.object(server.socket, "create_connection",
                               return_value=fake):
            self.assertTrue(server._xrh_ws_relay(
                handler, "/xxrh/api/remote.mux", ""))
        self.assertEqual(fake.sent.count(b"Host:"), 1)
        self.assertIn(b"Host: 127.0.0.1:5999\r\n", fake.sent)


class BrainProxyHelperTests(unittest.TestCase):
    """纯函数件：路径映射矩阵与 token 解析链（不起任何 socket）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        server._BRAIN_TOKEN_CACHE.update(resolved=False, value="")
        self._files = mock.patch.object(server, "_BRAIN_TOKEN_FILES_DEFAULT", (
            str(Path(self.tmp.name) / "default-a"),
            str(Path(self.tmp.name) / "default-b"),
        ))
        self._files.start()
        self.addCleanup(self._files.stop)
        self._env = mock.patch.dict(os.environ, {
            "CEREBELLUM_BRAIN_URL": "",
            "CEREBELLUM_BRAIN_CTL_URL": "",
            "CEREBELLUM_XRH_HARNESS_URL": "",
            "CEREBELLUM_XRH_BRIDGE_URL": "",
            "CEREBELLUM_BRAIN_TOKEN": "",
            "CEREBELLUM_BRAIN_TOKEN_FILE": "",
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def tearDown(self):
        server._BRAIN_TOKEN_CACHE.update(resolved=False, value="")

    def test_target_path_mapping(self):
        cases = {
            "/xbrain": ("brain", "/"),
            "/xbrain/": ("brain", "/"),
            "/xbrain/events": ("brain", "/events"),
            "/xbrain/a/b/c": ("brain", "/a/b/c"),
            "/xbrain-ctl": ("ctl", "/"),
            "/xbrain-ctl/start": ("ctl", "/start"),
            "/xxrh": ("xrh", "/"),
            "/xxrh/": ("xrh", "/"),
            "/xxrh/api/session/create": ("xrh", "/api/session/create"),
        }
        for path, (side, upstream_path) in cases.items():
            routed = server._brain_proxy_target(path)
            self.assertIsNotNone(routed, path)
            base, mapped, label, inject_auth = routed
            self.assertEqual(mapped, upstream_path, path)
            if side == "brain":
                self.assertEqual(base, server.BRAIN_URL_DEFAULT)
                self.assertEqual(label, "大脑服务")
                self.assertTrue(inject_auth)
            elif side == "ctl":
                self.assertEqual(base, server.BRAIN_CTL_URL_DEFAULT)
                self.assertEqual(label, "大脑拉起器")
                self.assertFalse(inject_auth)
            else:
                self.assertEqual(base, server.XRH_HARNESS_URL_DEFAULT)
                self.assertEqual(label, "XR-Harness")
                self.assertFalse(inject_auth)

    def test_target_rejects_unrelated_paths(self):
        for path in ("/healthz", "/xbrainx", "/xbrains", "/xbrain-evil",
                     "/xbrain-ctlx", "/xxrhx", "/"):
            self.assertIsNone(server._brain_proxy_target(path), path)

    def test_target_reads_env_overrides_per_call(self):
        os.environ["CEREBELLUM_BRAIN_URL"] = "http://10.0.0.9:5058"
        os.environ["CEREBELLUM_BRAIN_CTL_URL"] = "http://10.0.0.9:5059"
        self.assertEqual(server._brain_proxy_target("/xbrain")[0],
                         "http://10.0.0.9:5058")
        self.assertEqual(server._brain_proxy_target("/xbrain-ctl")[0],
                         "http://10.0.0.9:5059")
        os.environ["CEREBELLUM_XRH_HARNESS_URL"] = "http://10.0.0.9:5007"
        self.assertEqual(server._brain_proxy_target("/xxrh")[0],
                         "http://10.0.0.9:5007")

    def test_xrh_html_rewriter_is_idempotent_and_mount_scoped(self):
        source = (
            b'<base href="/">'
            b'<link rel="preload" href="/plugins/??@deepseek-ai/dsh-client-modules/client.js">'
            b'<script src="/plugins/??@deepseek-ai/dsh-client-modules/client.js"></script>'
            b'<a href="/xr/x">x</a>'
        )
        once = server._rewrite_xrh_html(source)
        twice = server._rewrite_xrh_html(once)
        self.assertIn(b'<base href="/xxrh/">', once)
        self.assertIn(b'href="/xxrh/plugins/??@deepseek-ai/dsh-client-modules/client.js"', once)
        self.assertIn(b'src="/xxrh/plugins/??@deepseek-ai/dsh-client-modules/client.js"', once)
        self.assertIn(b'href="/xxrh/xr/x"', once)
        self.assertEqual(once, twice)

    def test_xrh_replaces_launcher_root_prefix_before_client_boot(self):
        source = (
            b'<html><head><script>window.__DSH_TRANSPORT__={ownsHost:true};'
            b'window.__DSH_BASE_PATH__=""</script>'
            b'<script type="module" src="./assets/main.js"></script></head></html>'
        )
        rewritten = server._rewrite_xrh_html(source)
        self.assertNotIn(b'window.__DSH_BASE_PATH__=""', rewritten)
        self.assertIn(b"window.__DSH_BASE_PATH__='/xxrh'", rewritten)
        self.assertLess(rewritten.index(b"__DSH_BASE_PATH__='/xxrh'"),
                        rewritten.index(b'type="module"'))
        self.assertIn(b'window.__DSH_TRANSPORT__={ownsHost:true}', rewritten)
        meter = b'<script src="/xr-visit-telemetry.js"></script>'
        self.assertLess(rewritten.index(meter), rewritten.index(b'type="module"'))
        self.assertEqual(rewritten.count(meter), 1)
        self.assertEqual(rewritten, server._rewrite_xrh_html(rewritten))

    def test_xrh_response_header_rewriter_only_changes_root_scopes(self):
        self.assertEqual(server._rewrite_xrh_response_header("Location", "./"), "/xxrh/")
        self.assertEqual(server._rewrite_xrh_response_header("Location", "/"), "/xxrh/")
        self.assertEqual(server._rewrite_xrh_response_header("Location", "/xxrh/ok"), "/xxrh/ok")
        self.assertEqual(
            server._rewrite_xrh_response_header("Set-Cookie", "a=b; Path=/; HttpOnly"),
            "a=b; Path=/xxrh/; HttpOnly",
        )

    def test_token_env_wins_over_file(self):
        token_file = Path(self.tmp.name) / "default-a"
        token_file.write_text("tok-file", encoding="utf-8")
        os.environ["CEREBELLUM_BRAIN_TOKEN"] = "tok-env"
        self.assertEqual(server._brain_token(), "tok-env")

    def test_token_env_file_beats_default_candidates(self):
        env_file = Path(self.tmp.name) / "custom"
        env_file.write_text("tok-custom-env-file", encoding="utf-8")
        default = Path(self.tmp.name) / "default-a"
        default.write_text("tok-default-a", encoding="utf-8")
        os.environ["CEREBELLUM_BRAIN_TOKEN_FILE"] = str(env_file)
        self.assertEqual(server._brain_token(), "tok-custom-env-file")

    def test_token_first_existing_nonempty_default_wins_and_strips(self):
        Path(self.tmp.name, "default-b").write_text(
            "  tok-second\n", encoding="utf-8")
        self.assertEqual(server._brain_token(), "tok-second")

    def test_token_missing_everywhere_is_empty(self):
        self.assertEqual(server._brain_token(), "")

    def test_token_resolution_is_cached_once(self):
        self.assertEqual(server._brain_token(), "")
        # 解析过一次就不再回头看 env/盘（惰性一次性）。
        os.environ["CEREBELLUM_BRAIN_TOKEN"] = "tok-late"
        self.assertEqual(server._brain_token(), "")


if __name__ == "__main__":
    unittest.main()
