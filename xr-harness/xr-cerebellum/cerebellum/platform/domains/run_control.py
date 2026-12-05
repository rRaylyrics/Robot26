#!/usr/bin/env python3
"""运行控制 payload 域（2026-09 从 server.py 平移）：

* _stop_payload：停止当前 run（安全停 + 终局归因 + 事件流埋点）
* _pause_payload / _resume_payload：暂停与恢复（pause owner 领取/释放、接管交接）
* _terminate_payload：终止（接管重置、回放轴停发、run 记账收尾）

函数体逐行未改；凡是要读 server 的模块级状态/工具（_active / _state_lock / _takeover /
_pause_*_owner / _motion_safe_stop / _snapshot …）一律经 _srv() 延迟取——server 会 import
本模块，模块级反向依赖会成环；延迟取同时保住补丁语义（测试 patch server._stop_payload /
server._motion_safe_stop / server._pause_release_owner 继续生效）。"""

import os
import threading
import time
import uuid

import data_sources.json_store as json_store
from data_sources.run_source import RunSource

__all__ = [
    '_stop_payload',
    '_stop_request_payload',
    '_pause_payload',
    '_resume_payload',
    '_resume_payload_locked',
    '_terminate_payload',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _emit_stop_event(reason, task_id, engine_stopped, stop) -> None:
    """同步软停路径的终局事件（带软停结果）。"""

    _srv()._emit_system_event(
        "run.stop", "停止：停哨兵 + 运动服务软停（SafeStop）",
        reason=str(reason or "") or None,
        engine_stopped=bool(engine_stopped),
        safe_stop_ok=bool(stop.get("ok")),
        safe_stop_elapsed_ms=stop.get("elapsed_ms"))


def _safe_stop_background(reason: str, task_id, engine_stopped: bool, stop_action=None) -> None:
    """软停加固（后台线程）：落地后补一条带真实结果的事件。

    加固失败绝不冒泡——它已经在后台，任何异常都只能吞掉并记账。"""

    try:
        stop = stop_action() if stop_action is not None else _srv()._motion_safe_stop(reason or "brain robot_stop")
    except Exception as exc:  # noqa: BLE001
        stop = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        _srv()._emit_system_event(
            "run.stop.safe_stop", "软停加固落地",
            reason=str(reason or "") or None,
            task_id=task_id,
            engine_stopped=bool(engine_stopped),
            safe_stop_ok=bool(stop.get("ok")),
            safe_stop_elapsed_ms=stop.get("elapsed_ms"),
            safe_stop_phases_ms=stop.get("phases_ms"),
            safe_stop_skipped=bool(stop.get("skipped")),
            error=(stop.get("error") or None))
    except Exception:  # noqa: BLE001
        pass


def _motion_gateway_state(service=None, address=None) -> dict:
    """Read-only gateway/stop barrier view for stop and action-status receipts."""
    service = service or getattr(_srv(), "_command_service", None)
    if service is None or not hasattr(service, "gateway"):
        return {"available": False}
    try:
        target = str(address or _srv()._system0_motion_addr() or "")
        state = dict(service.gateway.snapshot(target) or {})
    except Exception as exc:  # noqa: BLE001 - diagnostics only
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "available": True,
        "address": target,
        "owner": state.get("owner"),
        "request_id": state.get("request_id"),
        "stopping": bool(state.get("stopping")),
        "blocked": str(state.get("blocked") or ""),
        "stop_unconfirmed": bool(state.get("blocked")),
        "reservation": state.get("reservation"),
        "holder": state.get("holder"),
        "reservation_revoked": bool(state.get("reservation_revoked")),
    }


