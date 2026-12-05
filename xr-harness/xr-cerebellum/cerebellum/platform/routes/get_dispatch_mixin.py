#!/usr/bin/env python3
"""Handler 的读动词（2026-09 从 server.py 的 class Handler 平移）：

* do_GET：代理短路（/xbrain* /xxrh*）→ WebSocket 升级（/xxrh/ws）→ /api/v1/ 只读机器面
  （已在 routes/api_v1_get_mixin.py）→ 逐域读口分支（观测/日志/邮件/计划/运行态/任务/
  卡片/分组/UI 配置/语音能力/长程记忆/控制面）→ 静态资源兜底
* do_HEAD：同头零体（复用 do_GET 的判定，只改响应体）

方法体逐行未改（类体缩进即 4，恒等搬运）；分片里凡是要读 server 的模块级状态/工具
一律经 _srv() 延迟取——server 会 import 本模块，模块级反向依赖会成环；Handler 侧
照旧按 MRO 组合本 mixin，HTTP 行为零改动。"""


from cpu_accounting import cpu_scope
import json
import os
import time
from urllib.parse import parse_qs, unquote, urlparse

import agent_announce
import control_plane
import param_registry
import data_sources.task_cards as task_cards
from recordings import recording_vendor_bag_route
from data_sources.settings_store import display_settings


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


