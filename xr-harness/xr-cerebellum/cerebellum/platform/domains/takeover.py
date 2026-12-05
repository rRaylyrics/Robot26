#!/usr/bin/env python3
"""Platform takeover lifecycle and measured-trajectory replay input.

The platform owns the history, cursor and input timing. Only standard action,
state, teleoperation and optional master-follow RPCs cross the System0 boundary.
Model ownership remains blocked until a replay worker has released its action.
"""

import math
import os
import threading
import time
import uuid

import agent_announce
import human_interaction
import motion_client
import trajectory_replay

__all__ = [
    '_takeover_replay_axis_sender_lock',
    '_takeover_replay_axis_sender_stop_event',
    '_takeover_replay_axis_sender_thread',
    '_takeover_replay_axis_sender_value',
    '_takeover_replay_axis_sender_at',
    '_takeover_replay_axis_sender_source',
    '_takeover_replay_keyboard_axis_at',
    '_takeover_sentinels',
    '_takeover_pickup_file',
    '_takeover_pause_owner',
    '_takeover_pause_for_handoff',
    '_takeover_wait_for_motion_hold',
    '_takeover_resume_after_handoff',
    '_takeover_reset',
    '_platform_replay_status',
    '_platform_replay_follow',
    '_platform_replay_control_start',
    '_platform_replay_control_update',
    '_platform_replay_control_stop',
    '_takeover_replay_axis_sender_stop',
    '_takeover_replay_axis_sender_update',
    '_takeover_replay_axis_sender',
    '_takeover_replay_axis_sender_start',
    '_takeover_payload',
    '_takeover_replay_axis_payload',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


_takeover_replay_axis_sender_lock = threading.Lock()
_takeover_replay_axis_sender_stop_event: threading.Event | None = None
_takeover_replay_axis_sender_thread: threading.Thread | None = None
_takeover_replay_axis_sender_value = 0.0
_takeover_replay_axis_sender_at = 0.0
_takeover_replay_axis_sender_source = "joystick"
# A joystick topic may publish neutral samples continuously. While the browser
# holds an arrow key, keep that keyboard axis authoritative for a short lease so
# those neutral samples cannot cancel the keyboard replay command.
_takeover_replay_keyboard_axis_at = 0.0


def _takeover_sentinels(task_id: str) -> tuple[str, str]:
    """接管哨兵对（请求哨兵, 悬停应答哨兵）——请求由端点落、由运动环消费；
    应答由运动环进入悬停时落、由 run 线程消费。"""
    return (_srv()._sentinel_file("takeover", task_id), _srv()._sentinel_file("takeover_hold", task_id))


def _takeover_pickup_file(task_id: str) -> str:
    """旧双扳机快速接管的跨进程快照路径（写入方已删；保留路径仅供清理残留）。"""
    return _srv()._sentinel_file("takeover_pickup", task_id)


def _takeover_pause_owner(task_id: str) -> str:
    """本次交接临时创建 pause_file 时的所有权标记。

    pause_file 是 /pause 与 Watcher 已有的统一暂停接口。单独的 owner 标记让
    交接完成时只撤销“接管联动暂停”，不会误删操作员原先手动设置的暂停。
    """
    return _srv()._sentinel_file("takeover_pause_owner", task_id)


def _takeover_pause_for_handoff(task_id: str) -> bool:
    """requested 阶段联动暂停模型/Watcher；返回是否由本次交接创建。"""
    pause_file = _srv()._sentinel_file("pause", task_id)
    owner_file = _takeover_pause_owner(task_id)
    if os.path.exists(pause_file):
        # 既有暂停归操作员所有；清理可能的陈旧 owner，交接结束不得撤它。
        try:
            os.remove(owner_file)
        except OSError:
            pass
        return False
    open(owner_file, "w").close()
    try:
        open(pause_file, "w").close()
    except Exception:
        try:
            os.remove(owner_file)
        except OSError:
            pass
        raise
    return True


def _takeover_wait_for_motion_hold(
    takeover_ack_file: str, *, timeout_s: float = 4.0,
) -> bool:
    """Wait until the motion loop has observed the takeover sentinel.

    Replay previews share the guarded motion channel with VLA execution, so a
    preview issued while a chunk is still in flight is rejected as busy.  The
    motion loop writes this acknowledgement only after preempting that chunk
    and entering its hold loop.
    """
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while time.monotonic() < deadline:
        if os.path.exists(takeover_ack_file):
            return True
        time.sleep(0.005)
    return os.path.exists(takeover_ack_file)


def _takeover_resume_after_handoff(task_id: str) -> bool:
    """仅撤销本次交接拥有的联动暂停；既有/后来手动暂停保持不动。"""
    owner_file = _takeover_pause_owner(task_id)
    if not os.path.exists(owner_file):
        return False
    try:
        os.remove(_srv()._sentinel_file("pause", task_id))
    except OSError:
        pass
    try:
        os.remove(owner_file)
    except OSError:
        pass
    return True


def _takeover_reset(task_id: str) -> None:
    """清掉本任务的接管态与哨兵对（仅当 _srv()._takeover 仍属于该 task_id）。"""
    with _srv()._state_lock:
        replay_control_needs_stop = (
            _srv()._takeover.get("task_id") == task_id
            and _srv()._takeover.get("phase") == "replay"
            and bool(_srv()._takeover.get("replay_control_active"))
        )
    if replay_control_needs_stop:
        stopped = _srv()._platform_replay_control_stop("takeover_reset")
        if not isinstance(stopped, dict):
            raise RuntimeError("回放停止结果无效，模型继续保持悬停")
        if stopped.get("active"):
            raise RuntimeError("回放尚未停止，模型继续保持悬停")
        # Replay is now confirmed stopped; release the follow mode only after
        # that confirmation.  A failed follow restore must keep the takeover
        # barrier/hover state instead of pretending cleanup succeeded.
        try:
            follow = _srv()._platform_replay_follow(False)
        except Exception as exc:
            raise RuntimeError(
                f"回放已停止但主臂跟随释放失败: {type(exc).__name__}: {exc}") from exc
        if isinstance(follow, dict) and not follow.get("ok", True):
            raise RuntimeError(
                "回放已停止但主臂跟随释放失败: "
                + str(follow.get("error") or "rejected"))
    _takeover_replay_axis_sender_stop()
    _srv()._takeover_trajectory_stop(task_id, "reset")
    with _srv()._state_lock:
        if _srv()._takeover["task_id"] != task_id:
            return
        _srv()._takeover["task_id"] = None
        _srv()._takeover["phase"] = "idle"
        _srv()._takeover["error"] = None
        _srv()._takeover["source"] = None
        _srv()._takeover["session_id"] = None
        _srv()._takeover["requested_at"] = None
        _srv()._takeover["pressed_at_unix_ms"] = None
        _srv()._takeover["active_at"] = None
        _srv()._takeover["replay_enabled"] = False
        _srv()._takeover["replay_cursor_ms"] = None
        _srv()._takeover["replay_earliest_ms"] = None
        _srv()._takeover["replay_latest_ms"] = None
        _srv()._takeover["replay_control_active"] = False
        _srv()._takeover["replay_cursor_index"] = 0.0
        _srv()._takeover["replay_cursor_total"] = 0
        _srv()._takeover["replay_cursor_fraction"] = 0.0
        _srv()._takeover["replay_direction"] = ""
        _srv()._takeover["replay_speed"] = 0.0
        _srv()._takeover["replay_at_earliest"] = False
        _srv()._takeover["replay_at_latest"] = False
        _srv()._takeover["replay_trajectory_point_count"] = 0
        _srv()._takeover["reason_mode"] = None
        _srv()._takeover["awaiting_reason"] = False
        _srv()._takeover["reason"] = None
    for path in (*_takeover_sentinels(task_id), _takeover_pickup_file(task_id)):
        try:
            os.remove(path)
        except OSError:
            pass
    _takeover_resume_after_handoff(task_id)


def _platform_trajectory():
    task_id = _srv()._takeover.get("task_id") or _srv()._active.get("task_id")
    return trajectory_replay.get(task_id)


def _platform_replay_status() -> dict:
    return _platform_trajectory().status()


def _platform_replay_follow(enabled: bool) -> dict:
    trajectory = _platform_trajectory()
    source = getattr(trajectory, "execution_source", None)
    options = {"execution_source": source} if source is not None else {}
    config = _srv()._rap_control_plan(follow=True, **options) if enabled else None
    if config and trajectory.control is not None:
        trajectory.control.acquire((config['source'], config['destination']))
    trajectory.client.follow_config = config
    return {"ok": True, "enabled": enabled}


def _platform_replay_control_start(start_index=-1, max_speed_ratio=None) -> dict:
    trajectory = _platform_trajectory()
    service = getattr(_srv(), '_command_service', None)
    if service is None:
        return trajectory.start_replay(start_index, max_speed_ratio or 3)
    from execution.ownership import ControlReservation
    source = getattr(trajectory, "execution_source", None)
    pins = (trajectory.client.follow_config or {}).get("expected_sources") or (
        source.command_sources() if source is not None else {})
    task_owner = service.task_owner(trajectory.task_id)
    if source is not None and not task_owner:
        raise RuntimeError("接管回放需要当前模型任务的设备控制预留")
    control = ControlReservation(service.gateway, task_owner,
                                 owner=trajectory.client.command_owner,
                                 command_service=service, expected_sources=pins)
    return trajectory.start_replay(start_index, max_speed_ratio or 3, control=control)


def _platform_replay_control_update(axis) -> dict:
    return _platform_trajectory().update(axis)



def _platform_replay_control_stop(reason="") -> dict:
    try:
        trajectory = _platform_trajectory()
    except RuntimeError:
        return {"ok": True, "active": False}
    return trajectory.finish_replay(reason)


def _takeover_replay_axis_sender_stop() -> None:
    """Stop the platform-side axis coalescer (it never drives motion itself)."""
    global _takeover_replay_axis_sender_stop_event
    global _takeover_replay_axis_sender_thread
    with _takeover_replay_axis_sender_lock:
        stop_event = _takeover_replay_axis_sender_stop_event
        thread = _takeover_replay_axis_sender_thread
        _takeover_replay_axis_sender_stop_event = None
        _takeover_replay_axis_sender_thread = None
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.0)


