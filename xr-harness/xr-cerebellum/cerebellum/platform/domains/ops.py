#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运维与人工处置域（ops / human）——把「网页上能点、但 MCP 够不到」的操作接到统一控制面。

为什么要有这一域：2026-10 的 MCP 面盘点发现，上传/收尾队列、遥操测试、手眼
标定、录像补编、系统监视、环境路径、人工判定与纠偏、关节归零、关机等十余组
操作只存在于各自的 legacy 路由里，统一控制面（/control-plane）没有对应域，
MCP 因此完全不可达。Agent 只能看着页面上有按钮而无法代为操作。

设计纪律（与 platform.domains.control_plane 同款）：

* 本模块只做分派与归一，每个操作都直接调用既有的 server._*_payload；不复制
  业务规则、不新增事实来源，因此 WebUI 与 Agent 永远看到同一份行为。
* 模块层不 import server（会成环），一律经 _srv() 延迟取——补丁语义保住
  （测试 mock.patch.object(server, "_upload_queue_drain_payload") 继续生效）。
* legacy payload 有两种返回约定：(payload, code) 与 (code, payload)。
  _normalize 把两者统一成 (payload, code)，调用方不需要知道是哪一种。
* 危险操作（关机、关节归零、遥操启停）仍走 request_guard 与 actor 策略；这里
  只是把它们接到控制面，不放宽任何安全约束。