class GetDispatchMixin:
    @cpu_scope("web")
    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = self._strip_api_prefix(parsed.path), parsed.query
        # 统一系统事件流（GET /events）：一次 run 的全部子系统事件合成一条时间轴。
        # 独立分支、无共享前置解析，放在最前面（与 /healthz 同层）。
        if path.startswith("/media/mjpeg/"):
            self._serve_mjpeg(unquote(path[len("/media/mjpeg/"):]))
            return
        if path == "/events":
            self._send(200, _srv()._events_payload(query))
            return
        if path == "/agent-announcements":
            # Agent/MCP 写操作公告（2026-10-27）：页面轮询 ?since=<cursor> 取增量，
            # 在右上角弹吐司「Agent 把 X 从 A 改成了 B」。没有 since 就回最近 N 条
            # ——页面刚打开也能看见刚才发生过什么。
            params = parse_qs(query or "")
            raw_since = str((params.get("since", [""])[0] or "")).strip()
            limit = str((params.get("limit", ["20"])[0] or "20"))
            if raw_since:
                self._send(200, agent_announce.since(raw_since, limit=limit))
            else:
                self._send(200, agent_announce.snapshot(limit=limit))
            return
        # Versioned control API aliases.  The control-plane implementation is
        # authoritative; these resource-shaped endpoints keep CLI/MCP clients
        # independent of the legacy WebUI route names.
        # /api/v1/ 只读机器面已下沉 routes/api_v1_get_mixin.py（2026-09 拆分）：
        # 独立方法、无跨路由共享前置状态，因此可整段平移。
        if path.startswith("/api/v1/agent-runs"):
            from domains import agent_runs
            if agent_runs.dispatch(self, _srv(), "GET", path, query):
                return
        if self._get_api_v1(path, query):
            return
        if _srv()._control_ws_relay(self, path, query):
            return
        # XRH 桥 WebSocket 升级（/xxrh/api/events.*）：先于通用反向代理——101 之后
        # 的双向帧流不是 http.client 能表达的（见 _srv()._xrh_ws_relay）；非升级请求在
        # 里面原样放行（返回 False），继续走 _srv()._proxy_brain 的普通 GET 代理。
        if _srv()._xrh_ws_relay(self, path, query):
            return
        # 大脑反向代理（/xbrain* 与 /xxrh*）：先于通用路由判定——这些前缀与既有
        # API/静态路由零交集，命中即接管（含 502），不命中原样交还。
        if _srv()._proxy_brain(self, "GET", path, query):
            return
        if path == "/mcp":
            # MCP 是 stateless JSON-RPC over POST；GET 不是 SSE 端点，更不能
            # 掉进 SPA fallback 返回 index.html。明确 405，客户端探测据此改用 POST。
            self._send(405, {
                "ok": False,
                "error": "MCP 端点只接受 POST（JSON-RPC 2.0 stateless）；GET/SSE 未启用",
                "transport": "streamable-http-stateless",
                "method": "POST",
                "path": "/mcp",
            })
            return
        if path in ("/healthz", "/status"):
            if path == "/healthz" and parse_qs(query).get("live") == ["1"]:
                self._send(200, {"ok": True, "boot_id": _srv()._state_events.boot_id,
                                 "revision": _srv()._state_events.revision})
            else:
                self._send(200, _srv()._authoritative_snapshot())
        # 系统监视（2026-09-14 排障面板后端）：now=当前快照；series=时间窗降采样
        # 序列+事件带（前端曲线/归因点击的数据源）。只读，无锁持留。
        elif path == "/system/monitor/now":
            self._send(200, _srv()._sysmon_now_payload())
        elif path == "/system/monitor/series":
            self._send(200, _srv()._sysmon_series_payload(query))
        # RPC 频率/延迟双端明细（motion 服务端账 + 平台客户端账，现取不落盘）。
        elif path == "/system/monitor/rpc":
            self._send(200, _srv()._sysmon_rpc_payload())
        elif path == "/control-plane/lock":
            self._send(200, {
                "ok": True,
                "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                "lock": control_plane.public_lock(include_token=False),
            })
        elif path == "/control-plane/policy":
            self._send(200, {
                "ok": True,
                "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                "policy": control_plane.public_policy(),
            })
        elif path == "/control-plane/schema":
            self._send(200, {"ok": True, **control_plane.protocol_payload()})
        elif path == "/control-plane" or path == "/control":
            params = parse_qs(query)
            raw_domains = params.get("domains", params.get("domain", [None]))[0]
            include_robot = str(params.get("include_robot", [""])[0] or "").lower() in (
                "1", "true", "yes"
            )
            # rap 域的 Describe 是一次 gRPC 往返；页面轮询 /control-plane 时用
            # summary=1 取本地派生的投递摘要，不替每次刷新打远端。
            summary = str(params.get("summary", [""])[0] or "").lower() in (
                "1", "true", "yes"
            )
            try:
                payload = _srv()._control_plane_snapshot(
                    raw_domains, include_robot=include_robot, summary=summary)
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
            except Exception as exc:  # aggregate diagnostics are best effort
                self._send(500, {
                    "ok": False,
                    "error": f"control-plane snapshot failed: {type(exc).__name__}: {exc}",
                    "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                })
            else:
                self._send(200, payload)
        elif path == "/state":
            self._send(200, _srv()._state_payload())
        elif path.startswith("/frames/latest/"):
            stream_id = unquote(path[len("/frames/latest/"):]).strip("/")
            if stream_id.lower().endswith(".jpg"):
                stream_id = stream_id[:-4]
            if stream_id not in {item["stream_id"] for item in _srv()._system0_camera_streams()}:
                self._send(404, {"ok": False, "error": "unknown camera stream"})
                return
            try:
                frame, observed = _srv()._observation_stream().frame_bytes(stream_id)
            except LookupError as exc:
                self._send(503, {"ok": False, "error": str(exc)})
                return
            self._send_bytes(frame, "image/jpeg", headers={
                "X-XR-Observation-Id": observed.get("observation_id") or "",
                "X-XR-Frame-Age-Ms": (observed.get("cache") or {}).get("age_ms", ""),
                "X-XR-Cache-Sequence": (observed.get("cache") or {}).get("sequence", ""),
            })
        elif path.startswith("/frames/frame/"):
            # Exact frame reference used by MCP attachment.  Unlike
            # /frames/latest this must resolve the requested identity or fail
            # with an actionable not_found/expired response; it never returns
            # a newer, unrelated frame.
            tail = path[len("/frames/frame/"):].strip("/")
            encoded_stream, separator, encoded_frame = tail.partition("/")
            if not separator or not encoded_stream or not encoded_frame:
                self._send(400, {
                    "ok": False, "code": "invalid_frame_ref",
                    "error": ("帧引用需要 stream_id 与 frame_id："
                              "/frames/frame/<stream_id>/<frame_id>"),
                })
                return
            try:
                resolved = _srv()._resolve_frame_ref(
                    unquote(encoded_stream), unquote(encoded_frame))
            except LookupError as exc:
                if not getattr(exc, "code", None):
                    raise
                self._send(int(getattr(exc, "status", 404)), {
                    "ok": False,
                    "code": exc.code,
                    "error": str(exc),
                    **dict(getattr(exc, "details", None) or {}),
                })
                return
            self._send_bytes(resolved["jpeg"], resolved["content_type"], headers={
                "X-XR-Frame-Id": resolved.get("frame_id") or "",
                "X-XR-Frame-Source": resolved.get("source") or "",
                "X-XR-Frame-Timestamp-Unix-Ms": resolved.get("timestamp_unix_ms") or "",
            })
        elif path == "/obs/stream":
            from observation_preview import serve_preview
            serve_preview(self, _srv())
        elif path == "/obs":
            # The browser camera wall uses the advertised media/stream paths.
            # Reject requests from stale
            # WebUI bundles before they reach System0, otherwise an old open
            # tab can silently restart the high-rate GetObs reader after a
            # deployment. Headless/API callers without browser fetch headers
            # retain the explicit observation endpoint.
            browser_request = bool(
                self.headers.get("Referer") or self.headers.get("Sec-Fetch-Site")
            )
            streams = _srv()._system0_camera_streams()
            if browser_request and any(stream.get("whep_url") for stream in streams):
                self._send(410, {
                    "ok": False,
                    "error": "browser camera observations removed; use advertised WHEP streams",
                })
                return
            params = parse_qs(query, keep_blank_values=False)
            metadata_only = str(params.get("include_images", ["1"])[0]).lower() in {
                "0", "false", "no", "metadata"
            }
            self._send(200, _srv()._obs_payload(include_images=not metadata_only))
        elif path == "/ui-snapshot":
            # 一次调用聚合 WebUI 的全部可读面（status/plan/runtime/frames/队列）。
            payload, code = _srv()._ui_snapshot_payload(query)
            self._send(code, payload)
        elif path == "/agent-surface":
            # Agent 面聚合读（2026-10）：sections 覆盖页面上的每一个可读面
            # （settings/registries/ops/mail/events/tasks/rap/robot…）。只读、
            # 不取租约；query 与 JSON body 等价（GET 用 query）。
            params = {key: values[0] for key, values in
                      parse_qs(query, keep_blank_values=False).items()}
            for key in ("sections", "keys"):
                if key in params:
                    params[key] = [part for part in params[key].replace(",", " ").split() if part]
            try:
                payload, code = _srv()._platform_read_payload(params)
            except ValueError as exc:
                body = {"ok": False, "error": str(exc)}
                if isinstance(getattr(exc, "code", None), str):
                    body["code"] = exc.code
                if getattr(exc, "details", None) is not None:
                    body["details"] = exc.details
                self._send(getattr(exc, "status", 400) or 400, body)
            else:
                self._send(code, payload)
        elif path == "/logs":
            payload, code = _srv()._logs_payload(query)
            self._send(code, payload)
        elif path == "/mail":
            payload, code = _srv()._mail_payload(query)
            self._send(code, payload)
        elif path == "/mails":
            payload, code = _srv()._mails_payload(query)
            self._send(code, payload)
        elif path in ("/plan", "/queue"):
            # Current plan by default; ?task_id=... may inspect a historical
            # run without changing it.  /queue is a friendly alias for Agents
            # that model the Plan as a task queue.
            requested = str(parse_qs(query).get("task_id", [""])[0] or "").strip()
            payload, code = _srv()._plan_get_payload(requested or None)
            self._send(code, payload)
        elif path.startswith("/tasks/") and path.endswith("/plan"):
            task_id = unquote(path[len("/tasks/"):-len("/plan")]).strip("/")
            if not task_id:
                self._send(400, {"ok": False, "error": "invalid task_id"})
                return
            payload, code = _srv()._plan_get_payload(task_id)
            self._send(code, payload)
        elif path == "/runtime":
            # Run-local VLA/Watcher override document.  It is deliberately a
            # separate read口 from /plan: Plan edits change instructions,
            # while this document changes registered model/judge parameters.
            requested = str(parse_qs(query).get("task_id", [""])[0] or "").strip()
            payload, code = _srv()._runtime_get_payload(requested or None)
            self._send(code, payload)
        elif path.startswith("/tasks/") and path.endswith("/runtime"):
            task_id = unquote(path[len("/tasks/"):-len("/runtime")]).strip("/")
            if not task_id:
                self._send(400, {"ok": False, "error": "invalid task_id"})
                return
            payload, code = _srv()._runtime_get_payload(task_id)
            self._send(code, payload)
        elif path == "/memory/long":
            # 长期记忆桥读取（§分层模型）：大脑/小脑都可拉当前版本；缺失 scope
            # 按空文档应答（text=""、seq=0），不写任何文件。
            scope = str(parse_qs(query).get("scope", [""])[0] or "").strip()
            if not _srv()._valid_memory_scope(scope):
                self._send(400, {"error": "scope 不合法（只允许字母数字开头 + . _ -，长度 ≤64）"})
            else:
                self._send(200, _srv()._memory_long_snapshot(scope))
        elif path == "/tasks":
            # 无查询参数 = 旧契约（cap 截断平板列表）；?offset=&limit= = 行级分页
            # （组行算 1 行不拆页，total_rows/total_tasks 分别报行数与任务数）。
            self._send(200, _srv()._tasks_payload(query))
        elif path == "/groups":
            self._send(200, _srv()._groups_payload())
        elif path == "/watcher-schemes":
            self._send(200, _srv()._watcher_schemes_payload())
        elif path == "/agent-tool-profiles":
            import agent_tool_profiles
            params = parse_qs(query)
            try:
                payload = agent_tool_profiles.catalog(
                    _srv()._settings_snapshot().get("agent_tools"),
                    refresh=params.get("refresh") == ["1"])
            except ValueError as exc:
                # A stale/malformed saved selection must be actionable in the
                # panel, not an unhandled ValueError that closes the connection.
                self._send(400, {"ok": False,
                                 "error": f"已保存的工具配置无效：{exc}。"
                                          "请在工具面板重新选择并生成连接信息。"})
            else:
                self._send(200, payload)
        elif path == "/robot-tools":
            import robot_tools
            params = parse_qs(query)
            self._send(200, robot_tools.bridge().catalog(refresh=params.get("refresh") == ["1"]))
        elif path == "/system0":
            self._send(200, _srv()._system0_snapshot())
        elif path == "/system0/context":
            self._send(200, _srv()._native_context_get_payload())
        elif path == "/cache/snapshot":
            # 统一缓存池：瘦当前值 + revision/etag；带 If-None-Match 命中就 304
            # 零字节（UI 每秒轮询也只传几十字节的头部）。
            import cache_hub
            metadata = cache_hub.snapshot_metadata()
            etag = metadata["etag"]
            if etag and self.headers.get("If-None-Match") == etag:
                self._response_started = True
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            body = json.dumps(_srv()._json_safe(cache_hub.snapshot(metadata)),
                              ensure_ascii=False).encode()
            self._response_started = True
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/cache/stream":
            # 变更信号流（SSE）：只推 revision，不推数据；空闲 15s 心跳。
            _stream_cache_hub(self)
        elif path == "/cache/window":
            import cache_hub
            params = parse_qs(query, keep_blank_values=False)

            def _value(name):
                return params.get(name, [None])[0]

            def _number(name):
                raw = _value(name)
                try:
                    return float(raw) if raw not in (None, "") else None
                except (TypeError, ValueError):
                    return None

            streams = ([item for item in str(_value("streams") or "").split(",") if item]
                       or None)
            cameras = ([item for item in str(_value("cameras") or "").split(",") if item]
                       or None)
            payload = cache_hub.window(
                since_ms=_number("since_ms"), until_ms=_number("until_ms"),
                last_s=_number("last_s"),
                fps=_number("fps") or 1.0,
                streams=streams, cameras=cameras)
            self._send(200, payload)
        elif path == "/cache/bag":
            # 数据包导出（触发录制）：默认前 30 秒，视频帧来自 h264_ring 编码包环。
            import cache_hub
            params = parse_qs(query, keep_blank_values=False)

            def _value(name):
                return params.get(name, [None])[0]

            def _number(name, default):
                try:
                    return float(_value(name)) if _value(name) not in (None, "") else default
                except (TypeError, ValueError):
                    return default

            cameras = [item for item in str(_value("cameras") or "").split(",") if item] or None
            blob = cache_hub.bag(seconds=_number("seconds", 30.0),
                                 fps=_number("fps", 2.0), cameras=cameras)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
            self._send_bytes(blob, "application/zip", headers={
                "Content-Disposition": f'attachment; filename="xr-cache-bag-{stamp}.zip"'})
        elif path == "/system0/machines":
            # 清单轮询的轻量读面（默认不带能力声明，几 KB；?full=1 才带全量）。
            params = parse_qs(query, keep_blank_values=False)
            full = str(params.get("full", ["0"])[0]).lower() in {"1", "true", "yes"}
            self._send(200, _srv()._system0_machines_payload(include_capabilities=full))
        elif path.startswith("/system0/machines/"):
            payload = _srv()._system0_machines_payload(
                include_capabilities=True,
                machine_id=path[len("/system0/machines/"):])
            self._send(200 if payload.get("machine") else 404, payload)
        elif path == '/system0/simulation-policy':
            import simulation_pacing
            params = parse_qs(query)
            try:
                config = simulation_pacing.configuration(_srv(), params.get('system0', [''])[0],
                    params.get('rtc', ['false'])[0] == 'true', params.get('backend', [''])[0])
                self._send(200, {'ok': True, 'policy': config})
            except ValueError as exc:
                self._send(409, {'ok': False, 'error': str(exc)})
        elif path == "/system0/rap":
            import rap_console
            payload, code = rap_console.read(_srv(), parse_qs(query).get("system0", [None])[0])
            self._send(code, payload)
        elif path == "/system0/inputs":
            self._send(200, _srv()._system0_inputs.snapshot())
        elif path == "/system0/inputs/stream":
            _srv()._system0_inputs.relay(self, parse_qs(query).get("system0", [None])[0])
        elif path == "/params":
            # 全量 /run 参数注册表（单一声明源）：前端表单元数据 / 卡片 groups
            # 校验的权威。只读、无状态。
            self._send(200, param_registry.registry_payload())
        elif path == "/asr/capabilities":
            payload, code = _srv()._asr_capabilities_payload(
                self.headers.get("X-Cerebellum-ASR-URL"))
            self._send(code, payload)
        elif path == "/cards":
            # 任务卡片摘要列表（updated_at 倒序）；整卡取单条走 /cards/<id>。
            params = parse_qs(query, keep_blank_values=False)
            tags = params.get("tag", []) + params.get("tags", [])
            self._send(200, {"ok": True, "cards": task_cards.list_cards(
                query=params.get("query", [""])[0], tags=tags,
                card_type=params.get("card_type", params.get("type", [""]))[0],
                purpose=params.get("purpose", [""])[0],
                match=params.get("match", ["all"])[0],
                limit=params.get("limit", [None])[0],
            )})
        elif path.startswith("/cards/"):
            card_id = path[len("/cards/"):].strip()
            card = task_cards.load_card(card_id) if task_cards.CARD_ID_RE.match(card_id) else None
            if card is None:
                self._send(404, {"ok": False, "error": f"card not found: {card_id}"})
            else:
                self._send(200, {"ok": True, "card": card})
        elif path == "/config":
            self._send(200, _srv()._config_payload())
        elif path == "/ui-config":
            # 大脑/Agent 读取「页面当前配置」的集结口(settings + 浏览器草稿 +
            # 运行配置默认):只读无状态。
            self._send(200, _srv()._ui_config_payload())
        elif path == "/plan-draft":
            # 浏览器任务提交草稿托管读口(大脑「现在填了哪些」的第一来源)。
            self._send(200, {"ok": True, "draft": _srv()._plan_draft_snapshot()})
        elif path == "/ui-prefs":
            # 浏览器偏好影子读口(纯 WebUI 偏好键的页面真值;键不在影子即
            # 平台默认=页面值)。
            self._send(200, {"ok": True, **_srv()._ui_prefs_snapshot()})
        elif path == "/page-layout":
            # 页面任务提交栏分区布局(param_registry 单一声明;CLI/Agent 的
            # page 读口据此把平铺 settings 映回页面结构,不自带第二份分组表)。
            self._send(200, param_registry.page_layout_payload())
        elif path == "/platform-settings":
            # 「平台设置」页的键面(平台级容量/底座配置——这些键从不进 /run
            # 表单,页面按本声明渲染控件与取值带,不硬编码第二份)。
            self._send(200, param_registry.platform_settings_payload())
        elif path == "/xr-harness":
            # XR-Harness 接入配置读口:API Key 只回存在位+尾号,永不回明文。
            self._send(200, {"ok": True, "config": _srv()._xr_harness_public(_srv()._xr_harness_load())})
        elif path == "/settings":
            # 展示层在运行参数快照之上并上显示偏好（画面轨迹标定等）——
            # display_settings 刻意不进快照：它不能随 settings 合并进 /run。
            #
            # 密钥纪律（2026-10-27 修）：这里以前直接吐 _settings_snapshot()，
            # 而那份"进程内合并视图"**带着密钥明文**（合并视图是给 /run 发车
            # 链路用的，watcher 要拿去鉴权）。结果 GET /settings 把 vlm_api_key /
            # monitor_vlm_api_key / llm_api_key 三把钥匙全推到浏览器——与平台
            # 自己"只回 set+尾号"的声明直接矛盾，任何能打开控制台的机器都能抄走。
            # 必须走 _settings_public_snapshot()：密钥换成 *_set/*_tail 标记。
            self._send(200, {"ok": True, "settings": {
                **_srv()._settings_public_snapshot(), **display_settings()},
                "revision": _srv().settings_revision()})
        elif path.startswith("/grounding/"):
            payload, code = _srv()._grounding_payload(path.rsplit("/", 1)[-1])
            self._send(code, payload)
        elif path == "/recordings/brain-session":
            from recording_profile import session_recordings, valid_brain_session_id
            from recordings import RECORDINGS_ROOT, _valid_task_id
            session_id = parse_qs(query).get("session_id", [""])[0]
            if not valid_brain_session_id(session_id):
                self._send(400, {"error": "invalid session_id"})
            else:
                self._send(200, session_recordings(RECORDINGS_ROOT, session_id, _valid_task_id))
        elif path == "/recordings/independent":
            # Standalone Agent/direct-drive recording lifecycle.  Must be an
            # exact branch before the /recordings/ asset wildcard so the
            # existing download/manifest/video routes are never swallowed.
            import independent_recording
            params = parse_qs(query or "", keep_blank_values=True)
            machine_id = (params.get("machine_id", [None])[0]
                          if "machine_id" in params else None)
            payload, code = independent_recording.status_payload(
                machine_id=machine_id)
            self._send(code, payload)
        elif path.startswith("/recordings/") and recording_vendor_bag_route(path)[0]:
            # 厂商 bag 管理面：GET /recordings/<task_id>/vendor_bag（完整性
            # 校验 + 厂商队列视图；upload/delete 走 POST）。
            vendor_task, vendor_op = recording_vendor_bag_route(path)
            if vendor_op == "":
                code, payload = _srv()._vendor_bag_check_payload(vendor_task)
                self._send(code, payload)
            else:
                self._send(405, {"error": "method not allowed"})
        elif path == "/upload_queue":
            # 标准 bag 持久化上传队列（pending/uploading/done/failed + 近项）。
            code, payload = _srv()._upload_queue_status_payload()
            self._send(code, payload)
        elif path == "/finalize_queue":
            # 收尾持久化队列（pending/finalizing/done/failed + 暂停位）：
            # 包的编码/打包进度从任务列表之外的管理面直读。
            code, payload = _srv()._finalize_queue_status_payload()
            self._send(code, payload)
        elif path.startswith("/recordings/"):
            # defer 档按需补编：拉 manifest 时（= 有人在看这个包）顺带触发一次。
            # 幂等且非阻塞（后台线程）；重复触发只多读一次 manifest。
            if path.endswith("/manifest"):
                try:
                    _srv()._video_encode_payload(
                        path[len("/recordings/"):-len("/manifest")])
                except Exception:  # noqa: BLE001 - 触发失败不许影响 manifest 读取
                    pass
            kind, value = _srv()._recording_asset(path)
            if kind == "json":
                self._send(200, value)
            elif kind == "file":
                self._send_file(*value)
            elif kind == "error":
                self._send(value[0], value[1])
            else:
                self._send(404, {"error": "recording asset not found"})
        elif path.startswith("/runs/"):
            kind, value = _srv()._judge_frame_asset(path)
            if kind == "file":
                self._send_file(*value)
            elif kind == "error":
                self._send(value[0], value[1])
            else:
                self._send(404, {"error": "run asset not found"})
        elif not self._serve_static(path):
            self._send(404, {"error": "not found"})

    def _serve_mjpeg(self, camera_id):
        """Same-origin MJPEG proxy: browser fetches platform host, platform fetches adapter."""
        endpoint=getattr(self.server,'media_relay',None)
        if endpoint is not None:
            from observations.media_http import serve_mjpeg
            return serve_mjpeg(self,endpoint,camera_id)
        url = _srv()._system0_mjpeg_url(camera_id)
        if not url:
            self._send(404, {"ok": False, "error": f"camera {camera_id!r} has no MJPEG stream"})
            return
        import urllib.request, urllib.error
        request = urllib.request.Request(url, headers={"User-Agent": "cerebellum-media-proxy"})
        try:
            upstream = urllib.request.urlopen(request, timeout=10)
        except (urllib.error.URLError, OSError) as exc:
            self._send(502, {"ok": False, "error": f"MJPEG upstream unavailable: {exc}"})
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", upstream.headers.get(
                "Content-Type", "multipart/x-mixed-replace; boundary=frame"))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            while True:
                chunk = upstream.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            upstream.close()

    def do_HEAD(self):
        # HEAD 纪律（此前无 do_HEAD——stdlib 默认 501，XRH 导出按钮对
        # /xxrh/api/session.export 的 HEAD 探测拿不到 response.ok）：代理前缀
        # （/xbrain* 与 /xxrh*）照常走 _srv()._proxy_brain，上游真答 HEAD（http.client
        # 零体读满）；静态文件回「同 GET 的头、零体」（head=True 穿透
        # _serve_static/_send_file/_send）；其余 API 路径一律 404 头收场——平台
        # 从未承诺过 HEAD，XRH 页也不会 HEAD 平台路径，为它补一套全量 HEAD 分发
        # 只会多养一张与 do_GET 永远对不齐的表。
        parsed = urlparse(self.path)
        path, query = self._strip_api_prefix(parsed.path), parsed.query
        if _srv()._proxy_brain(self, "HEAD", path, query):
            return
        if not self._serve_static(path, head=True):
            self._send(404, {"error": "not found"}, head=True)


