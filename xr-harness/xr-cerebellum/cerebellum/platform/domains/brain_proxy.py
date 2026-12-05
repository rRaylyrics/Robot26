#!/usr/bin/env python3
"""大脑反代与 XRH 桥（2026-09 从 server.py 平移）：

* /xbrain/*、/xbrain-ctl/*：反代大脑服务与大脑拉起器（浏览器不再直连 5058/5059，
  token 由代理侧注入，不落前端）
* /xxrh/*：xr-xrh-bridge 的同源挂载（回环明文、路径原样对透、不注入 Bearer）
* WebSocket：_xrh_ws_relay 双向中继（含握手与转发头白名单）
* 响应重写：把桥自己的绝对地址改写成同源挂载前缀（HTML 与 Location 头）

函数体逐行未改；凡是要读 server 的模块级状态/常量（_BRAIN_TOKEN_FILES_DEFAULT …）一律经
_srv() 延迟取——server 会 import 本模块，模块级反向依赖会成环；延迟取同时保住补丁语义。
_proxy_brain / _xrh_ws_relay 由 Handler 调用（server 侧再导出，零改动）。"""

import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
from urllib.parse import parse_qs, urlsplit

__all__ = [
    'BRAIN_URL_DEFAULT',
    'BRAIN_CTL_URL_DEFAULT',
    'XRH_HARNESS_URL_DEFAULT',
    'XRH_BRIDGE_URL_DEFAULT',
    '_BRAIN_TOKEN_FILES_DEFAULT',
    '_BRAIN_TOKEN_CACHE',
    '_BRAIN_TOKEN_LOCK',
    '_BRAIN_PROXY_REQUEST_SKIP',
    '_BRAIN_PROXY_RESPONSE_SKIP',
    '_brain_url',
    '_brain_ctl_url',
    '_xrh_bridge_url',
    '_brain_token',
    '_brain_proxy_target',
    '_XRH_PROXY_PREFIX',
    '_rewrite_xrh_html',
    '_rewrite_xrh_response_header',
    '_proxy_brain',
    '_XRH_WS_PATHS',
    '_XRH_WS_FORWARD_HEADERS',
    '_xrh_ws_relay',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


BRAIN_URL_DEFAULT = "http://127.0.0.1:5058"
BRAIN_CTL_URL_DEFAULT = "http://127.0.0.1:5059"
# XR-Harness v2 public launcher.  Keep the old constant/name as a compatibility
# alias for deployments that still import it, but the real default is v2 :5008.
XRH_HARNESS_URL_DEFAULT = "http://127.0.0.1:5008"
XRH_BRIDGE_URL_DEFAULT = XRH_HARNESS_URL_DEFAULT
_BRAIN_TOKEN_FILES_DEFAULT = (
    "/data/cerebellum/brain-token",
)
_BRAIN_TOKEN_CACHE = {"resolved": False, "value": ""}
_BRAIN_TOKEN_LOCK = threading.Lock()
# 请求侧不向回源转发的头：hop-by-hop 全集 + host/content-length（两者按上游与
# 实读 body 重发）。其余头（含客户端自带 Authorization）原样透传。
_BRAIN_PROXY_REQUEST_SKIP = frozenset({
    "connection", "keep-alive", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length",
})
# 响应侧不转发的头：hop-by-hop 全集 + content-length（按「读满与否」单独决定是否
# 重发）+ access-control-allow-origin（本平台统一自发）+ server/date
# （send_response 已按本平台补发，再转上游的会出重复头）。
_BRAIN_PROXY_RESPONSE_SKIP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "content-length",
    "access-control-allow-origin", "server", "date",
})


def _brain_url():
    """大脑对话服务根（同 _asr_url 的纪律：逐请求解析，测试/部署热改生效）。"""
    return (os.environ.get("CEREBELLUM_BRAIN_URL", "").strip()
            or BRAIN_URL_DEFAULT)