依赖纪律：仅 stdlib + 同级 control_plane。
"""
from __future__ import annotations

import os
from urllib.parse import urlencode

import control_plane

__all__ = [
    "OPS_READ_OPERATIONS",
    "OPS_WRITE_OPERATIONS",
    "HUMAN_OPERATIONS",
    "OPS_OPERATIONS",
    "HUMAN_DOMAIN_OPERATIONS",
    "is_ops_domain",
    "is_human_domain",
    "control_ops_operation",
    "control_human_operation",
]

# Operation names live in the protocol module so HTTP, CLI, MCP and the docs all
# read one list; this module only owns dispatch. Read-only operations never take
# a lease or the actor policy and never touch motion.
from control_plane import (
    HUMAN_OPERATIONS,
    OPS_OPERATIONS,
    OPS_READ_OPERATIONS,
    OPS_WRITE_OPERATIONS,
)

HUMAN_DOMAIN_OPERATIONS = tuple(sorted(set(HUMAN_OPERATIONS)))

_DOMAIN_ALIASES = {
    "ops": "ops",
    "op": "ops",
    "运维": "ops",
    "human": "human",
    "judge": "human",
    "human-judge": "human",
    "human_judge": "human",
    "人工": "human",
}


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules["server"]


def _normalize(value):
    """Coerce a legacy payload result into (payload, status_code).

    The platform payload helpers are split between (payload, code) (teleop,
    hand-eye, human judge) and (code, payload) (upload queue, finalize queue,
    video encode). Accepting either keeps this module from re-implementing
    thirteen call sites individual conventions.
    """
    if isinstance(value, tuple) and len(value) == 2:
        first, second = value
        if isinstance(first, int) and not isinstance(first, bool):
            return second, first
        return first, second if isinstance(second, int) else 200
    return value, 200


def _text(value, *, name, limit=500):
    text = str(value or "").strip()
    if len(text) > limit:
        raise control_plane.ControlPlaneError(
            name + " 不能超过 %d 字" % limit, code="invalid_request")
    return text


def is_ops_domain(domain) -> bool:
    return _DOMAIN_ALIASES.get(str(domain or "").strip().lower()) == "ops"


def is_human_domain(domain) -> bool:
    return _DOMAIN_ALIASES.get(str(domain or "").strip().lower()) == "human"


def _series_query(payload):
    """Build the /system/monitor/series query string from a JSON payload."""
    params = {}
    for key in ("minutes", "max_points"):
        if payload.get(key) is not None:
            params[key] = payload[key]
    return urlencode(params)


def control_ops_operation(domain, operation, payload, *, owner="", token="",
                          actor="", confirm=False):
    """Dispatch one domain=ops operation; returns (payload, code)."""
    op = str(operation or "get").strip().lower().replace("-", "_")
    body = dict(payload or {}) if isinstance(payload, dict) else {}
    server = _srv()

    if op in {"", "get", "status"}:
        op = "health"

    # ---- reads --------------------------------------------------------
    if op == "health":
        return server._authoritative_snapshot(), 200
    if op == "monitor_now":
        return server._sysmon_now_payload(), 200
    if op == "monitor_series":
        return server._sysmon_series_payload(_series_query(body)), 200
    if op == "monitor_rpc":
        return server._sysmon_rpc_payload(), 200
    if op == "upload_queue":
        return _normalize(server._upload_queue_status_payload())
    if op == "finalize_queue":
        return _normalize(server._finalize_queue_status_payload())
    if op == "recordings":
        return _recordings_list(body)
    if op == "env_paths":
        return _env_paths(), 200
    if op == "mail_subscribers":
        import mail_subscribers as subscribers

        return {"ok": True, **subscribers.relay_status()}, 200
    if op == "mail_relay":
        import mail_subscribers as subscribers

        return {"ok": True, **{key: value
                               for key, value in subscribers.relay_status().items()
                               if key != "subscribers"}}, 200

    if op in {"mail_subscribe", "mail_unsubscribe", "mail_subscriber_enable"}:
        import mail_subscribers as subscribers

        target = str(body.get("id") or body.get("url") or "").strip()
        try:
            if op == "mail_subscribe":
                entry = subscribers.add_subscriber(
                    url=str(body.get("url") or ""),
                    name=str(body.get("name") or ""),
                    events=body.get("events") if isinstance(body.get("events"), list) else None,
                    secret=str(body.get("secret") or ""),
                    enabled=body.get("enabled", True) is not False)
                return {"ok": True, "subscriber": entry,
                        "subscribers": subscribers.list_subscribers()}, 200
            if op == "mail_unsubscribe":
                if not target:
                    raise control_plane.ControlPlaneError(
                        "mail_unsubscribe 需要 id 或 url", code="invalid_request")
                removed = subscribers.remove_subscriber(target)
                return {"ok": removed, "removed": target,
                        "subscribers": subscribers.list_subscribers()}, (200 if removed else 404)
            enabled = body.get("enabled", True) is not False
            changed = subscribers.set_enabled(target, enabled) if target else False
            if not changed:
                return {"ok": False, "error": "subscriber not found", "id": target}, 404
            return {"ok": True, "id": target, "enabled": enabled,
                    "subscribers": subscribers.list_subscribers()}, 200
        except ValueError as exc:
            raise control_plane.ControlPlaneError(str(exc), code="invalid_subscriber") from None

    # ---- remaining operator actions (legacy-route only until 2026-10) ----
    if op in {"master_follow"}:
        if confirm is not True:
            return {
                "ok": False, "code": "confirmation_required",
                "error": "master_follow 会让主臂实时跟随从臂（软件镜像）；请显式传 confirm=true",
            }, 400
        with server._control_guarded(("run",), owner=owner, token=token, actor=actor):
            return _normalize(server._master_follow_payload(
                bool(body.get("enabled", True))))
    if op in {"home_judge_calibrate"}:
        with server._control_guarded(("settings",), owner=owner, token=token, actor=actor):
            return _normalize(server._home_judge_calibrate_payload(
                clear=bool(body.get("clear"))))
    if op in {"grounding", "grounding_get"}:
        payload, code = _normalize(server._grounding_payload(
            _text(body.get("task_id"), name="task_id", limit=128)))
        return payload, code
    if op in {"grounding_capture", "groundings_capture"}:
        with server._control_guarded(("run",), owner=owner, token=token, actor=actor):
            return _normalize(server._capture_grounding_payload())
    if op in {"grounding_save"}:
        grounding_id = _text(body.get("grounding_id"), name="grounding_id", limit=128)
        if not grounding_id:
            raise control_plane.ControlPlaneError(
                "grounding_save 需要 grounding_id", code="invalid_request")
        with server._control_guarded(("run",), owner=owner, token=token, actor=actor):
            return _normalize(server._save_grounding_payload(
                grounding_id, dict(body.get("grounding") or {})))
    if op in {"group_close"}:
        group_id = _text(body.get("group_id"), name="group_id", limit=128)
        if not group_id:
            raise control_plane.ControlPlaneError(
                "group_close 需要 group_id", code="invalid_request")
        entry, code = server._group_close(group_id)
        if entry is None:
            return {"ok": False, "error": "长程任务不存在", "group_id": group_id}, code
        return {"ok": True, "group": entry}, code
    if op in {"replay_axis"}:
        return _normalize(server._takeover_replay_axis_payload(body.get("axis")))

    # Task-history GC lives on the cards/run boundary in the legacy router, but
    # it is an operator cleanup action, so it belongs to ops here.
    if op == "tasks_delete":
        ids = body.get("task_ids")
        if not isinstance(ids, list) or not ids:
            raise control_plane.ControlPlaneError(
                "tasks_delete 需要 task_ids 数组", code="invalid_request")
        if confirm is not True:
            return {
                "ok": False, "code": "confirmation_required",
                "error": "tasks_delete 会永久删除任务历史与录像包；请显式传 confirm=true",
            }, 400
        with server._control_guarded(("run",), owner=owner, token=token, actor=actor):
            return _normalize(server._delete_tasks_payload([str(i) for i in ids]))

    # ---- writes: each bound to the payload the WebUI button calls -----
    if op == "upload_drain":
        return _normalize(server._upload_queue_drain_payload(body or None))
    if op == "upload_pause":
        return _normalize(server._upload_queue_pause_payload())
    if op == "upload_resume":
        return _normalize(server._upload_queue_resume_payload())
    if op == "upload_cancel":
        return _normalize(server._upload_queue_cancel_payload(body or None))
    if op == "upload_hold":
        return _normalize(server._upload_queue_hold_payload(body or None))
    if op == "upload_discard":
        return _normalize(server._upload_queue_discard_payload(body or None))
    if op == "finalize_drain":
        return _normalize(server._finalize_queue_drain_payload(body or None))
    if op == "finalize_pause":
        if "task_ids" in body:
            return _normalize(server._finalize_queue_pause_payload(body))
        return _normalize(server._finalize_queue_pause_payload())
    if op == "finalize_resume":
        return _normalize(server._finalize_queue_resume_payload())
    if op == "finalize_requeue":
        return _normalize(server._finalize_queue_requeue_payload(body or None))
    if op == "recordings_encode":
        task_id = _text(body.get("task_id"), name="task_id", limit=128)
        if not task_id:
            raise control_plane.ControlPlaneError(
                "recordings_encode 需要 task_id", code="invalid_request")
        return _normalize(server._video_encode_payload(
            task_id, body.get("options") or {}))

    if op == "teleop_status":
        return _normalize(server._teleop_test_status())
    if op == "hand_eye_start":
        return _normalize(server._hand_eye_start(body))
    if op == "hand_eye_status":
        return _normalize(server._hand_eye_status())
    if op == "hand_eye_cancel":
        return _normalize(server._hand_eye_cancel(body))

    # ---- motion-affecting: reuse the run-domain gate -------------------
    if op in {"teleop_start", "teleop_stop", "joint_zero", "shutdown", "gripper_zero"}:
        return _guarded_ops(op, body, owner=owner, token=token, actor=actor,
                            confirm=confirm)

    raise control_plane.ControlPlaneError(
        "ops 域不支持 operation=" + str(operation), code="unsupported_operation")


def _guarded_ops(op, body, *, owner, token, actor, confirm):
    """Run one motion-affecting ops operation inside the run-domain gate."""
    server = _srv()
    if op == "shutdown" and confirm is not True:
        return {
            "ok": False, "code": "confirmation_required",
            "error": "shutdown 会软停并退出服务；请显式传 confirm=true",
        }, 400
    if (op == "joint_zero"
            and str(body.get("operation") or "start").lower() == "start"
            and confirm is not True):
        return {
            "ok": False, "code": "confirmation_required",
            "error": "关节归零会驱动双臂回零位；请显式传 confirm=true",
        }, 400
    if op == "gripper_zero" and confirm is not True:
        return {
            "ok": False, "code": "confirmation_required",
            "error": ("抓夹零点校准会让双侧夹爪压上硬止点（爪内不得有物体）；"
                      "请显式传 confirm=true"),
        }, 400
    with server._control_guarded(("run",), owner=owner, token=token, actor=actor):
        if op == "teleop_start":
            return _normalize(server._teleop_test_start(body))
        if op == "teleop_stop":
            return _normalize(server._teleop_test_stop(body))
        if op == "joint_zero":
            return _normalize(server._joint_zero_payload(
                str(body.get("operation") or "start")))
        if op == "shutdown":
            return _normalize(server._shutdown_payload(
                _text(body.get("reason"), name="reason")))
        if op == "gripper_zero":
            # 与 POST /gripper-zero/calibrate 同一实现（厂商例程 ~20-30s 同步等）。
            # payload.system0 指定在哪台 RAP 机上校准（省略 = 当前选中的执行端）。
            target = str(body.get("system0") or "").strip() or None
            return _normalize(server._gripper_zero_calibrate_payload(target))
    raise control_plane.ControlPlaneError(
        "ops 域不支持 operation=" + str(op), code="unsupported_operation")


def _recordings_list(body):
    """Summarize recording packages without an unbounded directory walk."""
    server = _srv()
    limit = body.get("limit", 50)
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 50
    payload, code = _normalize(server._tasks_payload())
    items = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return payload, code
    rows = []
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        rows.append({
            "task_id": item.get("task_id"),
            "recording": item.get("recording"),
            "package_bytes": item.get("package_bytes"),
            "video": item.get("video"),
            "upload": item.get("upload") or item.get("upload_state"),
        })
    return {"ok": True, "count": len(rows), "recordings": rows,
            "total": len(items), "limit": limit}, 200


def _env_paths():
    """Expose *names* of operator-relevant switches, never secret values."""
    server = _srv()
    roots = {}
    for name in ("CEREBELLUM_DATA_ROOT", "CEREBELLUM_RUNS_ROOT",
                 "CEREBELLUM_RECORDINGS_ROOT", "CEREBELLUM_SYSTEM0_REGISTRY",
                 "CEREBELLUM_CONTROL_POLICY_PATH", "VLA_BACKENDS_PATH"):
        roots[name] = "set" if os.environ.get(name) else "unset"
    return {
        "ok": True,
        "data_root": getattr(server, "DATA_ROOT", None) or _data_root(),
        "env": roots,
        # Names only: an Agent needs to know which switch to ask an operator
        # about, not the secret behind it.
        "tunables": sorted(
            name for name in os.environ
            if name.startswith("CEREBELLUM_") or name.startswith("VLA_")
        ),
    }


def _data_root():
    try:
        import data_sources.data_root as _module
        return _module.data_root()
    except Exception:  # noqa: BLE001 - diagnostics must never fail the domain
        return None


def control_human_operation(domain, operation, payload, *, actor="", confirm=False):
    """Dispatch one domain=human operation; returns (payload, code)."""
    op = str(operation or "").strip().lower().replace("-", "_")
    body = dict(payload or {}) if isinstance(payload, dict) else {}
    server = _srv()

    if op in {"verdict", "judge"}:
        value = _text(body.get("verdict"), name="verdict", limit=32)
        if not value:
            raise control_plane.ControlPlaneError(
                "verdict 需要 complete/mistake/error 之一", code="invalid_request")
        return _normalize(server._verdict_payload(
            value, str(body.get("note") or ""),
            step=body.get("step"),
            want_correction_episode=body.get("correction_episode"),
            source=str(body.get("source") or "operator")))
    if op in {"assist", "human_assist"}:
        return _normalize(server._human_assist_payload(
            body.get("action"), body.get("note"),
            finalize_reason=bool(body.get("finalize_reason")),
            target_correction_episode=body.get("correction_episode"),
            step=body.get("step")))
    if op == "correction":
        return _normalize(server._correction_payload(
            body.get("action"), body.get("instruction"),
            str(body.get("note") or "")))
    if op == "hold":
        return _normalize(server._hold_payload(body.get("action")))
    if op == "takeover_hold":
        return _normalize(server._takeover_hold_payload())
    if op == "takeover_reason":
        # Audio is a multipart upload on the legacy route; the control plane is
        # JSON-only, so accept an already-transcribed reason string and keep
        # the audio path on the WebUI.
        return _normalize(server._takeover_reason_record(
            str(body.get("task_id") or server._active.get("task_id") or ""),
            {"reason": str(body.get("reason") or ""), "source": "mcp",
             "kind": str(body.get("kind") or "verdict")}))
    if op in {"dialog", "human_dialog"}:
        return _normalize(server._human_dialog_payload(
            body.get("open"), body.get("kind"), body.get("task_id")))

    raise control_plane.ControlPlaneError(
        "human 域不支持 operation=" + str(operation), code="unsupported_operation")