def _stop_payload(reason, *, wait_safe_stop: bool = False, task_id=None,
                  wait_s: float | None = None):
    """Soft stop：**停哨兵即时落地，软停后台加固**。

    ``wait_s`` is the explicit bounded confirmation path used by stop aliases:
    exactly one scoped gateway stop is dispatched on the captured epoch/address
    and succeeds only when the gateway confirms idle + prior-stream exit.
    ``engine_stopped`` (the sentinel) is reported for compatibility but is never
    used as stop proof.  ``wait_safe_stop=True`` remains the shutdown/legacy
    synchronous path; omitting both keeps the fast pending response.
    """
    # Atomic stop cutover: incrementing the epoch under the state lock either
    # (a) happens before an admission captures it, so a later launch is not
    # cancelled by this stale stop, or (b) happens after capture, so
    # _launch_run aborts at active publication.  The active task id is read in
    # the same critical section to avoid a second, racy snapshot read.
    scoped = task_id is not None
    stop_request_id = "stop-" + uuid.uuid4().hex
    action_request_id = ""
    action_id = ""
    purpose = None
    direct_address = None
    run_source = None
    bounded_stop_action = None
    scoped_stop_required = bool(task_id)
    with _srv()._state_lock:
        # Only an unscoped emergency stop advances the global epoch.  A
        # delayed explicit task stop must not cancel an unrelated pending
        # admission.  Identity is captured exactly once here; there is no
        # post-lock snapshot fallback that could retarget a newer task.
        if not scoped:
            _srv()._stop_epoch += 1
            task_id = _srv()._active.get("task_id")
        active = dict(getattr(_srv(), "_active", {}) or {})
        if scoped and active.get("task_id") != task_id:
            # There is no retained source/owner for this old task. Looking up
            # the current selection here would send its late stop to a new run,
            # especially in embedded deployments without the gateway fence.
            return {
                "ok": False, "code": "stop_scope_expired",
                "error": "该任务已结束或已切换，未向当前任务发送停止",
                "task_id": task_id, "request_id": stop_request_id,
                "stop_epoch": _srv()._stop_epoch,
                "engine_stopped": False, "dispatched": False,
                "pending": False, "terminal": False, "skipped": True,
                "stop_unconfirmed": True, "outcome": "unknown",
            }
        if task_id is None or active.get("task_id") == task_id:
            action_request_id = str(active.get("direct_request_id") or "")
            action_id = str(active.get("direct_action_id") or "")
            purpose = active.get("direct_purpose")
            direct_address = active.get("direct_address")
            candidate = active.get("_execution_source")
            if isinstance(candidate, RunSource) and candidate.task_id == task_id:
                run_source = candidate
        stop_epoch = getattr(_srv(), "_stop_epoch", None)
        # Prepare before the sentinel lets an observe-only runner revoke its
        # owner. Dispatch later rechecks the exact captured root and lease.
        service = getattr(_srv(), '_command_service', None)
        stop_address = str(direct_address or (
            run_source.motion_addr if run_source is not None else
            _srv()._system0_motion_addr()))
        if wait_s is not None:
            try:
                bounded_wait = float(wait_s)
            except (TypeError, ValueError):
                bounded_wait = 0.0
            if bounded_wait > 0 and service is not None and task_id:
                owner = service.task_owner(task_id)
                gateway_state = service.gateway.snapshot(stop_address)
                observe_idle = (active.get('execution_scheme') == 'observe'
                                and active.get('direct_request_id') is None
                                and gateway_state.get('owner') is None
                                and gateway_state.get('reservation') is None
                                and not gateway_state.get('stop_unconfirmed'))
                scoped_stop_required = not observe_idle
                bounded_stop_action = service.gateway.prepare_stop(
                    stop_address, str(reason or 'brain robot_stop'),
                    reservation=owner,
                    require_reservation=scoped_stop_required,
                    timeout=max(0.1, min(bounded_wait, 30.0)))
    engine_stopped = False
    if task_id:
        try:
            with open(_srv()._sentinel_file("stop", task_id), "w", encoding="utf-8") as f:
                f.write(((reason or "").strip() or "stopped via /stop")[:200])
            engine_stopped = True
        except OSError:
            pass
    # The sentinel can make the run exit before this line. Source, address,
    # owner, and bounded stop scope were all captured under the state lock.
    gateway = _motion_gateway_state(service, stop_address)

    def legacy_stop():
        if run_source is not None or direct_address:
            return _srv()._motion_safe_stop(
                reason or "brain robot_stop", motion_addr=stop_address)
        return _srv()._motion_safe_stop(reason or "brain robot_stop")
    identity = {
        "task_id": task_id,
        "request_id": action_request_id or None,
        "action_id": action_id or None,
        "purpose": purpose,
        "address": direct_address or None,
    }
    wait_value = 0.0
    if wait_s is not None:
        try:
            wait_value = float(wait_s)
        except (TypeError, ValueError):
            wait_value = 0.0
    if wait_value > 0:
        # One scoped stop, bounded.  Do not schedule the background stop as
        # well: that would duplicate the stop and race its proof.
        wait_budget = max(0.1, min(wait_value, 30.0))
        stop: dict
        if service is not None:
            try:
                stop_action = bounded_stop_action
                if stop_action is None:
                    stop_action = service.gateway.prepare_stop(
                        stop_address, str(reason or 'brain robot_stop'),
                        reservation=service.task_owner(task_id) if task_id else None,
                        require_reservation=scoped_stop_required,
                        timeout=wait_budget)
                stop = stop_action() or {}
            except Exception as exc:  # noqa: BLE001 - surfaced as unconfirmed
                stop = {"ok": False,
                        "error": f"{type(exc).__name__}: {exc}"}
        else:
            # Embedded/legacy deployment without the command gateway: the
            # legacy safe-stop result is the only proof available.  It is still
            # not inferred from the sentinel.
            try:
                stop = legacy_stop() or {}
            except Exception as exc:  # noqa: BLE001
                stop = {"ok": False,
                        "error": f"{type(exc).__name__}: {exc}"}
        gateway_after = _motion_gateway_state(service, stop_address)
        gateway_blocked = bool(gateway_after.get("stop_unconfirmed"))
        confirmed = (bool(stop.get("ok")) and not stop.get("skipped")
                     and not gateway_blocked)
        _emit_stop_event(reason, task_id, engine_stopped, stop)
        return {
            **stop,
            "ok": confirmed,
            "pending": False,
            "task_id": task_id,
            "engine_stopped": engine_stopped,
            "safe_stop": {**stop, "pending": False},
            "request_id": stop_request_id,
            "action_request_id": action_request_id or None,
            "action_id": action_id or None,
            "identity": identity,
            "stop_epoch": stop_epoch,
            "gateway": gateway_after,
            "blocked": gateway_blocked,
            "stop_unconfirmed": not confirmed,
            "dispatched": True,
            "outcome": "terminal" if confirmed else "unknown",
            "terminal": confirmed,
            "code": None if confirmed else "stop_unconfirmed",
            "error": ("" if confirmed else
                      str(stop.get("error") or "stop was not confirmed")),
            "next": (None if confirmed else
                     "再次调用 stop（wait_s）并查 action_status；"
                     "engine_stopped 不是停稳证明"),
        }
    if wait_safe_stop:
        stop = legacy_stop()
        _emit_stop_event(reason, task_id, engine_stopped, stop)
        gateway_blocked = bool(gateway.get("stop_unconfirmed"))
        confirmed = bool(stop.get("ok")) and not gateway_blocked
        return {
            **stop,
            "task_id": task_id,
            "engine_stopped": engine_stopped,
            "request_id": stop_request_id,
            "action_request_id": action_request_id or None,
            "action_id": action_id or None,
            "identity": identity,
            "stop_epoch": stop_epoch,
            "gateway": gateway,
            "blocked": gateway_blocked,
            "stop_unconfirmed": gateway_blocked,
            "dispatched": bool(engine_stopped or stop.get("ok")),
            "outcome": "terminal" if confirmed else "unknown",
            "terminal": confirmed,
            "next": (None if confirmed else
                     "再次调用 stop 并查 action_status；未知停不可当成已停"),
        }
    # 先发停止事件再起线程：事件流里「停止」在前、「软停加固落地」在后，顺序稳定。
    _srv()._emit_system_event(
        "run.stop", "停止：停哨兵（软停后台加固）",
        reason=str(reason or "") or None,
        engine_stopped=bool(engine_stopped),
        safe_stop_pending=True)
    # Capture the original reservation before scheduling. A delayed background
    # thread must never resolve a fresh task/device and stop its new execution.
    stop_action = None
    if service is not None:
        try:
            stop_action = service.gateway.prepare_stop(
                stop_address,
                str(reason or 'brain robot_stop'),
                reservation=service.task_owner(task_id) if task_id else None,
                require_reservation=bool(task_id))
        except Exception as exc:
            # No unscoped fallback after scope capture fails. The sentinel and
            # run's authoritative revoke/stop path still perform shutdown.
            failure = {'ok':False,'error':f'{type(exc).__name__}: {exc}'}
            stop_action = lambda: failure
    elif run_source is not None or direct_address:
        stop_action = legacy_stop
    threading.Thread(
        target=_safe_stop_background,
        args=(str(reason or ""), task_id, bool(engine_stopped), stop_action),
        name="run-stop-safe-stop",
        daemon=True,
    ).start()
    return {
        "ok": True,
        "pending": True,
        "task_id": task_id,
        "engine_stopped": engine_stopped,
        "safe_stop": {"ok": None, "pending": True},
        "request_id": stop_request_id,
        "action_request_id": action_request_id or None,
        "action_id": action_id or None,
        "identity": identity,
        "stop_epoch": stop_epoch,
        "gateway": gateway,
        "blocked": bool(gateway.get("stop_unconfirmed")),
        "stop_unconfirmed": bool(gateway.get("stop_unconfirmed")),
        "dispatched": bool(engine_stopped or stop_action is not None),
        "outcome": "pending",
        "terminal": False,
        "next": ("等待软停加固后查 action_status；"
                 "在 gateway.blocked 清空之前不要 resume 或重新下发"),
    }


