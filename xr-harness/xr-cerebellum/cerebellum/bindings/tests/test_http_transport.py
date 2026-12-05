"""HTTP 服务形式（`bindings/transports.HttpTransport`）契约测试（M2 2026-09-17）。

目标里那句"**不论怎么样的服务形式**都桥进同一套通道"，需要真的有一种非 ROS2 的
形式跑起来才算数。HTTP 网关式 System0（自家 API，不跑 DDS）是最常见的一种，
本文件用一个**进程内 HTTP 服务器**把它跑通：

1. 读：GET + `json_path` 点分取值；缺路径明确报错（不返回 None 冒充数据）；
2. 二进制：`binary: true` 时原样返回字节（图像），不尝试 JSON；
3. 写：POST/PUT + `json_path` 包一层具名字段；网关 5xx 明确报错；
4. 轮询即订阅：`read()` 触发回调（HTTP 没有推送，如实说明，不假装有）；
5. `build_transport()` 按 `url:` 选中 HttpTransport（形式判定与 registry 一致）。
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings.transports import (  # noqa: E402
    HttpTransport,
    TransportError,
    build_transport,
)

JPEG = b"\xff\xd8\xff\xe0http-jpeg"


class _Handler(BaseHTTPRequestHandler):
    received: list = []

    def log_message(self, *args):  # 静音
        return

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/arm/left/state":
            return self._json({"pose": {"x": 1.0, "y": 2.0}, "joints": {"pos": [0.1]},
                               "opening": 1.25})
        if self.path == "/api/camera/front.jpg":
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(JPEG)))
            self.end_headers()
            self.wfile.write(JPEG)
            return
        if self.path == "/api/broken":
            return self._json({"error": "no data"}, status=500)
        if self.path == "/api/notjson":
            body = b"<html>hi</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._json({"error": "not found"}, status=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        _Handler.received.append((self.path, body,
                                  self.headers.get("Content-Type")))
        if self.path == "/api/fail":
            return self._json({"error": "rejected"}, status=503)
        return self._json({"ok": True})

    do_PUT = do_POST
    do_PATCH = do_POST


@pytest.fixture(scope="module")
def server():
    _Handler.received = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base
    httpd.shutdown()
    httpd.server_close()


# ── 读 ─────────────────────────────────────────────────────────────────────

def test_read_extracts_json_path(server):
    transport = HttpTransport(name="arm.left.pose",
                              url=f"{server}/api/arm/left/state",
                              json_path="pose")
    assert transport.read() == {"x": 1.0, "y": 2.0}


def test_read_without_json_path_returns_whole_body(server):
    transport = HttpTransport(name="state", url=f"{server}/api/arm/left/state")
    value = transport.read()
    assert set(value) == {"pose", "joints", "opening"}


def test_read_records_sample_time(server):
    transport = HttpTransport(name="arm.left.pose",
                              url=f"{server}/api/arm/left/state")
    assert transport.sample_time_s() == 0.0
    transport.read()
    assert transport.sample_time_s() > 0.0


def test_binary_read_returns_raw_bytes(server):
    transport = HttpTransport(name="camera.face.rgb",
                              url=f"{server}/api/camera/front.jpg", binary=True)
    assert transport.read() == JPEG


def test_missing_json_path_is_an_error_not_none(server):
    transport = HttpTransport(name="arm.left.wrench",
                              url=f"{server}/api/arm/left/state",
                              json_path="wrench.fx")
    with pytest.raises(TransportError) as excinfo:
        transport.read()
    assert "json_path" in str(excinfo.value)


def test_non_json_without_binary_flag_returns_bytes(server):
    """Content-Type 不是 JSON ⇒ 按原始字节返回（不硬解析、也不报错）。"""
    transport = HttpTransport(name="odd", url=f"{server}/api/notjson")
    assert transport.read() == b"<html>hi</html>"


def test_http_error_status_is_reported(server):
    transport = HttpTransport(name="broken", url=f"{server}/api/broken")
    with pytest.raises(TransportError) as excinfo:
        transport.read()
    assert "broken" in str(excinfo.value)


def test_connection_failure_is_reported():
    transport = HttpTransport(name="arm.left.pose",
                              url="http://127.0.0.1:1/api/nope", timeout_s=0.5)
    with pytest.raises(TransportError):
        transport.read()


# ── 写 ─────────────────────────────────────────────────────────────────────

def test_write_wraps_value_in_json_path(server):
    _Handler.received = []
    transport = HttpTransport(name="arm.left.pose_cmd",
                              url=f"{server}/api/arm/left/cmd",
                              method="POST", json_path="pose")
    transport.write({"x": 0.5})
    path, body, content_type = _Handler.received[-1]
    assert path == "/api/arm/left/cmd"
    assert json.loads(body) == {"pose": {"x": 0.5}}
    assert content_type == "application/json"


def test_write_without_json_path_sends_value_as_is(server):
    _Handler.received = []
    transport = HttpTransport(name="arm.left.pose_cmd",
                              url=f"{server}/api/arm/left/cmd", method="PUT")
    transport.write([1, 2, 3])
    _path, body, _ctype = _Handler.received[-1]
    assert json.loads(body) == [1, 2, 3]


def test_write_failure_is_reported(server):
    transport = HttpTransport(name="cmd", url=f"{server}/api/fail",
                              method="POST")
    with pytest.raises(TransportError):
        transport.write({"x": 1})


def test_write_nested_json_path(server):
    _Handler.received = []
    transport = HttpTransport(name="cmd", url=f"{server}/api/arm/left/cmd",
                              method="POST", json_path="arm.left.pose")
    transport.write([1, 2])
    _path, body, _ctype = _Handler.received[-1]
    assert json.loads(body) == {"arm": {"left": {"pose": [1, 2]}}}


# ── 订阅（轮询即订阅）──────────────────────────────────────────────────────

def test_subscribe_callbacks_fire_on_read(server):
    transport = HttpTransport(name="arm.left.pose",
                              url=f"{server}/api/arm/left/state",
                              json_path="joints")
    seen: list = []
    unsubscribe = transport.subscribe(seen.append)
    transport.read()
    assert seen == [{"pos": [0.1]}]
    unsubscribe()
    transport.read()
    assert len(seen) == 1


# ── 形式判定与工厂 ─────────────────────────────────────────────────────────

def test_binding_form_detects_http():
    assert registry_mod.binding_form({"owner": "vendor", "url": "http://x"}) == "http"
    assert registry_mod.binding_target({"owner": "vendor", "url": "http://x"}) == "http://x"
    assert registry_mod.describe_binding({"url": "http://x"}) == "http:http://x"


def test_binding_form_prefers_internal_then_url_then_topic():
    assert registry_mod.binding_form({"owner": "internal", "url": "http://x"}) == "internal"
    assert registry_mod.binding_form(
        {"owner": "vendor", "url": "http://x", "topic": "/t"}) == "http"
    assert registry_mod.binding_form({"owner": "vendor", "topic": "/t"}) == "topic"
    assert registry_mod.binding_form({"owner": "vendor", "service": "/s"}) == "service"
    assert registry_mod.binding_form({"owner": "vendor", "tool": "robot_log"}) == "tool"
    assert registry_mod.binding_form({"owner": "vendor"}) is None


def test_build_transport_selects_http_for_url_binding(server):
    transport = build_transport("arm.left.pose", {
        "owner": "vendor", "url": f"{server}/api/arm/left/state",
        "json_path": "pose"})
    assert isinstance(transport, HttpTransport)
    assert transport.read() == {"x": 1.0, "y": 2.0}


def test_build_transport_reports_unrecognized_form():
    from bindings.transports import TransportUnavailable

    with pytest.raises(TransportUnavailable) as excinfo:
        build_transport("arm.left.pose", {"owner": "vendor"})
    assert "topic / url / service / tool / owner: internal" in str(excinfo.value)
