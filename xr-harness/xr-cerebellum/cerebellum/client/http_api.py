"""HTTP transport composed from main's existing route modules."""

from cpu_accounting import cpu_scope
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import ssl
import threading
from . import runtime as _client_runtime
from .maintenance import Maintenance, RESTART_PATH

from routes.response_mixin import ResponseMixin  # noqa: E402


# 任务卡片域的 POST 路由已下沉 routes/ 包（2026-09 拆分）：整段语句逐行搬运，
# 分发处只留一次 self._post_cards(...)；被读的 server 侧工具经宿主延迟取。
from routes.cards_mixin import CardsMixin  # noqa: E402


# VLA 后端注册表的 POST 路由已下沉 routes/ 包（2026-09 拆分）：整段语句逐行搬运。
from routes.vla_mixin import VlaMixin  # noqa: E402


# 系统/采集域与运行控制域已下沉 routes/ 包（2026-09 拆分）：整段语句逐行搬运，
# 分发处各留一次调用；被读的 server 侧工具经宿主延迟取。
from routes.run_control_mixin import RunControlMixin  # noqa: E402
from routes.system_mixin import SystemMixin  # noqa: E402


# 控制面路由已下沉 routes/ 包（2026-09 拆分）：整段语句逐行搬运。
from routes.control_plane_mixin import ControlPlaneMixin  # noqa: E402
from routes.api_v1_get_mixin import ApiV1GetMixin  # noqa: E402
# 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS，含 906 行的 POST 总分发）已下沉
# routes/post_dispatch_mixin.py（2026-09 拆分）：方法体逐行搬运，Handler 按 MRO 组合。
from routes.post_dispatch_mixin import PostDispatchMixin  # noqa: E402
# 读动词（GET/HEAD，含 226 行的 GET 总分发与 WebSocket 升级）已下沉
# routes/get_dispatch_mixin.py（2026-09 拆分）：方法体逐行搬运，Handler 按 MRO 组合。
from routes.get_dispatch_mixin import GetDispatchMixin  # noqa: E402
# 写机器面（POST /api/v1/*）已下沉 routes/api_v1_post_mixin.py（2026-09 拆分），
# 与只读机器面 routes/api_v1_get_mixin.py 对称。
from routes.api_v1_post_mixin import ApiV1PostMixin  # noqa: E402


