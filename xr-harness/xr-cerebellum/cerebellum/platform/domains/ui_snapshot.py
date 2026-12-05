#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`GET /ui-snapshot`：一次调用把「人此刻在页面上看到的全部状态」交给 Agent。

为什么需要它：平台的可读面被拆成十几个端点（/state、/ui-config、/config、
/plan、/runtime、/obs、/system0、队列、监视），Agent 想回答「现在能不能发车、
这一步是谁在推、页面上有没有红色告警」要连打十几轮。这里只是**汇总**，不新增
任何事实来源：每个字段都来自既有端点/域的同一个函数，因此不会与 WebUI 漂移。

体积策略与 `motion_run` 的 action 结果一致：默认 `frames=refs`（只给帧引用 + 时间戳），
`inline` 才带 base64；`budget_ms>0` 时超预算自动降为 refs 并写 warning。
"""
from __future__ import annotations

import time
from urllib.parse import parse_qs

import control_plane

__all__ = ['_ui_snapshot_payload']

INLINE_BUDGET_BYTES = 3 * 1024 * 1024
_FRAME_MODES = ("refs", "inline", "none", "metadata")


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _frames_payload(mode, warnings):
    if mode == "none":
        return None
    payload = _srv()._obs_payload(include_images=(mode == "inline"))
    images = payload.get("images") or []
    total = sum(int((image or {}).get("byte_length") or 0) for image in images)
    if mode == "inline" and total > INLINE_BUDGET_BYTES:
        warnings.append(
            f"帧 inline 体积 {total} 字节超过 {INLINE_BUDGET_BYTES} 上限，已降级为 refs")
        payload = _srv()._obs_payload(include_images=False)
    return payload


def _ui_snapshot_payload(query=""):
    """Aggregate every read surface the WebUI shows, in one response."""
    params = parse_qs(query or "", keep_blank_values=False)

    def first(name, default=""):
        return str((params.get(name) or [default])[0] or default)

    mode = first("frames", "refs").strip().lower()
    if mode == "metadata":
        mode = "refs"
    if mode not in _FRAME_MODES:
        return {"ok": False,
                "error": "frames 必须是 refs / inline / none"}, 400
    task_id = first("task_id").strip()
    warnings = []

    snapshot = _srv()._snapshot()
    if not task_id:
        task_id = str(snapshot.get("active_task_id") or "")
    result = {
        "ok": True,
        "generated_at_unix_ms": int(time.time() * 1000),
        "task_id": task_id or None,
        "status": snapshot,
        # 页面上「现在是什么配置」：settings + 表单草稿 + 运行默认 + UI 偏好。
        "ui_config": _srv()._ui_config_payload(),
        "system0": _srv()._system0_snapshot(),
        # 后端注册表（公开态；api_key 等敏感键已剔除）。
        "action_backends": _srv()._control_vla_payload(),
        "policy": _srv()._control_public(control_plane.public_policy()),
        "frames": _frames_payload(mode, warnings),
        "warnings": warnings,
    }
    if task_id:
        try:
            result["plan"], _ = _srv()._plan_get_payload(task_id)
        except Exception as exc:  # noqa: BLE001 - best-effort aggregate
            warnings.append(f"plan: {type(exc).__name__}: {exc}")
        try:
            result["runtime"] = _srv()._runtime_snapshot_payload(task_id)
        except Exception as exc:  # noqa: BLE001 - best-effort aggregate
            warnings.append(f"runtime: {type(exc).__name__}: {exc}")
    try:
        tasks = _srv()._tasks_payload()
        result["tasks"] = {
            "active_task_id": (snapshot or {}).get("active_task_id"),
            "total": tasks.get("total"),
            # 只要最近几条：翻页属于 platform_task/history 的事。
            "recent": (tasks.get("tasks") or [])[:10],
        }
    except Exception as exc:  # noqa: BLE001 - best-effort aggregate
        warnings.append(f"tasks: {type(exc).__name__}: {exc}")
    return result, 200
