#!/usr/bin/env python3
"""启动链（2026-09 从 server.py 平移）：

_launch_run 是 /run 与 /api/v1/runs 共用的启动实现，按顺序做四件事：

1. 清场与归一化：停/暂停/结果/判定/理由/接管六类哨兵、跑目录、memory scope
2. 组装：run.json 记账载荷、runtime_overrides、watcher/monitor/vla 三份 argv、子进程 env
3. 起跑：watcher 与 cerebellum_robot 子进程、观测/录制链路、启动握手（cycle_validated）
4. 终局：等 startup 结论、按结果回 202/503、失败时回收遥操与录制

函数体逐行未改（1546 行整体搬运，内部未做任何重排）；凡是要读 server 的模块级状态/
工具/常量一律经 _srv() 延迟取（74 个名字）——server 会 import 本模块，模块级反向依赖
会成环；延迟取同时保住补丁语义（测试 patch server.RUNS_ROOT / server._active 等继续生效）。

后续（未做）：本函数内部仍可再切「请求归一化 / argv 组装（纯函数+表驱动测试）/ 覆盖载荷 /
子进程与握手」四段，切点与依赖见 REFACTOR_PLAN.md 的分段地图；那一步需要动函数内部的
局部变量传递，不属于逐行平移，单独排期。"""

import copy
import json
import os
import subprocess
import threading
import time

import agent_watcher
import home_judge
import data_sources.json_store as json_store
from data_sources.run_source import RunSource
import motion_judge
import perf_timeline
import plan as instruction_plan
import runtime_overrides
from system0 import dense_rtc_supported
from system0_devices import execution_id
from launch import motion_prewarm
from launch.providers import resolve_launch_provider
from launch.providers.context import MonitorLaunchContext, WatcherLaunchContext
from launch.runtime_support import _reap_observer, _signal_observer_stop
from watcher_registry import DEFAULT_LINK_PROMPT_PROFILE, EXTERNAL_WATCHER_SCHEMES
from output_language import DEFAULT_OUTPUT_LOCALE

__all__ = [
    '_launch_run',
    'RunAdmissionCancelled',
]

#: Explicit lookup injection for tests / trusted hosts.  Production leaves this
#: None; ``_resolve_provider_lookup`` then reads the boot extension registry, so
#: a unified profile selects the watcher/monitor implementation without changing
#: the /run JSON surface.
_PROVIDER_LOOKUP = None


def _registry_provider_lookup():
    """Production lookup backed by the boot extension registry.

    With no unified profile and no registry (bare callers) returning None keeps
    the historical built-in catalog path.  Once a unified profile is explicitly
    set, a registry failure is not a reason to silently execute a built-in.
    """
    unified = bool(str(
        os.environ.get("CEREBELLUM_EXTENSION_PROFILE") or "").strip())
    try:
        srv = _srv()
    except KeyError:
        if unified:
            raise RuntimeError(
                "CEREBELLUM_EXTENSION_PROFILE is set but the boot extension "
                "registry is unavailable; refusing to fall back to built-ins")
        return None
    getter = getattr(srv, "_extensions_registry", None)
    if not callable(getter):
        # Shared public spelling for later kind integrations.
        getter = getattr(srv, "extension_registry", None)
    if not callable(getter):
        if unified:
            raise RuntimeError(
                "CEREBELLUM_EXTENSION_PROFILE is set but the boot extension "
                "registry is unavailable; refusing to fall back to built-ins")
        return None
    try:
        registry = getter()
    except Exception:  # noqa: BLE001 - unset profile keeps the old path
        if unified:
            raise
        return None
    from launch.providers.registry import ExtensionProviderLookup
    return ExtensionProviderLookup(registry)


def _resolve_provider_lookup(lookup=None):
    if lookup is not None:
        return lookup
    if _PROVIDER_LOOKUP is not None:
        return _PROVIDER_LOOKUP
    return _registry_provider_lookup()


def _build_monitor_command(context, provider_id="mid_term", lookup=None):
    """Render one monitor argv through the trusted provider lookup."""
    lookup = _resolve_provider_lookup(lookup)
    provider = resolve_launch_provider("monitor", provider_id, lookup=lookup)
    return provider.target(context)


def _build_watcher_command(context, lookup=None):
    """Render one judge argv through the trusted provider lookup.

    ``context.watcher_scheme`` is the registry id (link/human/rules/agent/none).  A no-process provider returns None, which
    is the same shape the host used before the split.
    """
    lookup = _resolve_provider_lookup(lookup)
    provider_id = context.watcher_scheme
    if not provider_id:
        # Legacy callers may pass only watcher_type.  Match the pre-split branch:
        # human/rules/external keep their head, plain vlm defaults to link.
        provider_id = (context.watcher_type
                       if context.watcher_type in ("human", "rules", "agent", "none")
                       else "link")
    provider = resolve_launch_provider(
        "watcher", provider_id, lookup=lookup)
    return provider.target(context)


class RunAdmissionCancelled(RuntimeError):
    """The admission was invalidated by a /stop before active publication."""