class Handler(ApiV1GetMixin, ResponseMixin, CardsMixin, VlaMixin, SystemMixin, RunControlMixin, ControlPlaneMixin, PostDispatchMixin, GetDispatchMixin, ApiV1PostMixin, BaseHTTPRequestHandler):
    # HTTP/1.1 keep-alive（2026-09-16 远程访问优化）：默认 1.0 下每个请求重付
    # TCP+TLS 握手（广域网 2-3 RTT/请求）。所有响应路径（_send/_send_bytes/
    # _send_file/416）都带 Content-Length，持久连接安全；timeout 让挂死的
    # keep-alive 连接（关掉的浏览器标签）在 65s 后释放线程（每连接一线程模型）。
    protocol_version = "HTTP/1.1"
    timeout = 65

    def setup(self):
        super().setup()
        self._response_started = False
        self._timing_started_ns = _client_runtime.perf_timeline.now_ns()
        self._timing_request_id = f"http-{_client_runtime.uuid.uuid4().hex[:16]}"
        self._log_token = None
        # TLS 延迟握手（见 main()）：延迟包装下 do_handshake_on_connect=False，
        # 握手在此 handler 线程里完成——主线程 accept 循环因此永远不会被裸 TCP
        # 探活/误用 http:// 的客户端卡在握手 read 上。accept 侧预设的 15s 超时
        # 覆盖「连接后一言不发」的探测；握手成功立即清掉，之后与明文连接语义一致。
        if isinstance(self.connection, ssl.SSLSocket):
            self.connection.do_handshake()
            # 握手后保持 65s 读超时（不清零）：keep-alive 下空闲连接的
            # readline 超时 → handle_one_request 捕获 socket.timeout 置
            # close_connection → 线程回收（每连接一线程模型，浏览器关标签
            # 不能永久占线程）。
            self.connection.settimeout(self.timeout)

    def parse_request(self):
        """每请求（不只每连接）重置收尾守卫：keep-alive 复用同一 handler
        实例，_response_started 若跨请求残留，第二个请求会被「重复响应守卫」
        整个吞掉——连接挂起到超时（2026-09-16 实测同连接第二请求无响应）。"""
        self._response_started = False
        self._private_agent_api = False
        self._timing_started_ns = _client_runtime.perf_timeline.now_ns()
        self._timing_request_id = f"http-{_client_runtime.uuid.uuid4().hex[:16]}"
        # 请求头解析完成后才能取 X-Request-Id（setup() 时 headers 还没解析）。
        ok = super().parse_request()
        if ok:
            # 请求号优先沿用客户端给的 X-Request-Id（页面 uiJournal 的 id）：两端
            # 日志/timing 用同一个号就能直接对账「这个按钮到底有没有到后台」。
            incoming = str(self.headers.get("X-Request-Id") or "").strip()[:64]
            if incoming:
                self._timing_request_id = incoming
            self._log_token = _client_runtime.logging_setup.set_request_id(self._timing_request_id)
        return ok

    def log_message(self, fmt, *args):  # quieter logging (one line per req)
        # 走结构化日志：带时间/req/task，落 /data/cerebellum/logs（不再只进被
        # 200MB×3 轮转的 docker json-file）。
        _client_runtime.logging.getLogger("xr.http").info(
            "%s - %s", self.address_string(), fmt % args)

    def finish(self):
        # handler 线程结束：清掉请求号上下文，避免串到下一个请求。
        try:
            token = getattr(self, "_log_token", None)
            if token is not None:
                _client_runtime.logging_setup.reset_request_id(token)
        except Exception:  # noqa: BLE001
            pass
        super().finish()

    def _request_run_id(self):
        """Best-effort run id extraction for request timing correlation."""
        path = self._strip_api_prefix(_client_runtime.urlparse(self.path).path)
        match = _client_runtime.re.search(r"/runs/([^/]+)", path)
        if match:
            return _client_runtime.unquote(match.group(1))
        try:
            query = _client_runtime.parse_qs(_client_runtime.urlparse(self.path).query)
            value = query.get("task_id", [None])[0]
            return str(value) if value else None
        except Exception:
            return None

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    @staticmethod
    def _strip_api_prefix(path):
        """Accept the console's same-origin API base (`/cerebellum/...`) and alias it to the
        root API, so a stock build (CerebellumClient base '/cerebellum') can be served
        directly by this service without any reverse proxy."""
        if path in ("/cerebellum", "/cerebellum/"):
            return "/healthz"
        if path.startswith("/cerebellum/"):
            return path[len("/cerebellum"):]
        return path

    # 读动词分发（GET/HEAD）已下沉 routes/get_dispatch_mixin.py（2026-09 拆分）

    # 读动词分发（GET/HEAD）已下沉 routes/get_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    def do_POST(self):
        """Apply the process-wide control-plane request guard, then dispatch.

        ``/control-plane`` itself is excluded from the generic path map because
        its body owns lock acquire/renew/release; all legacy mutating routes are
        serialized here without changing their response shapes.
        """
        parsed = _client_runtime.urlparse(self.path)
        path = self._strip_api_prefix(parsed.path)
        safety = path == "/stop"
        maintenance = self.server.maintenance
        if path == RESTART_PATH:
            return self._restart_request(maintenance)
        guarded = maintenance.available and not safety
        if guarded and not maintenance.enter():
            self.close_connection = True
            self._send(503, {"ok": False, "error": "Platform restart in progress"})
            return
        try:
            return self._dispatch_guarded_post(path, safety)
        finally:
            if guarded:
                maintenance.leave()

    def _restart_request(self, maintenance):
        try:
            return maintenance.request(self)
        except Exception as exc:
            print(f"[maintenance] restart request failed: {type(exc).__name__}", flush=True)
            if not self._response_started:
                self._send(500, {"ok": False, "error": "Platform restart could not be prepared"})

    @cpu_scope("web")
    def _dispatch_guarded_post(self, path, safety):
        # Emergency stop must not queue behind the run-domain lock held by an
        # in-progress admission; _stop_payload itself advances the atomic stop
        # epoch and uses scoped gateway stops.  It is still serialized by the
        # gateway/state locks it actually touches.
        domains = () if safety else _client_runtime.control_plane.path_domains(path)
        try:
            with (_client_runtime._control_guarded(domains,
                                   owner=self.headers.get("X-Control-Owner", ""),
                                   token=self.headers.get("X-Control-Lock", ""),
                                   actor=self.headers.get("X-Control-Actor", ""),
                                   safety=safety)
                  if domains else _client_runtime.nullcontext()):
                return self._do_POST_unlocked()
        except _client_runtime.control_plane.ControlPlaneError as exc:
            self._send(exc.status, exc.payload())
            return
        except Exception as exc:  # noqa: BLE001
            # Never let an unexpected exception in a mutating endpoint tear
            # down the HTTP connection.  In the browser that otherwise
            # surfaces as the un-actionable ``network: Failed to fetch`` and
            # the operator cannot tell whether a click was accepted.  Keep the
            # traceback in the platform log, but return a bounded JSON error so
            # the UI can display the real failure and the request remains
            # observable.  If a handler already sent a response, writing a
            # second response is unsafe; the socket will be closed normally.
            print(f"[http] POST {path} failed: {type(exc).__name__}: {exc}",
                  flush=True)
            if getattr(self, "_response_started", False):
                return
            try:
                self._send(500, {
                    "ok": False,
                    "error": "服务器处理请求时发生异常",
                    "detail": f"{type(exc).__name__}: {exc}",
                })
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）

    # 写动词分发（POST/PATCH/PUT/DELETE/OPTIONS）已下沉 routes/post_dispatch_mixin.py（2026-09 拆分）