def _stop_request_payload(body):
    """Parse a REST/console/MCP stop body and dispatch one stop.

    Shared by REST /stop, the WebSocket console command channel and the
    control-plane run alias so wait_s has one bounded parser.  The default
    (missing/zero wait_s) remains the fast pending stop.
    """
    body = body if isinstance(body, dict) else {}
    reason = str(body.get("reason") or "")
    raw_wait = body.get("wait_s")
    if raw_wait in (None, ""):
        return _stop_payload(reason), 200
    try:
        wait_s = float(raw_wait)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "code": "invalid_argument",
            "error": "stop wait_s 必须是数字",
            "request_id": "stop-" + uuid.uuid4().hex,
        }, 400
    if wait_s <= 0:
        return _stop_payload(reason), 200
    return _stop_payload(reason, wait_s=wait_s), 200


def _pause_payload():
    # Manual pause must serialize with proof validation and review-owned resume.
    with _srv()._runtime_registry_lock:
        return _pause_payload_locked()


def _pause_payload_locked():
    """POST /pause: request a hold of the active chunk on capable System0s.
    The worker acknowledges asynchronously; the watcher suspends
    judge dispatch + the summary cadence while frame capture keeps rolling."""
    task_id = _srv()._active_task_or_409()
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if str(task_id).startswith("direct-"):
        gateway = _motion_gateway_state(
            address=(getattr(_srv(), "_active", {}) or {}).get("direct_address"))
        if gateway.get("stop_unconfirmed"):
            return {
                "ok": False,
                "code": "stop_unconfirmed",
                "error": ("上一次停止尚未确认（gateway.blocked 未清空）；"
                          "不能 pause/resume 独立动作，请再次 stop 并确认"),
                "task_id": task_id,
                "gateway": gateway,
                "blocked": True,
                "stop_unconfirmed": True,
                "outcome": "unknown",
                "next": "motion_action(action=\"stop\", params={\"wait_s\": 5})",
            }, 409
        return {
            "ok": False,
            "code": "unsupported_for_direct",
            "error": ("独立动作不通过 /pause 暂停；请在动作回执里用 "
                      "action_id 调 motion_action(pause) 或在 safety stop 后重新发起"),
            "task_id": task_id,
            "gateway": gateway,
            "not_dispatched": True,
        }, 409
    # requested 期间再点手动暂停 = 操作员要求正式接管后也继续暂停。
    # 转移所有权，交接成功/取消时便不会自动删 pause_file。
    with _srv()._state_lock:
        handoff_requested = (
            _srv()._takeover["task_id"] == task_id
            and _srv()._takeover["phase"] == "requested"
        )
    if handoff_requested:
        try:
            os.remove(_srv()._takeover_pause_owner(task_id))
        except OSError:
            pass
    _srv()._pause_acquire_owner(task_id, "manual")
    _srv()._rap_teleop_pause(True)
    _srv()._emit_system_event("run.pause", "操作员暂停（立即中止当前动作并原地保持）",
                       handoff=bool(handoff_requested))
    return {"ok": True, "paused": True, "task_id": task_id}, 200