def _stream_cache_hub(handler) -> None:
    """缓存池变更信号：SSE 只推 revision（数据仍走 /cache/snapshot 拉取）。

    与 /system0/inputs/stream 的 NDJSON 同一个纪律：Connection: close、
    慢客户端断开只丢自己的连接，不影响采样线程和其它消费者。
    """
    import cache_hub

    cache_hub.ensure_started()
    handler._response_started = True
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.close_connection = True
    try:
        handler.connection.settimeout(10)
    except OSError:
        pass
    last_etag = None
    last_robot = -1
    last_beat = time.time()
    last_sent = 0.0
    last_robot_sent = 0.0
    # 采样是 5Hz，但 UI 的消费节奏不值得 5 req/s：SSE 最多 2 次/秒
    # （500ms 节流），配合 2.4KB 的瘦快照 ≈ 4.8KB/s，仍在预算内。
    min_interval_s = 0.5
    try:
        while True:
            metadata = cache_hub.snapshot_metadata()
            now = time.time()
            sent = False
            if metadata["etag"] != last_etag and now - last_sent >= min_interval_s:
                last_etag = metadata["etag"]
                last_sent = now
                payload = json.dumps({"revision": metadata["revision"], "etag": last_etag},
                                     ensure_ascii=False)
                handler.wfile.write(f"event: revision\ndata: {payload}\n\n".encode())
                handler.wfile.flush()
                last_beat = now
                sent = True
            # 机器人状态单独推（元数据快照走 ETag/304；位姿噪声不该让整份快照
            # 每拍都 200）。同样 500ms 节流。
            robot = cache_hub.robot_snapshot()
            robot_revision = int((robot or {}).get("revision") or 0)
            # robot 事件用独立节流（不进 HTTP 拉取，只更新本地位姿），避免被
            # revision 的节流挡掉导致界面位姿不刷新。
            if (robot is not None and robot_revision != last_robot
                    and now - last_robot_sent >= min_interval_s):
                last_robot = robot_revision
                last_robot_sent = now
                payload = json.dumps(robot, ensure_ascii=False).encode()
                handler.wfile.write(b"event: robot\ndata: " + payload + b"\n\n")
                handler.wfile.flush()
                last_beat = now
                sent = True
            if not sent and now - last_beat > 15.0:
                handler.wfile.write(b": ping\n\n")
                handler.wfile.flush()
                last_beat = now
            time.sleep(0.2)
    except (OSError, ValueError):
        pass
