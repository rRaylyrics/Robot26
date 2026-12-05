#!/usr/bin/env python3
"""接管审计域（2026-09 从 server.py 平移）：

* 审计事件：takeover.jsonl 的逐条追加（谁/何时切换、理由、终局）
* 轨迹采样：接管期间 10 Hz 读 motion GetState，记从臂实际轨迹与夹爪行程
* 审计汇总：/takeover 与复盘读的会话摘要（start/active/end 相位 + 轨迹统计）

函数体逐行未改；凡是要读 server 的模块级状态/工具/常量（_takeover_recorders /
_takeover_audit_lock / _TAKEOVER_AUDIT_HZ / _run_dir / _arm_dict …）一律经 _srv()
延迟取——server 会 import 本模块，模块级反向依赖会成环；延迟取同时保住这些
名字的 patch 语义（例如测试 patch server.RUNS_ROOT 来改跑目录）。"""

import json
import math
import os
import threading
import time

import motion_client
from cerebellum_robot.motion_pb2 import GetStateRequest

__all__ = [
    '_takeover_audit_event',
    '_takeover_trajectory_write',
    '_takeover_trajectory_start',
    '_takeover_trajectory_stop',
    '_takeover_audit_summary',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _takeover_audit_event(task_id: str, event: str, **fields) -> dict:
    """Append one durable per-run takeover event and return the written record."""
    now = time.time()
    record = {
        "schema_version": 1,
        "timestamp_unix_ms": int(now * 1000),
        "task_id": task_id,
        "event": str(event),
        **fields,
    }
    try:
        os.makedirs(_srv()._run_dir(task_id), exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _srv()._takeover_audit_lock:
            with open(_srv()._run_file(task_id, "takeover.jsonl"), "a",
                      encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
    except OSError as exc:
        print(f"[takeover-audit] run {task_id}: event write failed: {exc}",
              flush=True)
    return record


def _takeover_trajectory_write(task_id: str, record: dict) -> None:
    """Append one actual-state sample/marker to the takeover trajectory stream."""
    try:
        os.makedirs(_srv()._run_dir(task_id), exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _srv()._takeover_audit_lock:
            with open(_srv()._run_file(task_id, "takeover_trajectory.jsonl"), "a",
                      encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
    except OSError as exc:
        print(f"[takeover-audit] run {task_id}: trajectory write failed: {exc}",
              flush=True)


def _takeover_trajectory_start(task_id: str, session_id: str,
                               source: str | None) -> None:
    """Start sampling actual slave-arm feedback for one active takeover session."""
    with _srv()._takeover_recorders_lock:
        if task_id in _srv()._takeover_recorders:
            return
        stop_event = threading.Event()
        stats = {
            "task_id": task_id,
            "session_id": session_id,
            "source": source,
            "started_at": time.time(),
            "sample_count": 0,
            "error_count": 0,
            "left_path_m": 0.0,
            "right_path_m": 0.0,
            "left_gripper_min": None,
            "left_gripper_max": None,
            "right_gripper_min": None,
            "right_gripper_max": None,
            "stop_reason": "stopped",
        }

        def run() -> None:
            period_s = 1.0 / _srv()._TAKEOVER_AUDIT_HZ
            started_mono = time.monotonic()
            next_sample = started_mono
            previous_xyz: dict[str, list[float]] = {}
            # 【卡顿修复(2026-08 审计)】轨迹采样线程此前每个接管会话
            # insecure_channel() 建一条新连接、会话结束 close——操作员反复
            # 接管/回放就反复建连拆连，正是仓库实测会拖垮发送方的反模式
            # （见 motion_client 模块头）。改用 motion_client 进程级常驻
            # stub；会话结束不再 close：该通道与平台热路径共享，生命周期由
            # motion_client 统一管理。采样失败仍按单样本记账，不重建通道。
            stub = motion_client.stub(_srv().CEREBELLUM_MOTION_ADDR)
            _takeover_trajectory_write(task_id, {
                "schema_version": 1,
                "timestamp_unix_ms": int(stats["started_at"] * 1000),
                "task_id": task_id,
                "session_id": session_id,
                "event": "trajectory_start",
                "source": source,
                "sample_hz": _srv()._TAKEOVER_AUDIT_HZ,
            })
            while not stop_event.is_set():
                try:
                    rs = stub.GetState(
                        GetStateRequest(), timeout=max(0.2, period_s * 2.0))
                    now = time.time()
                    arms = {"left": _srv()._arm_dict(rs.left),
                            "right": _srv()._arm_dict(rs.right)}
                    for side, arm in arms.items():
                        xyz = [float(value) for value in arm["end_pose"][:3]]
                        previous = previous_xyz.get(side)
                        if previous is not None and len(xyz) == 3:
                            stats[f"{side}_path_m"] += math.sqrt(sum(
                                (current - old) ** 2
                                for current, old in zip(xyz, previous)))
                        previous_xyz[side] = xyz
                        grip = float(arm["gripper"])
                        minimum = f"{side}_gripper_min"
                        maximum = f"{side}_gripper_max"
                        stats[minimum] = grip if stats[minimum] is None \
                            else min(stats[minimum], grip)
                        stats[maximum] = grip if stats[maximum] is None \
                            else max(stats[maximum], grip)
                    stats["sample_count"] += 1
                    _takeover_trajectory_write(task_id, {
                        "schema_version": 1,
                        "timestamp_unix_ms": int(now * 1000),
                        "robot_timestamp_unix_ms": int(rs.timestamp_unix_ms),
                        "elapsed_ms": round(
                            (time.monotonic() - started_mono) * 1000.0, 1),
                        "task_id": task_id,
                        "session_id": session_id,
                        "event": "state_sample",
                        "backend": rs.backend,
                        "left": arms["left"],
                        "right": arms["right"],
                    })
                except Exception as exc:  # one bad sample must not stop audit
                    stats["error_count"] += 1
                    _takeover_trajectory_write(task_id, {
                        "schema_version": 1,
                        "timestamp_unix_ms": int(time.time() * 1000),
                        "task_id": task_id,
                        "session_id": session_id,
                        "event": "sample_error",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                next_sample += period_s
                stop_event.wait(max(0.0, next_sample - time.monotonic()))

        thread = threading.Thread(
            target=run, name=f"takeover-audit-{task_id}", daemon=True)
        _srv()._takeover_recorders[task_id] = {
            "stop": stop_event,
            "thread": thread,
            "stats": stats,
        }
        thread.start()


def _takeover_trajectory_stop(task_id: str, reason: str) -> dict | None:
    """Stop a task's sampler, persist its summary, and return that summary."""
    with _srv()._takeover_recorders_lock:
        recorder = _srv()._takeover_recorders.pop(task_id, None)
    if recorder is None:
        return None
    stats = recorder["stats"]
    stats["stop_reason"] = str(reason)
    recorder["stop"].set()
    recorder["thread"].join(timeout=2.0)
    ended_at = time.time()
    summary = {
        "session_id": stats["session_id"],
        "source": stats["source"],
        "started_at_unix_ms": int(stats["started_at"] * 1000),
        "ended_at_unix_ms": int(ended_at * 1000),
        "duration_ms": round((ended_at - stats["started_at"]) * 1000.0, 1),
        "sample_hz": _srv()._TAKEOVER_AUDIT_HZ,
        "sample_count": stats["sample_count"],
        "error_count": stats["error_count"],
        "left_path_m": round(stats["left_path_m"], 6),
        "right_path_m": round(stats["right_path_m"], 6),
        "left_gripper_min": stats["left_gripper_min"],
        "left_gripper_max": stats["left_gripper_max"],
        "right_gripper_min": stats["right_gripper_min"],
        "right_gripper_max": stats["right_gripper_max"],
        "reason": str(reason),
    }
    _takeover_trajectory_write(task_id, {
        "schema_version": 1,
        "timestamp_unix_ms": int(ended_at * 1000),
        "task_id": task_id,
        "event": "trajectory_end",
        **summary,
    })
    return summary


def _takeover_audit_summary(task_id: str) -> dict:
    """Build a compact package/run summary from the durable event stream."""
    sessions: dict[str, dict] = {}
    event_count = 0
    try:
        with open(_srv()._run_file(task_id, "takeover.jsonl"),
                  encoding="utf-8") as handle:
            for raw in handle:
                try:
                    event = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                event_count += 1
                session_id = event.get("session_id")
                if not session_id:
                    continue
                session = sessions.setdefault(session_id, {
                    "session_id": session_id,
                    "source": event.get("source"),
                    "requested_at_unix_ms": None,
                    "pressed_at_unix_ms": None,
                    "active_at_unix_ms": None,
                    "ended_at_unix_ms": None,
                    "active_duration_ms": None,
                    "result": None,
                    "trajectory": None,
                })
                name = event.get("event")
                if name in {"takeover_requested", "takeover_replay_entered"}:
                    # F5.2: 优先事件内显式钟（requested_at_unix_ms），旧档
                    # 退事件写盘 ts——两者同刻写就，语义等价。
                    session["requested_at_unix_ms"] = event.get(
                        "requested_at_unix_ms") or event.get(
                            "timestamp_unix_ms")
                    session["pressed_at_unix_ms"] = event.get(
                        "pressed_at_unix_ms")
                elif name == "takeover_active":
                    session["active_at_unix_ms"] = event.get(
                        "timestamp_unix_ms")
                elif name == "trajectory_summary":
                    session["trajectory"] = event.get("trajectory")
                elif name in {
                    "takeover_resumed_model", "takeover_cancelled",
                    "takeover_failed", "takeover_run_ended",
                }:
                    # 终点优先遥操物理停止钟（早于事件落盘），旧档退写盘 ts。
                    session["ended_at_unix_ms"] = event.get(
                        "teleop_stopped_at_unix_ms") or event.get(
                            "timestamp_unix_ms")
                    session["active_duration_ms"] = event.get(
                        "active_duration_ms")
                    session["result"] = name
    except OSError:
        pass
    completed = list(sessions.values())
    return {
        "event_count": event_count,
        "session_count": len(completed),
        "active_duration_ms": round(sum(
            float(item.get("active_duration_ms") or 0.0)
            for item in completed), 1),
        "sessions": completed,
    }