def _resume_payload():
    # Serialize legacy resume with Plan review commits as well as runtime controls.
    with _srv()._runtime_registry_lock:
        return _resume_payload_locked()


def _resume_payload_locked():
    """POST /resume: remove the pause sentinel. Idempotent — resuming a run that isn't
    paused is a silent no-op (the UI toggles pause/resume on the same button)."""
    task_id = _srv()._active_task_or_409()
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if str(task_id).startswith("direct-"):
        gateway = _motion_gateway_state(
            address=(getattr(_srv(), "_active", {}) or {}).get("direct_address"))
        if gateway.get("stop_unconfirmed"):
            return {
                "ok": False,
                "code": "stop_unconfirmed",
                "error": ("上一次停止尚未确认（gateway.blocked 未清空）；"
                          "不能 resume 独立动作，请再次 stop 并确认"),
                "task_id": task_id,
                "gateway": gateway,
                "blocked": True,
                "stop_unconfirmed": True,
                "outcome": "unknown",
                "next": "motion_action(action=\"stop\", params={\"wait_s\": 5})",
            }, 409
        return {
            "ok": False,
            "code": "unsupported_for_direct",
            "error": ("独立动作不通过 /resume 恢复；请在动作回执里用 action_id "
                      "调 motion_action(pause) 或停止后重新发起"),
            "task_id": task_id,
            "gateway": gateway,
            "not_dispatched": True,
        }, 409
    # A later pause cannot make images from before this resume valid again.
    try:
        os.remove(_srv()._run_file(task_id, "plan-review.json"))
    except FileNotFoundError:
        pass
    with _srv()._state_lock:
        handoff_requested = (
            _srv()._takeover["task_id"] == task_id
            and _srv()._takeover["phase"] == "requested"
        )
    if handoff_requested:
        # 接管交接暂停是强联动，requested 期间不能单独让 Watcher 抢跑。
        # 若原来是手动暂停，用户此刻点恢复表示“交接完成后恢复”，把所有权
        # 转给交接，active/cancel/fail 时自动撤销。
        pause_file = _srv()._sentinel_file("pause", task_id)
        if not os.path.exists(pause_file):
            _srv()._takeover_pause_for_handoff(task_id)
        elif not os.path.exists(_srv()._takeover_pause_owner(task_id)):
            open(_srv()._takeover_pause_owner(task_id), "w").close()
        return {
            "ok": True,
            "paused": True,
            "task_id": task_id,
            "detail": "接管交接中，按钮请求交权完成后 Watcher 自动恢复",
        }, 200
    _srv()._rap_teleop_pause(False)
    _srv()._pause_release_owner(task_id, "manual")
    # A legacy pause sentinel without an owner remains resumable through this
    # endpoint, preserving the old idempotent behavior.
    if os.path.exists(_srv()._sentinel_file("pause", task_id)) and not _srv()._pause_has_owner(task_id):
        try:
            os.remove(_srv()._sentinel_file("pause", task_id))
        except OSError:
            pass
    _srv()._emit_system_event("run.resume", "操作员恢复运行")
    return {"ok": True, "paused": False, "task_id": task_id}, 200


