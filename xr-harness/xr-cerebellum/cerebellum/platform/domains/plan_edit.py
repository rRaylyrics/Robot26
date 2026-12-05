#!/usr/bin/env python3
"""指令计划域（2026-09 从 server.py 平移）：

* _plan_snapshot：plan.json 的只读快照（带 0.5s 缓存 _PLAN_LOAD_CACHE）
* /plan、/queue、/tasks/<id>/plan 的读口（_plan_response / _plan_get_payload）
* 改签：_plan_edit_payload（operation/revision 校验、步骤增删改、与判定头的乐观并发）
* _sanitize_plan_draft：POST /plan-draft 的草稿清洗

函数体逐行未改；凡是要读 server 的模块级状态/工具（_active / _state_lock / _run_file /
_run_meta_patch / _clean_draft_text …）一律经 _srv() 延迟取——server 会 import 本模块，
模块级反向依赖会成环；延迟取同时保住补丁语义。"""

import copy
import json
import os
import time

import plan as instruction_plan

__all__ = [
    '_sanitize_plan_draft',
    '_PLAN_LOAD_CACHE',
    '_plan_snapshot',
    '_PLAN_EDIT_OPS',
    '_plan_response',
    '_plan_task_context',
    '_plan_get_payload',
    '_plan_edit_payload',
    '_plan_edit_payload_locked',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _sanitize_plan_draft(req):
    """POST /plan-draft 请求清洗:模式白名单、总目标 ≤300 字、步骤 ≤20 条各
    ≤200 字(与表单 queueFull 上限一致)。unknown 键静默丢弃(前向兼容)。"""
    if not isinstance(req, dict):
        raise ValueError("invalid json")
    mode = str(req.get("mode") or "single").strip()
    if mode not in ("single", "instruction-list"):
        raise ValueError("mode 必须是 single 或 instruction-list")
    raw_steps = req.get("steps")
    if raw_steps is None:
        raw_steps = []
    if not isinstance(raw_steps, list):
        raise ValueError("steps 必须是字符串数组")
    steps = [_srv()._clean_draft_text(s, 200) for s in raw_steps]
    steps = [s for s in steps if s][:20]
    return {
        "mode": mode,
        "task": _srv()._clean_draft_text(req.get("task"), 300),
        "instruction": _srv()._clean_draft_text(req.get("instruction"), 500),
        "detail": _srv()._clean_draft_text(req.get("detail"), 1000),
        "steps": steps,
        "updated_at_unix_ms": int(time.time() * 1000),
    }


_PLAN_LOAD_CACHE = {"key": None, "plan": None}


def _plan_snapshot(plan_file):
    """Live step-sequencer view for /state|/snapshot: which step the sequencer is
    on, whether a correction overlay is active, and every step's status. Best-
    effort: None when no plan exists (single-instruction run) or the file is
    momentarily unreadable."""
    if not plan_file:
        return None
    try:
        st = os.stat(plan_file)
        cache_key = (plan_file, st.st_mtime_ns, st.st_size)
    except OSError:
        # 文件此刻不可见（可能正被原子替换）：不读也不缓存，按无 plan 处理，
        # 下一轮轮询自然重试。
        cache_key = None
    if cache_key is not None and _PLAN_LOAD_CACHE["key"] == cache_key:
        plan = _PLAN_LOAD_CACHE["plan"]
    else:
        plan = instruction_plan.load(plan_file)
        if cache_key is not None:
            _PLAN_LOAD_CACHE["key"] = cache_key
            _PLAN_LOAD_CACHE["plan"] = plan
    if plan is None:
        return None
    active = instruction_plan.active_step(plan)
    corr = plan.get("correction")
    task = plan.get("task") or None
    result = {
        "task": task,
        "revision": instruction_plan.revision(plan),
        "total": instruction_plan.step_count(plan),
        "active": active.get("id") if active else None,
        "active_instruction": active.get("instruction") if active else None,
        # 当前实际下发给 VLA 的指令（纠偏覆盖时为纠偏文本）
        "current_instruction": instruction_plan.current_instruction(plan)[0],
        "correction": corr if isinstance(corr, dict) else None,
        "steps": [
            {"id": s.get("id"), "goal_id": s.get("goal_id"), "original_order": s.get("original_order"), "completion": s.get("completion"), "instruction": s.get("instruction"),
             "status": s.get("status"), "corrections": s.get("corrections") or 0}
            for s in plan.get("steps") or []
        ],
    }
    if "task_is_goal" in plan:
        result["overall_goal"] = task if plan["task_is_goal"] else None
    return result


# ----------------------------------------------------------------------------
# Runtime Plan/queue control (Agent + WebUI)
# ----------------------------------------------------------------------------
# A run's ``plan.json`` is the hot-swap channel consumed at every motion cycle
# boundary.  The original UI only exposed a read-only progress projection;
# these helpers provide a small, task-id-addressable API for another Agent to
# inspect and edit the active queue without stopping the run.  The mutation
# path is deliberately narrow: only the active run may be edited, completed
# steps and an active correction overlay are immutable, and every write uses a
# revision compare-and-swap plus the plan module's cross-process lock.

_PLAN_EDIT_OPS = {
    "update", "switch", "append", "replace_pending", "clear_pending",
    "replace", "remove", "set", "replace_step", "hot_swap", "add",
    "replace_queue", "clear",
}


def _plan_response(task_id, plan, *, running=False, path=None):
    """Build the stable wire shape returned by GET/POST/PATCH /plan."""
    if not isinstance(plan, dict):
        return {"ok": False, "task_id": task_id, "running": bool(running),
                "plan": None}
    # Never expose a mutable in-memory object to a caller that may subsequently
    # edit it; JSON round-trip also strips any accidental non-JSON test doubles.
    document = copy.deepcopy(plan)
    active = instruction_plan.active_step(document)
    current, mode = instruction_plan.current_instruction(document)
    document.setdefault("revision", instruction_plan.revision(document))
    return {
        "ok": True,
        "task_id": task_id,
        "running": bool(running),
        "revision": instruction_plan.revision(document),
        "active": document.get("active"),
        "total": instruction_plan.step_count(document),
        "active_instruction": active.get("instruction") if active else None,
        "current_instruction": current,
        "current_mode": mode,
        "plan": document,
    }


def _plan_task_context(task_id=None, *, require_active=False):
    """Resolve a task id to its plan path and current running state.

    ``require_active`` is used for writes.  Reads may inspect a finished run's
    immutable plan by explicit id, which is useful for replay/Agent auditing.
    """
    requested = str(task_id or "").strip()
    with _srv()._state_lock:
        active_id = str(_srv()._active.get("task_id") or "").strip()
        active_busy = bool(_srv()._active.get("instruction") is not None and active_id)
        active_path = _srv()._active.get("plan_file") if active_id else None
    if not requested:
        requested = active_id
    if not requested:
        return None, None, False, {"ok": False, "error": "no active task"}, 409
    if not _srv()._valid_task_id(requested):
        return None, None, False, {"ok": False, "error": "invalid task_id"}, 400
    running = bool(active_busy and requested == active_id)
    path = active_path if running and active_path else _srv()._run_file(requested, "plan.json")
    if require_active and not running:
        return path, requested, False, {
            "ok": False,
            "error": "只能修改当前正在运行的任务",
            "task_id": requested,
            "active_task_id": active_id or None,
        }, 409
    return path, requested, running, None, 200


def _plan_get_payload(task_id=None):
    path, resolved, running, error, code = _plan_task_context(task_id)
    if error is not None:
        return error, code
    plan = instruction_plan.load(path)
    if plan is None:
        # A pre-upgrade single-instruction run may not have a plan file.  It is
        # intentionally read-only/unswitchable: attaching a plan after launch
        # would leave the motion process without --plan-file and create a false
        # hot-swap promise.
        status = 409 if running else 404
        return {
            "ok": False,
            "error": ("当前运行任务没有可热切换的 Plan（请使用新版本重新启动任务）"
                      if running else "plan not found"),
            "task_id": resolved,
            "running": running,
        }, status
    return _plan_response(resolved, plan, running=running, path=path), 200


def _plan_edit_payload(req, path_task_id=None):
    # Plan 编辑与 runtime 操作、恢复串行化（AI 复核提交和人工编辑不交错）。
    with _srv()._runtime_registry_lock:
        return _plan_edit_payload_locked(req, path_task_id)


def _plan_edit_payload_locked(req, path_task_id=None):
    """Apply one task-id-addressed runtime queue edit.

    POST and PATCH share this implementation so CLI/MCP clients can use either
    verb.  See :func:`plan.edit` for operation semantics.
    """
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid json"}, 400
    body_task = str(req.get("task_id") or "").strip()
    route_task = str(path_task_id or "").strip()
    if body_task and route_task and body_task != route_task:
        return {"ok": False, "error": "URL task_id 与请求体 task_id 不一致"}, 400
    path, task_id, running, error, code = _plan_task_context(
        route_task or body_task or None, require_active=True)
    if error is not None:
        return error, code
    if req.get("source") == "ai":
        runtime = _srv()._runtime_for_task(task_id, create=False)
        snapshot = runtime.snapshot() if runtime is not None else None
        document = instruction_plan.load(path) or {}
        current = {
            "task_id": task_id,
            "step_id": (instruction_plan.active_step(document) or {}).get("id"),
            "plan_revision": instruction_plan.revision(document),
            "runtime_revision": snapshot.revision if snapshot else 0,
            "authority_epoch": snapshot.authority_epoch if snapshot else 0,
            "correction_episode": (document.get("correction") or {}).get("episode"),
        }
        if (snapshot is None or snapshot.authority != "ai"
                or snapshot.phase in {"stopped", "terminated"}
                or req.get("expected_runtime_revision") != current["runtime_revision"]
                or req.get("authority_epoch") != current["authority_epoch"]
                or req.get("step") != current["step_id"]
                or req.get("correction_episode") != current["correction_episode"]):
            return {
                "ok": False, "code": "stale_plan_edit_target",
                "error": "stale AI Plan edit target or authority",
                "target": {**current, "authority": snapshot.authority if snapshot else None,
                           "phase": snapshot.phase if snapshot else None},
            }, 409
    operation = str(req.get("operation") or req.get("op")
                    or req.get("action") or "").strip().lower().replace("-", "_")
    # Friendly inference for tiny Agent calls: {instruction: ...} is a hot
    # switch; {instructions: [...]} replaces the active+pending suffix.
    if not operation:
        operation = "update" if "instruction" in req else (
            "replace" if "instructions" in req else "")
    if operation not in _PLAN_EDIT_OPS:
        return {
            "ok": False,
            "error": "operation 需为 update、switch、append、replace_pending、clear_pending、replace、remove",
        }, 400
    expected = req.get("expected_revision",
                      req.get("expectedRevision", req.get("revision")))
    if expected in (None, ""):
        if req.get("source") == "ai":
            return {"ok": False, "error": "AI Plan edit requires expected_revision from run_context.plan_edit_target"}, 400
        expected_revision = None
    else:
        try:
            expected_revision = int(expected)
        except (TypeError, ValueError):
            return {"ok": False, "error": "expected_revision 必须是整数"}, 400
        if expected_revision < 0:
            return {"ok": False, "error": "expected_revision 不能为负数"}, 400

    instruction = req.get("instruction")
    instructions = req.get("instructions")
    if instructions is None and "steps" in req:
        instructions = req.get("steps")
    step_id = req.get("step_id", req.get("stepId"))
    task_text = req.get("task") if "task" in req else None
    try:
        plan, change = instruction_plan.mutate(
            path,
            lambda document: instruction_plan.edit(
                document, operation, step_id=step_id,
                instruction=instruction, instructions=instructions,
                task=task_text),
            expected_revision=expected_revision,
        )
    except instruction_plan.PlanRevisionConflict as exc:
        current = instruction_plan.load(path)
        payload = _plan_response(task_id, current, running=True) if current else {
            "ok": False, "task_id": task_id, "plan": None}
        payload.update({"ok": False, "code": "stale_plan_revision", "error": "plan revision conflict",
                       "expected_revision": exc.expected,
                       "current_revision": exc.actual})
        return payload, 409
    except instruction_plan.PlanMutationError as exc:
        return {"ok": False, "error": str(exc), "task_id": task_id}, 409
    except (OSError, TypeError, ValueError) as exc:
        return {"ok": False, "error": f"plan write failed: {exc}",
                "task_id": task_id}, 500
    if plan is None:
        return {"ok": False, "error": "plan not found", "task_id": task_id}, 409

    # Keep the live snapshot and permanent run metadata honest for consumers
    # that do not read plan.json directly.  The motion/watcher processes use
    # the file itself as their source of truth and do not depend on this block.
    active_step = instruction_plan.active_step(plan)
    with _srv()._state_lock:
        still_active = (_srv()._active.get("task_id") == task_id
                        and _srv()._active.get("instruction") is not None)
        if still_active and active_step is not None:
            _srv()._active["instruction"] = str(active_step.get("instruction") or "")
            _srv()._active["detail"] = _srv()._active["instruction"]
    try:
        _srv()._run_meta_patch(task_id, {
            "plan_revision": instruction_plan.revision(plan),
            "instructions": [str(item.get("instruction") or "")
                             for item in plan.get("steps") or []],
            "plan_last_mutation": {
                "operation": str(change.get("operation") if isinstance(change, dict)
                                   else operation),
                "at": time.time(),
                "source": "runtime_api",
            },
        })
        # Append-only audit trail: never make a failed audit write fail a motion
        # edit that is already durably committed in plan.json.
        audit_path = _srv()._run_file(task_id, "plan_updates.jsonl")
        audit_record = {
            "schema_version": 1, "task_id": task_id,
            "revision": instruction_plan.revision(plan),
            "operation": str(change.get("operation") if isinstance(change, dict)
                               else operation),
            "change": change,
            "at": time.time(), "source": "runtime_api",
        }
        with open(audit_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(audit_record, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # Invalidate the server-side mtime cache explicitly.  (The mtime key also
    # invalidates it naturally; this covers filesystems with coarse timestamp
    # granularity in tests and mounted volumes.)
    _PLAN_LOAD_CACHE.update(key=None, plan=None)
    response = _plan_response(task_id, plan, running=True, path=path)
    response.update({"changed": change, "source": "runtime_api"})
    return response, 200