def _brain_ctl_url():
    """大脑拉起器根（启动/停止大脑进程的控制面）。"""
    return (os.environ.get("CEREBELLUM_BRAIN_CTL_URL", "").strip()
            or BRAIN_CTL_URL_DEFAULT)


def _xrh_bridge_url():
    """XR-Harness 根（逐请求解析；旧 BRIDGE 变量作为兼容别名）。"""
    return (os.environ.get("CEREBELLUM_XRH_HARNESS_URL", "").strip()
            or os.environ.get("CEREBELLUM_XRH_BRIDGE_URL", "").strip()
            or XRH_HARNESS_URL_DEFAULT)


def _brain_token():
    """大脑 token 惰性解析一次（首个 /xbrain 请求时定论并缓存）：
    env CEREBELLUM_BRAIN_TOKEN → 文件候选（env CEREBELLUM_BRAIN_TOKEN_FILE 声明的
    路径优先，其后两条默认候选）首个存在且非空（整体 strip）。找不到返回 ""
    ——大脑可能开放运行，代理不加头。"""
    with _BRAIN_TOKEN_LOCK:
        if _BRAIN_TOKEN_CACHE["resolved"]:
            return _BRAIN_TOKEN_CACHE["value"]
        token = os.environ.get("CEREBELLUM_BRAIN_TOKEN", "").strip()
        if not token:
            candidates = [os.environ.get(
                "CEREBELLUM_BRAIN_TOKEN_FILE", "").strip()]
            candidates.extend(_srv()._BRAIN_TOKEN_FILES_DEFAULT)
            for candidate in candidates:
                if not candidate:
                    continue
                try:
                    with open(candidate, encoding="utf-8") as handle:
                        token = handle.read().strip()
                except OSError:
                    continue
                if token:
                    break
        _BRAIN_TOKEN_CACHE.update(resolved=True, value=token)
        return token


def _brain_proxy_target(path):
    """/xbrain* 与 /xxrh* 路由判定。

    返回 (回源根, 上游路径, 目标中文名, 是否注入 Bearer)。/xbrain 两臂照旧
    剥前缀；XR-Harness 也剥 ``/xxrh``，因为 v2 public launcher 的根在 ``/``，
    不是旧桥的挂载模式。
    """
    if path == "/xbrain" or path.startswith("/xbrain/"):
        return _brain_url(), path[len("/xbrain"):] or "/", "大脑服务", True
    if path == "/xbrain-ctl" or path.startswith("/xbrain-ctl/"):
        return _brain_ctl_url(), path[len("/xbrain-ctl"):] or "/", "大脑拉起器", False
    if path == "/xxrh" or path.startswith("/xxrh/"):
        return _xrh_bridge_url(), path[len("/xxrh"):] or "/", "XR-Harness", False
    return None


_XRH_PROXY_PREFIX = "/xxrh"
_XRH_PUBLIC_ORIGIN_ENV = "CEREBELLUM_XRH_PUBLIC_ORIGIN"
_XRH_PUBLIC_REJECTED = object()