def _quiesce_control(service, owner, task_id, stage):
    """Keep physical stop confirmation separate from process completion."""
    deadline = time.monotonic() + 3.0
    while True:
        try:
            errors = service.revoke_worker(owner)
        except Exception as exc:
            errors = {'control_service': f'{type(exc).__name__}: {exc}'}
        remaining = deadline - time.monotonic()
        if (stage != 'after_takeover_cleanup' or not errors or remaining <= 0
                or not all(address == 'stop_in_progress' or error == 'stop_in_progress'
                           for address, error in errors.items())):
            break
        time.sleep(min(.05, remaining))
    result = {'confirmed': not bool(errors), 'errors': dict(errors),
              'stage': stage, 'checked_at_unix_ms': int(time.time() * 1000)}
    try:
        _srv()._run_meta_patch(task_id, {'control_release': result})
    except Exception as exc:
        print(f'[control] run {task_id}: could not persist stop confirmation: {exc}', flush=True)
    if errors:
        print(f'[control] run {task_id}: stop confirmation pending: {errors}', flush=True)
    return errors


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _complete_run_cleanup(srv, task_id, *, release_errors, startup_started,
                          execution_scheme, takeover_phase,
                          home_on_stop, home_on_stop_triggers, execution_source=None,
                          home_duration_s=None):
    """Release replay/takeover ownership, then optionally schedule home.

    Home is motion-capable and must not be scheduled while replay/takeover
    cleanup is still unresolved.  ``_takeover_reset`` is therefore the first
    step here; it raises when replay or follow release is unconfirmed and
    leaves the gateway/replay barrier intact.  Only a successful reset lets
    the normal auto-home gate run.  The caller still owns local slot release
    and must put it in a finally.  Returns ``(cleanup_error, home_scheduled)``.
    """
    cleanup_error = None
    try:
        srv._takeover_reset(task_id)
    except Exception as exc:  # noqa: BLE001 - physical barrier remains set
        cleanup_error = f"{type(exc).__name__}: {exc}"
        try:
            srv._run_meta_patch(task_id, {
                "takeover_cleanup": {
                    "ok": False,
                    "error": cleanup_error,
                    "checked_at_unix_ms": int(time.time() * 1000),
                }
            })
        except Exception:
            pass
        try:
            srv._takeover_audit_event(
                task_id, "takeover_cleanup_failed",
                stage="run_end", error=cleanup_error)
        except Exception:
            pass
        return cleanup_error, False

    if release_errors:
        return None, False
    if not (startup_started is True or execution_scheme == "manual"
            or takeover_phase == "active"):
        return None, False
    if not home_on_stop:
        return None, False
    try:
        source_args = ({"execution_source": execution_source}
                       if execution_source is not None else {})
        if home_duration_s is not None:
            source_args["duration_s"] = home_duration_s
        srv._auto_home_on_run_end(task_id, home_on_stop, home_on_stop_triggers, **source_args)
        return None, True
    except Exception as exc:  # noqa: BLE001 - home is best effort/after cleanup
        try:
            srv._takeover_audit_event(
                task_id, "auto_home_schedule_failed",
                stage="run_end", error=f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return None, False


def _launch_run(instruction, cycles, brain_url, brain_id, task_id, task="", detail="",
                vlm_base_url="", vlm_model="", vlm_api_key="", thinking=False,
                thinking_judge=None, judge_interval_s=0.0,
                enforce_stop=None, mid_term_s=0.0, long_term_midterms=0,
                vla_backend="default-vla", vla_timeout_s=0.0,
                source="大脑/接口", recording_ctx=None,
                run_mode=_srv().RUN_MODE_DEFAULT, watcher_type=_srv().WATCHER_TYPE_DEFAULT,
                group_id=None, group_name=None, watcher_scheme=None,
                card_id=None, operator_id=None,
                watcher_params=None, watcher_capabilities=None, watcher_states=None,
                long_memory_bridge=True, long_memory_builtin=False,
                monitor_vlm_base_url="", monitor_vlm_model="", monitor_vlm_api_key="",
                watcher_backend=_srv().WATCHER_BACKEND_DEFAULT,
                mid_lane=True, long_lane=True,
                confirm_n=0, judge_initial_frame=None,
                instructions=None, step_meta=None, correction=None, mistake_confirm_n=0,
                correction_cycles=0, max_corrections_per_step=0, step_mail=False,
                memory_scope=None,
                grounding_prompt="", grounding_threshold=0.5,
                grounding_id=None, grounding_path="",
                rtc=False, execution_scheme="model", home_on_stop=True,
                home_on_stop_triggers=_srv()._AUTO_HOME_TRIGGER_DEFAULTS,
                home_duration_s=None,
                human_confirm_n=0, link_confirm_n=0, link_confirm_window=0,
                quick_takeover=False, master_follow=None, takeover_replay=False,
                takeover_replay_speed_ratio=3.0, start_teleop=False,
                takeover_parallel_reason=True,
                takeover_reason_required=False,
                takeover_judge_equivalent=False, takeover_judge_equivalent_state="mistake",
                error_reason_required=False, complete_reason_required=False,
                correction_reason_required=True,
                takeover_reason_toast=True, takeover_reason_auto_send=True,
                human_assist=False, takeover_on_error=False,
                home_judge_enabled=False,
                home_judge_tolerance_deg=home_judge.DEFAULT_TOLERANCE_DEG,
                home_judge_ref_pos=None,
                home_judge_pos_tol_m=home_judge.DEFAULT_POS_TOLERANCE_M,
                home_judge_settle_s=home_judge.SETTLE_S,
                motion_judge_enabled=False,
                motion_judge_timeout_s=motion_judge.DEFAULT_TIMEOUT_S,
                # Monitor 监视方案（2026-09，与判定方式正交）：mid_term = 独立
                # 监视进程中期观察；邮件身份（昵称/通讯地址）平台级 settings。
                monitor="none", monitor_params=None,
                mail_identity_name="", mail_identity_addr="",
                command_env=None, admitted_follow_config=None,
                admission_epoch=None, admitted_system0=None,
                admitted_profile=None, admitted_motion_addr=None,
                admitted_media_stream_base=None, admitted_source=None,
                admitted_target=None, admitted_pin=None, admitted_vla_option=None,
                output_locale=DEFAULT_OUTPUT_LOCALE,
                link_prompt_profile=DEFAULT_LINK_PROMPT_PROFILE, admission_cancelled=None):
    """Spawn watcher and/or the cerebellum_robot loop per run_mode. Returns a startup event the
    /run handler waits on so it can confirm the maintained driver initialized (or failed
    to) before replying — instead of a blind accept. The run thread guarantees a terminal
    task_result: the watcher mails the rich one (writing a result-marker on success); if no
    marker appears, _srv()._send_fallback_result mails the mode-aware minimal one so the brain
    never waits forever. All artifacts land in <RUNS_ROOT>/<task_id>/."""
    with_vla = run_mode != "watcher"
    with_watcher = run_mode != "vla"
    # Preserve the saved preference, but resolve the actual task against its
    # executor before building argv or recording the effective RTC setting.
    execution_system0 = (admitted_system0 if admitted_system0 is not None else
                         execution_id(getattr(_srv(), '_system0', {}), _srv()._system0_selected_id()))
    execution_profile = (admitted_profile if admitted_profile is not None else
                         _srv().SYSTEM0_BY_ID.get(execution_system0, {}))
    execution_motion_addr = (admitted_motion_addr if admitted_motion_addr is not None else
                             command_env["CEREBELLUM_MOTION_ADDR"] if command_env is not None else
                             _srv()._system0_motion_addr(execution_system0))
    if (command_env is not None
            and command_env["CEREBELLUM_MOTION_ADDR"] != execution_motion_addr):
        raise ValueError("command worker endpoint differs from admitted execution endpoint")
    rtc = bool(rtc) and dense_rtc_supported(execution_profile)
    captured_source = RunSource.capture(
        task_id=task_id, machine_id=execution_system0,
        motion_addr=execution_motion_addr, profile=execution_profile,
        media_stream_base=(admitted_media_stream_base
                           if admitted_media_stream_base is not None else
                           _srv()._system0_media_stream_base(execution_system0)))
    if admitted_source is not None and admitted_source != captured_source:
        raise ValueError("launch source differs from admitted execution source")
    execution_source = admitted_source or captured_source
    # agent/none are run-scoped judgement modes without a platform judge child.
    # `with_watcher` stays true (the run still has a chosen watcher mode and a
    # canonical runtime); `with_watcher_process` gates only the subprocess.
    external_watcher = watcher_scheme in EXTERNAL_WATCHER_SCHEMES
    with_watcher_process = with_watcher and not external_watcher
    # 确认次数按方案各自建制（用户定调）：显式方案键 > 兼容兜底 confirm_n >
    # 判定头自带默认（0/None = 未走本键）。人工判定头与人工辅助连击共用
    # 人工键（人工辅助 = AI 判定节奏里人的点击，连击门槛属于「人」，不属于
    # 模型投票道）。
    eff_human_confirm_n = int(human_confirm_n or confirm_n or 0) or None
    eff_link_confirm_n = int(link_confirm_n or confirm_n or 0) or None
    eff_link_confirm_window = int(link_confirm_window or 0) or None
    launch_started_ns = perf_timeline.now_ns()
    perf_timeline.record("run.launch.enter", run_id=task_id,
                         run_mode=run_mode, watcher_type=watcher_type,
                         execution_scheme=execution_scheme)
    # The callback target is caller-owned. Never infer a platform-wide destination from
    # environment variables: an omitted/empty target intentionally means local outbox only.
    brain_url = str(brain_url or "").strip()
    brain_id = str(brain_id or "").strip()
    stop_file = _srv()._sentinel_file("stop", task_id)
    if os.path.exists(stop_file):
        os.remove(stop_file)
    # The pause sentinel is cleaned HERE (single cleaner): watcher/loop never unlink it, so
    # a /pause issued just before launch survives to cycle 1 instead of being swallowed by
    # a re-arm unlink inside the children.
    pause_file = _srv()._sentinel_file("pause", task_id)
    if os.path.exists(pause_file):
        os.remove(pause_file)
    for pause_owner in (_srv()._dialog_owner_file(task_id), _srv()._manual_owner_file(task_id),
                        _srv()._takeover_pause_owner(task_id)):
        try:
            os.remove(pause_owner)
        except OSError:
            pass
    with _srv()._human_dialog_lock:
        _srv()._human_dialog.update({
            "open": False, "kind": None, "task_id": None,
            "button_action": None, "button_at": None,
        })
    _srv()._set_human_interaction_state(task_id, need=max(1, int(confirm_n or 1)))
    result_marker = _srv()._sentinel_file("result", task_id)
    if os.path.exists(result_marker):
        os.remove(result_marker)
    # The HUMAN judge's drop point (POST /verdict). Cleaned at launch like the other
    # sentinels so a previous run's click can't pre-judge this one.
    verdict_file = _srv()._sentinel_file("verdict", task_id)
    if os.path.exists(verdict_file):
        os.remove(verdict_file)
    # 人工纠偏操作台的 drop 点（POST /correction，§4.2）：同其他哨兵在发射时清理。
    correction_file = _srv()._sentinel_file("correction", task_id)
    if os.path.exists(correction_file):
        os.remove(correction_file)
    # 人工判 error 的临时悬停哨兵（POST /hold 或 /verdict 记账 error 时落文件，
    # 弹窗「取消」删除——armed pending 期间换向点击被 409 护栏拦截，无第二
    # 删除通路）：motion_loop 见文件即取消在飞 chunk、原地保持不烧 cycle——
    # 点击瞬间先停住，确认连击/原因输入期间机械臂不再动。
    hold_file = _srv()._sentinel_file("hold", task_id)
    if os.path.exists(hold_file):
        os.remove(hold_file)
    human_assist_file = _srv()._sentinel_file("human_assist", task_id)
    try:
        os.remove(human_assist_file)
    except OSError:
        pass
    # 失败转接管请求哨兵（AI 判定头确认 error 后由判定进程落、server run 线程
    # 消费）：同其他哨兵单点清理——上一条 run 的残留请求不能预接管本条。
    takeover_request_file = _srv()._sentinel_file("takeover_request", task_id)
    try:
        os.remove(takeover_request_file)
    except OSError:
        pass
    # 接管哨兵对（POST /takeover → /tmp/vla_takeover_<task_id> + 悬停应答
    # /tmp/vla_takeover_hold_<task_id>）：同其他哨兵一样在发射时单点清理——
    # 上一条 run 的残留接管请求/应答不能预接管本条。
    takeover_file, takeover_ack_file = _srv()._takeover_sentinels(task_id)
    for _sentinel in (takeover_file, takeover_ack_file,
                      _srv()._takeover_pickup_file(task_id),
                      _srv()._takeover_pause_owner(task_id)):
        if os.path.exists(_sentinel):
            os.remove(_sentinel)
    # Per-task artifact dir on the mounted volume (logs/run.json survive restarts).
    run_dir = _srv()._run_dir(task_id)
    os.makedirs(run_dir, exist_ok=True)
    # Re-running an explicit task_id starts a new audit generation just like vla.log.
    # Stop any orphan sampler before truncating so its final marker cannot leak into
    # the new run's trajectory stream.
    _srv()._takeover_trajectory_stop(task_id, "rerun_reset")
    _srv()._reset_rerun_audit_files(run_dir)
    with _srv()._runtime_registry_lock:
        _srv()._runtime_registry.pop(task_id, None)
    # 长期记忆桥（§分层模型）：scope = root task_id（缺省本 run 的 task_id）。
    # 大脑经 long_memory_update 邮件全量改写；小脑只读副本。
    # 拉起子进程前确保桥文件存在——watcher/外挂记忆 lane 启动即读。
    memory_scope = memory_scope or task_id
    _srv()._memory_long_touch(memory_scope)
    # 判定帧落盘（原图取证）仅剩 env 后门 CEREBELLUM_JUDGE_FRAME_DUMP——用户开关
    # judge_frames 已整链移除（prompt 逐判落盘 + snap 帧绑定恒开即可溯源）。
    # 开启后每个判定 seq 把喂给模型的三路原图（+初始帧）落到 <run>/judge_frames/
    # （~0.2 MB/判），经 /runs/<task_id>/judge_frames/<file> 回看。
    frames_on = bool(os.environ.get("CEREBELLUM_JUDGE_FRAME_DUMP"))
    # 指令清单（contract §4.2）：写入 step-sequencer 状态文件。server 是唯一创建者；
    # 之后判定进程单写者推进/纠偏，motion_loop 每 cycle 纯读热切换。单指令旧调用
    # （instructions=None）在纠偏关闭时不创建文件，行为与旧版逐字节一致；纠偏打开时
    # 也会创建单步计划——plan.json 是纠偏指令唯一的下发通道（注入通道），单指令任务
    # 同样需要 mistake → 纠偏 的能力。
    correction_wanted = correction is True or (
        correction is None
        and watcher_backend == "kimi" and watcher_type == "vlm"
        and bool(_srv()._env_flag("VLM_WATCHER_CORRECTION", False)))
    # Human interaction always needs the same runtime target model, including a
    # single-instruction run and automatic-head (Link/rules) runs with the
    # operator-assist surface.  A one-step plan is an internal carrier only; it
    # does not change the task protocol or introduce an extra user-visible step.
    human_interaction_wanted = bool(with_watcher and (
        watcher_type == "human" or human_assist))
    # Every run now gets a one-step Plan carrier, including the historical
    # "single instruction" form.  A single command is simply a Plan with one
    # active step; this makes the same task-id-addressable hot-swap API work for
    # both modes.  The file remains an internal implementation detail for the
    # watcher-only path, and does not add a second user-visible step.
    want_plan = True
    plan_path = None
    if want_plan:
        plan_path = _srv()._run_file(task_id, "plan.json")
        # The Web form sends its required single instruction as task.
        # A submitted Plan or a structured external request can carry a separate goal.
        structured_goal = source != "小脑测试平台" and bool(detail or (instruction and instruction != task))
        instruction_plan.create(
            plan_path, task=task, task_is_goal=bool(task and (instructions or structured_goal)),
            # 单指令+纠偏的单步计划用判定目标（detail > instruction > task）。
            instructions=list(instructions) if instructions
            else [(detail or instruction or task)],
            has_motion=with_vla,
            step_meta=step_meta)
    # Create the single runtime authority snapshot before child processes are
    # spawned.  Legacy watcher/sentinel paths remain projections until their
    # adapters are migrated, but the run now has one durable authority/epoch
    # record from its first millisecond.
    try:
        _srv()._runtime_for_task(
            task_id,
            total_steps=len(instructions) if instructions else 1,
            takeover_on_error=bool(takeover_on_error),
            mistake_confirm_n=max(1, int(mistake_confirm_n or 1)),
            correction_budget=max(1, int(max_corrections_per_step or correction_cycles or 3)),
            create=True,
        )
        perf_timeline.record("run.runtime_initialized", run_id=task_id,
                             start_ns=launch_started_ns,
                             total_steps=len(instructions) if instructions else 1)
    except Exception as exc:
        print(f"[runtime] initialization failed for {task_id}: {type(exc).__name__}: {exc}",
              flush=True)
    # Exit JSON: written by the run thread the moment the VLA loop is reaped — BEFORE the
    # stop sentinel appears, so the watcher always reads a complete picture of WHY the run
    # ended (rc + wall time) when it finalizes its task_result mail.
    exit_path = _srv()._run_file(task_id, "exit.json")
    log_path = _srv()._run_file(task_id, "vla.log")
    # Watcher stdout+stderr also gets its own per-task file (it used to inherit the
    # cerebellum's stdout → container-wide /tmp/platform_server.log, unfilterable per task).
    watch_log_path = _srv()._run_file(task_id, "watcher.log")
    # All children retain admission's endpoint, including watcher-only runs
    # without a command-service credential. Never resolve the registry again.
    env = _srv()._source_env(motion_addr=execution_motion_addr)
    # A process-wide transform may belong to another device. Only this run's
    # explicit calibration can populate the model environment.
    env.pop("CEREBELLUM_VLA_RAP_POSE_FRAME", None)
    follow_config = (admitted_follow_config if admitted_follow_config is not None else
                     _srv()._rap_control_plan(follow=True, execution_source=execution_source)
                     if master_follow else None)
    env["RAP_FOLLOW_CONFIG"] = _srv()._write_follow_config(task_id, follow_config)
    # F3.7 (replay-alignment-audit.md): robot_rpc 事件日志（VLA 请求/执行、
    # 已带墙钟）从 /tmp 落进本 run 目录，随包归档——此前它在 /tmp 从不被
    # 采集，推理与执行的逐事件墙钟对账只能靠 vla.log 的周期汇总。
    try:
        os.makedirs(_srv()._run_dir(task_id), exist_ok=True)
        env["CEREBELLUM_MOTION_VLA_LOG_PATH"] = _srv()._run_file(
            task_id, "robot_rpc.jsonl")
    except OSError:
        pass
    # VLA 推理超时（/run 参数或平台默认铺底）：argv 显式下发（下方 loop_cmd），
    # 覆盖容器 env 默认（compose 注入 3s）。运维把超时调大 = 推理本来就这么慢，
    # cerebellum_robot 的首回包探测窗（半死会话熔断，默认 10s）若保持小值会每拍
    # 误杀健康推理、断开重发——部署侧未显式设探测窗 env 时把它放宽到同值，
    # 让「单拍总预算」与「半死检测窗」语义一致；显式约定的部署不受影响。
    if vla_timeout_s and float(vla_timeout_s) > 0:
        if not os.environ.get("CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S"):
            env["CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S"] = f"{float(vla_timeout_s):g}"

    # In joint mode the watcher ALWAYS runs — it is not just the mail path: it issues the
    # terminal verdict that stops the VLA early (complete/error), keeps the mid-term
    # memory, and spools every mail to the outbox (the observability channel when no
    # brain_url is configured). In the single-component test modes the other half is
    # skipped: run_mode=vla launches no watcher process at all; run_mode=watcher launches
    # no motion loop.
    # A readable single string for the watcher (it judges "is this done?") + the status
    # display. Prefer the current L1 detail, then the legacy instruction, then the task.
    display = detail or instruction or task
    # ── Monitor 监视进程（2026-09 监视方案，与判定方式正交）────────────
    # mid_term = 独立监视进程的中期观察：阶段汇报低等级发大脑、抄送自己进
    # run 自留信箱；Link 判定头的判定上下文改读信箱最新邮件（argv
    # --monitor-inbox）。watcher 进程内记忆车道已整链退役（2026-10）——中期
    # 唯一来源 = Monitor 邮件，长期 = 通讯桥副本 + Monitor tier=long 邮件
    # （long_memory_builtin 开时监视进程自己跑压缩，见 monitor_cmd 段）。
    monitor_params = dict(monitor_params or {})
    # External-Agent/passive runs deliberately launch no observation child;
    # monitor stays an opt-in feature of the built-in judge heads.
    monitor = "mid_term" if monitor == "mid_term" and with_watcher_process else "none"
    # 台账展示语义（argv 恒 --no-mid-lane/--no-long-lane，不再消费这两个
    # 参数）：mid 恒 False——进程内车道整链退役；long = 本 run 有长期来源
    # （通讯桥 / Monitor tier=long 邮件）。直接调 _launch_run 的测试/旧调用
    # 同获此真值。
    mid_lane = False
    long_lane = long_memory_bridge or long_memory_builtin
    # 派生展示档（run.json / runtime 快照的旧 long_memory_mode 键，消费方
    # 只是台账展示）：两开关独立可并存，旧三档词表补一档 both。
    long_memory_mode_echo = (
        "both" if long_memory_bridge and long_memory_builtin
        else "bridge" if long_memory_bridge
        else "builtin" if long_memory_builtin else "off")
    monitor_cmd = None
    monitor_inbox = None
    monitor_log_path = None
    if monitor == "mid_term":
        # Host binding stays here: one inbox for the judge context, one log for
        # the monitor child.  The adapter only renders argv.
        monitor_inbox = _srv()._run_file(task_id, "monitor_inbox.jsonl")
        monitor_log_path = _srv()._run_file(task_id, "monitor.log")
        identity_name = str(mail_identity_name or "").strip() or "小脑监视"
        identity_addr = str(mail_identity_addr or "").strip()
        monitor_cmd = _build_monitor_command(MonitorLaunchContext(
            python=_srv().PY,
            examples=_srv().EXAMPLES,
            display=display,
            instruction=instruction,
            task=task,
            task_id=task_id,
            stop_file=stop_file,
            pause_file=pause_file or "",
            monitor_inbox=monitor_inbox,
            monitor_params=monitor_params,
            mid_term_s=mid_term_s,
            monitor_vlm_base_url=monitor_vlm_base_url,
            monitor_vlm_model=monitor_vlm_model,
            monitor_vlm_api_key=monitor_vlm_api_key,
            mail_outbox=_srv().MAIL_OUTBOX,
            brain_url=brain_url,
            brain_id=brain_id or "brain",
            watcher_scheme=watcher_scheme or "",
            mail_identity_name=identity_name,
            mail_identity_addr=identity_addr,
            long_memory_builtin=long_memory_builtin,
            long_term_midterms=long_term_midterms,
            instance_id=os.environ.get("CEREBELLUM_INSTANCE_ID", "cerebellum"),
            output_locale=output_locale,
        ))
        # 生效节奏/布局（_active["monitor"] 操作台快照）：默认值折算与委派
        # variant 的 overrides 合并都发生在 provider 侧，host 不重算第二份——
        # 直接读已构建 argv 的生效值。mid_term 契约：--pause-file 值之后恒为
        # --interval-s/--window-s/--layout/--details 四个连续 flag 对。
        monitor_flags = dict(zip(monitor_cmd[9:17:2], monitor_cmd[10:17:2]))
        mp_interval_s = float(monitor_flags["--interval-s"])
        mp_window_s = float(monitor_flags["--window-s"])
        mp_layout = monitor_flags["--layout"]
        mp_details = int(monitor_flags["--details"])
    # 规则判定头（watcher_type=rules，2026-09）：watcher 包同一 runner 的
    # 无模型判定模式——provider 内部用它裁剪模型系键（判定节奏/滑窗/停机权/
    # 归位判断/指令清单与 Link 同留意）。此标志同时供 run.json 与
    # _srv()._active 快照消费。
    rules_head = watcher_type == "rules"
    if not with_watcher_process:
        # agent/none: no platform judge argv at all.  Agent judgement is
        # submitted later through the run-scoped control operation.
        watcher_cmd = None
    else:
        # The trusted provider owns only argv.  Admission, sentinels, files,
        # env, process lifecycle and bindings stay on this host side.
        watcher_cmd = _build_watcher_command(WatcherLaunchContext(
            python=_srv().PY,
            examples=_srv().EXAMPLES,
            display=display,
            task=task,
            task_id=task_id,
            watcher_scheme=watcher_scheme,
            watcher_type=watcher_type,
            watcher_states=watcher_states,
            watcher_params=watcher_params,
            stop_file=stop_file,
            pause_file=pause_file,
            verdict_file=verdict_file,
            result_marker=result_marker,
            exit_path=exit_path,
            log_path=log_path,
            hold_file=hold_file,
            takeover_file=takeover_file,
            takeover_request_file=takeover_request_file,
            human_assist_file=human_assist_file,
            correction_file=correction_file,
            plan_path=plan_path,
            run_dir=run_dir,
            brain_url=brain_url,
            brain_id=brain_id,
            mail_outbox=_srv().MAIL_OUTBOX,
            group_id=group_id,
            card_id=card_id,
            operator_id=operator_id,
            with_vla=with_vla,
            execution_scheme=execution_scheme,
            takeover_on_error=takeover_on_error,
            enforce_stop=enforce_stop,
            vlm_base_url=vlm_base_url,
            vlm_model=vlm_model,
            vlm_api_key=vlm_api_key,
            thinking=thinking,
            thinking_judge=thinking_judge,
            judge_interval_s=judge_interval_s,
            watcher_only_start_delay_s=_srv().WATCHER_ONLY_START_DELAY_S,
            eff_link_confirm_n=eff_link_confirm_n,
            eff_link_confirm_window=eff_link_confirm_window,
            eff_human_confirm_n=eff_human_confirm_n,
            judge_initial_frame=judge_initial_frame,
            long_memory_bridge=long_memory_bridge,
            memory_scope=memory_scope,
            long_memory_root=_srv().LONG_MEMORY_ROOT,
            frames_on=frames_on,
            step_mail=step_mail,
            monitor_inbox=monitor_inbox,
            correction=correction,
            mistake_confirm_n=mistake_confirm_n,
            correction_cycles=correction_cycles,
            max_corrections_per_step=max_corrections_per_step,
            home_judge_enabled=home_judge_enabled,
            home_judge_tolerance_deg=home_judge_tolerance_deg,
            home_judge_settle_s=home_judge_settle_s,
            home_judge_ref_pos=home_judge_ref_pos,
            home_judge_pos_tol_m=home_judge_pos_tol_m,
            motion_judge_enabled=motion_judge_enabled,
            motion_judge_timeout_s=motion_judge_timeout_s,
            output_locale=output_locale,
            link_prompt_profile=link_prompt_profile,
        ))

    # 外挂共享记忆进程（为无内置记忆的判定头附挂的 K3 memory runner）已整链
    # 下线（2026-09 精简/用户定调）：人工判定头中期记忆不再需要。watcher
    # 进程内中期/长期总结车道也已整链退役（2026-10）——中期唯一来源 =
    # Monitor 邮件，长期 = 通讯桥 + Monitor tier=long 邮件（车道旗恒
    # --no-mid-lane/--no-long-lane，argv 即事实）。

    # The VLA loop gets the structured {task, detail} when the brain decomposed the task
    # (task = overall goal, detail = current L1 sub-action); otherwise the legacy string.
    # run_mode=watcher launches no motion loop at all (vla_option stays None).
    vla_option = admitted_vla_option
    if with_vla and vla_option is None:
        vla_option = _srv()._vla_backends()["by_id"].get(vla_backend)
        from cerebellum_robot.vla_profile import observation_references
        if vla_option is not None and observation_references(vla_option):
            from data_sources.vla_negotiation import negotiate
            vla_option, decision = negotiate(execution_profile.get("descriptor") or {}, vla_option)
            if not decision["compatible"]:
                raise ValueError(decision["summary"])
    if with_vla and (vla_option or {}).get("transport") != "wallx-public-v2":
        pose_frame = _srv()._vla_rap_pose_frame(execution_source=execution_source)
        if pose_frame:
            env["CEREBELLUM_VLA_RAP_POSE_FRAME"] = json.dumps(pose_frame)
    env.pop('CEREBELLUM_SIMULATION_PACING', None)
    pacing = None
    if with_vla:
        from simulation_pacing import for_profile
        pacing = for_profile(execution_system0, execution_profile,
                             bool(rtc and vla_option), vla_option or {})
        if pacing is not None:
            env['CEREBELLUM_SIMULATION_PACING'] = json.dumps(pacing)
    # Per-run runtime override channel.  It is created before either child
    # process starts so motion_loop/watcher can atomically observe a complete
    # launch snapshot, and exported in run.json for reproducibility.
    runtime_path = _srv()._run_file(task_id, "runtime_overrides.json")
    runtime_initial = _srv()._runtime_initial_payload(
        task_id=task_id,
        vla_option=vla_option,
        watcher_scheme=watcher_scheme if with_watcher else None,
        watcher_backend=watcher_backend if with_watcher else None,
        watcher_type=watcher_type if with_watcher else None,
        watcher_params=watcher_params,
        watcher_states=watcher_states if with_watcher else None,
        vlm_base_url=vlm_base_url,
        vlm_model=vlm_model,
        enforce_stop=enforce_stop,
        judge_interval_s=judge_interval_s,
        # 运行时热更新的 confirm_n 随判定头分发给「本头生效」那个键——Link 的
        # 热改归 Link 滑窗；人工头即连击。
        confirm_n=(
            eff_link_confirm_n if watcher_type != "human"
            else eff_human_confirm_n) or confirm_n or None,
        thinking=thinking,
        thinking_judge=thinking_judge,
        long_memory_mode=long_memory_mode_echo,
    )
    runtime_overrides.create(
        runtime_path, task_id=task_id, initial=runtime_initial, updated_by="server"
    )
    loop_cmd = None
    if with_vla and vla_option is not None:
        from domains.action_ops import _profile_document, _vla_api_key, _unified_options
        from action_models.rap import address as model_rap_address
        rap_endpoint = model_rap_address()
        if getattr(_srv(), "_background_started", False) and not rap_endpoint:
            raise RuntimeError("平台应用 RAP 尚未就绪")
        if rap_endpoint:
            env["CEREBELLUM_ACTION_MODEL_RAP_ADDR"] = rap_endpoint
            env["CEREBELLUM_ACTION_MODEL_ID"] = str(vla_option["id"])
            env.pop("VLA_API_KEY",None)
            env.pop("CEREBELLUM_ACTION_MODEL_OPTIONS",None)
        else:
            env["VLA_API_KEY"] = _vla_api_key(vla_option)
            env["CEREBELLUM_ACTION_MODEL_OPTIONS"] = json.dumps(_unified_options(vla_option))
        vla_flags: list[str] = []
        if task:
            vla_flags += ["--task", task]
        if detail:
            vla_flags += ["--detail", detail]
        if grounding_path:
            vla_flags += ["--grounding-file", grounding_path]
        # 数据协议 profile（注册表条目的 preset/profile 段）：随 run 落盘成
        # run_dir/vla_profile.json 交给 motion_loop，再由 VLA_PROFILE_JSON 直达
        # cerebellum_robot —— server 自身不解析/不校验细节（单一事实源在 robot 侧），
        # 无 profile 的条目完全走旧路径，行为与既往一致。
        vla_profile_flags: list[str] = []
        profile_doc = _profile_document(vla_option)
        if profile_doc:
            profile_path = os.path.join(run_dir, "vla_profile.json")
            # 交给 cerebellum_robot 侧读取的 profile 文档：newline=False 逐字
            # 保留旧直写的字节形态（indent=2、无末尾换行）；异常契约不变
            # （OSError → RuntimeError 由 run 启动失败路径统一上报）。
            try:
                json_store.write_json(profile_path, profile_doc, newline=False)
            except OSError as exc:
                raise RuntimeError(
                    f"failed to write vla profile file: {exc}"
                ) from exc
            vla_profile_flags = ["--vla-profile-file", profile_path]
        # 跳过首帧（当前姿态 echo）是 Wall-X 系默认；条目显式声明 false 才翻转。
        if vla_option.get("skip_first_step") is False:
            vla_profile_flags += ["--no-skip-first-step"]
        loop_cmd = (
            [_srv().PY, f"{_srv().EXAMPLES}/motion_loop.py"]
            + (vla_flags if (task or detail) else [instruction])
            + [
                "--cycles", str(cycles),
                "--stop-file", stop_file,
                "--pause-file", pause_file,
                "--takeover-file", takeover_file,
                "--takeover-ack-file", takeover_ack_file,
                "--hold-file", hold_file,
                "--vla-backend", str(vla_option["id"]),
                "--vla-uri", str(vla_option["uri"]),
                "--vla-transport", str(vla_option.get("transport") or "harrix-msgpack"),
                "--image-passing-mode",
                str(vla_option.get("image_passing_mode") or "base64"),
            ]
            + vla_profile_flags
            # 指令清单：每 cycle 边界重读 plan.json 热切换当前步/纠偏指令；位置参数
            # 仍作为 plan 不可读时的兜底指令（旧调用不传 plan_file，行为不变）。
            + (["--plan-file", plan_path] if plan_path else [])
        )
        max_interpolation=execution_profile.get('max_action_interpolation')
        if isinstance(max_interpolation,int) and not isinstance(max_interpolation,bool) and 1<=max_interpolation<=20:
            loop_cmd += ['--timebase-max-interpolation',str(max_interpolation)]
        # VLA 单拍推理硬超时（vla_timeout_s > 0 = 显式选择）：argv 显式下发，覆盖
        # motion_loop 的 env 链默认（CEREBELLUM_VLA_TIMEOUT_S，compose 注入 3s）；
        # 未显式 = 旧行为逐字节不变。
        if vla_timeout_s and float(vla_timeout_s) > 0:
            loop_cmd += ["--vla-timeout-s", f"{float(vla_timeout_s):g}"]
        # SAM3 box grounding（测试台可选项）：每次调用 VLA 前先对主相机做指定物体
        # 检测，仅观测记录（检出与否都不影响 VLA 调用）。产物落在
        # <run_dir>/grounding/（画框图 + latest.json 供 WebUI 实时叠加）。
        if grounding_prompt:
            loop_cmd += [
                "--grounding-prompt", grounding_prompt,
                "--grounding-threshold", f"{float(grounding_threshold):g}",
                "--grounding-dir", os.path.join(run_dir, "grounding"),
            ]
        # Pass the run's preference. The worker uses the live model handshake
        # and the runtime latency checks to decide whether to overlap.
        if rtc:
            loop_cmd += ["--vla-rtc"]

    # Child processes consume the same run-local override document.  The
    # watcher uses it for next-judge VLM/prompt fields; process-level scheme
    # swaps are recorded by the API but deliberately take effect on the next
    # run (the response says so explicitly).
    if runtime_path:
        if loop_cmd is not None:
            loop_cmd += ["--runtime-file", runtime_path]
        if watcher_cmd is not None:
            watcher_cmd += ["--runtime-file", runtime_path]

    started_at = time.time()
    # The logs are about to be (re)created by this launch — stamp the generation BEFORE the
    # files change so a tailing client never reads new content under its old cursor/generation.
    _srv()._TASK_GENERATIONS[task_id] = started_at
    startup = {"done": threading.Event(), "started": None, "error": ""}

    def run():
        watcher_proc = None
        loop_proc = None
        monitor_proc = None
        log_fh = None
        watch_fh = None
        monitor_fh = None
        loop_rc = None
        watcher_rc = None
        try:
            if (command_env is None and command_service is not None and command_owner
                    and with_vla and execution_scheme == "model"):
                command_service.reserve_worker(command_owner)
            if watcher_cmd is not None:
                open(watch_log_path, "w", encoding="utf-8").close()
                watch_fh = open(watch_log_path, "a", encoding="utf-8")
                watcher_proc = subprocess.Popen(
                    watcher_cmd, cwd=_srv().EXAMPLES, env=env, stdout=watch_fh, stderr=subprocess.STDOUT)
                perf_timeline.mark("run.watcher_spawned", run_id=task_id,
                                   pid=watcher_proc.pid)
            # Monitor 监视进程（与判定方式正交）：哨兵同门（--stop-file /
            # --pause-file 与判定头共享）——run 收口时它随停止哨兵自行退出，
            # 不参与启动握手（监视缺席不挡发车，日志落 <run>/monitor.log）。
            if monitor_cmd is not None:
                open(monitor_log_path, "w", encoding="utf-8").close()
                monitor_fh = open(monitor_log_path, "a", encoding="utf-8")
                monitor_proc = subprocess.Popen(
                    monitor_cmd, cwd=_srv().EXAMPLES, env=env,
                    stdout=monitor_fh, stderr=subprocess.STDOUT)
                perf_timeline.mark("run.monitor_spawned", run_id=task_id,
                                   pid=monitor_proc.pid)
            if loop_cmd is not None:
                # Bounded single-use prewarm: a ready standby is claimed with
                # exactly this run's argv/env/cwd/log and calls motion_loop.main()
                # once. If no ready worker exists, this is a normal cold Popen.
                # Once claim starts writing job bytes it either returns the
                # claimed Popen or raises; it never silently cold-falls back
                # (which could duplicate motion).
                prewarm_claim = motion_prewarm.claim(
                    argv=list(loop_cmd[1:]),
                    env=env,
                    cwd=_srv().EXAMPLES,
                    log_path=log_path,
                    run_id=task_id,
                )
                if prewarm_claim is not None:
                    loop_proc = prewarm_claim.proc
                    # Keep the Popen-facing command line faithful to the cold
                    # launch for observability; lifecycle uses pid/poll/wait.
                    try:
                        loop_proc.args = list(loop_cmd)
                    except Exception:
                        pass
                else:
                    log_fh = open(log_path, "w", encoding="utf-8")
                    loop_proc = subprocess.Popen(
                        loop_cmd, cwd=_srv().EXAMPLES, env=env, stdout=log_fh, stderr=subprocess.STDOUT)
                perf_timeline.mark("run.motion_spawned", run_id=task_id,
                                   pid=loop_proc.pid)
                _srv()._await_startup(loop_proc, log_path, startup)
                perf_timeline.mark("run.startup_confirmed", run_id=task_id,
                                   started=startup.get("started"),
                                   error=startup.get("error"))
                # 运动环常驻等待：接管（/takeover）不再退出环路——环路原地悬停
                # 交出机械臂并落 ack 应答，本线程轮询到应答即拉起厂商遥操任务；
                # 「取消接管」由端点 STOP 遥操并撤哨兵，环路自行无缝恢复模型驱动。
                # 环路只在停止哨兵/cycle 预算耗尽时退出。往返接管期间进程、指令
                # 清单、cycle 预算全程不变（观测/判定/录制也照跑）。
                while loop_proc.poll() is None:
                    # 失败转接管（takeover_on_error）：AI 判定头确认 error 后不落
                    # 停止哨兵、改落接管请求哨兵。这里消费它 = 等价操作员按下
                    # 「接管」：按本 run 接管设定走全套流程（回放开着就先进 replay
                    # 相位等摇杆回放操作再确认；理由必填开着先扣门等理由）。
                    # enter_only：已在 回放/交接/接管 相位时幂等不动。
                    if os.path.exists(takeover_request_file):
                        try:
                            os.remove(takeover_request_file)
                        except OSError:
                            pass
                        else:
                            try:
                                _tk_payload, _tk_code = _srv()._takeover_payload(
                                    enter_only=True, source="watcher_error")
                            except Exception as _tk_exc:
                                print(f"[takeover] run {task_id}: 失败转接管请求"
                                      f"受理失败 ({type(_tk_exc).__name__}: {_tk_exc})",
                                      flush=True)
                            else:
                                if _tk_payload.get("ok"):
                                    print(
                                        f"[takeover] run {task_id}: AI 判定确认失败"
                                        f"——按接管设定转入人工接管（相位 "
                                        f"{_tk_payload.get('takeover')}；机械臂"
                                        "等接管操作）",
                                        flush=True)
                    with _srv()._state_lock:
                        # awaiting_reason = modal 接管等理由中：哨兵已落、机械臂
                        # 原地悬停，但厂商遥操只许在理由解除扣门后拉起。
                        want_takeover = (
                            _srv()._takeover["task_id"] == task_id
                            and _srv()._takeover["phase"] == "requested"
                            and not _srv()._takeover.get("awaiting_reason")
                        )
                    if want_takeover and os.path.exists(takeover_ack_file):
                        # 锁只保护“是否仍要 START”的决策，不覆盖控制矩阵切换；
                        # 否则二次点击/终止拿不到锁。motion 还会实时检查同一个
                        # takeover_file，撤哨兵后快速回退模型矩阵。
                        with _srv()._takeover_lock:
                            with _srv()._state_lock:
                                still_requested = (
                                    _srv()._takeover["task_id"] == task_id
                                    and _srv()._takeover["phase"] == "requested"
                                )
                            should_start = (
                                still_requested
                                and os.path.exists(takeover_file)
                            )
                        if should_start:
                            with _srv()._state_lock:
                                session_id = _srv()._takeover.get("session_id")
                                takeover_source = _srv()._takeover.get("source")
                                requested_at = _srv()._takeover.get("requested_at")
                            yielded_at = time.time()
                            _srv()._takeover_audit_event(
                                task_id, "takeover_model_yielded",
                                session_id=session_id,
                                source=takeover_source,
                                handoff_duration_ms=(
                                    round(max(0.0, yielded_at - float(requested_at))
                                          * 1000.0, 1)
                                    if requested_at is not None else None
                                ),
                            )
                            try:
                                teleop_info = _srv()._teleop_start(task_id, takeover=True)
                            except Exception as exc:
                                # 若仍是本次请求，失败并恢复模型；若等待期间已
                                # 二次点击/终止，则这是正常取消，不覆盖 idle。
                                with _srv()._takeover_lock:
                                    with _srv()._state_lock:
                                        failed_request = (
                                            _srv()._takeover["task_id"] == task_id
                                            and _srv()._takeover["phase"] == "requested"
                                        )
                                        if failed_request:
                                            _srv()._takeover["phase"] = "failed"
                                            _srv()._takeover["error"] = (
                                                f"{type(exc).__name__}: {exc}"
                                            )
                                if _srv()._teleop_state.get("active"):
                                    # An unconfirmed cancellation must not give motion back to the model.
                                    with _srv()._state_lock:
                                        _srv()._takeover["phase"] = "active"
                                else:
                                    for _path in (takeover_file, takeover_ack_file):
                                        try:
                                            os.remove(_path)
                                        except OSError:
                                            pass
                                    _srv()._takeover_resume_after_handoff(task_id)
                                if failed_request:
                                    _srv()._takeover_audit_event(
                                        task_id, "takeover_failed",
                                        session_id=session_id,
                                        source=takeover_source,
                                        stage="vendor_start",
                                        handoff_duration_ms=round(
                                            max(0.0, time.time() - yielded_at)
                                            * 1000.0, 1),
                                        error=f"{type(exc).__name__}: {exc}",
                                    )
                                    print(
                                        f"[takeover] run {task_id}: RAP 遥操启动失败；"
                                        f"控制权保留={_srv()._teleop_state.get('active')} "
                                        f"({type(exc).__name__}: {exc})",
                                        flush=True,
                                    )
                                else:
                                    _srv()._takeover_audit_event(
                                        task_id, "takeover_cancelled",
                                        session_id=session_id,
                                        source=takeover_source,
                                        stage="vendor_start_race",
                                        handoff_duration_ms=(
                                            round(max(0.0, time.time()
                                                      - float(requested_at))
                                                  * 1000.0, 1)
                                            if requested_at is not None else None
                                        ),
                                    )
                                    print(
                                        f"[takeover] run {task_id}: 接管交权"
                                        "已取消，模型继续驱动",
                                        flush=True,
                                    )
                            else:
                                # START 可能刚完成时请求被撤；这种窄竞态必须
                                # 立即关闭已开的人工通道，绝不能把已取消请求
                                # 又翻回 active。
                                with _srv()._takeover_lock:
                                    with _srv()._state_lock:
                                        accept_started = (
                                            _srv()._takeover["task_id"] == task_id
                                            and _srv()._takeover["phase"] == "requested"
                                            and os.path.exists(takeover_file)
                                        )
                                        if accept_started:
                                            active_at = time.time()
                                            _srv()._takeover["phase"] = "active"
                                            _srv()._takeover["error"] = None
                                            _srv()._takeover["active_at"] = active_at
                                    if not accept_started:
                                        _srv()._teleop_stop(
                                            "takeover cancelled during trigger handoff",
                                            task_id=task_id,
                                        )
                                if not accept_started:
                                    _srv()._takeover_audit_event(
                                        task_id, "takeover_cancelled",
                                        session_id=session_id,
                                        source=takeover_source,
                                        stage="after_vendor_start",
                                        handoff_duration_ms=(
                                            round(max(0.0, time.time()
                                                      - float(requested_at))
                                                  * 1000.0, 1)
                                            if requested_at is not None else None
                                        ),
                                    )
                                    print(
                                        f"[takeover] run {task_id}: 交权完成前请求"
                                        "已取消，人工通道已立即关闭",
                                        flush=True,
                                    )
                                    continue
                                _srv()._takeover_trajectory_start(
                                    task_id, session_id, takeover_source)
                                _srv()._takeover_audit_event(
                                    task_id, "takeover_active",
                                    session_id=session_id,
                                    source=takeover_source,
                                    handoff_duration_ms=(
                                        round(max(0.0, active_at
                                                  - float(requested_at))
                                              * 1000.0, 1)
                                        if requested_at is not None else None
                                    ),
                                    vendor_task_type=teleop_info.get("task_type"),
                                    vendor_task_status=teleop_info.get("task_status"),
                                )
                                # 按钮交权完成：只撤本次 requested 阶段创建的
                                # 联动暂停，让 Watcher/记忆 lane 继续；
                                # 操作员原先的手动暂停仍然保留。
                                _srv()._takeover_resume_after_handoff(task_id)
                                _srv()._run_meta_patch(task_id, {
                                    "takeover": {"at": time.time(),
                                                 "from": "model",
                                                 "to": "teleop"},
                                })
                                print(
                                    f"[takeover] run {task_id}: 已接管，人工"
                                    f"遥操中（模型原地悬停；「取消接管」可无缝"
                                    f"恢复模型驱动）",
                                    flush=True,
                                )
                    # 接管交接期间 100Hz 对账：把「运动环已收手 ack → 拉起遥操」
                    # 的轮询延迟压到 ~10ms 级（原 20Hz 最多拖慢 50ms）。
                    time.sleep(0.01)
                loop_rc = loop_proc.returncode
                # 环路正式退出的第一时间就记录 exit.json——watcher 可能在终局
                # finalize 时读它，「哨兵前必有 exit.json」的时序约束不能依赖
                # finally 才把文件落出来。
                if with_vla and not os.path.exists(exit_path):
                    # indent=None + newline=False 逐字保留旧直写的紧凑单行字节；
                    # 尽力而为契约不变（任何异常吞掉，绝不负累收割主流程）。
                    try:
                        json_store.write_json(
                            exit_path,
                            {"rc": loop_rc, "exited_at": time.time()},
                            indent=None, newline=False)
                    except Exception:
                        pass
            elif watcher_proc is not None:
                # watcher-only: no driver to validate — confirm the watcher came up on its
                # own log, then hold until it exits on its own (a confirmed verdict also
                # touches the stop sentinel, which IS the terminal condition here).
                _srv()._await_startup(watcher_proc, watch_log_path, startup, phase_names=("watcher_start",))
                # 【死锁修复(2026-08 审计)】这里不能再用无超时 wait()：watcher 楔死
                # (DNS 解析挂起 / SIGSTOP 等进程不死也不退)时 wait() 永不返回，而
                # _srv()._run_lock.release() 与"写停哨兵 + 宽限 + kill"的收割逻辑全在
                # finally 里、排在本阻塞点之后——/run 槽位永久 409，平台 API 面
                # 没有任何恢复手段。改为有界收割循环：正常路径与 wait() 等价
                # (50ms 轮询开销可忽略)；停哨兵（/stop、/terminate 或判定终局落盘，
                # 与 finally 收割用同一个 stop_file）已存在且存活超过 _srv().REAP_GRACE_S
                # 宽限仍不退时，就地升级 kill()——语义与 finally 收割"哨兵 + 宽限
                # + kill"一致，只是提前到这里执行，保证 run 线程必然走到 finally
                # 释放槽位。
                while watcher_proc.poll() is None:
                    if os.path.exists(stop_file):
                        try:
                            sentinel_age = time.time() - os.path.getmtime(stop_file)
                        except OSError:
                            # 哨兵在 exists 与 getmtime 之间被清理的竞态：按"刚落盘"
                            # 处理，下一轮循环重查。
                            sentinel_age = 0.0
                        if sentinel_age > _srv().REAP_GRACE_S:
                            watcher_proc.kill()
                            # kill 后有界回收（对齐 finally 收割的 wait(timeout=5)）：
                            # 即使极端 D 状态下 kill 暂不生效，也不在这里无限等——
                            # 线程必须前进到 finally 释放 /run 槽位。
                            try:
                                watcher_proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                pass
                            break
                    time.sleep(0.05)
                watcher_rc = watcher_proc.returncode
            elif external_watcher and not with_vla:
                # Manual execution with agent/none: the operator drives the
                # vendor teleop session; there is no child process to confirm.
                # Publish a truthful started event, then hold until an explicit
                # stop/terminate (no verdict is invented).
                startup["started"] = True
                startup["done"].set()
                while not os.path.exists(stop_file):
                    time.sleep(0.05)
        except Exception as exc:
            startup["started"] = False
            startup["error"] = f"cerebellum launch error: {type(exc).__name__}: {exc}"
            startup["done"].set()
        finally:
            # 收尾链分段打点（2026-09-16）：loop 退出后的收割链此前在
            # timing.jsonl 里是整段黑箱——实测「exit→记录关闭」p50 102s、离群
            # 887s 完全无从归因。每段边界 record 成 run.close.<stage> span；
            # 不改控制流，只在既有边界落时间戳。
            _close_t0 = time.perf_counter_ns()

            def _close_stage(name: str, t0: int) -> int:
                t1 = time.perf_counter_ns()
                perf_timeline.record(name, run_id=task_id, start_ns=t0, end_ns=t1)
                return t1

            # Revoke motion before any monitor/media teardown. A crashed
            # worker cannot run its own cleanup, and a stuck archive writer
            # must not defer stop or permit a delegated executor to keep moving.
            # A delegated root stays blocked until teleop/replay confirms exit;
            # the existing later revoke retries release after that cleanup.
            if command_service is not None and command_owner:
                _quiesce_control(command_service, command_owner, task_id, 'before_recording_freeze')
            _close_t0 = _close_stage("run.close.control_quiesce", _close_t0)

            if log_fh is not None:
                try:
                    log_fh.close()
                except Exception:
                    pass
            if monitor_fh is not None:
                try:
                    monitor_fh.close()
                except Exception:
                    pass
            # The monitor is observation-only. Stop its CPU/network work now,
            # but reap it only after releasing the motion admission lock.
            # A stuck VLM request must not delay recording freeze or next run.
            _signal_observer_stop(monitor_proc)
            _close_t0 = _close_stage("run.close.monitor_signal", _close_t0)
            # Record the loop exit FIRST — the watcher wakes on the stop sentinel and reads
            # this JSON during _finalize; writing it after the sentinel would race the mail.
            # (Watcher-only runs have no VLA to reap: no exit.json is produced at all.)
            # The run block already wrote it the moment the loop exited (see above);
            # keep this as the fallback for the exceptional exits.
            if with_vla and not os.path.exists(exit_path):
                # 同上：紧凑单行字节逐字保留，异常吞掉不拖垮 finalize。
                try:
                    json_store.write_json(
                        exit_path,
                        {"rc": loop_rc, "exited_at": time.time()},
                        indent=None, newline=False)
                except Exception:
                    pass
            # 判定生效即冻结录制（replay-alignment-audit.md F2）：loop 进程退出
            # = 终局已定，此刻先停回放采样与厂商 bag（StopRecord 后台走，厂商
            # 压缩等待不阻塞归位）。下方收割链（遥操 STOP / joint-zero 归位 /
            # watcher 收割宽限 ≤20s / memory 收割 ~5s / 兜底邮件）的秒级收尾
            # 不再被采进视频与 bag——「判定后多录 3~5s」的尾巴由此掐断。
            # 幂等 + 尽力而为：冻结失败时 _srv()._recording_finish 的原路径仍然兜底。
            if recording_ctx is not None:
                try:
                    _srv()._recording_freeze(recording_ctx)
                except Exception:
                    pass
            _close_t0 = _close_stage("run.close.recording_freeze", _close_t0)
            # Legacy motion/watcher processes may exit without ever submitting
            # a canonical terminal event.  Reconcile the durable coordinator
            # before clearing _srv()._active so the API/UI cannot expose a stale
            # ``phase=running`` snapshot after a run has already ended.
            try:
                _srv()._runtime_finalize_legacy(
                    task_id,
                    reason=("legacy_run_exit" if loop_rc in (None, 0)
                            else "legacy_run_error"),
                    loop_rc=loop_rc, watcher_rc=watcher_rc,
                )
            except Exception as exc:
                print(f"[runtime] finalization failed for {task_id}: "
                      f"{type(exc).__name__}: {exc}", flush=True)
            _close_t0 = _close_stage("run.close.runtime_finalize", _close_t0)
            # 发射槽先行释放:loop 进程退出后再无执行器(watcher/memory/录像/元数据
            # 全是记账,不驱动物理),task_result 语义即"槽已让出"——大脑的乐观下一段
            # 在终局邮件后毫秒级派发下一条 /run,槽若压到收割+录像之后才放,新任务必吃
            # 409 忙碌窗口(实机实测窗口常态数百 ms,带录像时可达秒级)。
            # clear 与 release 必须成对移动:新 run 的 _srv()._active 写入只发生在 acquire 之后,
            # 严格晚于本线程的 clear,不存在相互覆盖。
            with _srv()._state_lock:
                _srv()._active["_execution_source"] = None
                _srv()._active["instruction"] = None
                _srv()._active["task"] = None
                _srv()._active["detail"] = None
                _srv()._active["task_id"] = None
                _srv()._active["source"] = None
                _srv()._active["card_id"] = None
                _srv()._active["operator_id"] = None
                _srv()._active["vla_backend"] = None
                _srv()._active["vla_uri"] = None
                _srv()._active["cycles"] = None
                _srv()._active["run_mode"] = None
                _srv()._active["execution_scheme"] = None
                _srv()._active["monitor"] = None
                _srv()._active["human_assist"] = False
                _srv()._active["takeover_on_error"] = None
                _srv()._active["home_on_stop"] = None
                _srv()._active["quick_takeover"] = None
                _srv()._active["master_follow"] = None
                _srv()._active["takeover_replay"] = None
                _srv()._active["takeover_replay_speed_ratio"] = None
                _srv()._active["home_on_stop_triggers"] = None
                _srv()._active["takeover_parallel_reason"] = None
                _srv()._active["takeover_reason_required"] = None
                _srv()._active["takeover_judge_equivalent"] = None
                _srv()._active["takeover_judge_equivalent_state"] = None
                _srv()._active["error_reason_required"] = None
                _srv()._active["complete_reason_required"] = None
                _srv()._active["correction_reason_required"] = None
                _srv()._active["takeover_reason_toast"] = None
                _srv()._active["takeover_reason_auto_send"] = None
                _srv()._active["watcher_type"] = None
                _srv()._active["watcher_scheme"] = None
                _srv()._active["watcher_params"] = None
                _srv()._active["watcher_state"] = None
                _srv()._active["watcher_progress"] = None
                _srv()._active["watcher_backend"] = None
                _srv()._active["watcher_states"] = None
                _srv()._active["enforce_stop"] = None
                _srv()._active["confirm_n"] = None
                _srv()._active["plan_file"] = None
                _srv()._active["runtime_file"] = None
                _srv()._active["runtime_revision"] = None
                _srv()._active["runtime_overrides"] = None
                _srv()._active["started_at"] = None
                _srv()._active["record_video"] = None
                _srv()._active["record_skip"] = None
                _srv()._active["proc"] = None
                _srv()._active["prompt_variant"] = None
                _srv()._active["startup_state"] = None
                _srv()._active["startup_error"] = None
                _srv()._active["startup_ready_at"] = None
            _close_t0 = _close_stage("run.close.slot_release", _close_t0)
            # 终局记账先行（2026-09-16 实测优化）：run.json 的 finished 原来要等
            # 整条收割链（watcher 宽限 ≤20s + 厂商 bag 停止 join ≤70s + 兜底邮件
            # + 收尾 finalize）才写——任务列表「进行中」p50 拖 102s（最差 887s），
            # 而机械臂在 /terminate 的 SafeStop 早已冻住、发射槽也刚在上面让出，
            # 操作员看到的是「早就停了却一直显示运行中」。终局字段在槽释放点
            # 一次写齐；收割链末尾的原 patch 降级为「更富刷新」（watcher 收割后
            # watcher_rc/verdict 可能变富才补写）——ended_at/duration_s 永不再写：
            # 它们的语义是「任务何时真正结束」，不是「记账何时写完」。
            _srv()._run_meta_patch(task_id, {
                "status": "finished",
                "loop_rc": loop_rc,
                "watcher_rc": watcher_rc,
                "ended_at": time.time(),
                "duration_s": round(time.time() - started_at, 1),
                "verdict": (_srv()._watch_verdict(task_id)
                            if with_watcher else None),
                "watcher_state": "finished",
                "takeover_summary": _srv()._takeover_audit_summary(task_id),
            })
            _close_t0 = _close_stage("run.close.terminal_record", _close_t0)
            # 厂商遥操任务与 run 同生命周期：任何收尾路径（自然 / 手动终止 /
            # 判定终局）都汇到本 finally——owner 校验后同步向厂商发 STOP，
            # 操作员松手后机械臂不滞留在遥操模式。home_on_stop（默认开）时
            # 不论有无遥操会话都统一触发关节回零（见 _srv()._auto_home_on_run_end），
            # 机械臂不停留在结束位姿。
            with _srv()._state_lock:
                takeover_phase_at_end = (
                    _srv()._takeover.get("phase")
                    if _srv()._takeover.get("task_id") == task_id else "idle"
                )
                takeover_session_at_end = _srv()._takeover.get("session_id")
                takeover_source_at_end = _srv()._takeover.get("source")
                takeover_requested_at_end = _srv()._takeover.get("requested_at")
                takeover_active_at_end = _srv()._takeover.get("active_at")
            teleop_stopped = _srv()._teleop_stop(
                f"run {task_id} ended", task_id=task_id, retry_release=True,
                retry_when_finished=True)
            # F5.2: 遥操落地退出的物理时刻（active 段终点），早于事件落盘。
            teleop_stopped_at_end = time.time()
            if takeover_phase_at_end == "active":
                trajectory = _srv()._takeover_trajectory_stop(task_id, "run_ended")
                if trajectory is not None:
                    _srv()._takeover_audit_event(
                        task_id, "trajectory_summary",
                        session_id=takeover_session_at_end,
                        source=takeover_source_at_end,
                        trajectory=trajectory,
                    )
                ended_takeover_at = time.time()
                _srv()._takeover_audit_event(
                    task_id, "takeover_run_ended",
                    session_id=takeover_session_at_end,
                    source=takeover_source_at_end,
                    active_duration_ms=(
                        round(max(0.0, ended_takeover_at
                                  - float(takeover_active_at_end)) * 1000.0, 1)
                        if takeover_active_at_end is not None else None
                    ),
                    teleop_stopped=bool(teleop_stopped),
                    requested_at_unix_ms=(
                        int(float(takeover_requested_at_end) * 1000)
                        if takeover_requested_at_end is not None else None),
                    teleop_stopped_at_unix_ms=(
                        int(teleop_stopped_at_end * 1000)
                        if teleop_stopped else None),
                )
                if not teleop_stopped:
                    _srv()._takeover_audit_event(
                        task_id, "takeover_stop_failed",
                        session_id=takeover_session_at_end,
                        source=takeover_source_at_end,
                        stage="run_end",
                        error="厂商遥操退出失败",
                    )
            elif takeover_phase_at_end == "requested":
                _srv()._takeover_audit_event(
                    task_id, "takeover_cancelled",
                    session_id=takeover_session_at_end,
                    source=takeover_source_at_end,
                    stage="run_end_before_active",
                    handoff_duration_ms=(
                        round(max(0.0, time.time()
                                  - float(takeover_requested_at_end)) * 1000.0, 1)
                        if takeover_requested_at_end is not None else None
                    ),
                )
            elif takeover_phase_at_end == "replay":
                _srv()._takeover_replay_axis_sender_stop()
                replay_stop = None
                try:
                    replay_stop = _srv()._platform_replay_control_stop(
                        "run_end_during_replay")
                except Exception as exc:
                    replay_stop = {"ok": False, "active": True,
                                   "error": f"{type(exc).__name__}: {exc}"}
                    _srv()._takeover_audit_event(
                        task_id, "takeover_replay_control_stop_failed",
                        session_id=takeover_session_at_end,
                        source=takeover_source_at_end,
                        error=replay_stop["error"],
                    )
                if not isinstance(replay_stop, dict):
                    replay_stop = {"ok": False, "active": True,
                                   "error": "invalid replay stop result"}
                if replay_stop.get("active"):
                    # The replay worker still owns motion.  Do not toggle
                    # master-follow while it may still drive the arm; keep
                    # the reservation/barrier in place and report truthfully.
                    _srv()._takeover_audit_event(
                        task_id, "takeover_replay_stop_unconfirmed",
                        session_id=takeover_session_at_end,
                        source=takeover_source_at_end,
                        error=replay_stop.get("error") or "replay still active",
                    )
                else:
                    follow_ok = False
                    try:
                        follow = _srv()._platform_replay_follow(False)
                        if isinstance(follow, dict) and not follow.get("ok", True):
                            _srv()._takeover_audit_event(
                                task_id, "takeover_replay_follow_release_failed",
                                session_id=takeover_session_at_end,
                                source=takeover_source_at_end,
                                error=follow.get("error") or "follow release rejected",
                            )
                        else:
                            follow_ok = True
                    except Exception as exc:
                        _srv()._takeover_audit_event(
                            task_id, "takeover_replay_follow_release_failed",
                            session_id=takeover_session_at_end,
                            source=takeover_source_at_end,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    if follow_ok:
                        with _srv()._state_lock:
                            if (_srv()._takeover.get("task_id") == task_id
                                    and _srv()._takeover.get("phase") == "replay"):
                                _srv()._takeover["replay_control_active"] = False
                    _srv()._takeover_audit_event(
                        task_id, "takeover_cancelled",
                        session_id=takeover_session_at_end,
                        source=takeover_source_at_end,
                        stage="run_end_during_replay",
                        handoff_duration_ms=(
                            round(max(0.0, time.time()
                                      - float(takeover_requested_at_end)) * 1000.0, 1)
                            if takeover_requested_at_end is not None else None
                        ),
                    )
            _close_t0 = _close_stage("run.close.teleop_and_takeover_audit", _close_t0)
            release_errors = None
            if command_service is not None and command_owner:
                release_errors = _quiesce_control(
                    command_service, command_owner, task_id, 'after_takeover_cleanup')
            # Physical replay/takeover cleanup must be proven before any
            # home motion is scheduled.  Reset may raise while replay still
            # owns motion; the gateway/replay barrier stays in place and the
            # local slot is released in finally below.
            try:
                _complete_run_cleanup(
                    _srv(), task_id,
                    release_errors=release_errors,
                    startup_started=startup.get("started"),
                    execution_scheme=execution_scheme,
                    takeover_phase=takeover_phase_at_end,
                    home_on_stop=home_on_stop,
                    home_on_stop_triggers=home_on_stop_triggers,
                    home_duration_s=home_duration_s,
                    execution_source=execution_source,
                )
            finally:
                _srv()._release_run_lock()
            _close_t0 = _close_stage("run.close.lock_release", _close_t0)
            # Replenish the one idle prewarm standby only after this run released
            # admission and only when no other run is active. The pool adds a
            # short grace and re-checks the motion-active callback before it
            # spawns, so replenishment never competes with a first command.
            try:
                with _srv()._state_lock:
                    prewarm_idle = not _srv()._active.get("task_id")
                if prewarm_idle:
                    motion_prewarm.replenish()
            except Exception as exc:  # noqa: BLE001 - prewarm is an optimization
                print(f"[motion-prewarm] replenish failed: "
                      f"{type(exc).__name__}: {exc}", flush=True)
            _reap_observer(monitor_proc)
            _close_t0 = _close_stage("run.close.monitor_reap", _close_t0)
            # reap the watcher: signal + grace + kill (mirrors run_vla.sh). _srv().REAP_GRACE_S is
            # generous so the watcher's fast memory-only _finalize + mail always finishes first.
            if watcher_proc is not None and watcher_proc.poll() is None:
                try:
                    if not os.path.exists(stop_file):
                        open(stop_file, "w").close()
                    for _ in range(int(_srv().REAP_GRACE_S / 0.2)):
                        if watcher_proc.poll() is not None:
                            break
                        time.sleep(0.2)
                    if watcher_proc.poll() is None:
                        watcher_proc.kill()
                    watcher_proc.wait(timeout=5)
                except Exception:
                    pass
            if watch_fh is not None:
                try:
                    watch_fh.close()
                except Exception:
                    pass
            _close_t0 = _close_stage("run.close.watcher_reap", _close_t0)
            # Guaranteed terminal feedback — every run ends with a task_result trigger,
            # like a complete/error verdict does:
            #  - run_mode=vla: no watcher exists at all; this mode-aware report is the
            #    ONLY terminal signal, so it lands in the outbox even with no brain
            #    inbox configured (a budget-exhausted end shows up instead of dying
            #    silently), and POSTs once a reply address exists (request value /
            #    caller-supplied brain_url; with no target it remains spool-only).
            #  - joint/watcher modes: the watcher already mails on EVERY terminal
            #    condition (spooled + POSTed); only backstop it when a brain inbox is
            #    configured yet no result-marker proves the watcher's POST landed.
            # External-Agent/passive runs have no watcher result-marker; this
            # terminal report is the ONLY task_result, so it must always land
            # (spooled locally even without a brain inbox).
            terminal_report_needed = (run_mode == "vla" or external_watcher or (
                bool(brain_url) and not os.path.exists(result_marker)
            ))
            if external_watcher:
                # No late decision may mutate the run once the loop is gone.
                agent_watcher.revoke(_srv()._run_file(
                    task_id, agent_watcher.CREDENTIAL_FILENAME))
            if terminal_report_needed:
                stopped_by = None
                if run_mode == "vla" or external_watcher:
                    # A text sentinel means an operator /stop or /terminate; its absence
                    # means the loop burned its cycle budget on its own.
                    stopped_by = "terminate" if os.path.exists(stop_file) and os.path.getsize(stop_file) > 0 else "budget"
                _srv()._send_fallback_result(
                    brain_url, brain_id, task_id, instruction, loop_rc, started_at,
                    run_mode=run_mode, stopped_by=stopped_by,
                    watcher_scheme=watcher_scheme, group_id=group_id)
            _close_t0 = _close_stage("run.close.fallback_mail", _close_t0)
            if recording_ctx is not None:
                try:
                    # 收尾队列化（2026-09-16）：这里只做秒级 collect（冻结收账/
                    # 停会话/归档/拷帧/state.json 落盘），分钟级重头（编码/zip/
                    # tar 导出/manifest 定稿）交 finalize_queue 的 worker 后台
                    # 推进——run 线程在判定生效后即让出发射槽与 HTTP 响应。
                    # takeover_summary/idle_probe 由 server 在 worker 侧注入
                    # （finalize_queue.set_*），不再经 run 线程传。
                    _srv()._recording_enqueue_finish(
                        recording_ctx, log_path, watch_log_path, exit_path,
                        loop_rc)
                except Exception as exc:
                    try:
                        from recording_profile import recording_link

                        _srv()._write_json(os.path.join(recording_ctx["package_dir"], "manifest.json"), {
                            "schema_version": 1,
                            **recording_link(recording_ctx),
                            "record_request_id": recording_ctx.get("record_request_id"),
                            "started_at_unix_ms": recording_ctx["started_ms"],
                            "ended_at_unix_ms": recording_ctx.get("freeze_ms"),
                            "task_id": task_id,
                            "status": "error",
                            "recording": True,
                            "record_video": bool(recording_ctx.get("record_video")),
                            "loop_rc": loop_rc,
                            "errors": [f"recording finalize: {type(exc).__name__}: {exc}"],
                        })
                    except Exception:
                        pass
            _close_t0 = _close_stage("run.close.recording_finish", _close_t0)
            # Final permanent record refresh（终局字段已在槽释放点写过，见上方
            # 「终局记账先行」注释）：这里只补收割链可能变富的值（watcher 收割
            # 后的 watcher_rc / verdict / takeover_summary）。ended_at/duration_s
            # 故意不再写——保持「任务何时真正结束」的语义。
            external_verdict = None
            if external_watcher:
                try:
                    runtime = _srv()._runtime_for_task(task_id, create=False)
                    snap = runtime.snapshot() if runtime is not None else None
                    if (snap is not None
                            and snap.phase in {"stopped", "terminated"}
                            and snap.watcher_state in {"complete", "error"}):
                        external_verdict = snap.watcher_state
                except (OSError, TypeError, ValueError):
                    external_verdict = None
            _srv()._run_meta_patch(task_id, {
                "status": "finished",
                "loop_rc": loop_rc,
                "watcher_rc": watcher_rc,
                "verdict": (external_verdict if external_watcher
                            else _srv()._watch_verdict(task_id) if with_watcher
                            else None),
                "watcher_state": external_verdict or "finished",
                "takeover_summary": _srv()._takeover_audit_summary(task_id),
            })
            for sentinel in (stop_file, pause_file, verdict_file, correction_file,
                             hold_file, human_assist_file, takeover_file, takeover_ack_file,
                             takeover_request_file, _srv()._takeover_pause_owner(task_id)):
                try:
                    os.remove(sentinel)
                except OSError:
                    pass
            # _srv()._active 清理 + _srv()._run_lock 释放已提前到 loop 退出之后(发射槽语义,
            # 见上文注释);此处只剩本任务目录下的记账收尾。
            perf_timeline.record(
                "run.lifecycle_complete", run_id=task_id,
                start_ns=launch_started_ns, loop_rc=loop_rc,
                watcher_rc=watcher_rc,
            )

    with _srv()._state_lock:
        # Atomic cutover with /stop: if a stop invalidated this admission
        # before active publication, abort before spawning a worker.  Once
        # this block publishes the task id, a later /stop writes the normal
        # per-task sentinel and the child observes it.
        if (admission_epoch is not None
                and _srv()._stop_epoch != admission_epoch):
            raise RunAdmissionCancelled(
                "任务受理被停止请求取消（启动前）")
        if admission_cancelled is not None and admission_cancelled():
            raise RunAdmissionCancelled("任务受理被停止请求取消（启动前）")
        _srv()._active["instruction"] = display
        _srv()._active["task"] = task or None
        _srv()._active["detail"] = detail or None
        _srv()._active["task_id"] = task_id
        _srv()._active["_execution_source"] = execution_source
        _srv()._active["source"] = source
        # 数采溯源对（批次 3b）：_snapshot 直播读取（数采操作台按卡片分组历史）。
        _srv()._active["card_id"] = card_id
        _srv()._active["operator_id"] = operator_id
        _srv()._active["vla_backend"] = vla_option["id"] if vla_option else None
        _srv()._active["vla_uri"] = vla_option["uri"] if vla_option else None
        _srv()._active["cycles"] = cycles
        _srv()._active["run_mode"] = run_mode
        _srv()._active["execution_scheme"] = execution_scheme
        _srv()._active["human_assist"] = bool(human_assist)
        # 归位判断（数采/调试快线）：本 run 生效的行设 + 侧车参数落档；仅带
        # watcher 的 run 有意义（run_mode=vla 无判定头，快照/分闸侧车以
        # with_watcher 为准不起侧车）。
        _srv()._active["home_judge"] = bool(home_judge_enabled and with_watcher)
        _srv()._active["home_judge_tolerance_deg"] = float(home_judge_tolerance_deg)
        # 标定的 home 球心与半径（米；None = 按关节编码器零位判定）：与
        # 开关同闸门——判定头不在场的 run 不回声任何球心。
        _srv()._active["home_judge_ref_pos"] = (
            list(home_judge_ref_pos)
            if bool(home_judge_enabled and with_watcher)
            and home_judge_ref_pos else None)
        _srv()._active["home_judge_pos_tol_m"] = (
            float(home_judge_pos_tol_m)
            if bool(home_judge_enabled and with_watcher)
            and home_judge_ref_pos else None)
        _srv()._active["home_judge_settle_s"] = (
            float(home_judge_settle_s)
            if bool(home_judge_enabled and with_watcher) else None)
        # 无运动判失败：本 run 生效的行设落档（快照/直播口径同归位判断）。
        _srv()._active["motion_judge"] = bool(motion_judge_enabled and with_watcher)
        _srv()._active["motion_judge_timeout_s"] = (
            float(motion_judge_timeout_s)
            if bool(motion_judge_enabled and with_watcher) else None)
        _srv()._active["takeover_on_error"] = bool(takeover_on_error)
        _srv()._active["home_on_stop"] = bool(home_on_stop)
        _srv()._active["quick_takeover"] = bool(quick_takeover)
        _srv()._active["master_follow"] = (
            bool(master_follow) if master_follow is not None else None)
        _srv()._active["takeover_replay"] = bool(takeover_replay)
        _srv()._active["takeover_replay_speed_ratio"] = float(takeover_replay_speed_ratio)
        _srv()._active["home_on_stop_triggers"] = list(
            _srv()._AUTO_HOME_TRIGGER_DEFAULTS if home_on_stop_triggers is None
            else home_on_stop_triggers)
        _srv()._active["takeover_parallel_reason"] = bool(takeover_parallel_reason)
        _srv()._active["takeover_reason_required"] = bool(takeover_reason_required)
        _srv()._active["takeover_judge_equivalent"] = bool(takeover_judge_equivalent)
        _srv()._active["takeover_judge_equivalent_state"] = takeover_judge_equivalent_state
        _srv()._active["error_reason_required"] = bool(error_reason_required)
        _srv()._active["complete_reason_required"] = bool(complete_reason_required)
        _srv()._active["correction_reason_required"] = bool(correction_reason_required)
        _srv()._active["takeover_reason_toast"] = bool(takeover_reason_toast)
        _srv()._active["takeover_reason_auto_send"] = bool(takeover_reason_auto_send)
        # run_mode=vla launches no watcher — no judge at all, human clicks 409.
        _srv()._active["watcher_type"] = watcher_type if with_watcher else None
        _srv()._active["watcher_scheme"] = watcher_scheme if with_watcher else None
        # Monitor 本 run 落地值（操作台直播可见）：方案/是否带监视规则/邮件
        # 等级——详见 MAIL_PROTOCOL 监视节与 watcher 上下文的信箱读口。
        # 节奏/布局生效值取自 monitor_cmd 段解析的已构建 argv（委派 variant
        # 的 overrides 只在 provider 侧合并，argv 即唯一事实）。
        _srv()._active["monitor"] = (
            {"scheme": "mid_term",
             "watch_rules": bool(monitor_params.get("watch_rules")),
             "window_s": round(mp_window_s, 1), "interval_s": round(mp_interval_s, 1),
             "overlap": round(mp_window_s / mp_interval_s, 2) if mp_interval_s else None,
             "layout": mp_layout, "details": mp_details,
             "report_level": int(monitor_params.get("report_level") or 3),
             "alert_level": int(monitor_params.get("alert_level") or 1)}
            if monitor == "mid_term" else None)
        _srv()._active["watcher_state"] = (
            "running" if with_watcher_process
            else "waiting_agent" if watcher_scheme == "agent" else None)
        _srv()._active["watcher_progress"] = None
        _srv()._active["watcher_backend"] = watcher_backend if with_watcher else None
        _srv()._active["watcher_params"] = (
            copy.deepcopy(watcher_params or {}) if with_watcher else None)
        _srv()._active["watcher_states"] = (
            list(watcher_states) if watcher_states and with_watcher_process else None)
        # 接管理由输入方式（modal/parallel）记档溯源：与人侧判定交互同源记录。
        _srv()._run_meta_patch(task_id, {
            "takeover_parallel_reason": bool(takeover_parallel_reason),
            "takeover_reason_required": bool(takeover_reason_required),
            "takeover_judge_equivalent": bool(takeover_judge_equivalent),
            "takeover_judge_equivalent_state": takeover_judge_equivalent_state,
            "error_reason_required": bool(error_reason_required),
            "complete_reason_required": bool(complete_reason_required),
            "correction_reason_required": bool(correction_reason_required),
            "takeover_reason_toast": bool(takeover_reason_toast),
            "takeover_reason_auto_send": bool(takeover_reason_auto_send),
        })
        # Display value for the console (e.g. the human judge panel's hint): the
        # effective enforcement — absent = the watcher/env chain (default ON).
        _srv()._active["enforce_stop"] = (
            enforce_stop if with_watcher_process else None)
        # Effective 人工确认次数 displayed to the console + consulted by /verdict
        # 与人工辅助账本（_human_judgment_need）：人工键（human_confirm_n，副
        # 兜底 confirm_n）——AI 头/窗口感知由新增 link_ 键呈现。
        # human default is 1 (点击即确认); the automatic heads keep their own
        # per-runner defaults when no explicit value was sent.
        _srv()._active["confirm_n"] = (
            (eff_human_confirm_n or 1) if watcher_type == "human"
            else (eff_human_confirm_n or None)
        ) if with_watcher_process else None
        _srv()._active["human_confirm_n"] = (
            (eff_human_confirm_n or 1) if watcher_type == "human"
            else (eff_human_confirm_n or None)
        ) if with_watcher_process else None
        _srv()._active["link_confirm_n"] = (
            eff_link_confirm_n if watcher_backend == "kimi" else None
        ) if with_watcher_process else None
        _srv()._active["link_confirm_window"] = (
            eff_link_confirm_window if watcher_backend == "kimi" else None
        ) if with_watcher_process else None
        _srv()._active["prompt_variant"] = (
            "task_instruction" if task and detail
            else "task_only" if task
            else "instruction_only"
        )
        # 指令清单 sequencer 状态文件（_snapshot 直播读取；单指令 run 为 None）。
        _srv()._active["plan_file"] = plan_path
        _srv()._active["runtime_file"] = runtime_path
        _srv()._active["runtime_revision"] = runtime_overrides.revision(runtime_initial)
        _srv()._active["runtime_overrides"] = _srv()._runtime_public(runtime_initial)
        _srv()._active["started_at"] = started_at
        # 「录制视频」本 run 落地值：数据包录制每 run 恒开（回放包默认 per-run），
        # 本键只反映勾选「录制视频」的视频媒体那一路；/status 直播给操作台的
        # 录制计时器。None→实例默认；启动此处一定写布尔。
        _srv()._active["record_video"] = bool(
            recording_ctx and recording_ctx.get("record_video"))
        # 同上，录制跳过开关的落地值（/status 转成 active_record_skip_pause，
        # 让操作台计时器与收尾裁剪同一口径）。None = 未录制。
        _srv()._active["record_skip"] = (
            dict(recording_ctx.get("record_skip") or {}) if recording_ctx else None)
        _srv()._active["startup_state"] = "starting"
        _srv()._active["startup_error"] = None
        _srv()._active["startup_ready_at"] = None
    # The permanent per-task record: params at launch (the reap thread tops it up with
    # rc / ended_at / verdict), so /tasks can answer from metadata instead of log tails.
    # Terminal fields are reset explicitly — a re-run of the same task_id would otherwise
    # inherit the previous run's verdict until its own reap patches them again.
    _srv()._run_meta_patch(task_id, {
        "schema_version": 1,
        "task_id": task_id,
        "status": "running",
        "run_mode": run_mode,
        # 运动执行方案（model=模型驱动 / manual=人工遥操）；manual 的厂商遥操
        # 任务启停见 _teleop_state 与日志。
        "execution_scheme": execution_scheme,
        "simulation_pacing": pacing,
        "human_assist": bool(human_assist),
        # 失败转接管：本 run 是否把 AI 确认的 error 转为人侧接管。
        "takeover_on_error": bool(takeover_on_error),
        # 终止连带操作：遥操会话随 run 结束时是否自动关节回零（默认 ON）。
        "home_on_stop": home_on_stop,
        "home_duration_s": home_duration_s,
        "home_on_stop_triggers": list(
            _srv()._AUTO_HOME_TRIGGER_DEFAULTS
            if home_on_stop_triggers is None else home_on_stop_triggers),
        # 兼容旧字段；双扳机自动入口已停用，恒为 false。
        "quick_takeover": bool(quick_takeover),
        "takeover_replay": bool(takeover_replay),
        "master_follow": (
            bool(master_follow) if master_follow is not None else None),
        # 启动时刻的 System 0 执行层（分层模型溯源；选择与连通自检见 /system0）。
        "system0": execution_system0,
        "execution_target": execution_source.public_target(),
        "target": admitted_target,
        "target_pin": admitted_pin,
        "source": source,
        "instruction": instruction,
        "task": task,
        "detail": detail,
        # 指令清单（§4.2）：多步时 instruction 是「 → 」拼接的展示串，逐步文本在
        # 这里与 <run>/plan.json 里都是权威副本；None = 单指令旧调用。
        "instructions": instructions or None,
        # 逐步复核通道是否开启（§4.2.5.1 run 级记录）。
        "step_mail": bool(step_mail and instructions),
        # 判定帧落盘是否开启（仅 env 取证后门 CEREBELLUM_JUDGE_FRAME_DUMP；用户
        # 开关已整链移除。true 时 <run>/judge_frames/ 有按 seq 命名的三路原图，
        # /runs/<task_id>/judge_frames/<file> 提供回看；prompt 逐判落盘恒开）。
        # 规则判定头没有喂模型的帧/prompt 可落，恒 False（与 argv 裁剪一致）。
        "judge_frames": bool(frames_on and watcher_backend == "kimi"
                             and with_watcher and not rules_head),
        "cycles": cycles,
        "watcher_type": watcher_type if with_watcher else None,
        "watcher_scheme": watcher_scheme if with_watcher else None,
        "watcher_params": watcher_params or {},
        "watcher_capabilities": watcher_capabilities or {},
        "watcher_state": (
            "running" if with_watcher_process
            else "waiting_agent" if watcher_scheme == "agent" else None),
        "watcher_progress": None,
        "watcher_backend": watcher_backend if with_watcher else None,
        # 判定状态圈选（本次启用哪些；null = 能力全量）与圈选范围溯源——
        # task_result 回邮/analysis 脚本可据此还原当时的判定语义。
        "watcher_states": (
            list(watcher_states) if watcher_states and with_watcher else None),
        # Resolved lane state (contract §4.1): 进程内车道已整链退役（2026-10）——
        # mid 恒 False（中期唯一来源 = Monitor 邮件）；long = 本 run 有长期
        # 来源（通讯桥 / Monitor tier=long 邮件）。
        "mid_lane": bool(mid_lane) if with_watcher_process else False,
        "long_lane": bool(long_lane) if with_watcher_process else False,
        # Monitor 监视方案（2026-09，与判定方式正交）：中期唯一来源
        # （mid_term = 独立监视进程；none = 本 run 无监视——watcher 进程内
        # 记忆车道已随解析全关）。watcher-less run 恒 none。
        "monitor": monitor if with_watcher else "none",
        "monitor_params": (dict(monitor_params)
                          if monitor == "mid_term" else {}),
        # 外挂共享记忆进程（只服务人工判定头）已整链下线——记录一个恒 False
        # 的旧 echo 键，免旧的台账消费者按「外挂进程应在」解读回放。
        "memory": False,
        # 长期记忆桥 scope（§分层模型）：root task_id 共享文件 <RUNS_ROOT>/
        # long_memory/<scope>.txt——大脑邮件全量更新、小脑只读的副本。
        "memory_scope": memory_scope,
        "vla_backend": _srv()._active["vla_backend"],
        "vla_uri": _srv()._active.get("vla_uri"),
        "vla_backend_def": _srv()._control_public(copy.deepcopy(vla_option)) if vla_option else None,
        "runtime_file": runtime_path,
        "runtime_revision": runtime_overrides.revision(runtime_initial),
        "runtime_overrides": _srv()._runtime_public(runtime_initial),
        "recording": recording_ctx is not None,
        # 自动上传落地值（溯源：本 run 收尾是否自动上云；关 = 只人工点上传）。
        "auto_upload": bool(recording_ctx and recording_ctx.get("auto_upload")),
        # 以遥操启动本 run 落地值（溯源：本 run 是否发车即自动接管）。
        "start_teleop": bool(start_teleop),
        "grounding_id": grounding_id,
        # SAM3 grounding launch snapshot（None = 本次未开 grounding）。
        "grounding": (
            {"prompt": grounding_prompt, "threshold": float(grounding_threshold)}
            if grounding_prompt and with_vla
            else None
        ),
        # Launch preference after the executor's capability check. The worker
        # records negotiated capability and actual RTC execution in vla.log.
        "rtc": bool(rtc and vla_option) if with_vla else None,
        "brain_id": brain_id,
        "output_locale": output_locale,
        **({"link_prompt_profile": link_prompt_profile} if watcher_scheme == "link" else {}),
        # Long-horizon group membership (二级关联); None = 零散任务. The registry at
        # GROUPS_ROOT/<group_id>.json holds the canonical name + closed state — these
        # copies are the launch-time snapshot so /tasks needs no registry read per task.
        "group_id": group_id,
        "group_name": group_name,
        # 数采溯源对（任务卡片批次 3b）：None = 非卡片/未署名 run（键存在值 None
        # 的「显式无」语义同 group_id；/tasks 与回放按 card_id 关联任务卡片）。
        "card_id": card_id,
        "operator_id": operator_id,
        # 长期记忆快照（2026-10 重设计）：两个独立开关 + 派生展示档
        # （bridge|builtin|both|off；消费方是台账/回放展示）。记忆层专用端点
        # （memory_vlm_*）已退役：不再回显，老卡静默受理。
        "long_memory_bridge": (
            bool(long_memory_bridge) if with_watcher_process else False),
        "long_memory_builtin": (
            bool(long_memory_builtin) if with_watcher_process else False),
        "long_memory_mode": (
            long_memory_mode_echo if with_watcher_process else None),
        # 监视模型接入快照（2026-10 与判定解耦；run.json 不回显密钥——密钥
        # 只随 /run 传输不落盘，env 兜底亦不进台账）。
        "monitor_vlm_base_url": (monitor_vlm_base_url or None) if monitor == "mid_term" else None,
        "monitor_vlm_model": (monitor_vlm_model or None) if monitor == "mid_term" else None,
        # VLA 单拍推理硬超时（None = env 链：CEREBELLUM_VLA_TIMEOUT_S → 120；
        # compose 注入默认 3）：超时调大时首回包探测窗同步放宽（见上文 env 注释）。
        "vla_timeout_s": float(vla_timeout_s) if vla_timeout_s else None,
        # 纠错配置快照（§4.2）：None = watcher env 链/方案默认；仅 Link 方案生效。
        "correction": correction,
        "mistake_confirm_n": mistake_confirm_n or None,
        "correction_cycles": correction_cycles or None,
        "max_corrections_per_step": max_corrections_per_step or None,
        "started_at": started_at,
        "ended_at": None,
        "duration_s": None,
        "loop_rc": None,
        "watcher_rc": None,
        "verdict": None,
    })
    command_service=getattr(_srv(),"_command_service",None)
    command_owner=None
    if command_service is not None:
        command_addresses = {env["CEREBELLUM_MOTION_ADDR"]}
        if follow_config:
            command_addresses.update((follow_config["source"], follow_config["destination"]))
        sources = {**(follow_config or {}).get("expected_sources", {}),
                   **execution_source.command_sources()}
        source_args = {"expected_sources": sources} if sources else {}
        env.update(command_env if command_env is not None else
                   command_service.worker_environment(command_addresses, task_id=task_id, **source_args))
        command_owner=env["CEREBELLUM_COMMAND_OWNER"]

    def run_with_command_identity():
        try: run()
        finally:
            if command_service is not None and command_owner:
                command_service.revoke_worker(command_owner)

    t = threading.Thread(target=run_with_command_identity, name=f"cerebellum-run-{task_id}", daemon=True)
    with _srv()._state_lock:
        _srv()._active["proc"] = t
    try: t.start()
    except BaseException:
        if command_service is not None and command_owner:
            command_service.revoke_worker(command_owner)
        raise
    # 归位判断（数采/调试快线）：经 --home-judge argv 在判定头自身的判定
    # 循环里原生「触发替换」（Link 的规则兜底 / 规则判定头的判定来源）。
    # 人工判定头不需要规则兜底（用户定调 2026-09）——原 0.8s 平台合成票
    # 支路（_home_judge_human_poller）已整链移除，run_request 对显式
    # human+home_judge 直接 400 教学报错。
    perf_timeline.record("run.thread_started", run_id=task_id,
                         start_ns=launch_started_ns,
                         startup_wait_ms=(perf_timeline.now_ns() - launch_started_ns) / 1_000_000)

    def publish_startup_state():
        startup["done"].wait(_srv().STARTUP_TIMEOUT + 5)
        started_value = startup.get("started")
        state = "ready" if started_value is True else (
            "failed" if started_value is False else "unconfirmed")
        ready_at = time.time()
        with _srv()._state_lock:
            if _srv()._active.get("task_id") == task_id:
                _srv()._active["startup_state"] = state
                _srv()._active["startup_error"] = startup.get("error") or None
                _srv()._active["startup_ready_at"] = ready_at
        _srv()._request_control_refresh()
        try:
            _srv()._run_meta_patch(task_id, {
                "startup_state": state,
                "startup_started": started_value,
                "startup_error": startup.get("error") or None,
                "startup_ready_at": ready_at,
            })
        except Exception:
            pass
        perf_timeline.record(
            "run.startup_published", run_id=task_id, start_ns=launch_started_ns,
            startup_state=state, started=started_value,
            error=startup.get("error") or None,
        )

    threading.Thread(target=publish_startup_state,
                     name=f"cerebellum-startup-{task_id}", daemon=True).start()
    return startup
