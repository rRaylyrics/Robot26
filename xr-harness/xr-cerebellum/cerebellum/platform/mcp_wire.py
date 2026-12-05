#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Canonical System1 MCP wire surface.

The platform exposes a small, stable *wire* vocabulary:

    platform(op=..., params=...)
    motion(op="run"|"action", params=...)
    look(...)
    rap(...)
    pipeline(...)

Those five names are what an Agent (including DSH) sees by default.  The
historical fine-grained names (``platform_read``, ``motion_run``, ...) are
implementation contracts: they remain the only place where validation,
identity binding, leases, confirmation, receipts and image conversion live.
This module is deliberately a pure mapping/translation layer.  It never talks
to the platform itself and never re-implements an operation.

Frozen v2 manifests project one wire tool per granted legacy tool.  Their op
enums are derived from the old ``groups`` grants, so a task prepared with only
``platform_read`` cannot acquire a write/card/motion operation through a widened
schema.  Authorization is still evaluated against the old groups by
:mod:`agent_tool_profiles` before :func:`call` runs.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any, Mapping

__all__ = [
    "WIRE_TOOL_NAMES",
    "UNPROFILED_TOOL_IDS",
    "MULTIPLEXED_WIRE_TOOLS",
    "PLATFORM_WIRE_OPS",
    "MOTION_WIRE_OPS",
    "PLATFORM_OP_TARGET",
    "MOTION_OP_TARGET",
    "WIRE_TOOL_TARGETS",
    "LEGACY_WIRE_NAME",
    "SNAPSHOT_DEFAULT_BUDGET_BYTES",
    "RUN_CONTEXT_DEFAULT_BUDGET_BYTES",
    "WIRE_MAX_BUDGET_BYTES",
    "platform_ops",
    "motion_ops",
    "wire_names_for_groups",
    "wire_specs",
    "spec_for",
    "wire_name_for",
    "PLATFORM_READ_WIRE_OPS",
    "project_attachment_meta",
    "project_platform_read",
    "project_look",
    "project_pipeline",
    "project_rap_profiles",
    "is_wire_rap_profiles",
    "route",
    "call",
    "validate_spec",
]

#: Canonical advertised order; also the order of ``tools/list`` for the
#: ordinary, unprofiled ``/mcp`` surface (dynamic RAP tools follow).
WIRE_TOOL_NAMES = ("platform", "motion", "look", "rap", "pipeline")
MULTIPLEXED_WIRE_TOOLS = frozenset({"platform", "motion"})
#: Legacy UI permission IDs remain stable even though the wire surface changed.
#: Keep this in the same order as ``agent_tool_profiles.PLATFORM_TOOLS``.
UNPROFILED_TOOL_IDS = (
    "platform:platform_read",
    "platform:platform_write",
    "platform:platform_control",
    "platform:cards",
    "platform:attachment",
    "platform:motion_run",
    "platform:pipeline",
    "platform:look",
    "platform:rap",
    "platform:motion_action",
    "platform:recording_start",
    "platform:recording_stop",
    "platform:recording_status",
)

PLATFORM_WIRE_OPS = ("snapshot", "run_context", "read", "write", "control",
                     "cards", "attachment", "recording_start",
                     "recording_stop", "recording_status")
MOTION_WIRE_OPS = ("run", "action")

#: wire op -> historical function name (the grant-checked implementation).
PLATFORM_OP_TARGET = {
    "snapshot": "platform_read",
    "run_context": "platform_read",
    "read": "platform_read",
    "write": "platform_write",
    "control": "platform_control",
    "cards": "cards",
    "attachment": "attachment",
    "recording_start": "recording_start",
    "recording_stop": "recording_stop",
    "recording_status": "recording_status",
}
MOTION_OP_TARGET = {"run": "motion_run", "action": "motion_action"}

#: wire ops served by the legacy read face.  Their results carry the REST/v1
#: envelope, whose generic cross-tool hint is dropped for compact callers.
PLATFORM_READ_WIRE_OPS = tuple(
    op for op, target in PLATFORM_OP_TARGET.items() if target == "platform_read")

#: all wire targets, including the three names that stayed identical.
WIRE_TOOL_TARGETS = {
    "platform": ("platform_read|platform_write|platform_control|cards|attachment|"
                 "recording_start|recording_stop|recording_status"),
    "motion": "motion_run|motion_action",
    "look": "look",
    "rap": "rap",
    "pipeline": "pipeline",
}

#: Shared catalog projection: every legacy permission row names the wire tool a
#: client actually sees.  Robot tools and the three unchanged wire names are
#: identity mappings, so callers never need a second name table.
LEGACY_WIRE_NAME = {
    "platform_read": "platform",
    "platform_write": "platform",
    "platform_control": "platform",
    "cards": "platform",
    "attachment": "platform",
    "recording_start": "platform",
    "recording_stop": "platform",
    "recording_status": "platform",
    "motion_run": "motion",
    "motion_action": "motion",
    "look": "look",
    "rap": "rap",
    "pipeline": "pipeline",
}


def wire_name_for(name: str) -> str:
    """Return the advertised wire name for one legacy permission ID."""
    return LEGACY_WIRE_NAME.get(name, name)

#: The old pipeline child vocabulary is intentionally *not* renamed.  Existing
#: frozen child allowlists therefore stay valid.
PIPELINE_LEGACY_OPS = ("platform_read", "platform_write", "platform_control",
                       "motion_run", "motion_action", "look", "rap", "attachment")

#: Catalog-mutating RAP operations are never advertised by a frozen task; the
#: existing operation guard rejects them even if a client crafts the call.
RAP_WIRE_OPS = ("profiles", "describe", "status", "state", "obs",
                "action_status", "call")

