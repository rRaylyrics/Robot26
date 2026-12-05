#!/usr/bin/env python3
"""Handler 的写动词分发（2026-09 从 server.py 的 class Handler 平移）：

* do_OPTIONS / do_PATCH / do_PUT / do_DELETE：预检、REST 适配动词与卡片删除
* _do_POST_unlocked：POST 总分发（代理短路 → 读体 → /mcp /events /api/v1/ → 厂商 bag →
  /takeover/reason /asr* → /control-plane → 逐域分支 → /run）
* _do_plan_mutation_* / _do_runtime_mutation_*：PATCH/PUT 的计划与运行态改写（带租约校验）

方法体逐行未改（类体缩进即 4，恒等搬运）；分片里凡是要读 server 的模块级状态/工具
一律经 _srv() 延迟取——server 会 import 本模块，模块级反向依赖会成环；Handler 侧
照旧按 MRO 组合本 mixin，self._do_POST_unlocked() 等调用点零改动。"""

import io
import json
import os
import time
import urllib.parse
import uuid
from contextlib import nullcontext
from urllib.parse import parse_qs, unquote, urlparse

from observations.media_http import dispatch as dispatch_media

import control_plane
import perf_timeline
import data_sources.task_cards as task_cards
from recordings import (
    recording_standard_bag_route,
    recording_vendor_bag_route,
    recording_video_encode_route,
)
from run_request import RequestError, parse_run_request


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


