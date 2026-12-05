#!/usr/bin/env python3
"""HTTP 响应与静态资源（ResponseMixin）：字节/JSON/文件区间响应 + web/dist 兜底。

从 platform/server.py 的 class Handler（2026-09 拆分）平移：方法体逐行未改，只换了
宿主 mixin；Handler 在 server.py 里按 MRO 组合它。本组是「怎么把响应写回去」这一层，
与路由判定、控制面、启动链解耦。

依赖纪律（与 launch/ 包同款）：模块层不许 import server（server 会 import 本包），
要读 server 的模块级工具一律经 _srv() 延迟取——这些函数与常量的补丁语义
（例如 patch server._web_dist_root）因此继续有效。"""

import hashlib
import json
import time
import mimetypes
import os
import shutil
from typing import Any
from urllib.parse import urlparse

import perf_timeline


def _srv() -> Any:
    """The server module itself (lazy: the host imports this package)."""
    import sys

    module = sys.modules.get('server')
    if module is None:  # pragma: no cover - import-order guard
        raise RuntimeError('routes.response_mixin requires the server module')
    return module


class ResponseMixin:

    def _handled(self, result) -> bool:
        """域方法返回 True，或者本次请求已经写过响应 = 已处理。

        2026-09-11 现场：routes/ 拆分后多个域方法以裸 `return` 结束（返回 None），
        调度器据此认为「没处理」，继续往下走到 `_send(404, {"error": "not found"})`
        ——同一个请求写了两份响应。浏览器在部分路径上把 404 体粘在真响应后面，
        前端 `JSON.parse` 直接报 "unexpected non-whitespace character after JSON
        data"（终止按钮就是这么炸的）。这里把「已发过响应」也当成已处理，无论域
        方法的返回值怎么写都不会再走到兜底 404。"""

        return bool(result) or bool(getattr(self, "_response_started", False))

    def _note_duplicate_response(self, code) -> None:
        """重复响应一律丢弃（绝不写字节），只留日志与一条 trace。"""

        try:
            print(f"[http] duplicate response suppressed: {self.command} "
                  f"{urlparse(self.path).path} attempted={int(code)}", flush=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            perf_timeline.record(
                "http.duplicate_response", run_id=self._request_run_id(),
                request_id=self._timing_request_id, start_ns=self._timing_started_ns,
                status=int(code), method=self.command,
                path=urlparse(self.path).path,
            )
        except Exception:  # noqa: BLE001 - 观测失败不许影响请求
            pass

    def _send(self, code, payload, head=False):
        if getattr(self, "_response_started", False):
            # 一个请求只能有一份响应：再写一次会把第二份体粘在第一份后面，
            # 对端按 Content-Length 读第一份、把多出来的字节当成下一条应答。
            self._note_duplicate_response(code)
            return
        if code == 202 and payload is None:
            body = b""
        else:
            body = json.dumps(_srv()._json_safe(payload), ensure_ascii=False).encode()
        self._response_started = True
        duration_ms = (perf_timeline.now_ns() - self._timing_started_ns) / 1_000_000
        # Server-Timing is visible in Chromium's Network panel and the same
        # sample is persisted for machine-readable end-to-end reports.
        self._timing_duration_ms = round(duration_ms, 3)
        # JSON gzip（2026-09-16 流量盘点：网页日传输 5.7GB 里系统监视/任务列表
        # 等 JSON 轮询占 5.5GB——大头不是图像（实时三视图走 WebRTC H.264，
        # 回看帧是 JPEG 且量小）。>4KB 且客户端声明支持才压（浏览器 fetch 自带
        # Accept-Encoding: gzip；urllib/curl 等不声明则拿原样，零破坏），
        # level 3 对 600KB 约 5ms，换 socket 写量 ~10×。
        gzipped = False
        if (len(body) > 4096
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()):
            import gzip as _gzip
            # mtime=0 钉死 gzip 头时间戳：同 body 产同字节 → ETag 稳定，304
            # 才可能命中（默认带当前时间 = 每次产物不同 = ETag 永远不匹配）。
            body = _gzip.compress(body, compresslevel=3, mtime=0)
            gzipped = True
        # ETag/304（2026-09-16 远程访问优化）：轮询类 GET 未变化时回 304 空
        # 体（~200 字节）——状态/任务列表空闲期 90%+ 的轮询变免费。md5 对
        # ~KB 级 body 微秒级；POST 永不 304。
        etag = f'"{hashlib.md5(body).hexdigest()[:16]}"'
        private = getattr(self, "_private_agent_api", False)
        if (not private and self.command in ("GET", "HEAD")
                and self.headers.get("If-None-Match") == etag):
            self._response_started = True
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.send_header("X-XR-Request-Id", self._timing_request_id)
            self.end_headers()
            perf_timeline.record(
                "http.response", run_id=self._request_run_id(),
                request_id=self._timing_request_id,
                start_ns=self._timing_started_ns, status=304,
                method=self.command, path=urlparse(self.path).path,
                response_bytes=0)
            return
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        if not private:
            self.send_header("ETag", etag)
        # no-cache = 存储但每次重验证：浏览器带上 If-None-Match → 未变化时
        # 304 空体（永远新鲜 + 未变化免费）；无它浏览器走启发式缓存反而危险。
        self.send_header("Cache-Control", "no-store" if private else "no-cache")
        self.send_header("X-XR-Request-Id", self._timing_request_id)
        self.send_header("Server-Timing", f"xr;dur={self._timing_duration_ms}")
        # The dev UI may be served from another host/port than this service — CORS-open read
        # surface (writes stay behind the same /run /stop semantics regardless of origin).
        if not private:
            self.send_header("Access-Control-Allow-Origin", "*")
        elif self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        # head=True（do_HEAD 专用）：同头零体——Content-Length 保留语义长度、正文
        # 不发（HEAD 应答带体会让 keep-alive 的对端把 body 字节错读成下一条应答
        # 的状态行）。
        if not head:
            self.wfile.write(body)
        # Successful writes wake the shared projection. Broadcast invalidations
        # only (never arbitrary response bodies, secrets or camera data).
        if (int(code) < 400 and self.command in ("POST", "PUT", "PATCH", "DELETE")
                and isinstance(payload, dict) and payload.get("ok", True)):
            stream = getattr(_srv(), "_state_events", None)
            projector = getattr(_srv(), "_state_projector", None)
            route = _srv().Handler._strip_api_prefix(urlparse(self.path).path)
            if stream is not None:
                config = route in ("/settings", "/system0", "/plan-draft", "/ui-prefs", "/master_follow")
                if config:
                    stream.publish("config.changed", {"path": route,
                        "config_revision": payload.get("revision"),
                        "client_id": self.headers.get("X-Client-Id"),
                        "updated_at_ms": int(time.time() * 1000)},
                        source=self.headers.get("X-Control-Actor") or "web")
            if projector is not None:
                projector.request_refresh()
        perf_timeline.record(
            "http.response", run_id=self._request_run_id(),
            request_id=self._timing_request_id, start_ns=self._timing_started_ns,
            status=int(code), method=self.command,
            path=urlparse(self.path).path, response_bytes=len(body),
        )


    def _send_bytes(self, body, content_type, *, headers=None, head=False, code=200):
        if getattr(self, "_response_started", False):
            self._note_duplicate_response(code)
            return
        body = bytes(body or b"")
        self._response_started = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Access-Control-Allow-Origin", "*")
        for key, value in (headers or {}).items():
            self.send_header(str(key), str(value))
        self.end_headers()
        if not head:
            self.wfile.write(body)
        perf_timeline.record(
            "http.response", run_id=self._request_run_id(),
            request_id=self._timing_request_id, start_ns=self._timing_started_ns,
            status=code, method=self.command, path=urlparse(self.path).path,
            response_bytes=len(body), content_type=content_type,
        )


    @staticmethod
    def _attachment_disposition(filename=None):
        """Content-Disposition: UTF-8 filename* + ASCII fallback."""
        if not filename:
            return "attachment"
        from urllib.parse import quote
        ascii_name = filename.encode("ascii", "ignore").decode("ascii")
        ascii_name = ascii_name.replace('"', "_").strip(" -_.")
        if not any(ch.isalnum() for ch in ascii_name):
            ascii_name = "download.zip"
        return (f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(filename)}")

    def _send_file(self, path, content_type, download=False, filename=None,
                   head=False, cache="no-cache"):
        """文件响应（200/206/416）。

        cache（2026-09-16 远程访问优化）：
        - no-cache（缺省）：回看媒体/包——内容可能重建，每次重验证；
        - immutable：/assets/ 哈希名产物——一年缓存，浏览器零重拉；
        - day：回看帧/判定帧——文件名含时间戳且落盘后不可变，当天免重拉。
        文本类资源（JS/CSS/SVG）非 Range 请求时按 Accept-Encoding gzip：
        670KB 主包 → ~180KB；immutable 缓存下每个浏览器只付一次。"""
        if getattr(self, "_response_started", False):
            self._note_duplicate_response(200)
            return
        cache_control = {
            "no-cache": "no-cache",
            "immutable": "public, max-age=31536000, immutable",
            "day": "public, max-age=86400",
        }.get(cache, "no-cache")
        compressible = (content_type.startswith("text/")
                        or content_type in ("application/javascript",
                                            "application/json",
                                            "image/svg+xml"))
        want_gzip = (compressible
                     and os.path.exists(path)
                     and os.path.getsize(path) > 4096
                     and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                     and not self.headers.get("Range"))
        try:
            if want_gzip:
                import gzip as _gzip
                with open(path, "rb") as fh:
                    raw = fh.read()
                body = _gzip.compress(raw, compresslevel=3, mtime=0)
                self._response_started = True
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Cache-Control", cache_control)
                if download:
                    self.send_header("Content-Disposition",
                                     self._attachment_disposition(filename))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                if not head:
                    self.wfile.write(body)
                perf_timeline.record(
                    "http.response", run_id=self._request_run_id(),
                    request_id=self._timing_request_id,
                    start_ns=self._timing_started_ns, status=200,
                    method=self.command, path=urlparse(self.path).path,
                    response_bytes=len(body), content_type=content_type)
                return
        except OSError:
            self._send(404, {"error": "recording file not found"}, head=head)
            return
        try:
            handle = open(path, "rb")
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            self._send(404, {"error": "recording file not found"}, head=head)
            return
        try:
            bounds = _srv()._range_bounds(self.headers.get("Range"), size)
            if bounds is False:
                # 416：区间起点越过文件尾（或后缀长度 0）。Content-Range 用
                # bytes */size 告知真实总长，浏览器据此重置进度条后重发合法
                # 区间；body 沿用 _send 的 JSON error 风格（头序同款：
                # 先 send_response 再逐个头）。
                body = json.dumps({"error": "range not satisfiable"}).encode()
                self._response_started = True
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                if not head:
                    self.wfile.write(body)
                return
            # 200 全量（无 Range / 畸形回落）与 206 单区间共用同一组头，只有
            # 206 额外带 Content-Range；Accept-Ranges: bytes 两种路径都发，
            # 浏览器看到它才会用 Range 发起 seek。
            start, end = bounds if bounds else (0, size - 1)
            length = end - start + 1
            self._response_started = True
            self.send_response(206 if bounds else 200)
            self.send_header("Content-Type", content_type)
            if bounds:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", cache_control)
            if download:
                self.send_header("Content-Disposition",
                                 self._attachment_disposition(filename))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            if head:
                # HEAD：同 GET 的头（Content-Length/Content-Range 都是语义长度）、
                # 零体——文件本身一个字节都不读不发。
                return
            if bounds:
                # 206 只发区间字节：seek 到起点后按剩余长度分块读——绝不能
                # copyfileobj 整文件拷贝（对大视频 seek 到尾部等于白读前面
                # 几个 GB）。文件在响应期间被截短时 read 返回空即止，不补齐。
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            else:
                shutil.copyfileobj(handle, self.wfile)
        finally:
            handle.close()


    def _serve_static(self, path, head=False):
        """Serve the built console from WEB_DIST (SPA fallback to index.html). Returns True
        when a response was sent, False when the caller should fall back to the API 404."""
        root = _srv()._web_dist_root()
        if not root:
            return False
        candidate = os.path.realpath(os.path.join(root, path.lstrip("/")))
        if candidate != root and not candidate.startswith(root + os.sep):
            return False  # traversal attempt — let the API 404 handle it
        if not os.path.isfile(candidate):
            if path.startswith("/assets/"):
                return False  # missing hashed asset is a real 404, not an SPA route
            candidate = os.path.join(root, "index.html")
            if not os.path.isfile(candidate):
                return False
        content_type = mimetypes.guess_type(candidate)[0] or "application/octet-stream"
        # /assets/ 内容名带构建哈希（index-X.js）：immutable 一年缓存 + gzip
        # ——远程浏览器二次进站零重拉（2026-09-16 远程访问优化）。index.html
        # 保持 no-cache：新版本发布靠它重新发现新哈希。
        cache = "immutable" if path.startswith("/assets/") else "no-cache"
        self._send_file(candidate, content_type, head=head, cache=cache)
        return True