#: Context calls are one-call reads.  A hostile/buggy caller cannot make them
#: unbounded by sending budget_bytes=0 (the legacy meaning is "unlimited").
SNAPSHOT_DEFAULT_BUDGET_BYTES = 512 * 1024
RUN_CONTEXT_DEFAULT_BUDGET_BYTES = 256 * 1024
WIRE_MAX_BUDGET_BYTES = 1024 * 1024


def _object_schema(properties: dict[str, Any], *, required: tuple[str, ...] = (),
                   description: str = "") -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties,
                              "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    if description:
        schema["description"] = description
    return schema


def platform_ops(groups: Mapping[str, Any] | None = None) -> list[str]:
    """Return the platform ops allowed by ``groups`` (all when unprofiled)."""
    if groups is None:
        return list(PLATFORM_WIRE_OPS)
    granted = set(groups.get("platform") or ())
    ops: list[str] = []
    if "platform_read" in granted:
        ops.extend(("snapshot", "run_context", "read"))
    if "platform_write" in granted:
        ops.append("write")
    if "platform_control" in granted:
        ops.append("control")
    if "cards" in granted:
        ops.append("cards")
    if "attachment" in granted:
        ops.append("attachment")
    for name in ("recording_start", "recording_stop", "recording_status"):
        if name in granted:
            ops.append(name)
    return [op for op in PLATFORM_WIRE_OPS if op in ops]


def motion_ops(groups: Mapping[str, Any] | None = None) -> list[str]:
    if groups is None:
        return list(MOTION_WIRE_OPS)
    granted = set(groups.get("platform") or ())
    ops = []
    if "motion_run" in granted:
        ops.append("run")
    if "motion_action" in granted:
        ops.append("action")
    return [op for op in MOTION_WIRE_OPS if op in ops]


def wire_names_for_groups(groups: Mapping[str, Any] | None) -> list[str]:
    """Project the legacy grant groups onto the canonical wire vocabulary."""
    if groups is None:
        return list(WIRE_TOOL_NAMES)
    granted = set(groups.get("platform") or ())
    names: list[str] = []
    if platform_ops(groups):
        names.append("platform")
    if motion_ops(groups):
        names.append("motion")
    for name in ("look", "rap", "pipeline"):
        if name in granted:
            names.append(name)
    return names


def _legacy_core_spec(name: str) -> dict[str, Any] | None:
    """Copy the live legacy schema when available.

    ``look``/``rap``/``pipeline`` keep their historical names and therefore
    their old, already-familiar schemas.  Importing lazily avoids a module
    cycle while still keeping one source of truth for those contracts.
    """
    try:
        import platform_mcp

        for spec in platform_mcp.CORE_TOOL_SPECS:
            if spec.get("name") == name:
                return copy.deepcopy(spec.get("schema") or {})
    except Exception:  # noqa: BLE001 - standalone imports/tests may not need it
        pass
    return None