class PostDispatchMixin:
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Task-Id, X-Timestamp-Ms, X-Asr-Text, "
            "X-Cerebellum-ASR-URL, X-Cerebellum-ASR-Config, "
            "X-Control-Owner, X-Control-Lock, X-Control-Actor",
        )
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_DELETE(self):
        """Guard card deletion with the same cross-domain lease as card import.

        DELETE has no JSON body, so the optional owner/token are carried in the
        ``X-Control-*`` headers.  Safety endpoints are not routed here.
        """
        parsed = urlparse(self.path)
        path = self._strip_api_prefix(parsed.path)
        domains = control_plane.path_domains(path)
        try:
            with (_srv()._control_guarded(domains,
                                   owner=self.headers.get("X-Control-Owner", ""),
                                   token=self.headers.get("X-Control-Lock", ""),
                                   actor=self.headers.get("X-Control-Actor", ""))
                  if domains else nullcontext()):
                return self._do_DELETE_unlocked()
        except control_plane.ControlPlaneError as exc:
            self._send(exc.status, exc.payload())
            return

    def _do_DELETE_unlocked(self):
        parsed = urlparse(self.path)
        path = self._strip_api_prefix(parsed.path)
        if path.startswith(('/media/whep/','/media/sessions/')) and dispatch_media(
                self,path,getattr(getattr(self,'server',None),'media_relay',None)):
            return
        # 任务卡片删除（专业模式卡片库管理入口）：全台唯一的 DELETE 路由。
        if path.startswith("/cards/") and path.count("/") == 2:
            card_id = path[len("/cards/"):].strip()
            if not task_cards.CARD_ID_RE.match(card_id):
                self._send(400, {"ok": False, "error": "card_id 不合法"})
                return
            if task_cards.delete_card(card_id):
                self._send(200, {"ok": True})
            else:
                self._send(404, {"ok": False, "error": f"card not found: {card_id}"})
            return
        self._send(404, {"error": "not found"})

    def _do_POST_unlocked(self):
        parsed = urlparse(self.path)
        path = self._strip_api_prefix(parsed.path)
        if path.startswith(('/media/whep/','/media/sessions/')) and dispatch_media(
                self,path,getattr(getattr(self,'server',None),'media_relay',None)):
            return
        # 大脑反向代理（/xbrain* 与 /xxrh*）：先于通用路由判定（见 do_GET）。
        # body 由代理内部按需读取；未命中时原样交还，下方照常统一读体。
        if _srv()._proxy_brain(self, "POST", path, parsed.query):
            return
        if path.startswith("/api/v1/agent-runs"):
            from domains import agent_runs
            if agent_runs.dispatch(self, _srv(), "POST", path, parsed.query):
                return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if path in ("/recordings/independent/start",
                    "/recordings/independent/stop"):
            # Exact branches precede the package/asset wildcards; the handler
            # only parses JSON and delegates the lifecycle to the manager.
            try:
                req = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            if not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            import independent_recording
            actor = self.headers.get("X-Control-Actor", "")
            if path.endswith("/start"):
                payload, code = independent_recording.start_session(
                    req, actor=actor)
            else:
                payload, code = independent_recording.stop_session(
                    req, actor=actor)
            self._send(code, payload)
            return
        if path == "/agent-tool-presets/prepare":
            # Kept for the WebUI/API shape, repurposed: no Harness preset is
            # built.  It freezes one System1 profile and returns the direct
            # MCP URL plus the X-Tool-Profile header to copy.
            try:
                req = json.loads(raw.decode() or "{}")
                if not isinstance(req, dict):
                    raise ValueError("request must be a JSON object")
                public_origin = ""
                if req == {}:
                    selection = _srv()._settings_snapshot().get("agent_tools")
                elif set(req) == {'selection'}:
                    # Explicit null means the ordinary header-free MCP surface,
                    # even when a saved selection exists.
                    selection = req['selection']
                elif set(req) == {'selection', 'public_origin'}:
                    selection = req['selection']
                    public_origin = req['public_origin']
                elif ('profile' in req
                      and set(req) <= {'profile', 'tools', 'public_origin'}):
                    selection = {key: req[key] for key in ('profile', 'tools')
                                 if key in req}
                    public_origin = req.get('public_origin', "")
                else:
                    raise ValueError("send {} for saved selection, {selection:null|{profile,tools}}, or {profile,tools}; optional public_origin is the browser/deployment origin")
                if public_origin in (None, ""):
                    # The browser's own Origin is the exact public origin even
                    # behind HTTPS/reverse proxies.  Never infer it from the
                    # server bind address.
                    public_origin = self.headers.get("Origin", "")
                if public_origin == "null":
                    public_origin = ""
                if not isinstance(public_origin, str):
                    raise ValueError("public_origin must be an HTTP(S) origin string")
                import system1_tool_profiles
                self._send(200, system1_tool_profiles.prepare(
                    selection, base_url=public_origin))
            except (ValueError, RuntimeError, OSError) as exc:
                self._send(409, {"ok": False, "error": str(exc)})
            return
        if path == "/robot-tools/call":
            import robot_tools
            bridge = robot_tools.bridge()
            try:
                req = json.loads(raw.decode() or "{}")
                if not isinstance(req, dict) or set(req) != {"name", "arguments"}:
                    raise ValueError("需要 name 和 arguments")
                if not isinstance(req["arguments"], dict):
                    raise ValueError("arguments 必须是 JSON object")
                profile = self.headers.get("X-Tool-Profile", "")
                manifest = None
                if profile:
                    from system1_tool_profiles import load_manifest
                    manifest = load_manifest(profile)
                    import agent_tool_profiles
                    agent_tool_profiles.operation_allowed(
                        req["name"], req["arguments"], manifest['groups'])
                elif not (
                    req["name"] in (bridge.READ_ONLY_TOOLS | bridge.SAFETY_TOOLS)
                    or (req["name"] == "execute_action"
                        and req["arguments"].get("confirm_motion") is not True)
                ):
                    # An unprofiled proxy is a legacy read/preview surface.  It
                    # must not become a second, unfiltered robot-write endpoint.
                    raise PermissionError(
                        "机器人写操作需要显式工具配置（X-Tool-Profile）")
                result = bridge.call(req["name"], req["arguments"],
                    # This is an unauthenticated loopback/HTTP surface like /mcp:
                    # bind the policy role at the deployment, never from the
                    # caller's X-Control-Actor header.  Owner/lock also stay
                    # with the platform client default; an opaque lease token
                    # may only arrive through the authenticated control-plane
                    # write tool, not this robot proxy.
                    actor=os.environ.get("CEREBELLUM_MCP_ACTOR", "agent"),
                    server=_srv(), tool_manifest=manifest)
                self._send(200, result)
            except PermissionError as exc:
                self._send(403, {"ok": False, "error": str(exc)})
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
            except RuntimeError as exc:
                self._send(409, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send(502, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        if path == "/mcp":
            # 平台自带的 MCP（同一进程、同一端口）：工具面 = 7 核心 + 设备 RAP，
            # 外加旧的 xr.* 工具做兼容。协议编解码在 platform/agent_mcp.py。
            message = None
            try:
                message = json.loads(raw.decode() or "{}")
                if not isinstance(message, dict):
                    raise ValueError("invalid json-rpc request")
                # MCP is an untrusted Agent surface: never promote the
                # caller-supplied X-Control-Actor header into a policy role.
                # The deployment binds the MCP role once (env/default), just
                # like the stdio adapter's --actor.  REST/UI keep using their
                # own header on /control-plane and /agent-surface/write.
                options = {"actor": os.environ.get("CEREBELLUM_MCP_ACTOR", "agent")}
                # The profile header only selects a signed, frozen manifest;
                # it is not an actor/owner credential.  Owner and lock remain
                # transport/client defaults so this unauthenticated endpoint
                # cannot be used to claim another lease owner.
                tool_profile = self.headers.get("X-Tool-Profile", "")
                if tool_profile:
                    options["tool_profile"] = tool_profile
                # The central integration assembles one ExtensionRegistry and
                # snapshots selected("mcp-toolset") at boot.  Pass that same
                # lookup through every RPC so an ordinary or frozen tools/call
                # never re-reads the profile.  An assembly failure keeps the
                # core MCP wire alive with the toolset surface off.
                toolset_lookup = getattr(_srv(), "_mcp_toolset_lookup", None)
                if toolset_lookup is None:
                    assemble = getattr(_srv(), "_assemble_mcp_toolset_lookup", None)
                    if callable(assemble):
                        try:
                            toolset_lookup = assemble()
                        except Exception:  # noqa: BLE001 - optional extension
                            toolset_lookup = None
                if toolset_lookup is not None:
                    options["toolset_lookup"] = toolset_lookup
                address = getattr(getattr(self, "server", None), "server_address", None)
                if address:
                    host, port = address[:2]
                    host = "127.0.0.1" if host == "0.0.0.0" else "::1" if host == "::" else host
                    host = f"[{host}]" if ":" in host else host
                    # Use the bound listener, never the untrusted Host header.
                    options["base_url"] = f"http://{host}:{port}"
                payload, code = _srv()._agent_mcp_rpc(message, **options)
                self._send(code, payload)
            except Exception as exc:  # noqa: BLE001 - JSON-RPC errors are data
                self._send(200, {"jsonrpc": "2.0",
                                 "id": message.get("id") if isinstance(message, dict) else None,
                                 "error": {"code": -32000, "message": str(exc)}})
            return
        # Agent 面写事务（2026-10）：一次请求提交多条 {path,value} 变更，平台
        # 自动取/放租约并做参数级回滚。与 /mcp 同层：body 已读完，独立分支不
        # 碰后面的共享前置解析。
        if path == "/agent-surface/write":
            try:
                req = json.loads(raw.decode() or "{}")
                if not isinstance(req, dict):
                    raise ValueError("invalid json")
                payload, code = _srv()._platform_write_payload(
                    req,
                    actor=self.headers.get("X-Control-Actor", ""),
                    owner=self.headers.get("X-Control-Owner", ""),
                    lock_token=self.headers.get("X-Control-Lock", ""),
                )
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
            except ValueError as exc:
                status = getattr(exc, "status", 400) or 400
                body = {"ok": False, "error": str(exc)}
                code_value = getattr(exc, "code", None)
                if isinstance(code_value, str) and code_value:
                    body["code"] = code_value
                details = getattr(exc, "details", None)
                if details is not None:
                    body["details"] = details
                self._send(status, body)
            except Exception as exc:  # noqa: BLE001 - surfaced, never swallowed
                self._send(500, {"ok": False,
                                 "error": f"agent-surface write failed: {type(exc).__name__}: {exc}"})
            else:
                self._send(code, payload)
            return
        # 客户端交互事件上报（键盘 / 按钮 / 弹窗 / 语音）→ 本 run 的统一事件流。
        # 与 /mcp 同层：body 已读完，独立分支不碰后面的共享前置解析。
        if path == "/events":
            try:
                body = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            payload, code = _srv()._client_event_payload(body)
            self._send(code, payload)
            return
        if path.startswith("/api/v1/"):
            self._post_api_v1(path, raw)
            return
        # 厂商 bag 上传/删除端点已下线（2026-09-16 用户定调：上传通道只保留
        # 自研标准 bag——厂商 UploadRecordBags 只认它自己录的 bag，我们的 tar
        # 点名上传直接 failed_bags，留着只会让人点错。GET 完整性对账仍在）。
        std_task, std_op = recording_standard_bag_route(path)
        if std_task and std_op in ("upload", "enqueue", "repair", "export"):
            # 自研标准 bag（rosbag-parse 契约 tar）上传通道，凭证走厂商同款配置
            # 目录下的 standard_bag.json；body {"bag_name"?, "timeout_s"?}。
            #   upload  = 现在就传一次（同步，返回真实结果）
            #   enqueue = 交给持久化队列（后台重试/断点续传，见 upload_queue.py）
            #   repair  = 崩窗收尾自愈（补账/补导；{"enqueue":true} 顺带入队）
            # upload/enqueue 在「记账没有标准 bag」时也会先自动走同一套修复再
            # 继续（standard_bag_repair.py）——一条 404 自己长好，不用人工介入。
            try:
                req = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError:
                self._send(400, {"error": "invalid json"})
                return
            if not isinstance(req, dict):
                self._send(400, {"error": "invalid json"})
                return
            if std_op == "export":
                from recordings import request_standard_bag_export
                code, payload = request_standard_bag_export(std_task)
            elif std_op == "enqueue":
                code, payload = _srv()._standard_bag_enqueue_payload(std_task, req)
            elif std_op == "repair":
                code, payload = _srv()._standard_bag_repair_payload(std_task, req)
            else:
                code, payload = _srv()._standard_bag_upload_payload(std_task, req)
            self._send(code, payload)
            return
        vid_task, vid_op = recording_video_encode_route(path)
        if vid_task and vid_op == "encode":
            # defer 档按需补编：幂等；真正编码在收尾队列的后台线程里跑，
            # 本请求立刻返回当前状态（回看页轮询 manifest 看视频何时就绪）。
            code, payload = _srv()._video_encode_payload(
                vid_task, {"trigger": "api"})
            self._send(code, payload)
            return
        if path == "/upload_queue/drain":
            # 手动催一轮上传队列（后台线程跑，立即返回；结果看 GET /upload_queue）。
            code, payload = _srv()._upload_queue_drain_payload()
            self._send(code, payload)
            return
        if path == "/upload_queue/pause":
            code, payload = _srv()._upload_queue_pause_payload()
            self._send(code, payload)
            return
        if path == "/upload_queue/resume":
            code, payload = _srv()._upload_queue_resume_payload()
            self._send(code, payload)
            return
        if path == "/upload_queue/cancel":
            try:
                cancel_req = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError:
                cancel_req = {}
            if not isinstance(cancel_req, dict):
                cancel_req = {}
            code, payload = _srv()._upload_queue_cancel_payload(cancel_req)
            self._send(code, payload)
            return
        if path == "/upload_queue/hold":
            # 扣住一条排队项（「取消排队」，用户 2026-09-18）：pending 项直接
            # held；在传项转 cancel_active 语义（分片边界停、账本留、回写 held）。
            try:
                hold_req = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError:
                hold_req = {}
            if not isinstance(hold_req, dict):
                hold_req = {}
            code, payload = _srv()._upload_queue_hold_payload(hold_req)
            self._send(code, payload)
            return
        if path == "/upload_queue/discard":
            # 彻底取消一条上传（「取消上传任务」，用户 2026-09-18）：从队列删
            # 除记录（连同账本）；在传项分片边界停后删。与 hold（=暂停）相对。
            try:
                discard_req = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError:
                discard_req = {}
            if not isinstance(discard_req, dict):
                discard_req = {}
            code, payload = _srv()._upload_queue_discard_payload(discard_req)
            self._send(code, payload)
            return
        if path == "/finalize_queue/drain":
            # 手动催一轮收尾队列（后台线程跑，立即返回；结果看 GET /finalize_queue）。
            code, payload = _srv()._finalize_queue_drain_payload()
            self._send(code, payload)
            return
        if path == "/finalize_queue/pause":
            code, payload = _srv()._finalize_queue_pause_payload()
            self._send(code, payload)
            return
        if path == "/finalize_queue/resume":
            code, payload = _srv()._finalize_queue_resume_payload()
            self._send(code, payload)
            return
        if path == "/finalize_queue/requeue":
            # failed 项重排（可选 body {task_id, force?}；缺省批量重排 failed）。
            try:
                requeue_req = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError:
                requeue_req = {}
            if not isinstance(requeue_req, dict):
                requeue_req = {}
            code, payload = _srv()._finalize_queue_requeue_payload(requeue_req)
            self._send(code, payload)
            return
        if path == "/takeover/reason":
            payload, code = _srv()._takeover_reason_payload(raw, self.headers)
            self._send(code, payload)
            return
        if path == "/asr/marker":
            # F5.3: 录音窗口边界（begin/end）——JSON 体，先于音频透传分支。
            try:
                marker_req = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                marker_req = None
            if not isinstance(marker_req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            payload, code = _srv()._asr_marker_payload(marker_req, self.headers)
            self._send(code, payload)
            return
        if path == "/asr" or path.startswith("/asr/"):
            # 语音纠偏输入（批量 /asr + 流式会话 /asr/stream/...）：body 是原始音频
            # 字节（非 JSON）——必须在通用 JSON 解析之前消费并返回，二进制会让下面
            # 的 json.loads 走 UnicodeDecodeError。
            # F5.3: 每次透传落一行 asr_used.jsonl（平台收到/返回的时刻、文本、
            # language）——识别耗时与结果从此有档；task_id 缺省取活动 run。
            with _srv()._state_lock:
                asr_task_id = str(_srv()._active.get("task_id") or "").strip()
            header_task = str(self.headers.get("X-Task-Id", "")).strip()
            asr_task_id = (header_task if header_task
                           and _srv()._valid_task_id(header_task) else asr_task_id)
            asr_received_ms = int(time.time() * 1000)
            # 语音识别与原始录音留存解耦：批量 /asr 的原体先进 <run>/audio/
            # （ASR 未配置/识别失败也照存——音频本身就是数据，时间轴按平台
            # 墙钟对齐），随后再按开关决定要不要送上游识别。
            retain_only = (
                str(self.headers.get("X-Cerebellum-ASR-Mode", "")).strip().lower()
                == "retain")
            retain_info = {"file": None, "level": None,
                           "silent": False, "deduped": None}
            if path == "/asr" and length > 0:
                # F13：留存决策连元信息一起拿（近乎无声不落盘、同一次说话的重复
                # 留存复用已有文件），台账据此记 level/silent/deduped。
                retain_info = _srv()._asr_audio_retain_info(
                    asr_task_id, raw, self.headers.get("Content-Type", ""),
                    asr_received_ms)
            audio_file = retain_info["file"]
            if retain_only:
                # 前端「识别」开关关着/地址未配：只留录音不调上游（留错了也
                # 只是数据多占几 KB——音频不缺档比请求漂亮重要）。
                payload, code = ({"ok": True, "retained": True,
                                  "audio_file": audio_file}, 200)
            else:
                payload, code = _srv()._asr_payload(raw if length > 0 else b"",
                                             self.headers.get("Content-Type", ""),
                                             path=path,
                                             url_override=self.headers.get("X-Cerebellum-ASR-URL"),
                                             config_override=self.headers.get(
                                                 "X-Cerebellum-ASR-Config"))
            _srv()._asr_used_write(asr_task_id, path=path,
                            audio_bytes=length, payload=payload, code=code,
                            received_ms=asr_received_ms,
                            returned_ms=int(time.time() * 1000),
                            audio_file=audio_file, retained=retain_only,
                            level=retain_info["level"],
                            silent=retain_info["silent"],
                            deduped=retain_info["deduped"])
            self._send(code, payload)
            return
        bad_json = False
        try:
            req = json.loads(raw.decode() or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            req = {}
            bad_json = True
        if path in ("/control-plane", "/control"):
            if bad_json or not isinstance(req, dict):
                self._send(400, {
                    "ok": False,
                    "error": "invalid json",
                    "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                })
                return
            try:
                payload, code = _srv()._control_plane_operation(req, self.headers)
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
                return
            except (ValueError, TypeError) as exc:
                self._send(400, {
                    "ok": False,
                    "error": str(exc),
                    "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                })
                return
            except OSError as exc:
                self._send(500, {
                    "ok": False,
                    "error": f"control-plane operation failed: {exc}",
                    "control_plane_version": control_plane.CONTROL_PLANE_VERSION,
                })
                return
            self._send(code, payload)
            return
        # 控制面域：路由体已下沉 routes/control_plane_mixin.py
        # 域方法可能以裸 return 结束（历史写法），_handled 把「已发过响应」也算已处理：
        # 否则请求会继续往下走到兜底 404，同一请求写出第二份响应体。
        if self._handled(self._post_control_plane(path, req, bad_json, self.headers)):
            return
        if self._handled(self._post_domain_routes(path, req, bad_json, parsed)):
            return
        if path != "/run":
            self._send(404, {"error": "not found"})
            return
        if bad_json:
            self._send(400, {"error": "invalid json"})
            return
        # /run 纯验证段（settings 三态合并 → 摘键 → explicit 覆盖、REMOVED_RUN_FIELDS
        # 400、各字段带外 400、409 group_closed、watcher 判定头解析、VLA 白名单、
        # grounding 就绪）已平移同级 run_request.py（Step 3/4 拆分，行为与 wire 协议
        # 零变化；tests/test_run_request.py 先行直接单测锁语义）。验证失败直接回传
        # (status, body)，与拆分前的状态码/响应体逐字一致。
        payload, code = _srv()._submit_run_unlocked(
            req, timing_started_ns=getattr(self, '_timing_started_ns', None),
            timing_request_id=getattr(self, '_timing_request_id', None))
        self._send(code, payload)

    def _do_plan_mutation_verb(self):
        """PATCH/PUT adapter for the task Plan API.

        Most existing platform writes are POST-only; keeping this tiny adapter
        lets generic REST/MCP clients use their natural PATCH verb without
        duplicating the large POST router above.
        """
        parsed = urlparse(self.path)
        path = self._strip_api_prefix(parsed.path)
        is_plan = (
            path in ("/plan", "/queue")
            or (path.startswith("/tasks/") and path.endswith("/plan"))
        )
        is_runtime = (
            path == "/runtime"
            or (path.startswith("/tasks/") and path.endswith("/runtime"))
        )
        if not (is_plan or is_runtime):
            self._send(404, {"error": "not found"})
            return
        # PATCH/PUT are mutating verbs too: apply the same process-wide control
        # plane lease as POST /plan.  This matters when an operator has locked
        # the run domain against autonomous Agent edits.  With no active lease,
        # _srv()._control_guarded keeps the legacy transient-guard behaviour.
        domains = control_plane.path_domains(path)
        try:
            with (_srv()._control_guarded(
                    domains,
                    owner=self.headers.get("X-Control-Owner", ""),
                    token=self.headers.get("X-Control-Lock", ""),
                    actor=self.headers.get("X-Control-Actor", ""))
                  if domains else nullcontext()):
                if is_runtime:
                    self._do_runtime_mutation_unlocked(path, parsed.query)
                else:
                    self._do_plan_mutation_unlocked(path, parsed.query)
        except control_plane.ControlPlaneError as exc:
            self._send(exc.status, exc.payload())

    def _do_plan_mutation_unlocked(self, path=None, query=""):
        """Read and apply a PATCH/PUT Plan body after lease validation."""
        if path is None:
            parsed = urlparse(self.path)
            path = self._strip_api_prefix(parsed.path)
            query = parsed.query
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if path in ("/recordings/independent/start",
                    "/recordings/independent/stop"):
            # Exact branches precede the package/asset wildcards; the handler
            # only parses JSON and delegates the lifecycle to the manager.
            try:
                req = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            if not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            import independent_recording
            actor = self.headers.get("X-Control-Actor", "")
            if path.endswith("/start"):
                payload, code = independent_recording.start_session(
                    req, actor=actor)
            else:
                payload, code = independent_recording.stop_session(
                    req, actor=actor)
            self._send(code, payload)
            return
        try:
            req = json.loads(raw.decode() or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"ok": False, "error": "invalid json"})
            return
        if not isinstance(req, dict):
            self._send(400, {"ok": False, "error": "invalid json"})
            return
        route_task = None
        if path.startswith("/tasks/") and path.endswith("/plan"):
            route_task = unquote(path[len("/tasks/"):-len("/plan")]).strip("/")
            if not route_task:
                self._send(400, {"ok": False, "error": "invalid task_id"})
                return
        elif path in ("/plan", "/queue"):
            route_task = str(parse_qs(query).get("task_id", [""])[0] or "").strip()
        payload, code = _srv()._plan_edit_payload(req, route_task)
        # 「指令切换/修改」：队列改签进统一事件流（切换那些由判定头的
        # watcher_step_advance 记，改签只有这里知道）。
        _srv()._emit_system_event(
            "plan.edit",
            "指令清单改签" + ("成功" if code == 200 else f"失败({code})")
            + (f"：{payload.get('error')}" if payload.get("error") else ""),
            level="info" if code == 200 else "warn",
            route_task=route_task or None, revision=payload.get("revision"),
            operation=str(req.get("operation") or req.get("op") or "patch"))
        self._send(code, payload)

    def _do_runtime_mutation_unlocked(self, path=None, query=""):
        """Read and apply a PATCH/PUT runtime override body after lease checks."""
        if path is None:
            parsed = urlparse(self.path)
            path = self._strip_api_prefix(parsed.path)
            query = parsed.query
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if path in ("/recordings/independent/start",
                    "/recordings/independent/stop"):
            # Exact branches precede the package/asset wildcards; the handler
            # only parses JSON and delegates the lifecycle to the manager.
            try:
                req = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            if not isinstance(req, dict):
                self._send(400, {"ok": False, "error": "invalid json"})
                return
            import independent_recording
            actor = self.headers.get("X-Control-Actor", "")
            if path.endswith("/start"):
                payload, code = independent_recording.start_session(
                    req, actor=actor)
            else:
                payload, code = independent_recording.stop_session(
                    req, actor=actor)
            self._send(code, payload)
            return
        try:
            req = json.loads(raw.decode() or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"ok": False, "error": "invalid json"})
            return
        if not isinstance(req, dict):
            self._send(400, {"ok": False, "error": "invalid json"})
            return
        route_task = None
        if path.startswith("/tasks/") and path.endswith("/runtime"):
            route_task = unquote(path[len("/tasks/"):-len("/runtime")]).strip("/")
            if not route_task:
                self._send(400, {"ok": False, "error": "invalid task_id"})
                return
        else:
            route_task = str(parse_qs(query).get("task_id", [""])[0] or "").strip()
        payload, code = _srv()._runtime_edit_payload(req, route_task)
        self._send(code, payload)

    def do_PATCH(self):
        parsed = urlparse(self.path)
        path = self._strip_api_prefix(parsed.path)
        if path == "/api/v1/config":
            # PATCH /api/v1/config is the same settings-domain write as POST
            # /api/v1/config and the legacy /settings route.  Without this
            # guard an external writer could interleave with an agent-surface
            # transaction between its CAS check and its store commit.
            domains = control_plane.path_domains(path)
            try:
                with (_srv()._control_guarded(
                        domains,
                        owner=self.headers.get("X-Control-Owner", ""),
                        token=self.headers.get("X-Control-Lock", ""),
                        actor=self.headers.get("X-Control-Actor", ""))
                      if domains else nullcontext()):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    try:
                        req = json.loads(self.rfile.read(length).decode() or "{}")
                        values = req.get("values") if isinstance(req, dict) and isinstance(req.get("values"), dict) else req
                        payload, code = _srv()._post_settings(values if isinstance(values, dict) else {})
                    except Exception as exc:
                        payload, code = {"ok": False, "error": str(exc)}, 400
            except control_plane.ControlPlaneError as exc:
                self._send(exc.status, exc.payload())
                return
            self._send(code, payload)
            return
        self._do_plan_mutation_verb()

    def do_PUT(self):
        self._do_plan_mutation_verb()

    def _post_domain_routes(self, path, req, bad_json, parsed):
        if path == "/settings":
            if bad_json:
                self._send(400, {"error": "invalid json"})
                return True
            payload, code = _srv()._post_settings(req)
            self._send(code, payload)
            return True
        if (path in ("/plan", "/queue")
                or (path.startswith("/tasks/") and path.endswith("/plan"))):
            # Runtime Plan mutation (hot-swap queue).  Unlike /plan-draft this
            # writes the active run's plan.json and is addressed by task_id so
            # an Agent cannot accidentally edit a newer run after a restart.
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            route_task = None
            if path.startswith("/tasks/") and path.endswith("/plan"):
                route_task = unquote(path[len("/tasks/"):-len("/plan")]).strip("/")
                if not route_task:
                    self._send(400, {"ok": False, "error": "invalid task_id"})
                    return True
            elif path in ("/plan", "/queue"):
                # Allow the same task-id addressing on a query-string form as
                # GET /plan?task_id=...; this is convenient for generic MCP
                # clients that cannot interpolate a path segment.
                route_task = str(parse_qs(parsed.query).get("task_id", [""])[0] or "").strip()
            payload, code = _srv()._plan_edit_payload(req, route_task)
            self._send(code, payload)
            return True
        if path == "/runtime" or (path.startswith("/tasks/") and path.endswith("/runtime")):
            # Run-local VLA/Watcher override mutation.  The outer do_POST
            # control-plane guard already enforces actor policy and any held
            # run lease; this helper performs task-id resolution, registry
            # validation and revision CAS.
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            route_task = None
            if path.startswith("/tasks/"):
                route_task = unquote(path[len("/tasks/"):-len("/runtime")]).strip("/")
                if not route_task:
                    self._send(400, {"ok": False, "error": "invalid task_id"})
                    return True
            else:
                route_task = str(parse_qs(parsed.query).get("task_id", [""])[0] or "").strip()
            payload, code = _srv()._runtime_edit_payload(req, route_task)
            self._send(code, payload)
            return True
        if path.startswith("/teleop-test"):
            # 遥操测试（2026-09-16）：不开 run 直接起停厂商遥操 + 诊断录制。
            # 状态轮询无请求体；start/stop 接受空 JSON {}。
            if path.endswith("/start"):
                if bad_json:
                    self._send(400, {"ok": False, "error": "invalid json"})
                    return True
                payload, code = _srv()._teleop_test_start(req)
                self._send(code, payload)
                return True
            if path.endswith("/stop"):
                if bad_json:
                    self._send(400, {"ok": False, "error": "invalid json"})
                    return True
                payload, code = _srv()._teleop_test_stop(req)
                self._send(code, payload)
                return True
            if path.endswith("/status"):
                payload, code = _srv()._teleop_test_status()
                self._send(code, payload)
                return True
            self._send(404, {"ok": False, "error": "unknown teleop-test endpoint"})
            return True
        if path.startswith("/calibrate/hand-eye"):
            if path.endswith("/start"):
                if bad_json:
                    self._send(400, {"ok": False, "error": "invalid json"})
                    return True
                payload, code = _srv()._hand_eye_start(req)
                self._send(code, payload)
                return True
            if path.endswith("/status"):
                payload, code = _srv()._hand_eye_status()
                self._send(code, payload)
                return True
            if path.endswith("/cancel"):
                if bad_json:
                    self._send(400, {"ok": False, "error": "invalid json"})
                    return True
                payload, code = _srv()._hand_eye_cancel(req)
                self._send(code, payload)
                return True
            self._send(404, {"ok": False, "error": "unknown hand-eye endpoint"})
            return True
        if path == "/plan-draft":
            # 浏览器表单编辑防抖同步(托管,平台不消费);清洗与 WebUI 表单同源同步,
            # unknown 键丢弃、内容只看:「指令字段 + Plan 队列步骤」。
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._post_plan_draft(req)
            self._send(code, payload)
            return True
        if path == "/ui-prefs":
            # 浏览器偏好影子写口(防抖);白名单外键/非法值静默丢弃。
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._post_ui_prefs(req)
            self._send(code, payload)
            return True
        if path == "/xr-harness":
            # XR-Harness 接入配置保存:缺省键保持、Key 空串=清除;保存即同步
            # 拉起器 env(三个 XR_MODEL_* 键),其余行不动。
            if bad_json:
                self._send(400, {"ok": False, "error": "invalid json"})
                return True
            payload, code = _srv()._post_xr_harness(req)
            self._send(code, payload)
            return True
        if path == "/xr-harness/probe":
            # 启用前置联通性自检:GET {base}/models;探不通也 200(ok=False),
            # 模型名不在端点列表时 model_listed=False 供页面提示。
            payload, code = _srv()._xr_harness_probe()
            self._send(code, payload)
            return True
        # ── 任务卡片域（数采模式批次二接线）── 路由体已下沉 routes/cards_mixin.py
        if self._handled(self._post_cards(path, req, bad_json)):
            return True
        # VLA 后端注册表（WebUI「自定义 VLA 接入」面板）：保存 = upsert 进注册表
        # VLA 后端注册表域：路由体已下沉 routes/vla_mixin.py
        if self._handled(self._post_vla(path, req, bad_json)):
            return True
        # 系统与采集域：路由体已下沉 routes/system_mixin.py
        if self._handled(self._post_system(path, req, bad_json)):
            return True
        # 运行控制与人工判定域：路由体已下沉 routes/run_control_mixin.py
        if self._handled(self._post_run_control(path, req, bad_json)):
            return True
        if path == "/mail":
            if bad_json:
                self._send(400, {"error": "invalid json"})
                return True
            # 收件先落盘再分发（mail node P0）：校验全过的件先原子落持久
            # mailbox（重启不丢、可按 thread/correlation 审计），再做长期记忆
            # 写。落盘失败不阻塞分发（mail_stored=False 诚实外露）——业务写
            # 与大脑重发幂等，审计副本缺失不构成拒收理由。
            rejected = _srv()._memory_long_mail_validate(req)
            if rejected is not None:
                self._send(rejected[1], rejected[0])
                return True
            mail_stored = None
            try:
                mail_stored = _srv().mail_node()[0].deliver(req)
            except Exception:
                mail_stored = None
            payload, code = _srv()._memory_long_mail_apply(req)
            payload["mail_stored"] = mail_stored if mail_stored else False
            self._send(code, payload)
            return True
        if path == "/memory/long":
            self._send(410, {"error": "长期记忆写入已迁移到 POST /mail event=long_memory_update"})
            return True
        # Operator closes a long-horizon group (closure is a deliberate act — never a
        # timeout). /groups/<group_id>/close only.
        if path.startswith("/groups/") and path.endswith("/close"):
            group_id = unquote(path[len("/groups/"):-len("/close")]).strip("/")
            if not _srv()._valid_group_id(group_id):
                self._send(400, {"error": "invalid group_id"})
                return True
            entry, code = _srv()._group_close(group_id)
            if entry is None:
                self._send(code, {"error": "长程任务不存在", "group_id": group_id})
                return True
            self._send(code, {"ok": True, "group": entry})
            return True
        return False

    # _post_api_v1 已下沉 routes/api_v1_post_mixin.py（2026-09 拆分，与 GET 侧机器面模块对称）