def _takeover_replay_axis_sender_update(axis: float,
                                        source: str = "joystick") -> None:
    global _takeover_replay_axis_sender_value, _takeover_replay_axis_sender_at
    global _takeover_replay_axis_sender_source
    global _takeover_replay_keyboard_axis_at
    now = time.monotonic()
    axis = float(axis)
    source = "keyboard" if source == "keyboard" else "joystick"
    with _takeover_replay_axis_sender_lock:
        if source == "keyboard":
            # A neutral keyboard sample is keyup/blur: release priority now so
            # the physical stick can take over on its next message.
            _takeover_replay_keyboard_axis_at = (
                now if abs(axis) >= _srv()._TAKEOVER_REPLAY_DEADZONE else 0.0)
        elif (_takeover_replay_keyboard_axis_at > 0.0
              and now - _takeover_replay_keyboard_axis_at
              <= _srv()._TAKEOVER_REPLAY_KEYBOARD_LEASE_S):
            return
        else:
            _takeover_replay_keyboard_axis_at = 0.0
        _takeover_replay_axis_sender_value = axis
        _takeover_replay_axis_sender_at = now
        _takeover_replay_axis_sender_source = source


def _takeover_replay_axis_sender(task_id: str,
                                 stop_event: threading.Event) -> None:
    """Coalesce operator axis samples and update the platform replay cursor."""
    last_axis = None
    last_sent_at = 0.0
    while not stop_event.wait(0.04):
        now = time.monotonic()
        with _takeover_replay_axis_sender_lock:
            axis = float(_takeover_replay_axis_sender_value)
            axis_at = float(_takeover_replay_axis_sender_at)
            axis_source = str(_takeover_replay_axis_sender_source)
        with _srv()._state_lock:
            active = (_srv()._takeover.get("task_id") == task_id
                      and _srv()._takeover.get("phase") == "replay")
        if not active:
            return
        # Always forward a neutral sample after a short input silence so the
        # replay worker cannot retain a stale direction.
        if now - axis_at > 0.25:
            axis = 0.0
        # An unchanged non-zero axis still needs a keepalive.  Previously the
        # coalescer skipped it forever, so the replay worker's 300 ms input
        # timeout stopped a long hold after the first joystick message.
        # Re-send at 100 ms (well inside that timeout) while still coalescing
        # high-rate input samples without adding a remote control protocol.
        unchanged = last_axis is not None and abs(axis - last_axis) < 1e-4
        if unchanged and now - last_sent_at < 0.10:
            continue
        last_axis = axis
        last_sent_at = now
        try:
            result = _platform_replay_control_update(axis)
            with _srv()._state_lock:
                if _srv()._takeover.get("task_id") == task_id:
                    _srv()._takeover["replay_control_active"] = bool(result["active"])
                    _srv()._takeover["replay_cursor_index"] = result["cursor_index"]
                    _srv()._takeover["replay_cursor_total"] = result["cursor_total"]
                    _srv()._takeover["replay_cursor_fraction"] = result["cursor_fraction"]
                    _srv()._takeover["replay_direction"] = result["direction"]
                    _srv()._takeover["replay_speed"] = result["speed"]
                    _srv()._takeover["replay_at_earliest"] = result["at_earliest"]
                    _srv()._takeover["replay_at_latest"] = result["at_latest"]
                    _srv()._takeover["replay_trajectory_point_count"] = result[
                        "trajectory_point_count"]
            # Keep a task-local audit trail as well as the motion-service
            # JSONL.  This records raw joystick input and the corresponding
            # frozen command-timeline cursor without persisting any images.
            _srv()._takeover_audit_event(
                task_id, "takeover_replay_axis",
                source=axis_source,
                axis=round(axis, 5),
                direction=result.get("direction", ""),
                cursor_index=result.get("cursor_index"),
                cursor_total=result.get("cursor_total"),
                cursor_fraction=result.get("cursor_fraction"),
                speed=result.get("speed"),
                at_earliest=result.get("at_earliest"),
                at_latest=result.get("at_latest"),
                trajectory_point_count=result.get(
                    "trajectory_point_count"),
            )
        except Exception as exc:
            replay_status = None
            try:
                replay_status = _platform_replay_status()
            except Exception:
                pass
            _srv()._takeover_audit_event(
                task_id, "takeover_replay_control_update_failed",
                source=axis_source, axis=round(axis, 4),
                error=f"{type(exc).__name__}: {exc}",
            )
            # A replay worker can fail after start_replay has returned (for
            # example when System0 rejects a later target).  Once that worker
            # reports inactive there is no cursor owner left: surface a failed
            # takeover and release the handoff sentinels instead of leaving the
            # UI in a replay phase that accepts input but cannot move.
            if replay_status is not None and not replay_status.get("active"):
                error = str(replay_status.get("error") or
                            f"{type(exc).__name__}: {exc}")
                restore_error = ""
                try:
                    restored = _platform_replay_follow(False)
                    if not restored.get("ok", True):
                        restore_error = str(restored.get("error") or
                                            "恢复主臂跟随设置失败")
                except Exception as restore_exc:
                    restore_error = f"{type(restore_exc).__name__}: {restore_exc}"
                if restore_error:
                    error = f"{error}; {restore_error}"
                    # Master-follow ownership must be restored before model
                    # motion is released.  Keep the handoff sentinels and the
                    # model pause in place when that restoration fails; the
                    # explicit cancel path can retry it without dual-driving.
                    with _srv()._state_lock:
                        if (_srv()._takeover.get("task_id") == task_id
                                and _srv()._takeover.get("phase") == "replay"):
                            _srv()._takeover["error"] = error
                            _srv()._takeover["replay_control_active"] = False
                            _srv()._takeover["replay_direction"] = ""
                            _srv()._takeover["replay_speed"] = 0.0
                    _srv()._takeover_audit_event(
                        task_id, "takeover_failed",
                        stage="replay_worker_restore", source=axis_source,
                        error=error,
                    )
                    return
                for path in _takeover_sentinels(task_id):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                _takeover_resume_after_handoff(task_id)
                with _srv()._state_lock:
                    if (_srv()._takeover.get("task_id") == task_id
                            and _srv()._takeover.get("phase") == "replay"):
                        _srv()._takeover["phase"] = "failed"
                        _srv()._takeover["error"] = error
                        _srv()._takeover["replay_control_active"] = False
                        _srv()._takeover["replay_direction"] = ""
                        _srv()._takeover["replay_speed"] = 0.0
                _srv()._takeover_audit_event(
                    task_id, "takeover_failed", stage="replay_worker",
                    source=axis_source, error=error,
                )
                return


