#!/usr/bin/env python3
"""RuntimeOverrides 运行态域（2026-09 从 server.py 平移）：

* _runtime_revision_guard：乐观并发（expected_revision 对不上就 409）
* _runtime_legacy_effects：把运行态改动落到 legacy 侧（判定头读的哨兵/计划文件）
* _runtime_sync_legacy_human / _runtime_finalize_legacy：人工判定推进与终局归档的同步
* _runtime_operation_payload[_locked]：/api/v1/runs/<id> 与 /runtime 的 runtime 类操作
  （pause/resume/stop/terminate/takeover/release/observe…）

函数体逐行未改；凡是要读 server 的模块级状态/工具（_active / _runtime_for_task /
_runtime_persist / _pause_payload / _sentinel_file …）一律经 _srv() 延迟取——server 会
import 本模块，模块级反向依赖会成环；延迟取同时保住补丁语义（测试 patch
server._runtime_sync_legacy_human 继续生效）。"""

import json
import math
import os
import time

import agent_watcher
import control_plane
import data_sources.json_store as json_store
import memory_l1
import perf_timeline
import plan as instruction_plan
import runtime_authority
from watcher_registry import EXTERNAL_WATCHER_SCHEMES

__all__ = [
    '_runtime_revision_guard',
    '_runtime_legacy_effects',
    '_runtime_sync_legacy_human',
    '_runtime_finalize_legacy',
    '_runtime_watcher_scheme',
    '_agent_watcher_operation',
    '_runtime_operation_payload',
    '_runtime_operation_payload_locked',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _runtime_revision_guard(runtime, body):
    expected = body.get("expected_revision")
    if expected in (None, ""):
        return None
    try:
        expected = int(expected)
    except (TypeError, ValueError):
        raise control_plane.ControlPlaneError(
            "expected_revision 必须是整数", code="invalid_revision"
        )
    actual = runtime.snapshot().revision
    if expected != actual:
        raise control_plane.ControlPlaneError(
            f"revision 冲突：expected_revision={expected}，当前为 {actual}",
            status=409,
            code="revision_conflict",
        )
    return expected


def _close_evidence(task_id, event):
    """Record an operator or coordinator decision without a linked image."""
    evidence = {"missing_source": True, "event_id": event.payload.get("review_event_id"),
                "judge": event.source, "judge_id": getattr(event, "operation_id", None),
                "reason": event.payload.get("reason", "")}
    review = {"judge": event.source, "reason": memory_l1.clipped(event.payload.get("reason"), 2048),
              "event_seq": event.event_seq, "decided_at": event.created_at}
    evidence.update(task_id=task_id, step_id=event.payload.get("completed_step"), review=review)
    return evidence


def _runtime_legacy_effects(task_id, events):
    """Project coordinator effects onto the existing motion/Plan edge.

    This bridge is intentionally one-way.  It lets the new API drive a live
    legacy run while watcher subprocess migration is in progress; the old
    endpoints never call back into the coordinator.
    """
    conflicts = []
    for event in events:
        kind = event.kind
        if kind == "safe_stop_requested":
            try:
                _srv()._write_json(_srv()._sentinel_file("hold", task_id), {
                    "by": "runtime_authority", "at": time.time(),
                    "authority_epoch": event.authority_epoch,
                })
            except OSError:
                pass

        elif kind == "authority_changed" and event.payload.get("to") == "ai":
            # Human judgment is a temporary preemption.  Once the reducer
            # releases authority, clear only the coordinator hold (never an
            # explicit platform pause) so the legacy motion loop can resume.
            try:
                hold = _srv()._sentinel_file("hold", task_id)
                pause = _srv()._sentinel_file("pause", task_id)
                if not os.path.exists(pause):
                    os.remove(hold)
            except OSError:
                pass
        elif kind == "correction_completed" and event.source == "ai":
            try:
                if not os.path.exists(_srv()._sentinel_file("pause", task_id)):
                    os.remove(_srv()._sentinel_file("hold", task_id))
            except OSError:
                pass
        elif kind == "step_advanced":
            plan_path = _srv()._active.get("plan_file")
            if plan_path and _srv()._active.get("task_id") == task_id:
                try:
                    plan = instruction_plan.load(plan_path)
                    if plan and not instruction_plan.is_last_step(plan):
                        instruction_plan.advance(
                            plan_path, plan,
                            evidence=_close_evidence(task_id, event),
                            emit=lambda row: _srv()._append_watcher_event(task_id, row))
                except instruction_plan.PlanCloseConflict as exc:
                    conflicts.append(exc.payload())
                    _srv()._append_watcher_event(task_id, {'phase': 'watcher_close_conflict', **exc.payload()})
                except (OSError, TypeError, ValueError):
                    pass
        elif kind in ("run_completed", "run_failed", "stopped", "terminated"):
            try:
                _srv()._write_json(_srv()._sentinel_file("stop", task_id), {
                    "by": "runtime_authority", "at": time.time(),
                    "reason": event.payload.get("reason", kind),
                })
            except OSError:
                pass

    return conflicts


def _runtime_sync_legacy_human(task_id, state, *, step=None, reason="",
                               required=1, allow_terminal=True):
    """Bridge a confirmed legacy human verdict into the canonical reducer.

    The legacy watcher still owns its drop file and (for compatibility) may
    advance ``plan.json`` synchronously.  This adapter projects physical and
    terminal effects without asking the coordinator to edit the legacy plan a
    second time, so old and new clients share one authority/event timeline.
    """
    runtime = _srv()._runtime_for_task(task_id, create=False)
    if runtime is None:
        return None
    snap = runtime.snapshot()
    if snap.phase in ("stopped", "terminated"):
        return snap.as_dict()
    before_events = len(runtime.events)
    try:
        decision = runtime.submit_human_decision(
            state, step=step, required=max(1, int(required or 1)),
            reason=reason, auto_release=allow_terminal)
    except (PermissionError, RuntimeError, ValueError, TypeError):
        return runtime.snapshot().as_dict()
    if decision.confirmed:
        events = runtime.events[before_events:]
        _srv()._runtime_persist(task_id, runtime)
        # /verdict's compatibility path has already advanced plan.json.  Keep
        # safe-stop, authority and terminal projections, but never advance it
        # a second time through the coordinator edge bridge.
        _runtime_legacy_effects(
            task_id,
            tuple(event for event in events[-12:] if event.kind != "step_advanced"),
        )
    return runtime.snapshot().as_dict()


def _runtime_finalize_legacy(task_id, *, reason="legacy_run_exit", loop_rc=None,
                             watcher_rc=None):
    """Close the canonical snapshot when a legacy run thread exits.

    A vendor budget/error or an operator sentinel can stop the old processes
    without emitting a coordinator terminal event.  Finalization is idempotent
    and only emits ``stopped`` for an active/ongoing snapshot; completed,
    failed and terminated runs are left untouched.
    """
    with _srv()._runtime_registry_lock:
        return _runtime_finalize_legacy_locked(task_id, reason=reason, loop_rc=loop_rc, watcher_rc=watcher_rc)


def _runtime_finalize_legacy_locked(task_id, *, reason, loop_rc, watcher_rc):
    runtime = _srv()._runtime_for_task(task_id, create=False)
    if runtime is None:
        _srv()._runtime_mark_inactive(task_id)
        return None
    snap = runtime.snapshot()
    if snap.phase == "terminated":
        _srv()._runtime_mark_inactive(task_id)
        return snap.as_dict()
    if snap.phase == "stopped":
        _srv()._runtime_mark_inactive(task_id)
        return snap.as_dict()
    if snap.phase not in {
            "running", "preempting", "human_pending", "human_active",
            "correction_pending", "paused", "stopped",
    }:
        return snap.as_dict()
    detail = str(reason or "legacy_run_exit")
    if loop_rc not in (None, 0):
        detail = f"{detail}; loop_rc={loop_rc}"
    if watcher_rc not in (None, 0):
        detail = f"{detail}; watcher_rc={watcher_rc}"
    before_events = len(runtime.events)
    try:
        runtime.stop(source="ai", reason=detail, authority_epoch=snap.authority_epoch)
    except (PermissionError, RuntimeError, ValueError):
        return runtime.snapshot().as_dict()
    _srv()._runtime_persist(task_id, runtime)
    _runtime_legacy_effects(task_id, runtime.events[before_events:])
    _srv()._runtime_mark_inactive(task_id)
    return runtime.snapshot().as_dict()


def _runtime_watcher_scheme(task_id):
    """Effective watcher scheme for a run (run.json first, then live active)."""
    task_id = str(task_id or "").strip()
    if not task_id:
        return ""
    try:
        meta = json_store.read_dict(_srv()._run_file(task_id, "run.json")) or {}
    except (OSError, TypeError, ValueError):
        meta = {}
    scheme = str(meta.get("watcher_scheme") or "").strip().lower()
    if not scheme and _srv()._active.get("task_id") == task_id:
        scheme = str(_srv()._active.get("watcher_scheme") or "").strip().lower()
    return scheme


def _agent_watcher_operation(operation, payload, *, actor=""):
    """Scoped async Agent watcher: read-only observe + credential-gated judge.

    This is deliberately a narrow sibling of the generic runtime ``observe`` /
    ``watcher`` operations, not a second state machine.  ``observe`` reuses the
    canonical run_context read.  ``judge`` verifies the run-scoped credential,
    then calls the exact same RuntimeCoordinator + legacy effect bridge used by
    platform/human judges.  The credential is never written into events.
    """
    body = dict(payload or {})
    op = str(operation or "").strip().lower().replace("_", "-")
    task_id = str(body.get("task_id") or body.get("run_id") or "").strip()
    if not task_id:
        task_id = str(_srv()._active.get("task_id") or "").strip()
    if not task_id:
        return {"ok": False, "error": "task_id is required (no active run)",
                "code": "task_id_required"}, 400
    try:
        _srv()._run_file(task_id, "run.json")
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid task_id",
                "code": "invalid_task_id"}, 400
    credential_path = _srv()._run_file(
        task_id, agent_watcher.CREDENTIAL_FILENAME)

    if op in {"observe", "status", "context"}:
        params = {
            "sections": "run_context",
            "task_id": task_id,
            "include_frames": str(body.get("include_frames") or "none"),
        }
        if body.get("budget_bytes") not in (None, ""):
            params["budget_bytes"] = body.get("budget_bytes")
        result, code = _srv()._platform_read_payload(params)
        if isinstance(result, dict) and code < 400:
            # This operation is the watcher-specific observe; return the
            # run_context body directly (not the generic platform_read
            # envelope) so a compact caller needs no second unwrap.
            context = ((result.get("sections") or {}).get("run_context")
                       if isinstance(result.get("sections"), dict) else None)
            if isinstance(context, dict):
                context = dict(context)
                context["as_of_unix_ms"] = result.get("as_of_unix_ms")
                context["revisions"] = result.get("revisions")
                result = context
            result.setdefault("observe", {
                "look": ('look(what="current", return_images="refs")'),
                "events": (f'platform(op="read", params={{"sections":"events",'
                           f'"task_id":"{task_id}"}})'),
                "mail": (f'platform(op="read", params={{"sections":"mail",'
                         f'"task_id":"{task_id}","scope":"run"}})'),
            })
        return result, code

    if op not in {"judge", "decide", "decision"}:
        return {"ok": False, "code": "unsupported_operation",
                "error": "watcher 域只支持 get/list/status 与 "
                         "observe/judge"}, 400

    scheme = _runtime_watcher_scheme(task_id)
    if scheme != "agent":
        return {"ok": False, "code": "agent_watcher_not_selected",
                "error": f"run {task_id} 未选择 watcher_scheme=agent（当前 "
                         f"{scheme or 'unknown'}）；只有 agent run 接受异步判定",
                "watcher_scheme": scheme or None}, 409
    token = str(body.get("watcher_token") or body.get("credential")
                or body.get("token") or "").strip()
    if not token:
        return {"ok": False, "code": "watcher_credential_required",
                "error": "缺少本次 run 的 watcher_token（/run 回执 agent_watcher."
                         "credential 仅返回一次）"}, 403
    if agent_watcher.verify(
            credential_path, token, task_id=task_id,
            scope=agent_watcher.SCOPE_JUDGE) is None:
        return {"ok": False, "code": "invalid_watcher_credential",
                "error": "watcher_token 与本次 run/作用域不匹配、已撤销或已过期"}, 403
    # An external Agent decision is a primary judgement, never a review of a
    # human receipt.  Refusing the field keeps a caller from
    # attaching another source's review evidence to an Agent-attributed close.
    if (body.get("review_event_id") not in (None, "")
            or body.get("event_id") not in (None, "")):
        return {"ok": False, "code": "review_source_not_agent",
                "error": ("外部 Agent 判定不接受 review_event_id/event_id："
                          "该判定没有独立复核收据，不能冒用人工/模型复核来源")}, 403

    state = str(body.get("state") or body.get("watcher_state")
                or body.get("verdict") or "").strip().lower()
    state = {"failed": "error"}.get(state, state)
    if state not in {"ongoing", "complete", "error", "mistake"}:
        return {"ok": False, "code": "invalid_watcher_state",
                "error": "state 需为 ongoing/complete/error/mistake（failed 兼容）"}, 400
    try:
        meta = json_store.read_dict(_srv()._run_file(task_id, "run.json")) or {}
    except (OSError, TypeError, ValueError):
        meta = {}
    enabled_states = meta.get("watcher_states")
    if (state != "ongoing" and isinstance(enabled_states, list)
            and enabled_states and state not in enabled_states):
        return {"ok": False, "code": "watcher_state_not_enabled",
                "error": (f"本次 run 未启用「{state}」判定状态；"
                          f"已启用：{'/'.join(str(s) for s in enabled_states)}"),
                "enabled_states": list(enabled_states)}, 409
    try:
        expected_revision = int(body.get("expected_revision"))
    except (TypeError, ValueError):
        return {"ok": False, "code": "expected_revision_required",
                "error": "agent 判定必须带 expected_revision（先 platform(op="
                         "\"run_context\") 读取 watcher.revision）"}, 428
    try:
        expected_step = int(body.get("expected_step", body.get("step")))
    except (TypeError, ValueError):
        return {"ok": False, "code": "expected_step_required",
                "error": "agent 判定必须带 expected_step（run_context 的 "
                         "watcher.step）；防止迟到 complete 推进下一步"}, 428
    decision_id = str(body.get("decision_id") or body.get("request_id") or "").strip()
    if not decision_id:
        return {"ok": False, "code": "decision_id_required",
                "error": "agent 判定必须带稳定的 decision_id（重复提交幂等拒绝）"}, 400
    epoch_raw = body.get("authority_epoch")
    try:
        authority_epoch = None if epoch_raw in (None, "") else int(epoch_raw)
    except (TypeError, ValueError):
        return {"ok": False, "code": "invalid_authority_epoch",
                "error": "authority_epoch 需为整数"}, 400

    with _srv()._runtime_registry_lock:
        # A crash can leave a valid digest plus a persisted phase=running
        # runtime.json.  Only a run whose coordinator was created by this
        # process and is still the published active run may mutate history; a
        # restart must not resurrect it.
        active_id = str(_srv()._active.get("task_id") or "").strip()
        if active_id != task_id or not _srv()._runtime_is_live(task_id):
            return {"ok": False, "code": "run_not_live",
                    "error": (f"run {task_id} 不是本进程当前活跃的运行"
                              "（可疑为崩溃/重启残存）；判定已拒绝"),
                    "run_id": task_id}, 409
        runtime = _srv()._runtime_for_task(task_id, create=False)
        if runtime is None:
            return {"ok": False, "error": f"run not found: {task_id}"}, 404
        snap = runtime.snapshot()
        if snap.phase in {"stopped", "terminated"}:
            return {"ok": False, "code": "run_not_active",
                    "error": f"run 已结束（phase={snap.phase}），迟到判定无效果",
                    "runtime": snap.as_dict()}, 409
        if snap.authority == "human" or snap.phase in {
                "preempting", "human_pending", "human_active"}:
            # Human takeover always wins.  The Agent keeps read-only observe
            # and can judge again only after the human releases authority.
            return {"ok": False, "code": "human_authority_active",
                    "error": "人工接管/权威生效中，Agent 判定暂不可写入；"
                             "人工释放后再读 revision/epoch 继续",
                    "runtime": snap.as_dict()}, 409
        if expected_revision != snap.revision:
            return {"ok": False, "code": "revision_conflict",
                    "error": (f"revision 冲突：expected_revision={expected_revision}，"
                              f"当前为 {snap.revision}"),
                    "runtime": snap.as_dict()}, 409
        if authority_epoch is None and snap.authority_epoch > 0:
            return {"ok": False, "code": "authority_epoch_required",
                    "error": ("人工接管过本 run：必须带 run_context 的 "
                              "watcher.authority_epoch"),
                    "runtime": snap.as_dict()}, 428
        if authority_epoch is not None and authority_epoch != snap.authority_epoch:
            return {"ok": False, "code": "authority_epoch_mismatch",
                    "error": (f"authority_epoch 冲突：{authority_epoch} != "
                              f"{snap.authority_epoch}"),
                    "runtime": snap.as_dict()}, 409
        # Plan close CAS/receipt must be checked before the reducer advances or
        # persists anything.  Otherwise a conflicting close would return 409
        # after runtime.json already moved to the next step and consumed the
        # decision id.
        if state in {"complete", "error"}:
            plan_path = _srv()._active.get("plan_file")
            if plan_path and _srv()._active.get("task_id") == task_id:
                try:
                    document = instruction_plan.load(plan_path)
                except (OSError, TypeError, ValueError):
                    document = None
                if document:
                    conflict = instruction_plan.close_conflict(
                        document, {"step_id": expected_step})
                    if conflict:
                        return conflict.payload(), 409
        try:
            accepted, events = runtime.submit_watcher(
                "agent", state,
                authority_epoch=authority_epoch,
                reason=str(body.get("reason") or body.get("note") or ""),
                step=expected_step,
                review_event_id=None,
                decision_id=decision_id,
                actor=str(actor or ""),
            )
        except (ValueError, PermissionError, RuntimeError) as exc:
            return {"ok": False, "code": "watcher_rejected",
                    "error": str(exc), "runtime": runtime.snapshot().as_dict()}, 409
        _srv()._runtime_persist(task_id, runtime)
        conflicts = _runtime_legacy_effects(task_id, events)
        snap = runtime.snapshot()
        if conflicts:
            return {"ok": False, "accepted": False,
                    "error": conflicts[0].get("error") or "plan close conflict",
                    "code": conflicts[0].get("code") or "plan_close_conflict",
                    "run_id": task_id, "runtime": snap.as_dict(),
                    "events": [event.as_dict() for event in events]}, 409
        return {
            "ok": bool(accepted),
            "accepted": bool(accepted),
            "run_id": task_id,
            "decision_id": decision_id,
            "watcher": {
                "mode": "agent",
                "scheme": "agent",
                "state": snap.watcher_state,
                "phase": snap.phase,
                "authority": snap.authority,
                "authority_epoch": snap.authority_epoch,
                "revision": snap.revision,
                "step": snap.current_step,
                "total_steps": snap.total_steps,
                "decision_id": decision_id,
            },
            "runtime": snap.as_dict(),
            "events": [event.as_dict() for event in events],
            "observe": ('platform(op="run_context", params={"task_id": '
                        f'"{task_id}"}})'),
        }, 200 if accepted else 409