def _terminate_payload(reason, *, expected_task_id=None):
    """POST /terminate: cancel the active run WITHOUT killing processes. The reason is written
    INTO the stop sentinel (an empty sentinel means watcher-stop/reaper; text means cancelled —
    the watcher's no-verdict _finalize reports it with stopped_by=terminate), then SafeStop
    freezes the arm NOW. The VLA loop unwinds at the next cycle boundary and the run thread
    reaps the watcher as usual — proc.terminate()/kill would skip the vendor runner's cleanup.

    run_mode=watcher launches NO motion loop and the sentinel has no consumer: the
    cancel is only about ending the observation, so terminating such a run deliberately
    does NOT SafeStop — the arm may be under teleop on an unrelated channel, and ending
    an observation must never command it."""
    with _srv()._state_lock:
        task_id = _srv()._active.get("task_id")
        watcher_only = _srv()._active.get("run_mode") == "watcher"
        manual = _srv()._active.get("execution_scheme") == "manual"
    if expected_task_id and expected_task_id != task_id:
        return {"ok": False, "error": "该任务已结束或已切换"}, 409
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    with open(_srv()._sentinel_file("stop", task_id), "w", encoding="utf-8") as f:
        f.write(((reason or "").strip() or "cancelled via /terminate")[:200])
    # A pause is an ownership lock, not a terminal state.  If the operator
    # presses pause and then terminate, release every pause owner immediately
    # so the run cannot be left looking paused after its stop sentinel is
    # consumed.  The runner still observes the stop sentinel first and closes
    # the recording/finalization path normally.
    for pause_path in (
        _srv()._sentinel_file("pause", task_id),
        _srv()._manual_owner_file(task_id),
        _srv()._dialog_owner_file(task_id),
        _srv()._takeover_pause_owner(task_id),
    ):
        try:
            os.remove(pause_path)
        except FileNotFoundError:
            pass
        except OSError:
            # A concurrent cleanup may win the race; termination must remain
            # best effort and continue to the stop/teleop cleanup below.
            pass
    _srv()._emit_system_event("run.terminate",
                       "操作员终止任务" + (f"：{reason}" if reason else ""),
                       reason=str(reason or "") or None)
    # manual run / 接管交接中 / 已接管的 run 与 watcher-only 同理：
    # 模型环已在收手或驱动权已在厂商遥操，不另发 SafeStop。用
    # _srv()._takeover_lock 与“遥操 START → active”串行：否则终止可能在 START
    # 半途误判 requested 并与厂商 task manager 抢操作。requested 还未
    # START 时直接取消请求哨兵，防 run 线程在终止后又拉起遥操。
    takeover_cleanup_error = None
    with _srv()._takeover_lock:
        with _srv()._state_lock:
            takeover_phase = (
                _srv()._takeover["phase"]
                if _srv()._takeover["task_id"] == task_id
                else "idle"
            )
            takeover_session = _srv()._takeover.get("session_id")
            takeover_source = _srv()._takeover.get("source")
            takeover_requested_at = _srv()._takeover.get("requested_at")
        if takeover_phase in ("requested", "replay"):
            _srv()._takeover_audit_event(
                task_id, "takeover_cancelled",
                session_id=takeover_session,
                source=takeover_source,
                stage=("terminate_during_replay" if takeover_phase == "replay"
                       else "terminate_before_active"),
                handoff_duration_ms=(
                    round(max(0.0, time.time()
                              - float(takeover_requested_at)) * 1000.0, 1)
                    if takeover_requested_at is not None else None
                ),
            )
            if takeover_phase == "replay":
                _srv()._takeover_replay_axis_sender_stop()
                replay_stop = None
                try:
                    replay_stop = _srv()._platform_replay_control_stop(
                        "terminate_during_replay")
                except Exception as exc:
                    replay_stop = {
                        "ok": False, "active": True,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    _srv()._takeover_audit_event(
                        task_id, "takeover_replay_control_stop_failed",
                        session_id=takeover_session, source=takeover_source,
                        error=replay_stop["error"],
                    )
                if not isinstance(replay_stop, dict):
                    replay_stop = {"ok": False, "active": True,
                                   "error": "invalid replay stop result"}
                if replay_stop.get("active"):
                    _srv()._takeover_audit_event(
                        task_id, "takeover_replay_stop_unconfirmed",
                        session_id=takeover_session, source=takeover_source,
                        error=replay_stop.get("error") or "replay still active",
                    )
                else:
                    follow_ok = False
                    try:
                        follow = _srv()._platform_replay_follow(False)
                        if isinstance(follow, dict) and not follow.get("ok", True):
                            _srv()._takeover_audit_event(
                                task_id, "takeover_replay_follow_release_failed",
                                session_id=takeover_session, source=takeover_source,
                                error=follow.get("error") or "follow release rejected",
                            )
                        else:
                            follow_ok = True
                    except Exception as exc:
                        _srv()._takeover_audit_event(
                            task_id, "takeover_replay_follow_release_failed",
                            session_id=takeover_session, source=takeover_source,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    if follow_ok:
                        with _srv()._state_lock:
                            if (_srv()._takeover.get("task_id") == task_id
                                    and _srv()._takeover.get("phase") == "replay"):
                                _srv()._takeover["replay_control_active"] = False
            try:
                _srv()._takeover_reset(task_id)
            except Exception as exc:
                # Keep the local stop response truthful; the gateway
                # reservation/barrier stays in place for the run thread and
                # the next admission will retry safely.
                takeover_cleanup_error = f"{type(exc).__name__}: {exc}"
                _srv()._takeover_audit_event(
                    task_id, "takeover_cleanup_failed",
                    session_id=takeover_session, source=takeover_source,
                    stage="terminate", error=takeover_cleanup_error)
    takeover_transition = takeover_phase in ("replay", "requested", "active")
    manual_arm = manual or takeover_transition
    stopped = None if (watcher_only or manual_arm) else _srv()._stop_payload(
        f"terminate task {task_id}", task_id=task_id)
    payload = {"ok": True, "terminating": True, "task_id": task_id,
               "safe_stop": stopped}
    if takeover_cleanup_error:
        payload["takeover_cleanup_pending"] = True
        payload["takeover_cleanup_error"] = takeover_cleanup_error
    return payload, 200