def _xrh_public_origin():
    """Return the opt-in public ``(origin, authority)`` for /xxrh, or None.

    Disabled unless ``CEREBELLUM_XRH_PUBLIC_ORIGIN`` is set.  The value must be
    an exact loopback HTTP origin with no path/query/userinfo.  It is used only
    to forward the public Host/Origin pair to the local DSH companion; it never
    widens upstream or host trust.
    """
    raw = os.environ.get(_XRH_PUBLIC_ORIGIN_ENV, "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        parts.port  # force port validation
    except ValueError:
        raise ValueError("invalid port") from None
    if (parts.scheme != "http" or not parts.hostname
            or parts.username or parts.password
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("must be a loopback http origin without path, query or userinfo")
    try:
        loopback = ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        loopback = parts.hostname == "localhost"
    if not loopback:
        raise ValueError("must be a loopback origin")
    authority = parts.netloc
    return f"http://{authority}", authority


def _xrh_public_host(handler):
    """Validate the original Host and optional Origin for /xxrh.

    Returns the authority to forward, ``None`` when the opt-in is disabled, or
    ``_XRH_PUBLIC_REJECTED`` after writing a 403/503.  Only an exact Host match
    and an exact-origin (when present) pass; absent Origin remains valid for
    non-browser clients.
    """
    try:
        trusted = _xrh_public_origin()
    except ValueError as exc:
        handler._send(503, {"ok": False, "error": f"XRH 公网 origin 配置非法：{exc}"})
        return _XRH_PUBLIC_REJECTED
    if trusted is None:
        return None
    _, authority = trusted
    if handler.headers.get("Host", "").strip().lower() != authority.lower():
        handler._send(403, {"ok": False, "error": "XRH 公网 Host 不匹配"})
        return _XRH_PUBLIC_REJECTED
    origin = handler.headers.get("Origin")
    if origin is not None:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            parsed = None
        if (parsed is None or parsed.scheme != "http"
                or parsed.netloc.lower() != authority.lower()
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            handler._send(403, {"ok": False, "error": "XRH 公网 Origin 不匹配"})
            return _XRH_PUBLIC_REJECTED
    return authority


def _rewrite_xrh_html(payload):
    """Make a root-served v2 document safe below the platform prefix."""
    try:
        html = payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload
    # v2 uses a relative base for its hashed assets.  The launcher still emits
    # a couple of root-relative public references, however: the plugin
    # preload/import map and the XR favicon.  Keep every browser request below
    # the platform mount; otherwise the iframe loads the shell but the plugin
    # loader cannot find ``client-modules`` and renders its fatal fallback.
    html = html.replace('<base href="/">', '<base href="/xxrh/">')
    html = html.replace("<base href='/'>", "<base href='/xxrh/'>")
    html = re.sub(r'(["\'])/plugins/', r'\1/xxrh/plugins/', html)
    html = re.sub(r'(["\'])/xr/', r'\1/xxrh/xr/', html)
    html = re.sub(r"window\.__DSH_BASE_PATH__\s*=\s*(['\"]).*?\1",
                  "window.__DSH_BASE_PATH__='/xxrh'", html)
    runtime = "<script>window.__DSH_BASE_PATH__='/xxrh'</script>"
    if "__DSH_BASE_PATH__" not in html:
        if re.search(r"</head>", html, flags=re.IGNORECASE):
            html = re.sub(r"</head>", runtime + "</head>", html,
                          count=1, flags=re.IGNORECASE)
        else:
            html = runtime + html
    telemetry_path = "/xr-visit-telemetry.js"
    if telemetry_path not in html:
        script = f'<script src="{telemetry_path}"></script>'
        html, inserted = re.subn(
            r"<head(?:\s[^>]*)?>", lambda match: match[0] + script,
            html, count=1, flags=re.IGNORECASE,
        )
        if not inserted:
            html = script + html
    return html.encode("utf-8")


def _rewrite_xrh_response_header(key, value):
    """Rewrite redirects/cookie scope emitted by the root-mounted v2 server."""
    lower = key.lower()
    if lower == "location" and value == "./":
        return _XRH_PROXY_PREFIX + "/"
    if lower == "location" and value.startswith("/") \
            and not value.startswith(_XRH_PROXY_PREFIX):
        return _XRH_PROXY_PREFIX + value
    if lower == "set-cookie":
        value = re.sub(
            r"(?i)(^|;\s*)path=/($|;)",
            lambda match: f"{match.group(1)}Path=/xxrh/{match.group(2)}",
            value,
        )
    return value


def _xrh_bootstrap_query(base, query):
    """Exchange this managed local Harness's launch token on its root request.

    The installer supplies the private launch log. Tokens remain on the local
    upstream request; the browser receives the normal mount-scoped cookie.
    Explicit login queries keep their existing meaning.
    """
    log_path = os.environ.get("CEREBELLUM_XRH_LAUNCH_LOG", "").strip()
    if not log_path or "token" in parse_qs(query, keep_blank_values=True):
        return query
    if urlsplit(base).hostname not in ("127.0.0.1", "localhost", "::1"):
        return query
    pattern = re.compile(re.escape(base.rstrip("/") + "/?token=")
                         + r"([A-Za-z0-9_-]+)")
    token = None
    try:
        with open(log_path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                matches = pattern.findall(line)
                if matches:
                    token = matches[-1]
    except OSError:
        return query
    return query + ("&" if query else "") + "token=" + token if token else query


def _proxy_brain(handler, method, path, query):
    """/xbrain*（大脑服务/拉起器）与 /xxrh*（XRH 桥）的流式反向代理（do_GET/
    do_POST/do_HEAD 在 api 前缀剥离后优先调用）。返回 True 表示已接管应答（含
    502）；False 表示非代理路径，交还通用路由。

    行为钉死点：stdlib http.client 回源、Connection: close 上行；状态码透传；
    响应头滤掉 hop-by-hop 与 access-control-allow-origin（本平台自发）；
    Content-Length 只在上游声明了且 body 读满时重发，无长度应答（SSE /events）
    不发 Content-Length、close 定界（self.close_connection = True），16KB 块
    边读边刷直至 EOF 或客户端断开（静默收）；POST body 按 Content-Length 原样
    上行。HEAD 同一链路照走（http.client 认 _method="HEAD"，应答零体、读满即
    b""，Content-Length 语义长度照转——XRH 导出按钮靠它探 session.export）。
    回源不可达（拒连/超时等 OSError） → 502，侧栏据此显示离线。"""
    routed = _brain_proxy_target(path)
    if routed is None:
        return False
    base, upstream_path, label, inject_auth = routed
    if query:
        upstream_path += "?" + query
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        handler._send(502, {"ok": False,
                            "error": f"{label} 地址配置非法：{base}"})
        return True
    public_host = (_xrh_public_host(handler)
                   if path.startswith(_XRH_PROXY_PREFIX) else None)
    if public_host is _XRH_PUBLIC_REJECTED:
        return True
    body = None
    if method == "POST":
        length = int(handler.headers.get("Content-Length", "0") or "0")
        body = handler.rfile.read(length) if length > 0 else b""
    headers = {}
    for key, value in handler.headers.items():
        if key.lower() in _BRAIN_PROXY_REQUEST_SKIP:
            continue
        headers[key] = value
    # 鉴权注入纪律（仅 /xbrain/*）：客户端已带 Authorization 一律尊重透传；
    # 没带且平台解析到 token 才补 Bearer。无 token 可解析 = 大脑开放跑，不加头。
    if inject_auth and _brain_token() \
            and not any(key.lower() == "authorization" for key in headers):
        headers["Authorization"] = f"Bearer {_brain_token()}"
    headers["Host"] = public_host or parts.netloc
    headers["Connection"] = "close"
    if body is not None:
        headers["Content-Length"] = str(len(body))
    factory = (http.client.HTTPSConnection if parts.scheme == "https"
               else http.client.HTTPConnection)
    # 部署事实:大脑在机器人主机上常年以 TLS+token 形态跑(5058),平台侧默认根
    # 却是 http://127.0.0.1:5058——明文打 TLS 端口被远端直接掐线
    # (RemoteDisconnected)。env 未显式指定时 http 失败后回退试 https(方向不能
    # 反:https 误打明文口是 SSL 错,无安全回退判据),协议选型因此不被部署形态
    # 绑死;env 显式声明则严格遵从,不猜。
    def _attempt(candidate):
        cport = candidate.port or (443 if candidate.scheme == "https" else 80)
        if candidate.scheme == "https":
            # 大脑自签证书与 5006 同款纪律:回源一跳走内网,严格校验只会把部署
            # 选型故障伪装成"不可达",不做链上身份断言。
            conn = http.client.HTTPSConnection(
                candidate.hostname, cport, timeout=10,
                context=ssl._create_unverified_context())
        else:
            conn = http.client.HTTPConnection(candidate.hostname, cport, timeout=10)
        conn.connect()
        # 连上即放开读超时：/chat 的长时间生成与 /events 的 SSE 常驻流都是
        # 长生命周期应答，假超时比挂单 handler 线程更糟（线程是 daemon，回源
        # 真死了由客户端断开/大脑心跳超时收场）。
        conn.sock.settimeout(None)
        conn.request(method, upstream_path, body=body, headers=headers)
        return conn, conn.getresponse()

    candidates = [parts]
    if inject_auth and parts.scheme == "http" \
            and not os.environ.get("CEREBELLUM_BRAIN_URL", "").strip():
        https_alt = urlsplit("https://" + parts.netloc)
        candidates.append(https_alt)
    conn = None
    resp = None
    for idx, candidate in enumerate(candidates):
        try:
            conn, resp = _attempt(candidate)
            if method == "GET" and path in ("/xxrh", "/xxrh/") and resp.status == 401:
                bootstrap_query = _xrh_bootstrap_query(base, query)
                if bootstrap_query != query:
                    resp.read()
                    conn.close()
                    upstream_path = "/?" + bootstrap_query
                    conn, resp = _attempt(candidate)
            break
        except (http.client.RemoteDisconnected, http.client.BadStatusLine) as exc:
            # 明文打 TLS 端口的两种死相:远端掐线不给应答(RemoteDisconnected),
            # 或先回一段 TLS alert 二进制再掐(解析不出状态行 → BadStatusLine)。
            # 还有候选(https 回退)就换协议再试,兜完才 502。
            if idx + 1 < len(candidates):
                continue
            handler._send(502, {"ok": False,
                                "error": f"{label} 不可达:{exc}"})
            return True
        except (OSError, http.client.HTTPException) as exc:
            handler._send(502, {"ok": False,
                                "error": f"{label} 不可达:{exc}"})
            return True
    try:
        length_header = resp.getheader("Content-Length")
        content_type = (resp.getheader("Content-Type", "") or "").lower()
        # The v2 launcher normally emits its finite HTML document with
        # Transfer-Encoding: chunked.  Buffer that one document so the mount
        # prefix can be rewritten; leave SSE/other unbounded responses on the
        # streaming path below.
        xrh_html_response = path.startswith(_XRH_PROXY_PREFIX) \
            and method != "HEAD" and "text/html" in content_type
        if length_header is not None or xrh_html_response:
            # 有界应答（JSON/页面/小文件）：读满才回 Content-Length；上游早夭
            # 读不满时退化为 close 定界（绝不发与实发字节对不上的伪长度）。
            try:
                payload = resp.read()
                complete = True
            except (OSError, http.client.HTTPException) as exc:
                payload = (exc.partial if isinstance(
                    exc, http.client.IncompleteRead) else b"") or b""
                complete = False
        else:
            payload = None
            complete = False
        rewrite_html = xrh_html_response and payload is not None
        if rewrite_html:
            payload = _rewrite_xrh_html(payload)
        handler.send_response(resp.status)
        for key, value in resp.getheaders():
            if key.lower() in _BRAIN_PROXY_RESPONSE_SKIP:
                continue
            handler.send_header(
                key,
                _rewrite_xrh_response_header(key, value)
                if path.startswith(_XRH_PROXY_PREFIX) else value,
            )
        handler.send_header("Access-Control-Allow-Origin", "*")
        if complete:
            # A rewritten HTML document has a different byte length.  HEAD keeps
            # the upstream semantic length because it has no body to rewrite.
            outgoing_length = (
                str(len(payload)) if rewrite_html and payload is not None
                else length_header
            )
            handler.send_header("Content-Length", outgoing_length)
        else:
            handler.close_connection = True
        handler.end_headers()
        if payload is not None:
            try:
                handler.wfile.write(payload)
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            # 流式段（无 Content-Length：SSE /events、chunked 等——http.client
            # 已透明解码 chunked）：read1 取到即刷（单次 socket 读语义；read(n)
            # 会攒满 n 字节才返回,把 SSE 增量帧活活憋死）,EOF 或客户端断开静默收。
            try:
                while True:
                    chunk = resp.read1(16384)
                    if not chunk:
                        break
                    try:
                        handler.wfile.write(chunk)
                        handler.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
            except (OSError, http.client.HTTPException):
                # 上游中途断开：close 定界语义下静默收尾即截断标记。
                pass
    finally:
        conn.close()
    return True


# XR-Harness v2 的 WebSocket 事件流（/xxrh/api/remote.mux，浏览器开
# wss://:5006/…，平台在 TLS 边缘终结 HTTP 语义、把升级请求对透给 v2）。为什么
# 绕开 _proxy_brain：
# stdlib http.client 只懂「请求-应答」，101 之后的无限双向帧流它既不读也不转，
# SSE 式单向下发也覆盖不了——只能裸 TCP 拨桥、手写升级请求、原样回写 101 应答
# 头，之后双泵对拷字节。
_XRH_WS_PATHS = frozenset({
    "/xxrh/api/remote.mux",
    # Keep the old paths recognized for a short compatibility window.  They are
    # mapped through the same root-mounted target, so an old client gets a clear
    # upstream 404 rather than an accidental platform 404.
    "/xxrh/api/events.mux", "/xxrh/api/events.host",
})
# 升级请求向桥转发的头白名单：握手三件套（Connection/Upgrade/Sec-WebSocket-*）
# 必须原样透传（Sec-WebSocket-Key 一字不差，桥才算得出匹配的 Accept）；Pragma/
# Cache-Control/Cookie/Origin 顺手带上；Accept-Encoding 压缩协商仍丢弃——压缩
# 协商混进帧流会把对拷字节变成不可透传的乱流。Cookie 是 v2 public launcher
# 的会话鉴权凭据，不能像旧桥一样丢掉。
_XRH_WS_FORWARD_HEADERS = (
    "Connection", "Upgrade",
    "Sec-WebSocket-Key", "Sec-WebSocket-Version",
    "Sec-WebSocket-Extensions", "Sec-WebSocket-Protocol",
    "Pragma", "Cache-Control", "Origin", "Cookie",
)


def _xrh_ws_relay(handler, path, query):
    """XRH 桥 WebSocket 对透（do_GET 在 _proxy_brain 之前调用）。返回 True =
    已接管（101 已透传、泵已接管双向字节流，或已回 502）；False = 非升级请求
    （路径不匹配 / 无 Upgrade 头 / 无 Sec-WebSocket-Key），交还通用路由——同一
    URL 的普通 GET 轮询照旧走 _proxy_brain。

    行为钉死点：桥没回 101 之前，一个 101 字节都不许落给客户端（拒绝/半截头/
    断流一律 502 JSON——半开的假升级会把浏览器 WS 永远卡在 CONNECTING 态）；
    101 应答头原样回写（含随包早到的首帧）；随后「本 handler 线程跑下行泵 +
    一个 daemon 线程跑上行泵」——不能两个泵都甩给后台线程就走人：handler 线程
    一返回，socketserver 的 shutdown_request 就会 SHUT_RDWR 并 close 客户端
    连接，后台泵会被当场掐死；ThreadingHTTPServer 的 handler 线程本身就是
    daemon，亲自当下行泵是唯一能活到流结束的姿势。客户端侧读 self.rfile
    （BufferedReader 已把紧跟握手的帧缓冲在案）且用 read1——read(65536) 会攒
    满才返回，把零散上行帧活活憋死（同 _proxy_brain 流式段的纪律）；不用
    select()：SSLSocket 的解密缓冲会把就绪状态骗过 select。任一方向断开/出错
    即拆双向（shutdown+close），另一泵随之解堵退出；客户端侧静默收（与代理
    链路其余部分同款纪律）。"""
    if path not in _XRH_WS_PATHS:
        return False
    upgrade = handler.headers.get("Upgrade", "")
    if "websocket" not in upgrade.lower() \
            or not handler.headers.get("Sec-WebSocket-Key"):
        return False
    public_host = _xrh_public_host(handler)
    if public_host is _XRH_PUBLIC_REJECTED:
        return True
    base = _xrh_bridge_url()
    parts = urlsplit(base)
    if parts.scheme != "http" or not parts.hostname:
        # 桥只有明文回环一种形态（https 无从握手,也不给静默回退）。
        handler._send(502, {"ok": False,
                            "error": f"XRH 桥地址配置非法：{base}"})
        return True
    # v2 根服务不认识 /xxrh；和普通 HTTP 代理一样剥掉嵌入前缀。
    upstream_path = path[len(_XRH_PROXY_PREFIX):] or "/"
    if query:
        upstream_path += "?" + query
    lines = [f"GET {upstream_path} HTTP/1.1",
             f"Host: {public_host or parts.netloc}"]
    for name in _XRH_WS_FORWARD_HEADERS:
        value = handler.headers.get(name)
        if value:
            lines.append(f"{name}: {value}")
    try:
        sock = socket.create_connection(
            (parts.hostname, parts.port or 80), timeout=10)
    except OSError as exc:
        handler._send(502, {"ok": False, "error": f"XRH 桥不可达：{exc}"})
        return True
    # 拆线幂等（锁保证只拆一次）：两泵谁先死谁先拆，另一方靠 SHUT_RDWR 解堵。
    teardown_lock = threading.Lock()
    teardown_done = []

    def _teardown():
        with teardown_lock:
            if teardown_done:
                return
            teardown_done.append(True)
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    # 上行泵（daemon 线程）：客户端 → 桥。桥侧直写 sock；客户端侧见 docstring。
    def _pump_up():
        try:
            while True:
                chunk = handler.rfile.read1(65536)
                if not chunk:
                    break
                sock.sendall(chunk)
        except (OSError, ValueError):
            pass  # 客户端断开/连接被拆：静默收,收尾交给拆线。
        finally:
            _teardown()

    upgraded = False
    try:
        sock.settimeout(10)
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode(
            "latin-1", "replace"))
        # 读到应答头为止（带上限防上游灌无尽头）；分隔符之后随包早到的首帧也在
        # head 里,回写时一并带给客户端,一字节不丢。
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        raw, separator, _rest = head.partition(b"\r\n\r\n")
        status_line = raw.split(b"\r\n", 1)[0]
        if not separator or not (status_line.startswith(b"HTTP/1.1 101")
                                 or status_line.startswith(b"HTTP/1.0 101")):
            handler._send(502, {"ok": False, "error": "XRH 桥 WebSocket 升级失败"})
            return True
        # 提交点：从写入 101 头起不再回任何应答（客户端已按升级语义接管,再补
        # 502 只会污染帧流）；客户端中途断开走静默收。
        upgraded = True
        handler.wfile.write(head)
        handler.wfile.flush()
        handler.log_request(101)
        handler.close_connection = True
        # 事件流常驻：放开读超时,假超时比挂单 handler 线程更糟（线程是 daemon）。
        sock.settimeout(None)
        threading.Thread(target=_pump_up, daemon=True).start()
        # 下行泵就在本 handler 线程里跑（见 docstring）：桥 → 客户端。wfile 即
        # sendall 直写（无缓冲）,EOF/任一侧断开静默收。
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            handler.wfile.write(chunk)
    except (OSError, ValueError) as exc:
        if not upgraded:
            handler._send(502, {"ok": False,
                                "error": f"XRH 桥升级握手失败：{exc}"})
    finally:
        _teardown()
    return True