def _runtime_operation_payload(task_id, operation, body):
    """Serialize revision check + reducer mutation as one atomic operation."""
    started_ns = perf_timeline.now_ns()
    normalized = _srv()._control_normalized_operation(operation)
    # Observation is a read-only data-plane request.  Resolve the coordinator
    # and validate an optional revision under the registry lock, then release
    # it before touching ROS/gRPC.  A slow camera or a cold stream must never
    # block a human stop/takeover or another run's control mutation.
    if normalized == "observe":
        result = None
        with _srv()._runtime_registry_lock:
            runtime = _srv()._runtime_for_task(task_id, create=False)
            if runtime is None:
                result = ({"ok": False, "error": f"run not found: {task_id}"}, 404)
            else:
                try:
                    _runtime_revision_guard(runtime, body)
                    metadata_only = str(body.get("include_images", "1")).lower() in {
                        "0", "false", "no", "metadata"
                    }
                    observed_runtime = runtime
                except control_plane.ControlPlaneError as exc:
                    result = (exc.payload(), exc.status)
        if result is None:
            observed = _srv()._obs_payload(include_images=not metadata_only)
            # Snapshot is intentionally taken after capture: it is a coherent
            # post-observation view, while no lock is held during the capture.
            result = ({"ok": not bool(observed.get("error")), "run_id": task_id,
                       "runtime": observed_runtime.snapshot().as_dict(),
                       "observation": observed}, 200)
        try:
            perf_timeline.record("runtime.operation", run_id=task_id,
                                 start_ns=started_ns, operation=normalized,
                                 status=int(result[1]))
        except Exception:
            pass
        return result
    with _srv()._runtime_registry_lock:
        result = _runtime_operation_payload_locked(task_id, operation, body)
    try:
        payload, status = result
        runtime = _srv()._runtime_for_task(task_id, create=False)
        snap = runtime.snapshot() if runtime else None
        perf_timeline.record(
            "runtime.operation", run_id=task_id, start_ns=started_ns,
            operation=_srv()._control_normalized_operation(operation), status=int(status),
            revision=snap.revision if snap else None,
            authority_epoch=snap.authority_epoch if snap else None,
            phase=snap.phase if snap else None,
            watcher_state=snap.watcher_state if snap else None,
        )
    except Exception:
        pass
    return result