def _platform_schema(ops: list[str]) -> dict[str, Any]:
    """Build the platform wire schema from exactly the granted ops.

    Descriptions and examples are part of the model-facing contract.  A frozen
    observe task must therefore never see a write/cards example it cannot call,
    and the two one-call context reads stay first.
    """
    allowed = set(ops)
    labels = {
        "snapshot": "snapshot（无参数，当前现场）",
        "run_context": "run_context（任务上下文/recording/errors）",
        "read": "read（按 sections 细读）",
        "write": "write（配置变更）",
        "control": "control（运行控制）",
        "cards": "cards（卡片管理）",
        "attachment": "attachment（按 ref 取附件/录制元数据）",
        "recording_start": "recording_start（独立录制开始）",
        "recording_stop": "recording_stop（只停独立录制）",
        "recording_status": "recording_status（独立录制状态）",
    }
    op_description = " | ".join(labels.get(op, op) for op in ops)
    params_parts: list[str] = []
    examples: list[dict[str, Any]] = []
    summary: list[str] = [
        "平台唯一入口；每次调用只做一件事。",
        "访问/连通性询问先且只做一次 snapshot；回报平台可达/画面可读与权限、"
        "控制准入分开，不要用读取结果推断可以发车。",
    ]
    if "snapshot" in allowed:
        summary.append(
            "要当前运行现场先调用 platform(op=\"snapshot\")（无需 params）；"
            "默认只回帧引用，include_frames=true→refs、false→none，不会意外取像素。"
            "明确要同时看状态和图片时，同一次 snapshot 传 include_frames=inline；"
            "不要为连通性询问顺手读 cards/registries/settings。")
        examples.append({"op": "snapshot"})
        params_parts.append(
            "snapshot 无参数（可选 include_frames=true|false|refs|inline|none，"
            "默认 refs；true=refs、false=none）。")
    if "run_context" in allowed:
        summary.append(
            "要最新或指定任务的上下文（含 recording 状态/错误）用 "
            "platform(op=\"run_context\", params={\"task_id\": \"run-…\"})；"
            "省略 task_id=当前活动/最新任务，不要用 read(sections=\"runs\") 代替。")
        examples.append({"op": "run_context",
                         "params": {"task_id": "run-abc"}})
        params_parts.append(
            "run_context={task_id?,include_frames?,budget_bytes?}：省略 task_id "
            "取当前活动/最新任务；默认不回帧。")
    if "read" in allowed:
        if "cards" not in allowed:
            summary.append(
                "卡片读取用 platform(op=\"read\", params={\"sections\":\"cards\","
                "\"limit\":5})；单卡用 keys=\"cards.<id>\"。")
        else:
            summary.append(
                "卡片列表用 read params={\"sections\":\"cards\"}；卡片写/管理用 "
                "platform(op=\"cards\", ...)。")
        examples.append({"op": "read", "params": (
            {"sections": "cards", "limit": 5} if "cards" not in allowed
            else {"sections": "settings,registries"})})
        summary.append(
            '查已注册的 Action/VLA 用 read params={"sections":"vla"}，返回可供发车的模型 ID。')
        examples.append({"op": "read", "params": {"sections": "vla"}})
        summary.append(
            '状态、任务和当前图像可一次 read，params={"sections":"snapshot,run_context,frames",'
            '"include_frames":"inline"}。')
        params_parts.append(
            "read={sections,detail,include_frames,keys,task_id,since,limit,offset,scope,rap_full,"
            "budget_bytes}；sections 逗号分隔，tasks 为任务历史（runs 是等价别名）。"
            + ("卡片读取用 sections=\"cards\",limit=5。"
               if "cards" not in allowed else
               "cards 为任务卡片（列表/单卡）；卡片管理用 op=cards。"))
    if "write" in allowed:
        examples.append({"op": "write", "params": {"changes": [
            {"path": "vla.register", "value": {"uri": "wss://model.example.test/action"}}]}})
        params_parts.append(
            "write={changes,validate_only,expected_revision}。"
            "新 VLA 用 changes=[{path:vla.register,value:{uri}}] 一次识别并注册；"
            "transport/id/label 可选，已注册的匹配连接直接复用。"
            "用 committed[0].result.backend.id 发车；失败看 error。"
            "运行中改 Action/VLA 用 runtime.override 的 value.vla_backend。"
            "大脑热改时先读取具体 task_id 的 run_context。将 sections.run_context.plan_edit_target "
            "中的全部字段原样放入 changes 条目（包括 null 的 correction_episode），并设 source=ai。"
            "409 后重新读取并按当前目标重拟，不能复用旧写入。")
    if "control" in allowed:
        examples.append({"op": "control", "params": {
            "domain": "run", "operation": "stop"}})
        params_parts.append(
            "control={domain,operation,payload,confirm}；agent run 的异步判定用 "
            "domain=\"watcher\", operation=\"observe|judge\"，judge 需 /run 回执的 "
            "watcher credential 与 expected_revision/expected_step/decision_id。")
    if "cards" in allowed:
        examples.append({"op": "cards", "params": {"op": "list"}})
        params_parts.append("cards={op,card_id,...}。")
    if "attachment" in allowed:
        summary.append(
            "附件/录制包元数据用 platform(op=\"attachment\", params={\"ref\":"
            "\"rec:<id>/manifest\", \"format\": \"meta\"})；format 省略时默认 "
            "meta，只回紧凑元数据，完整 manifest 需显式 format=\"json\"。")
        examples.append({"op": "attachment", "params": {
            "ref": "rec:run-abc/manifest", "format": "meta"}})
        params_parts.append(
            "attachment={ref,format,inline}；format 默认 meta（不回 manifest 全文），"
            "json/text 才取原文。")
    recording_ops = [op for op in ("recording_start", "recording_stop",
                                   "recording_status") if op in allowed]
    if recording_ops:
        recording_help: list[str] = []
        if "recording_status" in allowed:
            recording_help.append(
                'platform(op="recording_status") 只读当前独立录制会话')
            examples.append({"op": "recording_status"})
            params_parts.append(
                "recording_status 无参数；只读当前设备时间段的独立录制状态。")
        if "recording_start" in allowed:
            recording_help.append(
                'platform(op="recording_start", params={"skip_action_wait": true}) '
                '开始；默认只录动作窗口，显式 false=连续录制，name 可选')
            examples.append({"op": "recording_start",
                             "params": {"skip_action_wait": True}})
            params_parts.append(
                "recording_start={recording_mode?,skip_action_wait?,name?}；"
                "collection 连续采集源数据及训练 bag，log 保存三视角回放视频。"
                "日志模式默认只录动作窗口，显式 false=连续录制。")
        if "recording_stop" in allowed:
            recording_help.append(
                'platform(op="recording_stop", params={"session_id": "rec-…"}) '
                '停止，session_id 可省略')
            examples.append({"op": "recording_stop",
                             "params": {"session_id": "rec-…"}})
            params_parts.append(
                "recording_stop={session_id?}；只停独立录制，省略 session_id=停当前"
                "会话，不停止 run/VLA/机器人。")
        summary.append(
            "平台独立录制不依赖 run：" + "；".join(recording_help)
            + "。scope 是当前设备时间段，可跨 run/Agent；不会启动或停止 run、"
            "VLA、机器人。motion(op=\"action\", params={\"action\":\"record_start\""
            "|\"record_stop\"|\"record_status\"}) 是 RAP 设备录像，不是平台独立录制。")
    summary.append("本任务允许的 op：" + " / ".join(ops) + "。")
    schema = _object_schema({
        "op": {
            "type": "string", "enum": list(ops),
            "description": op_description,
        },
        "params": {
            "type": "object",
            "description": (
                "按 op 传旧工具参数，值原样进入已验证的旧工具。"
                + "".join(params_parts)),
        },
    }, required=("op",), description="".join(summary))
    schema["examples"] = examples
    return schema