def _takeover_replay_axis_sender_start(task_id: str) -> None:
    global _takeover_replay_axis_sender_stop_event
    global _takeover_replay_axis_sender_thread
    global _takeover_replay_axis_sender_value, _takeover_replay_axis_sender_at
    global _takeover_replay_axis_sender_source
    global _takeover_replay_keyboard_axis_at
    _takeover_replay_axis_sender_stop()
    # Never carry an old task's non-zero stick value into a new replay
    # session.  The first real joystick message will replace this neutral
    # seed, while the sender keeps it alive until then.
    with _takeover_replay_axis_sender_lock:
        _takeover_replay_axis_sender_value = 0.0
        _takeover_replay_axis_sender_at = time.monotonic()
        _takeover_replay_axis_sender_source = "joystick"
        _takeover_replay_keyboard_axis_at = 0.0
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_takeover_replay_axis_sender,
        args=(task_id, stop_event),
        name=f"takeover-replay-axis-sender-{task_id}",
        daemon=True,
    )
    with _takeover_replay_axis_sender_lock:
        _takeover_replay_axis_sender_stop_event = stop_event
        _takeover_replay_axis_sender_thread = thread
    thread.start()


def _takeover_payload(enter_only: bool = False, source: str = "web",
                      action: str | None = None,
                      pressed_at_unix_ms: int | None = None):
    """POST /takeover: 模型 run 的接管切换（模型驱动 ⇄ 人工遥操）。可逆操作。

    未接管（idle / failed）→ 受理接管：落接管哨兵，运动环原地悬停交出机械臂
    （在飞拍即抢占取消，进程/指令清单/cycle 计数不变），run 线程轮询到悬停
    应答后拉起厂商遥操任务；相位 requested → active。接管理由输入方式分两种：
    parallel（/run 缺省，立即交权，理由可经 /takeover/reason 后续并行补录）；
    modal（等效 mistake「先停再输入」——哨兵照落、机械臂原地悬停，但扣住
    遥操拉起不放，直到操作员经 /takeover/reason 提交非空理由才正式交权）。
    replay → 第二次按钮确认正式进入 requested；requested / active → 取消接管：撤哨兵 / STOP 遥操，悬停中的运动环无缝恢
    复模型驱动——同一进程同一预算接拍续跑（主从跟随在投时主臂继续镜像从臂；
    未开跟随则随控制器矩阵回落，主臂自然归位）。
    只对活动 model run 有效；manual run / 空闲一律 409。旧 enter_only 参数
    仅为 API 兼容保留；双扳机自动入口已停用。"""
    snap = _srv()._snapshot()
    task_id = snap["active_task_id"]
    if not task_id:
        return {"ok": False, "error": "no active task"}, 409
    if snap.get("active_execution_scheme") != "model":
        return {"ok": False,
                "error": "当前任务不是模型驱动（已在人工遥操/人工模式中），无模型需要接管"}, 409
    takeover_file, takeover_ack_file = _takeover_sentinels(task_id)
    with _srv()._state_lock:
        phase = _srv()._takeover["phase"] if _srv()._takeover["task_id"] == task_id else "idle"

    if enter_only and phase in ("replay", "requested", "active"):
        return {
            "ok": True,
            "task_id": task_id,
            "takeover": phase,
            "unchanged": True,
        }, 200

    if action == "cancel":
        # 显式取消（modal 接管理由弹窗的「取消接管」等）：与按相位的 toggle
        # 不同，replay 预览中期也允许退出——回放确认在 toggle 语义里是「确认」，
        # 弹窗的取消意图却必须能在任何阶段可靠撤销接管请求。
        if phase in ("idle", "failed"):
            return {"ok": True, "task_id": task_id, "takeover": "cancelled"}, 200
        if phase in ("requested", "replay"):
            with _srv()._takeover_lock:
                with _srv()._state_lock:
                    still = (
                        _srv()._takeover["task_id"] == task_id
                        and _srv()._takeover["phase"] == phase
                    )
                    session_id = _srv()._takeover.get("session_id")
                    requested_at = _srv()._takeover.get("requested_at")
                    takeover_source = _srv()._takeover.get("source")
                if not still:
                    return {"ok": False, "takeover": "idle",
                            "error": "接管状态已变化，请刷新后重试"}, 409
                if phase == "replay":
                    try:
                        stopped = _srv()._platform_replay_control_stop("takeover_cancelled")
                        if stopped.get("active"):
                            raise RuntimeError("回放仍在执行")
                        restored = _srv()._platform_replay_follow(False)
                        if not restored.get("ok"):
                            raise RuntimeError(restored.get("error") or "恢复主臂设置失败")
                        with _srv()._state_lock:
                            if (_srv()._takeover.get("task_id") == task_id
                                    and _srv()._takeover.get("phase") == "replay"):
                                _srv()._takeover["replay_control_active"] = False
                    except Exception as exc:
                        return {"ok": False, "takeover": "replay",
                                "error": f"回放尚未安全退出：{exc}"}, 409
                _srv()._takeover_audit_event(
                    task_id, "takeover_cancelled",
                    session_id=session_id, source=str(source or "web"),
                    original_source=takeover_source,
                    handoff_duration_ms=(
                        round(max(0.0, time.time() - float(requested_at))
                              * 1000.0, 1)
                        if requested_at is not None else None
                    ),
                    stage=f"explicit_cancel:{phase}",
                )
                _takeover_reset(task_id)
            print(f"[takeover] run {task_id}: 显式取消接管（阶段 {phase}）——模型恢复驱动", flush=True)
            return {"ok": True, "task_id": task_id, "takeover": "cancelled"}, 200
        # phase == "active"：落入下方既有取消链路（行为与 toggle 相同）。
    elif action:
        return {"ok": False, "error": f"action 需为 cancel（收到 {action!r}）"}, 400

    if phase == "active":
        # 取消接管：先 STOP 厂商遥操（owner 校验），再撤哨兵——悬停中的运动环
        # 在 0.2s 内感知并夺回驱动权（SDK 会话自动重建），同一 cycle 预算续跑。
        with _srv()._takeover_lock:
            with _srv()._state_lock:
                still_active = (
                    _srv()._takeover["task_id"] == task_id
                    and _srv()._takeover["phase"] == "active"
                )
                session_id = _srv()._takeover.get("session_id")
                active_at = _srv()._takeover.get("active_at")
                takeover_source = _srv()._takeover.get("source")
                requested_at_end = _srv()._takeover.get("requested_at")
            if not still_active:
                return {"ok": False, "takeover": "idle",
                        "error": "接管状态已变化（可能已取消），请刷新后重试"}, 409
            _srv()._takeover_audit_event(
                task_id, "takeover_cancel_requested",
                session_id=session_id, source=str(source or "web"),
                original_source=takeover_source,
            )
            stopped = _srv()._teleop_stop(
                f"cancel takeover run {task_id}", task_id=task_id, retry_release=True)
            # F5.2: 遥操真正落地退出的时刻——人工段物理终点，早于本事件落盘
            # （中间还有 trajectory_stop 的收尾），回放按它截段更真。
            teleop_stopped_at = time.time()
            if not stopped:
                # 遥操 STOP 未落地时必须继续悬停模型。“尽量恢复”在
                # 机械臂驱动权上不安全；让操作员再点一次即可重试 STOP。
                with _srv()._state_lock:
                    if _srv()._takeover["task_id"] == task_id:
                        _srv()._takeover["error"] = "厂商遥操退出失败，模型仍保持悬停；请重试"
                _srv()._takeover_audit_event(
                    task_id, "takeover_stop_failed",
                    session_id=session_id, source=str(source or "web"),
                    error="厂商遥操退出失败，模型仍保持悬停",
                )
                return {
                    "ok": False,
                    "task_id": task_id,
                    "takeover": "active",
                    "error": "厂商遥操退出失败，为避免双驱动权冲突，模型未恢复；请重试",
                }, 409
            trajectory = _srv()._takeover_trajectory_stop(task_id, "resumed_model")
            ended_at = time.time()
            active_duration_ms = (
                round(max(0.0, ended_at - float(active_at)) * 1000.0, 1)
                if active_at is not None else None
            )
            if trajectory is not None:
                _srv()._takeover_audit_event(
                    task_id, "trajectory_summary", session_id=session_id,
                    source=takeover_source, trajectory=trajectory)
            _srv()._takeover_audit_event(
                task_id, "takeover_resumed_model",
                session_id=session_id, source=str(source or "web"),
                original_source=takeover_source,
                active_duration_ms=active_duration_ms,
                # F5.2: 显式钟——会话聚合优先读（见 _takeover_audit_summary）。
                requested_at_unix_ms=(
                    int(float(requested_at_end) * 1000)
                    if requested_at_end is not None else None),
                teleop_stopped_at_unix_ms=int(teleop_stopped_at * 1000),
            )
            _takeover_reset(task_id)
        _srv()._run_meta_patch(task_id, {
            "takeover_resume": {"at": time.time(), "to": "model"},
        })
        agent_announce.announce(
            {"path": "task.takeover.returned"}, actor="operator",
            source=str(source or "web"), task_id=task_id,
        )
        print(f"[takeover] run {task_id}: 取消接管——模型无缝恢复驱动", flush=True)
        return {"ok": True, "task_id": task_id, "takeover": "resumed_model"}, 200

    if phase == "replay":
        # 第二次按钮确认当前回放位置：此刻才落 takeover sentinel，运动环
        # 抢占并交出模型控制权，随后沿原有 requested -> active 链路启动遥操。
        with _srv()._takeover_lock:
            with _srv()._state_lock:
                if (_srv()._takeover.get("task_id") != task_id
                        or _srv()._takeover.get("phase") != "replay"):
                    return {"ok": False, "takeover": "idle",
                            "error": "回放状态已变化，请刷新后重试"}, 409
                session_id = _srv()._takeover.get("session_id")
                takeover_source = _srv()._takeover.get("source")
                # Preserve the cursor in the platform's frozen measured
                # trajectory for the handoff audit.
                replay_cursor = _srv()._takeover.get("replay_cursor_index")
            _takeover_replay_axis_sender_stop()
            try:
                replay_stop = _srv()._platform_replay_control_stop("replay_confirmed")
            except Exception as exc:
                # A bounded stop RPC can fail while the motion worker is still
                # unwinding.  Keep joystick control alive in the replay phase
                # so the operator is not left with a frozen arm.
                _takeover_replay_axis_sender_start(task_id)
                return {
                    "ok": False,
                    "task_id": task_id,
                    "takeover": "replay",
                    "error": f"停止轨迹回放失败：{type(exc).__name__}: {exc}",
                }, 409
            if replay_stop.get("active") or not replay_stop.get("ok", True):
                _takeover_replay_axis_sender_start(task_id)
                return {
                    "ok": False,
                    "task_id": task_id,
                    "takeover": "replay",
                    "error": replay_stop.get("error") or "轨迹回放仍在停止，请稍后重试",
                }, 409
            follow = _srv()._platform_replay_follow(False)
            if not follow.get("ok"):
                return {"ok": False, "error": follow.get("error") or "恢复主臂跟随设置失败"}, 409
            with _srv()._state_lock:
                if (_srv()._takeover.get("task_id") == task_id
                        and _srv()._takeover.get("phase") == "replay"):
                    _srv()._takeover["replay_control_active"] = False
                    _srv()._takeover["replay_cursor_index"] = replay_stop.get(
                        "cursor_index", _srv()._takeover.get("replay_cursor_index", 0.0))
                    _srv()._takeover["replay_cursor_total"] = replay_stop.get(
                        "cursor_total", _srv()._takeover.get("replay_cursor_total", 0))
                    _srv()._takeover["replay_cursor_fraction"] = replay_stop.get(
                        "cursor_fraction", _srv()._takeover.get("replay_cursor_fraction", 0.0))
                    _srv()._takeover["replay_direction"] = replay_stop.get("direction", "")
                    _srv()._takeover["replay_speed"] = replay_stop.get("speed", 0.0)
                    _srv()._takeover["phase"] = "requested"
            try:
                with open(takeover_file, "w") as handle:
                    handle.write("takeover confirmed after replay\n")
            except OSError as exc:
                _srv()._takeover_audit_event(
                    task_id, "takeover_failed", session_id=session_id,
                    source=takeover_source, stage="replay_confirm",
                    error=f"OSError: {exc}")
                _takeover_reset(task_id)
                return {"ok": False, "error": f"接管确认失败: {exc}"}, 500
        _srv()._takeover_audit_event(
            task_id, "takeover_replay_confirmed",
            session_id=session_id, source=str(source or "web"),
            original_source=takeover_source,
            cursor_index=replay_cursor,
        )
        print(f"[takeover] run {task_id}: 已确认回放位置，开始正式交权", flush=True)
        return {"ok": True, "task_id": task_id, "takeover": "requested"}, 200
    if phase == "requested":
        # 交接进行中即反悔：撤哨兵——运动环在下一拍边界（0.2s 内）直接回模型
        # 驱动；run 线程的 START 门会复核哨兵存在，不会误启遥操。
        with _srv()._state_lock:
            session_id = _srv()._takeover.get("session_id")
            requested_at = _srv()._takeover.get("requested_at")
            takeover_source = _srv()._takeover.get("source")
        _srv()._takeover_audit_event(
            task_id, "takeover_cancelled",
            session_id=session_id, source=str(source or "web"),
            original_source=takeover_source,
            handoff_duration_ms=(
                round(max(0.0, time.time() - float(requested_at)) * 1000.0, 1)
                if requested_at is not None else None
            ),
            stage="requested",
        )
        _takeover_reset(task_id)
        print(f"[takeover] run {task_id}: 交接中取消——模型未交出机械臂", flush=True)
        return {"ok": True, "task_id": task_id, "takeover": "cancelled"}, 200

    requested_at = time.time()
    session_id = f"takeover-{uuid.uuid4().hex[:12]}"
    source = str(source or "web")
    # 以遥操启动（发车即接管，2026-09-16 定调）：发车瞬间模型还没录下
    # 任何轨迹，没有可回放的东西，也不存在「为什么此刻要接管」——回放门
    # 与接管理由门对发车自动接管一律豁免，直接 requested 交权；之后运行
    # 中操作员再按「接管」仍走完整配置流程（回放调整 / 理由必填照常）。
    start_launch = source == "start_teleop"
    replay_enabled = bool(snap.get("active_takeover_replay")) and not start_launch
    # 接管理由门控（等效 mistake「先停再输入」）——唯一驱动 = 「接管理由必填」
    # 矩阵行：开（takeover_reason_required=true）= 提交理由之前扣住
    # awaiting_reason，接管哨兵照落、机械臂立即原地悬停，但 run 线程不拉起
    # 厂商遥操，直到 /takeover/reason 收到非空理由解除扣门；关（缺省）= 弹窗
    # 根本不触发，点接管立即交权。Takeover_reason_required 不再区分 modal/
    # parallel——parallel_reason 只剩一个作用：回放开启与否 + 本开关共同决定
    # 「回放调整期并行补录面板」的入口（纯 WebUI 展示层，服务端不扣门）。
    reason_mode = (
        "parallel" if snap.get("active_takeover_parallel_reason", True) else "modal")
    # 「覆盖理由必填」矩阵 · 接管行（缺省 false）：读法统一走
    # human_interaction.reason_required（消灭历史快照 legacy True 分叉）。
    # takeover_required 记配置真值进审计；发车即接管（start_launch）只豁免
    # 扣门位 awaiting_reason——配了必填的 run 审计里仍是必填，只是发车这
    # 一次不扣。
    takeover_required = human_interaction.reason_required(snap, "takeover")
    awaiting_reason = takeover_required and not start_launch
    with _srv()._state_lock:
        _srv()._takeover["task_id"] = task_id
        _srv()._takeover["phase"] = "replay" if replay_enabled else "requested"
        _srv()._takeover["reason_mode"] = reason_mode
        _srv()._takeover["awaiting_reason"] = awaiting_reason
        _srv()._takeover["reason"] = None
        _srv()._takeover["error"] = None
        _srv()._takeover["source"] = source
        _srv()._takeover["session_id"] = session_id
        _srv()._takeover["requested_at"] = requested_at
        _srv()._takeover["pressed_at_unix_ms"] = (
            int(pressed_at_unix_ms) if pressed_at_unix_ms else None)
        _srv()._takeover["active_at"] = None
        _srv()._takeover["replay_enabled"] = replay_enabled
        _srv()._takeover["replay_cursor_ms"] = None
        _srv()._takeover["replay_earliest_ms"] = None
        _srv()._takeover["replay_latest_ms"] = None
        _srv()._takeover["replay_control_active"] = False
        _srv()._takeover["replay_cursor_index"] = 0.0
        _srv()._takeover["replay_cursor_total"] = 0
        _srv()._takeover["replay_cursor_fraction"] = 0.0
        _srv()._takeover["replay_direction"] = ""
        _srv()._takeover["replay_speed"] = 0.0
        _srv()._takeover["replay_at_earliest"] = False
        _srv()._takeover["replay_at_latest"] = False
        _srv()._takeover["replay_trajectory_point_count"] = 0
    # Publish the takeover sentinel before any potentially blocking pause/hold
    # handshake.  The watcher uses this file as its cross-process fence; writing
    # it only after the handshake allowed an in-flight AI verdict to terminate
    # the run during the small handoff window.  _takeover_reset removes it on all
    # failure/cancel paths, so this is still transactional from the caller's
    # perspective while making the physical takeover request win the race.
    try:
        with open(takeover_file, "w", encoding="utf-8") as handle:
            handle.write("takeover requested\n")
    except OSError as exc:
        _takeover_reset(task_id)
        return {"ok": False, "error": f"接管哨兵写入失败: {exc}"}, 500
    try:
        _takeover_pause_for_handoff(task_id)
        if replay_enabled:
            # Preempt any in-flight VLA chunk before issuing the first replay
            # preview; otherwise the motion controller returns RESOURCE_EXHAUSTED.
            if not _srv()._takeover_wait_for_motion_hold(takeover_ack_file):
                raise TimeoutError("等待运动环进入接管悬停超时")
            # Freeze the platform's measured trajectory and submit short action
            # chunks through the public System0 API. Cameras are independent.
            follow_result = _srv()._platform_replay_follow(True)
            if not follow_result.get("ok"):
                raise RuntimeError(
                    follow_result.get("error") or "主从回放跟随投入失败")
            with _srv()._state_lock:
                replay_speed_ratio = float(
                    _srv()._active.get("takeover_replay_speed_ratio") or
                    _srv()._TAKEOVER_REPLAY_SPEED_DEFAULT)
            control_result = _srv()._platform_replay_control_start(
                -1, max_speed_ratio=replay_speed_ratio)
            if not control_result.get("ok") or not control_result.get("active"):
                raise RuntimeError(
                    control_result.get("error") or "连续轨迹回放启动失败")
            with _srv()._state_lock:
                if _srv()._takeover.get("task_id") == task_id:
                    _srv()._takeover["replay_control_active"] = True
                    _srv()._takeover["replay_cursor_index"] = control_result[
                        "cursor_index"]
                    _srv()._takeover["replay_cursor_total"] = control_result[
                        "cursor_total"]
                    _srv()._takeover["replay_cursor_fraction"] = control_result[
                        "cursor_fraction"]
                    _srv()._takeover["replay_direction"] = control_result[
                        "direction"]
                    _srv()._takeover["replay_speed"] = control_result["speed"]
                    _srv()._takeover["replay_at_earliest"] = control_result[
                        "at_earliest"]
                    _srv()._takeover["replay_at_latest"] = control_result["at_latest"]
                    _srv()._takeover["replay_trajectory_point_count"] = control_result[
                        "trajectory_point_count"]
            _takeover_replay_axis_sender_start(task_id)
    except Exception as exc:
        _srv()._takeover_audit_event(
            task_id, "takeover_failed", session_id=session_id,
            source=source, stage="request", error=f"{type(exc).__name__}: {exc}")
        if replay_enabled:
            # Do not release the model's handoff sentinel until the local
            # replay worker and its in-flight standard action RPC have stopped.
            try:
                stopped = _srv()._platform_replay_control_stop("replay_start_failed")
                if stopped.get("active"):
                    raise RuntimeError("回放仍在执行")
            except Exception as stop_error:
                with _srv()._state_lock:
                    _srv()._takeover["phase"] = "replay"
                    _srv()._takeover["replay_control_active"] = True
                    _srv()._takeover["error"] = str(stop_error)
                return {"ok": False, "takeover": "replay",
                        "error": f"回放停止未确认，模型保持悬停：{stop_error}"}, 409
            try:
                _srv()._platform_replay_follow(False)
                with _srv()._state_lock:
                    if (_srv()._takeover.get("task_id") == task_id
                            and _srv()._takeover.get("phase") == "replay"):
                        _srv()._takeover["replay_control_active"] = False
            except Exception:
                pass
        _takeover_reset(task_id)
        return {"ok": False, "error": f"接管联动暂停失败: {exc}"}, 500
    _srv()._takeover_audit_event(
        task_id, "takeover_replay_entered" if replay_enabled else "takeover_requested", session_id=session_id,
        source=source, instruction=snap.get("active_instruction"),
        master_follow=snap.get("active_master_follow"),
        watcher_scheme=snap.get("active_watcher_scheme"),
        reason_mode=reason_mode,
        awaiting_reason=awaiting_reason,
        # F5.2: 会话聚合/回放优先读这两个显式钟（同条记录自解释）：
        # requested_at_unix_ms = 平台受理时刻；pressed_at_unix_ms = 实体键
        # 消息 header.stamp（网页入口/老固件无头戳 = None）。
        requested_at_unix_ms=int(requested_at * 1000),
        pressed_at_unix_ms=(
            int(pressed_at_unix_ms) if pressed_at_unix_ms else None),
        # 不扣门且本 run 无并行补录通道（parallel 补录面板只在「回放调整 +
        # 并行输入开」时出现）时理由恒为空——审计里显式记空串而非缺键，
        # 回放/事后审计能区分「不强制、空理由生效」与「并行待补录」。
        reason="" if (not awaiting_reason
                      and not (reason_mode == "parallel" and replay_enabled))
        else None,
        reason_required=takeover_required,
        cursor_timestamp_unix_ms=None,
    )
    print(f"[takeover] run {task_id}: "
          + ("进入轨迹回放调整——摇杆左右调整位置，再按一次按钮正式接管"
             if replay_enabled else
             "接管已请求——先填写接管理由，提交后才交权（机械臂已原地悬停）"
             if awaiting_reason else
             "接管已请求——运动环与 Watcher 联动暂停，机械臂收手后立即进入人工遥操（不等待扳机）"),
          flush=True)
    return {"ok": True, "task_id": task_id,
            "takeover": "replay" if replay_enabled else "requested",
            "awaiting_reason": awaiting_reason}, 200


def _takeover_replay_axis_payload(axis_value):
    """Accept a browser keyboard axis sample for the active replay session.

    The physical joystick callback and this HTTP endpoint share the same
    coalescing sender. The endpoint never performs motion itself; it only
    refreshes the latest axis so the platform replay worker remains the single owner of the trajectory cursor.
    System0 remains responsible for action execution and hardware guards.
    """
    try:
        axis = float(axis_value)
    except (TypeError, ValueError):
        return {"ok": False, "error": "axis must be a finite number in [-1, 1]"}, 400
    if not math.isfinite(axis) or abs(axis) > 1.0:
        return {"ok": False, "error": "axis must be a finite number in [-1, 1]"}, 400
    with _srv()._state_lock:
        task_id = _srv()._takeover.get("task_id")
        phase = _srv()._takeover.get("phase") if task_id else "idle"
    if not task_id or phase != "replay":
        return {
            "ok": False,
            "takeover": phase or "idle",
            "error": "当前不在接管回放阶段",
        }, 409
    _takeover_replay_axis_sender_update(axis, source="keyboard")
    return {
        "ok": True,
        "task_id": task_id,
        "takeover": "replay",
        "axis": axis,
    }, 200