def _runtime_operation_payload_locked(task_id, operation, body):
    """Canonical per-run API adapter; all transitions go through one coordinator."""
    runtime = _srv()._runtime_for_task(task_id, create=False)
    if runtime is None:
        return {"ok": False, "error": f"run not found: {task_id}"}, 404
    op = _srv()._control_normalized_operation(operation)
    # External-Agent/passive runs must not be judged through the legacy generic
    # runtime watcher op: that path has no run-scoped credential.  Built-in
    # Link/rules/human runs keep their historical route unchanged.
    if (op in {"watcher", "decision", "state", "correction", "correct",
               "correction-complete", "complete-correction"} and
            _runtime_watcher_scheme(task_id) in EXTERNAL_WATCHER_SCHEMES):
        return {"ok": False, "code": "scoped_watcher_required",
                "error": ("本次 run 的判定/纠偏走 run-scoped 凭据：请用 "
                          "platform(op=\"control\", params={\"domain\":\"watcher\","
                          "\"operation\":\"judge\", ...})；通用 runtime watcher/"
                          "correction 入口在 agent/none run 上不开放"),
                "hint": "platform(op=\"run_context\") 读取 watcher.mode/step/revision"}, 403
    if op not in {"status", "get", "snapshot", "observe"} \
            and body.get("expected_revision") in (None, ""):
        return {"ok": False,
                "error": "写操作必须提供 expected_revision（先读取 run 快照）",
                "code": "expected_revision_required",
                "revision": runtime.snapshot().revision}, 428
    try:
        _runtime_revision_guard(runtime, body)
    except control_plane.ControlPlaneError as exc:
        return exc.payload(), exc.status
    source = str(body.get("source") or "ai").strip().lower()
    # Preserve the historical wire alias: "agent" meant AI before Authority.AGENT
    # existed.  The generic route never creates the internal Agent source; only
    # the credential-gated watcher judge does, so a caller-controlled string
    # cannot bypass the AI epoch fence or acquire the Agent attribution.
    if source == "agent":
        source = "ai"
    # Keep the historical generic aliases (model/autonomous/operator/manual/
    # person).  Only the run-scoped credential path can create the internal
    # Agent source; this route still permits nothing beyond ai/human.
    source = runtime_authority.AUTHORITY_ALIASES.get(source, source)
    if op not in {"status", "get", "snapshot"} and source not in {"ai", "human"}:
        return {"ok": False, "error": "source 只能是 ai 或 human",
                "code": "invalid_source"}, 400
    if op in {"stop", "terminate"}:
        with _srv()._state_lock:
            current_task = _srv()._active.get("task_id")
        if current_task != task_id:
            return {"ok": False, "code": "stop_scope_expired",
                    "error": "该任务已结束或已切换",
                    "runtime": runtime.snapshot().as_dict()}, 409
    if op in {'watcher', 'decision', 'state'} and (body.get('state') or body.get('watcher_state') or body.get('verdict')) in {'complete', 'error'}:
        plan_path = _srv()._active.get('plan_file')
        if plan_path and _srv()._active.get('task_id') == task_id:
            conflict = instruction_plan.close_conflict(instruction_plan.load(plan_path), {'step_id': body.get('step')})
            if conflict:
                return conflict.payload(), 409
    legacy = None
    try:
        if op in {"action", "actions"}:
            command = dict(body.get("command") or body.get("action") or {})
            if body.get("idempotency_key"):
                command.setdefault("idempotency_key", str(body["idempotency_key"]))
            accepted, event = runtime.submit_action(
                source, command,
                authority_epoch=body.get("authority_epoch"),
                execution_id=body.get("execution_id"),
            )
            events = (event,)
        elif op in {"watcher", "decision", "state"}:
            if body.get("correction_episode") is not None and body.get("state") == "complete":
                return {"ok": False, "error": "use correction-complete for the active correction"}, 409
            accepted, events = runtime.submit_watcher(
                source,
                body.get("state") or body.get("watcher_state") or body.get("verdict"),
                authority_epoch=body.get("authority_epoch"),
                reason=str(body.get("reason") or body.get("note") or ""),
                step=body.get("step"),
                review_event_id=body.get("review_event_id", body.get("event_id")),
                execution_id=body.get("execution_id"),
            )
        elif op in {"correction", "correct"}:
            accepted, event = runtime.request_correction(
                source, str(body.get("instruction") or ""),
                reason=str(body.get("reason") or body.get("note") or ""),
                authority_epoch=body.get("authority_epoch"),
            )
            events = (event,)
        elif op in {"correction-complete", "complete-correction"}:
            accepted, event = runtime.complete_correction(
                source,
                reason=str(body.get("reason") or "correction_complete"),
                authority_epoch=body.get("authority_epoch"),
            )
            events = (event,)
        elif op in {"authority/takeover", "authority-takeover", "takeover"}:
            snap = runtime.takeover(
                require_confirmation=bool(body.get("require_confirmation", False)),
                reason=str(body.get("reason") or "human_takeover"),
            )
            events = runtime.events[-3:]
            accepted = True
            try:
                legacy, legacy_code = _srv()._takeover_payload(source=source or "api")
                if legacy_code >= 400:
                    return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                            "error": legacy.get("error", "legacy takeover rejected")}, legacy_code
            except Exception as exc:
                return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                        "error": f"takeover physical handoff failed: {exc}"}, 503
        elif op in {"authority/release", "authority-release", "release"}:
            snap = runtime.release_takeover(reason=str(body.get("reason") or "human_release"))
            events = runtime.events[-1:]
            accepted = True
            try:
                legacy, legacy_code = _srv()._takeover_payload(action="cancel", source=source or "api")
                if legacy_code >= 400:
                    return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                            "error": legacy.get("error", "legacy takeover release rejected")}, legacy_code
            except Exception as exc:
                return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                        "error": f"takeover release failed: {exc}"}, 503
        elif op == "pause":
            snap = runtime.pause(source=source, authority_epoch=body.get("authority_epoch"), reason=str(body.get("reason") or "pause"))
            events = runtime.events[-1:]
            accepted = True
            legacy, legacy_code = _srv()._pause_payload()
            if legacy_code >= 400:
                return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                        "error": legacy.get("error", "pause rejected")}, legacy_code
        elif op == "resume":
            snap = runtime.resume(source=source, authority_epoch=body.get("authority_epoch"), reason=str(body.get("reason") or "resume"))
            events = runtime.events[-1:]
            accepted = True
            legacy, legacy_code = _srv()._resume_payload()
            if legacy_code >= 400:
                return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                        "error": legacy.get("error", "resume rejected")}, legacy_code
        elif op == "stop":
            snap = runtime.stop(source=source, authority_epoch=body.get("authority_epoch"), reason=str(body.get("reason") or "stop"))
            events = runtime.events[-1:]
            accepted = True
            # _stop_payload returns the physical stop receipt, not (body, code).
            # Preserve pending/unconfirmed proof and never stop a newer run.
            legacy = _srv()._stop_payload(
                str(body.get("reason") or "stop"), task_id=task_id,
                wait_s=body.get("wait_s"))
            if not legacy.get("ok"):
                _srv()._runtime_persist(task_id, runtime)
                return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                        "legacy": legacy, "code": legacy.get("code") or "stop_unconfirmed",
                        "error": legacy.get("error", "stop rejected")}, (
                            409 if legacy.get("code") == "stop_scope_expired" else 503)
        elif op == "terminate":
            snap = runtime.terminate(source=source, authority_epoch=body.get("authority_epoch"), reason=str(body.get("reason") or "terminate"))
            events = runtime.events[-1:]
            accepted = True
            legacy, legacy_code = _srv()._terminate_payload(
                str(body.get("reason") or "terminate"), expected_task_id=task_id)
            if legacy_code >= 400:
                return {"ok": False, "runtime": runtime.snapshot().as_dict(),
                        "error": legacy.get("error", "terminate rejected")}, legacy_code
        elif op in {"status", "get", "snapshot"}:
            return {"ok": True, "run_id": task_id,
                    "runtime": runtime.snapshot().as_dict()}, 200
        else:
            return {"ok": False, "error": f"unsupported runtime operation: {operation}"}, 400
    except (ValueError, PermissionError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}, 409
    _srv()._runtime_persist(task_id, runtime)
    conflicts = _runtime_legacy_effects(task_id, events)
    if conflicts:
        return {**conflicts[0], 'runtime': runtime.snapshot().as_dict()}, 409
    return {
        "ok": bool(accepted), "run_id": task_id,
        "runtime": runtime.snapshot().as_dict(),
        "events": [event.as_dict() for event in events],
        **({"legacy": legacy} if legacy is not None else {}),
    }, 200 if accepted else 409
