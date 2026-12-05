"""Shared task admission for Python ClientRuntime and HTTP routes.

The caller holds the control guard. Validation, the run lock, System0 binding,
recording, startup acknowledgement and failure cleanup are retained from main.
"""
from system0_devices import execution_id
import copy
import dataclasses
import os
import time
import urllib.parse
import uuid
import agent_watcher
import perf_timeline
import brain_vision
from run_request import RequestError, parse_run_request
from execution.gateway import ControlError
from domains.run_launch import RunAdmissionCancelled


def _srv():
    import sys
    return sys.modules['server']


def _restart_terminal_simulation(srv, machine_id, profile, address, source, cancelled):
    """New tasks may restart a completed declared simulation, never an active episode.

    Native generic profiles can be classified as input; the RAP device tree
    and explicit environment read/reset declarations are authoritative here.
    The reset uses the ordinary gateway with the admitted source/episode pin.
    """
    descriptor=profile.get('descriptor') or {}
    if not any(d.get('type')=='simulation' for d in descriptor.get('rap_devices') or []):
        return None
    declared={(c.get('instance_id'),c.get('capability'),(c.get('definition') or {}).get('access'))
              for c in descriptor.get('rap_capabilities') or []}
    if not {('environment','state','read'),('environment','reset','write')} <= declared:
        return None
    import motion_client
    transport=motion_client.stub_raw(address)
    state=transport.env_read('GetState')
    if state.get('done') is not True and state.get('terminated') is not True and state.get('truncated') is not True:
        return None
    episode=state.get('episode_id')
    if not isinstance(episode,str) or not episode: raise ValueError('terminal simulation has no episode identity')
    if cancelled(): raise RunAdmissionCancelled('任务受理被停止请求取消')
    options = {'interactive': True, 'expected_episode_id': episode}
    srv._reset_simulation_before_run(machine_id, motion_addr=address, profile=profile,
                                     execution_source=source, **options)
    after=transport.env_read('GetState')
    new_episode=after.get('episode_id')
    if (not isinstance(new_episode,str) or not new_episode or new_episode==episode
            or any(after.get(flag) is True for flag in ('done','terminated','truncated'))):
        raise ValueError('simulation reset did not confirm a new active episode')
    return {'reason':'terminal_episode','previous_episode_id':episode,'episode_id':after.get('episode_id')}


def _native_model_contract_error(profile, vla_option) -> str:
    from data_sources.model_contract import model_contract_error
    return model_contract_error((profile or {}).get('descriptor') or {}, vla_option)


def _native_vla_contract_error(profile) -> str:
    """Reuse the existing follow_trajectory contract rules.

    No new numeric limits and no ``trajectory.target_groups`` requirement: the
    non-RTC VLA wire sends two declared 7-D ``follow_trajectory`` targets in one
    batch.  A profile that only declares ``move_eef`` is genuinely missing the
    VLA action contract and must not be silently aliased.
    """
    from data_sources.vla_negotiation import trajectory_contract_error
    return trajectory_contract_error((profile or {}).get('descriptor') or {})