def _motion_schema(ops: list[str]) -> dict[str, Any]:
    """Build the motion wire schema from exactly the granted ops."""
    allowed = set(ops)
    examples: list[dict[str, Any]] = []
    params_parts: list[str] = []
    descriptions: list[str] = []
    if "run" in allowed:
        descriptions.append("run（显式任务优先 queue；infer/execute 是原语）")
        examples.extend([
            {"op": "run", "params": {"mode": "queue",
                                     "instruction": "拿起杯子", "cycles": 2,
                                     "confirm": True}},
            {"op": "run", "params": {"mode": "queue", "plan": ["拿起杯子"]}},
            {"op": "run", "params": {"mode": "queue", "plan": ["拿起杯子"],
                                     "watcher_scheme": "agent"}},
            {"op": "run", "params": {"mode": "queue", "instruction": "拿起杯子",
                                     "vla_backend": "registered-model", "confirm": True}},
            {"op": "run", "params": {"mode": "infer", "instruction": "拿起杯子"}},
        ])
        params_parts.append(
            "run 用 motion_run 参数：显式任务优先 mode=queue；"
            "mode=queue|action|infer|execute，"
            "instruction/task/plan/card_id/cycles/rounds/execute/return_images/"
            "collect/chunks/action_id/dry_run/confirm/wait_s。"
            "queue 的 cycles 是本 run 的控制周期预算（1–2000），只影响本次而不改"
            "全局 settings；旧版显式 rounds 会安全归一为同一个 cycles。"
            "queue 的 vla_backend 是注册的模型 ID（等价 overrides.vla_backend），"
            "只选择本次模型；受理回执 effective.vla_backend 是平台实际选中的 ID。"
            "queue 可通过 overrides.recording_mode 选择 collection 或 log。"
            "queue 的 watcher_scheme（agent|none，等价 overrides.watcher_scheme）"
            "选择本 run 的判定方式。"
            "直接驱动 action 的 rounds 是执行轮数；只推理时 rounds/preview_runs "
            "是并行预演次数——二者语义不变，不要与队列预算混用。")
        summary = ('用户明确要求队列任务时，默认用 motion(op="run", '
                   'params={"mode":"queue","instruction":"…"})（多步用 plan）。'
                   "用户已授权就带 confirm=true 一次提交；只有用户要求预览、授权不明确或"
                   "客户端策略要求时才省略 confirm 先看 requires_confirmation 预览。"
                   "用户限定本次只跑 N 圈时在同一 params 里带 cycles=N（1–2000，"
                   "旧版显式 rounds 归一到同一预算）；不要改全局 settings.cycles。"
                   "回执 effective.cycles 即实际 worker 预算；Human Watcher 的 "
                   "watcher_backend 为 null（无模型后端）。"
                   "不要先跑 mode=\"infer\" 或独立 VLA 推理做预检，也不要由队列请求推断"
                   "cards/registries/全局 settings 编辑；卡片或覆盖项只在用户明确指定时使用。"
                   "发车状态未知（dispatched/outcome=unknown 或传输失败）时先核对 run "
                   "回执/task_id，再决定是否重试，不要盲目重试。")
    else:
        summary = ""
    if "action" in allowed:
        descriptions.append("action（RAP 原子动作）")
        examples.append({"op": "action", "params": {"action": "stop"}})
        params_parts.append(
            "action 用 motion_action 参数：action=home|grippers|stop|pause|cancel|"
            "action_status|...,params/dry_run/confirm。")
        summary += ((' ' if summary else '') +
                    'motion(op="action", params={"action":"stop"}) 走 RAP 原子动作。')
    schema = _object_schema({
        "op": {"type": "string", "enum": list(ops),
               "description": " | ".join(descriptions)},
        "params": {
            "type": "object",
            "description": "".join(params_parts),
        },
    }, required=("op",), description=(
        "运动唯一入口；每次只做一件事。"
        + summary
        + "确认/锁/权限/服务端准入语义完全沿用旧 motion_run / motion_action，不能绕过；"
        "dry_run/confirm、预览模式与安全停保持原样。"))
    schema["examples"] = examples
    return schema


def _look_schema() -> dict[str, Any]:
    return _legacy_core_spec("look") or _object_schema({
        "streams": {"type": "string"}, "what": {"type": "string"},
        "last_s": {"type": "number"}, "since_ms": {"type": "integer"},
        "until_ms": {"type": "integer"}, "fps": {"type": "number"},
        "max_frames": {"type": "integer"}, "return_images": {"type": "string"},
    }, description='look(what="current") 看当前；look(what="recent", last_s=10) 回看。')


def _rap_schema(*, frozen: bool) -> dict[str, Any]:
    schema = _legacy_core_spec("rap") or _object_schema({
        "op": {"type": "string"}, "params": {"type": "object"},
        "confirm": {"type": "boolean"}, "dry_run": {"type": "boolean"},
        "return_mode": {"type": "string"},
    })
    properties = schema.setdefault("properties", {})
    if isinstance(properties, dict):
        op = properties.setdefault("op", {"type": "string"})
        if frozen:
            op["enum"] = list(RAP_WIRE_OPS)
        op["description"] = (
            "profiles|describe|status|state|obs|action_status|call；"
            "冻结任务不允许 register/unregister/dynamic_tools/refresh")
    schema["description"] = (
        "RAP 设备能力入口。rap(op='describe', params={'view':'agent'}) 一次返回实例契约、"
        "单位/坐标系、可用状态和调用模板。省略 view 获取原生 Describe。"
        "template_inputs 指出待填字段。读模板的 params.options 按该实例 definition.read_options 填写；"
        "写模板需要按实例 input 填写 action，默认 dry_run，confirm=true 才执行。"
        "op=call 支持 {machine_id, instance_id, capability, input}，input 按 Describe schema 透传。"
        "仿真声明 episode_budget.live_target 时，先读 environment.state 的 episode_id，"
        "再单独调用该目标并传 expected_episode_id，可在当前回合热改步数上限。"
        "动态 rap_<capability> 工具若由设备目录启用会与五个 wire 工具并存。")
    return schema


