#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent 面：一次调用读全「页面上能看到的一切」，一次调用写全「页面上能改的一切」。

为什么要有这一域：平台的读面被拆成二十多个端点（/state、/ui-config、/params、
/page-layout、/mails、/events、/logs、/tasks、/watcher-schemes、/system0、
/recordings/*、/control-plane …），写面散在七个配置域 + ops/human 执行域里。
Agent 想回答「现在能不能发车、这一步是谁在推、页面上有没有红色告警」要连打十
几轮；想「把 judge_interval_s 调到 0.5 并且同时换一张卡」则要先申请租约、逐域
写、再读回核对。本模块只做**汇总与事务**，不新增任何事实来源：

* ``platform_read``  —— 每个 section 直接调用既有的 payload 函数（与 WebUI 同源，
  因此永不漂移）；单节失败只写 warning，不拖垮整体；``budget_bytes`` 超预算时
  明确降级（图片→refs、历史/事件→更少行），**从不静默截断**。
* ``platform_write`` —— ``changes`` 在一次自动租约内顺序执行；参数级写前快照
  支持逆序回滚，锁自动获取与释放。Agent 因此永远不需要自己 ``platform_lock``。

热观察契约（三块 MCP 共用的信封，见 ``docs/reference/PLATFORM_MCP.md``）：

* 读：``{ok, as_of_unix_ms, revisions, sections, warnings, refs, truncated}``
* 写：``{ok, changed:[{path,before,after,applies}], revision, rolled_back, warnings}``

依赖纪律：模块层不 import server（会成环），一律经 ``_srv()`` 延迟取；不 import
机器人包——纯读面必须在没有硬件进程的镜像里也能跑。
"""
from __future__ import annotations

import copy
import math
import os
import re
import time
from typing import Any

import agent_announce
import control_plane
import param_registry
import data_sources.json_store as json_store
from frame_ring import MAX_FRAMES_PER_CAMERA

__all__ = [
    "READ_SECTIONS",
    "EXPLICIT_SECTIONS",
    "READ_ACCEPTED_SECTIONS",
    "FRAME_MODES",
    "WRITE_PATHS",
    "READ_DEFAULT_SECTIONS",
    "INLINE_BUDGET_BYTES",
    "platform_read_payload",
    "platform_write_payload",
    # 与 HTTP/MCP 共用的历史下划线别名（client.runtime 再导出给 server 面）。
    "_platform_read_payload",
    "_platform_write_payload",
]

#: 一次读的图片内联预算（与 action_ops 同值；集中在这里供读面复用）。
INLINE_BUDGET_BYTES = 3 * 1024 * 1024

#: ``sections`` 的全部取值（文档与会话内提示共用这一份）。
READ_SECTIONS = (
    "overview",
    "frames",
    "actions",
    "settings",
    "params",
    "layout",
    "ui",
    "registries",
    "cards",
    "plan",
    "runtime",
    "events",
    "logs",
    "mail",
    "memory",
    "tasks",
    "ops",
    "rap",
    "robot",
    "policy",
    "lock",
)

READ_DEFAULT_SECTIONS = ("overview",)

#: Explicit, opt-in compact reads.  They are deliberately *not* part of
#: ``READ_SECTIONS`` so ``sections="all"`` keeps its existing wire contract and
#: payload size.  Callers ask for them by name only.
EXPLICIT_SECTIONS = ("snapshot", "run_context", "vla")
READ_ACCEPTED_SECTIONS = READ_SECTIONS + EXPLICIT_SECTIONS

#: Bounds for the compact aggregates.  Every truncation is reported, never silent.
COMPACT_TEXT_LIMIT = 600
COMPACT_CAMERA_LIMIT = 16
COMPACT_RAP_RUNTIME_LIMIT = 8
COMPACT_PLAN_STEP_LIMIT = 20
COMPACT_RECORDING_VIDEO_LIMIT = 8
COMPACT_RECORDING_ERROR_LIMIT = 3
COMPACT_WARNING_LIMIT = 8

#: ``platform_write`` 接受的 path 前缀（``.`` 之后的细节见各处理分支）。
WRITE_PATHS = (
    "settings.",
    "ui.",
    "vla.",
    "watcher.",
    "system0.",
    "xr.",
    "cards.",
    "runtime.",
    "plan.",
    "rap.",
    "mail.",
    "memory.",
    "grounding.",
)


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules["server"]


def _now_ms() -> int:
    return int(time.time() * 1000)


class _SurfaceError(ValueError):
    """Bad request or unavailable prerequisite; carries an HTTP status."""

    def __init__(self, message: str, *, status: int = 400, code: str = "invalid_request",
                 details: Any = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.details = details


def _as_list(value) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.replace(",", " ").split() if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise _SurfaceError("sections 必须是字符串或字符串数组")


#: Natural-but-wrong section names an Agent commonly reaches for.  Keep this
#: tiny and exact: only ``runs`` is aliased, and the advertised payload section
#: stays ``tasks`` so existing consumers never see a second schema.
_SECTION_ALIASES = {"runs": "tasks"}


def _select_sections(raw) -> list[str]:
    wanted = [_SECTION_ALIASES.get(item, item) for item in _as_list(raw)]
    if not wanted or any(item in {"*", "all"} for item in wanted):
        # `all` deliberately means the historical 21-section aggregate.  The
        # compact explicit sections are opt-in and never inflate `all`.
        return list(READ_SECTIONS)
    unknown = [item for item in wanted if item not in READ_ACCEPTED_SECTIONS]
    if unknown:
        raise _SurfaceError(
            "未知 section：" + ", ".join(unknown) + "（可用：" + ", ".join(READ_ACCEPTED_SECTIONS) + "）",
            details={"sections": list(READ_ACCEPTED_SECTIONS),
                     "explicit_sections": list(EXPLICIT_SECTIONS)},
        )
    # 稳定顺序：按声明序返回，Agent 的 diff 因而可比。
    return [name for name in READ_ACCEPTED_SECTIONS if name in set(wanted)]


def _int(value, default, *, low=0, high=None):
    try:
        number = int(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise _SurfaceError(f"需要整数：{value!r}") from None
    number = max(low, number)
    return min(high, number) if high is not None else number


def _detail(value) -> str:
    detail = str(value or "summary").strip().lower()
    if detail not in {"summary", "full", "meta", "metadata"}:
        raise _SurfaceError("detail 必须是 summary / full")
    return "full" if detail == "full" else "summary"


def _pair(payload):
    """Normalize a legacy payload helper into (payload, status)."""
    if isinstance(payload, tuple) and len(payload) == 2:
        first, second = payload
        if isinstance(first, int) and not isinstance(first, bool):
            return second, first
        return first, second if isinstance(second, int) else 200
    return payload, 200


# ---------------------------------------------------------------- sections ---

#: include_frames 的合法取值。inline = 逐帧内联像素（数量随相机路数变化，不做拼图）。
FRAME_MODES = ("refs", "inline", "none")


def _canonical_stream(value) -> str:
    """Normalize one stream name at the agent-surface boundary.

    The shared history pool keys H.264 frames by its short camera slot while
    the live observation/database surface uses canonical stream ids.  Accept
    every alias the bindings layer knows and emit one stable name so current /
    recent / window results and their attachment refs round-trip.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        from bindings.vendor_camera import canonical_stream
    except Exception:  # noqa: BLE001 - minimal images may omit robot bindings
        return text
    return canonical_stream(text)


def _wanted_streams(value) -> set[str]:
    if value in (None, "", [], ()):
        return set()
    if isinstance(value, str):
        names = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set)):
        names = [str(item) for item in value]
    else:
        names = [str(value)]
    return {_canonical_stream(name) for name in names if str(name).strip()}


def _history_camera(stream_id: str) -> str:
    """Canonical stream id -> the camera slot stored by the history pool."""
    prefix = "camera_"
    return stream_id[len(prefix):] if stream_id.startswith(prefix) else stream_id


def _select_frames(payload, wanted: set[str]):
    """Filter an observation payload to wanted streams and normalize ids."""
    images = []
    for image in payload.get("images") or []:
        if not isinstance(image, dict):
            continue
        stream_id = _canonical_stream(image.get("stream_id"))
        if wanted and stream_id not in wanted:
            continue
        item = dict(image)
        item["stream_id"] = stream_id
        images.append(item)
    return images


def _frame_refs(include_frames: str, *, streams=None):
    """Observation frames in the requested fidelity (never blocks on a cold cache).

    两种取帧口径：refs（默认，只给 id/时间戳/attachment 句柄）、inline（逐帧像素；
    MCP 适配器会把每一帧转成一个图片内容块，路数由相机决定）。

    ``streams`` 与 recent/window 共用同一套别名归一；过滤同时作用于元数据和
    inline 像素。未知/别名输入都会落到规范 stream_id，返回的 ref 因而可立即回取。
    """
    if include_frames == "none":
        return None, []
    wanted = _wanted_streams(streams)
    wants_pixels = include_frames == "inline"
    payload = _srv()._obs_payload(include_images=wants_pixels)
    images = _select_frames(payload, wanted)
    total = sum(int((image or {}).get("byte_length") or 0) for image in images)
    degraded = wants_pixels and total > INLINE_BUDGET_BYTES
    refs = [
        {
            "stream_id": image.get("stream_id"),
            "frame_id": image.get("frame_id"),
            "timestamp_unix_ms": image.get("timestamp_unix_ms"),
            "byte_length": image.get("byte_length"),
            "ref": f"attachment://frame/{image.get('stream_id')}/{image.get('frame_id')}",
        }
        for image in images
    ]
    body = {
        "observation_id": payload.get("observation_id"),
        "captured_at_unix_ms": payload.get("captured_at_unix_ms"),
        "cache": payload.get("cache") or {},
        "error": payload.get("error"),
        "images": images if wants_pixels and not degraded else None,
        "frames": refs,
    }
    if degraded:
        body["degraded"] = "inline 体积超预算，已降级为 refs"
    return body, refs


def _truthy(value) -> bool:
    """GET query 里的布尔是字符串（"1"/"true"/…），统一在这里判定。

    2026-10-27：`raw.get(x) is True` 在 GET 路径上永远不成立——平台读面是
    GET /agent-surface?x=true，parse_qs 只给字符串。rap_full / registries_full
    两个开关曾因此完全失效且无任何报错。
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return value is True


def _wants_full_registries(ctx) -> bool:
    """overview 里要不要内联全量注册表（system0 的 machines/options 很大）。"""
    raw = ctx["raw"]
    if str(raw.get("detail") or "").lower() == "full":
        return True
    if _truthy(raw.get("registries_full")):
        return True
    return "registries" in {item.strip() for item in str(raw.get("sections") or "").split(",")}


def _system0_summary(system0: dict) -> dict:
    """system0 注册表的「一眼够用」摘要（全量见 sections="registries"）。"""
    def _count(value):
        return len(value) if isinstance(value, (list, dict)) else 0
    machine = system0.get("machine") if isinstance(system0.get("machine"), dict) else {}
    return {
        "ok": system0.get("ok"),
        "selected": system0.get("selected"),
        "motion_addr": system0.get("motion_addr"),
        "media_stream_base": system0.get("media_stream_base"),
        "vla_backend": system0.get("vla_backend"),
        "machine": {key: machine.get(key) for key in ("ok", "id", "label", "error")
                    if key in machine},
        "cameras": len(system0.get("camera_streams") or []),
        "options": _count(system0.get("options")),
        "machines": _count(system0.get("machines")),
        "slim": True,
        "how_to_get_full": "platform_read(sections=\"registries\", detail=\"full\")",
    }


def _request_snapshot(ctx):
    """Keep the active task and its status consistent within one aggregate read."""
    if "status_snapshot" not in ctx:
        ctx["status_snapshot"] = _srv()._snapshot()
    return ctx["status_snapshot"]


def _section_overview(section, ctx):
    servers = _srv()
    snapshot = _request_snapshot(ctx)
    task_id = ctx["task_id"] or str(snapshot.get("active_task_id") or "")
    frames, refs = _frame_refs(ctx["include_frames"])
    overview = {
        "generated_at_unix_ms": _now_ms(),
        "task_id": task_id or None,
        "status": snapshot,
        # ui_config 里 settings/config 两块与 sections="settings" 完全重复
        # （8.6KB 里 7.6KB 是它们）。overview 只留「页面上此刻填了/选了什么」
        # 这类别处没有的信息，参数值要看得去 sections="settings"。
        "ui_config": _slim_ui_config(servers._ui_config_payload()),
        "frames": frames,
        "registries": {
            "action_backends": servers._control_vla_payload(),
            "watcher_schemes": servers._watcher_schemes_payload().get("schemes"),
            "system0": servers._system0_snapshot(),
        },
        "policy": control_plane.public_policy(),
        "lock": control_plane.public_lock(include_token=False),
        "hint": (
            "这里是「人此刻在页面上看到的全部状态」的摘要。要看某一类细节用 "
            "sections=[settings|registries|ops|mail|events|tasks|rap|robot...]；"
            "要动机械臂用 motion_run；要改配置用 platform_write。"
        ),
    }
    if task_id:
        try:
            overview["plan"] = _pair(servers._plan_get_payload(task_id))[0]
        except Exception as exc:  # noqa: BLE001 - best-effort aggregate
            ctx["warn"](f"plan: {type(exc).__name__}: {exc}")
        try:
            overview["runtime"] = servers._runtime_snapshot_payload(task_id)
        except Exception as exc:  # noqa: BLE001
            ctx["warn"](f"runtime: {type(exc).__name__}: {exc}")
    try:
        tasks = servers._tasks_payload()
        overview["tasks"] = {
            "active_task_id": snapshot.get("active_task_id"),
            "total": tasks.get("total"),
            # 摘要只留 3 条（2026-10-27）：overview 是**每次**读面的默认分区，
            # 原来塞 10 条近期任务 + 26 条收尾记录 = 52KB，其中绝大部分是
            # 历史垃圾。要看长历史用 sections="tasks"（有 offset/limit 分页）。
            "recent": (tasks.get("tasks") or [])[:3],
            "note": "只列最近 3 条；完整历史用 sections=\"tasks\"（支持 offset/limit）",
        }
    except Exception as exc:  # noqa: BLE001
        ctx["warn"](f"tasks: {type(exc).__name__}: {exc}")
    try:
        overview["ops"] = _slim_ops(_section_ops("ops", {**ctx, "detail": "summary"})[0])
    except Exception as exc:  # noqa: BLE001
        ctx["warn"](f"ops: {type(exc).__name__}: {exc}")
    try:
        from domains import rap as rap_domain
        overview["rap"] = rap_domain.rap_snapshot_payload(summary=True)
    except Exception as exc:  # noqa: BLE001
        ctx["warn"](f"rap: {type(exc).__name__}: {exc}")
    # 体积纪律（2026-10-27 评审）：overview 的 registries 里 system0 的
    # machines/options/selected_profile 合计 182KB，占整个 overview 的 79%——
    # 「看一眼运行状态」不该拖这么重的注册表。这里默认给摘要，全量按需：
    #   platform_read(sections="registries", detail="full")
    registries = overview.get("registries")
    if isinstance(registries, dict) and not _wants_full_registries(ctx):
        system0 = registries.get("system0")
        if isinstance(system0, dict):
            registries["system0"] = _system0_summary(system0)
    return overview, refs


def _section_frames(section, ctx):
    """只回帧 + 状态摘要：「看现场」。

    三种口径（2026-10-26 扩展，供 MCP ``look`` 工具使用）：

    * ``what=current``（默认）：当前一帧（观测缓存），行为与之前一致；
    * ``what=recent`` / ``minutes``：最近 ``last_s`` 秒按 ``fps`` 抽帧（帧环形缓存）；
    * ``what=window``：``since_ms``/``until_ms`` 指定时间段按 ``fps`` 抽帧。

    ``streams`` 指定看哪几路（逗号分隔 stream_id，缺省全部）。多帧时每帧一个
    图片条目（``images[]`` 里带 base64，由 MCP 层转原生图片块），JSON 里保留
    stream_id / t_ms / frame_id 便于对齐。帧环形缓存的窗口与采样率是平台设置
    （默认 5 分钟 / 5Hz），查不到的区间如实返回 ``missing_reason``。
    """
    servers = _srv()
    snapshot = _request_snapshot(ctx)
    task_id = str(snapshot.get("active_task_id") or "")
    status = {
        "busy": snapshot.get("busy"),
        "paused": snapshot.get("paused"),
        "human_hold": snapshot.get("human_hold"),
        "task_id": task_id or None,
        "active_instruction": snapshot.get("active_instruction"),
        "active_detail": snapshot.get("active_detail"),
        "active_execution_scheme": snapshot.get("active_execution_scheme"),
    }
    raw = ctx["raw"]
    what = str(raw.get("what") or "current").strip().lower()
    if what not in {"current", "recent", "window", "minutes"}:
        raise _SurfaceError("what 必须是 current / recent / window / minutes")
    wanted = _wanted_streams(raw.get("streams"))
    if what == "current":
        frames, refs = _frame_refs(ctx["include_frames"], streams=wanted)
        if not wanted:
            ctx["current_frames"] = frames
        return {"what": "current", "frames": frames, "status": status}, refs

    # 2026-10-27：优先用 H.264 回看池（常驻 WHEP 收包 + 关键帧索引，同等内存
    # 下可回看时长是 JPEG 池的数倍）；没有 H.264 流（媒体服务不可用）时如实
    # 回退到旧的 JPEG 帧环，并在 pixel_source 里标出来。
    ring = servers._look_ring()
    h264_mode = ring is not None and bool((ring.stats() or {}).get("cameras"))
    if not h264_mode:
        ring = servers._frame_ring()
    if ring is None:
        raise _SurfaceError("回看缓存不可用（H.264 常驻流与 JPEG 帧环都未启动）",
                            status=503, code="frame_ring_unavailable")
    def _num(name):
        try:
            value = float(raw.get(name))
        except (TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) else 0.0

    last_s = _num("last_s") or (300.0 if what == "minutes" else 0.0)
    fps = _num("fps") or (0.2 if what == "minutes" else 1.0)
    max_frames = _int(raw.get("max_frames", raw.get("limit")), 12,
                      low=1, high=MAX_FRAMES_PER_CAMERA)
    window = {
        "last_s": last_s or None,
        "since_ms": _num("since_ms") or None,
        "until_ms": _num("until_ms") or None,
        "fps": fps,
        "max_frames": max_frames,
    }
    if h264_mode:
        window["cameras"] = sorted({_history_camera(stream_id) for stream_id in wanted}) or None
    result = ring.window(**window)
    # The history pool returns its internal slot names.  Normalize every row
    # before filtering/emitting so recent/window use the same ids as current.
    rows = []
    for row in result.get("frames") or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item["stream_id"] = _canonical_stream(row.get("stream_id"))
        rows.append(item)
    result = {**result, "frames": rows}
    picked = [row for row in rows
              if not wanted or row["stream_id"] in wanted]
    available = {_canonical_stream(stream_id)
                 for stream_id in result.get("streams") or []}
    available.update(row["stream_id"] for row in rows)
    if wanted:
        unknown = sorted(wanted - available)
        if unknown:
            status["unknown_streams"] = unknown
    images = []
    frame_rows = []
    if ctx["include_frames"] == "inline":
        for row in picked:
            images.append({"stream_id": row["stream_id"],
                           "media_type": "image/jpeg",
                           "frame_id": row["frame_id"],
                           "timestamp_unix_ms": row["t_ms"],
                           "observation_id": row["observation_id"],
                           "byte_length": len(row["base64"]) * 3 // 4,
                           "base64": row["base64"]})
    for row in picked:
        frame_rows.append({
            "stream_id": row["stream_id"],
            "t_ms": row["t_ms"],
            "frame_id": row["frame_id"],
            "timestamp_source": row["timestamp_source"],
            "observation_id": row["observation_id"],
            "byte_length": row.get("byte_length"),
            "ref": f"attachment://frame/{row['stream_id']}/{row['frame_id']}",
        })
    window = dict(result.get("window") or {})
    cached = dict(result.get("cached") or {})
    body = {
        "what": what,
        "frames": {
            "frames": frame_rows,
            "images": images if images else None,
            "window": window,
            "cached": cached,
            "error": None,
        },
        "status": status,
        "pixel_source": ("h264_ring" if h264_mode else "jpeg_frame_ring"),
        "missing_reason": (None if picked else
                           ("该时间段不在 H.264 回看池窗口内（或常驻流刚启动/媒体服务不可用）——"
                            "可用 look(what=\"current\") 看当前帧，或加大"
                            " frame_ring_window_s / frame_ring_max_mb"
                            if h264_mode else
                            "该时间段不在 JPEG 帧环窗口内（或缓存刚启动）——"
                            "可用 look(what=\"current\") 看当前帧，或加大平台设置的缓存窗口")),
    }
    refs = [{"stream_id": row["stream_id"],
             "frame_id": row["frame_id"],
             "ref": f"attachment://frame/{row['stream_id']}/{row['frame_id']}",
             "t_ms": row["t_ms"]} for row in picked]
    return body, refs


def _param_specs() -> dict:
    return {spec.key: spec for spec in param_registry.PARAM_REGISTRY.values()}


def _section_actions(section, ctx):
    """直驱动作台账（最近 N 条）：motion_run(action/infer/execute) 的落档。

    直驱没有 run 生命周期，不进 tasks/mail/events；这份轻量流水让 Agent 事后能
    对账「刚才那些 action_id 里哪次真的执行了、执行了几步、首末命令墙钟是多少」。
    """
    from domains import action_ops

    return action_ops.read_action_journal(limit=ctx["limit"], offset=ctx["offset"]), []


def _section_settings(section, ctx):
    """Every knob the WebUI can toggle, with its resolved value and metadata."""
    servers = _srv()
    current = {**servers._settings_snapshot(), **servers.display_settings()}
    # 机密键（判定/监视模型密钥）只回「已设置 + 尾号」，不把明文塞进快照。
    for secret_key in ("vlm_api_key", "monitor_vlm_api_key", "llm_api_key"):
        value = current.pop(secret_key, None)
        if value not in (None, ""):
            current[secret_key + "_set"] = True
            current[secret_key + "_tail"] = f"***{str(value)[-4:]}"
    # 注册表默认值是「平台默认」的声明源：Agent 需要看到每个参数**即使未显式
    # 保存过**的生效值（/run 会按缺省链解析），所以快照为空时也逐键补默认。
    specs = _param_specs()
    for key, spec in specs.items():
        if key not in current and spec.settings:
            current[key] = spec.default
    rows = {}
    for key, value in current.items():
        spec = specs.get(key)
        lowered = key.lower()
        secret = bool(spec.secret) if spec else any(
            part in lowered for part in ("api_key", "password", "token", "secret"))
        entry = {
            "value": None if secret else value,
            "kind": spec.kind if spec else None,
            "label": spec.label if spec else None,
            "panel": spec.panel if spec else None,
            "band": list(spec.band) if spec and spec.band else None,
            "default": spec.default if spec else None,
            "settings": bool(spec.settings) if spec else False,
            "secret": secret,
        }
        if secret:
            entry["set"] = value not in (None, "")
            entry["tail"] = (f"***{str(value)[-4:]}"
                             if isinstance(value, str) and len(value) >= 8 else None)
        rows[key] = entry
    body = {"values": rows, "count": len(rows), "revision": _revision()}
    if ctx["detail"] == "full":
        body["specs"] = {key: spec.as_payload() for key, spec in specs.items()}
    return body, []


def _section_params(section, ctx):
    return param_registry.registry_payload(), []


def _section_layout(section, ctx):
    return param_registry.page_layout_payload(), []


def _section_ui(section, ctx):
    servers = _srv()
    return {
        "ui_config": servers._ui_config_payload(),
        "plan_draft": servers._plan_draft_snapshot(),
        "ui_prefs": servers._ui_prefs_snapshot(),
    }, []


def _section_vla(section, ctx):
    """List only the model choices needed for Agent queue calls."""
    registry = _srv()._control_vla_payload()
    fields = ("id", "label", "transport", "model_family", "api_key_set")
    return {"default": registry["default"],
            "options": [{key: row[key] for key in fields if key in row}
                        for row in registry["options"] if isinstance(row, dict)]}, []


def _section_registries(section, ctx):
    servers = _srv()
    body = {
        "action_backends": servers._control_vla_payload(),
        "watcher_schemes": servers._watcher_schemes_payload().get("schemes"),
        "monitor_schemes": {
            "options": ["none", "mid_term"],
            "param_keys": [
                key for key in servers._settings_snapshot()
                if str(key).startswith("monitor") or key == "memory"
            ],
        },
        "system0": servers._system0_snapshot(),
        "xr_harness": servers._xr_harness_public(servers._xr_harness_load()),
    }
    if ctx["detail"] == "full":
        body["params"] = param_registry.registry_payload()
    return body, []


def _card_projection(card, detail):
    if detail == "full":
        return card
    return {
        key: card.get(key) for key in (
            "card_id", "title", "summary", "tags", "purpose", "card_type",
            "instruction", "groups", "created_at_unix_ms", "updated_at_unix_ms",
        ) if key in card
    }


def _section_cards(section, ctx):
    import data_sources.task_cards as task_cards

    items = list(task_cards.list_cards() or [])
    limit = ctx["limit"]
    projected = [_card_projection(card, ctx["detail"]) for card in items[:limit]]
    body = {"items": projected, "count": len(items), "truncated": len(items) > limit}
    wanted = [key[len("cards."):] for key in ctx["keys"] if key.startswith("cards.")]
    if wanted:
        picked = {}
        for card_id in wanted:
            card = task_cards.load_card(card_id) if task_cards.CARD_ID_RE.match(card_id) else None
            picked[card_id] = card or {"ok": False, "error": "card not found"}
        body["picked"] = picked
    return body, []


def _section_plan(section, ctx):
    servers = _srv()
    task_id = ctx["task_id"] or str(_request_snapshot(ctx).get("active_task_id") or "")
    if not task_id:
        return {"plan": None, "note": "当前没有活动任务；传 task_id 可读历史 run 的 Plan"}, []
    payload, code = _pair(servers._plan_get_payload(task_id))
    return {"task_id": task_id, "plan": payload, "status": code}, []


def _section_runtime(section, ctx):
    servers = _srv()
    task_id = ctx["task_id"] or str(_request_snapshot(ctx).get("active_task_id") or "")
    body = {"task_id": task_id or None}
    try:
        body["overrides_default"] = _pair(servers._runtime_get_payload(None))[0]
    except Exception as exc:  # noqa: BLE001
        ctx["warn"](f"overrides_default: {type(exc).__name__}: {exc}")
    if task_id:
        body["runtime"] = servers._runtime_snapshot_payload(task_id)
        try:
            body["overrides"] = _pair(servers._runtime_get_payload(task_id))[0]
        except Exception as exc:  # noqa: BLE001
            ctx["warn"](f"overrides: {type(exc).__name__}: {exc}")
    return body, []


def _section_events(section, ctx):
    servers = _srv()
    task_id = ctx["task_id"] or str(_request_snapshot(ctx).get("active_task_id") or "")
    query = f"limit={ctx['limit']}"
    if task_id:
        query += f"&task_id={task_id}"
    if ctx["since"]:
        query += f"&since={ctx['since']}"
    payload, code = _pair(servers._events_payload(query))
    return {"task_id": task_id or None, "events": payload, "status": code}, []


def _section_logs(section, ctx):
    servers = _srv()
    task_id = ctx["task_id"] or str(_request_snapshot(ctx).get("active_task_id") or "")
    if not task_id:
        return {"logs": None, "note": "没有活动任务；传 task_id 读历史 log"}, []
    body = {"task_id": task_id}
    for stream in ("vla", "watch"):
        try:
            payload, code = _pair(servers._logs_payload(f"task_id={task_id}&stream={stream}"))
            body[stream] = {"status": code, "log": payload}
        except Exception as exc:  # noqa: BLE001
            ctx["warn"](f"logs.{stream}: {type(exc).__name__}: {exc}")
    return body, []


def _section_memory(section, ctx):
    """长期记忆（大脑权威、小脑只读副本）当前版本。

    2026-10-27：旧 ``xr.memory.read`` 下线后，长期记忆改走
    ``platform_read(sections="memory", keys=<scope>)``；写走
    ``platform_write(changes=[{"path": "memory.long", "value": {"scope": …, "text": …}}])``。
    """
    servers = _srv()
    scopes = []
    # keys 可能是 "a,b" 也可能是被上游 str 化的列表（"['a']"）——两种都吃
    raw_keys = ctx["raw"].get("keys")
    if isinstance(raw_keys, (list, tuple)):
        scopes = [str(item).strip() for item in raw_keys if str(item).strip()]
    else:
        text = str(raw_keys or "").strip().strip("[]")
        scopes = [item.strip().strip("'\"") for item in text.split(",")
                  if item.strip().strip("'\"")]
    if not scopes:
        task_id = ctx["task_id"] or str(_request_snapshot(ctx).get("active_task_id") or "")
        if task_id:
            scopes = [task_id]
    documents = {}
    for scope in scopes:
        if not servers._valid_memory_scope(scope):
            documents[scope] = {"error": "scope 不合法（字母数字开头 + . _ -，长度 ≤64）"}
            continue
        documents[scope] = servers._memory_long_snapshot(scope)
    return {
        "scopes": scopes,
        "documents": documents,
        "note": ("长期记忆的权威源在大脑，小脑只有只读副本；未写过的 scope 返回 "
                 "text=\"\"、seq=0。写入口：platform_write(memory.long)。"),
    }, []


def _section_mail(section, ctx):
    """收发两箱 + 订阅位点（cursor/generation）+ 推送订阅摘要。

    带 since 时走增量（长轮询：wait_s 秒内有新件立即返回）——这是给「没有邮件
    系统的 Agent Harness」的订阅通道；不带 since 就是原来的两箱视图（原生邮件
    机制完全不变）。
    """
    servers = _srv()
    task_id = ctx["task_id"] or str(_request_snapshot(ctx).get("active_task_id") or "")
    scope = "all" if str(ctx["raw"].get("scope") or "").lower() == "all" else "run"
    query = f"task_id={task_id}&scope={scope}"
    if ctx.get("since"):
        query += f"&since={ctx['since']}"
        if ctx.get("wait_s"):
            query += f"&wait_s={ctx['wait_s']}"
    payload, code = _pair(servers._mails_payload(query))
    cursor = payload.get("cursor") if isinstance(payload, dict) else None
    payload = _trim_mail(payload, int(ctx["limit"] or 0))
    return {"scope": scope, "task_id": task_id or None, "mail": payload,
            "cursor": cursor, "status": code}, []


def _trim_mail(payload, limit: int):
    """把收发两箱裁到最近 ``limit`` 条（0 = 不裁）。

    实测 scope="all" 一次 218KB / 120 封——读面默认不该拖这么大的历史。limit
    复用 platform_read 既有的 limit 参数（默认 50），并回一封 ``dropped`` 计数，
    让调用方知道"还有更多"，而不是以为这就是全部。要看更早的用 since 增量。
    """
    if not isinstance(payload, dict) or limit <= 0:
        return payload
    # 注意层次：这里拿到的是 _mails_payload 的**直接**返回（含 out/in/sources…），
    # 外层信封里的 "mail" 键是 _section_mail 返回时包上去的，不在这里。
    mail = payload.get("mail") if isinstance(payload.get("mail"), dict) else payload
    trimmed = dict(mail)
    dropped = {}
    for lane in ("out", "in"):
        rows = mail.get(lane)
        if isinstance(rows, list) and len(rows) > limit:
            trimmed[lane] = rows[-limit:]
            dropped[lane] = len(rows) - limit
        else:
            trimmed[lane] = rows
    if dropped:
        trimmed["dropped"] = dropped
        trimmed["note"] = ('已只回最近 %d 条；更早的用 since=<cursor> 增量拉，'
                           '或 platform_read(sections="mail", limit=更大)' % limit)
    if mail is payload:
        return trimmed
    payload = dict(payload)
    payload["mail"] = trimmed
    return payload


def _section_tasks(section, ctx):
    servers = _srv()
    payload = servers._tasks_payload(f"offset={ctx['offset']}&limit={ctx['limit']}")
    return {"page": {"offset": ctx["offset"], "limit": ctx["limit"]}, "tasks": payload}, []


def _slim_ui_config(ui_config) -> dict:
    """overview 里 ui_config 的瘦身版：只留「页面此刻的样子」。

    settings / config 两块是参数当前值与默认值的整份拷贝，与
    ``sections="settings"`` 逐字重复（8.6KB 里占 7.6KB）。真正只有这里才有的
    是 plan_draft（页面草稿）与 ui_prefs（浏览器偏好影子）。
    """
    if not isinstance(ui_config, dict):
        return ui_config
    keep = {}
    for key in ("ok", "plan_draft", "ui_prefs"):
        if key in ui_config:
            keep[key] = ui_config[key]
    keep["note"] = '参数当前值见 sections="settings"；完整形态见 sections="ui"'
    return keep


def _slim_ops(ops: dict) -> dict:
    """overview 里 ops 的瘦身版：只留计数与水位，砍掉历史条目数组。

    2026-10-27 实测 overview 52KB，其中 ops 占 21KB——主要是
    finalize_queue.items（26 条已完成的收尾记录，每条带整条包装路径）
    和 recordings.recordings（12 条录制包明细）。这些在「总览」里没有
    信息价值：总数与状态计数已经说明了一切。

    完整列表仍在 sections="ops"（不受影响），overview 只留一眼能看懂的
    水位。这不是删数据，是让「摘要」名副其实。
    """
    slim = dict(ops or {})

    finalize = slim.get("finalize_queue")
    if isinstance(finalize, dict):
        # 只留「有多少在排队/在跑/失败」，不留逐条记录。
        slim["finalize_queue"] = {
            key: finalize.get(key) for key in
            ("ok", "paused", "total", "pending", "finalizing", "done", "failed", "counts")
            if key in finalize
        }
        slim["finalize_queue"]["note"] = '逐条记录见 sections="ops"'
    upload = slim.get("upload_queue")
    if isinstance(upload, dict):
        slim["upload_queue"] = {
            key: upload.get(key) for key in
            ("ok", "paused", "total", "pending", "uploading", "done", "failed", "counts")
            if key in upload
        }
        slim["upload_queue"]["note"] = '逐条记录见 sections="ops"'
    recordings = slim.get("recordings")
    if isinstance(recordings, dict):
        # 录制包只回「一共几条、最近一条是谁」，明细留给 ops。
        items = recordings.get("recordings") or []
        slim["recordings"] = {
            "ok": recordings.get("ok"),
            "count": recordings.get("count"),
            "total": recordings.get("total"),
            "latest": ([{"task_id": item.get("task_id"),
                         "status": (item.get("recording") or {}).get("status"),
                         "duration_s": (item.get("recording") or {}).get("duration_s")}
                        for item in items[:1]] or []),
            "note": '完整列表见 sections="ops"',
        }
    return slim


def _section_ops(section, ctx):
    """Queues, monitors, recordings, teleop and hand-eye: the operator console."""
    from domains import ops as ops_domain

    servers = _srv()
    body: dict[str, Any] = {}
    readers = {
        "health": lambda: servers._authoritative_snapshot(),
        "monitor_now": lambda: servers._sysmon_now_payload(),
        "upload_queue": lambda: servers._upload_queue_status_payload(),
        "finalize_queue": lambda: servers._finalize_queue_status_payload(),
        "recordings": lambda: ops_domain.control_ops_operation("ops", "recordings", {}),
    }
    if ctx["detail"] == "full":
        readers["monitor_rpc"] = lambda: servers._sysmon_rpc_payload()
    for name, reader in readers.items():
        try:
            body[name] = _pair(reader())[0]
        except Exception as exc:  # noqa: BLE001
            ctx["warn"](f"ops.{name}: {type(exc).__name__}: {exc}")
    try:
        body["teleop"] = servers._rap_teleop_status()
    except Exception as exc:  # noqa: BLE001
        ctx["warn"](f"ops.teleop: {type(exc).__name__}: {exc}")
    # 回看缓存（look 的数据源）：常驻 WHEP → H.264 池的实时水位。Agent 调 look
    # 前先看这里就知道「能回看多久、从哪一刻起有数据」，不用试探性取帧。
    try:
        body["look_ring"] = _look_ring_status(servers)
    except Exception as exc:  # noqa: BLE001
        ctx["warn"](f"ops.look_ring: {type(exc).__name__}: {exc}")
    return body, []


def _look_ring_status(servers) -> dict:
    """回看池一行状态：运行态 + 水位 + 有效可回看区间。"""
    import platform_recording

    resident = platform_recording._resident_status()
    ring = servers._look_ring()
    stats = (ring.stats() if ring is not None else {}) or {}
    return {
        "running": resident.get("running"),
        "error": resident.get("error") or None,
        "reconnects": resident.get("reconnects"),
        "ready_streams": resident.get("ready"),
        "pixel_source": stats.get("pixel_source"),
        "cameras": stats.get("cameras"),
        # 水位：mb/max_mb 与 span_s（各路池内实际跨度的秒数）
        "mb": stats.get("mb"),
        "max_mb": stats.get("max_mb"),
        "window_s": stats.get("window_s"),
        "span_s": stats.get("span_s"),
        "oldest_unix_ms": stats.get("oldest_unix_ms"),
        "newest_unix_ms": stats.get("newest_unix_ms"),
        # >0 = 淘汰切断了 GOP 链（关键帧边界纪律被破坏），取帧会有空洞
        "orphan_packets": stats.get("orphan_packets"),
        "decode_errors": stats.get("decode_errors"),
    }


def _section_rap(section, ctx):
    from domains import rap as rap_domain

    # rap_full 走 GET query 时是字符串 "true"/"1"（parse_qs 只给字符串），
    # `is True` 永远不成立——2026-10-27 修：之前 rap_full=true 被静默忽略，
    # 调用方拿到的永远是 summary（runtimes[].capabilities 为空），
    # 于是"完整能力目录"这个入口事实上不存在。
    full = ctx["detail"] == "full" or _truthy(ctx["raw"].get("rap_full"))
    return rap_domain.rap_snapshot_payload(summary=not full), []


def _section_robot(section, ctx):
    return {"state": _srv()._state_payload()}, []


#: 会改变物理世界或让任务不可逆的操作（必须 confirm=true）。
#: 2026-10-27 统一声明：以前"哪些需要确认"散落在三个入口的 docstring 里，Agent 只能
#: 靠读描述猜；现在 policy 段一次性下发，Agent 能在规划阶段就知道要不要确认。
DANGEROUS_OPERATIONS = (
    {"tool": "motion_run", "fields": {"mode": "action|execute"}, "confirm": True,
     "why": "驱动机械臂执行轨迹（infer/execute=false/dry_run 不需要确认）"},
    {"tool": "motion_action", "fields": {"action": "home|grippers|calibrate_gripper_zero|"
                                                 "set_trajectory_targets|follow_trajectory|"
                                                 "hand_guiding|record_start|record_stop"},
     "confirm": True, "why": "改变机械臂姿态/夹爪/录制状态（stop 是安全通道，免确认）"},
    {"tool": "pipeline", "fields": {"steps[]": "含上述动作步骤"}, "confirm": True,
     "why": "整条脚本一次确认，或危险步骤各自带 confirm"},
    {"tool": "cards", "fields": {"op": "dispatch_execute"}, "confirm": True,
     "why": "确认派发会真起一趟任务"},
    {"tool": "platform_control", "fields": {"domain": "op", "operation": "shutdown|joint_zero|"
                                                "teleop_start|teleop_stop|hand_eye_start|"
                                                "hand_eye_store|master_follow|replay_axis|"
                                                "tasks_delete|grounding_save|gripper_zero"},
     "confirm": True, "why": "运维级不可逆操作"},
    {"tool": "platform_control", "fields": {"domain": "run", "operation": "takeover|terminate|"
                                                "stop"},
     "confirm": True, "why": "中断/接管正在运行的任务（human 判定的 hold/assist 也需确认）"},
    {"tool": "platform_write", "fields": {"path": "cards.*|memory.*|system0.select|vla.delete"},
     "confirm": False, "why": "改配置/记忆不需要 confirm，但会按参数级回滚语义生效"},
)


def _section_policy(section, ctx):
    body = control_plane.public_policy()
    body = dict(body) if isinstance(body, dict) else {"policy": body}
    body.setdefault("dangerous_operations", list(DANGEROUS_OPERATIONS))
    body.setdefault(
        "confirm_convention",
        "所有会动机械臂/不可逆的操作都只要一个布尔 confirm=true；安全通道"
        "（motion_action(action=\"stop\")、platform_control(domain=\"run\", "
        "operation=\"stop\")）永远免确认、不被锁阻塞。")
    return body, []


def _section_lock(section, ctx):
    return control_plane.public_lock(include_token=False), []


# ------------------------------------------------ bounded read aggregates ---
# `snapshot` and `run_context` are opt-in compact projections over the same
# existing sources as the large sections.  They intentionally do not reuse the
# all-sections aggregate: an Agent asking "what is the state?" must not pay for
# settings/registries/log history.  Every missing or truncated part is named.

def _compact_text(value, limit: int = COMPACT_TEXT_LIMIT):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


_URI_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s]+")
_PATH_RE = re.compile(r"(?<![\w])(?:/(?:[^\s/:]+/)*[^\s/:]+|[A-Za-z]:\\[^\s]+)")


def _compact_error_text(value, limit: int = 240):
    """Keep a factual reason without leaking filesystem/internal URIs."""
    text = _compact_text(value, limit)
    if not text:
        return None
    return _PATH_RE.sub("<path>", _URI_RE.sub("<uri>", text))


def _compact_number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value) if isinstance(value, float) else int(value)
    except (TypeError, ValueError):
        return None


def _compact_system0_health(servers, selected) -> dict:
    """Live selected-adapter Health, or an explicit unknown reason.

    This is a bounded read-only RPC (the adapter owns the timeout); a failure is
    reported as unknown/blocked, never upgraded into a readiness guarantee.
    """
    probe = getattr(servers, "_system0_deps", None)
    if not selected:
        return {"reachable": False, "state": "unknown", "healthy": None,
                "robot_ready": None, "busy": None,
                "reason": "no System0 is selected"}
    if not callable(probe):
        return {"reachable": False, "state": "unknown", "healthy": None,
                "robot_ready": None, "busy": None,
                "reason": "System0 health probe is unavailable in this host"}
    try:
        deps = probe(selected)
        health = deps.get("health") if isinstance(deps, dict) else None
        value = health() if callable(health) else None
    except Exception as exc:  # noqa: BLE001 - a failed probe is an unknown fact
        return {"reachable": False, "state": "unknown", "healthy": None,
                "robot_ready": None, "busy": None,
                "reason": f"{type(exc).__name__}: {_compact_error_text(exc, 240)}"}
    if not isinstance(value, dict):
        return {"reachable": False, "state": "unknown", "healthy": None,
                "robot_ready": None, "busy": None,
                "reason": "health probe returned no document"}
    healthy = value.get("healthy")
    robot_ready = value.get("robot_ready")
    busy = value.get("busy")
    state = "unknown"
    if healthy is True and robot_ready is True:
        state = "healthy"
    elif healthy is False or robot_ready is False:
        state = "degraded"
    return {
        "reachable": True,
        "state": state,
        "healthy": None if healthy is None else bool(healthy),
        "robot_ready": None if robot_ready is None else bool(robot_ready),
        "busy": None if busy is None else bool(busy),
        "version": _compact_text(value.get("version"), 120),
        "backend": _compact_text(value.get("backend"), 120),
        "error": _compact_error_text(value.get("error"), 240),
    }


def _compact_rap_health(servers, selected) -> dict:
    """Cheap RAP view: the cached catalog + registry, never a Describe call."""
    reader = getattr(servers, "_rap_snapshot_payload", None)
    try:
        if callable(reader):
            value = reader(summary=True)
        else:
            from domains import rap as rap_domain
            value = rap_domain.rap_snapshot_payload(summary=True)
    except Exception as exc:  # noqa: BLE001 - RAP availability is advisory
        return {"ok": False, "selected": selected or None, "state": "unknown",
                "reason": f"{type(exc).__name__}: {_compact_error_text(exc, 240)}",
                "runtimes": []}
    if not isinstance(value, dict):
        return {"ok": False, "selected": selected or None, "state": "unknown",
                "reason": "RAP snapshot returned no document", "runtimes": []}
    registry = value.get("registry") if isinstance(value.get("registry"), dict) else {}
    raw_runtimes = value.get("runtimes") if isinstance(value.get("runtimes"), list) else []
    runtimes = []
    for item in raw_runtimes[:COMPACT_RAP_RUNTIME_LIMIT]:
        if not isinstance(item, dict):
            continue
        runtimes.append({
            "id": item.get("id"),
            "connected": item.get("connected"),
            "delivered": item.get("delivered"),
            "error": _compact_error_text(item.get("error"), 240),
        })
    selected_runtime = next(
        (item for item in runtimes if selected and item.get("id") == selected), None)
    if selected_runtime is not None:
        state = "connected" if selected_runtime.get("connected") else "disconnected"
    else:
        state = "unknown"
    body = {
        "ok": bool(value.get("ok")),
        "selected": selected or None,
        "state": state,
        "generated_at_unix_ms": _compact_number(value.get("generated_at_unix_ms")),
        "registry": {
            "enabled": bool(registry.get("enabled")),
            "dynamic_tool_limit": _compact_number(registry.get("dynamic_tool_limit")),
        },
        "runtimes": runtimes,
        "runtimes_truncated": len(raw_runtimes) > COMPACT_RAP_RUNTIME_LIMIT,
        "selected_runtime": selected_runtime,
        # Cold cache is catalog evidence, never a machine-connection fact:
        # live machine evidence is system0.health in the same snapshot.
        "catalog_cached": bool(runtimes),
    }
    if selected_runtime is None:
        if runtimes:
            body["reason"] = "selected runtime is not present in the cached RAP catalog"
        else:
            body["reason"] = (
                "RAP catalog is not cached yet; this rap view is cached-catalog "
                "evidence, not the machine connection — live machine evidence "
                "is system0.health in this snapshot")
    return body


def _compact_motion_readiness(snapshot: dict, health: dict, *,
                              discovery_error=None, replay_busy=None,
                              replay_error=None, ownership=None) -> dict:
    """Can new motion start?  Only live adapter facts and current run state count."""
    reasons = []

    def add(code, detail):
        if not any(item["code"] == code for item in reasons):
            reasons.append({"code": code, "detail": detail})

    if health.get("reachable") is not True:
        add("system0_health_unavailable",
            health.get("reason") or "selected System0 health is unavailable")
        return {"state": "unknown", "ready": None, "reasons": reasons}
    if health.get("healthy") is None or health.get("robot_ready") is None:
        add("system0_health_incomplete",
            "adapter health document does not state healthy/robot_ready")
        return {"state": "unknown", "ready": None, "reasons": reasons}
    if health.get("healthy") is not True:
        add("system0_not_healthy",
            health.get("error") or "adapter reports healthy=false")
    if health.get("robot_ready") is not True:
        add("system0_robot_not_ready", "adapter reports robot_ready=false")
    if health.get("busy") is True:
        add("system0_busy", "adapter reports busy=true")
    if discovery_error:
        detail = _compact_error_text(discovery_error, 240)
        add("system0_discovery_unavailable",
            f"System0 discovery failed: {detail}" if detail else
            "System0 discovery is unavailable")
    if replay_busy is True:
        add("trajectory_replay_busy",
            "a previous trajectory replay has not released motion control")
    takeover = snapshot.get("takeover") if isinstance(snapshot.get("takeover"), dict) else None
    if takeover and str(takeover.get("phase") or "idle") != "idle":
        add("takeover_active", f"manual takeover phase={takeover.get('phase')}")
    elif snapshot.get("human_hold"):
        add("human_hold", "human hold is active for the current run")
    elif snapshot.get("paused"):
        add("run_paused", "the current run is paused")
    elif snapshot.get("busy"):
        add("active_run", "a run currently owns the motion slot")
    if snapshot.get("run_slot_busy"):
        add("run_slot_busy", "the run slot is still busy (startup/finalization)")
    zeroing = snapshot.get("zeroing") if isinstance(snapshot.get("zeroing"), dict) else {}
    if zeroing.get("active"):
        add("zeroing_active", "joint zeroing is active")
    teleop = snapshot.get("teleop") if isinstance(snapshot.get("teleop"), dict) else {}
    if teleop.get("active"):
        add("teleop_active", "teleop is active")
    if isinstance(ownership, dict):
        if ownership.get('available') is not True:
            add("control_ownership_unknown", ownership.get('error')
                or 'execution control ownership is unavailable')
            if not reasons:
                return {"state": "unknown", "ready": None, "reasons": reasons,
                        "ownership": ownership}
        if ownership.get('owner') or ownership.get('request_id'):
            add("active_device_action",
                f"execution device action owner={ownership.get('owner')}")
        if ownership.get('reservation'):
            add("control_reserved",
                "execution device reservation remains: "
                f"owner={ownership.get('reservation')}, holder={ownership.get('holder')}")
        if ownership.get('stopping') or ownership.get('transferring'):
            add("control_transition", "execution device control is stopping or transferring")
        if ownership.get('blocked'):
            add("stop_unconfirmed", ownership.get('blocked'))
    if reasons:
        return {"state": "blocked", "ready": False, "reasons": reasons,
                **({"ownership": ownership} if isinstance(ownership, dict) else {})}
    if replay_error:
        detail = _compact_error_text(replay_error, 240) or "no detail"
        add("trajectory_replay_unknown",
            f"trajectory replay state unavailable: {detail}")
        return {"state": "unknown", "ready": None, "reasons": reasons}
    return {"state": "ready", "ready": True, "reasons": [],
            **({"ownership": ownership} if isinstance(ownership, dict) else {})}


def _compact_cameras(system0: dict, frames, include_frames: str) -> dict:
    raw_cameras = system0.get("camera_streams") if isinstance(system0, dict) else []
    raw_cameras = raw_cameras if isinstance(raw_cameras, list) else []
    by_stream = {}
    if isinstance(frames, dict):
        for ref in frames.get("frames") or []:
            if not isinstance(ref, dict):
                continue
            stream_id = ref.get("stream_id")
            if stream_id and stream_id not in by_stream:
                by_stream[stream_id] = ref
    items = []
    seen = set()
    for camera in raw_cameras:
        if not isinstance(camera, dict):
            continue
        stream_id = str(camera.get("stream_id") or camera.get("id") or "")
        if not stream_id or stream_id in seen:
            continue
        seen.add(stream_id)
        item = {
            "id": camera.get("id") or stream_id,
            "stream_id": stream_id,
            "label": _compact_text(camera.get("label"), 120),
            "role": _compact_text(camera.get("role"), 120),
        }
        if include_frames != "none":
            latest = by_stream.get(stream_id)
            item["latest"] = ({
                "frame_id": latest.get("frame_id"),
                "timestamp_unix_ms": _compact_number(latest.get("timestamp_unix_ms")),
                "ref": latest.get("ref"),
            } if latest else None)
            item["frame_available"] = bool(latest)
        items.append(item)
        if len(items) >= COMPACT_CAMERA_LIMIT:
            break
    # Observation-only streams are still useful when System0 advertises none.
    if include_frames != "none":
        for stream_id, latest in by_stream.items():
            if len(items) >= COMPACT_CAMERA_LIMIT:
                break
            if stream_id in seen:
                continue
            seen.add(stream_id)
            items.append({
                "id": stream_id,
                "stream_id": stream_id,
                "label": None,
                "role": None,
                "latest": {
                    "frame_id": latest.get("frame_id"),
                    "timestamp_unix_ms": _compact_number(latest.get("timestamp_unix_ms")),
                    "ref": latest.get("ref"),
                },
                "frame_available": True,
            })
    body = {
        "count": len(items),
        "items": items,
        "truncated": (len(raw_cameras) > COMPACT_CAMERA_LIMIT
                      or len(by_stream) > COMPACT_CAMERA_LIMIT),
    }
    if include_frames == "none":
        body["observation"] = {"included": False, "reason": "include_frames=none"}
    else:
        cache = frames.get("cache") if isinstance(frames, dict) and isinstance(frames.get("cache"), dict) else {}
        body["observation"] = {
            "included": True,
            "observation_id": frames.get("observation_id") if isinstance(frames, dict) else None,
            "captured_at_unix_ms": (_compact_number(frames.get("captured_at_unix_ms"))
                                    if isinstance(frames, dict) else None),
            "stale": cache.get("stale"),
            "age_ms": _compact_number(cache.get("age_ms")),
            "error": _compact_error_text(frames.get("error") if isinstance(frames, dict) else None, 240),
        }
    return body


def _run_id_valid(servers, task_id: str) -> bool:
    check = getattr(servers, "_valid_task_id", None)
    if callable(check):
        try:
            return bool(check(task_id))
        except Exception:  # noqa: BLE001 - invalid identifiers must fail closed
            return False
    return bool(task_id) and task_id == os.path.basename(task_id) and ".." not in task_id


def _run_exists(servers, task_id: str) -> bool:
    checked = False
    for name in ("_run_dir", "_recording_dir"):
        helper = getattr(servers, name, None)
        if not callable(helper):
            continue
        checked = True
        try:
            if os.path.isdir(helper(task_id)):
                return True
        except Exception:  # noqa: BLE001 - a missing path is simply not found
            continue
    helper = getattr(servers, "_run_file", None)
    if callable(helper):
        checked = True
        for name in ("run.json", "plan.json", "runtime.json"):
            try:
                if os.path.isfile(helper(task_id, name)):
                    return True
            except Exception:  # noqa: BLE001
                continue
    # If the host exposes no path helpers we cannot disprove the id; let the
    # individual readers report their own absence.
    return not checked


def _run_meta(servers, task_id: str) -> dict:
    helper = getattr(servers, "_run_file", None)
    if not callable(helper):
        return {}
    try:
        value = json_store.read_dict(helper(task_id, "run.json")) or {}
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001 - metadata is optional in a compact read
        return {}


def _latest_run_id(servers):
    """Newest real run id without reading run.json/manifest metadata."""
    reader = getattr(servers, "_tasks_payload", None)
    if not callable(reader):
        return None
    try:
        payload = _pair(reader("all_ids=1"))[0]
    except Exception:  # noqa: BLE001 - fallback is best-effort
        return None
    if not isinstance(payload, dict):
        return None
    ids = [str(item) for item in (payload.get("ids") or []) if item]
    if not ids:
        for item in payload.get("tasks") or []:
            if isinstance(item, dict) and item.get("task_id"):
                ids.append(str(item["task_id"]))
    for task_id in ids:
        if _run_id_valid(servers, task_id):
            return task_id
    return None


def _compact_plan(servers, task_id: str, note) -> dict:
    reader = getattr(servers, "_plan_get_payload", None)
    if not callable(reader):
        note("plan: reader unavailable")
        return {"available": False, "reason": "plan reader unavailable"}
    try:
        payload, code = _pair(reader(task_id))
    except Exception as exc:  # noqa: BLE001
        note(f"plan: {type(exc).__name__}: {_compact_error_text(exc, 300)}")
        return {"available": False,
                "reason": f"{type(exc).__name__}: {_compact_error_text(exc, 300)}"}
    document = payload.get("plan") if isinstance(payload, dict) else None
    if (not isinstance(payload, dict) or payload.get("ok") is False
            or not isinstance(document, dict)):
        reason = (payload.get("error") if isinstance(payload, dict) else None) or "plan unavailable"
        note(f"plan: {_compact_error_text(reason, 300)}")
        return {"available": False, "reason": _compact_error_text(reason, 300)}
    steps = document.get("steps") if isinstance(document.get("steps"), list) else []
    projected = []
    for step in steps[:COMPACT_PLAN_STEP_LIMIT]:
        if not isinstance(step, dict):
            continue
        projected.append({
            "id": step.get("id"),
            "goal_id": step.get("goal_id"),
            "status": step.get("status"),
            "completion": step.get("completion"),
            "corrections": _compact_number(step.get("corrections")),
            "instruction": _compact_text(step.get("instruction"), 300),
        })
    body = {
        "available": True,
        "task_id": task_id,
        "revision": _compact_number(payload.get("revision", document.get("revision"))),
        "active": payload.get("active", document.get("active")),
        "total": _compact_number(payload.get("total", len(steps))),
        "active_instruction": _compact_text(payload.get("active_instruction"), 400),
        "current_instruction": _compact_text(payload.get("current_instruction"), 400),
        "current_mode": payload.get("current_mode"),
        "correction_episode": (document.get("correction") or {}).get("episode"),
        "steps": projected,
        "steps_truncated": len(steps) > COMPACT_PLAN_STEP_LIMIT,
    }
    if body["steps_truncated"]:
        note(f"plan: showing first {COMPACT_PLAN_STEP_LIMIT} of {len(steps)} steps")
    return body


def _compact_hot(servers, task_id: str, meta: dict, note) -> dict:
    body = {"available": False}
    if meta.get("runtime_revision") is not None:
        body["run_runtime_revision"] = _compact_number(meta.get("runtime_revision"))
    reader = getattr(servers, "_runtime_snapshot_payload", None)
    if not callable(reader):
        body["reason"] = "runtime reader unavailable"
        note("runtime: reader unavailable")
        return body
    try:
        runtime = reader(task_id)
    except Exception as exc:  # noqa: BLE001
        body["reason"] = f"{type(exc).__name__}: {_compact_error_text(exc, 300)}"
        note(f"runtime: {type(exc).__name__}: {_compact_error_text(exc, 300)}")
        return body
    if not isinstance(runtime, dict) or not runtime:
        body["reason"] = "runtime snapshot not recorded"
        note("runtime: snapshot not recorded")
        return body
    keys = (
        "run_id", "revision", "authority", "authority_epoch", "phase",
        "watcher_state", "current_step", "total_steps", "event_seq",
        "pending_confirmation", "pending_correction", "last_source",
        "last_reason", "mistake_confirm_count", "mistake_confirm_required",
        "correction_cycles", "correction_budget", "execution_id",
    )
    snapshot = {key: runtime.get(key) for key in keys if key in runtime}
    for key in ("last_reason",):
        if key in snapshot:
            snapshot[key] = _compact_error_text(snapshot[key], 300)
    body.update({"available": True, "snapshot": snapshot})
    return body


def _compact_watcher(servers, task_id: str, meta: dict, hot: dict,
                     active: bool) -> dict:
    """Compact watcher mode/authority/fence evidence for Agent polling.

    Reads only the existing run metadata + coordinator snapshot.  It never
    returns a credential; the plaintext token exists only in the /run receipt.
    """
    snapshot = hot.get("snapshot") if isinstance(hot.get("snapshot"), dict) else {}
    scheme = str(meta.get("watcher_scheme") or "").strip().lower()
    if not scheme and servers._active.get("task_id") == task_id:
        scheme = str(servers._active.get("watcher_scheme") or "").strip().lower()
    mode = ("agent" if scheme == "agent" else
            "none" if scheme == "none" else
            "human" if scheme == "human" else "platform")
    phase = str(snapshot.get("phase") or "").strip().lower()
    terminal = phase in {"stopped", "terminated"}
    revision = _compact_number(snapshot.get("revision"))
    step = _compact_number(snapshot.get("current_step"))
    state = snapshot.get("watcher_state") or meta.get("watcher_state")
    body = {
        "mode": mode,
        "scheme": scheme or None,
        "type": meta.get("watcher_type") or (
            servers._active.get("watcher_type")
            if servers._active.get("task_id") == task_id else None),
        "active": bool(active),
        "status": state,
        "state": state,
        "phase": phase or None,
        "authority": snapshot.get("authority"),
        "authority_epoch": _compact_number(snapshot.get("authority_epoch")),
        "revision": revision,
        "step": step,
        "total_steps": _compact_number(snapshot.get("total_steps")),
        "event_seq": _compact_number(snapshot.get("event_seq")),
        "judgeable": bool(active and scheme == "agent" and not terminal),
        "credential_required": scheme == "agent",
        "observe": (f'platform(op="run_context", params={{"task_id": '
                    f'"{task_id}"}})'),
        "events": (f'platform(op="read", params={{"sections":"events", '
                   f'"task_id":"{task_id}"}})'),
        "mail": (f'platform(op="read", params={{"sections":"mail", '
                 f'"task_id":"{task_id}","scope":"run"}})'),
    }
    if scheme == "agent":
        body["judge"] = (
            'platform(op="control", params={"domain":"watcher",'
            '"operation":"judge","payload":{"task_id":"' + task_id +
            '","watcher_token":"<agent_watcher.credential>",'
            '"state":"complete|error|mistake|ongoing",'
            '"expected_revision":' + str(revision if revision is not None else "<watcher.revision>") +
            ',"expected_step":' + str(step if step is not None else "<watcher.step>") +
            ',"authority_epoch":' + str(
                _compact_number(snapshot.get("authority_epoch"))
                if snapshot.get("authority_epoch") is not None else "<watcher.authority_epoch>") +
            ',"decision_id":"<unique>"}})')
        body["note"] = ("Agent 判定只接受 /run 回执里一次性返回的 "
                        "agent_watcher.credential；本快照永不回传凭据。"
                        "未提交终局时平台只报告 incomplete/error，不伪造成功。")
    elif scheme == "none":
        body["note"] = ("被动执行：没有判定进程，也不会产生 complete/error verdict；"
                        "结果只反映执行链自身结束状态。")
    else:
        body["note"] = "平台/人工判定方案保持不变；Agent 只读观察，不取得判定权。"
    return body


def _compact_recording(servers, task_id: str, meta: dict, active: bool, note) -> dict:
    body = {"available": False, "status": None, "playable": False, "refs": {}}
    helper = getattr(servers, "_recording_dir", None)
    if not callable(helper):
        body["reason"] = "recording reader unavailable"
        return body
    try:
        manifest_path = os.path.join(helper(task_id), "manifest.json")
        manifest = json_store.read_dict(manifest_path) or {}
        if not isinstance(manifest, dict):
            manifest = {}
    except Exception as exc:  # noqa: BLE001
        body["reason"] = f"{type(exc).__name__}: {_compact_error_text(exc, 300)}"
        note(f"recording: {type(exc).__name__}: {_compact_error_text(exc, 300)}")
        return body
    if not manifest:
        if active and meta.get("recording"):
            body.update({
                "available": False,
                "status": "recording",
                "reason": "recording manifest is not written yet",
            })
        else:
            body["reason"] = "recording manifest not found"
        return body
    videos = manifest.get("videos")
    if isinstance(videos, dict):
        video_rows = sorted(str(key) for key in videos)
    elif isinstance(videos, list):
        video_rows = [str(item) for item in videos]
    else:
        video_rows = []
    errors = manifest.get("errors") if isinstance(manifest.get("errors"), list) else []
    projected_errors = [_compact_error_text(item, 300) for item in
                        errors[:COMPACT_RECORDING_ERROR_LIMIT] if item]
    package_bytes = manifest.get("package_bytes")
    if not isinstance(package_bytes, int) or isinstance(package_bytes, bool) or package_bytes < 0:
        package_bytes = None
    status = manifest.get("status")
    playable = status == "ready"
    body.update({
        "available": True,
        "status": status,
        "playable": playable,
        "duration_s": _compact_number(manifest.get("duration_s")),
        "record_video": bool(manifest.get("record_video")),
        "samples": _compact_number((manifest.get("replay") or {}).get("samples")
                                   if isinstance(manifest.get("replay"), dict) else None),
        "videos": video_rows[:COMPACT_RECORDING_VIDEO_LIMIT],
        "videos_truncated": len(video_rows) > COMPACT_RECORDING_VIDEO_LIMIT,
        "errors": projected_errors,
        "errors_truncated": len(errors) > COMPACT_RECORDING_ERROR_LIMIT,
        "package_bytes": package_bytes,
        "refs": {
            "manifest": f"rec:{task_id}/manifest",
            "download": f"rec:{task_id}/download",
            "manifest_url": f"/recordings/{task_id}/manifest",
            "download_url": f"/recordings/{task_id}/download",
        },
    })
    if not playable:
        body["playable_reason"] = f"manifest status={status or 'unknown'}"
    if projected_errors:
        note(f"recording: {len(errors)} error(s) recorded")
    return body


def _section_snapshot(section, ctx):
    """Small coherent status/readiness snapshot (explicit, never part of `all`)."""
    servers = _srv()
    incomplete = []

    def note(message: str) -> None:
        if len(incomplete) < COMPACT_WARNING_LIMIT:
            incomplete.append(message)
        ctx["warn"](message)

    snapshot = _request_snapshot(ctx)
    task_id = str(snapshot.get("active_task_id") or "")
    takeover = snapshot.get("takeover") if isinstance(snapshot.get("takeover"), dict) else None
    if takeover and str(takeover.get("phase") or "idle") != "idle":
        state = "takeover"
    elif snapshot.get("human_hold"):
        state = "human_hold"
    elif snapshot.get("paused"):
        state = "paused"
    elif snapshot.get("busy"):
        state = "busy"
    else:
        state = "idle"
    status = {
        "state": state,
        "busy": bool(snapshot.get("busy")),
        "paused": bool(snapshot.get("paused")),
        "human_hold": bool(snapshot.get("human_hold")),
        "run_slot_busy": bool(snapshot.get("run_slot_busy")),
        "task_id": task_id or None,
        "instruction": _compact_text(snapshot.get("active_instruction")),
        "task": _compact_text(snapshot.get("active_task")),
        "detail": _compact_text(snapshot.get("active_detail")),
        "takeover": ({
            "active": True,
            "phase": takeover.get("phase"),
            "session_id": takeover.get("session_id"),
            "awaiting_reason": bool(takeover.get("awaiting_reason")),
            "error": _compact_text(takeover.get("error"), 240),
        } if takeover and str(takeover.get("phase") or "idle") != "idle"
            else {"active": False}),
    }

    try:
        system0_raw = servers._system0_snapshot()
    except Exception as exc:  # noqa: BLE001 - one probe must not hide the status
        note(f"system0: {type(exc).__name__}: {_compact_error_text(exc, 300)}")
        system0_raw = {}
    if not isinstance(system0_raw, dict):
        system0_raw = {}
    selected = system0_raw.get("selected")
    execution = system0_raw.get("execution")
    profile = system0_raw.get("selected_profile")
    profile = profile if isinstance(profile, dict) else {}
    connection = profile.get("connection") if isinstance(profile.get("connection"), dict) else {}
    machine = system0_raw.get("machine") if isinstance(system0_raw.get("machine"), dict) else {}
    scene = system0_raw.get("scene_runtime") if isinstance(system0_raw.get("scene_runtime"), dict) else None
    health = _compact_system0_health(servers, selected)
    system0_body = {
        "selected": selected or None,
        "execution": execution or None,
        "execution_scope": system0_raw.get("execution_scope"),
        "execution_motion_addr": system0_raw.get("motion_addr") or None,
        "configured": bool(connection.get("configured")),
        "connected": health.get("reachable") if health.get("reachable") is not None else None,
        "health": health,
        "machine": {
            "ok": machine.get("ok"),
            "id": machine.get("id") or selected or None,
            "label": _compact_text(machine.get("label") or profile.get("label"), 120),
            "error": _compact_text(machine.get("error"), 240),
            "capabilities_count": len(machine.get("capabilities") or [])
            if isinstance(machine.get("capabilities"), list) else None,
        },
        "scene": ({
            "state": scene.get("scene_state"),
            "selected_scene": scene.get("selected_scene") or scene.get("current_scene"),
            "error": _compact_text(scene.get("error"), 240),
        } if scene else None),
    }

    rap = _compact_rap_health(servers, selected)

    frames = None
    # Snapshot always carries refs, never inline pixels: it is the cheap
    # "what is happening" read.  `none` is still honoured and skips capture.
    frame_mode = "none" if ctx["include_frames"] == "none" else "refs"
    if frame_mode != "none":
        try:
            if "current_frames" in ctx:
                frames = ctx["current_frames"]
            else:
                frames, _refs = _frame_refs(frame_mode)
        except Exception as exc:  # noqa: BLE001
            note(f"frames: {type(exc).__name__}: {_compact_error_text(exc, 300)}")
    cameras = _compact_cameras(system0_raw, frames, frame_mode)
    native_media = {'available': False, 'runtime_id': execution or selected or None}
    try:
        execution_connection = (system0_raw.get('execution_profile', {}).get('connection')
                                if isinstance(system0_raw.get('execution_profile'), dict) else {})
        address = str((execution_connection or {}).get('motion_addr')
                    or system0_raw.get('motion_addr') or '').strip()
        if not address:
            raise ValueError('no execution endpoint')
        transport = servers.motion_client.stub_raw(address)
        environment = transport.env_read('Describe', timeout=3)
        if not isinstance(environment, dict):
            raise TypeError('environment description is not a mapping')
        media = environment.get('media_diagnostics')
        native_media = {
            'available': isinstance(media, dict),
            'runtime_id': environment.get('runtime_id') or execution or selected or None,
            'capture': environment.get('capture_diagnostics'),
            'cameras': {camera: {
                'ready': row.get('ready'), 'state': row.get('state'),
                'reason': _compact_text(row.get('reason'), 240),
                'api_ready': row.get('api_ready'), 'api_video_ready': row.get('api_video_ready'),
                'encoder_running': row.get('encoder_running'), 'barrier': row.get('barrier'),
                'generation': row.get('generation'),
                'last_error': _compact_text(row.get('last_error'), 320),
                'last_stop_reason': _compact_text(row.get('last_stop_reason'), 320),
                'last_stop_unix_ns': row.get('last_stop_unix_ns'),
                'stop_count': row.get('stop_count'),
                'encoder_stderr_tail': _compact_text(row.get('encoder_stderr_tail'), 320),
                'last_capture_timestamp_unix_ns': row.get('last_capture_timestamp_unix_ns'),
                'last_publish_unix_ns': row.get('last_publish_unix_ns'),
                'published_count': row.get('published_count'),
                'dropped_count': row.get('dropped_count'),
            } for camera, row in (media or {}).get('cameras', {}).items()
                if isinstance(row, dict)},
        }
        if media is None:
            native_media['reason'] = 'native media diagnostics unavailable'
    except Exception as exc:  # noqa: BLE001 - diagnostics cannot redefine control health
        native_media['error'] = _compact_text(
            f'{type(exc).__name__}: {_compact_error_text(exc, 240)}', 320)
    cameras['native_media'] = native_media
    if cameras.get("observation", {}).get("error"):
        note(f"frames: {cameras['observation']['error']}")
    replay_busy = None
    replay_error = None
    try:
        import trajectory_replay
        replay_busy = bool(trajectory_replay.is_busy())
    except Exception as exc:  # noqa: BLE001 - an unknown replay state is not readiness
        replay_error = f"{type(exc).__name__}: {_compact_error_text(exc, 240)}"
    ownership = {'available': False}
    try:
        service = getattr(servers, '_command_service', None)
        gateway = getattr(service, 'gateway', None)
        address = str(system0_raw.get('motion_addr') or '').strip()
        if gateway is None or not address:
            raise ValueError('execution control gateway or endpoint unavailable')
        ownership = {'available': True, 'address': address,
                     **dict(gateway.snapshot(address))}
    except Exception as exc:  # noqa: BLE001 - never turn unknown ownership into readiness
        ownership['error'] = _compact_text(
            f'{type(exc).__name__}: {_compact_error_text(exc, 240)}', 320)
    motion = _compact_motion_readiness(
        snapshot, health,
        discovery_error=profile.get("discovery_error"),
        replay_busy=replay_busy,
        replay_error=replay_error, ownership=ownership)

    return {
        "status": status,
        "system0": system0_body,
        "rap": rap,
        "cameras": cameras,
        "motion": motion,
        "incomplete": incomplete,
        "bounds": {
            "cameras": COMPACT_CAMERA_LIMIT,
            "rap_runtimes": COMPACT_RAP_RUNTIME_LIMIT,
            "text_chars": COMPACT_TEXT_LIMIT,
            "frames": "refs" if frame_mode != "none" else "omitted",
        },
        "note": ("状态/就绪只由当前快照与适配器 Health 事实推导；锁/写权限和旧帧"
                 "不作为可发车保证。"),
    }, []


def _plan_edit_preconditions(plan_revision, runtime_revision, epoch, step, episode):
    """Write-field names for one specific observed Plan target."""
    return {
        "expected_revision": plan_revision,
        "expected_runtime_revision": runtime_revision,
        "authority_epoch": epoch,
        "step": step,
        "correction_episode": episode,
    }


def _compact_plan_edit_target(plan, runtime, active):
    if (not active or not plan.get("available") or runtime.get("authority") != "ai"
            or runtime.get("phase") in {None, "stopped", "terminated"}):
        return None
    fields = (plan.get("revision"), runtime.get("revision"),
              runtime.get("authority_epoch"), plan.get("active"))
    if not all(type(value) is int for value in fields):
        return None
    return _plan_edit_preconditions(*fields, plan.get("correction_episode"))


def _section_run_context(section, ctx):
    """One small run envelope by id, active run, or newest real run."""
    servers = _srv()
    warnings: list[str] = []

    def note(message: str) -> None:
        if len(warnings) < COMPACT_WARNING_LIMIT:
            warnings.append(message)

    snapshot = _request_snapshot(ctx)
    active_id = str(snapshot.get("active_task_id") or "")
    requested = ctx["task_id"]
    task_id = None
    source = None
    if requested:
        source = "requested"
        if not _run_id_valid(servers, requested):
            note("invalid task_id")
            return {
                "ok": True, "found": False, "source": source,
                "requested_task_id": requested, "task_id": None,
                "reason": "invalid task_id",
                "warnings": warnings,
            }, []
        if not _run_exists(servers, requested):
            note("run not found")
            return {
                "ok": True, "found": False, "source": source,
                "requested_task_id": requested, "task_id": None,
                "reason": "run not found; the requested id was not mixed with "
                          "the active/latest run",
                "warnings": warnings,
            }, []
        task_id = requested
    elif active_id:
        task_id, source = active_id, "active"
    else:
        task_id = _latest_run_id(servers)
        source = "latest" if task_id else None
    if not task_id:
        note("no active or recorded run")
        return {
            "ok": True, "found": False, "source": None,
            "requested_task_id": requested or None, "task_id": None,
            "reason": "no active or recorded run",
            "warnings": warnings,
        }, []

    active = bool(task_id == active_id)
    meta = _run_meta(servers, task_id)
    if not meta:
        note("run.json not recorded; only live/partial context is available")
    plan = _compact_plan(servers, task_id, note)
    hot = _compact_hot(servers, task_id, meta, note)
    recording = _compact_recording(servers, task_id, meta, active, note)
    instruction = _compact_text(
        meta.get("instruction") or meta.get("detail") or meta.get("task"))
    task = _compact_text(meta.get("task"))
    detail = _compact_text(meta.get("detail"))
    runtime_snapshot = hot.get("snapshot") if isinstance(hot.get("snapshot"), dict) else {}
    phase = runtime_snapshot.get("phase")
    ended_at = _compact_number(meta.get("ended_at"))
    loop_rc = _compact_number(meta.get("loop_rc"))
    status = meta.get("status")
    status_derived = False
    if not status:
        # A missing legacy status is not a success claim: only derive a terminal
        # class when both the end time and the loop exit code are recorded.
        if ended_at is not None and loop_rc is not None:
            status = "finished" if loop_rc == 0 else "failed"
            status_derived = True
        elif phase:
            status = phase
        elif active:
            status = "running"
    latest_failure = _compact_error_text(
        meta.get("error") or meta.get("failure") or meta.get("last_error"), 300)
    issues = {
        "verdict": meta.get("verdict"),
        "loop_rc": _compact_number(meta.get("loop_rc")),
        "watcher_rc": _compact_number(meta.get("watcher_rc")),
        "latest_failure": latest_failure,
        # A current phase reason is useful context but is not by itself proof
        # that the run failed; keep it separate from `latest_failure`.
        "latest_reason": _compact_error_text(runtime_snapshot.get("last_reason"), 300),
        "recording_errors": list(recording.get("errors") or []),
    }
    refs = dict(recording.get("refs") or {})
    body = {
        "ok": True,
        "found": True,
        "source": source,
        "requested_task_id": requested or None,
        "task_id": task_id,
        "memory_scope": meta.get("memory_scope") or (task_id if meta else None),
        "long_memory_bridge": meta.get("long_memory_bridge"),
        "active": active,
        "watcher": _compact_watcher(servers, task_id, meta, hot, active),
        "state": {
            "status": status,
            "status_derived": status_derived,
            "phase": phase,
            "instruction": instruction,
            "task": task,
            "detail": detail,
            "started_at": _compact_number(meta.get("started_at")),
            "ended_at": _compact_number(meta.get("ended_at")),
            "run_mode": meta.get("run_mode"),
            "initial_vla_backend": meta.get("vla_backend"),
            "watcher_type": meta.get("watcher_type"),
            "watcher_scheme": meta.get("watcher_scheme"),
            "source": meta.get("source"),
        },
        "result": {
            "status": status,
            "verdict": meta.get("verdict"),
            "loop_rc": loop_rc,
            "watcher_rc": _compact_number(meta.get("watcher_rc")),
            "duration_s": _compact_number(meta.get("duration_s")),
        },
        "plan": plan,
        "plan_edit_target": _compact_plan_edit_target(plan, runtime_snapshot, active),
        "hot": hot,
        "recording": recording,
        "issues": issues,
        "refs": refs,
        "warnings": warnings,
        "incomplete": list(warnings),
        "bounds": {
            "plan_steps": COMPACT_PLAN_STEP_LIMIT,
            "recording_errors": COMPACT_RECORDING_ERROR_LIMIT,
            "recording_videos": COMPACT_RECORDING_VIDEO_LIMIT,
            "warnings": COMPACT_WARNING_LIMIT,
            "text_chars": COMPACT_TEXT_LIMIT,
        },
    }
    return body, []


_SECTION_HANDLERS = {
    "overview": _section_overview,
    "frames": _section_frames,
    "actions": _section_actions,
    "settings": _section_settings,
    "params": _section_params,
    "layout": _section_layout,
    "ui": _section_ui,
    "registries": _section_registries,
    "vla": _section_vla,
    "cards": _section_cards,
    "plan": _section_plan,
    "runtime": _section_runtime,
    "events": _section_events,
    "logs": _section_logs,
    "mail": _section_mail,
    "memory": _section_memory,
    "tasks": _section_tasks,
    "ops": _section_ops,
    "rap": _section_rap,
    "robot": _section_robot,
    "policy": _section_policy,
    "lock": _section_lock,
    # Explicit compact reads, intentionally absent from READ_SECTIONS/all.
    "snapshot": _section_snapshot,
    "run_context": _section_run_context,
}


# ------------------------------------------------------------------- read ---

def _without_frame_pixels(value):
    """去掉帧 base64 后的副本（只用于体积预算判断）。"""
    import copy as _copy

    try:
        clone = _copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 深拷贝失败就退回原值
        return value

    def strip(node):
        if isinstance(node, dict):
            if isinstance(node.get("base64"), str):
                node["base64"] = f"<image {len(node['base64'])} b64 chars>"
            for key, item in node.items():
                if key != "base64":
                    strip(item)
        elif isinstance(node, list):
            for item in node:
                strip(item)

    strip(clone)
    return clone


def _float_or_zero(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(120.0, number))


def _rough_size(value) -> int:
    import json

    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def _budget_registry_summary(value):
    """Use the existing system0 summary and bounded list projections."""
    if not isinstance(value, dict):
        return value, False
    before = _rough_size(value)
    compact = dict(value)
    system0 = compact.get("system0")
    if isinstance(system0, dict):
        compact["system0"] = _system0_summary(system0)
    # detail=full includes the whole param registry in this section; the same
    # data has its own section ("params"), so a budget pass must not duplicate it.
    compact.pop("params", None)
    def rows(items, keys, limit):
        if not isinstance(items, list):
            return items
        compacted = []
        for item in items[:limit]:
            if isinstance(item, dict):
                compacted.append({key: item[key] for key in keys if key in item})
            else:
                compacted.append(item)
        return compacted

    backends = compact.get("action_backends")
    if isinstance(backends, dict) and isinstance(backends.get("options"), list):
        backends = dict(backends)
        backends["options"] = rows(
            backends["options"], ("id", "label", "name", "transport", "profile"), 8)
        backends["note"] = '完整列表用 sections="registries", detail="full"'
        compact["action_backends"] = backends
    elif isinstance(backends, list):
        compact["action_backends"] = rows(
            backends, ("id", "label", "name", "transport", "profile"), 8)
    schemes = compact.get("watcher_schemes")
    if isinstance(schemes, list):
        compact["watcher_schemes"] = rows(
            schemes, ("id", "label", "name", "summary", "supported_states"), 8)
    return compact, _rough_size(compact) < before


def _budget_section_stub(name, value, budget):
    """Explicit structure-only fallback for a section that still exceeds budget."""
    body = {
        "ok": value.get("ok", True) if isinstance(value, dict) else True,
        "section": name,
        "truncated": True,
        "budget_bytes": budget,
        "note": (f"section {name} 超过 budget_bytes={budget}，只回结构摘要；"
                 "请用 sections/keys/limit/offset 分段读取，或提高 budget_bytes"),
    }
    if isinstance(value, dict):
        rows = {}
        for key, item in value.items():
            if isinstance(item, (list, dict, tuple)):
                rows[key] = len(item)
            elif isinstance(item, (str, int, float, bool)) or item is None:
                if len(str(item)) <= 200:
                    body[key] = item
        body["top_level"] = list(value)[:40]
        body["counts"] = rows
    elif isinstance(value, list):
        body["count"] = len(value)
    return body


def _budget_metadata_floor(out: dict, attempted: set[str], budget: int) -> int:
    """Size if every remaining large section were replaced by its stub.

    Used to stop a bounded compaction pass once even the metadata floor cannot
    satisfy the requested budget; at that point further stubbing only destroys
    usable sections without meeting the caller's limit.
    """
    probe = {}
    for name, value in out.items():
        if name in attempted or _rough_size(value) <= 256:
            probe[name] = value
        else:
            probe[name] = _budget_section_stub(name, value, budget)
    return _rough_size(probe)


def _compact_section_for_budget(name, value):
    """Apply existing pagination/summary projections where one exists."""
    changed = False
    if name == "registries":
        value, changed = _budget_registry_summary(value)
    if isinstance(value, dict) and name == "tasks":
        page = value.get("tasks")
        if isinstance(page, dict) and isinstance(page.get("tasks"), list):
            if len(page["tasks"]) > 10:
                page["tasks"] = page["tasks"][:10]
                if isinstance(value.get("page"), dict):
                    value["page"]["limit"] = min(int(value["page"].get("limit") or 10), 10)
                changed = True
    if isinstance(value, dict) and name == "events":
        events = value.get("events")
        if isinstance(events, dict) and isinstance(events.get("events"), list):
            if len(events["events"]) > 100:
                events["events"] = events["events"][-100:]
                changed = True
    if isinstance(value, dict) and name == "actions":
        rows = value.get("rows")
        if isinstance(rows, list) and len(rows) > 20:
            value["rows"] = rows[:20]
            changed = True
    if isinstance(value, dict) and name == "cards":
        items = value.get("items")
        if isinstance(items, list) and len(items) > 10:
            value["items"] = items[:10]
            changed = True
    if name == "mail":
        trimmed = _trim_mail(value, 10)
        if _rough_size(trimmed) < _rough_size(value):
            value, changed = trimmed, True
    if isinstance(value, dict) and name == "ops":
        slim = _slim_ops(value)
        if _rough_size(slim) < _rough_size(value):
            value, changed = slim, True
    if isinstance(value, dict) and name == "logs":
        def clip(node):
            if isinstance(node, dict):
                return {key: clip(item) for key, item in node.items()}
            if isinstance(node, list):
                return [clip(item) for item in node]
            if isinstance(node, str) and len(node) > 4000:
                return node[-4000:]
            return node
        clipped = clip(value)
        if _rough_size(clipped) < _rough_size(value):
            value, changed = clipped, True
    return value, changed


def platform_read_payload(params, *, query: dict | None = None) -> tuple[dict, int]:
    """``GET /agent-surface`` —— one call, every human-visible read surface."""
    body = dict(params or {})
    for key, value in dict(query or {}).items():
        body.setdefault(key, value)
    include_frames = str(body.get("include_frames") or "refs").strip().lower()
    if include_frames not in set(FRAME_MODES):
        raise _SurfaceError("include_frames 必须是 " + " / ".join(FRAME_MODES))
    warnings: list[str] = []
    refs: list[dict] = []

    def warn(message: str) -> None:
        warnings.append(message)

    ctx = {
        "raw": body,
        "task_id": str(body.get("task_id") or "").strip(),
        "detail": _detail(body.get("detail")),
        "include_frames": include_frames,
        "since": str(body.get("since") or "").strip(),
        # mail 订阅长轮询：wait_s 过去只写在文档里、没进 ctx，于是
        # `platform_read(sections="mail", since=..., wait_s=25)` 实际立刻返回
        # （waited_ms≈1），Agent 只能忙轮询。2026-10-26 现场评估修复。
        "wait_s": _float_or_zero(body.get("wait_s")),
        "limit": _int(body.get("limit"), 50, low=1, high=1000),
        "offset": _int(body.get("offset"), 0, low=0, high=10_000_000),
        "keys": _as_list(body.get("keys")),
        "warn": warn,
    }
    sections = _select_sections(body.get("sections"))
    failed_sections = []
    out: dict[str, Any] = {}
    revisions: dict[str, Any] = {}
    for name in sections:
        try:
            value, section_refs = _SECTION_HANDLERS[name](name, ctx)
            out[name] = value
            if isinstance(value, dict) and value.get("ok") is False:
                failed_sections.append(name)
            refs.extend(section_refs)
            if name == "settings":
                revisions["settings"] = _revision()
        except _SurfaceError:
            raise
        except Exception as exc:  # noqa: BLE001 - one section must not kill the read
            warn(f"{name}: {type(exc).__name__}: {exc}")
            failed_sections.append(name)
            out[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 体积策略：超预算就明确降级（图片→refs、注册表→摘要、历史/事件→更少行），
    # 并把每一次降级写进 warnings —— Agent 必须能分辨「数据就是这样」和
    # 「数据被裁剪了」。绝不静默截断。
    budget = _int(body.get("budget_bytes"), 0, low=0, high=64 * 1024 * 1024)
    truncated = False
    if budget:
        # inline 图片按帧体积单独计，不算进「配置 JSON」预算——否则
        # budget_bytes 与 include_frames="inline" 一起用时会被误判超预算并
        # 静默降级成 refs（现场评估里白花了调用）。
        initial_size = (_rough_size(_without_frame_pixels(out))
                        if include_frames == "inline" else _rough_size(out))
        size = initial_size
        compacted: list[str] = []
        if size > budget:
            if include_frames == "inline":
                for value in out.values():
                    frames = value.get("frames") if isinstance(value, dict) else None
                    if isinstance(frames, dict) and frames.get("images"):
                        value["frames"] = {**frames, "images": None}
                        compacted.append("frames→refs")
            # 先用既有的 summary/分页投影压一轮（registries 的 system0 全量
            # machines/options 是最大单块；tasks/mail/actions 都有既有上限）。
            for name in list(out):
                value, changed = _compact_section_for_budget(name, out[name])
                if changed:
                    out[name] = value
                    compacted.append(name)
            # 仍然超预算时，对明确支持分页的分区再收紧一档。
            for name, value in out.items():
                if not isinstance(value, dict):
                    continue
                if name == "tasks":
                    page = value.get("tasks")
                    rows = page.get("tasks") if isinstance(page, dict) else None
                    if isinstance(rows, list) and len(rows) > 3:
                        page["tasks"] = rows[:3]
                        compacted.append("tasks→3")
                elif name == "events":
                    events = value.get("events")
                    rows = events.get("events") if isinstance(events, dict) else None
                    if isinstance(rows, list) and len(rows) > 20:
                        events["events"] = rows[-20:]
                        compacted.append("events→20")
                elif name == "actions":
                    rows = value.get("rows")
                    if isinstance(rows, list) and len(rows) > 5:
                        value["rows"] = rows[:5]
                        compacted.append("actions→5")
                elif name == "cards":
                    rows = value.get("items")
                    if isinstance(rows, list) and len(rows) > 3:
                        value["items"] = rows[:3]
                        compacted.append("cards→3")
            # 最后兜底：仅对仍超预算的超大分区回结构摘要（顶层键/计数）。
            # 每个分区最多尝试一次，且只在确实变小时替换；如果连「所有剩余
            # 大分区都变成摘要」的元数据下限仍超预算，就停止继续破坏分区，
            # 保留其余可用内容并如实 warning。这样循环有明确上界，不会被
            # 「stub 的 stub」固定点卡住。
            attempted: set[str] = set()
            stubbed = 0
            for _ in range(len(out)):
                size = _rough_size(out)
                if size <= budget:
                    break
                candidates = [(_rough_size(value), name) for name, value in out.items()
                              if name not in attempted and _rough_size(value) > 256]
                if not candidates:
                    break
                if stubbed:
                    floor = _budget_metadata_floor(out, attempted, budget)
                    if floor > budget:
                        break
                _, name = max(candidates)
                attempted.add(name)
                original = out[name]
                replacement = _budget_section_stub(name, original, budget)
                if _rough_size(replacement) >= _rough_size(original):
                    continue
                out[name] = replacement
                stubbed += 1
                compacted.append(f"{name}(stub)")
            size = _rough_size(out)
            if compacted:
                warn(f"响应体积 {initial_size} 字节超过 budget_bytes={budget}："
                     f"已压缩 {', '.join(dict.fromkeys(compacted))}；"
                     f"压缩后 sections {size} 字节")
            if size > budget:
                floor = _budget_metadata_floor(out, attempted, budget)
                if floor > budget:
                    warn(f"压缩后仍 {size} 字节超过 budget_bytes={budget}；"
                         f"即使只保留分区结构/计数也约需 {floor} 字节（metadata 下限），"
                         "无法满足该预算；已保留其余可用分区，"
                         "请提高 budget_bytes 或用更窄的 sections/keys/limit/offset 分段读取")
                else:
                    warn(f"压缩后仍 {size} 字节超过 budget_bytes={budget}；"
                         "请用更窄的 sections 或 keys/limit/offset 分段读取")
            truncated = True

    # The settings revision is the compare-and-swap token for every write.
    # Expose it even when the caller read only overview/frames so a subsequent
    # platform_write(expected_revision=...) always has a real baseline.
    revisions.setdefault("settings", _revision())
    return {
        "ok": True,
        "as_of_unix_ms": _now_ms(),
        "sections": out,
        **({"partial": True, "failed_sections": failed_sections} if failed_sections else {}),
        "revisions": revisions,
        "warnings": warnings,
        "refs": refs,
        "truncated": truncated,
        "hint": (
            "写配置用 platform_write(changes=[...])；跑动作用 motion_run；"
            "RAP 原子能力用 rap/rap_* 工具；取图用 attachment(ref=...)。"
        ),
    }, 200


# ------------------------------------------------------------------ write ---

def _settings_snapshot() -> dict:
    return _srv()._settings_snapshot()


def _revision() -> int:
    """Persisted settings revision (compare-and-swap token for writes)."""
    from data_sources.settings_store import settings_revision

    return settings_revision()


def _revision_number(value, *, field: str = "expected_revision") -> int:
    """Parse one CAS token without silently truncating a fractional value."""
    if isinstance(value, bool):
        raise _SurfaceError(f"{field} 必须是整数", code="invalid_revision")
    from decimal import Decimal, InvalidOperation

    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise _SurfaceError(f"{field} 必须是整数", code="invalid_revision") from None
    if not number.is_finite() or number != number.to_integral_value():
        raise _SurfaceError(f"{field} 必须是整数", code="invalid_revision")
    number = int(number)
    if number < 0:
        raise _SurfaceError(f"{field} 不能为负数", code="invalid_revision")
    return number


#: Write-path prefix -> control-plane domain.  ``ui.*``/``watcher.*`` persist
#: through the settings store, while cards can install watcher/VLA/system0
#: dependencies and therefore require the full configuration lease.
_WRITE_DOMAINS = {
    "settings.": ("settings",),
    "watcher.": ("settings",),
    "ui.": ("settings",),
    "vla.": ("vla",),
    "system0.": ("system0",),
    "xr.": ("xr",),
    "cards.": tuple(control_plane.ALL_CONFIG_DOMAINS),
    "runtime.": ("run",),
    "plan.": ("run",),
    "rap.": ("rap",),
    "mail.": ("run",),
    "memory.": ("run",),
    "grounding.": ("run",),
}


def _write_domains(changes: list[dict]) -> tuple[str, ...]:
    """Domains whose lease/guard must cover this whole write transaction."""
    requested: set[str] = set()
    for change in changes:
        path = str(change.get("path") or "")
        for prefix, domains in _WRITE_DOMAINS.items():
            if path.startswith(prefix):
                requested.update(domains)
                break
    return tuple(domain for domain in control_plane.CONFIG_DOMAINS
                 if domain in requested)


def _set_dotted(document: dict, dotted: str, value) -> None:
    """Assign a dotted path inside ``document`` (nested dicts are created)."""
    parts = [part for part in str(dotted).split(".") if part]
    if not parts:
        raise _SurfaceError("path 为空")
    node = document
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _settings_patch(changes: list[dict]) -> dict:
    """Fold ``settings.*`` changes into one nested patch for ``_post_settings``."""
    patch: dict[str, Any] = {}
    for change in changes:
        key = change["path"][len("settings."):]
        if not key:
            raise _SurfaceError("settings 变更需要具体键：settings.<key>")
        merge = change.get("merge")
        if isinstance(merge, dict):
            current = _settings_snapshot().get(key)
            base = copy.deepcopy(current) if isinstance(current, dict) else {}
            base.update(merge)
            patch[key] = base
        else:
            _set_dotted(patch, key, change.get("value"))
    return patch


def _settings_changed_rows(patch: dict, *, before: dict, after: dict) -> list[dict]:
    from data_sources.settings_store import SETTINGS_SECRET_KEYS
    rows = []
    for key in patch:
        if key in {"reset", "clear_secrets", "expected_revision"}:
            continue
        if key in SETTINGS_SECRET_KEYS:
            after_value = {"set": bool(after.get(key + "_set")),
                           "tail": after.get(key + "_tail")}
            before_value = after_value if bool(before.get(key)) else None
        else:
            before_value, after_value = before.get(key), after.get(key)
        rows.append({"path": "settings." + key, "before": before_value,
                     "after": after_value, "applies": "now"})
    return rows


def _apply_settings(patch: dict, *, expected_revision: int | None = None) -> tuple[dict, list[dict]]:
    before = _settings_snapshot()
    request = dict(patch)
    if expected_revision is not None:
        # Forward the token into settings_store._post_settings, where the
        # compare and the write both happen under SETTINGS_LOCK.  The
        # agent-surface pre-check alone is only advisory across RPC hops.
        request["expected_revision"] = int(expected_revision)
    payload, code = _pair(_srv()._post_settings(request))
    if code >= 400 or not isinstance(payload, dict) or payload.get("ok") is False:
        raise _SurfaceError(
            (payload or {}).get("error") or "settings 写入失败",
            status=code if code >= 400 else 400,
            code=("revision_conflict" if code == 409
                  else (payload or {}).get("code") or "settings_write_failed"),
            details=payload,
        )
    after = payload.get("settings") or _settings_snapshot()
    return payload, _settings_changed_rows(patch, before=before, after=after)


def _write_settings(change, *, expected_revision: int | None = None):
    patch = _settings_patch([change])
    from data_sources.settings_store import _sanitize_settings
    try:
        _sanitize_settings(dict(patch))
    except (ValueError, TypeError) as exc:
        raise _SurfaceError(str(exc), code="invalid_settings") from None
    payload, rows = _apply_settings(patch, expected_revision=expected_revision)
    return payload, rows, []


def _write_ui(change):
    path = change["path"]
    servers = _srv()
    if path.startswith("ui.prefs."):
        key = path[len("ui.prefs."):]
        before = (servers._ui_prefs_snapshot() or {}).get("prefs") or {}
        payload, code = _pair(servers._post_ui_prefs({"prefs": {key: change.get("value")}}))
        if code >= 400:
            raise _SurfaceError((payload or {}).get("error") or "ui-prefs 写入失败",
                                status=code, details=payload)
        after = (payload or {}).get("prefs") or {}
        return payload, [{"path": path, "before": before.get(key),
                          "after": after.get(key), "applies": "now"}], []
    if path in {"ui.draft", "ui.plan_draft"}:
        before = servers._plan_draft_snapshot()
        payload, code = _pair(servers._post_plan_draft(dict(change.get("value") or {})))
        if code >= 400:
            raise _SurfaceError((payload or {}).get("error") or "草稿写入失败",
                                status=code, details=payload)
        return payload, [{"path": "ui.draft", "before": before,
                          "after": (payload or {}).get("draft"), "applies": "now"}], []
    raise _SurfaceError(f"不支持的 ui path：{path}（ui.prefs.<key> / ui.draft）")


def _register_vla(entry):
    """Reuse a registered connection, or detect and save it in one write."""
    from hashlib import sha256
    from urllib.parse import urlsplit
    from data_sources.vla_registry import probe_vla_request, VLA_KNOWN_TRANSPORTS

    servers = _srv()
    uri = str(entry.get("uri") or "").strip()
    endpoint = urlsplit(uri)
    if (endpoint.scheme not in {"ws", "wss"} or not endpoint.hostname
            or endpoint.username is not None or endpoint.password is not None):
        raise ValueError("uri 必须是 ws:// 或 wss:// 的模型地址；凭据使用 api_key")
    transport = str(entry.get("transport") or "auto").strip()
    if transport not in ("auto", *VLA_KNOWN_TRANSPORTS):
        raise ValueError("未知 VLA transport；省略 transport 可自动探测")
    entry_id = str(entry.get("id") or "").strip().lower()
    registry = servers._vla_backends()
    options = registry.get("options") or []
    matches = [row for row in options if row.get("uri") == uri
               and (transport == "auto" or row.get("transport") == transport)]
    if entry_id:
        existing = (registry.get("by_id") or {}).get(entry_id)
        if existing:
            if existing.get("uri") != uri or (transport != "auto" and existing.get("transport") != transport):
                raise _SurfaceError("模型 ID 已用于不同连接；请另选 ID", code="vla_id_conflict", status=409)
            return existing, True
    elif len(matches) == 1:
        return matches[0], True
    elif len(matches) > 1:
        choices = ", ".join(row["id"] for row in matches[:8])
        raise _SurfaceError(f"该地址有多个模型配置；请指定 transport 或模型 ID（{choices}）",
                            code="vla_ambiguous", status=409)
    if transport == "auto":
        probe = probe_vla_request({**entry, "uri": uri, "transport": "auto",
                                   "timeout_s": entry.get("timeout_s") or 12.0},
                                  probe=servers._probe_vla_endpoint)
        if not probe.get("ok") or probe.get("transport") not in VLA_KNOWN_TRANSPORTS:
            raise _SurfaceError(_compact_error_text(probe.get("error"), 600)
                                or "未识别模型协议；请指定 transport",
                                code="vla_probe_failed", status=422)
        transport = probe["transport"]
    if not entry_id:
        digest = sha256(f"{transport} {uri}".encode()).hexdigest()[:12]
        entry_id = f"vla-{digest}"
        if entry_id in (registry.get("by_id") or {}):
            raise _SurfaceError("默认模型 ID 已存在；请指定另一个 ID", code="vla_id_conflict", status=409)
    label = entry.get("label") or endpoint.netloc
    saved = servers._upsert_vla_backend({
        **{key: value for key, value in entry.items() if key != "timeout_s"},
        "uri": uri, "id": entry_id, "label": label, "transport": transport,
    })
    return saved, False


def _write_vla(change):
    path = change["path"]
    servers = _srv()
    if path in {"vla.register", "vla.upsert", "vla.save", "vla.set"}:
        entry = change.get("value") or change.get("merge")
        if not isinstance(entry, dict):
            raise _SurfaceError(f"{path} 需要 value={{uri,...}}")
        saved, reused = (_register_vla(entry) if path == "vla.register"
                         else (servers._upsert_vla_backend(entry), False))
        fields = ("id", "label", "transport", "api_key_set")
        result = {key: saved[key] for key in fields if key in saved}
        changed = [] if reused else [{"path": path, "before": None, "after": saved["id"], "applies": "registry"}]
        return {"ok": True, "backend": result, "reused": reused}, changed, []
    if path in {"vla.delete", "vla.remove"}:
        entry_id = change.get("value") or (change.get("merge") or {}).get("id")
        outcome = servers._delete_vla_backend(entry_id, str(servers._active.get("vla_backend") or ""))
        after = servers._control_vla_payload()
        return ({"ok": True, **outcome, "vla": after},
                [{"path": path, "before": entry_id, "after": after.get("default"),
                  "applies": "next_cycle", "not_rollbackable": True}], [])
    if path in {"vla.probe", "vla.test"}:
        body = change.get("value") or change.get("merge") or {}
        from data_sources.vla_registry import probe_vla_request

        probe = probe_vla_request(body, probe=servers._probe_vla_endpoint)
        return probe, [], []
    raise _SurfaceError(f"不支持的 vla path：{path}（register/upsert/delete/probe）")


def _vla_write_receipt(payload):
    """Return the useful probe facts without echoing endpoint credentials."""
    keys = ("ok", "backend", "reused", "transport", "model", "action_horizon", "rtc_supported")
    receipt = {key: payload[key] for key in keys if key in payload}
    error = payload.get("error")
    if error:
        receipt["error"] = _compact_error_text(error, 600)
    return receipt


def _write_watcher(change, *, expected_revision: int | None = None):
    path = change["path"]
    if path in {"watcher.select", "watcher.scheme"}:
        value = change.get("value")
        patch = {}
        if isinstance(value, dict):
            patch.update({key: value[key] for key in ("watcher_scheme", "watcher_type")
                          if key in value})
        else:
            patch["watcher_scheme"] = value
        payload, rows = _apply_settings(
            patch,
            expected_revision=expected_revision)
        return payload, rows, []
    raise _SurfaceError(
        f"不支持的 watcher path：{path}；判定方案是只读注册表，切换请写 settings.watcher_scheme")


def _write_system0(change):
    path = change["path"]
    servers = _srv()
    before = servers._system0_snapshot()
    value = change.get("value")
    if path in {"system0.select", "system0.activate"}:
        body = value if isinstance(value, dict) else {"system0": value}
        payload, code = _pair(servers._system0_activate_payload(
            body.get("system0") or body.get("id"),
            body.get("gripper_reverse"), body.get("scene")))
    elif path == "system0.gripper_reverse":
        payload, code = _pair(servers._system0_save_payload(None, bool(value)))
    elif path == "system0.reset":
        body = value if isinstance(value, dict) else {}
        payload, code = _pair(servers._system0_reset_payload(
            body.get("system0"), body.get("scene")))
    else:
        raise _SurfaceError(
            f"不支持的 system0 path：{path}（select/activate/gripper_reverse/reset）")
    if isinstance(payload, dict) and payload.get("ok") is False:
        raise _SurfaceError(payload.get("error") or "system0 写入失败", status=code, details=payload)
    after = servers._system0_snapshot()
    return payload, [{"path": path, "before": before.get("selected"),
                      "after": after.get("selected"), "applies": "now",
                      "not_rollbackable": True}], []


def _write_xr(change):
    path = change["path"]
    servers = _srv()
    if path in {"xr.set", "xr.save"}:
        before = servers._xr_harness_public(servers._xr_harness_load())
        payload, code = _pair(servers._post_xr_harness(dict(change.get("value") or {})))
        if code >= 400:
            raise _SurfaceError((payload or {}).get("error") or "xr 写入失败",
                                status=code, details=payload)
        after = servers._xr_harness_public(servers._xr_harness_load())
        return payload, [{"path": path, "before": before, "after": after,
                          "applies": "now"}], []
    if path in {"xr.probe", "xr.test"}:
        return _pair(servers._xr_harness_probe())[0], [], []
    raise _SurfaceError(f"不支持的 xr path：{path}（set/probe）")


def _write_cards(change):
    import data_sources.task_cards as task_cards

    path = change["path"]
    if path in {"cards.save", "cards.import", "cards.upsert"}:
        card = change.get("value") or change.get("card")
        if not isinstance(card, dict):
            raise _SurfaceError("cards.save 需要 value={card_id,...} 或 card={...}")
        sanitized = task_cards.sanitize_card(card, allow_missing_id=True)
        existing = task_cards.load_card(sanitized["card_id"])
        runtime = _srv()._install_card_dependencies(sanitized)
        saved = task_cards.save_card(sanitized, runtime=runtime)
        return ({"ok": True, "card": saved, "created": existing is None},
                [{"path": f"cards.{sanitized['card_id']}",
                  "before": None if existing is None else "existed", "after": "saved",
                  "applies": "now", "not_rollbackable": True}], [])
    if path == "cards.delete":
        card_id = change.get("value") or change.get("card_id")
        deleted = task_cards.delete_card(card_id)
        if not deleted:
            raise _SurfaceError(f"card not found: {card_id}", status=404, code="not_found")
        return ({"ok": True, "deleted": card_id},
                [{"path": f"cards.{card_id}", "before": "existed", "after": None,
                  "applies": "now", "not_rollbackable": True}], [])
    if path == "cards.validate":
        return ({"ok": True, "card": task_cards.sanitize_card(change.get("value") or {},
                                                             allow_missing_id=True)}, [], [])
    raise _SurfaceError(f"不支持的 cards path：{path}（save/import/delete/validate）")


def _write_runtime(change):
    servers = _srv()
    task_id = str(change.get("task_id") or servers._snapshot().get("active_task_id") or "")
    if not task_id:
        raise _SurfaceError("runtime 写入需要 task_id（当前没有活动任务）")
    if change["path"] not in {"runtime.override", "runtime.overrides", "runtime.edit"}:
        raise _SurfaceError(f"不支持的 runtime path：{change['path']}")
    patch = dict(change.get("value") or change.get("merge") or {})
    body = {"task_id": task_id, "patch": patch}
    if change.get("expected_revision") is not None:
        body["expected_revision"] = change.get("expected_revision")
    payload, code = _pair(servers._runtime_edit_payload(body, task_id))
    if isinstance(payload, dict) and payload.get("ok") is False:
        raise _SurfaceError(payload.get("error") or "runtime 写入失败", status=code, details=payload)
    applies = "next_judge" if "watcher" in patch else "next_cycle"
    return payload, [{"path": "runtime.override", "before": None, "after": payload,
                      "applies": applies}], []


def _write_plan(change):
    servers = _srv()
    path = change["path"]
    value = change.get("value")
    task_id = str(change.get("task_id") or servers._snapshot().get("active_task_id") or "")
    if not task_id:
        raise _SurfaceError("plan 写入需要 task_id（当前没有活动任务）")
    before = _pair(servers._plan_get_payload(task_id))[0]
    if isinstance(value, dict):
        instruction = str(value.get("instruction") or "")
        instructions = value.get("instructions")
    else:
        instruction = str(value or "")
        instructions = None
    operations = {"plan.append": "append", "plan.replace": "replace",
                  "plan.edit": "replace", "plan.replace_pending": "replace_pending"}
    if path not in operations:
        raise _SurfaceError(f"不支持的 plan path：{path}（append/replace/replace_pending）")
    body = {"task_id": task_id, "operation": operations[path]}
    if instruction:
        body["instruction"] = instruction
    if instructions is not None:
        body["instructions"] = instructions
    # AI edits retain the same revision, step and authority checks as PATCH /plan.
    for key in ("expected_revision", "source", "expected_runtime_revision",
                "authority_epoch", "step", "correction_episode"):
        if key in change:
            body[key] = change[key]
    payload, code = _pair(servers._plan_edit_payload(body, task_id))
    if isinstance(payload, dict) and payload.get("ok") is False:
        raise _SurfaceError(payload.get("error") or "plan 写入失败", status=code,
                            code=payload.get("code") or "invalid_request", details=payload)
    return payload, [{"path": path, "before": before, "after": payload, "applies": "now"}], []


def _plan_write_conflict(path, exc):
    """Keep the downstream 409 target through the agent-surface wrapper."""
    if exc.status != 409 or not path.startswith("plan.") or not isinstance(exc.details, dict):
        return {}
    detail = exc.details
    result = {
        "next": "Read platform.run_context for this task. Re-evaluate the active goal and use the fresh plan_edit_target; never replay the stale write.",
    }
    target = detail.get("target")
    if isinstance(target, dict):
        result["target"] = {key: target.get(key) for key in
                            ("task_id", "goal_id", "instruction", "authority", "phase")}
        result["target"].update(_plan_edit_preconditions(
            target.get("plan_revision"), target.get("runtime_revision"),
            target.get("authority_epoch"), target.get("step_id"),
            target.get("correction_episode")))
    for key in ("task_id", "active_task_id", "expected_revision", "current_revision"):
        if key in detail:
            result[key] = detail[key]
    return result


def _write_mail(change):
    """Register / remove a push subscriber (webhook) for platform mails."""
    import mail_subscribers as subscribers

    path = change["path"]
    value = change.get("value") if isinstance(change.get("value"), dict) else {}
    try:
        if path == "mail.subscribe":
            entry = subscribers.add_subscriber(
                url=str(value.get("url") or ""),
                name=str(value.get("name") or ""),
                events=value.get("events") if isinstance(value.get("events"), list) else None,
                secret=str(value.get("secret") or ""),
                enabled=value.get("enabled", True) is not False,
            )
            return ({"ok": True, "subscriber": entry,
                     "subscribers": subscribers.list_subscribers()},
                    [{"path": path, "before": None, "after": entry["id"],
                      "applies": "now", "not_rollbackable": True}], [])
        if path == "mail.unsubscribe":
            raw = change.get("value")
            target = str(value.get("id") or value.get("url")
                         or (raw if isinstance(raw, str) else "") or "")
            removed = subscribers.remove_subscriber(target)
            if not removed:
                raise _SurfaceError(f"subscriber not found: {target}", status=404,
                                    code="not_found")
            return ({"ok": True, "removed": target,
                     "subscribers": subscribers.list_subscribers()},
                    [{"path": path, "before": target, "after": None,
                      "applies": "now", "not_rollbackable": True}], [])
        if path == "mail.subscriber_enable":
            target = str(value.get("id") or value.get("url") or "")
            enabled = value.get("enabled", True) is not False
            if not subscribers.set_enabled(target, enabled):
                raise _SurfaceError(f"subscriber not found: {target}", status=404,
                                    code="not_found")
            return ({"ok": True, "id": target, "enabled": enabled,
                     "subscribers": subscribers.list_subscribers()},
                    [{"path": path, "before": not enabled, "after": enabled,
                      "applies": "now"}], [])
    except ValueError as exc:
        raise _SurfaceError(str(exc), code="invalid_subscriber") from None
    raise _SurfaceError(f"不支持的 mail path：{path}（subscribe/unsubscribe/subscriber_enable）")


def _write_memory(change):
    """写长期记忆副本（大脑权威通道：POST /mail event=long_memory_update 的等价入口）。

    旧 ``xr.memory.write`` 下线后改走这里，语义完全一致（seq 续递增、updated_by=brain、
    只有 scope + text 是必需的）。注意：本入口是**小脑侧副本**的写通道，用于 Agent
    直接维护记忆；大脑自身仍可继续用邮件通道。
    """
    path = change["path"]
    if path not in {"memory.long", "memory.long.write"}:
        raise _SurfaceError(f"不支持的 memory path：{path}（只有 memory.long）")
    value = change.get("value") if isinstance(change.get("value"), dict) else {}
    scope = str(value.get("scope") or value.get("memory_scope") or "").strip()
    text = value.get("text")
    if not scope:
        raise _SurfaceError("memory.long 需要 value.scope")
    if not isinstance(text, str) or not text.strip():
        raise _SurfaceError("memory.long 需要非空 value.text")
    if len(text.strip()) > 16384:
        raise _SurfaceError("memory.long 的 text 不能超过 16384 字符")
    servers = _srv()
    if not servers._valid_memory_scope(scope):
        raise _SurfaceError("scope 不合法（字母数字开头 + . _ -，长度 ≤64）")
    before = servers._memory_long_snapshot(scope)
    meta = servers._memory_long_write(scope, text.strip())
    return ({"ok": True, "scope": scope, "seq": meta.get("seq"),
             "updated_by": meta.get("updated_by"),
             "updated_at": meta.get("updated_at")},
            [{"path": change["path"], "before": {"seq": before.get("seq")},
              "after": {"seq": meta.get("seq")}, "applies": "now"}], [])


def _write_rap(change):
    from domains import rap as rap_domain

    path = change["path"]
    body = dict(change.get("value") or change.get("merge") or {})
    mapping = {"rap.register": "register", "rap.unregister": "unregister",
               "rap.dynamic_tools": "dynamic_tools", "rap.set": "register"}
    if path in mapping:
        payload, code = _pair(rap_domain.control_rap_operation(mapping[path], body))
        if code >= 400:
            raise _SurfaceError(payload.get("error") or "rap 写入失败", status=code, details=payload)
        return payload, [{"path": path, "before": None, "after": payload.get("registry"),
                          "applies": "now"}], []
    if path == "rap.refresh":
        payload, code = _pair(rap_domain.rap_refresh_registry(body))
        return payload, [], []
    raise _SurfaceError(f"不支持的 rap path：{path}（register/unregister/dynamic_tools/refresh）")


def _write_grounding(change):
    servers = _srv()
    path = change["path"]
    if path == "grounding.save":
        value = change.get("value") or {}
        payload, code = _pair(servers._save_grounding_payload(
            str(value.get("grounding_id") or ""), dict(value.get("grounding") or {})))
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise _SurfaceError(payload.get("error") or "grounding 写入失败",
                                status=code, details=payload)
        return payload, [{"path": path, "before": None, "after": payload,
                          "applies": "now"}], []
    raise _SurfaceError(f"不支持的 grounding path：{path}（save）")


_WRITE_PREFIXES = (
    ("settings.", "settings"),
    ("ui.", "ui"),
    ("vla.", "vla"),
    ("watcher.", "watcher"),
    ("system0.", "system0"),
    ("xr.", "xr"),
    ("cards.", "cards"),
    ("runtime.", "runtime"),
    ("plan.", "plan"),
    ("rap.", "rap"),
    ("mail.", "mail"),
    ("memory.", "memory"),
    ("grounding.", "grounding"),
)


def canonical_write_path(value) -> str:
    """The one path normalization shared by preflight, dispatch and the profile guard.

    Dispatch historically trimmed surrounding whitespace.  Keep that exact rule
    here so authority checks can never see a different spelling than the writer.
    """
    return str(value or "").strip()


def _dispatch_write(change: dict, *, expected_revision: int | None = None
                    ) -> tuple[dict, list[dict], list[str]]:
    """Execute one change, returning (payload, changed rows, rollback hints)."""
    path = canonical_write_path(change.get("path"))
    if not path:
        raise _SurfaceError("change 需要 path")
    domain = next((name for prefix, name in _WRITE_PREFIXES if path.startswith(prefix)), None)
    if domain is None:
        raise _SurfaceError(
            f"不支持的 path：{path}（可用前缀："
            + "、".join(prefix.rstrip(".") for prefix, _ in _WRITE_PREFIXES) + "）")
    handler = globals()[f"_write_{domain}"]
    if domain in {"settings", "watcher"}:
        return handler(change, expected_revision=expected_revision)
    return handler(change)


def _preflight(change: dict) -> None:
    """Shape-level validation before anything is written."""
    path = canonical_write_path(change.get("path"))
    if not any(path.startswith(prefix) for prefix, _ in _WRITE_PREFIXES):
        raise _SurfaceError(
            f"不支持的 path：{path}（可用前缀："
            + "、".join(prefix.rstrip(".") for prefix, _ in _WRITE_PREFIXES) + "）")
    if path.startswith("settings."):
        patch = _settings_patch([change])
        from data_sources.settings_store import _sanitize_settings
        try:
            _sanitize_settings(dict(patch))
        except (ValueError, TypeError) as exc:
            raise _SurfaceError(str(exc), code="invalid_settings") from None


def _rollback(committed: list[dict], *, baseline_revision: int | None = None) -> dict:
    """Undo parameter-level writes in reverse order; never claims false success.

    When every change was rolled back the settings store is byte-for-byte at
    its pre-transaction value, so the in-memory CAS token is restored as well.
    Otherwise a failed write would leave an "unrelated" revision bump behind,
    making a caller's freshly-read expected_revision stale for no state change.
    """
    residual = []
    for item in reversed(committed):
        if item.get("not_rollbackable"):
            residual.append({"path": item["path"], "reason": "not_rollbackable"})
            continue
        settings_rows = [row for row in item["changed"] if row["path"].startswith("settings.")]
        if not settings_rows:
            residual.append({"path": item["path"], "reason": "no_parameter_snapshot"})
            continue
        patch: dict[str, Any] = {}
        redacted_credentials = {}
        for row in settings_rows:
            key = row["path"][len("settings."):]
            before = row.get("before")
            if isinstance(before, dict) and "set" in before and "tail" in before:
                # Omit unchanged credentials; never write a mask as a real secret.
                redacted_credentials[key] = before
                continue
            _set_dotted(patch, key, before)
        patch.update({key: None for key in redacted_credentials})
        try:
            payload, code = _pair(_srv()._post_settings(patch))
            if code >= 400 or (isinstance(payload, dict) and payload.get("ok") is False):
                residual.append({"path": item["path"], "reason": (payload or {}).get("error")})
        except Exception as exc:  # noqa: BLE001
            residual.append({"path": item["path"], "reason": f"{type(exc).__name__}: {exc}"})
    for row in residual:
        reason = row.get("reason")
        if isinstance(reason, dict) and isinstance(reason.get("settings"), dict):
            reason["settings"] = {key: value for key, value in reason["settings"].items()
                                  if not key.endswith("_api_key")}
    if committed and not residual and baseline_revision is not None:
        try:
            import data_sources.settings_store as settings_store

            with settings_store.SETTINGS_LOCK:
                settings_store._settings_revision = int(baseline_revision)
        except Exception:  # noqa: BLE001 - restoration must not mask the real error
            pass
    return {"ok": not residual, "residual": residual}


def platform_write_payload(params, *, actor: str = "", owner: str = "",
                           lock_token: str = "") -> tuple[dict, int]:
    """``POST /agent-surface/write`` —— many changes, one lease, one audit row."""
    body = dict(params or {})
    changes = body.get("changes")
    if isinstance(changes, dict):
        changes = [changes]
    if not isinstance(changes, list) or not changes:
        raise _SurfaceError("changes 必须是非空数组：[{path, value|merge}, ...]")
    expected_revision = body.get("expected_revision")
    if expected_revision is not None:
        expected_revision = _revision_number(expected_revision)
    prepared = []
    for index, change in enumerate(changes):
        if not isinstance(change, dict) or not str(change.get("path") or "").strip():
            raise _SurfaceError("每个 change 需要 path")
        item = dict(change)
        if item.get("expected_revision") is not None:
            item["expected_revision"] = _revision_number(
                item.get("expected_revision"),
                field=f"changes[{index}].expected_revision",
            )
            if not str(item.get("path") or "").startswith(
                    ("settings.", "watcher.", "plan.", "runtime.")):
                raise _SurfaceError(
                    f"changes[{index}] {item['path']} 不支持 per-change "
                    "expected_revision（settings/watcher 使用设置修订，"
                    "plan/runtime 使用各自原生修订）；请改用顶层 "
                    "expected_revision 或移除该字段",
                    code="unsupported_expected_revision",
                )
        if item.get("task_id") is None and body.get("task_id"):
            item["task_id"] = body.get("task_id")
        prepared.append(item)

    # 形状预校验：先把拼错的 path / 非法值挡在写之前，避免「写了两项、第三项
    # 拼错」的半成品。真正落盘仍走各域原生校验。
    validated = []
    for index, change in enumerate(prepared):
        try:
            _preflight(change)
            validated.append({"index": index, "path": change["path"], "ok": True})
        except _SurfaceError as exc:
            validated.append({"index": index, "path": change.get("path"), "ok": False,
                              "error": str(exc), "code": exc.code})
            return {
                "ok": False, "code": exc.code, "error": str(exc),
                "validated": validated, "committed": [], "rolled_back": False,
            }, exc.status
    if body.get("validate_only"):
        return {"ok": True, "validated": validated, "committed": [],
                "note": "validate_only=true：没有任何写入落盘"}, 200

    # One transaction, one lease, one domain guard.  The guard provides three
    # independent protections that the old token shortcut skipped:
    #   * unconditional actor policy (agent_mutations_locked) enforcement;
    #   * validation of a caller-supplied token against the live owner/domains;
    #   * serialization of the CAS check and the entire multi-change dispatch,
    #     so two same-token writes cannot both observe the same revision.
    required_domains = _write_domains(prepared) or tuple(control_plane.CONFIG_DOMAINS)
    write_actor = str(actor or "agent").strip()
    lease_owner = str(owner or body.get("owner") or f"agent-surface-{int(time.time() * 1000)}")
    lease_token = str(lock_token or "")
    token_owner = str(owner or body.get("owner") or "").strip() or None
    acquired_here = False
    if not lease_token:
        lock_view = control_plane.acquire_lock(
            lease_owner, tuple(control_plane.CONFIG_DOMAINS),
            ttl_s=30.0 + 10.0 * len(prepared), actor=write_actor)
        lease_token = lock_view.get("token") or ""
        acquired_here = True
    committed: list[dict] = []
    warnings: list[str] = []
    try:
        with control_plane.request_guard(
            required_domains,
            owner=(lease_owner if acquired_here else token_owner),
            token=lease_token,
            actor=write_actor,
            require_lease=True,
        ):
            # CAS is checked inside the domain guard, immediately before the
            # first mutation.  Settings/watcher writes then forward the token
            # to settings_store._post_settings, where compare+write are atomic
            # under SETTINGS_LOCK; later settings changes use the revision
            # returned by the preceding store write.
            current_revision = _revision()
            settings_cursor = current_revision
            revision_conflicts: list[dict] = []
            if expected_revision is not None and expected_revision != current_revision:
                revision_conflicts.append({
                    "path": "*", "expected_revision": expected_revision,
                    "revision": current_revision,
                })
            for index, change in enumerate(prepared):
                requested = change.get("expected_revision")
                if requested is None or not str(change.get("path") or "").startswith(
                        ("settings.", "watcher.")):
                    continue
                if requested != current_revision:
                    revision_conflicts.append({
                        "path": change.get("path"), "index": index,
                        "expected_revision": requested, "revision": current_revision,
                    })
            if revision_conflicts:
                first = revision_conflicts[0]
                expected_text = first.get("expected_revision")
                return {
                    "ok": False,
                    "code": "revision_conflict",
                    "error": (f"revision 冲突：expected_revision={expected_text}，"
                              f"当前为 {current_revision}"),
                    "expected_revision": expected_text,
                    "revision": current_revision,
                    "conflicts": revision_conflicts,
                    "validated": validated,
                    "committed": [],
                    "rolled_back": False,
                    "rollback": {"ok": True, "residual": []},
                    "warnings": warnings,
                }, 409
            # Endpoint/model are a coupled pair. Evaluate every settings key in
            # one CAS-protected patch before changing the remaining domains.
            setting_indexes = [index for index, change in enumerate(prepared)
                               if str(change.get("path") or "").startswith("settings.")]
            other_changes = [(index, change) for index, change in enumerate(prepared)
                             if not str(change.get("path") or "").startswith("settings.")]
            if setting_indexes:
                first_index = setting_indexes[0]
                patch = _settings_patch([prepared[index] for index in setting_indexes])
                try:
                    payload, rows = _apply_settings(patch, expected_revision=settings_cursor)
                except _SurfaceError as exc:
                    return {"ok": False, "code": exc.code,
                            "error": f"changes[{first_index}] settings: {exc}",
                            "failed_index": first_index, "committed": [],
                            "rolled_back": True, "rollback": {"ok": True, "residual": []},
                            "validated": validated, "warnings": warnings}, exc.status
                revision = payload.get("revision") if isinstance(payload, dict) else None
                settings_cursor = int(revision) if revision is not None else _revision()
                committed.append({"index": first_index, "path": "settings",
                                  "changed": rows, "not_rollbackable": False,
                                  "result_ok": payload.get("ok", True) is not False})
            for index, change in other_changes:
                path = str(change.get("path") or "")
                settings_write = path.startswith(("settings.", "watcher."))
                try:
                    payload, rows, _hints = _dispatch_write(
                        change,
                        expected_revision=(settings_cursor if settings_write else None),
                    )
                except _SurfaceError as exc:
                    rollback = _rollback(committed, baseline_revision=current_revision)
                    return {
                        "ok": False,
                        "code": exc.code,
                        "error": f"changes[{index}] {change['path']}: {exc}",
                        **_plan_write_conflict(path, exc),
                        "failed_index": index,
                        "committed": committed,
                        "rolled_back": rollback["ok"],
                        "rollback": rollback,
                        "validated": validated,
                        "warnings": warnings,
                    }, exc.status
                except (ValueError, TypeError) as exc:
                    rollback = _rollback(committed, baseline_revision=current_revision)
                    return {
                        "ok": False, "code": "invalid_request",
                        "error": f"changes[{index}] {change['path']}: {exc}",
                        "failed_index": index, "committed": committed,
                        "rolled_back": rollback["ok"], "rollback": rollback,
                        "validated": validated, "warnings": warnings,
                    }, 400
                if settings_write:
                    revision = payload.get("revision") if isinstance(payload, dict) else None
                    settings_cursor = int(revision) if revision is not None else _revision()
                committed.append({
                    "index": index,
                    "path": change["path"],
                    "changed": rows,
                    "not_rollbackable": any(row.get("not_rollbackable") for row in rows),
                    "result_ok": not (isinstance(payload, dict) and payload.get("ok") is False),
                    **({"result": _vla_write_receipt(payload)} if path.startswith("vla.") else {}),
                })
            changed_rows = [row for item in committed for row in item["changed"]]
            # Agent 操作公告（2026-10-27）：页面轮询 /agent-announcements 弹右上角
            # 吐司——否则 MCP 改了配置，页面上的开关还是旧值，操作员根本不知道
            # 「刚才有人（不是人）动过」。只公告**真的落盘了**的行。
            announcements = agent_announce.announce(
                [{"path": row.get("path"), "before": row.get("before"),
                  "after": row.get("after"), "applies": row.get("applies")}
                 for row in changed_rows],
                actor=write_actor, source="mcp", tool="platform_write",
                task_id=body.get("task_id"))
            return {
                "ok": True,
                "changed": changed_rows,
                "committed": committed,
                "revision": _revision(),
                "warnings": warnings,
                "lease": {"owner": lease_owner, "auto": acquired_here,
                          "released": acquired_here},
                "announced": len(announcements),
                "announcement_cursor": announcements[-1]["seq"] if announcements else None,
            }, 200
    finally:
        if acquired_here and lease_token:
            try:
                control_plane.release_lock(lease_token)
            except Exception:  # noqa: BLE001 - release must never mask the result
                pass


# client.runtime 以历史下划线名再导出（server 面调用点零改动）。
_platform_read_payload = platform_read_payload
_platform_write_payload = platform_write_payload
