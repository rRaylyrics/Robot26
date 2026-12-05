#!/usr/bin/env python3
"""状态快照域（2026-09 从 server.py 平移）：

* _snapshot：100ms 轮询热读的一站式状态（活动 run、观测流序号、接管/按键/弹窗相位、
  计划与 runtime 摘要、控制面公开态）——/status、/state 与控制台各面板共用同一份构造
* _home_zone_fields：归位带实时读数（home_judge 判定 + 0.8s 缓存，避免轮询打爆 RPC）

函数体逐行未改；凡是要读 server 的模块级状态/工具/常量（_active / _state_lock /
_takeover / _takeover_button_status / _observation_stream / _plan_snapshot …）一律经
_srv() 延迟取——server 会 import 本模块，模块级反向依赖会成环；延迟取同时保住补丁
语义（测试大量 patch server._snapshot / server._stub，其余分片也一律 _srv()._snapshot()）。"""

import copy
import math
import os
import time

import home_judge
import plan as instruction_plan
from cerebellum_robot.motion_pb2 import GetStateRequest
from data_sources.run_source import active_run_source

__all__ = [
    '_home_zone_cache',
    '_home_zone_fields',
    '_snapshot',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


_home_zone_cache = {"at": 0.0, "fields": {}}


def _arm_zone(dev, tol, far):
    """单臂分带：≤容差 at_home / ≤远带 tween / 其余 far（操作台按臂分行口径）。"""
    if dev <= tol:
        return "at_home"
    if dev <= far:
        return "tween"
    return "far"


def _home_zone_fields():
    """控制台实时「归位带」状态（本 run 开了归位判断才有）：读 GetState 按
    判定口径计算、**按臂分行**分带（active_home_arms：左/右各一条 valid/
    in_band/zone/距离）——两种模式：位姿球模式（本 run 带标定球心）= 两臂
    末端位置到球心距离（cm）；关节零位模式（未标定）= 臂身电机（joint2 起，
    底座豁免）对编码器零位的最大偏差与根因电机，底座角度独立展示。
    聚合行 active_home_zone 仅在双臂读数都有效时分带（任一臂失联 = 归位
    证据不全，聚合不再按「可见最差臂」虚报 at_home——2026-10 用户定调：
    触发须双臂同时在带内，显示口径与判定同源）；worst/max_deg/pos_err_cm
    等聚合字段同为双臂有效口径。0.8s TTL 缓存——状态页轮询不会打爆
    motion RPC；未跑 run/未开开关/读失败 → 全 None。"""
    none_fields = {"active_home_zone": None, "active_home_max_deg": None,
                   "active_home_worst": None, "active_home_base_deg": None,
                   "active_home_pos_err_cm": None,
                   "active_home_pos_tol_m": None,
                   "active_home_ref": None,
                   "active_home_arms": None}
    # 活动 run 闸门与 _snapshot 同口径（instruction 非空 = 有 run 在飞）：
    # _srv()._active 从无 "busy" 键——旧写法 .get("busy") 恒 None，归位带恒「读数失败」。
    if _srv()._active["instruction"] is None or not _srv()._active.get("home_judge"):
        return none_fields
    now = time.monotonic()
    if now - _home_zone_cache["at"] < 0.8:
        return dict(_home_zone_cache["fields"])
    fields = none_fields
    try:
        stub, timeout = _srv()._stub(timeout=0.6)
        resp = stub.GetState(GetStateRequest(), timeout=timeout)
        if not getattr(resp, "error", ""):
            ref_pos = _srv()._active.get("home_judge_ref_pos") or None
            if ref_pos is not None and len(ref_pos) == home_judge.POS_REF_LEN:
                # 位姿球模式（v7）：末端位置到球心距离（cm）分带——朝向/夹爪/
                # 各关节读数不进判定，IK 散射在本空间不可见。按臂分行 + 聚合。
                pos_tol_m = float(_srv()._active.get("home_judge_pos_tol_m")
                                   or home_judge.DEFAULT_POS_TOLERANCE_M)
                far_m = max(home_judge.POS_LEAVE_FAR_MIN_M,
                             home_judge.POS_LEAVE_FAR_FACTOR * pos_tol_m)
                tol_cm = round(pos_tol_m * 100.0, 1)
                arms = []
                for side, ref in (("left", ref_pos[:3]), ("right", ref_pos[3:])):
                    err = home_judge.position_error_m(
                        list(getattr(getattr(resp, side), "end_pose", []) or ())[:3],
                        ref)
                    arms.append({
                        "side": side,
                        "valid": err is not None,
                        "in_band": (err <= pos_tol_m) if err is not None else None,
                        "zone": (_arm_zone(err, pos_tol_m, far_m)
                                 if err is not None else None),
                        "distance_cm": (round(err * 100.0, 1)
                                        if err is not None else None),
                        "tolerance_cm": tol_cm})
                valid = [a for a in arms if a["valid"]]
                fields = {**none_fields, "active_home_arms": arms,
                          "active_home_pos_tol_m": round(pos_tol_m, 3),
                          "active_home_ref": True}
                if len(valid) == 2:
                    worst = max(valid, key=lambda a: a["distance_cm"])
                    m = worst["distance_cm"] / 100.0
                    fields.update({
                        "active_home_zone": _arm_zone(m, pos_tol_m, far_m),
                        "active_home_worst": {
                            "side": worst["side"],
                            "pos_err_cm": worst["distance_cm"]},
                        "active_home_pos_err_cm": worst["distance_cm"],
                    })
            else:
                tol_deg = float(_srv()._active.get("home_judge_tolerance_deg")
                                 or home_judge.DEFAULT_TOLERANCE_DEG)
                tol_rad = math.radians(tol_deg)
                far_rad = max(math.radians(home_judge.LEAVE_FAR_MIN_DEG),
                              home_judge.LEAVE_FAR_FACTOR * tol_rad)
                left = [math.degrees(v) for v in (resp.left.joints_pos or ())]
                right = [math.degrees(v) for v in (resp.right.joints_pos or ())]
                degs = left + right
                n_left = len(left)
                arms = []
                for side, arm_degs in (("left", left), ("right", right)):
                    worst_j = None
                    try:
                        worst_j = home_judge.joints_worst_dev(
                            [math.radians(v) for v in arm_degs])
                    except Exception:
                        worst_j = None
                    if worst_j is None:
                        arms.append({"side": side, "valid": False,
                                     "in_band": None, "zone": None,
                                     "max_dev_deg": None, "worst_joint": None,
                                     "tolerance_deg": tol_deg})
                    else:
                        joint_no, dev_rad = worst_j
                        dev_deg = math.degrees(dev_rad)
                        arms.append({
                            "side": side, "valid": True,
                            "in_band": dev_rad <= tol_rad,
                            "zone": _arm_zone(dev_rad, tol_rad, far_rad),
                            "max_dev_deg": round(dev_deg, 1),
                            "worst_joint": joint_no,
                            "tolerance_deg": tol_deg})
                valid = [a for a in arms if a["valid"]]
                fields = {**none_fields, "active_home_arms": arms,
                          "active_home_base_deg": {
                              "left": round(abs(degs[0]), 1) if degs else None,
                              "right": round(abs(degs[n_left]), 1)
                                       if n_left < len(degs) else None},
                          "active_home_ref": False}
                if len(valid) == 2:
                    worst = max(valid, key=lambda a: a["max_dev_deg"])
                    fields.update({
                        "active_home_zone": worst["zone"],
                        "active_home_max_deg": worst["max_dev_deg"],
                        "active_home_worst": {
                            "side": worst["side"],
                            "joint": worst["worst_joint"],
                            "deg": worst["max_dev_deg"]},
                    })
    except Exception:
        pass
    _home_zone_cache["at"] = now
    _home_zone_cache["fields"] = dict(fields)
    return fields


def _snapshot():
    with _srv()._human_dialog_lock:
        human_dialog = dict(_srv()._human_dialog)
    with _srv()._state_lock:
        busy = _srv()._active["instruction"] is not None
        task_id = _srv()._active["task_id"]
        active_plan_path = _srv()._active.get("plan_file")
        active_plan_view = _srv()._plan_snapshot(active_plan_path)
        active_plan_doc = (
            instruction_plan.load(active_plan_path)
            if active_plan_path else None
        )
        with _srv()._takeover_button_lock:
            takeover_button = dict(_srv()._takeover_button_status)
            takeover_button["quick_trigger"] = dict(
                _srv()._takeover_button_status["quick_trigger"])
        # 「当前执行步骤」读时投影：指令清单 run 取 plan 直播里的活动步文本
        # （watcher 单写者步进、热编辑即时反映）；单指令 run 照旧回 _srv()._active
        # 启动 detail。此前 detail 只在热编辑时同步一次，watcher 推进步进
        # 后冻结在编辑时刻的文本。
        active_plan_step = (
            active_plan_view.get("active_instruction")
            if active_plan_view else None
        )
        home_active = _srv()._home_operation is not None
        home_info = getattr(_srv(), "_home_operation_info", None) or {}
        home_result = getattr(_srv(), "_home_last_result", None) or {}
        snapshot = {
            "ok": True,
            "busy": busy,
            "observation_cache": _srv()._observation_stream().stats(),
            # The pause sentinel (created by /pause, removed by /resume and at launch).
            # Only meaningful while busy — a stale one can't exist past _launch_run.
            "paused": bool(busy and task_id and os.path.exists(_srv()._sentinel_file("pause", task_id))),
            # 人工判 error 的临时悬停（/hold 或 error 记账落哨兵；取消/complete 删除）：
            # 机械臂已取消在飞 chunk、原地保持，等待判定确认或放弃。
            "human_hold": bool(busy and task_id
                              and os.path.exists(_srv()._sentinel_file("hold", task_id))),
            "active_human_dialog": (
                human_dialog if busy and human_dialog.get("task_id") == task_id else None
            ),
            "physical_button_event": _srv()._physical_button_snapshot(),
            "physical_button_events": _srv()._physical_button_events_snapshot(),
            "active_human_interaction": _srv()._human_interaction_view(busy, task_id),
            "run_slot_busy": _srv()._run_lock.locked(),
            "scene_change": (vars(_srv())['_scene_changes_controller'].status(_srv()._system0_execution_id())
                             if vars(_srv()).get('_scene_changes_controller') is not None else None),
            "zeroing": {
                "active": home_active,
                "task_type": None,
                "task_status": None,
                "started_at": home_info.get("started_at"),
                "elapsed_ms": None if home_active else home_result.get("wall_elapsed_ms"),
                "error": (str(home_result.get("error") or "")[:1200] or None)
                if not home_active and home_result.get("ok") is False else None,
            },
            "active_instruction": _srv()._active["instruction"],
            "active_task": _srv()._active["task"],
            "active_detail": active_plan_step or _srv()._active["detail"],
            "active_task_id": task_id,
            "execution_target": (source.public_target()
                                 if (source := active_run_source(_srv())) is not None else None),
            "active_source": _srv()._active["source"],
            # 数采溯源对（批次 3b）：数采操作台直播读当前 run 归属的卡片。
            "active_card_id": _srv()._active["card_id"],
            "active_operator_id": _srv()._active["operator_id"],
            "active_vla_backend": _srv()._active["vla_backend"],
            "active_vla_uri": _srv()._active["vla_uri"],
            "active_cycles": _srv()._active["cycles"],
            "active_run_mode": _srv()._active["run_mode"],
            # 运动执行方案（model | manual；manual = 人工遥操 run，厂商遥操任务活动）
            "active_execution_scheme": _srv()._active["execution_scheme"],
            "active_human_assist": bool(_srv()._active.get("human_assist")),
            # Monitor 监视方案本 run 落地值（None = 本 run 无监视）。
            "active_monitor": _srv()._active.get("monitor"),
            # 归位判断本 run 落地值（操作台直播可见），与实时归位带
            # 状态（zone/最大偏差/根因电机/底座角度——底座旋转豁免判定）。
            "active_home_judge": bool(_srv()._active.get("home_judge")),
            "active_home_judge_ref_pos": _srv()._active.get("home_judge_ref_pos"),
            "active_home_judge_pos_tol_m": _srv()._active.get("home_judge_pos_tol_m"),
            **_home_zone_fields(),
            # 失败转接管本次落地值（AI 判定确认 error 转接管流程）。
            "active_takeover_on_error": _srv()._active.get("takeover_on_error"),
            "active_home_on_stop": _srv()._active.get("home_on_stop"),
            "active_quick_takeover": _srv()._active["quick_takeover"],
            "active_master_follow": _srv()._active["master_follow"],
            "active_takeover_replay": _srv()._active.get("takeover_replay"),
            "active_home_on_stop_triggers": list(
                _srv()._active.get("home_on_stop_triggers") or []),
            # 归位判断本 run 落地的停留判定时长（秒；老服务器无键）。
            "active_home_judge_settle_s": _srv()._active.get("home_judge_settle_s"),
            # 无运动判失败本 run 落地值（2026-10；老服务器无键）。
            "active_motion_judge": bool(_srv()._active.get("motion_judge")),
            "active_motion_judge_timeout_s": _srv()._active.get(
                "motion_judge_timeout_s"),
            # 接管理由输入方式（modal = 悬停弹窗先输理由；parallel = 立即交权并行补录）
            "active_takeover_parallel_reason": _srv()._active.get(
                "takeover_parallel_reason"),
            # 「覆盖理由必填」矩阵本 run 值：接管 / 失败 / 完成 / 纠偏四行
            # （纠偏缺省 true——唯一默认必填的行；缺键语义统一走
            # human_interaction.reason_required 的矩阵缺省，不再有旧行为分叉）。
            "active_takeover_reason_required": _srv()._active.get(
                "takeover_reason_required"),
            # 接管等效判定本 run 落地值（主开关/目标）；快照给消费者与回放标识。
            "active_takeover_judge_equivalent": _srv()._active.get(
                "takeover_judge_equivalent"),
            "active_takeover_judge_equivalent_state": _srv()._active.get(
                "takeover_judge_equivalent_state"),
            "active_error_reason_required": _srv()._active.get(
                "error_reason_required"),
            "active_complete_reason_required": _srv()._active.get(
                "complete_reason_required"),
            "active_correction_reason_required": _srv()._active.get(
                "correction_reason_required"),
            # 并行理由面板的两个展示开关：静默吐司浮窗 / 识别后自动发送。
            "active_takeover_reason_toast": _srv()._active.get(
                "takeover_reason_toast"),
            "active_takeover_reason_auto_send": _srv()._active.get(
                "takeover_reason_auto_send"),
            "active_takeover_replay_speed_ratio": _srv()._active.get(
                "takeover_replay_speed_ratio"),
            # 人工接管相位（None | requested | active | failed）：模型 run 被
            # /takeover 接管后，active 时厂商遥操任务已持有机械臂驱动权。
            # （本函数已持有 _srv()._state_lock，直接内联读，不能走 helper 再取锁。）
            "takeover": (
                {
                    "phase": _srv()._takeover["phase"],
                    "error": _srv()._takeover["error"],
                    "source": _srv()._takeover.get("source"),
                    "session_id": _srv()._takeover.get("session_id"),
                    "requested_at_unix_ms": (
                        int(float(_srv()._takeover["requested_at"]) * 1000)
                        if _srv()._takeover.get("requested_at") is not None else None
                    ),
                    "active_at_unix_ms": (
                        int(float(_srv()._takeover["active_at"]) * 1000)
                        if _srv()._takeover.get("active_at") is not None else None
                    ),
                    "active_duration_ms": (
                        round(max(0.0, time.time()
                                  - float(_srv()._takeover["active_at"])) * 1000.0, 1)
                        if _srv()._takeover.get("active_at") is not None else None
                    ),
                    # modal 接管理由门：true = 正等操作员在弹窗里提交理由（交权
                    # 已就绪但遥操未拉起）；前端据此弹出理由框。
                    "reason_mode": _srv()._takeover.get("reason_mode"),
                    "awaiting_reason": bool(_srv()._takeover.get("awaiting_reason")),
                    "replay_cursor_ms": _srv()._takeover.get("replay_cursor_ms"),
                    "replay_earliest_ms": _srv()._takeover.get("replay_earliest_ms"),
                    "replay_latest_ms": _srv()._takeover.get("replay_latest_ms"),
                    "replay_control_active": _srv()._takeover.get("replay_control_active"),
                    "cursor_index": _srv()._takeover.get("replay_cursor_index"),
                    "cursor_total": _srv()._takeover.get("replay_cursor_total"),
                    "cursor_fraction": _srv()._takeover.get("replay_cursor_fraction"),
                    "direction": _srv()._takeover.get("replay_direction"),
                    "speed": _srv()._takeover.get("replay_speed"),
                    "at_earliest": _srv()._takeover.get("replay_at_earliest"),
                    "at_latest": _srv()._takeover.get("replay_at_latest"),
                    "trajectory_point_count": _srv()._takeover.get(
                        "replay_trajectory_point_count"),
                }
                if (busy and _srv()._takeover["task_id"] == task_id
                    and _srv()._takeover["phase"] != "idle")
                else None
            ),
            "takeover_button": takeover_button,
            # System 0 执行层选择（advisory 声明；连通自检走 POST /system0/selftest）
            "system0": _srv()._system0_selected_id(),
            "execution_system0": _srv()._system0_execution_id(),
            "scene": _srv()._system0_selected_scene(),
            "teleop": {
                **_srv()._rap_teleop_status(),
                "active": _srv()._teleop_state["active"],
                "task_id": _srv()._teleop_state["task_id"],
                "started_at": _srv()._teleop_state["started_at"],
            },
            "active_watcher_type": _srv()._active["watcher_type"],
            "active_watcher_scheme": _srv()._active["watcher_scheme"],
            "watcher_state": _srv()._active["watcher_state"],
            "watcher_progress": _srv()._active["watcher_progress"],
            "active_watcher_backend": _srv()._active["watcher_backend"],
            # 判定状态圈选（None = 能力全量）：人工判定页按键按它置灰。
            "active_watcher_states": _srv()._active.get("watcher_states"),
            "active_enforce_stop": _srv()._active.get("enforce_stop"),
            "active_confirm_n": _srv()._active.get("confirm_n"),
            # 分方案确认次数（建制键呈现版）：人工/人工辅助连击、Link 滑窗
            # （窗内触发次数）；None = 判定头自带默认。
            "active_human_confirm_n": _srv()._active.get("human_confirm_n"),
            "active_confirm_window": _srv()._active.get("link_confirm_window"),
            "active_link_confirm_n": _srv()._active.get("link_confirm_n"),
            "active_vla_prompt_variant": _srv()._active["prompt_variant"],
            # 单指令模式 detail 未填时 task 与 instruction 是同一文本——只报一行
            # （输入了啥就传啥），不重复拼 「Task: X + Instruction: X」。
            "active_vla_prompt": (
                f"Task: {_srv()._active['task']}\nInstruction: {_srv()._active['detail']}"
                if _srv()._active["task"] and _srv()._active["detail"]
                else _srv()._active["instruction"]
            ),
            # 指令清单（§4.2）：子步进度直播（None = 单指令 run）
            "active_plan": active_plan_view,
            # Runtime queue control hints.  ``plan_editable`` is false for an
            # old in-flight run that predates the one-step Plan carrier.
            "active_plan_revision": (
                instruction_plan.revision(active_plan_doc)
                if active_plan_doc is not None else None
            ),
            "plan_editable": bool(
                busy and task_id and active_plan_doc is not None
            ),
            "active_runtime_revision": _srv()._active.get("runtime_revision"),
            "active_runtime_overrides": _srv()._control_public(
                copy.deepcopy(_srv()._active.get("runtime_overrides"))
            ) if _srv()._active.get("runtime_overrides") is not None else None,
            "runtime_editable": bool(
                busy and task_id and _srv()._active.get("runtime_file")
            ),
            "started_at": _srv()._active["started_at"],
            # 录制计时（操作台相机头的大号绿色计时器）：run 进行中 = 数据包
            # 录制进行中（回放包 per-run 默认开）；active_record_video = 本 run
            # 勾选「录制视频」与否（视频媒体那一路；老服务器无此键）。
            "active_recording": bool(busy and task_id),
            "active_record_video": (
                bool(_srv()._active.get("record_video")) if busy else None),
            # 本 run 勾了「跳过任务暂停」与否：勾了 → 暂停期间不计入录制时长
            # （收尾 mp4 的裁剪口径见 replay_timeline._pause_windows；操作台
            # 计时器按同一口径冻结）。老服务器无此键 → WebUI 视为关。
            "active_record_skip_pause": (
                bool((_srv()._active.get("record_skip") or {}).get("pause"))
                if busy else None),
            "startup_state": _srv()._active.get("startup_state"),
            "startup_error": _srv()._active.get("startup_error"),
            "startup_ready_at": _srv()._active.get("startup_ready_at"),
        }
    # Pause/resume hold the runtime registry before taking _state_lock. Release
    # _state_lock before reading the registry to avoid the reverse lock order.
    snapshot["runtime"] = _srv()._runtime_snapshot_payload(task_id) if task_id else None
    # This is a local registry snapshot; status polling never reads RAP.
    import recording_clock
    snapshot["recording_clock"] = recording_clock.snapshot(task_id) if task_id else None
    return snapshot