PIPELINE_REFERENCE = re.compile(r"\$\{?(\d+)\.?([\w.\[\]-]*)\}?|\{\{(\d+)\.([\w.\[\]-]*)\}\}")


def has_pipeline_reference(value):
    if isinstance(value, dict):
        return any(has_pipeline_reference(item) for item in value.values())
    if isinstance(value, list):
        return any(has_pipeline_reference(item) for item in value)
    return isinstance(value, str) and PIPELINE_REFERENCE.fullmatch(value.strip()) is not None


def pipeline_step_schema(groups=None):
    granted = PIPELINE_LEGACY_OPS if groups is None else groups.get("platform", ())
    legacy = [name for name in PIPELINE_LEGACY_OPS if name in granted]
    tools = [name for name in wire_names_for_groups(groups) if name != "pipeline"]
    properties = {
        "tool": {"type": "string", "enum": tools},
        "arguments": {"type": "object", "description": "所选工具的原始参数；可用 $1.path 引用前一步输出。"},
        "when": {"description": "条件值或前面步骤的 $N.path 引用，假值跳过本步。"},
        "on_error": {"description": "abort（默认）或 continue。"},
    }
    native = {"required": ["tool", "arguments"], "not": {"required": ["op"]}}
    if not legacy:
        return {"type": "object", "properties": properties, **native}
    properties["op"] = {"type": "string", **({"enum": legacy} if groups is not None else {})}
    return {"type": "object", "properties": properties, "oneOf": [
        native, {"required": ["op"], "not": {"required": ["tool"]}},
    ]}


def pipeline_step(step):
    """Separate the selected tool from its arguments, preserving legacy flat steps."""
    if not isinstance(step, dict):
        raise ValueError("pipeline step must be an object")
    controls = {"when", "on_error", "timeout_s"}
    if "tool" in step:
        name = step["tool"]
        if not isinstance(name, str) or name not in WIRE_TOOL_NAMES or name == "pipeline":
            raise ValueError(f"Unsupported pipeline tool: {name}")
        if set(step) - controls - {"tool", "arguments"} or not isinstance(step.get("arguments"), dict):
            raise ValueError("Use {tool, arguments} with parameters inside arguments")
        return name, step["arguments"]
    name = str(step.get("op") or "").strip()
    if name not in PIPELINE_LEGACY_OPS:
        raise ValueError(f"不支持的 op={name}")
    return name, {key: value for key, value in step.items() if key != "op" and key not in controls}


def _pipeline_schema(groups: Mapping[str, Any] | None) -> dict[str, Any]:
    schema = _legacy_core_spec("pipeline") or _object_schema({
        "steps": {"type": "array"}, "confirm": {"type": "boolean"},
        "on_error": {"type": "string"}, "stop_on_error": {"type": "boolean"},
        "collect_images": {"type": "integer"}, "include_steps": {"type": "boolean"},
    }, required=("steps",))
    steps = schema["properties"]["steps"]
    steps["items"] = pipeline_step_schema(groups)
    steps["description"] = "每步用 {tool,arguments}，arguments 按同名工具的 inputSchema 填写。用 $1.path 引用第一步结果。"
    if "rap" in wire_names_for_groups(groups):
        steps["description"] += ' 例如 {"tool":"rap","arguments":{"op":"status"}}。'
    schema["description"] = (
        "一次编排多个平台调用，每一步按直接调用的名称和参数执行。"
        "兼容 {op,...} 旧名步骤。各步按任务授权校验，运动沿用确认条件。")
    return schema