def _submit_run_unlocked(req, *, timing_started_ns=None, timing_request_id=None,
                         admission_check=None, cancelled=None, settings_snapshot=None,
                         fast_accept=False, registered_target=None):
    # Resolve the next-task mode once. A healthy native target is independent
    # of a stale legacy pairing/settings anchor; invalid native mode fails closed.
    native_default_id = registered_target.machine_id if registered_target is not None else None
    native_getter = getattr(_srv(), "_native_context_default_machine_id", None)
    if registered_target is None and callable(native_getter):
        try:
            native_default_id = native_getter()
        except Exception as exc:
            return ({"ok": False, "accepted": False,
                     "code": str(getattr(exc, "code", "invalid_native_context")),
                     "error": str(exc)}, int(getattr(exc, "status", 503) or 503))
    selection_error = str(
        getattr(_srv(), "SYSTEM0_SELECTION_ERROR", "") or "").strip()
    if selection_error and not native_default_id:
        # A stale provider selection must never fall through to the env/default
        # endpoint.  Reject before parsing, locking, teleop or any RPC; the
        # read/Web surface still exposes the selected id and this error.
        return ({
            "ok": False,
            "accepted": False,
            "code": "system0_selection_invalid",
            "error": (
                "System0 选择已失效，已拒绝发车；请在 /system0 显式重选："
                + selection_error),
        }, 409)
    if timing_started_ns is None:
        timing_started_ns = perf_timeline.now_ns()
    # 校验段可以往这里追加「不阻断发车、但必须在受理回执里看见」的告警
    # （目前只有判定模型密钥缺失——否则要等 watcher 连续 401 才发现）。
    run_warnings: list = []
    if isinstance(req, dict):
        req.setdefault("_run_warnings", run_warnings)
    explicit_action_backend = isinstance(req, dict) and bool(str(req.get("vla_backend") or "").strip())
    settings = _srv()._settings_snapshot() if settings_snapshot is None else settings_snapshot
    parsed = parse_run_request(req, settings)
    if isinstance(parsed, RequestError):
        return (parsed.body, parsed.status)
    expected_executor = req.get("expected_execution_system0")
    if "expected_execution_system0" in req and (
            not isinstance(expected_executor, str) or not expected_executor.strip()):
        return ({"ok": False, "accepted": False,
                 "error": "expected_execution_system0 must be a non-empty string"}, 400)
    spec = parsed
    if (spec.req.get("vlm_base_url") == brain_vision.BRAIN_VISION_URL
            or spec.monitor_vlm_base_url == brain_vision.BRAIN_VISION_URL):
        error = brain_vision.readiness_error()
        if error:
            return ({"ok": False, "accepted": False, "code": "brain_vision_unavailable",
                     "error": error}, 503)
    # 验证段产出的局部名就地解包（RunSpec 字段名与旧局部名一一对应）——下方
    # 拿锁/预检/遥操/录制/发射/收尾代码保持拆分前的变量名与行为，零改写。
    # req 换绑为三态合并后的 effective 请求（含 watcher 参数提升），发射参数里
    # 按请求原语义读取的字段（cycles/vlm_*/thinking* 等）继续从这里取。
    req = spec.req
    source = spec.source
    instruction = spec.instruction
    task = spec.task
    detail = spec.detail
    instructions = spec.instructions
    step_mail = spec.step_mail
    effective_instruction = spec.effective_instruction
    grounding_id = spec.grounding_id
    grounding_path = spec.grounding_path
    memory_scope = spec.memory_scope
    group_id = spec.group_id
    group_name = spec.group_name
    card_id = spec.card_id
    operator_id = spec.operator_id
    run_mode = spec.run_mode
    execution_scheme = spec.execution_scheme
    if execution_scheme == "observe":
        # Admission is the final authority: observation cannot initiate any
        # hardware-driving session, even when secondary defaults were enabled.
        run_mode = "watcher"
        home_on_stop = False
        master_follow = False
        takeover_replay = False
        quick_takeover = False
        start_teleop = False
        spec = dataclasses.replace(
            spec, run_mode=run_mode, home_on_stop=False, master_follow=False,
            takeover_replay=False, quick_takeover=False, start_teleop=False)
    else:
        home_on_stop = spec.home_on_stop
        master_follow = spec.master_follow
        takeover_replay = spec.takeover_replay
        quick_takeover = spec.quick_takeover
        start_teleop = spec.start_teleop
    human_assist = spec.human_assist
    home_judge_enabled = spec.home_judge
    home_judge_tolerance_deg = spec.home_judge_tolerance_deg
    home_judge_ref_pos = spec.home_judge_ref_pos
    home_judge_pos_tol_m = spec.home_judge_pos_tol_m
    home_judge_settle_s = spec.home_judge_settle_s
    motion_judge_enabled = spec.motion_judge
    motion_judge_timeout_s = spec.motion_judge_timeout_s
    takeover_on_error = spec.takeover_on_error
    home_on_stop_triggers = spec.home_on_stop_triggers
    takeover_replay_speed_ratio = spec.takeover_replay_speed_ratio
    takeover_parallel_reason = spec.takeover_parallel_reason
    takeover_reason_required = spec.takeover_reason_required
    takeover_judge_equivalent = spec.takeover_judge_equivalent
    takeover_judge_equivalent_state = spec.takeover_judge_equivalent_state
    error_reason_required = spec.error_reason_required
    complete_reason_required = spec.complete_reason_required
    correction_reason_required = spec.correction_reason_required
    # These two presentation preferences were removed from RunSpec when
    # the reason dialog settings moved to the WebUI-only judge preferences.
    # Keep the legacy launch fields at their historical defaults so a
    # server built from a newer run_request.py remains wire-compatible with
    # this handler (and, importantly, still returns a JSON response instead
    # of dropping the /run connection with AttributeError).
    takeover_reason_toast = getattr(spec, "takeover_reason_toast", True)
    takeover_reason_auto_send = getattr(spec, "takeover_reason_auto_send", True)
    watcher_scheme = spec.watcher_scheme
    watcher_type = spec.watcher_type
    watcher_backend = spec.watcher_backend
    watcher_descriptor = spec.watcher_descriptor
    watcher_params = spec.watcher_params
    watcher_states = spec.watcher_states
    judge_initial_frame = spec.judge_initial_frame
    mid_lane_on = spec.mid_lane_on
    long_lane_on = spec.long_lane_on
    long_memory_bridge = spec.long_memory_bridge
    long_memory_builtin = spec.long_memory_builtin
    correction = spec.correction
    mistake_confirm_n = spec.mistake_confirm_n
    correction_cycles = spec.correction_cycles
    max_corrections_per_step = spec.max_corrections_per_step
    vla_backend = spec.vla_backend
    vla_timeout_s = spec.vla_timeout_s
    judge_interval_s = spec.judge_interval_s
    mid_term_s = spec.mid_term_s
    long_term_midterms = spec.long_term_midterms
    confirm_n = spec.confirm_n
    # 分方案确认次数（建制键；0 = 落 confirm_n 兜底 → 判定头自带默认）
    human_confirm_n = spec.human_confirm_n
    link_confirm_n = spec.link_confirm_n
    link_confirm_window = spec.link_confirm_window
    grounding_prompt = spec.grounding_prompt
    grounding_threshold = spec.grounding_threshold
    rtc = spec.rtc

    # task_id 提前到拒绝闸之前：拒绝也要有身份可回执（2026-09-15 用户定调，
    # Agent 下发的任务被拒若沉默，大脑只能等超时）。
    task_id = str(req.get("task_id") or f"run-{uuid.uuid4().hex[:12]}")
    agent_receipt = None
    agent_credential_path = None
    # Capture the stop epoch at the admission boundary.  A stop after this
    # point invalidates this attempt; a stop before it is already reflected
    # here and cannot cancel a later, unrelated launch.
    with _srv()._state_lock:
        admission_epoch = _srv()._stop_epoch
    # Single-motion: reject if a run is active.
    if not _srv()._run_lock.acquire(blocking=False):
        _reply = ({**_srv()._snapshot(), 'error': 'busy: a task is already running'}, 409)
        _srv()._send_reject_notice(
            str(req.get("brain_url") or ""), str(req.get("brain_id") or ""),
            task_id, spec.instruction,
            "busy: a task is already running",
            "（小脑回执）任务被拒绝：已有任务在执行（busy），本次未发车。"
            "待当前任务结束后重试。",
            "rejected_busy",
            card_id=str(req.get("card_id") or ""),
            operator_id=str(req.get("operator_id") or ""))
        return _reply
    # Close the acquire/capture race: /stop may have landed between the
    # epoch capture above and this run-lock acquisition.  Release the slot
    # immediately and let the caller retry with a fresh epoch.
    with _srv()._state_lock:
        if _srv()._stop_epoch != admission_epoch:
            _srv()._release_run_lock()
            return ({"ok": False, "accepted": False, "task_id": task_id,
                     "error": "任务受理被停止请求取消",
                     "code": "admission_cancelled"}, 409)
    if registered_target is None:
        selected_system0 = _srv()._system0_selected_id()
        # The selected System0 is the control/master entry; the run drives the
        # configured slave/execution endpoint, which may be a different machine.
        system0_state = getattr(_srv(), "_system0", {}) or {}
        execution_system0 = execution_id(system0_state, selected_system0)
        execution_system0_profile = copy.deepcopy(_srv().SYSTEM0_BY_ID.get(execution_system0) or {})

    # P3a admission pin.  The native next-task selection is resolved exactly
    # once here; the public pin is recorded before any reservation.  A legacy
    # context (default None) or no getter keeps the historical path byte-for-byte.
    native_target = registered_target
    native_fields: dict = {}
    if native_default_id:
        from data_sources.registered_targets import (
            RegisteredTargetError,
            public_pin,
            public_target,
            resolve_registered_target,
        )
        try:
            if native_target is None:
                native_target = resolve_registered_target(_srv().SYSTEM0_REGISTRY, native_default_id)
        except RegisteredTargetError as exc:
            _srv()._release_run_lock()
            return ({
                "ok": False, "accepted": False, "task_id": task_id,
                "code": exc.code, "error": exc.message,
            }, exc.status)
        native_fields = {
            "target": dict(public_target(native_target)),
            "pin": dict(public_pin(native_target)),
        }
        execution_system0 = native_target.machine_id
        execution_system0_profile = native_target.profile_copy()
    # Device selection and run admission share the run lock. Compare only
    # after resolving the final target, before dispatch or recording.
    if expected_executor is not None and execution_system0 != expected_executor:
        _srv()._release_run_lock()
        return ({"ok": False, "accepted": False, "task_id": task_id,
                 "code": "execution_device_changed",
                 "error": "执行设备已更改，请重新确认卡片设备配置。"}, 409)
    if native_target is not None:
        if execution_scheme == "model" and run_mode != "watcher":
            contract_error = _native_vla_contract_error(native_target.profile)
            if contract_error:
                _srv()._release_run_lock()
                return ({
                    "ok": False, "accepted": False, "task_id": task_id,
                    "code": "native_profile_incompatible",
                    "error": contract_error, **native_fields,
                }, 409)
        try:
            _srv()._run_meta_patch(task_id, {
                "target": native_fields["target"],
                "target_pin": native_fields["pin"],
            })
        except Exception:  # noqa: BLE001 - run dir may not exist yet
            pass
    import trajectory_replay
    error = None
    if not execution_system0:
        error = (409, "未选择从端，无法启动执行任务")
    elif _srv()._home_operation is not None:
        error = (409, "关节回零中，完成后可运行；如需连续启停，请将结束动作设为保位")
    elif _srv()._teleop_state.get("active"):
        error = (409, "请先结束当前 RAP 遥操作会话")
    elif trajectory_replay.is_busy():
        error = (409, "上一段回放尚未释放运动控制权")
    elif execution_system0_profile.get("discovery_error") or (native_target is None and execution_system0 in _srv().SYSTEM0_REGISTRY.errors):
        error = (503, "System0 discovery unavailable; activate a healthy adapter first")
    elif req.get("recording") and not execution_system0_profile.get("recording_available"):
        error = (400, "当前 System0 不支持平台视频录制")
    elif takeover_replay and not execution_system0_profile.get("takeover_replay_available"):
        error = (400, "当前 System0 不支持接管轨迹回放")
    admitted_vla_option = None
    if not error and execution_scheme == "model" and run_mode != "watcher":
        profile_args = ({"profile": execution_system0_profile} if native_target is not None else {})
        compatibility = _srv()._system0_vla_compatibility(execution_system0, **profile_args)
        requested_model = str(vla_backend or '').strip().lower()
        if not explicit_action_backend:
            profile_args["use_compatible_default"] = True
        resolved_model = _srv()._system0_vla_backend(execution_system0, requested_model or None, **profile_args)
        if resolved_model:
            requested_model = resolved_model
            vla_backend = resolved_model
        rejected = next((r for r in compatibility if r['backend_id'] == requested_model and not r['compatible']), None)
        if rejected is not None:
            _srv()._release_run_lock()
            return ({'ok':False, 'code':'vla_contract_incompatible', 'error':rejected['summary'],
                     'vla_compatibility':compatibility}, 409)
        vla_backend = resolved_model
        if not vla_backend:
            _srv()._release_run_lock()
            detail = '；'.join(f"{r['label']}：{r['summary']}" for r in compatibility)
            return ({'ok':False, 'code':'vla_contract_incompatible',
                     'error':detail or '尚未注册 VLA 模型，请先声明模型的输入和输出契约。',
                     'vla_compatibility':compatibility}, 409)
        elif native_target is not None:
            from data_sources.vla_registry import vla_backends
            option = vla_backends()['by_id'].get(vla_backend)
            if option is None:
                error = (409, "当前 System0 没有兼容的 VLA 后端")
            else:
                from cerebellum_robot.vla_profile import observation_references
                if observation_references(option):
                    from data_sources.vla_negotiation import negotiate
                    admitted_vla_option, decision = negotiate(
                        native_target.profile.get("descriptor") or {}, option)
                    if not decision["compatible"]:
                        error = (409, decision["summary"])
                else:
                    contract_error = _native_model_contract_error(native_target.profile, option)
                    if contract_error:
                        error = (409, contract_error)
    if error:
        _srv()._release_run_lock()
        return ({"ok": False, "error": error[1]}, error[0])
    try:
        execution_motion_addr = str(
            (native_target.endpoints["rap_addr"] if native_target is not None else
             _srv()._system0_motion_addr(execution_system0)) or "").strip()
        if not execution_motion_addr:
            raise ValueError("no selected RAP execution endpoint")
        execution_media_stream_base = (native_target.endpoints.get("media", "")
            if native_target is not None else
            execution_system0_profile.get("media_stream_base")
            or _srv()._system0_media_stream_base(execution_system0))
        from data_sources.run_source import RunSource, vla_pose_frame
        execution_source = RunSource.capture(
            task_id=task_id, machine_id=execution_system0,
            motion_addr=execution_motion_addr, media_stream_base=execution_media_stream_base,
            profile=execution_system0_profile)
        if execution_scheme == "model" and run_mode != "watcher":
            vla_pose_frame(execution_source)
    except Exception as exc:
        _srv()._release_run_lock()
        return ({"ok": False, "code": "execution_source_unavailable",
                 "error": str(exc)}, 503)
    if execution_scheme == "manual" or start_teleop:
        # The selected RAP pair and its pinned execution source determine
        # teleoperation support. Checking a single profile's legacy flag
        # would reject a valid native or split pair before planning.
        try:
            _srv()._rap_control_plan(execution_source=execution_source)
        except Exception as exc:
            _srv()._release_run_lock()
            return ({"ok": False, "accepted": False, "task_id": task_id,
                     "code": "teleop_pair_incompatible",
                     "error": f"当前主从组合无法规划人工遥操：{exc}"}, 400)
    replay_contract = execution_system0_profile.get("native_replay_contract") if takeover_replay else None
    if replay_contract is not None:
        try:
            _srv()._rap_control_plan(follow=True, execution_source=execution_source)
        except Exception as exc:
            _srv()._release_run_lock()
            return ({"ok": False, "accepted": False, "task_id": task_id,
                     "code": "takeover_replay_pair_incompatible",
                     "error": f"当前主从组合无法规划接管回放：{exc}"}, 400)
    if not execution_system0_profile.get("joint_zero_available"):
        home_on_stop = False
        home_judge_enabled = False
    episode_restart = None
    if admission_check is not None:
        from domains.agent_run_planner import PlanningError

        try:
            admission_check(execution_source)
        except PlanningError as exc:
            _srv()._release_run_lock()
            return {"ok": False, "code": exc.code, "error": str(exc),
                    "agent_admission_rejected": True}, exc.status
        except Exception:
            _srv()._release_run_lock()
            return {"ok": False, "code": "scene_check_failed",
                    "error": "Could not verify the admitted scene"}, 503
        # The goal planner has pinned the active episode. A pre-launch reset
        # would invalidate the images used to produce this plan.
    elif execution_system0_profile.get("reset_before_run") and run_mode != "watcher":
        try:
            _srv()._reset_simulation_before_run(
                execution_system0, motion_addr=execution_motion_addr,
                profile=execution_system0_profile, execution_source=execution_source,
                interactive=execution_scheme == 'model')
        except Exception as exc:
            _srv()._release_run_lock()
            return ({"ok": False, "error": f"仿真场景重置失败: {exc}"}, 503)
    elif execution_scheme == 'model' and run_mode != 'watcher':
        try:
            def admission_cancelled():
                with _srv()._state_lock:
                    return _srv()._stop_epoch != admission_epoch
            episode_restart=_restart_terminal_simulation(_srv(),execution_system0,
                execution_system0_profile,execution_motion_addr,execution_source,admission_cancelled)
        except RunAdmissionCancelled as exc:
            _srv()._release_run_lock()
            return ({'ok':False,'error':str(exc),'code':'admission_cancelled'},409)
        except Exception as exc:
            _srv()._release_run_lock()
            return ({'ok':False,'error':f'仿真状态检查或新轮次启动失败: {exc}',
                     'code':'simulation_episode_unavailable'},503)
    # Preflight while holding the lock: launching here would spawn a VLA loop whose
    # first execute_action_chunk dies when the robot-state link is stale. Refuse fast
    # and legibly instead of booking an 8 s dummy run that mails a bogus incomplete.
    try:
        _srv()._preflight_robot_state(motion_addr=execution_motion_addr)
    except Exception as exc:
        _srv()._release_run_lock()
        error_text = (f"机器人状态预检失败（GetState）: "
                      f"{type(exc).__name__}: {exc}")
        _reply = ({'ok': False, 'error': error_text, 'hint': '机械臂状态流未在刷新（SDK 端无近期 end_pose）。确认机械臂已上电/使能；必要时重启厂商控制链后重试。'}, 503)
        # 拒绝回执（2026-09-15）：状态轮询失败 = 不能发车（上面已 503），且
        # 必须把情况回报出去——Agent 任务回大脑；网页调试任务落 outbox 自留
        # （操作台「机器人状态」卡此刻同屏显示「状态轮询失败」徽章）。
        _srv()._send_reject_notice(
            str(req.get("brain_url") or ""), str(req.get("brain_id") or ""),
            task_id, spec.instruction, error_text,
            "（小脑回执）任务被拒绝：机器人状态轮询失败（操作台「机器人状态」"
            "卡同屏可见「状态轮询失败」），本次未发车。请确认机械臂已上电/使能、"
            "厂商控制链正常，恢复后重试。",
            "rejected_state_poll",
            card_id=str(req.get("card_id") or ""),
            operator_id=str(req.get("operator_id") or ""))
        return _reply
    master_follow_applied = None
    follow_config = None
    if master_follow and execution_scheme == "model" and run_mode != "watcher":
        try:
            import motion_client
            from cerebellum_robot.rap_control import with_follow_reference
            follow_config = with_follow_reference(
                _srv()._rap_control_plan(follow=True, execution_source=execution_source),
                motion_client.stub_raw)
            master_follow_applied = True
        except Exception as exc:
            _srv()._release_run_lock()
            return {"ok": False, "error": str(exc)}, 400
    if execution_scheme == "manual":
        # Manual teleop dispatches a physical session before recording/launch.
        # Check the epoch immediately before that dispatch; never hold the
        # state lock across the hardware RPC.
        with _srv()._state_lock:
            if _srv()._stop_epoch != admission_epoch:
                _srv()._release_run_lock()
                return ({"ok": False, "accepted": False, "task_id": task_id,
                         "error": "任务受理被停止请求取消",
                         "code": "admission_cancelled"}, 409)
        try:
            _srv()._teleop_start(task_id, execution_source=execution_source)
        except Exception as exc:
            _srv()._release_run_lock()
            return ({
                "ok": False, "accepted": False,
                "task_id": task_id,
                "execution_scheme": execution_scheme,
                "error": f"RAP 遥操启动失败：{type(exc).__name__}: {exc}",
                "hint": "检查所选主从 RAP、State 和运动能力是否可用。",
            }, 503)
        # A stop can race the teleop START.  Re-check after it returns and
        # tear the just-started session down; if STOP fails, its active state
        # remains the fencing barrier for later admissions.
        with _srv()._state_lock:
            cancelled = _srv()._stop_epoch != admission_epoch
        if cancelled:
            _srv()._teleop_stop(f"run {task_id} admission cancelled",
                               task_id=task_id)
            _srv()._release_run_lock()
            return ({"ok": False, "accepted": False, "task_id": task_id,
                     "error": "任务受理被停止请求取消",
                     "code": "admission_cancelled"}, 409)
    # Claim motion before creating a recording or acknowledging a task. The
    # reservation does not send commands; the gateway still verifies hardware
    # idle before the worker can execute.
    command_service = getattr(_srv(), "_command_service", None)
    command_env = None
    if command_service is not None and execution_scheme == "model" and run_mode != "watcher":
        motion_addr = execution_motion_addr
        addresses = {motion_addr}
        if follow_config:
            addresses.update((follow_config["source"], follow_config["destination"]))
        try:
            sources = {**(follow_config or {}).get("expected_sources", {}),
                       **execution_source.command_sources()}
            source_args = {"expected_sources": sources} if sources else {}
            command_env = command_service.worker_environment(addresses, task_id=task_id, **source_args)
            command_service.reserve_worker(command_env["CEREBELLUM_COMMAND_OWNER"])
            command_env["CEREBELLUM_MOTION_ADDR"] = motion_addr
        except ControlError as exc:
            # reserve_worker rolls back the credential and any partial claim.
            _srv()._release_run_lock()
            detail_text = ("上一段运动尚未确认停止，请检查设备状态"
                           if exc.code == "stop_unconfirmed" else
                           "设备控制权尚未释放，请等待当前运动结束")
            return {"ok": False, "error": detail_text, "code": exc.code}, 409
        except Exception as exc:
            _srv()._release_run_lock()
            return {"ok": False, "error": f"无法预留运动控制权: {exc}"}, 503
    # One resolved budget for recording, the launched worker and the acceptance
    # receipt.  This keeps ``effective.cycles`` truthful and identical on both
    # the fast-accept and bounded-startup return paths.  The historical
    # ``req.cycles or 50`` fallback (unset/zero -> 50) is intentionally intact.
    effective_cycles = int(req.get("cycles") or 50)
    recording_ctx = None
    record_video = bool(req.get("recording"))
    record_skip_flags = {
        key: req.get("record_skip_" + key, False)
        for key in ("pause", "replay_adjust", "reason_input", "vla_wait")
    }
    def recording_hold():
        if not os.path.isfile(_srv()._sentinel_file("pause", task_id)):
            return False
        with _srv()._state_lock:
            return not (
                _srv()._takeover.get("phase") == "active"
                or _srv()._teleop_state.get("active")
            )

    try:
        record_motion_addr = execution_motion_addr
        descriptor = execution_system0_profile.get("descriptor", {})
        action_contract = descriptor.get("action", {})
        state_contract = descriptor.get("state", {})
        action_gripper_range = action_contract.get("gripper_range", [0, 1])
        # Task skip options trim playback during finalization. Keep the source
        # samples and standard bag complete even when RAP action timing is absent
        # or cannot be aligned with camera timestamps.
        # The replay package is per-run by default; the `recording` flag only
        # decides whether video media lands inside it.
        replay_capture = replay_contract or {
            "stream_state_available": "StreamState" in descriptor.get("interfaces", []),
            "action_layout": action_contract.get("layout", trajectory_replay.EE_LAYOUT),
            "state_gripper_range": state_contract.get("gripper_range", action_gripper_range),
            "action_gripper_range": action_gripper_range,
        }
        recording_ctx = _srv()._recording_start(
            task_id=task_id,
            instruction=effective_instruction,
            task=task,
            detail=detail,
            cycles=effective_cycles,
            record_video=record_video,
            **{key: req[key] for key in ("recording_mode", "brain_session_id")
               if req.get(key) is not None},
            auto_upload=bool(req.get("auto_upload")),
            capture_replay=bool(takeover_replay),
            **replay_capture,
            **({"replay_execution_source": execution_source} if replay_contract is not None else {}),
            # WHEP 录制（2026-10-26）：profile 里配了媒体服务地址就走 H.264+绝对
            # 采集时刻；没配则 recorder 自动降级到 gRPC 观测流/逐拍读。
            media_stream_base=execution_media_stream_base,
            record_skip=record_skip_flags,
            **({"pause_probe": recording_hold} if record_video else {}),
            motion_addr=record_motion_addr,
            # 数采溯源对（批次 3b）：随回放包 manifest 走（包离开本机后
            # 唯一的自证）。
            card_id=card_id,
            operator_id=operator_id,
        )
        _srv()._recording_attach_grounding(recording_ctx, grounding_id)
        # Early cutover before the launch call.  _launch_run performs the same
        # check again while publishing the active task id, so a stop racing
        # this line still aborts before any worker can send commands.
        with _srv()._state_lock:
            if _srv()._stop_epoch != admission_epoch:
                raise RunAdmissionCancelled(
                    "任务受理被停止请求取消（发车前）")
        # Asynchronous Agent watcher: issue one run-scoped bearer credential
        # before any child can run.  Only its digest is written to disk; the
        # plaintext is returned exactly once with this admission receipt.
        if watcher_scheme == "agent":
            agent_credential_path = _srv()._run_file(
                task_id, agent_watcher.CREDENTIAL_FILENAME)
            agent_receipt = agent_watcher.issue(
                agent_credential_path, task_id=task_id)
        startup = _srv()._launch_run(
            command_env=command_env, admitted_follow_config=follow_config,
            admitted_system0=execution_system0,
            admitted_profile=execution_system0_profile,
            admitted_motion_addr=execution_motion_addr,
            admitted_media_stream_base=execution_media_stream_base,
            admitted_source=execution_source,
            **({"admitted_vla_option": admitted_vla_option} if admitted_vla_option is not None else {}),
            admitted_target=native_fields.get("target"),
            admitted_pin=native_fields.get("pin"),
            admission_epoch=admission_epoch,
            **({"admission_cancelled": cancelled} if cancelled is not None else {}),
            instruction=instruction,
            cycles=effective_cycles,
            brain_url=str(req.get("brain_url") or ""),
            brain_id=str(req.get("brain_id") or ""),
            task_id=task_id,
            task=task,
            detail=detail,
            # Optional VLM overrides for this run only; empty → the watcher's env
            # chain supplies the OS-configured defaults (see GET /config).
            vlm_base_url=str(req.get("vlm_base_url") or "").strip(),
            vlm_model=str(req.get("vlm_model") or "").strip(),
            vlm_api_key=str(req.get("vlm_api_key") or ""),
            thinking=bool(req.get("thinking")),
            # Tri-state per-lane overrides: absent/null -> None (lane inherits the
            # watcher's own chain); true/false -> the watcher gets an explicit flag.
            thinking_judge=_srv()._tri_bool(req, "thinking_judge"),
            judge_interval_s=judge_interval_s,
            # Tri-state like the thinking lanes: absent/null -> the watcher's
            # VLM_WATCHER_ENFORCE_STOP chain; true/false -> explicit watcher flag.
            enforce_stop=_srv()._tri_bool(req, "enforce_stop"),
            output_locale=spec.output_locale,
            link_prompt_profile=spec.link_prompt_profile,
            mid_lane=mid_lane_on,
            long_lane=long_lane_on,
            mid_term_s=mid_term_s,
            long_term_midterms=long_term_midterms,
            vla_backend=vla_backend,
            vla_timeout_s=vla_timeout_s,
            source=source,
            recording_ctx=recording_ctx,
            run_mode=run_mode,
            watcher_type=watcher_type,
            watcher_scheme=watcher_scheme,
            watcher_params=watcher_params,
            watcher_capabilities=watcher_descriptor.get("capabilities"),
            watcher_states=watcher_states,
            long_memory_bridge=long_memory_bridge,
            long_memory_builtin=long_memory_builtin,
            group_id=group_id or None,
            group_name=group_name or None,
            # 数采溯源对（批次 3b）：随判定头 argv 下发 + run.json/manifest 落档。
            card_id=card_id,
            operator_id=operator_id,
            watcher_backend=watcher_backend,
            confirm_n=confirm_n,
            human_confirm_n=human_confirm_n,
            link_confirm_n=link_confirm_n,
            link_confirm_window=link_confirm_window,
            # Normalized off|instruction|task mode from the shared RunSpec.
            judge_initial_frame=judge_initial_frame,
            # 指令清单 + 纠错（§4.2）
            instructions=instructions,
            step_meta=spec.step_meta,
            correction=correction,
            mistake_confirm_n=mistake_confirm_n,
            correction_cycles=correction_cycles,
            max_corrections_per_step=max_corrections_per_step,
            step_mail=step_mail,
            # 长期记忆桥 scope（缺省 → _srv()._launch_run 用 task_id）。
            memory_scope=memory_scope or None,
            # 判定帧落盘用户开关已整链移除（judge_frames ∈ REMOVED_RUN_FIELDS
            # 400）；回看/回放溯源恒由 prompt 逐判落盘 + snap 帧绑定承载，原图
            # 取证仅留 CEREBELLUM_JUDGE_FRAME_DUMP env 后门（_srv()._launch_run 内读）。
            grounding_prompt=grounding_prompt,
            grounding_threshold=grounding_threshold,
            grounding_id=grounding_id or None,
            grounding_path=grounding_path or "",
            rtc=rtc,
            execution_scheme=execution_scheme,
            home_on_stop=home_on_stop,
            home_on_stop_triggers=home_on_stop_triggers,
            home_duration_s=spec.home_duration_s,
            quick_takeover=quick_takeover,
            master_follow=master_follow,
            takeover_replay=takeover_replay,
            takeover_replay_speed_ratio=takeover_replay_speed_ratio,
            start_teleop=start_teleop,
            takeover_parallel_reason=takeover_parallel_reason,
            takeover_reason_required=takeover_reason_required,
            takeover_judge_equivalent=takeover_judge_equivalent,
            takeover_judge_equivalent_state=takeover_judge_equivalent_state,
            error_reason_required=error_reason_required,
            complete_reason_required=complete_reason_required,
            correction_reason_required=correction_reason_required,
            takeover_reason_toast=takeover_reason_toast,
            takeover_reason_auto_send=takeover_reason_auto_send,
            human_assist=human_assist,
            takeover_on_error=takeover_on_error,
            home_judge_enabled=home_judge_enabled,
            home_judge_tolerance_deg=home_judge_tolerance_deg,
            home_judge_ref_pos=home_judge_ref_pos,
            home_judge_pos_tol_m=home_judge_pos_tol_m,
            home_judge_settle_s=home_judge_settle_s,
            motion_judge_enabled=motion_judge_enabled,
            motion_judge_timeout_s=motion_judge_timeout_s,
            # 监视模型可独立配置，邮件身份走 settings 铺底。
            monitor=spec.monitor,
            monitor_params=spec.monitor_params,
            monitor_vlm_base_url=spec.monitor_vlm_base_url,
            monitor_vlm_model=spec.monitor_vlm_model,
            monitor_vlm_api_key=spec.monitor_vlm_api_key,
            mail_identity_name=str(req.get("mail_identity_name") or ""),
            mail_identity_addr=str(req.get("mail_identity_addr") or ""),
        )
    except Exception as exc:
        if command_env is not None:
            try:
                command_service.revoke_worker(command_env["CEREBELLUM_COMMAND_OWNER"])
            except Exception as cleanup_error:
                print(f"[control] run {task_id}: admission cleanup failed: {cleanup_error}", flush=True)
        # 发射失败必须交回机械臂驱动权——遥操任务是本次 /run 拉起的。
        _srv()._teleop_stop(f"run {task_id} launch failed", task_id=task_id)
        if recording_ctx is not None:
            try:
                _srv()._recording_enqueue_finish(
                    recording_ctx,
                    _srv()._stream_path(task_id, "vla"),
                    _srv()._stream_path(task_id, "watch"),
                    _srv()._exit_path(task_id),
                    None,
                )
            except Exception:
                pass
        if agent_credential_path:
            agent_watcher.revoke(agent_credential_path)
        _srv()._release_run_lock()
        if isinstance(exc, RunAdmissionCancelled):
            return ({"ok": False, "accepted": False, "task_id": task_id,
                     "error": str(exc), "code": "admission_cancelled"}, 409)
        # A motion gRPC deadline/unavailable means the run was not
        # launched reliably. Report service-unavailable (and a recovery
        # hint) rather than a generic 500; all launch-side cleanup above is
        # still performed before responding.
        try:
            rpc_code = str(getattr(exc.code(), "name", exc.code()) or "").upper()
        except (AttributeError, TypeError):
            rpc_code = ""
        if rpc_code in {"DEADLINE_EXCEEDED", "UNAVAILABLE"}:
            return ({
                "ok": False,
                "error": f"运动服务暂时不可用（{rpc_code}）: {exc}",
                "hint": "已自动重置连接并重试一次；请确认厂商控制链在线后重试。",
                "retryable": True,
            }, 503)
        else:
            return ({"error": f"{type(exc).__name__}: {exc}"}, 500)
        return
    if episode_restart is not None:
        _srv()._run_meta_patch(task_id,{'simulation_episode_restart':episode_restart})
    if group_id:
        # Register membership only now — a launch that died above leaves no orphan
        # group, while the accepted run's run.json already carries the membership.
        try:
            _srv()._group_attach(group_id, group_name, task_id)
        except OSError as exc:
            # Non-fatal: the run is live and run.json marks the membership; only the
            # registry-backed dropdown/close would miss it until the next attach.
            print(f"group registry write failed for {group_id}: {exc}", flush=True)
    if master_follow is not None:
        # run.json 溯源：本 run 的主从跟随实值 + 是否已下发到厂商 SDK 会话。
        _srv()._run_meta_patch(task_id, {
            "master_follow": bool(master_follow),
            "master_follow_applied": master_follow_applied,
        })
    # 以遥操启动：发车即受理接管——与操作员按「接管」按钮同一链路
    # （/takeover：运动环悬停交出机械臂，观测/判定/录制照常），此后随时
    # 「取消接管」无缝回模型执行。服务端对 source=start_teleop 豁免两条
    # 门（2026-09-16）：发车无轨迹可回放 → 不进 replay 相位；也不存在
    # 「为什么接管」→ 不扣理由必填门（后续运行中按「接管」两门照常）。
    # 下面这条发车理由调用已退化为纯审计留档（run.json 记录发车成因），
    # 不再承担解锁职责。触发失败不否决本次发车——run 已在跑，失败会以
    # takeover 相位 failed 呈现在操作台，模型照常驱动（与手动按「接管」
    # 失败的退化路径一致）。
    if start_teleop and execution_scheme == "model":
        try:
            tk_payload, tk_code = _srv()._takeover_payload(source="start_teleop")
            if tk_code < 400:
                _srv()._takeover_reason_payload(b"", {
                    "X-Task-Id": task_id,
                    "X-Asr-Text": "以遥操启动（发车即接管）",
                })
            else:
                print(f"[start_teleop] run {task_id}: 发车自动接管未受理 "
                      f"({tk_code}): {tk_payload.get('error')}", flush=True)
        except Exception as exc:
            print(f"[start_teleop] run {task_id}: 发车自动接管异常（run 照常）: "
                  f"{type(exc).__name__}: {exc}", flush=True)
    mf_fields = {
        "cycles": effective_cycles,
        "vla_backend": vla_backend if execution_scheme == "model" and run_mode != "watcher" else None,
        "output_locale": spec.output_locale,
        **({"link_prompt_profile": spec.link_prompt_profile} if watcher_scheme == "link" else {}),
        "master_follow": (
            bool(master_follow) if master_follow is not None else None),
        "master_follow_applied": master_follow_applied,
        "quick_takeover": bool(quick_takeover),
        "takeover_replay": bool(takeover_replay),
        # Additive fact for human judging: the legacy ``watcher_backend`` field
        # keeps its historical value, while this field says what actually
        # applies (human Watcher has no model backend).
        "watcher_backend_effective": (
            None if run_mode == "vla" or watcher_type == "human"
            or watcher_scheme == "human" else watcher_backend),
    }
    agent_fields = ({"agent_watcher": agent_receipt}
                    if agent_receipt is not None else {})
    if fast_accept or _srv().RUN_FAST_ACCEPT:
        admission_ms = round(
            (perf_timeline.now_ns() - timing_started_ns)
            / 1_000_000, 3)
        perf_timeline.record(
            "run.http_accepted", run_id=task_id,
            request_id=timing_request_id,
            start_ns=timing_started_ns,
            startup_state="starting", fast_accept=True,
        )
        return ({
            "ok": True,
            "accepted": True,
            "started": None,
            "startup_state": "starting",
            "admission_ms": admission_ms,
            "task_id": task_id,
            "instruction": effective_instruction,
            "run_mode": run_mode,
            "execution_scheme": execution_scheme,
            **mf_fields,
            **agent_fields,
            **native_fields,
            "watcher_scheme": watcher_scheme,
            "group_id": group_id or None,
            "group_name": group_name or None,
            "watcher_backend": watcher_backend if run_mode != "vla" else None,
            "status_url": f"/api/v1/runs/{urllib.parse.quote(task_id, safe='')}",
            **({"warnings": run_warnings} if run_warnings else {}),
            "note": "任务已受理；执行链正在后台初始化",
        }, 202)
    # Wait for proof the maintained driver initialized (cycle_validated) or failed, instead of
    # returning a blind accept. Bounded by _srv().STARTUP_TIMEOUT + margin; the run thread resolves
    # the event in all cases (started / failed / ambiguous-timeout).
    startup["done"].wait(_srv().STARTUP_TIMEOUT + 4)
    started = startup["started"]
    if started is False:
        if agent_credential_path:
            agent_watcher.revoke(agent_credential_path)
            agent_receipt = None
            agent_fields = {}
        return ({"ok": False, "accepted": True, "started": False,
                         "task_id": task_id, "instruction": effective_instruction,
                         "run_mode": run_mode,
                         "execution_scheme": execution_scheme,
                         **mf_fields,
                         **agent_fields,
                         **native_fields,
                         "watcher_scheme": watcher_scheme,
                         "group_id": group_id or None, "group_name": group_name or None,
                         "watcher_backend": watcher_backend if run_mode != "vla" else None,
                         "error": startup["error"]}, 200)
    if started is True:
        return ({"ok": True, "accepted": True, "started": True,
                         "task_id": task_id, "instruction": effective_instruction,
                         "run_mode": run_mode,
                         "execution_scheme": execution_scheme,
                         **mf_fields,
                         **agent_fields,
                         **native_fields,
                         "watcher_scheme": watcher_scheme,
                         "group_id": group_id or None, "group_name": group_name or None,
                         "watcher_backend": watcher_backend if run_mode != "vla" else None,
                         **({"warnings": run_warnings} if run_warnings else {})}, 202)
    else:
        # Ambiguous timeout: accepted but driver initialization remains unconfirmed.
        return ({"ok": True, "accepted": True, "started": None,
                         "task_id": task_id, "instruction": effective_instruction,
                         "run_mode": run_mode,
                         "execution_scheme": execution_scheme,
                         **mf_fields,
                         **agent_fields,
                         **native_fields,
                         "watcher_scheme": watcher_scheme,
                         "group_id": group_id or None, "group_name": group_name or None,
                         "watcher_backend": watcher_backend if run_mode != "vla" else None,
                         "note": "厂商执行链未在超时内完成初始化；可用 robot_status 核实",
                         **({"warnings": run_warnings} if run_warnings else {})}, 202)