def create_server(host='0.0.0.0', port=None):
    """Bind an API server without starting background workers or robot motion."""
    tls_context = None
    if _client_runtime._tls_available():
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain(_client_runtime.TLS_CERT_PATH, _client_runtime.TLS_KEY_PATH)

    class DualProtocolHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True

        def get_request(self):
            sock, addr = super().get_request()
            if tls_context is None:
                return sock, addr
            sock.settimeout(0.5)
            try:
                first = sock.recv(1, socket.MSG_PEEK)
            except socket.timeout:
                first = b''
            except OSError:
                sock.close()
                raise
            if first == b'\x16':
                sock = tls_context.wrap_socket(sock, server_side=True)
            else:
                sock.settimeout(None)
            return sock, addr

    server = DualProtocolHTTPServer((host, _client_runtime.PORT if port is None else port), Handler)
    server.maintenance = Maintenance(server)
    return server


def main(host='0.0.0.0', port=None):
    server = create_server(host, port)
    inputs = None
    recovery = None
    try:
        _client_runtime.start_background_services()
        server.media_relay = _client_runtime._media_relay
        _client_runtime._install_diagnostic_handlers()
        recovery = _client_runtime._start_adapter_discovery_retry()
        inputs = _client_runtime._start_takeover_button_listener()
        print(f'cerebellum client API listening on {server.server_address}', flush=True)
        server.serve_forever()
    finally:
        if recovery is not None:
            recovery.close()
        _client_runtime.stop_background_services()
        if inputs is not None:
            inputs.close()
        _client_runtime._observation_stream().stop(timeout_s=1.0)
        server.server_close()
