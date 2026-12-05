"""MCP adapter for the XR control API and the robot task plane.

The adapter is intentionally a protocol shim: it never opens run files or
calls System 0 directly.  Both stdio and the optional HTTP endpoint feed the
same tool dispatcher, which keeps WebUI, CLI and Agent permissions aligned.

Two tool families share one dispatcher (2026-10-25): the versioned control
plane (/api/v1/*) and the robot task plane (/state, /obs, /run, /stop …).
Task-plane descriptions carry the embodied discipline verbatim — they are
safety copy; wording changes need safety review.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import ssl
from typing import Any


TOOLS = [
    # 控制面(/api/v1)
    "xr.capabilities.list", "xr.config.get", "xr.config.patch",
    "xr.run.create", "xr.run.get", "xr.run.patch", "xr.run.observe",
    "xr.run.pause", "xr.run.resume", "xr.run.stop", "xr.run.terminate",
    "xr.vla.list", "xr.watcher.list", "xr.system0.status", "xr.mail.list",
    # 任务面(机器人直控;安全文案,逐字维护)
    "xr.robot.state", "xr.robot.observe", "xr.robot.tasks",
    "xr.task.run", "xr.robot.stop",
    "xr.robot.pause", "xr.robot.resume", "xr.robot.terminate",
    "xr.memory.write", "xr.memory.read",
    # 卡片族
    "xr.card.list", "xr.card.search", "xr.card.resolve", "xr.card.validate", "xr.card.create", "xr.card.update",
    "xr.card.dispatch", "xr.card.dispatch.list", "xr.card.dispatch.get",
    "xr.card.dispatch.execute", "xr.card.dispatch.cancel",
]

# 每个工具的 description 与 inputSchema。任务面描述是安全文案(载重),
# 措辞变化须经安全复审;协议常量 xr-mail/1 与 long_memory.py 保持同源。
_RUN_ID_SCHEMA = {"type": "object", "required": ["run_id"], "properties": {
    "run_id": {"type": "string", "description": "run 标识"}}}
_DISPATCH_ID_SCHEMA = {"type": "object", "required": ["dispatch_id"], "properties": {
    "dispatch_id": {"type": "string", "description": "派发标识"}}}

TOOLS_META: dict[str, dict[str, Any]] = {
    # ---- 控制面 ----
    "xr.capabilities.list": {"description": "列出平台能力注册表(GET /api/v1/capabilities)。", "inputSchema": {"type": "object"}},
    "xr.config.get": {"description": "读取平台当前配置(GET /api/v1/config)。密钥字段已脱敏。", "inputSchema": {"type": "object"}},
    "xr.config.patch": {"description": "增量修改平台配置(PATCH /api/v1/config)。配置直接影响平台行为,改动须谨慎。", "inputSchema": {"type": "object"}},
    "xr.run.create": {"description": "控制面创建逻辑 run(POST /api/v1/runs)。编排级 run 对象;单条 L1 运动任务用 xr.task.run。", "inputSchema": {"type": "object"}},
    "xr.run.get": {"description": "读取一个逻辑 run 的状态(GET /api/v1/runs/{run_id})。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.run.patch": {"description": "对在飞 run 做乐观并发修订(POST /api/v1/runs/{run_id}/patch)。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.run.observe": {"description": "run 级观测(POST /api/v1/runs/{run_id}/observe)。自由三视角观测用 xr.robot.observe。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.run.pause": {"description": "暂停一个 run(仅该 run;恢复用 xr.run.resume)。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.run.resume": {"description": "恢复一个已暂停的 run。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.run.stop": {"description": "停止一个 run(仅该 run)。全局急停用 xr.robot.stop,不要用这个。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.run.terminate": {"description": "终止一个 run。", "inputSchema": _RUN_ID_SCHEMA},
    "xr.vla.list": {"description": "列出已注册的 VLA 模型(GET /api/v1/vla-models)。", "inputSchema": {"type": "object"}},
    "xr.watcher.list": {"description": "列出 watcher 实例(GET /api/v1/watchers)。", "inputSchema": {"type": "object"}},
    "xr.system0.status": {"description": "读取 System 0 监督状态(GET /api/v1/system0)。机器人实时状态用 xr.robot.state。", "inputSchema": {"type": "object"}},
    "xr.mail.list": {"description": "列出平台侧邮件(GET /api/v1/mail,只读)。", "inputSchema": {"type": "object"}},
    # ---- 任务面(安全文案) ----
    "xr.robot.state": {
        "description": "现取机器人实时状态(busy、当前在飞任务、急停/暂停/人工接管标志)。只读无副作用。铁律:物理状态永远现取,禁止凭记忆或旧结论直接行动。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    "xr.robot.observe": {
        "description": "自由三视角相机观测(机身正前/左腕/右腕),返回带语义标签的图像流。铁律:需要证据时亲眼观测;三视角图都有语义标签,不要猜相机方向。",
        "inputSchema": {"type": "object", "properties": {
            "duration_ms": {"type": "integer", "minimum": 0, "description": "采样时长(毫秒)"},
            "max_samples_per_stream": {"type": "integer", "minimum": 1, "description": "每流采样上限"},
        }, "additionalProperties": False}},
    "xr.robot.tasks": {
        "description": "读取任务台账(GET /tasks)。用于超时对账:/run 超时后先核对任务是否已被接受,绝不盲重试。只读。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    "xr.task.run": {
        "description": "签发单条 L1 运动任务(整单语义,POST /run)。铁律:同一时刻只允许一条在飞(单写槽);发送≠执行——提交后等 task_result 邮件复核,不轮询不假设;instructions 与 detail 互斥;409 busy 是发射槽占用的健康应答,不是故障。",
        "inputSchema": {"type": "object", "required": ["task", "task_id"], "properties": {
            "task": {"type": "string", "minLength": 1, "maxLength": 512, "description": "运动指令(整单语义)"},
            "task_id": {"type": "string", "minLength": 8, "maxLength": 128, "description": "任务 ID,作幂等键"},
            "detail": {"type": "string", "maxLength": 512, "description": "任务补充说明(与 instructions 互斥)"},
            "instructions": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "string", "maxLength": 200}, "description": "子步清单(与 detail 互斥,每条就是子步本身)"},
            "value": {"type": "string", "maxLength": 256, "description": "WALL-X v0.4 语法目标值"},
            "cycles": {"type": "integer", "minimum": 1, "maximum": 200, "description": "迭代预算"},
            "run_mode": {"type": "string", "enum": ["watcher"], "description": "仅观察兼容别名（映射 execution_scheme=observe；退役模式拒绝）"},
            "execution_scheme": {"type": "string", "enum": ["model", "manual", "observe"], "description": "model=模型任务、manual=人工遥操、observe=无运动观察"},
            "monitor": {"type": "string", "enum": ["none", "mid_term"], "description": "Monitor 中期记忆开关"},
            "step_mail": {"type": "boolean", "description": "是否逐子步回邮"},
            "memory_scope": {"type": "string", "description": "长程任务 scope"},
            "task_type": {"type": "string", "maxLength": 128, "description": "任务类型标签"},
            "brain_url": {"type": "string", "description": "回邮地址(http(s))"},
            "brain_id": {"type": "string", "maxLength": 128, "description": "大脑署名"},
        }, "additionalProperties": False}},
    "xr.robot.stop": {
        "description": "全局急停(POST /stop,非 run 级)。随时可用、可重复调用;Stop ≠ Reset,复位是高风险人工动作,不在此面。任何不确定、任何异常迹象,先停再说。",
        "inputSchema": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "停机原因(落审计)"},
        }, "additionalProperties": False}},
    "xr.robot.pause": {
        "description": "暂停当前执行(POST /pause)。恢复用 xr.robot.resume。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    "xr.robot.resume": {
        "description": "恢复已暂停的执行(POST /resume)。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    "xr.robot.terminate": {
        "description": "放弃计划队列中尚未执行的段(POST /terminate,只弃未执行段)。",
        "inputSchema": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "放弃原因(落 task_result 邮件)"},
        }, "additionalProperties": False}},
    "xr.memory.write": {
        "description": "写入长期记忆(POST /mail event=long_memory_update,适配器代建邮件封皮)。这是大脑权威记忆的落盘通道:大脑是唯一写方;非运动写,不占单写槽。scope 限字母数字开头 + . _ -(≤64);text 去空白后 1..16384 字符。",
        "inputSchema": {"type": "object", "required": ["scope", "text"], "properties": {
            "scope": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", "description": "记忆 scope"},
            "text": {"type": "string", "minLength": 1, "description": "记忆正文"},
            "from": {"type": "string", "description": "写方署名(默认 brain:mcp)"},
            "task": {"type": "string", "description": "关联任务"},
            "instructions": {"type": "array", "items": {"type": "string"}, "description": "关联子步清单"},
            "plan_revision": {"type": "integer", "description": "关联计划版本"},
        }, "additionalProperties": False}},
    "xr.memory.read": {
        "description": "读取小脑侧长期记忆副本(GET /memory/long?scope=)。诊断用;大脑权威源不在此,副本仅供 judge 使用。scope 不存在时 text=\"\"、seq=0。",
        "inputSchema": {"type": "object", "required": ["scope"], "properties": {
            "scope": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", "description": "记忆 scope"},
        }, "additionalProperties": False}},
    # ---- 卡片族 ----
    "xr.card.list": {"description": "列出能力卡片(GET /api/v1/cards)。", "inputSchema": {"type": "object"}},
    "xr.card.search": {"description": "按条件搜索卡片(GET /api/v1/cards?query=…,支持 card_type/purpose/match/limit/tags)。", "inputSchema": {"type": "object"}},
    "xr.card.resolve": {"description": "解析卡片引用(POST /api/v1/cards/resolve)。", "inputSchema": {"type": "object"}},
    "xr.card.validate": {"description": "校验卡片定义(POST /api/v1/cards/validate)。", "inputSchema": {"type": "object"}},
    "xr.card.create": {"description": "创建卡片(POST /api/v1/cards)。", "inputSchema": {"type": "object"}},
    "xr.card.update": {"description": "更新卡片(PATCH /api/v1/cards/{id})。", "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}},
    "xr.card.dispatch": {"description": "发起卡片派发(POST /api/v1/cards/dispatch)。", "inputSchema": {"type": "object"}},
    "xr.card.dispatch.list": {"description": "列出派发(GET /api/v1/cards/dispatches)。", "inputSchema": {"type": "object"}},
    "xr.card.dispatch.get": {"description": "读取一个派发(GET /api/v1/cards/dispatches/{dispatch_id})。", "inputSchema": _DISPATCH_ID_SCHEMA},
    "xr.card.dispatch.execute": {"description": "执行一个派发(POST /api/v1/cards/dispatches/{dispatch_id}/execute)。", "inputSchema": _DISPATCH_ID_SCHEMA},
    "xr.card.dispatch.cancel": {"description": "取消一个派发(POST /api/v1/cards/dispatches/{dispatch_id}/cancel)。", "inputSchema": _DISPATCH_ID_SCHEMA},
}

# Monitor has an independent secret; do not infer it from the judge credential.
_SECRET_KEYS = {"api_key", "vlm_api_key", "monitor_vlm_api_key", "llm_api_key",
                "token", "password", "secret", "authorization"}


class _HttpToolError(Exception):
    """Upstream tool route answered non-2xx; carry status and body verbatim.

    The brain-side cooldown discipline keys off HTTP status (409 busy is a
    healthy launch-slot answer, transport failures are not), so the /mcp
    envelope must preserve the status and the route's JSON body instead of
    flattening them into a message string.
    """

    def __init__(self, status: int, body: Any, url: str):
        super().__init__(f"HTTP {status}: {json.dumps(body, ensure_ascii=False)[:200]}")
        self.status = status
        self.body = body
        self.url = url


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("***" if str(key).lower() in _SECRET_KEYS else _redact(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _path_for(tool: str, arguments: dict[str, Any]) -> tuple[str, str]:
    if tool == "xr.capabilities.list": return "/api/v1/capabilities", "GET"
    if tool == "xr.config.get": return "/api/v1/config", "GET"
    if tool == "xr.config.patch": return "/api/v1/config", "PATCH"
    if tool == "xr.run.create": return "/api/v1/runs", "POST"
    if tool == "xr.run.get": return f"/api/v1/runs/{tool_args_id(arguments)}", "GET"
    if tool == "xr.run.patch": return f"/api/v1/runs/{tool_args_id(arguments)}/patch", "POST"
    if tool == "xr.run.observe": return f"/api/v1/runs/{tool_args_id(arguments)}/observe", "POST"
    for action in ("pause", "resume", "stop", "terminate"):
        if tool == f"xr.run.{action}":
            return f"/api/v1/runs/{tool_args_id(arguments)}/{action}", "POST"
    if tool == "xr.vla.list": return "/api/v1/vla-models", "GET"
    if tool == "xr.watcher.list": return "/api/v1/watchers", "GET"
    if tool == "xr.system0.status": return "/api/v1/system0", "GET"
    if tool == "xr.mail.list": return "/api/v1/mail", "GET"
    # 任务面:机器人直控路由。
    if tool == "xr.robot.state": return "/state", "GET"
    if tool == "xr.robot.observe": return "/obs", "GET"
    if tool == "xr.robot.tasks": return "/tasks", "GET"
    if tool == "xr.task.run": return "/run", "POST"
    if tool == "xr.robot.stop": return "/stop", "POST"
    if tool == "xr.robot.pause": return "/pause", "POST"
    if tool == "xr.robot.resume": return "/resume", "POST"
    if tool == "xr.robot.terminate": return "/terminate", "POST"
    if tool == "xr.memory.write": return "/mail", "POST"
    if tool == "xr.memory.read": return "/memory/long", "GET"
    if tool == "xr.card.list": return "/api/v1/cards", "GET"
    if tool == "xr.card.search": return "/api/v1/cards", "GET"
    if tool == "xr.card.resolve": return "/api/v1/cards/resolve", "POST"
    if tool == "xr.card.validate": return "/api/v1/cards/validate", "POST"
    if tool == "xr.card.create": return "/api/v1/cards", "POST"
    if tool == "xr.card.update": return f"/api/v1/cards/{urllib_quote(str(arguments.get('id') or (arguments.get('card') or {}).get('id') or 'update'))}", "PATCH"
    if tool == "xr.card.dispatch": return "/api/v1/cards/dispatch", "POST"
    if tool == "xr.card.dispatch.list": return "/api/v1/cards/dispatches", "GET"
    if tool == "xr.card.dispatch.get": return f"/api/v1/cards/dispatches/{urllib_quote(str(arguments.get('dispatch_id') or arguments.get('id') or ''))}", "GET"
    if tool == "xr.card.dispatch.execute": return f"/api/v1/cards/dispatches/{urllib_quote(str(arguments.get('dispatch_id') or arguments.get('id') or ''))}/execute", "POST"
    if tool == "xr.card.dispatch.cancel": return f"/api/v1/cards/dispatches/{urllib_quote(str(arguments.get('dispatch_id') or arguments.get('id') or ''))}/cancel", "POST"
    raise ValueError(f"unknown tool: {tool}")


def tool_args_id(arguments: dict[str, Any]) -> str:
    value = arguments.get("run_id")
    if not isinstance(value, str) or not value:
        raise ValueError("run_id is required")
    return urllib_quote(value)


def urllib_quote(value: str) -> str:
    from urllib.parse import quote
    return quote(value, safe="")


def _memory_write_envelope(arguments: dict[str, Any]) -> dict[str, Any]:
    """Build the long_memory_update mail envelope from minimal tool args.

    The wire contract (event/protocol/thread_id fields) lives in
    long_memory.py; the constants here must stay in sync with it.
    """
    from uuid import uuid4
    scope = arguments.get("scope")
    text = arguments.get("text")
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope is required")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text is required")
    scope = scope.strip()
    envelope: dict[str, Any] = {
        "message_id": f"<{uuid4()}@mcp>",
        "from": arguments.get("from") if isinstance(arguments.get("from"), str) and arguments.get("from").strip() else "brain:mcp",
        "to": "cerebellum:platform",
        "subject": f"Long-term memory update: {scope}",
        "event": "long_memory_update",
        "protocol": "xr-mail",
        "protocol_version": 1,
        "thread_id": f"memory:{scope}",
        "correlation_id": arguments.get("task") if isinstance(arguments.get("task"), str) and arguments.get("task").strip() else scope,
        "memory_scope": scope,
        "text": text,
    }
    for key in ("task", "instructions", "plan_revision"):
        if arguments.get(key) is not None:
            envelope[key] = arguments[key]
    return envelope


def call_tool(tool: str, arguments: dict[str, Any], *, base_url: str | None = None,
              token: str | None = None, actor: str | None = None) -> Any:
    """Call one control-plane or task-plane tool over HTTP."""
    arguments = dict(arguments or {})
    if tool == "xr.memory.write":
        arguments = _memory_write_envelope(arguments)
    path, method = _path_for(tool, arguments)
    if method == "GET":
        from urllib.parse import urlencode
        if tool in {"xr.card.list", "xr.card.search"}:
            query = {key: value for key, value in arguments.items()
                     if key in {"query", "card_type", "type", "purpose", "match", "limit"}
                     and value not in (None, "", [])}
            tags = arguments.get("tags", arguments.get("tag"))
            if tags:
                query["tags"] = ",".join(tags) if isinstance(tags, list) else str(tags)
            if query:
                path += "?" + urlencode(query)
        elif tool == "xr.robot.observe":
            query = {key: value for key, value in arguments.items()
                     if key in {"duration_ms", "max_samples_per_stream"} and value is not None}
            if query:
                path += "?" + urlencode(query)
        elif tool == "xr.memory.read":
            scope = arguments.get("scope")
            if not isinstance(scope, str) or not scope.strip():
                raise ValueError("scope is required")
            path += "?scope=" + urllib_quote(scope.strip())
    # /run 的服务端 startup 确认窗口可能长于通用调用;大脑侧的 fetch 超时
    # 才是真正边界,内层回环不得先于大脑预算自断。
    timeout = 180 if tool == "xr.task.run" else 30
    value = call_path(path, method, arguments, base_url=base_url, token=token,
                      actor=actor, timeout=timeout)
    return _redact(value) if tool.startswith("xr.card.") else value


def call_path(path: str, method: str = "GET", arguments: dict[str, Any] | None = None,
              *, base_url: str | None = None, token: str | None = None,
              actor: str | None = None, timeout: int = 30) -> Any:
    """Call a resource path for MCP resource reads."""
    url = (base_url or os.environ.get("XR_CONTROL_URL", os.environ.get("CEREBELLUM_URL", "https://127.0.0.1:5006"))).rstrip("/") + path
    arguments = arguments or {}
    data = None if method == "GET" else json.dumps(arguments).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if actor:
        # Legacy xr.* tools must carry the transport-bound MCP actor.  Without
        # this header the REST dispatcher treats the request as operator-class
        # (missing actor is the backward-compatible operator default).
        headers["X-Control-Actor"] = str(actor)
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    context = None
    if url.lower().startswith("https://") and os.environ.get("XR_CONTROL_INSECURE", "").lower() in {"1", "true", "yes"}:
        context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        # 保留状态码与路由原始 JSON 体:大脑侧冷却纪律按 HTTP 状态分级
        # (409 busy 是健康应答,不计连败),压平成字符串会破坏该语义。
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        try:
            body: Any = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {"error": raw.decode("utf-8", "replace")[:200]}
        raise _HttpToolError(exc.code, body, url) from exc


def rpc(message: dict[str, Any], *, base_url: str | None = None, token: str | None = None,
        actor: str | None = None) -> dict[str, Any]:
    """Handle initialize, tools/list, resources/list/read and tools/call."""
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                  "serverInfo": {"name": "xr-control", "version": "1"}}
    elif method == "notifications/initialized":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    elif method == "tools/list":
        result = {"tools": [{"name": name, **TOOLS_META[name]} for name in TOOLS]}
    elif method == "resources/list":
        result = {"resources": [{"uri": "xr-harness://registry/vla", "name": "VLA models"},
                                 {"uri": "xr-harness://registry/watchers", "name": "Watchers"},
                                 {"uri": "xr-harness://registry/cards", "name": "Cards"},
                                 {"uri": "xr-harness://config/current", "name": "Current config"},
                                 {"uri": "xr-harness://runs/{run_id}/state", "name": "Run state"},
                                 {"uri": "xr-harness://runs/{run_id}/timeline", "name": "Run timeline"},
                                 {"uri": "xr-harness://robots/{robot_id}/status", "name": "Robot status"},
                                 {"uri": "xr-harness://robots/{robot_id}/observation", "name": "Robot observation"}]}
    elif method == "resources/read":
        uri = ((message.get("params") or {}).get("uri"))
        if not isinstance(uri, str):
            raise ValueError("resource uri must be a string")
        resource_tool = {"xr-harness://registry/vla": "xr.vla.list", "xr-harness://registry/watchers": "xr.watcher.list",
                         "xr-harness://registry/cards": "xr.card.list", "xr-harness://config/current": "xr.config.get"}.get(uri)
        arguments: dict[str, Any] = {}
        if uri.startswith("xr-harness://runs/"):
            parts = uri[len("xr-harness://runs/"):].split("/")
            if len(parts) != 2 or parts[1] not in {"state", "timeline"}:
                raise ValueError("invalid run resource")
            arguments = {"run_id": parts[0]}
            resource_tool = "xr.run.get" if parts[1] == "state" else None
        elif uri.startswith("xr-harness://robots/"):
            parts = uri[len("xr-harness://robots/"):].split("/")
            if len(parts) != 2 or parts[1] not in {"status", "observation"}:
                raise ValueError("invalid robot resource")
            arguments = {"robot_id": parts[0]}
            resource_tool = "xr.system0.status" if parts[1] == "status" else None
        if resource_tool is None and not (uri.startswith("xr-harness://runs/") or uri.startswith("xr-harness://robots/")):
            raise ValueError("unknown resource")
        if resource_tool is not None:
            value = call_tool(resource_tool, arguments, base_url=base_url, token=token, actor=actor)
        elif uri.startswith("xr-harness://runs/"):
            value = call_path(f"/api/v1/runs/{urllib_quote(arguments['run_id'])}/events", "GET", {}, base_url=base_url, token=token, actor=actor)
        else:
            value = call_path(f"/api/v1/robots/{urllib_quote(arguments['robot_id'])}/observe", "GET", {}, base_url=base_url, token=token, actor=actor)
        result = {"contents": [{"uri": uri, "mimeType": "application/json",
                                 "text": json.dumps(value, ensure_ascii=False)}]}
    elif method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        if name not in TOOLS:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32602, "message": f"unknown tool: {name}"}}
        try:
            value = call_tool(name, params.get("arguments") or {}, base_url=base_url, token=token, actor=actor)
        except _HttpToolError as exc:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32000, "message": str(exc),
                              "data": {"http_status": exc.status, "body": exc.body}}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32000, "message": str(exc)}}
        result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "structuredContent": value}
    else:
        raise ValueError(f"unsupported method: {method}")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> None:
    """Run the stdio MCP transport, one JSON-RPC request per input line."""
    for line in sys.stdin:
        if not line.strip():
            continue
        message = None
        try:
            message = json.loads(line)
            response = rpc(message, token=os.environ.get("XR_CONTROL_TOKEN"))
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                        "error": {"code": -32000, "message": str(exc)}}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