def spec_for(name: str, groups: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build one wire spec, optionally restricted to frozen legacy grants."""
    if name == "platform":
        ops = platform_ops(groups)
        if not ops:
            raise ValueError("platform wire tool is not granted")
        schema = _platform_schema(ops)
    elif name == "motion":
        ops = motion_ops(groups)
        if not ops:
            raise ValueError("motion wire tool is not granted")
        schema = _motion_schema(ops)
    elif name == "look":
        schema = _look_schema()
    elif name == "rap":
        schema = _rap_schema(frozen=groups is not None)
    elif name == "pipeline":
        schema = _pipeline_schema(groups)
    else:
        raise ValueError(f"unknown wire tool: {name}")
    description = schema.pop("description", "") or {
        "look": "读取现场或回看缓存画面。what=current 取当前帧，recent 按 last_s 回看；"
                "return_images=inline 返回每帧图片，refs 仅返回引用。",
        "rap": "RAP 设备能力入口；默认只预览。",
        "pipeline": "按顺序调用工具，各步沿用直接调用的参数与任务权限。",
    }.get(name, "")
    return {"name": name, "description": description, "inputSchema": schema}


def wire_specs(groups: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    return [spec_for(name, groups) for name in wire_names_for_groups(groups)]


def _as_params(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("params must be a JSON object")
    return copy.deepcopy(dict(value))


def _bounded_budget(value: Any, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError("params.budget_bytes must be an integer") from None
    if number <= 0:
        return default
    return min(number, WIRE_MAX_BUDGET_BYTES)


def _context_params(op: str, params: dict[str, Any]) -> dict[str, Any]:
    if "sections" in params:
        raise ValueError(
            f"platform(op={op!r}) fixes sections; pass op=read to choose sections")
    normalized = copy.deepcopy(params)
    normalized["sections"] = op
    include_frames = normalized.get("include_frames")
    if isinstance(include_frames, bool):
        # Natural JSON booleans must never silently mean "inline pixels".
        normalized["include_frames"] = "refs" if include_frames else "none"
    elif include_frames in (None, ""):
        normalized["include_frames"] = "refs" if op == "snapshot" else "none"
    else:
        include_frames = str(include_frames).strip().lower()
        if include_frames in {"true", "false"}:
            include_frames = "refs" if include_frames == "true" else "none"
        if include_frames not in {"refs", "inline", "none"}:
            raise ValueError("params.include_frames must be refs, inline or none")
        normalized["include_frames"] = include_frames
    if op == "snapshot" and normalized["include_frames"] == "inline":
        normalized["sections"] = "snapshot,frames"
    default_budget = (SNAPSHOT_DEFAULT_BUDGET_BYTES if op == "snapshot"
                      else RUN_CONTEXT_DEFAULT_BUDGET_BYTES)
    normalized["budget_bytes"] = _bounded_budget(
        normalized.get("budget_bytes"), default_budget)
    return normalized


def _queue_legacy_params(params: dict[str, Any]) -> dict[str, Any]:
    """Make canonical queue fields expressible by a frozen legacy schema.

    The one-run budget, Watcher choice and VLA ID are queue shortcuts.
    Old frozen ``motion_run`` schemas carry those values in overrides. Their
    already-supported ``overrides`` object carries the exact same values into
    the unchanged legacy implementation, so validation/conflict checks still
    run there and no frozen schema is widened.  A conflicting value in an
    explicit ``overrides`` copy is rejected rather than silently replaced.
    """
    if str(params.get("mode") or "").strip().lower() != "queue":
        return params
    normalized = copy.deepcopy(params)
    overrides = normalized.get("overrides")
    if overrides is None:
        overrides = {}
    elif not isinstance(overrides, Mapping):
        # Leave malformed input to the legacy validation/error path.
        return normalized
    else:
        overrides = copy.deepcopy(dict(overrides))
    moved = False
    for key in ("cycles", "watcher_scheme", "vla_backend"):
        if key not in normalized:
            continue
        value = normalized.pop(key)
        if key == "vla_backend":
            if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value):
                raise ValueError("queue vla_backend 必须是已注册的模型 ID；用 platform read sections=vla 查询")
        if key in overrides and overrides[key] is not None:
            existing = overrides[key]
            # Presence is explicit: equal-looking values of different types
            # (2 == 2.0, 1 == True) and an empty override must not be replaced
            # by the canonical field.  Downstream still owns range/alias
            # validation, but it must see the caller's original value.
            if type(existing) is not type(value) or existing != value:
                raise ValueError(
                    f"queue {key} 冲突：params.{key}={value!r} 与 "
                    f"overrides.{key}={existing!r} 必须一致；本次未受理")
        overrides[key] = value
        moved = True
    if moved:
        normalized["overrides"] = overrides
    return normalized


def _mail_since_string(params: dict[str, Any]) -> dict[str, Any]:
    """Normalize a copied JSON-number mail cursor to the wire's string cursor.

    ``platform(op="read")`` receipts expose ``mail.since`` as an opaque cursor.
    Older receipts emitted it as a JSON number while the canonical/legacy
    schema has always declared a string.  Accept exactly that one integer form
    for the mail section; booleans, floats and every other parameter keep the
    original strict validation.
    """
    sections = params.get("sections")
    if isinstance(sections, str):
        names = {part.strip().lower() for part in sections.split(",")}
    elif isinstance(sections, (list, tuple)):
        names = {str(part).strip().lower() for part in sections}
    else:
        return params
    if "mail" not in names:
        return params
    since = params.get("since")
    if isinstance(since, int) and not isinstance(since, bool):
        normalized = copy.deepcopy(params)
        normalized["since"] = str(since)
        return normalized
    return params


def route(name: str, arguments: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Translate one wire call into ``(legacy_function_name, kwargs)``.

    This is the single translation used by dispatch *and* authorization, so a
    token/identity/confirmation check cannot be skipped by approaching the old
    function through the compact name.
    """
    if not isinstance(arguments, Mapping):
        raise ValueError("tool arguments must be a JSON object")
    args = dict(arguments)
    if name not in MULTIPLEXED_WIRE_TOOLS:
        return name, copy.deepcopy(args)
    allowed = {"op", "params"}
    extra = set(args) - allowed
    if extra:
        raise ValueError(f"{name} accepts only op and params (extra: "
                         f"{', '.join(sorted(extra))})")
    op = args.get("op")
    if not isinstance(op, str) or not op.strip():
        raise ValueError(f"{name} requires op")
    op = op.strip()
    params = _as_params(args.get("params"))
    if name == "platform":
        if op not in PLATFORM_WIRE_OPS:
            raise ValueError(f"unknown platform op: {op}")
        if op in {"snapshot", "run_context"}:
            params = _context_params(op, params)
        elif op == "read":
            params = _mail_since_string(params)
        return PLATFORM_OP_TARGET[op], params
    if op not in MOTION_WIRE_OPS:
        raise ValueError(f"unknown motion op: {op}")
    if op == "run":
        params = _queue_legacy_params(params)
    return MOTION_OP_TARGET[op], params


def _legacy_function(name: str):
    import platform_mcp

    mapping = {
        "platform_read": platform_mcp._core_read,
        "platform_write": platform_mcp._core_write,
        "platform_control": platform_mcp._core_control,
        "cards": platform_mcp._core_cards,
        "attachment": platform_mcp._core_attachment,
        "recording_start": platform_mcp.recording_start,
        "recording_stop": platform_mcp.recording_stop,
        "recording_status": platform_mcp.recording_status,
        "motion_run": platform_mcp._core_motion_run,
        "motion_action": platform_mcp._core_motion_action,
        "look": platform_mcp._core_look,
        "rap": platform_mcp._core_rap,
        "pipeline": platform_mcp._core_pipeline,
    }
    try:
        return mapping[name]
    except KeyError:
        raise ValueError(f"unknown wire target: {name}") from None


def _canonical_json_bytes(value: Any) -> int:
    """UTF-8 length of canonical compact JSON (sorted keys, no whitespace)."""
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8"))


def project_attachment_meta(params: Mapping[str, Any] | None,
                            payload: Any) -> Any:
    """Project one successful canonical rec-manifest meta read, else unchanged.

    The historical attachment client still returns the exact manifest response
    for every caller.  This helper runs only on the compact wire paths after the
    already-authorized legacy result exists, so it never performs a second read.
    ``byte_length`` is the canonical UTF-8 size of that original manifest;
    ``package_bytes`` remains the separate on-disk package size from the
    manifest.
    """
    if not isinstance(params, Mapping) or not isinstance(payload, Mapping):
        return payload
    raw_format = params.get("format")
    fmt = "meta" if raw_format is None or not str(raw_format).strip() \
        else str(raw_format).strip().lower()
    if fmt != "meta":
        return payload
    ref = str(params.get("ref") or "").strip()
    kind, sep, rest = ref.partition("://")
    if not sep:
        kind, _, rest = ref.partition(":")
    if kind.strip().lower() != "rec":
        return payload
    task_id, _, asset = rest.partition("/")
    if (asset or "manifest") != "manifest":
        return payload
    if payload.get("ok") is False or payload.get("error"):
        return payload
    status = payload.get("status")
    playable = status == "ready"
    package_bytes = payload.get("package_bytes")
    if (not isinstance(package_bytes, int) or isinstance(package_bytes, bool)
            or package_bytes < 0):
        package_bytes = None
    meta: dict[str, Any] = {
        "ok": True,
        "kind": "recording_manifest",
        "ref": ref,
        "reference": ref,
        "task_id": task_id,
        "content_type": "application/json",
        "status": status,
        "playable": playable,
        "byte_length": _canonical_json_bytes(payload),
        "byte_length_scope": (
            "UTF-8 bytes of the resolved original manifest serialized as "
            "canonical JSON (sorted keys, compact separators); package_bytes "
            "is the package size, not this length"),
    }
    if package_bytes is not None:
        meta["package_bytes"] = package_bytes
    if not playable:
        meta["playable_reason"] = f"manifest status={status or 'unknown'}"
    return meta


def _drop_legacy_hint(payload: Any) -> Any:
    """Copy one legacy read envelope without its generic cross-tool hint."""
    if isinstance(payload, Mapping) and isinstance(payload.get("hint"), str):
        projected = dict(payload)
        del projected["hint"]
        return projected
    return payload


def _project_image_carrier(payload: Any, project) -> Any:
    """Apply ``project`` to the JSON payload of an image-block carrier.

    ``_with_frame_images`` returns ``[image block, ..., payload]``; only the
    JSON payload carries wire-visible rows, the image blocks pass through
    untouched.  A compact read with ``include_frames="inline"`` returns that
    shape, so the projections must not silently miss it.
    """
    if isinstance(payload, list):
        return [_project_image_carrier(item, project) for item in payload]
    return project(payload)


def project_platform_read(payload: Any) -> Any:
    """Drop the legacy read envelope's generic cross-tool hint.

    ``platform_read_payload`` ends every REST/v1 read with a hint naming the
    historical tools (``platform_write`` / ``motion_run`` / ``attachment``).
    On the canonical wire those names are hidden behind the five compact
    tools, and a read-only grant must not be advised to make write/motion
    calls it cannot and must not perform.  The legacy REST/v1 read keeps its
    envelope unchanged; like :func:`project_attachment_meta`, this runs only
    on the compact wire paths, after the already-authorized legacy result
    exists, and never performs a second read.
    """
    return _project_image_carrier(payload, _drop_legacy_hint)


def project_look(payload: Any) -> Any:
    """Drop the legacy look envelope's generic cross-tool hint.

    ``look`` reads ``sections="frames"`` through the same /agent-surface
    envelope, so its top-level hint names the hidden historical tools too.
    Frame refs, timestamps, status and the pixel mode are untouched; the
    REST face keeps its envelope; runs only on the compact wire paths after
    the already-authorized legacy result exists.
    """
    return _project_image_carrier(payload, _drop_legacy_hint)


def project_pipeline(result: Any) -> Any:
    """Apply the look projection to look steps inside a pipeline trace.

    A ``look`` step's trace output is the legacy read envelope, hint included;
    the compact wire drops exactly that hint, exactly as a direct look call
    does.  Every other step keeps its output byte-for-byte.
    """
    if isinstance(result, list):
        return [project_pipeline(item) for item in result]
    if isinstance(result, Mapping) and isinstance(result.get("trace"), list):
        trace = []
        for entry in result["trace"]:
            if (isinstance(entry, Mapping) and entry.get("op") == "look"
                    and isinstance(entry.get("output"), Mapping)):
                entry = {**entry, "output": project_look(entry["output"])}
            trace.append(entry)
        projected = dict(result)
        projected["trace"] = trace
        return projected
    return result


def is_wire_rap_profiles(arguments: Any) -> bool:
    """True when these wire arguments select the rap profiles catalog.

    Mirrors the legacy op normalization (``strip().lower()``, ``-`` → ``_``)
    so an odd casing cannot slip the local-path result past the projection.
    """
    return (isinstance(arguments, Mapping)
            and str(arguments.get("op") or "").strip().lower().replace("-", "_")
            == "profiles")


def project_rap_profiles(payload: Any) -> Any:
    """Drop the platform-local registry path from a rap(op="profiles") result.

    ``rap_dynamic_tools`` reports ``registry_path`` for operators inspecting
    the on-disk file; an MCP agent has no use for a platform-local path.  The
    registry policy, every capability row and the full Describe contract are
    untouched, and the REST/registry faces keep reporting the path.  Like the
    other wire projections this runs after the authorized legacy result
    exists and never re-reads the registry.
    """
    if isinstance(payload, Mapping):
        tools = payload.get("dynamic_tools")
        if isinstance(tools, Mapping) and "registry_path" in tools:
            projected = dict(payload)
            projected["dynamic_tools"] = {
                key: value for key, value in tools.items()
                if key != "registry_path"}
            return projected
    return payload


def call(name: str, arguments: Mapping[str, Any] | None) -> Any:
    """Execute one wire call through the exact legacy implementation."""
    target, params = route(name, arguments)
    result = _legacy_function(target)(**params)
    return project_call(name, arguments, params, result)


def project_call(name, arguments, params, result):
    """Apply the direct tool result contract to a completed call."""
    if name == "platform" and isinstance(arguments, Mapping):
        op = str(arguments.get("op") or "").strip()
        if op == "attachment":
            result = project_attachment_meta(params, result)
        elif op in PLATFORM_READ_WIRE_OPS:
            result = project_platform_read(result)
    elif name == "look":
        result = project_look(result)
    elif name == "pipeline":
        result = project_pipeline(result)
    elif name == "rap" and is_wire_rap_profiles(arguments):
        result = project_rap_profiles(result)
    return result


def platform_tool(op: str = "", params: dict[str, Any] | None = None) -> Any:
    """FastMCP-facing handler; schema is published separately."""
    return call("platform", {"op": op, "params": params or {}})


def motion_tool(op: str = "", params: dict[str, Any] | None = None) -> Any:
    """FastMCP-facing handler; schema is published separately."""
    return call("motion", {"op": op, "params": params or {}})


def look_tool(streams: str = "", what: str = "current", last_s: float = 0,
              since_ms: int = 0, until_ms: int = 0, fps: float = 0,
              max_frames: int = 12, return_images: str = "inline",
              actor: str = "") -> Any:
    """FastMCP-facing handler; schema is published separately."""
    return call("look", {"streams": streams, "what": what, "last_s": last_s,
                         "since_ms": since_ms, "until_ms": until_ms, "fps": fps,
                         "max_frames": max_frames,
                         "return_images": return_images, "actor": actor})


def rap_tool(op: str = "profiles", params: dict[str, Any] | None = None,
             confirm: bool = False, dry_run: bool = False,
             return_mode: str = "refs", actor: str = "") -> Any:
    """RAP 能力转发。op=call 也接受已注册机器的原生别名，原样透传：
    params={machine_id, instance_id, capability, input:{...}}，input 就是该能力
    Describe 的 input schema 对象；confirm 语义不变（默认预览，true 才执行）。
    """
    return call("rap", {"op": op, "params": params, "confirm": confirm,
                        "dry_run": dry_run, "return_mode": return_mode,
                        "actor": actor})


def pipeline_tool(steps: list, confirm: bool = False, on_error: str = "abort",
                  stop_on_error: bool = True, collect_images: int = 6,
                  include_steps: bool = True, actor: str = "") -> Any:
    """FastMCP-facing handler; schema is published separately."""
    return call("pipeline", {"steps": steps, "confirm": confirm,
                             "on_error": on_error,
                             "stop_on_error": stop_on_error,
                             "collect_images": collect_images,
                             "include_steps": include_steps, "actor": actor})


def _enum(schema: Mapping[str, Any], path: tuple[str, ...]) -> set[str] | None:
    value: Any = schema
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return None
    return set(value)


def validate_spec(name: str, schema: Mapping[str, Any],
                  groups: Mapping[str, Any]) -> bool:
    """Reject a frozen v2 spec whose enums are wider than its grants."""
    if not isinstance(schema, Mapping):
        return False
    if name == "platform":
        return _enum(schema, ("properties", "op", "enum")) == set(platform_ops(groups))
    if name == "motion":
        return _enum(schema, ("properties", "op", "enum")) == set(motion_ops(groups))
    if name == "rap":
        return _enum(schema, ("properties", "op", "enum")) == set(RAP_WIRE_OPS)
    if name == "pipeline":
        props = schema.get("properties")
        steps = props.get("steps") if isinstance(props, Mapping) else None
        item = steps.get("items") if isinstance(steps, Mapping) else None
        if not isinstance(item, Mapping) or not isinstance(item.get("properties"), Mapping):
            return False
        expected = pipeline_step_schema(groups)
        legacy = _enum(expected, ("properties", "op", "enum"))
        if _enum(item, ("properties", "op", "enum")) != legacy:
            return False
        # Existing signed v2 profiles advertised only flat {op,...} steps.
        if "tool" not in item["properties"]:
            return bool(legacy) and item.get("required") == ["op"]
        return (_enum(item, ("properties", "tool", "enum"))
                == _enum(expected, ("properties", "tool", "enum"))
                and item.get("oneOf") == expected.get("oneOf")
                and item.get("required") == expected.get("required")
                and item.get("not") == expected.get("not"))
    if name == "look":
        return isinstance(schema.get("properties"), Mapping)
    return name in WIRE_TOOL_NAMES
