#!/usr/bin/env python3
"""The single cerebellum motion loop.

All robot observation, VLA access, chunk alignment and motion execution are delegated to
the maintained ``cerebellum_robot`` implementation. This file only adds the bounded cycle
budget and the cerebellum stop/pause sentinels consumed by the HTTP service and watcher.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Shared step-sequencer file (指令清单/纠偏 overlay) — dependency-free reader; the
# loop is the pure READER side of the single-writer channel (contract §4.2).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan as instruction_plan  # noqa: E402
import rtc_chunk  # noqa: E402
import rtc_stream  # noqa: E402
try:
    import runtime_overrides  # noqa: E402
except ImportError:  # pragma: no cover - standalone vendor image fallback
    runtime_overrides = None  # type: ignore[assignment]

# 别名：main() 里 SAM3 的 args.grounding_prompt 是同名局部变量，直接导入同名函数
# 会被遮蔽成 UnboundLocalError。
from grounding import (  # noqa: E402
    GroundingError,
    grounding_prompt as _grounding_prompt_text,
)

# Use the maintained vendor integration, not the older client bundled in robot_toolset.
sys.path.insert(0, "/opt/xr-cerebellum/robot/src")
_container_robot_config = Path("/opt/xr-cerebellum/robot/robot.yaml")
_checkout_robot_config = Path(__file__).resolve().parents[1] / "robot" / "robot.yaml"
os.environ.setdefault(
    "CEREBELLUM_ROBOT_CONFIG",
    str(
        _container_robot_config
        if _container_robot_config.is_file()
        else _checkout_robot_config
    ),
)
try:
    from cerebellum_robot.bridge import ToolsetBridge  # noqa: E402
    from cerebellum_robot.config import load_config  # noqa: E402
    from cerebellum_robot.vla import warmup_vla_connection  # noqa: E402
    from cerebellum_robot.robot_rpc import MotionFailed
    from cerebellum_robot import rtc_budget
    MOTION_FAILURE_TYPES = (MotionFailed,)
except ImportError:  # 单元测试在没有 vendor 布局的开发机上只跑纯辅助函数。
    MOTION_FAILURE_TYPES = ()
    ToolsetBridge = None  # type: ignore[assignment]
    load_config = None  # type: ignore[assignment]
    warmup_vla_connection = None  # type: ignore[assignment]

MODEL_CONTROL_HZ = 16
INTERPOLATION = 10
COMMAND_CONTROL_HZ = MODEL_CONTROL_HZ * INTERPOLATION
CONTROL_DT_S = 1.0 / COMMAND_CONTROL_HZ
# 自适应时间轴：优先用 VLA 握手声明的原生动作间隔（action_dt）反推模型频率，
# 再重选插值把机器人命令率维持在目标值附近（不同模型频率均使用每段 N 个间隔），
# 避免 30Hz 模型被 16Hz 网格拉长一倍。老后端没有 action_dt 时保持旧行为。
TIMEBASE_TARGET_COMMAND_HZ = 176.0
TIMEBASE_MAX_INTERPOLATION = 20
TIMEBASE_MIN_COMMAND_DT_S = 0.005
TIMEBASE_HANDSHAKE_TIMEOUT_S = 3.0
MAX_ACTION_STEPS = 32
# Standalone fallback. The platform passes --image-passing-mode from the VLA registry.
VLA_IMAGE_PASSING_MODES = {
    "default-vla": "base64",
}
MAX_CONSECUTIVE_FAILURES = 5
PREEMPT_POLL_S = 0.05


def terminal_environment_state(bridge):
    """Only explicit environment evidence ends retries; error text is insufficient."""
    robot = getattr(getattr(bridge, "client", None), "robot", None)
    read = getattr(robot, "env_read", None)
    if not callable(read):
        return None
    try:
        state = read("GetState", timeout=1)
    except Exception:
        return None  # Keep the original motion/inference failure and retry policy.
    if (isinstance(state, dict) and state.get("episode_id")
            and any(state.get(key) is True for key in ("done", "terminated", "truncated"))):
        return state
    return None

# RTC（real-time chunking）重叠推理（--vla-rtc）：当前 chunk 执行到
# --rtc-trigger-steps 步时，用当时的新观测异步预取下一拍 chunk——上一 chunk 放到
# 交接窗就续播，消掉串行模式下「推理间隙机械臂静止」。
# Wall-X B7 只接受 training_time：首拍不带 use_rtc；之后带上一段与已执行步对齐的
# prev_action_chunk。握手若声明 inference_time，仍走原来的两字段请求。
# 预取成果有严格的下注门（见循环内消费点）：指令变了 / 目标拍错位 / 超龄 / 哨兵
# 存在都会被丢弃并回退串行推理，所以 overlap 永远不牺牲正确性只牺牲收益。
RTC_PREFETCH_MAX_WAIT_S = 1.0   # 拍首等待预取成果的上限（超时回退串行）
RTC_PREFETCH_MAX_AGE_S = 10.0   # 预取成果最大保鲜期（纠偏悬停等长尾保护）
# RTC delay is bounded by the negotiated model/wire contract, never by a local
# step constant.  ``cb_rtc.future_delay_max`` is the trained row delay and
# ``extended_future_delay_max`` is only usable under the declared
# full-row-pin policy; ``rtc.max_inference_delay`` remains the outer wire limit.

# Optional SAM3 box grounding before every VLA call (run option `grounding`). The
# detection runs on ALL THREE camera views concurrently — the VLA's full visual
# input. A miss never gates the cycle: the loop always calls the VLA and just
# records found=false for that view.
GROUNDING_CAMERAS = ("camera_front", "camera_left", "camera_right")
GROUNDING_TIMEOUT_S = 5.0
MAX_GROUNDING_IMAGES = 60
_LOG_LOCK = threading.Lock()



def _valid_command_ms(value):
    """motion 回传的「首/末条命令墙钟」归一：只认 2001 年以后的正毫秒值，
    其余（None / 0 / 负值 / 非数字）一律当未知返回 0。

    现场 run-a0c1857660d4 里出现过负值（-1793004769.033），落进 vla.log 后
    回放只能判为不可信并退回估算——在这里就挡住，日志里不会再有坏档。
    """
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return number if number >= 1_000_000_000_000 else 0

def dense_command_control_hz(model_control_hz: float, interpolation: int) -> float:
    """Return the command rate while preserving the model sample time axis."""
    # RAP divides each model interval into N intervals (N + 1 boundary points).
    return float(model_control_hz) * max(1, int(interpolation))


def _metadata_action_dt(metadata) -> float | None:
    """VLA 握手里声明的原生动作间隔（秒）；没有/非法返回 None。

    2610 系列在顶层给 ``action_dt``（=0.0337s，约 30Hz）和 ``cb_rtc.action_dt_s``；
    统一模型服务（wallx-unified）也用同一字段名。老 2606 服务的 metadata 只有
    ``batch_enabled/model/env``，因此会回退到命令行时间轴。
    """
    if not isinstance(metadata, dict):
        return None
    candidates = [metadata.get("action_dt"), metadata.get("action_dt_s")]
    for nested_key in ("cb_rtc", "cb_prediction", "timing"):
        nested = metadata.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested.get("action_dt_s"))
            candidates.append(nested.get("action_dt"))
    for value in candidates:
        try:
            dt = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(dt) and dt > 0.0:
            return dt
    return None


def resolve_timebase(
    metadata,
    *,
    fallback_hz: float,
    fallback_interpolation: int,
    target_command_hz: float = TIMEBASE_TARGET_COMMAND_HZ,
    max_interpolation: int = TIMEBASE_MAX_INTERPOLATION,
    min_command_dt_s: float = TIMEBASE_MIN_COMMAND_DT_S,
):
    """按模型行间隔选插值倍率；RAP 每段 N 个间隔，命令率为 hz * N。

    例如 action_dt=0.0337 时选 N=6，命令率约 178 Hz；32 行仍为
    32 * action_dt 秒。无有效 metadata 或单行已超过命令率上限则保留配置。
    """
    fallback = (float(fallback_hz), int(fallback_interpolation), "config", None)
    dt = _metadata_action_dt(metadata)
    if dt is None or dt > 1.0:
        return fallback
    hz = 1.0 / dt
    if not math.isfinite(hz) or hz <= 0.0:
        return fallback
    if hz > (1.0 / min_command_dt_s):
        return fallback
    interpolation = int(round(float(target_command_hz) / hz))
    interpolation = max(1, min(int(max_interpolation), interpolation))
    while interpolation > 1 and hz * interpolation > (1.0 / min_command_dt_s):
        interpolation -= 1
    return round(hz, 3), interpolation, "vla_metadata", round(dt, 6)


def log(phase: str, **fields) -> None:
    # Receipt time of this platform event, not a camera/device source clock.
    # Lifecycle latency must not be inferred from process exit or file mtime.
    fields.setdefault("logged_at_unix_ms", int(time.time() * 1000))
    fields["phase"] = phase
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def _infer_split_ms(vla: dict) -> tuple[float | None, float | None]:
    """客户端往返减服务端上报耗时后的余量；含编解码/传输，并非网络 RTT。

    数据来源是推理服务端自报的 server_timing.infer_ms / queue_ms（harrix
    serving 会上报）；服务端不报 infer_ms 或值非法时返回 (None, None)——
    不给老后端发明数据，raw JSONL 与日志摘要都保持"只有往返"的旧形态。
    """
    timing = vla.get("server_timing")
    if not isinstance(timing, dict):
        return None, None
    try:
        infer = float(timing.get("infer_ms"))
        queue = float(timing.get("queue_ms") or 0.0)
    except (TypeError, ValueError):
        return None, None
    if infer != infer or queue != queue:  # NaN 守卫（本文件未引 math）
        return None, None
    roundtrip = float(vla.get("roundtrip_ms") or 0.0)
    return round(infer, 1), round(max(0.0, roundtrip - infer - queue), 1)


def wait_while_paused(
    pause_file: Path | None,
    stop_file: Path,
    cycle: int,
    takeover_file: Path | None = None,
) -> bool:
    if pause_file is None or not pause_file.exists():
        return False
    log("paused_enter", cycle=cycle)
    started = time.monotonic()
    while (
        pause_file.exists()
        and not stop_file.exists()
        and not takeover_requested(takeover_file)
    ):
        time.sleep(0.2)
    log("paused_exit", cycle=cycle, held_s=round(time.monotonic() - started, 1))
    return stop_file.exists() or takeover_requested(takeover_file)


def takeover_requested(takeover_file: Path | None) -> bool:
    """人工接管哨兵（POST /takeover）：模型 run 运行中操作员要求遥操接管——
    环路见文件即「原地悬停」: 立即停止驱动（在飞拍由抢占门取消）、不推理、
    不烧 cycle，等 server 把机械臂驱动权交给厂商遥操任务；哨兵撤销（「取消
    接管」/遥操拉起失败/run 收尾）即无缝恢复模型驱动。进程、指令清单与
    cycle 计数全程不变。"""
    return takeover_file is not None and takeover_file.exists()


def instruction_identity(
    plan: dict | None,
    fallback_instruction: str = "",
    *,
    instruction: str | None = None,
    mode: str | None = None,
) -> dict:
    """Return the coherent identity that governs the next VLA inference.

    Semantic fields (used by both the soft-transition gate and stale-candidate
    revalidation) are ``instruction``, ``mode``, ``goal_id``, ``step_id`` and
    ``correction_episode``.  ``revision`` is retained for audit/fencing but is
    deliberately excluded from the semantic comparison: a metadata-only Plan
    write must not stop or replace a healthy physical RTC queue.  ``snapshot_seq``
    is a process-local total-order token for delayed callbacks and is likewise
    excluded from semantic equality.
    """
    if plan is None:
        text = fallback_instruction if instruction is None else instruction
        return {
            "instruction": str(text or ""),
            "mode": str(mode or "fallback"),
            "revision": None,
            "goal_id": None,
            "step_id": None,
            "correction_episode": None,
            "snapshot_seq": rtc_stream.next_identity_snapshot(),
        }
    if instruction is None or mode is None:
        current, current_mode = instruction_plan.current_instruction(
            plan, fallback_instruction)
        instruction = current if instruction is None else instruction
        mode = current_mode if mode is None else mode
    step = instruction_plan.active_step(plan) or {}
    correction = plan.get("correction")
    episode = (
        correction.get("episode")
        if isinstance(correction, dict) and mode == "correction" else None
    )
    return {
        "instruction": str(instruction or ""),
        "mode": str(mode or "fallback"),
        "revision": instruction_plan.revision(plan),
        "goal_id": step.get("goal_id"),
        "step_id": step.get("id"),
        "correction_episode": episode,
        # Local total order for delayed monitor/revalidate callbacks.  Semantic
        # comparison and the physical commit audit deliberately ignore it.
        "snapshot_seq": rtc_stream.next_identity_snapshot(),
    }


def instruction_identity_key(identity: dict | None) -> tuple:
    """Semantic comparison key shared with rtc_stream's transition gate."""
    return rtc_stream.instruction_identity_key(identity)


def instruction_preempt_reason(
    plan_file: str | None,
    expected_instruction: str,
    fallback_instruction: str,
    expected_revision: int | None = None,
    expected_identity: dict | None = None,
) -> str | None:
    """Reject a real instruction/goal change or a pending correction hold.

    Reads are best-effort and atomic.  A missing/mid-replace plan never cancels
    motion; the next poll retries.  When ``expected_identity`` is supplied (the
    continuous RTC path), only a semantic change preempts: a metadata-only
    revision is *not* a hardware event.  Legacy callers that supply only a
    revision keep the historical plan-change fence.
    """
    if not plan_file:
        return None
    plan = instruction_plan.load(plan_file)
    if plan is None:
        return None
    # 人工纠偏悬停态（pending overlay）：操作员点了纠偏但还没发指令——立即取消
    # 在飞 chunk（current_instruction 此时仍返回原步文本，文本比对不会触发）。
    if instruction_plan.correction_pending(plan):
        corr = plan.get("correction") or {}
        return f"correction_pending:step{corr.get('step')}"
    current, mode = instruction_plan.current_instruction(plan, fallback_instruction)
    if expected_identity is not None:
        current_identity = instruction_identity(
            plan, fallback_instruction, instruction=current, mode=mode)
        if instruction_identity_key(current_identity) == instruction_identity_key(expected_identity):
            return None
        if current == expected_instruction:
            # Same text, different goal/step identity: still a real handoff.
            return "plan_changed"
        return f"instruction_changed:{mode}:{current[:120]}"
    if expected_revision is not None and instruction_plan.revision(plan) != expected_revision:
        return "plan_changed"
    if current == expected_instruction:
        return None
    return f"instruction_changed:{mode}:{current[:120]}"


def _runtime_override_key(path: str | None):
    """Return a cheap mtime/size key for the run-local override document."""
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _load_runtime_overrides(path: str | None, previous=None, previous_key=None):
    """Best-effort hot reload of a run's VLA override document.

    The server writes this file using an atomic replace.  A missing or transient
    corrupt document therefore never blanks a live model configuration; callers
    keep ``previous`` until a valid revision is visible.
    """
    if not path or runtime_overrides is None:
        return previous, previous_key, False
    key = _runtime_override_key(path)
    if key is None or key == previous_key:
        return previous, previous_key, False
    fresh = runtime_overrides.load(path)
    if fresh is None:
        return previous, previous_key, False
    return fresh, key, True

def _pick_top_box(result: dict) -> tuple[list[float] | None, float | None]:
    """Highest-score [x0, y0, x1, y1] from a sam3 detect_object reply."""
    boxes = result.get("boxes") or []
    scores = result.get("scores") or []
    if not boxes:
        return None, None
    if scores:
        index = max(
            range(len(boxes)),
            key=lambda i: float(scores[i]) if i < len(scores) else 0.0,
        )
    else:
        index = 0
    score = float(scores[index]) if index < len(scores) else None
    return [float(value) for value in boxes[index]], score


def _write_json_atomic(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _prune_grounding_dir(grounding_dir: Path) -> None:
    """Cap the annotated-frame dump so a long run cannot fill the volume."""
    try:
        frames = sorted(
            (entry for entry in grounding_dir.glob("grounding-*.jpg")),
            key=lambda entry: entry.name,
        )
        for stale in frames[: max(0, len(frames) - MAX_GROUNDING_IMAGES)]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def _annotate_grounding(
    image_path: str,
    box: list[float],
    prompt: str,
    score: float | None,
    output_path: Path,
) -> None:
    """Draw the grounded box (+ label) onto a copy of the front frame."""
    from PIL import Image, ImageDraw

    with Image.open(image_path) as base:
        canvas = base.convert("RGB")
    draw = ImageDraw.Draw(canvas)
    x0, y0, x1, y1 = (max(0.0, value) for value in box)
    x1 = min(x1, float(canvas.width))
    y1 = min(y1, float(canvas.height))
    thickness = max(2, canvas.width // 320)
    for offset in range(thickness):
        draw.rectangle(
            [x0 - offset, y0 - offset, x1 + offset, y1 + offset],
            outline=(255, 64, 64),
        )
    label = f"{prompt} {score:.2f}" if score is not None else prompt
    _, _, text_x1, text_y1 = draw.textbbox((x0, y0), label)
    draw.rectangle([x0, y0, text_x1 + 6, text_y1 + 4], fill=(255, 64, 64))
    draw.text((x0 + 3, y0 + 2), label, fill=(255, 255, 255))
    canvas.save(output_path, "JPEG", quality=88)


def _model_observation(bridge, artifacts=False):
    # Grounding annotates saved files. Ordinary VLA consumes shared RGB directly.
    method=getattr(bridge,'robot_grounding_obs' if artifacts else 'robot_model_obs',None)
    return bridge.robot_obs() if method is None else method()


def _model_snapshot(bridge, pool, artifacts=False, *, image_quality=None, rtc_images=False):
    method=getattr(bridge,'robot_grounding_snapshot' if artifacts else 'robot_model_snapshot',None)
    if method is not None:
        options = {"image_quality": image_quality} if image_quality is not None else {}
        if rtc_images:
            options["rtc_images"] = True
        return method(**options)
    observation=pool.submit(bridge.robot_obs)
    state=pool.submit(bridge.robot_state)
    return observation.result(),state.result()


# A startup snapshot is useful only for the first inference and only while it is
# still demonstrably fresh.  It is read-only: this lease never acquires control,
# starts grounding, or sends a model request.  One second covers the normal
# ~40ms handshake/snapshot overlap with room for scheduling, but rejects a slow
# handshake that would otherwise feed the model a noticeably older view.
INITIAL_OBSERVATION_MAX_AGE_S = 0.25


def _initial_snapshot_acquisition(observation):
    """Oldest/newest positive source acquisition time, or ``None``.

    Camera timestamps must be present. The resident service separately checks
    camera/state receipt freshness at selection; the monotonic reuse bound starts
    before that selection. This does not prove cross-device clock alignment.
    """
    metadata=observation.get('metadata') or {}
    if not isinstance(metadata,dict):
        return None
    stamps=[]
    for sample in metadata.values():
        if not isinstance(sample,dict):
            return None
        stamp=sample.get('timestamp_unix_ms')
        if (not isinstance(stamp,(int,float)) or isinstance(stamp,bool)
                or not math.isfinite(float(stamp)) or stamp<=0):
            return None
        stamps.append(float(stamp))
    top=observation.get('timestamp_unix_ms')
    if (isinstance(top,(int,float)) and not isinstance(top,bool)
            and math.isfinite(float(top)) and top>0):
        stamps.append(float(top))
    return (min(stamps),max(stamps)) if stamps else None


def _initial_snapshot_source_generation(observation):
    """Frame-id source epochs, for provenance and generation-change fencing."""
    metadata=observation.get('metadata') or {}
    if not isinstance(metadata,dict) or not metadata:
        return None
    generations=[]
    for camera in sorted(metadata):
        sample=metadata[camera]
        if not isinstance(sample,dict):
            return None
        frame_id=str(sample.get('frame_id') or '')
        epoch=frame_id.split(':',1)[0]
        if not epoch:
            return None
        generations.append((camera,epoch,str(sample.get('clock_id') or ''),
                            str(sample.get('instance') or ''),
                            str(sample.get('capability') or '')))
    return tuple(generations) if generations else None


def _initial_snapshot_device_key(bridge):
    config=getattr(bridge,'config',None)
    return str(getattr(config,'robot_address','') or '')


def _initial_snapshot_profile_key(profile):
    if profile is None:
        return None
    try:
        return json.dumps(profile,sort_keys=True,default=str)
    except (TypeError,ValueError):
        return repr(profile)


def _same_source_generations(captured, current):
    # A recorder/preview joining the pool adds unrelated sources. Only removal
    # or replacement of an already-bound source invalidates this observation.
    if captured and isinstance(captured, (tuple, list)) and isinstance(current, (tuple, list)):
        rows = [*captured, *current]
        if all(isinstance(row, (tuple, list)) and len(row) == 3
               and all(isinstance(value, str) for value in row) for row in rows):
            actual = {(instance, capability): epoch for instance, capability, epoch in current}
            return all(actual.get((instance, capability)) == epoch for instance, capability, epoch in captured)
    return captured == current


def _bridge_source_generation(bridge):
    """Optional bridge probe; production platform observations have no counter."""
    for name in ('observation_generation','source_generation'):
        value=getattr(bridge,name,None)
        if callable(value):
            try:
                value=value()
            except Exception:  # noqa: BLE001 - optional diagnostic only
                return None
        if value is not None:
            return value
    return None


def _initial_snapshot_plan_binding(
        plan_file, fallback_instruction, fallback_mode='launch'):
    """Freeze the plan identity the startup observation is bound to."""
    plan=instruction_plan.load(plan_file) if plan_file else None
    if plan is None:
        identity=instruction_identity(
            None,fallback_instruction,mode=fallback_mode)
        return {'plan_present':bool(plan_file),'plan_pending':False,
                'plan_revision':instruction_plan.revision(plan),
                'plan_identity':instruction_identity_key(identity)}
    if instruction_plan.correction_pending(plan):
        return {'plan_present':True,'plan_pending':True,
                'plan_revision':instruction_plan.revision(plan),
                'plan_identity':None}
    current,mode=instruction_plan.current_instruction(plan,fallback_instruction)
    identity=instruction_identity(
        plan,fallback_instruction,instruction=current,mode=mode)
    return {'plan_present':True,'plan_pending':False,
            'plan_revision':instruction_plan.revision(plan),
            'plan_identity':instruction_identity_key(identity)}


def _initial_snapshot_freshness_issue(candidate, *, now, bridge, artifacts):
    """Cheap static checks shared by first-frame freeze and first inference."""
    if candidate is None:
        return 'no_candidate'
    if candidate.get('binding_error'):
        return str(candidate['binding_error'])
    if candidate.get('artifacts') != bool(artifacts):
        return 'artifacts_changed'
    if candidate.get('device') != _initial_snapshot_device_key(bridge):
        return 'device_changed'
    current_generation=_bridge_source_generation(bridge)
    captured_generation=candidate.get('bridge_source_generation')
    if captured_generation is None or current_generation is None:
        return 'source_generation_unavailable'
    if not _same_source_generations(captured_generation, current_generation):
        return 'source_generation_changed'
    age=float(now)-float(candidate.get('captured_monotonic',0.0))
    if not math.isfinite(age) or age<0:
        return 'invalid_acquisition_age'
    if age>INITIAL_OBSERVATION_MAX_AGE_S:
        return 'expired'
    acquisition=_initial_snapshot_acquisition(candidate.get('observation') or {})
    if acquisition is None:
        return 'missing_acquisition_timestamp'
    wall_age=(time.time()*1000.0-acquisition[0])/1000.0
    if not math.isfinite(wall_age) or wall_age>INITIAL_OBSERVATION_MAX_AGE_S:
        return 'source_expired'
    # A source clock far in the future cannot prove bounded age either.
    if wall_age < -5.0:
        return 'invalid_acquisition_timestamp'
    return None


def _initial_snapshot_discard_reason(
        candidate, *, now, cycle, instruction, plan_revision, plan_identity,
        runtime_key, artifacts, bridge, sentinel_reason=None):
    """Return why a startup candidate may not feed this inference, or ``None``."""
    issue=_initial_snapshot_freshness_issue(
        candidate,now=now,bridge=bridge,artifacts=artifacts)
    if issue is not None:
        return issue
    if cycle!=0:
        return 'obsolete_cycle'
    if candidate.get('runtime_key')!=runtime_key:
        return 'runtime_changed'
    if candidate.get('plan_pending'):
        return 'plan_pending'
    if candidate.get('plan_revision')!=plan_revision:
        return 'plan_changed'
    if candidate.get('plan_identity')!=plan_identity:
        return 'plan_changed'
    if (not candidate.get('plan_present')
            and candidate.get('instruction')!=instruction):
        return 'instruction_changed'
    if sentinel_reason:
        return str(sentinel_reason)
    return None


def _model_views(observation):
    return observation.get('jpeg_views') or observation.get('rgb_arrays') or observation.get('rgb_paths') or {}


def _log_model_observation(observation, *, cycle, source):
    """Persist source identities, without copying pixels or claiming execution."""
    metadata = observation.get('metadata') or {}
    if not metadata:
        return
    fields = ('frame_id', 'clock_id', 'timestamp_unix_ms', 'timestamp_source',
              'instance', 'capability', 'connection')
    log('model_observation', cycle=cycle, capture_source=source,
        camera_samples={camera: {key: value[key] for key in fields if key in value}
                        for camera, value in metadata.items()},
        state_samples=observation.get('state_metadata') or [],
        alignment_quality=observation.get('alignment_quality'))


def _ground_one_view(
    bridge: ToolsetBridge,
    image_path: str | None,
    prompt: str,
    threshold: float,
    camera: str,
) -> dict:
    """Top-1 SAM3 box grounding on ONE view. Never raises: any failure is
    reported as found=false with an error string. Stage timing: wall_ms is the
    client-side call (jpg encode + LAN RPC + decode + pool/server queue);
    inference_ms is the server's own model clock — overhead_ms = wall − inference
    covers encode, transport, decode, and queueing."""
    payload: dict = {"found": False}
    if not image_path:
        payload["error"] = f"observation has no {camera} view"
        return payload
    try:
        call_started = time.monotonic()
        result = bridge.sam3_detect(image_path, prompt, threshold)
        wall_ms = (time.monotonic() - call_started) * 1000.0
        box, score = _pick_top_box(result)
        inference_ms = result.get("inference_ms")
        payload.update(
            found=box is not None,
            count=int(result.get("count") or 0),
            box=box,
            score=score,
            image_size=result.get("image_size"),
            wall_ms=round(wall_ms, 1),
            inference_ms=inference_ms,
            overhead_ms=(
                round(wall_ms - float(inference_ms), 1)
                if inference_ms is not None
                else None
            ),
        )
    except Exception as exc:
        payload["error"] = f"{type(exc).__name__}: {exc}"
    return payload


def _run_grounding(
    bridge: ToolsetBridge,
    observation: dict,
    prompt: str,
    threshold: float,
    grounding_dir: Path | None,
    cycle: int,
    executor: ThreadPoolExecutor | None = None,
) -> dict:
    """Ground the prompt on all three camera views. With an executor the three
    SAM3 calls run concurrently (one inference wall-time, not three); without
    one they run inline in declaration order (tests). Never raises into the
    cycle. stage_ms covers the whole stage: 3-view wait + annotation + sidecar."""
    stage_started = time.monotonic()
    rgb_paths = observation.get("rgb_paths") or {}

    def one(camera: str) -> tuple[str, dict]:
        return camera, _ground_one_view(
            bridge, rgb_paths.get(camera), prompt, threshold, camera
        )

    if executor is not None:
        views = dict(executor.map(one, GROUNDING_CAMERAS))
    else:
        views = dict(map(one, GROUNDING_CAMERAS))
    payload: dict = {"prompt": prompt, "views": views}
    metadata=observation.get("metadata") or {}
    if metadata:
        payload["source_frames"]={camera:{key:metadata[camera][key]
            for key in ("frame_id","clock_id","timestamp_unix_ms","timestamp_source")
            if key in metadata[camera]} for camera in GROUNDING_CAMERAS if camera in metadata}
    if observation.get("state_metadata"):
        payload["state_samples"]=observation["state_metadata"]
        payload["alignment_quality"]=observation.get("alignment_quality")
    if grounding_dir is not None:
        now_ms = int(time.time() * 1000)
        for camera, view in views.items():
            box = view.get("box")
            if box is None:
                view["annotated"] = ""
                continue
            try:
                short = camera.removeprefix("camera_")
                name = f"grounding-{short}-{cycle:04d}-{now_ms}.jpg"
                _annotate_grounding(
                    rgb_paths[camera], box, prompt, view.get("score"), grounding_dir / name
                )
                view["annotated"] = name
            except Exception as exc:
                view["annotate_error"] = f"{type(exc).__name__}: {exc}"
        _prune_grounding_dir(grounding_dir)
        payload["updated_unix_ms"] = now_ms
        try:
            _write_json_atomic(
                grounding_dir / "latest.json",
                {"cycle": cycle, **payload},
            )
        except OSError as exc:
            payload["annotate_error"] = f"latest.json: {exc}"
    payload["stage_ms"] = round((time.monotonic() - stage_started) * 1000.0, 1)
    return payload


def _log_grounding(cycle: int, grounding: dict) -> None:
    """Emit one cycle_grounding row (per-view, annotated stripped). Shared by the
    serial path and the RTC prefetch worker (which grounds the NEXT cycle)."""
    log(
        "cycle_grounding",
        cycle=cycle,
        **{
            key: value if key != "views" else {
                cam: {
                    k: v for k, v in view.items() if k != "annotated"
                }
                for cam, view in value.items()
            }
            for key, value in grounding.items()
            if key != "updated_unix_ms"
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("instruction", nargs="?", default="")
    parser.add_argument("--task", default="")
    parser.add_argument("--detail", default="")
    parser.add_argument("--grounding-file", default="")
    parser.add_argument("--cycles", type=int, default=int(os.environ.get("VLA_CYCLES", "50")))
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=float(os.environ.get("CEREBELLUM_ATTEMPT_TIMEOUT_S", "0") or 0),
        help="单次尝试墙钟（秒）。大于 0 时判定完成或到点才停，cycles 不再提前结束；"
             "暂停/接管/人工悬停不计入这节时间",
    )
    parser.add_argument("--stop-file", default=os.environ.get("VLA_STOP_FILE", "/tmp/vla_stop"))
    parser.add_argument("--pause-file", default="")
    # 人工接管哨兵（POST /takeover）：见文件即抢占取消在飞拍、循环顶原地悬停
    # ——不退出进程，任务清单/cycle 计数不变；哨兵撤销（取消接管/拉起失败/收尾）
    # 即无缝恢复模型驱动。悬停期间 server 线程拉起厂商遥操任务接管机械臂。
    parser.add_argument("--takeover-file", default="")
    # 悬停应答（handshake）：环路确认已停止驱动机械臂后落此文件，server 轮询到
    # 它才启动厂商遥操任务——保证「模型最后一拍已收手」先于「遥操 RUNNING」。
    parser.add_argument("--takeover-ack-file", default="")
    # 人工判 error 的临时悬停哨兵（POST /hold 或 /verdict error 记账落文件；弹窗
    # 「取消」删除）：见文件即抢占取消在飞 chunk，循环顶原地保持、不烧
    # cycle——点击瞬间先停住，确认连击/原因输入期间机械臂不再动。
    parser.add_argument("--hold-file", default="")
    parser.add_argument(
        "--vla-timeout-s",
        type=float,
        default=float(os.environ.get("CEREBELLUM_VLA_TIMEOUT_S", "120")),
        help="VLA 单拍硬超时（秒）；生产环境用短超时避免网络长尾阻塞动作环",
    )
    parser.add_argument(
        "--vla-image-quality",
        type=int,
        default=os.environ.get("CEREBELLUM_VLA_IMAGE_QUALITY") or None,
        help="固定 VLA JPEG 质量。公共 MaaS 默认 85，RTC 自适应；其他传输默认 70。",
    )
    parser.add_argument("--vla-backend", default="default-vla")
    parser.add_argument("--vla-uri", default="")
    parser.add_argument(
        "--vla-transport",
        default=os.environ.get("VLA_TRANSPORT", "harrix-msgpack"),
    )
    parser.add_argument("--model-control-hz", type=float, default=MODEL_CONTROL_HZ)
    parser.add_argument("--interpolation", type=int, default=INTERPOLATION)
    parser.add_argument('--timebase-max-interpolation',type=int,default=TIMEBASE_MAX_INTERPOLATION,
        help='所选 RAP 执行驱动的插值上限；模型握手不得覆盖')
    parser.add_argument(
        "--auto-timebase",
        dest="auto_timebase",
        action="store_true",
        default=None,
        help="按 VLA 握手 metadata 的 action_dt 自适应模型控制频率与插值"
             "（默认开启；CEREBELLUM_AUTO_TIMEBASE=0 或 --no-auto-timebase 关闭）",
    )
    parser.add_argument(
        "--no-auto-timebase",
        dest="auto_timebase",
        action="store_false",
        help="沿用 --model-control-hz/--interpolation 的固定时间轴",
    )
    parser.add_argument(
        "--timebase-target-hz",
        type=float,
        default=TIMEBASE_TARGET_COMMAND_HZ,
        help="自适应时间轴的目标机器人命令率（默认 176Hz，上限 200Hz）",
    )
    parser.add_argument(
        "--max-action-steps",
        type=int,
        default=MAX_ACTION_STEPS,
        help="maximum VLA actions executed per chunk (backend action_horizon)",
    )
    parser.add_argument(
        "--plan-file",
        default=os.environ.get("CEREBELLUM_PLAN_FILE", ""),
        help="指令清单（step-sequencer）状态文件；非空时每 cycle 边界重读并热切换"
             "指令（纠偏 overlay > 当前步 > 启动指令兜底）。空 = 单指令旧行为",
    )
    parser.add_argument(
        "--runtime-file",
        default=os.environ.get("CEREBELLUM_RUNTIME_FILE", ""),
        help="run-local JSON override file; VLA backend/URI/profile changes apply "
             "at the next cycle boundary",
    )
    parser.add_argument(
        "--image-passing-mode",
        default="",
        help="per-backend image encoding (e.g. base64); empty = registry default",
    )
    parser.add_argument(
        "--grounding-prompt",
        default=os.environ.get("CEREBELLUM_GROUNDING_PROMPT", ""),
        help="SAM3 object prompt grounded on the front camera before each VLA "
        "call (empty = grounding off); a miss never gates the VLA",
    )
    parser.add_argument(
        "--grounding-threshold",
        type=float,
        default=float(os.environ.get("CEREBELLUM_GROUNDING_THRESHOLD", "0.5")),
    )
    parser.add_argument(
        "--grounding-dir",
        default="",
        help="directory for annotated grounding frames + latest.json "
        "(<run_dir>/grounding); empty = log only, no artifacts",
    )
    parser.add_argument(
        "--vla-profile-file",
        default="",
        help="JSON VLA profile document ({\"preset\": ..., \"profile\": {...}}) "
        "from the backend registry; empty = Wall-X default observation shape",
    )
    parser.add_argument(
        "--skip-first-step",
        dest="skip_first_step",
        action="store_true",
        default=True,
        help="drop the first (current-pose echo) action step (default)",
    )
    parser.add_argument(
        "--no-skip-first-step",
        dest="skip_first_step",
        action="store_false",
        help="execute the returned chunk from step 0",
    )
    parser.add_argument(
        "--vla-rtc",
        action="store_true",
        help="RTC 重叠推理：chunk 执行到 --rtc-trigger-steps 步时异步预取下一拍。"
        "握手为 training_time 时首拍不带 RTC、之后发送对齐的 prev_action_chunk；"
        "前缀被拒则丢掉前缀重锚。不合格情形自动回退串行",
    )
    parser.add_argument(
        "--rtc-trigger-steps",
        type=int,
        # Start the next VLA request early enough to cover the complete
        # transport tail.  At 24/32 the old scheduler left only the last
        # ~0.5s of a ~2s motion chunk for inference, so any ordinary 0.3–1s
        # response became visible as an inter-cycle stall.
        default=8,
        help="触发下一拍预取的模型步数（默认第 8 步；频率以服务端握手为准）",
    )
    args = parser.parse_args()
    model_control_hz = float(args.model_control_hz)
    interpolation = int(args.interpolation)
    if not 1<=args.timebase_max_interpolation<=TIMEBASE_MAX_INTERPOLATION:
        parser.error('invalid RAP timebase interpolation limit')
    max_action_steps = int(args.max_action_steps)
    if (not math.isfinite(model_control_hz) or model_control_hz <= 0
            or not 0 <= interpolation <= 20):
        parser.error("invalid model-control-hz or interpolation")
    interpolation = min(interpolation, args.timebase_max_interpolation)
    if not 1 <= max_action_steps <= 256:
        parser.error("--max-action-steps must be in [1, 256]")
    command_control_hz = dense_command_control_hz(
        model_control_hz, interpolation)
    control_dt_s = 1.0 / command_control_hz
    os.environ["VLA_TRANSPORT"] = args.vla_transport

    # 自适应时间轴开关：CLI 显式 > env > 默认开（老后端无 action_dt 时自然回退）。
    auto_timebase = args.auto_timebase
    if auto_timebase is None:
        auto_timebase = os.environ.get(
            "CEREBELLUM_AUTO_TIMEBASE", "1"
        ).strip().lower() not in {"0", "false", "no", "off"}
    timebase_target_hz = float(args.timebase_target_hz)
    if (not math.isfinite(timebase_target_hz)
            or not 10.0 <= timebase_target_hz <= (1.0 / TIMEBASE_MIN_COMMAND_DT_S)):
        parser.error(
            f"--timebase-target-hz must be in [10, {1.0 / TIMEBASE_MIN_COMMAND_DT_S:g}]"
        )

    if not 1 <= args.cycles <= 2000:
        parser.error("--cycles must be in [1, 2000]")
    if args.vla_image_quality is not None and not 30 <= args.vla_image_quality <= 100:
        parser.error("--vla-image-quality must be in [30, 100]")
    if not 1 <= args.rtc_trigger_steps <= max_action_steps - 1:
        parser.error(
            f"--rtc-trigger-steps must be in [1, {max_action_steps - 1}]")
    if not 0.05 <= args.grounding_threshold <= 0.95:
        parser.error("--grounding-threshold must be in [0.05, 0.95]")
    if load_config is None:
        parser.error(
            "cerebellum_robot is unavailable — run inside the cerebellum container "
            "(/opt/xr-cerebellum/robot/src) or from a full checkout"
        )
    task = args.task.strip()
    detail = args.detail.strip()
    instruction = detail or task or args.instruction.strip()
    if not instruction:
        parser.error("provide an instruction (positional) or --task [--detail]")
    grounding_id = None
    if args.grounding_file:
        try:
            with open(args.grounding_file, "r", encoding="utf-8") as handle:
                grounding = json.load(handle)
            grounding_text = _grounding_prompt_text(grounding)
            grounding_id = grounding.get("grounding_id")
            instruction = f"{instruction}\n{grounding_text}"
        except (OSError, ValueError, TypeError, GroundingError) as exc:
            parser.error(f"invalid --grounding-file: {exc}")
        if len(instruction) > 1000:
            parser.error("instruction + target grounding exceeds 1000 characters")
    prompt_variant = (
        "task_instruction" if task and detail
        else "task_only" if task
        else "instruction_only"
    )

    stop_file = Path(args.stop_file)
    pause_file = Path(args.pause_file) if args.pause_file else None
    takeover_file = Path(args.takeover_file) if args.takeover_file else None
    takeover_ack_file = (
        Path(args.takeover_ack_file) if getattr(args, "takeover_ack_file", "") else None
    )
    hold_file = Path(args.hold_file) if getattr(args, "hold_file", "") else None
    if args.vla_uri:
        os.environ["VLA_WS_URI"] = args.vla_uri
    # VLA profile（数据协议描述）：server 按注册表条目写出的 JSON 文档。校验 +
    # 解析就在 cerebellum_robot 侧完成（单一事实源），这里只做搬运 —
    # RobotRpc 构造时从 VLA_PROFILE_JSON 读入，vla.py 在每拍推理前 resolve。
    vla_profile_doc = None
    if args.vla_profile_file:
        try:
            with open(args.vla_profile_file, "r", encoding="utf-8") as handle:
                vla_profile_doc = json.load(handle)
        except (OSError, ValueError) as exc:
            parser.error(f"invalid --vla-profile-file: {exc}")
        if not isinstance(vla_profile_doc, dict):
            parser.error("--vla-profile-file must contain a JSON object")
        try:
            from cerebellum_robot.vla_profile import resolve_profile

            resolved_vla_profile = resolve_profile(vla_profile_doc)
        except Exception as exc:
            parser.error(f"invalid vla profile in --vla-profile-file: {exc}")
        os.environ["VLA_PROFILE_JSON"] = json.dumps(
            vla_profile_doc, ensure_ascii=False
        )
    else:
        # 无 profile 的运行必须回到纯默认：显式清掉可能由父进程 env 串进来的
        # VLA_PROFILE_JSON —— RobotRpc 构造时无差别读取该变量。
        os.environ.pop("VLA_PROFILE_JSON", None)
        resolved_vla_profile = None
    first_frame_spec = (
        (resolved_vla_profile or {}).get("task_first_frame") or {}
    )
    image_passing_mode = (
        args.image_passing_mode
        or VLA_IMAGE_PASSING_MODES.get(args.vla_backend, "base64")
    )
    os.environ["VLA_IMAGE_PASSING_MODE"] = image_passing_mode
    # VLA serving 的图像格式并不统一：老 2606/2610 吃 base64 JPEG，部分服务
    # 只吃 PNG 或 raw bytes。后端注册表里的 image_passing_mode 直接映射为
    # cerebellum_robot 的四态 view encoding；未配置时 base64 JPEG（兼容面最大）。
    os.environ["CEREBELLUM_VLA_VIEW_ENCODING"] = {
        "base64": "base64_jpeg",
        "jpeg": "base64_jpeg",
        "jpg": "base64_jpeg",
        "base64_jpeg": "base64_jpeg",
        "jpeg_bytes": "jpeg_bytes",
        "png": "base64_png",
        "base64_png": "base64_png",
        "png_bytes": "png_bytes",
        "auto": "base64_jpeg",
    }.get(str(image_passing_mode).strip().lower(), "base64_jpeg")
    grounding_prompt = args.grounding_prompt.strip()
    grounding_dir = None
    if grounding_prompt and args.grounding_dir:
        grounding_dir = Path(args.grounding_dir)
        grounding_dir.mkdir(parents=True, exist_ok=True)
    connection_started = time.monotonic()
    bridge = ToolsetBridge(load_config())
    warm_model_connection = warmup_vla_connection
    if getattr(getattr(getattr(bridge,'client',None),'robot',None),'action_model_rap_address',''):
        warm_model_connection = lambda uri,timeout_s=10: bridge.client.robot.warmup_action_model(timeout_s)
    simulation_pacing = None
    if os.environ.get('CEREBELLUM_SIMULATION_PACING'):
        from simulation_pacing import RuntimePacing
        pacing_robot = bridge.client.robot
        log('motion_connection_ready', elapsed_ms=round((time.monotonic()-connection_started)*1000, 1))
        pacing_started = time.monotonic()
        simulation_pacing = RuntimePacing(pacing_robot,
            json.loads(os.environ['CEREBELLUM_SIMULATION_PACING']), log)
        log('simulation_pacing_ready', elapsed_ms=round((time.monotonic()-pacing_started)*1000, 1))
    # One executor is reused by the whole run.  The startup snapshot lease below
    # may enqueue the metadata-only VLA handshake here while the main thread asks
    # this same pool for the first read-only observation.  Neither task acquires
    # control; the fallback bridge (robot_obs/robot_state) submits both reads to
    # this pool from the main thread, never from inside a pool worker, so a
    # two-worker pool cannot deadlock on itself.
    capture_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cerebellum-capture")
    initial_candidate = None
    sync_warmup_future = None
    _sync_warmup_abandoned = False

    try:
        # ── 自适应时间轴（VLA 原生动作用期）──────────────────────────────
        # 首拍之前用 VLA 握手的 metadata 反推模型原生频率（2610: action_dt=0.0337s
        # → 约 29.7Hz），并按目标命令率重选插值。握手只取 metadata，不发推理请求、
        # 不会动机器人；握手失败或后端没声明 action_dt（老 2606 服务）时保持固定
        # 时间轴，随后的异步 warmup 仍会按旧路径重试。
        #
        # 握手与首帧观测都是只读的，且互不依赖。把 metadata 握手交给已有 capture
        # executor，同时由主线程执行一次 `_model_snapshot`，启动开销从「握手 +
        # 采集」降为两者较大值；首拍在身份/时效校验通过后才复用这份候选。
        timebase_source = "config"
        timebase_action_dt = None
        warm_metadata = None
        _warmed_sync = False
        timebase_uri = str(getattr(bridge.config, "vla_uri", "") or args.vla_uri or "")
        if auto_timebase and timebase_uri and warm_model_connection is not None:
            warmup_started = time.monotonic()
            warmup_timeout = max(
                1.0, min(TIMEBASE_HANDSHAKE_TIMEOUT_S, float(args.vla_timeout_s)))
            sync_warmup_future = capture_pool.submit(
                warm_model_connection, timebase_uri, warmup_timeout)
            # The managed simulation startup gate commonly outlives the
            # 250ms reuse budget. Capture once after plan activation; models
            # requiring a frozen task frame still acquire it before startup.
            if simulation_pacing is not None and not first_frame_spec.get('enabled'):
                log('initial_observation_deferred', reason='simulation_startup_gate')
            else:
                snapshot_started = time.monotonic()
                snapshot_generation_before = _bridge_source_generation(bridge)
                try:
                    if snapshot_generation_before is None:
                        raise ValueError('optional startup snapshot has no source generation token')
                    initial_observation, initial_state = _model_snapshot(
                        bridge, capture_pool, bool(grounding_prompt))
                    captured_monotonic = time.monotonic()
                    snapshot_generation_after = _bridge_source_generation(bridge)
                    initial_candidate = {
                        "observation": initial_observation,
                        "state": initial_state,
                        "captured_monotonic": snapshot_started,
                        "capture_ms": (captured_monotonic - snapshot_started) * 1000.0,
                        "artifacts": bool(grounding_prompt),
                        "device": _initial_snapshot_device_key(bridge),
                        "source_generation": _initial_snapshot_source_generation(
                            initial_observation),
                        "bridge_source_generation": (
                            snapshot_generation_after
                            if snapshot_generation_after is not None
                            else snapshot_generation_before),
                    }
                    if snapshot_generation_before is None or snapshot_generation_after is None:
                        initial_candidate["binding_error"] = "source_generation_unavailable"
                    elif not _same_source_generations(snapshot_generation_before, snapshot_generation_after):
                        initial_candidate["binding_error"] = "source_generation_changed"
                    log(
                        "initial_observation_captured",
                        capture_ms=round(initial_candidate["capture_ms"], 1),
                        artifacts=initial_candidate["artifacts"],
                        source_generation=initial_candidate["source_generation"],
                        device=initial_candidate["device"],
                    )
                except Exception as exc:  # noqa: BLE001 - startup capture is optional
                    log(
                        "initial_observation_discarded",
                        stage="startup_capture",
                        reason=f"{type(exc).__name__}: {exc}",
                    )
            try:
                warm_metadata = sync_warmup_future.result(
                    timeout=warmup_timeout + 0.25)
                _warmed_sync = True
                log("vla_warmup", uri=timebase_uri,
                    elapsed_ms=round((time.monotonic() - warmup_started) * 1000.0, 1),
                    ok=True)
            except Exception as exc:  # noqa: BLE001 - warmup 失败不能挡住 run
                warm_metadata = None
                # A future timeout does not stop its worker.  Do not start a
                # second handshake against the same endpoint while that first
                # attempt may still be unwinding its socket.
                if not sync_warmup_future.done():
                    _sync_warmup_abandoned = True
                    sync_warmup_future.cancel()
                log("vla_warmup", uri=timebase_uri,
                    elapsed_ms=round((time.monotonic() - warmup_started) * 1000.0, 1),
                    ok=False, error=f"{type(exc).__name__}: {exc}",
                    timed_out=_sync_warmup_abandoned)
            resolved_hz, resolved_interp, timebase_source, timebase_action_dt = \
                resolve_timebase(
                    warm_metadata,
                    fallback_hz=model_control_hz,
                    fallback_interpolation=interpolation,
                    target_command_hz=timebase_target_hz,
                    max_interpolation=args.timebase_max_interpolation,
                )
            if timebase_source == "vla_metadata":
                model_control_hz = resolved_hz
                interpolation = resolved_interp
                command_control_hz = dense_command_control_hz(
                    model_control_hz, interpolation)
                control_dt_s = 1.0 / command_control_hz
            log(
                "timebase_resolved",
                source=timebase_source,
                action_dt_s=timebase_action_dt,
                model_control_hz=model_control_hz,
                interpolation=interpolation,
                command_control_hz=command_control_hz,
                control_dt_s=round(control_dt_s, 6),
            )

        # 任务首帧（profile 声明需要时）：开跑前冻结一帧，之后每拍随观测一起发。
        # 源相机由 profile.task_first_frame.source 指定，发给模型的键名是
        # profile.task_first_frame.key（vla.py build_observation 完成映射）。
        first_frame_path = None
        if first_frame_spec.get("enabled"):
            first_capture_started = time.monotonic()
            first_source = first_frame_spec.get("source") or "camera_front"
            first_observation = None
            reused_initial = False
            reused_capture_ms = None
            if initial_candidate is not None:
                issue = _initial_snapshot_freshness_issue(
                    initial_candidate, now=time.monotonic(), bridge=bridge,
                    artifacts=bool(grounding_prompt))
                if issue is None:
                    if (_model_views(initial_candidate["observation"]).get(first_source)
                            is not None):
                        first_observation = initial_candidate["observation"]
                        reused_initial = True
                        reused_capture_ms = float(
                            initial_candidate.get("capture_ms") or 0.0)
                    else:
                        log(
                            "first_frame_snapshot_fallback",
                            reason="task_first_frame_view_missing",
                            source=first_source,
                        )
                else:
                    log(
                        "initial_observation_discarded",
                        stage="first_frame",
                        reason=issue,
                    )
                    initial_candidate = None
            if first_observation is None:
                first_observation = _model_observation(
                    bridge, bool(grounding_prompt))
            first_frame_path = _model_views(first_observation).get(
                first_source
            )
            if first_frame_path is None:
                parser.error(
                    f"vla profile requires a task first frame from {first_source}, "
                    "but the robot observation has no such camera"
                )
            log(
                "first_frame_frozen",
                source=first_source,
                path=first_frame_path if isinstance(first_frame_path,str) else None,
                frame_metadata=first_observation.get("metadata",{}).get(first_source),
                capture_ms=round(
                    reused_capture_ms if reused_initial and reused_capture_ms is not None
                    else (time.monotonic() - first_capture_started) * 1000.0, 1),
                reused_initial_snapshot=reused_initial,
            )
    except BaseException:
        # Startup cancellation/failure must not leave a capture or handshake
        # future running behind a process that is already exiting.
        if sync_warmup_future is not None:
            sync_warmup_future.cancel()
        capture_pool.shutdown(wait=False)
        raise

    log(
        "cycle_validated",
        backend="cerebellum_robot",
        instruction=instruction,
        task=task or None,
        detail=detail or None,
        prompt_variant=prompt_variant,
        grounding_id=grounding_id,
        vla_backend=args.vla_backend,
        vla_uri=args.vla_uri or None,
        model_control_hz=model_control_hz,
        command_control_hz=command_control_hz,
        interpolation=interpolation,
        timebase_source=timebase_source,
        action_dt_s=timebase_action_dt,
        action_steps=max_action_steps,
        image_passing_mode=image_passing_mode,
        grounding_prompt=grounding_prompt or None,
        grounding_threshold=args.grounding_threshold if grounding_prompt else None,
        grounding_dir=str(grounding_dir) if grounding_dir else None,
        vla_profile=vla_profile_doc or None,
        skip_first_step=args.skip_first_step,
        task_first_frame=bool(first_frame_spec.get("enabled")),
        vla_rtc=bool(args.vla_rtc),
        rtc_trigger_steps=args.rtc_trigger_steps if args.vla_rtc else None,
    )
    started = time.monotonic()
    cycle = 0
    consecutive_failures = 0
    # 指令清单 sequencer（contract §4.2）：plan 文件存在时每 cycle 边界重读，当前步 /
    # 纠偏 overlay 热切换不需重启；读取失败（正在原子替换）退回上一次生效值，启动指令
    # 仍是最初兜底。变更即打点（step_active / correction_active / correction_clear），
    # vla.log 与 watch 事件流可据此对齐「哪一判属于哪一步」。
    plan_file = args.plan_file or None
    last_instruction = instruction
    last_mode = "launch"  # step | correction | launch（未接 plan/读取失败）
    # Coherent instruction identity of the last inferred/accepted cycle.  The
    # normal switch path compares semantic fields (not byte-identical text, not
    # a bare revision) so "same text, different goal" is still a handoff while a
    # metadata-only Plan write is not.
    last_identity: dict | None = None
    # Runtime model overrides are a second, independent hot-swap channel.  Keep
    # one known-good document in memory so a writer's atomic replace window (or
    # a malformed external edit) cannot make the motion loop lose its endpoint.
    runtime_file = args.runtime_file or None
    runtime_doc = None
    runtime_disk_key = None
    runtime_last_revision = 0

    def refresh_runtime_overrides():
        nonlocal runtime_doc, runtime_disk_key, runtime_last_revision
        fresh, key, changed = _load_runtime_overrides(
            runtime_file, runtime_doc, runtime_disk_key)
        if not changed:
            return False
        # Revisions are monotonic.  A stale file copied into the run directory
        # is ignored rather than rolling a live model backwards.
        try:
            revision = int(fresh.get("revision") or 0)
        except (TypeError, ValueError):
            revision = 0
        if runtime_doc is not None and revision < runtime_last_revision:
            return False
        runtime_doc = fresh
        model_robot = getattr(getattr(bridge,"client",None),"robot",None)
        if getattr(model_robot,"action_model_rap_address",""):
            model_robot.action_model_id = str(fresh.get("vla_backend") or args.vla_backend)
        runtime_disk_key = key
        runtime_last_revision = revision
        log(
            "runtime_override_applied",
            revision=revision,
            vla_backend=fresh.get("vla_backend") or args.vla_backend,
            vla_uri=fresh.get("vla_uri") or args.vla_uri or None,
            watcher_scheme=fresh.get("watcher_scheme") or None,
            applied="next_cycle",
        )
        return True

    refresh_runtime_overrides()

    def effective_runtime():
        """Resolve a stable per-cycle VLA configuration snapshot."""
        doc = runtime_doc or {}
        uri = str(doc.get("vla_uri") or args.vla_uri or "").strip()
        backend = str(doc.get("vla_backend") or args.vla_backend or "").strip()
        profile = doc.get("vla_profile") if "vla_profile" in doc else vla_profile_doc
        if profile is not None and not isinstance(profile, dict):
            profile = vla_profile_doc
        skip = doc.get("skip_first_step")
        if not isinstance(skip, bool):
            skip = args.skip_first_step
        return backend, uri, profile, skip
    # Bind the optional startup observation to the configuration that will
    # actually govern cycle 1.  The snapshot itself is read-only and
    # configuration-independent; binding here (after the run-local override
    # document was loaded) means any later Plan/config/revision change is
    # detectable before the candidate is allowed to feed inference.
    if initial_candidate is not None:
        bound_backend, bound_uri, bound_profile, bound_skip = effective_runtime()
        initial_candidate["runtime_key"] = (
            bound_backend,
            bound_uri,
            _initial_snapshot_profile_key(bound_profile),
            bool(bound_skip),
            runtime_last_revision,
        )
        initial_candidate.update(
            _initial_snapshot_plan_binding(
                plan_file, last_instruction, fallback_mode=last_mode))
        initial_candidate["instruction"] = last_instruction
        captured_generation = initial_candidate.get("bridge_source_generation")
        current_generation = _bridge_source_generation(bridge)
        if (captured_generation is not None and current_generation is not None
                and not _same_source_generations(captured_generation, current_generation)):
            initial_candidate["binding_error"] = "source_generation_changed"
        elif captured_generation is None or current_generation is None:
            initial_candidate["binding_error"] = "source_generation_unavailable"
        log(
            "initial_observation_bound",
            runtime_revision=runtime_last_revision,
            plan_revision=initial_candidate.get("plan_revision"),
            plan_present=initial_candidate.get("plan_present"),
            source_generation=initial_candidate.get("source_generation"),
            bridge_source_generation=initial_candidate.get(
                "bridge_source_generation"),
        )
    hold_logged = False  # 人工纠偏悬停态只打点一次（correction_pending），防刷屏
    human_hold_logged = False  # 人工判 error 临时悬停同样只打点一次（human_hold）
    takeover_hold_logged = False  # 接管悬停：进入/退出各打点一次
    takeover_hold_started = 0.0
    # `capture_pool` was created before the startup handshake so that lease could
    # overlap both read-only operations on the existing two-worker executor.
    # Warm the persistent VLA WebSocket while the first camera/state capture is
    # in flight.  The handshake is metadata-only, so it does not send a fake
    # action request and cannot move the robot.  If the endpoint is unavailable,
    # the normal first inference path still retries and reports the real error.
    # CEREBELLUM_VLA_WARMUP=0 可在线 A/B 关闭会话预热（排查首帧卡顿用）：
    # 关闭后首拍推理自行建链，只损失一次 ~70ms 握手，行为与 warmup 之前一致。
    # 自适应时间轴已在首拍前同步握手过（_warmed_sync）时不重复联网。
    _warmup_enabled = os.environ.get("CEREBELLUM_VLA_WARMUP", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }
    if (_warmup_enabled and not _warmed_sync and not _sync_warmup_abandoned
            and warm_model_connection is not None
            and getattr(bridge.config, "vla_uri", "")):
        warmup_uri = bridge.config.vla_uri
        warmup_timeout = max(1.0, float(args.vla_timeout_s))

        def _warm_vla() -> None:
            started = time.monotonic()
            try:
                warm_model_connection(warmup_uri, warmup_timeout)
                log("vla_warmup", uri=warmup_uri,
                    elapsed_ms=round((time.monotonic() - started) * 1000.0, 1),
                    ok=True)
            except Exception as exc:
                log("vla_warmup", uri=warmup_uri,
                    elapsed_ms=round((time.monotonic() - started) * 1000.0, 1),
                    ok=False, error=f"{type(exc).__name__}: {exc}")

        capture_pool.submit(_warm_vla)
    # Grounding gets its own 3-lane pool: one lane per camera view, so three SAM3
    # inferences cost one inference's wall-time. Reused across cycles like the
    # capture pool.
    grounding_pool = (
        ThreadPoolExecutor(
            max_workers=len(GROUNDING_CAMERAS), thread_name_prefix="cerebellum-grounding"
        )
        if grounding_prompt
        else None
    )
    # Prefetch grounding gets a single isolated lane.  Reusing capture_pool
    # would let a wedged SAM3 prefetch occupy a capture worker and block the
    # next legitimate observation (nested executor starvation).
    prefetch_grounding_pool = (
        ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="cerebellum-prefetch-grounding"
        )
        if grounding_prompt
        else None
    )

    # ── RTC overlap（--vla-rtc）──────────────────────────────────────────────
    # executing_event 置位 = 主线程正在执行 chunk；定时器触发函数只在置位窗口内
    # 干活。trigger_token 是一拍一换的所有权令牌：上一拍的定时器即使晚到也不会
    # 为错误的拍预取。预取成果通过 pending_cell 单格信箱传给下一拍，消费即清空。
    # Keep the motion loop responsive when the remote VLA endpoint has a slow
    # or flow-controlled response.  Production enables this background
    # prefetch even when the UI did not explicitly request RTC; the explicit
    # flag still wins for callers that want the historical opt-in behavior.
    async_prefetch = os.environ.get("CEREBELLUM_VLA_ASYNC_PREFETCH", "0").strip().lower() \
        not in {"0", "false", "no", "off"}
    rtc_overlap = bool(args.vla_rtc or async_prefetch)
    continuous_allowed = os.environ.get("CEREBELLUM_RTC_CONTINUOUS", "1").lower() not in {
        "0", "false", "no", "off",
    }
    # RTC chunk 的 wire target 是 FollowTrajectory 能力；RoboDojo 仿真只有
    # 绝对 move_eef，继续走 RTC 会把 slave_left.follow_trajectory 发过去并
    # 被 RAP 拒绝（unknown capability）。执行模型先声明能否承载连续 RTC，
    # 不能就退回串行 ExecuteAction——动作本身仍能正常下发。
    try:
        robot_rtc_supported = bridge.supports_continuous_rtc()
    except Exception as exc:  # noqa: BLE001 - capability probe must not block run
        robot_rtc_supported = False
        log("rtc_capability_probe_failed", error=f"{type(exc).__name__}: {exc}")
    rtc_available = rtc_overlap and robot_rtc_supported
    rtc_overlap = rtc_available
    if not robot_rtc_supported:
        log("rtc_overlap_disabled", reason="robot_contract_no_dense_rtc")

    def admit_rtc_model(metadata, source):
        # Legacy overlap only speaks inference_time. A training_time-only
        # model must negotiate the continuous contract before any prefetch.
        from data_sources.vla_registry import _rtc_declared

        metadata = metadata if isinstance(metadata, dict) else {}
        declared = _rtc_declared(metadata)
        rtc_obj = metadata.get("rtc") if isinstance(metadata.get("rtc"), dict) else {}
        cb_obj = metadata.get("cb_rtc") if isinstance(metadata.get("cb_rtc"), dict) else {}
        mode = rtc_obj.get("rtc_mode") or cb_obj.get("mode")
        continuous_supported = continuous_allowed and rtc_stream.supports_continuous_rtc(metadata)
        if not declared:
            reason = "model_declares_no_rtc"
        elif (mode == "training_time" or metadata.get("application_rtc")) and not continuous_supported:
            reason = "model_rtc_contract_unavailable"
        elif simulation_pacing is not None and not continuous_supported:
            reason = "simulation_requires_execution_cursor"
        else:
            reason = None
        log("rtc_model_handshake", source=source, model_supported=declared,
            eligible=reason is None, reason=reason, declared_mode=mode)
        if reason:
            log("rtc_overlap_disabled", reason=reason)
        return reason is None

    check_rtc_model = rtc_available and args.vla_rtc
    # The startup handshake belongs to the original model. After a model
    # switch or unavailable warmup, admit it using the first ordinary reply's
    # connection metadata before scheduling any overlapping work.
    if (check_rtc_model and isinstance(warm_metadata, dict)
            and any(key in warm_metadata for key in ("rtc", "cb_rtc", "application_rtc", "capabilities"))
            and effective_runtime()[:2] == (args.vla_backend, str(args.vla_uri or timebase_uri).strip())):
        rtc_overlap = admit_rtc_model(warm_metadata, "startup")
        check_rtc_model = False
    rtc_trigger_s = args.rtc_trigger_steps / model_control_hz
    recent_motion_s: deque[float] = deque(maxlen=5)
    last_executed_target: list | None = None
    last_executed_plan_row: int | None = None
    infer_pool = (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="cerebellum-rtc-infer")
        if rtc_available
        else None
    )
    pending_lock = threading.Lock()
    pending_cell: list[dict | None] = [None]
    # There must be at most one remote prefetch in flight.  A timed-out future
    # remains alive until its socket unwinds; submitting another request to the
    # single-worker executor during that window creates an unbounded queue and
    # explains the monotonic 0.6s -> 6s tail seen in the live run.
    inflight_prefetch: list[object | None] = [None]
    prefetch_grounding_inflight: list[object | None] = [None]
    executing_event = threading.Event()
    trigger_token_cell: list[object | None] = [None]
    rtc_lock = threading.Lock()
    # Legacy backends retain the historical 16 Hz clock. A B7 training_time
    # handshake replaces it with the server's cb_rtc.action_dt_s before the
    # first action chunk is sent to the motion service.
    from cerebellum_robot.action_public import AdaptiveJpegQuality, RTC_PROTOCOL

    rtc_run = {
        "prev": None,
        "origin": None,
        "instruction": "",
        "delay_steps": 12,
        "handoff_delay_steps": 0,
        "roundtrip_ms": 0.0,
        "window_steps": 0,
        "plan_cursor": 0,
        "execute_horizon": 0,
        "mode": "",
        "max_delay": 30,
        "num_flow": 10,
        "offset": 1,
        "model_hz": model_control_hz,
        "action_dt_s": 1.0 / model_control_hz,
        "control_dt_s": control_dt_s,
        "interpolation": interpolation,
        "timing_source": timebase_source,
        "disabled": False,
        "latency_blocked": False,
        "latency_history": deque(maxlen=3),
        "public_jpeg_quality": None,
        "public_jpeg_adaptation": AdaptiveJpegQuality(),
        "contract_logged": False,
        "epoch": 0,
    }
    continuous = None
    continuous_runtime_key = None
    rtc_load_timing = rtc_stream.RtcLoadTiming()

    def _configured_image_quality() -> int:
        from cerebellum_robot.action_public import JPEG_QUALITY, TRANSPORT

        if args.vla_image_quality is not None:
            return args.vla_image_quality
        robot = getattr(getattr(bridge, "client", None), "robot", None)
        transport = getattr(robot, "vla_transport_name", None) or args.vla_transport
        return JPEG_QUALITY if transport == TRANSPORT else 70

    def _training_time_active() -> bool:
        with rtc_lock:
            return bool(
                rtc_overlap
                and not rtc_run["disabled"]
                and not rtc_run["latency_blocked"]
                and rtc_run["mode"] == "training_time"
            )

    def _drop_rtc_prefix(reason: str) -> None:
        with rtc_lock:
            rtc_run["epoch"] += 1
            had = rtc_run["prev"] is not None
            rtc_run["prev"] = None
            rtc_run["origin"] = None
            rtc_run["instruction"] = ""
        trigger_token_cell[0] = None
        with pending_lock:
            pending_cell[0] = None
        if continuous is not None:
            continuous.stop(reason)
        if had:
            log("rtc_prefix_drop", reason=reason)

    def _request_soft_transition(
        old_identity: dict | None,
        new_identity: dict,
        *,
        reason: str,
        source: str,
    ) -> dict | None:
        """Record a step/correction switch without stopping the physical queue.

        The accepted RTC plan, its publish clock and the session ownership stay
        intact.  Only obsolete inference candidates are fenced (epoch/token);
        the next inference uses the new instruction with the existing prefix.
        """
        with rtc_lock:
            rtc_run["epoch"] += 1
        trigger_token_cell[0] = None
        with pending_lock:
            pending_cell[0] = None
        pending = None
        if continuous is not None:
            pending = continuous.request_transition(
                new_identity,
                reason=reason,
                source=source,
                baseline=old_identity,
            )
        log(
            "instruction_transition",
            ts=time.time(),
            source=source,
            reason=reason,
            old=old_identity,
            new=new_identity,
            session_owned=continuous is not None,
            session_id=(continuous.session_id() if continuous is not None else None),
            applied_identity=(
                continuous.applied_identity() if continuous is not None else None
            ),
            pending=bool(pending),
        )
        return pending

    def _remember_chunk(result: dict, expected_epoch: int) -> None:
        nonlocal continuous, rtc_overlap, check_rtc_model
        if not isinstance(result, dict):
            return
        with rtc_lock:
            if expected_epoch != rtc_run["epoch"]:
                raise rtc_stream.RtcStreamReset("inference belongs to an obsolete runtime epoch")
            if check_rtc_model:
                rtc_overlap = admit_rtc_model(result.get("metadata"), "first_prediction")
                check_rtc_model = False
            if not rtc_overlap:
                return
            first_contract = not rtc_run["mode"]
            if first_contract:
                contract = rtc_chunk.contract_from_metadata(
                    result.get("metadata"), result.get("response")
                )
                if contract["mode"]:
                    if contract["action_dt_s"] is not None:
                        model_hz, subdivisions, control_dt_s = rtc_chunk.command_timing(
                            contract["action_dt_s"],
                            min_control_dt_s=(bridge.rtc_minimum_control_dt_s()
                                if callable(getattr(bridge, 'rtc_minimum_control_dt_s', None)) else .005),
                        )
                        rtc_run["model_hz"] = model_hz
                        rtc_run["action_dt_s"] = float(contract["action_dt_s"])
                        rtc_run["interpolation"] = subdivisions
                        rtc_run["control_dt_s"] = control_dt_s
                        rtc_run["timing_source"] = ("application_rtc.action_dt_s" if (result.get("metadata") or {}).get("application_rtc") else "cb_rtc.action_dt_s")
                    rtc_run["mode"] = contract["mode"]
                    rtc_run["max_delay"] = int(contract["delay_limit"])
                    if simulation_pacing is not None and contract.get('action_dt_s'):
                        simulation_pacing.configure(float(contract['action_dt_s']) * int(contract['delay_limit']))
                    rtc_run["num_flow"] = contract["num_flow_steps"]
                    rtc_run["offset"] = contract["predict_action_offset"]
                    rtc_run["delay_steps"] = min(
                        int(rtc_run["delay_steps"]), int(rtc_run["max_delay"])
                    )
                    rtc_run["contract_logged"] = True
                    log("rtc_contract", **contract,
                        effective_max_inference_delay=rtc_run["max_delay"],
                        model_control_hz=round(float(rtc_run["model_hz"]), 4),
                        interpolation=rtc_run["interpolation"],
                        command_control_dt_s=rtc_run["control_dt_s"],
                        timing_source=rtc_run["timing_source"])
                elif not rtc_run["contract_logged"]:
                    rtc_run["contract_logged"] = True
                    log(
                        "rtc_contract",
                        mode="",
                        metadata_keys=list((result.get("metadata") or {}))[:12],
                    )
            contract = rtc_budget.application_contract(result.get("metadata") or {}) if rtc_overlap else None
            limit = 0
            if contract is not None:
                latest_ms = rtc_budget.measured_latency(result)
                history = rtc_run["latency_history"]
                history.append(latest_ms)
                was_blocked = rtc_run["latency_blocked"]
                device_limit = getattr(bridge.client.robot, "rtc_row_tick_limit", 0)
                limit = rtc_budget.playback_limit(rtc_run["interpolation"], device_limit)
                prediction_ms = latest_ms if limit and not was_blocked else max(history)
                load_ms = rtc_load_timing.allowance_ms() if limit else None
                measured_ms = prediction_ms + (load_ms or 0.0)
                scale = getattr(simulation_pacing, "current", None)
                policy = rtc_budget.evaluate_playback(
                    measured_ms, contract, rtc_run["control_dt_s"], limit,
                    simulation_scale=scale if isinstance(scale, (int, float)) else 1.0)
                if first_contract and simulation_pacing is not None and continuous is None and not policy["eligible"]:
                    # The initial observation is stationary. Establish a device pacing cap
                    # before opening a queue; later handoffs use its actual execution cursor.
                    simulation_pacing.fit_first_prediction(policy)
                    if simulation_pacing.current != scale and isinstance(simulation_pacing.current, (int, float)):
                        policy = rtc_budget.evaluate_playback(
                            measured_ms, contract, rtc_run["control_dt_s"], limit,
                            simulation_scale=simulation_pacing.current)
                layer = "playback_load" if limit else "model_latency"
                if limit:
                    policy["latest_sample_ms"] = latest_ms if math.isfinite(latest_ms) else None
                    policy["prediction_ms"] = prediction_ms if math.isfinite(prediction_ms) else None
                    policy["rap_load_ms"] = load_ms
                    if was_blocked and policy["eligible"] and len(history) < history.maxlen:
                        policy.update(eligible=False, reason="awaiting_latency_recovery")
                rtc_run["latency_blocked"] = not policy["eligible"]
                result["rtc_adaptation"] = policy
                if not policy["eligible"]:
                    if continuous is not None:
                        raise rtc_stream.RtcLatencyBudgetExceeded(policy["reason"], layer=layer, **policy)
                    if limit and not was_blocked:
                        history.clear()
                    if policy["reason"] != "awaiting_latency_recovery":
                        log("rtc_auto_sync", layer=layer, **policy)
                elif was_blocked:
                    log("rtc_auto_recovered", samples=len(history), **policy)
            from cerebellum_robot.action_public import TRANSPORT
            model_rtt_ms = result.get("roundtrip_ms")
            if (args.vla_image_quality is None and result.get("transport") == TRANSPORT
                    and isinstance(model_rtt_ms, (int, float)) and math.isfinite(model_rtt_ms)):
                quality = rtc_run["public_jpeg_adaptation"].observe(
                    model_rtt_ms, sync_fallback=rtc_run["latency_blocked"])
                if rtc_run["public_jpeg_quality"] != quality:
                    rtc_run["public_jpeg_quality"] = quality
                    log("rtc_jpeg_quality", quality=quality, model_rtt_ms=round(model_rtt_ms, 1),
                        sync_fallback=rtc_run["latency_blocked"])
            if (continuous is not None or (continuous_allowed and rtc_overlap and not rtc_run["latency_blocked"]
                    and rtc_stream.supports_continuous_rtc(result.get("metadata") or {}))):
                if continuous is None:
                    continuous = rtc_stream.ContinuousRtcSession(
                        bridge.client.robot,
                        log,
                        trigger_steps=args.rtc_trigger_steps,
                        max_delay=int(rtc_run["max_delay"]),
                        initial_delay=int(
                            os.environ.get("CEREBELLUM_RTC_INITIAL_DELAY", "7")
                        ),
                        capture_offset_ticks=int(
                            os.environ.get("CEREBELLUM_RTC_CAPTURE_OFFSET_TICKS", "1")
                        ),
                        pacing=simulation_pacing,
                        load_timing=rtc_load_timing if limit else None,
                    )
                continuous.configure(
                    result, control_dt_s=float(rtc_run["control_dt_s"]),
                    interpolation=int(rtc_run["interpolation"]),
                )
            pred = result.get("action_pred")
            # Continuous plans are committed only after motion confirms loading.
            if continuous is None and isinstance(pred, list) and pred:
                rtc_run["prev"] = pred
                rtc_run["instruction"] = str(result.get("instruction") or "")
            rtc_run["roundtrip_ms"] = float(result.get("roundtrip_ms") or 0.0)
            rtc_run["delay_steps"] = rtc_chunk.delay_steps_from_roundtrip(
                float(result.get("roundtrip_ms") or 0.0),
                float(rtc_run["model_hz"]),
                int(rtc_run["max_delay"]),
            ) if float(result.get("roundtrip_ms") or 0.0) > 0 else rtc_run["delay_steps"]

    def _rtc_request_spec(observed_at: float, observation_timestamp_ms: int = 0) -> dict:
        if continuous is not None and continuous.enabled:
            return continuous.request_spec(
                observation_timestamp_unix_ms=observation_timestamp_ms,
            )
        with rtc_lock:
            if not rtc_overlap or rtc_run["disabled"] or rtc_run["latency_blocked"]:
                return {"use_rtc": False, "rtc": None}
            if rtc_run["mode"] == "inference_time":
                return {"use_rtc": True, "rtc": {"mode": "inference_time"}}
            if rtc_run["mode"] != "training_time":
                return {"use_rtc": False, "rtc": None}
            prev = rtc_run["prev"]
            if not prev:
                return {"use_rtc": True, "rtc": {"mode": "training_time"}}
            elapsed = rtc_chunk.model_steps_elapsed(
                rtc_run["origin"], observed_at, float(rtc_run["model_hz"])
            )
            index = int(rtc_run["plan_cursor"]) + elapsed
            # Wall time can advance beyond the final row while motion holds
            # its endpoint. The server's prefix must start no later than the
            # last row actually streamed, or the next reply begins in the
            # unexecuted future of the old plan.
            endpoint_row = int(rtc_run["window_steps"]) - 1
            if endpoint_row >= 0 and index > endpoint_row:
                log(
                    "rtc_s_model_cap", clock_s_model=index,
                    executed_endpoint_row=endpoint_row,
                )
                index = endpoint_row
            if index < 0 or index >= len(prev) - 1:
                return {"use_rtc": True, "rtc": {"mode": "training_time"}}
            delay = rtc_chunk.delay_for_swap(
                max(int(rtc_run["delay_steps"]),
                    int(rtc_run["handoff_delay_steps"])),
                int(rtc_run["window_steps"]),
                index,
                int(rtc_run["max_delay"]),
            )
            return {
                "use_rtc": True,
                "rtc": {
                    "mode": "training_time",
                    "prev_action_chunk": prev,
                    "inference_delay": delay,
                    "s_model": index,
                    "execute_horizon": max(
                        1, int(rtc_run["execute_horizon"] or args.rtc_trigger_steps)
                    ),
                    "num_flow_steps": int(rtc_run["num_flow"]),
                    "predict_action_offset": int(rtc_run["offset"]),
                    "max_inference_delay": int(rtc_run["max_delay"]),
                },
            }

    def _infer_rtc(
        instruction: str,
        views,
        state,
        rtc_observed_at: float | None = None,
        rtc_capture_started_at: float | None = None,
        rtc_observation_timestamp_ms: int = 0,
        _expected_rtc_epoch: int | None = None,
        **kwargs,
    ) -> dict:
        observed = (
            time.monotonic() if rtc_observed_at is None else float(rtc_observed_at)
        )
        with rtc_lock:
            infer_epoch = (int(rtc_run["epoch"]) if _expected_rtc_epoch is None
                           else int(_expected_rtc_epoch))
            if infer_epoch != rtc_run["epoch"]:
                raise rtc_stream.RtcStreamReset("prefetch belongs to an obsolete runtime epoch")
            quality = rtc_run["public_jpeg_quality"]
        if quality is not None:
            kwargs["image_quality"] = quality
        spec = _rtc_request_spec(observed, rtc_observation_timestamp_ms)
        if spec.get('stream') and rtc_capture_started_at is not None:
            spec['stream']['pipeline_started_at_monotonic'] = rtc_capture_started_at
        kwargs["use_rtc"] = spec["use_rtc"]
        kwargs["rtc"] = spec["rtc"]
        rtc = spec["rtc"] or {}
        if rtc.get("prev_action_chunk") is not None:
            log(
                "rtc_request",
                mode=rtc.get("mode"),
                s_model=rtc.get("s_model"),
                inference_delay=rtc.get("inference_delay"),
                prefix_rows=len(rtc.get("prev_action_chunk") or []),
                execute_horizon=rtc.get("execute_horizon"),
            )
        try:
            result = bridge.vla_infer(instruction, views, state, **kwargs)
        except Exception as exc:
            if not rtc_chunk.is_reanchor_error(str(exc)):
                raise
            if continuous is not None and continuous.enabled:
                # A moving queue makes a same-image retry stale.
                if continuous.protocol == RTC_PROTOCOL:
                    raise rtc_stream.RtcReanchorRequired(str(exc)) from exc
                raise
            log("rtc_reanchor", error=f"{type(exc).__name__}: {exc}"[:400])
            with rtc_lock:
                if "cb_unsupported_mode" in str(exc):
                    rtc_run["disabled"] = True
                rtc_run["prev"] = None
                rtc_run["origin"] = None
            kwargs["use_rtc"] = False
            kwargs["rtc"] = None
            result = bridge.vla_infer(instruction, views, state, **kwargs)
        if rtc_capture_started_at is not None:
            result['observation_to_prediction_ms']=(time.monotonic()-rtc_capture_started_at)*1000
        _remember_chunk(result, infer_epoch)
        if spec.get("stream"):
            result["rtc_stream_context"] = spec["stream"]
        return result

    def _rtc_fire_prefetch(
        target_instruction: str,
        target_cycle: int,
        token: object,
        target_vla_backend: str,
        target_vla_uri: str,
        target_vla_profile,
        target_skip_first_step: bool,
        target_runtime_revision: int,
    ) -> None:
        """Timer callback fired mid-execution: capture fresh obs/state, ground
        (same semantics as the serial path — grounding precedes every VLA call),
        and kick off an async use_rtc inference for the NEXT cycle. Any invalid
        state (execution over, stop sentinel, stale token, capture failure) simply
        skips the prefetch — the target cycle then falls back to serial inference."""
        if token is not trigger_token_cell[0]:
            return
        if not executing_event.is_set() or stop_file.exists() or rtc_run["latency_blocked"]:
            return
        source_mode = ("continuous"
                       if continuous is not None and continuous.enabled
                       else "legacy")
        with rtc_lock:
            target_rtc_epoch = int(rtc_run["epoch"])
        with pending_lock:
            if pending_cell[0] is not None:
                return
            active_future = inflight_prefetch[0]
            if active_future is not None and not active_future.done():
                log("rtc_prefetch_skipped", target_cycle=target_cycle + 1,
                    reason="inflight")
                return
        fired_at = time.monotonic()
        capture_started = time.monotonic()
        try:
            observation, pref_state = _model_snapshot(
                bridge, capture_pool, bool(grounding_prompt), rtc_images=True,
                image_quality=rtc_run["public_jpeg_quality"] or args.vla_image_quality)
            _log_model_observation(observation, cycle=target_cycle + 1, source='prefetch')
        except Exception as exc:
            log(
                "rtc_prefetch_error",
                stage="capture",
                target_cycle=target_cycle + 1,
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        prefetch_capture_ms = (time.monotonic() - capture_started) * 1000.0
        obs_monotonic = time.monotonic()
        grounding = None
        if grounding_prompt:
            with pending_lock:
                prior = prefetch_grounding_inflight[0]
                if prior is not None and not prior.done():
                    log("rtc_prefetch_error", stage="grounding_busy",
                        target_cycle=target_cycle + 1,
                        error="previous prefetch grounding still running")
                    return
            grounding_future = prefetch_grounding_pool.submit(
                _run_grounding,
                bridge,
                observation,
                grounding_prompt,
                args.grounding_threshold,
                grounding_dir,
                target_cycle + 1,
                grounding_pool,
            )
            with pending_lock:
                prefetch_grounding_inflight[0] = grounding_future

            def _clear_grounding(done_future) -> None:
                with pending_lock:
                    if prefetch_grounding_inflight[0] is done_future:
                        prefetch_grounding_inflight[0] = None

            grounding_future.add_done_callback(_clear_grounding)
            try:
                # Match the serial path's bound: a wedged SAM3 service must
                # not hold the prefetch worker/cadence.  On timeout skip this
                # prefetch and let the next cycle take the normal bounded
                # serial grounding path; the still-running future remains
                # single-flight gated above.
                grounding = grounding_future.result(timeout=GROUNDING_TIMEOUT_S)
            except Exception as exc:
                log("rtc_prefetch_error", stage="grounding",
                    target_cycle=target_cycle + 1,
                    error=f"{type(exc).__name__}: {exc}")
                return
            _log_grounding(target_cycle + 1, grounding)
        if (token is not trigger_token_cell[0]
                or not executing_event.is_set() or stop_file.exists()):
            # Execution ended (or a verdict landed) while grounding — the chunk we
            # just observed may already be obsolete; don't queue a stale prefetch.
            return
        assert infer_pool is not None
        try:
            vla_views = _model_views(observation)
            if first_frame_path is not None:
                # 与串行路径同语义：profile 声明 task_first_frame 时每拍附带冻结首帧。
                vla_views = {**vla_views, "task_first_frame": first_frame_path}
            future = infer_pool.submit(
                _infer_rtc,
                target_instruction,
                vla_views,
                pref_state,
                # Prefetch is opportunistic.  Never let a slow remote request
                # occupy the single prefetch worker for the full interactive
                # VLA timeout and starve every later cycle.
                rtc_observed_at=obs_monotonic,
                rtc_capture_started_at=capture_started,
                rtc_observation_timestamp_ms=rtc_stream.observation_timestamp_ms(
                    observation),
                _expected_rtc_epoch=target_rtc_epoch,
                timeout_s=min(float(args.vla_timeout_s), RTC_PREFETCH_MAX_WAIT_S + 0.5),
                image_quality=_configured_image_quality(),
                skip_first_step=target_skip_first_step,
                max_action_steps=max_action_steps,
                task=task or None,
                prompt_variant=prompt_variant,
                vla_profile=target_vla_profile,
                vla_uri=target_vla_uri,
            )
            with pending_lock:
                inflight_prefetch[0] = future

            def _clear_inflight(done_future) -> None:
                with pending_lock:
                    if inflight_prefetch[0] is done_future:
                        inflight_prefetch[0] = None

            future.add_done_callback(_clear_inflight)
        except Exception as exc:
            log(
                "rtc_prefetch_error",
                stage="submit",
                target_cycle=target_cycle + 1,
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        with pending_lock:
            pending_cell[0] = {
                "future": future,
                "instruction": target_instruction,
                # The timer fires while `target_cycle` is executing; the
                # captured chunk belongs to the following cycle.  Storing the
                # current number made every prefetch fail the consumer's
                # stale-cycle fence and silently fell back to blocking VLA.
                "target_cycle": target_cycle + 1,
                "vla_backend": target_vla_backend,
                "vla_uri": target_vla_uri,
                "runtime_revision": target_runtime_revision,
                "source_mode": source_mode,
                "grounding": grounding,
                "fired_monotonic": fired_at,
                "obs_monotonic": obs_monotonic,
                "capture_ms": round(prefetch_capture_ms, 1),
                "capture_timing": observation.get('capture_timing'),
                "capture_source": observation.get('capture_source'),
                # F3.6: 观测帧的墙钟随成果同行——消费端算 obs_age_s 需要
                # 「首条命令时刻 − 观测采集时刻」，预取路径主循环手里没有
                # observation，不带这个键该滞后在 RTC 拍上恒 null。
                "obs_ts_unix_ms": int(
                    observation.get("timestamp_unix_ms") or 0),
            }
        log(
            "rtc_prefetch_fired",
            target_cycle=target_cycle + 1,
            instruction=target_instruction,
            trigger_steps=args.rtc_trigger_steps,
            capture_ms=round(prefetch_capture_ms, 1),
        )

    def _prefetch_next_cycle(
        *,
        cycle: int,
        instruction: str,
        token: object,
        vla_backend: str,
        vla_uri: str,
        vla_profile,
        skip_first_step: bool,
        runtime_revision: int,
    ) -> None:
        """Prefetch immediately at the confirmed continuous publish cadence.

        submit_and_wait has already confirmed loading AND waited for the
        device's publish cursor to reach the next request boundary. Scheduling
        another wall timer here delays the model for a second cadence period.
        Capture and launch the next inference before cycle bookkeeping; the
        already accepted device queue continues executing throughout.
        """
        if not rtc_overlap or cycle + 1 >= cycle_limit:
            return
        # Do not launch a prefetch for an instruction that was just replaced:
        # the next cycle must make the transition decision first, and a stale
        # prefetch would burn a model request against the old step.
        if plan_file:
            plan = instruction_plan.load(plan_file)
            if plan is not None:
                if instruction_plan.correction_pending(plan):
                    return
                current, _mode = instruction_plan.current_instruction(
                    plan, instruction)
                if str(current or "") != str(instruction or ""):
                    return
        log(
            "rtc_schedule",
            cycle=cycle + 1,
            trigger_after_ms=0.0,
            trigger_source="device_publish_cursor",
        )
        _rtc_fire_prefetch(
            instruction, cycle, token, vla_backend, vla_uri,
            vla_profile, skip_first_step, runtime_revision)

    attempt_origin = time.monotonic()
    attempt_budget_s = max(0.0, float(getattr(args, "max_seconds", 0) or 0))
    cycle_limit = args.cycles
    if attempt_budget_s > 0:
        # 请求里的 cycles（大脑默认 50，大约一分钟）不能抢在墙钟之前把尝试收掉。
        # 4000 只防止时钟判断失效时无限循环。
        cycle_limit = max(int(args.cycles), 4000)

    def _defer_attempt(seconds: float) -> None:
        nonlocal attempt_origin
        if seconds > 0:
            attempt_origin += seconds

    timed_out = False
    fatal_rtc_contract = False
    fatal_cycle_failure = False
    environment_ended = False
    try:
        while cycle < cycle_limit:
            if stop_file.exists():
                log("stopping", reason="stop_file", cycles=cycle)
                break
            if attempt_budget_s > 0 and (time.monotonic() - attempt_origin) >= attempt_budget_s:
                timed_out = True
                log(
                    "stopping",
                    reason="attempt_timeout",
                    cycles=cycle,
                    elapsed_s=round(time.monotonic() - attempt_origin, 1),
                    budget_s=attempt_budget_s,
                )
                break
            refresh_runtime_overrides()
            cycle_vla_backend, cycle_vla_uri, cycle_vla_profile, cycle_skip_first_step = (
                effective_runtime()
            )
            runtime_key = (cycle_vla_backend, cycle_vla_uri, runtime_last_revision)
            if continuous_runtime_key is not None and runtime_key != continuous_runtime_key:
                _drop_rtc_prefix("runtime_changed")
                if continuous is not None:
                    continuous.close()
                    continuous = None
                with rtc_lock:
                    rtc_load_timing = rtc_stream.RtcLoadTiming()
                    rtc_overlap = rtc_available
                    check_rtc_model = rtc_available and args.vla_rtc
                    rtc_run["mode"] = ""
                    rtc_run["contract_logged"] = False
                    rtc_run["disabled"] = False
                    rtc_run["latency_blocked"] = False
                    rtc_run["latency_history"].clear()
                    rtc_run["public_jpeg_quality"] = None
                    rtc_run["public_jpeg_adaptation"] = AdaptiveJpegQuality()
                    rtc_run["delay_steps"] = 12
                    rtc_run["handoff_delay_steps"] = 0
            continuous_runtime_key = runtime_key
            # 人工接管：操作员点了「接管」——环路原地悬停（在飞拍由下方抢占门禁
            # 早停取消），不推理、不烧 cycle；server 轮询到 ack 哨兵（确认机械臂
            # 已收手）后拉起厂商遥操任务接管驱动权。哨兵撤销（「取消接管」/遥操
            # 拉起失败/run 收尾）即无缝回到模型驱动——进程、指令清单、cycle 计数
            # 全程不变，所以恢复后接拍的指令与预算都与悬停前完全一致。
            if takeover_requested(takeover_file):
                if not takeover_hold_logged:
                    _drop_rtc_prefix("takeover")
                    takeover_hold_logged = True
                    takeover_hold_started = time.monotonic()
                    if takeover_ack_file is not None:
                        try:
                            takeover_ack_file.write_text("arm yielded\n", encoding="utf-8")
                        except OSError:
                            pass
                    log("takeover_hold_enter", cycle=cycle)
                time.sleep(0.05)
                _defer_attempt(0.05)
                continue
            if takeover_hold_logged:
                takeover_hold_logged = False
                log(
                    "takeover_hold_exit",
                    cycle=cycle,
                    held_s=round(time.monotonic() - takeover_hold_started, 1),
                )
                if takeover_ack_file is not None:
                    try:
                        takeover_ack_file.unlink()
                    except OSError:
                        pass
            if pause_file is not None and pause_file.exists():
                _drop_rtc_prefix("pause")
            pause_mark = time.monotonic()
            pause_stopped = wait_while_paused(pause_file, stop_file, cycle + 1, takeover_file)
            _defer_attempt(time.monotonic() - pause_mark)
            if pause_stopped:
                continue

            # 人工判 error 临时悬停：hold 哨兵在 → 不推理、不烧 cycle，原地保持等
            # 「判定确认」（→ stop 哨兵、run 结束）或弹窗「取消」（→ 哨兵删除、
            # 回到原指令）。在飞 chunk 由 cycle_preempt_reason 的 human_hold
            # 分支抢占取消——与纠偏悬停同权，但独立于 plan，单指令 run 同样生效。
            if hold_file is not None and hold_file.exists():
                if not human_hold_logged:
                    _drop_rtc_prefix("human_hold")
                    human_hold_logged = True
                    log("human_hold", cycle=cycle)
                time.sleep(0.2)
                _defer_attempt(0.2)
                continue
            human_hold_logged = False

            # Hot-swap point: resolve this cycle's instruction from the sequencer plan.
            correction_hold = False
            cycle_plan = None
            if plan_file:
                plan = instruction_plan.load(plan_file)
                cycle_plan = plan
                if plan is not None and instruction_plan.correction_pending(plan):
                    # 人工纠偏悬停态：操作员已按纠偏（在飞 chunk 已被 preempt 取消、机械臂
                    # 就地保持），纠偏指令还没送达——不推理、不烧 cycle，原地等 fill/clear。
                    # last_instruction/last_mode 不动：fill 后照常走 correction_active 热切换，
                    # clear（取消）后文本不变、静默回到原步。
                    correction_hold = True
                    corr = plan.get("correction") or {}
                    if not hold_logged:
                        _drop_rtc_prefix("correction_pending")
                        hold_logged = True
                        log("correction_pending", step=corr.get("step"),
                            episode=corr.get("episode"), reason=corr.get("reason"))
                elif plan is not None:
                    hold_logged = False
                    cur_instruction, mode = instruction_plan.current_instruction(plan, instruction)
                    step = instruction_plan.active_step(plan)
                    identity = instruction_identity(
                        plan, instruction, instruction=cur_instruction, mode=mode)
                    identity_changed = (
                        last_identity is not None
                        and instruction_identity_key(identity)
                        != instruction_identity_key(last_identity)
                    )
                    if identity_changed:
                        # Normal step/correction handoff: never stop.  The
                        # accepted physical plan remains the prefix source.
                        _request_soft_transition(
                            last_identity, identity,
                            reason="instruction_changed",
                            source="cycle_boundary",
                        )
                    elif (last_identity is not None and continuous is not None
                          and identity.get("revision") != last_identity.get("revision")):
                        log(
                            "instruction_revision_advanced",
                            cycle=cycle,
                            old_revision=last_identity.get("revision"),
                            new_revision=identity.get("revision"),
                            instruction=cur_instruction,
                            note="metadata-only revision keeps the physical queue",
                        )
                    if (cur_instruction != last_instruction or mode != last_mode
                            or identity_changed):
                        change_ts = time.time()
                        if mode == "correction":
                            corr = plan.get("correction") or {}
                            log("correction_active", ts=change_ts,
                                step=corr.get("step"),
                                episode=corr.get("episode"),
                                instruction=cur_instruction,
                                goal_id=identity.get("goal_id"),
                                budget_cycles=corr.get("budget_cycles"),
                                reason=corr.get("reason"))
                        elif last_mode == "correction":
                            log("correction_clear", ts=change_ts,
                                step=(step or {}).get("id"),
                                goal_id=identity.get("goal_id"),
                                instruction=cur_instruction)
                            log("step_active", ts=change_ts,
                                step=(step or {}).get("id"),
                                goal_id=identity.get("goal_id"),
                                step_total=instruction_plan.step_count(plan),
                                instruction=cur_instruction)
                        else:
                            log("step_active", ts=change_ts,
                                step=(step or {}).get("id"),
                                goal_id=identity.get("goal_id"),
                                step_total=instruction_plan.step_count(plan),
                                instruction=cur_instruction)
                    last_instruction, last_mode = cur_instruction, mode
                    last_identity = identity
                # unreadable (mid-replace): keep last_instruction — never blanks a cycle.
            if correction_hold:
                time.sleep(0.2)
                _defer_attempt(0.2)
                continue
            if last_identity is None:
                last_identity = instruction_identity(
                    None, last_instruction, mode=last_mode)

            try:
                cycle_started = time.monotonic()
                cycle_instruction = last_instruction
                cycle_identity = last_identity
                # Instruction, identity and fence must come from the same snapshot.
                cycle_plan_revision = instruction_plan.revision(cycle_plan)
                cycle_goal_id = (
                    (instruction_plan.active_step(cycle_plan) or {}).get("goal_id")
                    if cycle_plan else None
                )
                log("execution_goal", ts=time.time(), cycle=cycle,
                    goal_id=cycle_goal_id, plan_revision=cycle_plan_revision,
                    instruction=cycle_instruction,
                    instruction_mode=cycle_identity.get("mode"),
                    correction_episode=cycle_identity.get("correction_episode"),
                    instruction_identity=cycle_identity)

                def cycle_preempt_reason() -> str | None:
                    """Mandatory stop signals only (safe for the monitor thread).

                    Instruction/goal changes are *not* here: they are soft
                    transitions handled by ``cycle_transition_request`` so the
                    accepted RTC plan and session survive.  Pending human
                    correction (no instruction yet) remains a hard hold.
                    """
                    if stop_file.exists():
                        return "stop_sentinel"
                    if (attempt_budget_s > 0
                            and time.monotonic() - attempt_origin >= attempt_budget_s):
                        return "attempt_timeout"
                    if takeover_requested(takeover_file):
                        return "takeover"
                    # Continuous RTC has no per-tick pause channel: preempt the
                    # stream so the robot holds.  The prepared-chunk path pauses
                    # through pause_check instead.
                    if (continuous is not None
                            and pause_file is not None and pause_file.exists()):
                        return "pause_sentinel"
                    if hold_file is not None and hold_file.exists():
                        return "human_hold"
                    if plan_file:
                        plan = instruction_plan.load(plan_file)
                        if plan is not None and instruction_plan.correction_pending(plan):
                            corr = plan.get("correction") or {}
                            return f"correction_pending:step{corr.get('step')}"
                    if continuous is not None:
                        return None
                    return instruction_preempt_reason(
                        plan_file, cycle_instruction, instruction,
                        cycle_plan_revision, expected_identity=cycle_identity,
                    )

                def cycle_transition_request() -> dict | None:
                    """Latest desired instruction, without any stop side effect."""
                    if continuous is None or not plan_file:
                        return None
                    plan = instruction_plan.load(plan_file)
                    if plan is None or instruction_plan.correction_pending(plan):
                        return None
                    current, mode = instruction_plan.current_instruction(
                        plan, instruction)
                    identity = instruction_identity(
                        plan, instruction, instruction=current, mode=mode)
                    identity_key = instruction_identity_key(identity)
                    if identity_key == instruction_identity_key(cycle_identity):
                        # Reconcile a revert/metadata generation without telling
                        # the inference loop to discard its matching candidate.
                        continuous.request_transition(
                            identity, reason="instruction_reverted",
                            source="monitor", baseline=cycle_identity)
                        return None
                    return {
                        "reason": "instruction_changed",
                        "identity": identity,
                        "baseline": cycle_identity,
                        "source": "monitor",
                    }

                def cycle_identity_revalidate() -> dict | None:
                    """Fresh identity read for the atomic-handoff fence.

                    Returns ``None`` when the plan is mid-replace (keep the
                    candidate); a pending human correction is a mandatory hold,
                    not a candidate that may still commit.
                    """
                    if not plan_file:
                        return None
                    fresh = instruction_plan.load(plan_file)
                    if fresh is None:
                        return None
                    if instruction_plan.correction_pending(fresh):
                        raise rtc_stream.RtcStreamReset(
                            "correction pending during RTC submission")
                    current, mode = instruction_plan.current_instruction(
                        fresh, instruction)
                    return instruction_identity(
                        fresh, instruction, instruction=current, mode=mode)

                def cycle_paused():
                    return pause_file is not None and pause_file.exists()

                if continuous is not None:
                    continuous.watch_preemption(
                        cycle_preempt_reason, cycle_transition_request)
                    continuous.check_queue()
                grounding = None
                observation = None
                state = None
                actions = None
                prefetched_inference = None
                infer_source = "sync"
                prefetch_wait_ms = None
                capture_ms = None
                obs_ts_unix_ms = 0
                sync_obs_monotonic = None
                # 预取 chunk 的 action_pred 行号。None = 本拍从可执行 chunk 的开头播
                # （首拍或重锚），行号在开播时按 skip_first 取 0 或 1。
                chunk_plan_row = None
                execution_plan_row = None

                # RTC overlap 消费点（下注门）：只有「同一指令 + 目标拍对得上 + 未超龄 +
                # 无哨兵」的预取成果才被采用；其余一律丢弃回退串行推理。
                if rtc_overlap:
                    with pending_lock:
                        candidate = pending_cell[0]
                        pending_cell[0] = None
                    if candidate is not None:
                        age_s = time.monotonic() - candidate["fired_monotonic"]
                        discard_reason = None
                        if candidate["instruction"] != cycle_instruction:
                            discard_reason = "stale_instruction"
                        elif candidate["target_cycle"] != cycle:
                            discard_reason = "stale_cycle"
                        elif int(candidate.get("runtime_revision") or 0) != runtime_last_revision:
                            discard_reason = "stale_runtime_override"
                        elif age_s > RTC_PREFETCH_MAX_AGE_S:
                            discard_reason = "expired"
                        elif stop_file.exists() or takeover_requested(takeover_file):
                            discard_reason = "stop_sentinel"
                        if discard_reason is None:
                            try:
                                wait_started = time.monotonic()
                                prefetched_inference = candidate["future"].result(
                                    timeout=RTC_PREFETCH_MAX_WAIT_S
                                )
                                current_mode = ("continuous"
                                                if continuous is not None
                                                and continuous.enabled else "legacy")
                                source_mode = candidate.get("source_mode")
                                if source_mode and source_mode != current_mode:
                                    # A legacy prefetch may have negotiated a
                                    # continuous contract in its worker.  Its
                                    # stream context is not valid for the new
                                    # mode/session; discard and take a fresh
                                    # inference through the current path.
                                    raise ValueError(
                                        f"prefetch mode changed: "
                                        f"{source_mode}->{current_mode}")
                                prefetch_wait_ms = round(
                                    (time.monotonic() - wait_started) * 1000.0, 1
                                )
                                actions = [
                                    list(a) for a in prefetched_inference["actions"]
                                ]
                                if not actions:
                                    raise ValueError("prefetched chunk is empty")
                                if (
                                    _training_time_active()
                                    and candidate.get("obs_monotonic") is not None
                                ):
                                    # 墙钟只给出模型计划的候选行。运动服务在 chunk
                                    # 末尾可能重复末位姿数百毫秒，期间并未执行后续
                                    # 计划行；有固定前缀时，按上一段真实执行末行接棒。
                                    with rtc_lock:
                                        model_hz = float(rtc_run["model_hz"])
                                        offset = int(rtc_run["offset"])
                                    elapsed = rtc_chunk.model_steps_elapsed(
                                        float(candidate["obs_monotonic"]),
                                        time.monotonic(),
                                        model_hz,
                                    )
                                    clock_plan_row = rtc_chunk.executable_plan_row(
                                        elapsed,
                                        skip_first=cycle_skip_first_step,
                                        offset=offset,
                                    )
                                    rtc_s_model = prefetched_inference.get(
                                        "rtc_s_model"
                                    ) if prefetched_inference.get("rtc_sent") else None
                                    plan_row = rtc_chunk.handoff_plan_row(
                                        clock_plan_row,
                                        executed_endpoint_row=last_executed_plan_row,
                                        s_model=rtc_s_model,
                                        skip_first=cycle_skip_first_step,
                                        offset=offset,
                                    )
                                    skip = rtc_chunk.executable_skip(
                                        plan_row,
                                        skip_first=cycle_skip_first_step,
                                        offset=offset,
                                    )
                                    trimmed = rtc_chunk.drop_elapsed_prefix(actions, skip)
                                    log(
                                        "rtc_prefix_skip",
                                        cycle=cycle + 1,
                                        elapsed=elapsed,
                                        clock_plan_row=clock_plan_row,
                                        plan_row=plan_row,
                                        executed_endpoint_row=last_executed_plan_row,
                                        rtc_s_model=rtc_s_model,
                                        skip=skip,
                                        kept=len(trimmed),
                                        raw=len(actions),
                                        inference_delay=prefetched_inference.get(
                                            "rtc_inference_delay"),
                                        pinned_at_handoff=(
                                            plan_row <= int(prefetched_inference.get(
                                                "rtc_inference_delay") or 0)
                                        ),
                                        boundary_target_jump_m=(
                                            rtc_chunk.boundary_position_jump_m(
                                                last_executed_target, trimmed[0]
                                            ) if trimmed else None
                                        ),
                                    )
                                    if not trimmed:
                                        raise ValueError("prefetched prefix already consumed")
                                    actions = trimmed
                                    chunk_plan_row = plan_row
                                grounding = candidate.get("grounding")
                                capture_ms = candidate.get("capture_ms")
                                prefetched_inference['capture_timing']=candidate.get('capture_timing')
                                prefetched_inference['capture_source']=candidate.get('capture_source')
                                obs_ts_unix_ms = int(
                                    candidate.get("obs_ts_unix_ms") or 0)
                                infer_source = "prefetch"
                            except (rtc_stream.RtcStreamContractError, rtc_stream.RtcLatencyBudgetExceeded,
                                    rtc_stream.RtcReanchorRequired):
                                # Apply the same contract and safety decisions
                                # whether the sample came from prefetch or the foreground.
                                raise
                            except Exception as exc:
                                discard_reason = f"{type(exc).__name__}: {exc}"
                                prefetched_inference = None
                                actions = None
                        if discard_reason is not None:
                            log(
                                "rtc_prefetch_discarded",
                                cycle=cycle + 1,
                                reason=discard_reason,
                            )

                # 串行输入阶段（首拍 / 预取不可用回退）：现场采图 + grounding，
                # 与原串行语义逐拍一致。首拍可复用启动时与 metadata 握手重叠
                # 采集的只读快照；只有身份/时效/配置全部匹配才允许，否则丢弃并
                # 现场重采，绝不把旧帧重新贴上新身份。
                if actions is None and initial_candidate is not None:
                    candidate = initial_candidate
                    initial_candidate = None
                    candidate_runtime_key = (
                        cycle_vla_backend,
                        cycle_vla_uri,
                        _initial_snapshot_profile_key(cycle_vla_profile),
                        bool(cycle_skip_first_step),
                        runtime_last_revision,
                    )
                    discard_reason = _initial_snapshot_discard_reason(
                        candidate,
                        now=time.monotonic(),
                        cycle=cycle,
                        instruction=cycle_instruction,
                        plan_revision=cycle_plan_revision,
                        plan_identity=instruction_identity_key(cycle_identity),
                        runtime_key=candidate_runtime_key,
                        artifacts=bool(grounding_prompt),
                        bridge=bridge,
                        sentinel_reason=cycle_preempt_reason(),
                    )
                    candidate_age_ms = round(
                        (time.monotonic() - candidate["captured_monotonic"])
                        * 1000.0, 1)
                    if discard_reason is None:
                        observation = candidate["observation"]
                        state = candidate["state"]
                        capture_ms = float(candidate["capture_ms"])
                        sync_obs_monotonic = float(
                            candidate["captured_monotonic"])
                        obs_ts_unix_ms = int(
                            observation.get("timestamp_unix_ms") or 0)
                        _log_model_observation(
                            observation, cycle=cycle + 1,
                            source='startup_reuse')
                        log(
                            "initial_observation_reused",
                            cycle=cycle + 1,
                            age_ms=candidate_age_ms,
                            capture_ms=round(capture_ms, 1),
                            artifacts=candidate.get("artifacts"),
                            source_generation=candidate.get("source_generation"),
                            plan_revision=cycle_plan_revision,
                            runtime_revision=runtime_last_revision,
                        )
                    else:
                        log(
                            "initial_observation_discarded",
                            cycle=cycle + 1,
                            stage="first_inference",
                            reason=discard_reason,
                            age_ms=candidate_age_ms,
                            capture_ms=round(
                                float(candidate.get("capture_ms") or 0.0), 1),
                            plan_revision=cycle_plan_revision,
                            runtime_revision=runtime_last_revision,
                        )
                elif initial_candidate is not None:
                    # A prefetched chunk owned this first cycle; the startup
                    # candidate is single-use and must not leak into a later one.
                    initial_candidate = None
                if actions is None and observation is None:
                    capture_started = time.monotonic()
                    observation, state = _model_snapshot(
                        bridge, capture_pool, bool(grounding_prompt), rtc_images=rtc_overlap,
                        image_quality=rtc_run["public_jpeg_quality"] or args.vla_image_quality)
                    _log_model_observation(observation, cycle=cycle + 1, source='sync')
                    capture_ms = (time.monotonic() - capture_started) * 1000.0
                    sync_obs_monotonic = time.monotonic()
                    obs_ts_unix_ms = int(
                        observation.get("timestamp_unix_ms") or 0)
                if actions is None and grounding_prompt:
                    # Bounded wait: a wedged SAM3 service must not stall the control
                    # cadence — on timeout the cycle still calls the VLA ungrounded.
                    grounding_future = capture_pool.submit(
                        _run_grounding,
                        bridge,
                        observation,
                        grounding_prompt,
                        args.grounding_threshold,
                        grounding_dir,
                        cycle + 1,
                        grounding_pool,
                    )
                    try:
                        grounding = grounding_future.result(timeout=GROUNDING_TIMEOUT_S)
                    except Exception as exc:  # TimeoutError included
                        grounding = {
                            "prompt": grounding_prompt,
                            "views": {},
                            "error": f"grounding exceeded {GROUNDING_TIMEOUT_S:g}s ({type(exc).__name__})",
                        }
                    _log_grounding(cycle + 1, grounding)

                # 执行阶段：定时器/令牌对两种 chunk 来源共用——执行窗口内定时器会为
                # 下一拍预取；窗口结束（含 preempt 早退）令牌失效，杜绝过期成果。
                trigger_token = object()
                trigger_token_cell[0] = trigger_token
                executing_event.set()
                rtc_timer = None
                result = None
                try:
                    # A plan edit can land after the cycle-boundary read above while
                    # observation/grounding is still in flight.  Check once more
                    # immediately before opening the VLA RPC.  This avoids sending a
                    # stale request (and waiting for a slow network/model response)
                    # when a human completion has already advanced the plan.
                    preempt_before_infer = cycle_preempt_reason()
                    transition_before_infer = (
                        None if preempt_before_infer else cycle_transition_request())
                    if (transition_before_infer is not None
                            and continuous is not None):
                        # The instruction changed while the observation/grounding
                        # was in flight.  Do not spend an inference on it.  A
                        # revert reconciles (and cancels) the stale request, in
                        # which case the current candidate is still valid.
                        continuous.request_transition(
                            transition_before_infer["identity"],
                            reason=transition_before_infer.get("reason")
                            or "instruction_changed",
                            source="pre_infer",
                            baseline=cycle_identity,
                        )
                        pending = continuous.pending_transition()
                        if pending is not None:
                            raise rtc_stream.RtcInstructionTransition(pending)
                    if preempt_before_infer:
                        result = {
                            "ok": True,
                            "executed": False,
                            "vla": {
                                "preempted": True,
                                "preempt_reason": str(preempt_before_infer),
                                "actions": [],
                            },
                            "motion": {
                                "ok": True,
                                "preempted": True,
                                "preempt_reason": str(preempt_before_infer),
                                "execution_started": False,
                                "idle_confirmed": True,
                                "delivered_steps": 0,
                                "superseded_steps": 0,
                            },
                        }
                    elif actions is None:
                        vla_views = _model_views(observation)
                        if first_frame_path is not None:
                            vla_views = {**vla_views, "task_first_frame": first_frame_path}
                        if rtc_overlap:
                            # Do not start the overlap timer before the first VLA
                            # request completes.  Doing so creates two concurrent
                            # WebSocket requests against the single-sample server;
                            # the old scheduler could leave both workers waiting
                            # for a response and turn a 250 ms request into a
                            # multi-second retry.
                            vla_inference = _infer_rtc(
                                cycle_instruction,
                                vla_views,
                                state,
                                rtc_observed_at=sync_obs_monotonic,
                                rtc_capture_started_at=(sync_obs_monotonic - float(capture_ms or 0) / 1000
                                                        if sync_obs_monotonic is not None else None),
                                rtc_observation_timestamp_ms=rtc_stream.observation_timestamp_ms(observation),
                                timeout_s=args.vla_timeout_s,
                                image_quality=_configured_image_quality(),
                                skip_first_step=cycle_skip_first_step,
                                max_action_steps=max_action_steps,
                                task=task or None,
                                prompt_variant=prompt_variant,
                                vla_profile=cycle_vla_profile,
                                vla_uri=cycle_vla_uri,
                                cancel_check=cycle_preempt_reason,
                            )
                            prefetched_inference = vla_inference
                            actions = [list(a) for a in vla_inference["actions"]]
                            if not actions:
                                raise ValueError("VLA chunk is empty")
                        else:
                            result = bridge.vla_infer_and_execute(
                                cycle_instruction,
                                vla_views,
                                state,
                                timeout_s=args.vla_timeout_s,
                                image_quality=_configured_image_quality(),
                                skip_first_step=cycle_skip_first_step,
                                max_action_steps=max_action_steps,
                                control_dt_s=control_dt_s,
                                interpolation=interpolation,
                                interpolation_mode="linear",
                                confirm_motion=True,
                                task=task or None,
                                prompt_variant=prompt_variant,
                                preempt_check=cycle_preempt_reason,
                                preempt_poll_s=PREEMPT_POLL_S,
                                pause_check=cycle_paused,
                                vla_profile=cycle_vla_profile,
                                use_rtc=False,
                                vla_uri=cycle_vla_uri,
                            )
                    if actions is not None and result is None:
                        if continuous is not None and continuous.enabled:
                            continuous.watch_preemption(
                                cycle_preempt_reason, cycle_transition_request)
                            motion = continuous.submit_and_wait(
                                prefetched_inference, cycle_instruction,
                                cycle=cycle + 1, identity=cycle_identity,
                                revalidate=cycle_identity_revalidate)
                            result = {"ok": bool(motion["ok"]), "vla": prefetched_inference,
                                      "motion": motion}
                            infer_source = "continuous" if prefetched_inference.get("rtc_sent") else "sync"
                            if not motion.get("fresh_observation_required"):
                                _prefetch_next_cycle(
                                    cycle=cycle,
                                    instruction=cycle_instruction, token=trigger_token,
                                    vla_backend=cycle_vla_backend,
                                    vla_uri=cycle_vla_uri,
                                    vla_profile=cycle_vla_profile,
                                    skip_first_step=cycle_skip_first_step,
                                    runtime_revision=runtime_last_revision)
                        else:
                            # Start prefetch only once real action streaming is about
                            # to begin; this guarantees the timer overlaps motion,
                            # never the initial VLA inference.
                            training_time = _training_time_active()
                            with rtc_lock:
                                delay_steps = int(rtc_run["delay_steps"])
                                offset = int(rtc_run["offset"])
                                model_hz = float(rtc_run["model_hz"])
                                control_dt_s = float(rtc_run["control_dt_s"])
                                interpolation = int(rtc_run["interpolation"])
                                roundtrip_ms = float(rtc_run["roundtrip_ms"])
                                max_delay = int(rtc_run["max_delay"])
                            predicted_motion_s = (
                                statistics.median(recent_motion_s)
                                if recent_motion_s else None
                            )
                            from cerebellum_robot.action_public import SYNC_EXECUTION_HORIZON

                            # WALL X's async client plays at most 16 fresh rows
                            # per serial segment while RTC latency is over budget.
                            adaptation = prefetched_inference.get("rtc_adaptation") or {}
                            if (rtc_run["latency_blocked"] and adaptation.get("protocol") == RTC_PROTOCOL):
                                actions = actions[:SYNC_EXECUTION_HORIZON]
                            if rtc_overlap and not rtc_run["latency_blocked"]:
                                latest_trigger_s = None
                                if training_time:
                                    # The old 200 ms adaptive shift could fire after a
                                    # short B7 chunk had already finished streaming.
                                    # Keep enough time for the measured request before
                                    # the currently planned execution window closes.
                                    planned_window = rtc_chunk.execution_window(
                                        len(actions), args.rtc_trigger_steps, delay_steps
                                    ) / model_hz
                                    inference_lead_s = max(
                                        0.18, roundtrip_ms / 1000.0 + 0.08
                                    )
                                    latest_trigger_s = max(
                                        args.rtc_trigger_steps / model_hz,
                                        planned_window - inference_lead_s,
                                    )
                                trigger_s, handoff_delay = rtc_chunk.prefetch_timing(
                                    args.rtc_trigger_steps,
                                    model_hz,
                                    recent_motion_s=predicted_motion_s,
                                    roundtrip_ms=roundtrip_ms,
                                    max_delay=max_delay,
                                    latest_trigger_s=latest_trigger_s,
                                )
                                with rtc_lock:
                                    rtc_run["handoff_delay_steps"] = handoff_delay
                            else:
                                handoff_delay = delay_steps
                            if training_time:
                                # 只播到「触发步 + 预计推理延迟」。预取在触发步发出，
                                # 交接时新 chunk 已经对齐到这一时刻，多播会把旧计划的
                                # 尾巴再执行一遍。
                                now = time.monotonic()
                                play = rtc_chunk.execution_window(
                                    len(actions), args.rtc_trigger_steps, handoff_delay
                                )
                                if chunk_plan_row is None:
                                    plan_row = offset if cycle_skip_first_step else 0
                                else:
                                    plan_row = int(chunk_plan_row)
                                execution_plan_row = plan_row
                                with rtc_lock:
                                    rtc_run["origin"] = now
                                    rtc_run["plan_cursor"] = plan_row
                                    rtc_run["window_steps"] = plan_row + play
                                    rtc_run["execute_horizon"] = play
                                if 0 < play < len(actions):
                                    log(
                                        "rtc_execute_window",
                                        cycle=cycle + 1,
                                        actions=len(actions),
                                        window=play,
                                        plan_row=plan_row,
                                        delay_steps=handoff_delay,
                                        trigger_steps=args.rtc_trigger_steps,
                                    )
                                    actions = actions[:play]
                            if rtc_overlap and not rtc_run["latency_blocked"]:
                                log(
                                    "rtc_schedule",
                                    cycle=cycle + 1,
                                    trigger_after_ms=round(trigger_s * 1000.0, 1),
                                    model_control_hz=round(model_hz, 4),
                                    control_dt_s=control_dt_s,
                                    interpolation=interpolation,
                                    predicted_motion_ms=(
                                        round(predicted_motion_s * 1000.0, 1)
                                        if predicted_motion_s is not None else None
                                    ),
                                    roundtrip_ms=round(roundtrip_ms, 1),
                                    planned_inference_delay=handoff_delay,
                                    max_inference_delay=max_delay,
                                )
                                rtc_timer = threading.Timer(
                                    trigger_s,
                                    _rtc_fire_prefetch,
                                    args=(cycle_instruction, cycle, trigger_token,
                                          cycle_vla_backend, cycle_vla_uri,
                                          cycle_vla_profile, cycle_skip_first_step,
                                          runtime_last_revision),
                                )
                                rtc_timer.daemon = True
                                rtc_timer.start()
                            prepared = bridge.vla_execute_prepared(
                                actions,
                                cycle_instruction,
                                control_dt_s=control_dt_s,
                                interpolation=interpolation,
                                interpolation_mode="linear",
                                max_action_steps=max_action_steps,
                                preempt_check=cycle_preempt_reason,
                                preempt_poll_s=PREEMPT_POLL_S,
                                pause_check=cycle_paused,
                                vla_request_id=prefetched_inference.get("request_id"),
                            )
                            result = {
                                "ok": bool(prepared["motion"]["ok"]),
                                "vla": prefetched_inference,
                                "motion": prepared["motion"],
                            }
                finally:
                    executing_event.clear()
                    trigger_token_cell[0] = None
                    if rtc_timer is not None:
                        rtc_timer.cancel()
                cycle += 1
                consecutive_failures = 0

                vla = result.get("vla") or {}
                motion = result.get("motion") or {}
                motion_s = float(motion.get("elapsed_ms") or 0.0) / 1000.0
                hold_s = float(motion.get("endpoint_hold_elapsed_ms") or 0.0) / 1000.0
                if motion.get("ok") and 0.3 <= motion_s <= 2.0 and hold_s < 0.5:
                    recent_motion_s.append(motion_s)
                if (actions and motion.get("ok") and not motion.get("preempted")
                        and not motion.get("rtc_continuous")):
                    last_executed_target = list(actions[-1])
                    if execution_plan_row is not None:
                        last_executed_plan_row = (
                            int(execution_plan_row) + len(actions) - 1
                        )
                    else:
                        last_executed_plan_row = None
                elapsed_ms = (time.monotonic() - cycle_started) * 1000.0
                # F3.4/F3.6 (replay-alignment-audit.md): 真执行窗口与观测陈旧度。
                # exec_first/last 是 motion 侧首/末条命令真正发出的墙钟（0=未知，
                # 旧 motion 或取消无回执）；obs_age_s = 首条命令时刻 − 观测帧采集
                # 时刻，RTC 重叠推理下这个滞后从此可见（此前只能靠推算）。
                exec_first_unix_ms = _valid_command_ms(motion.get("first_command_unix_ms"))
                exec_last_unix_ms = _valid_command_ms(motion.get("last_command_unix_ms"))
                # obs_ts_unix_ms 按来源已备好：串行拍现场直读 observation，RTC
                # 预取拍随 pending_cell 带回（见 _rtc_fire_prefetch）。
                obs_age_s = (
                    round((exec_first_unix_ms - obs_ts_unix_ms) / 1000.0, 3)
                    if exec_first_unix_ms and obs_ts_unix_ms else None)
                if motion.get("instruction_transition"):
                    # The committed chunk belongs to the old instruction and
                    # keeps its identity.  Break cadence and let the next cycle
                    # infer the latest instruction against the same prefix; the
                    # RTC session and publish cursor are untouched.
                    transition = motion.get("instruction_transition") or {}
                    log(
                        "cycle_instruction_transition",
                        ts=time.time(),
                        cycle=cycle,
                        budget=args.cycles,
                        detail=cycle_instruction,
                        old=motion.get("applied_identity") or cycle_identity,
                        new=transition.get("identity"),
                        reason=transition.get("reason") or "instruction_changed",
                        published_steps=motion.get("published_steps"),
                        remaining_steps=motion.get("remaining_steps"),
                        rtc_continuous=True,
                        infer_source=infer_source,
                        cycle_ms=round(elapsed_ms, 1),
                        elapsed_s=round(time.monotonic() - started, 3),
                        source="cerebellum_robot",
                    )
                    continue
                if motion.get("preempted"):
                    _drop_rtc_prefix(str(motion.get("preempt_reason") or "preempt"))
                    server_infer_ms, network_ms = _infer_split_ms(vla)
                    log(
                        "cycle_preempted",
                        cycle=cycle,
                        budget=args.cycles,
                        inference_request_id=vla.get("request_id"),
                        vla_uri=vla.get("uri"),
                        detail=cycle_instruction,
                        reason=motion.get("preempt_reason"),
                        execution_started=motion.get("execution_started"),
                        idle_confirmed=motion.get("idle_confirmed"),
                        cycle_ms=round(elapsed_ms, 1),
                        capture_ms=round(capture_ms, 1) if capture_ms is not None else None,
                        infer_source=infer_source if rtc_overlap else None,
                        infer_ms=round(float(vla.get("roundtrip_ms") or 0.0), 1),
                        server_infer_ms=server_infer_ms,
                        network_ms=network_ms,
                        exec_first_unix_ms=exec_first_unix_ms or None,
                        exec_last_unix_ms=exec_last_unix_ms or None,
                        obs_age_s=obs_age_s,
                        delivered_steps=int(motion.get("delivered_steps") or 0) or None,
                        superseded_steps=int(motion.get("superseded_steps") or 0) or None,
                        elapsed_s=round(time.monotonic() - started, 3),
                        source="cerebellum_robot",
                    )
                    # The next iteration re-reads the plan, captures the post-hold
                    # robot state and infers a fresh chunk from the new instruction.
                    continue
                # 每次推理耗时：roundtrip_ms = 本次 VLA 请求的客户端往返（encode+WS+推理+decode
                # 全链路体感值）；server_timing = 推理服务端自报的分段计时，形状由后端决定，
                # 原样透传（有就带，没有不发明）。network_ms 是保留的旧字段名，
                # 表示扣掉服务端自报推理后的余量，包含客户端、传输和服务入口。
                server_timing = vla.get("server_timing") or None
                server_infer_ms, network_ms = _infer_split_ms(vla)
                log(
                    "cycle_complete",
                    cycle=cycle,
                    budget=args.cycles,
                    runtime_revision=runtime_last_revision,
                    vla_backend=cycle_vla_backend,
                    inference_request_id=vla.get("request_id"),
                    vla_uri=vla.get("uri") or cycle_vla_uri or None,
                    actions_raw=vla.get("action_count"),
                    task=task or None,
                    # 指令清单模式下 detail 直播当前执行文本（步骤/纠偏），让 vla.log
                    # 与运行快照能对齐判定事件属于哪一步；单指令旧 run 字段原样。
                    detail=(last_instruction if plan_file else detail) or None,
                    prompt_variant=prompt_variant,
                    actions=motion.get("requested_steps", vla.get("action_count")),
                    completion=motion.get("completion"),
                    convergence_checked=motion.get("convergence_checked"),
                    executed_steps=motion.get("executed_steps"),
                    motion_ms=motion.get("elapsed_ms"),
                    endpoint_hold_ms=motion.get("endpoint_hold_elapsed_ms"),
                    endpoint_hold_reason=motion.get("endpoint_hold_reason"),
                    endpoint_position_error_m=motion.get("endpoint_position_error_m"),
                    endpoint_rotation_error_rad=motion.get("endpoint_rotation_error_rad"),
                    exec_first_unix_ms=exec_first_unix_ms or None,
                    exec_last_unix_ms=exec_last_unix_ms or None,
                    obs_age_s=obs_age_s,
                    # 时间对齐原则：送达真值随行（ros_topic 实测 / 同步传输 =
                    # executed_steps；0/None = 旧 motion 未测量）。
                    delivered_steps=int(motion.get("delivered_steps") or 0) or None,
                    superseded_steps=int(motion.get("superseded_steps") or 0) or None,
                    cycle_ms=round(elapsed_ms, 1),
                    capture_ms=round(capture_ms, 1) if capture_ms is not None else None,
                    # RTC overlap 观测字段：本拍 chunk 从预取信箱拿的还是现场串行推的；
                    # 预取命中时 prefetch_wait_ms = 拍首等信箱的时间（≈0 即零等待续播）。
                    infer_source=infer_source if rtc_overlap else None,
                    prefetch_wait_ms=prefetch_wait_ms if rtc_overlap else None,
                    rtc_sent=vla.get("rtc_sent") if rtc_overlap else None,
                    rtc_mode=vla.get("rtc_mode") if rtc_overlap else None,
                    rtc_s_model=vla.get("rtc_s_model") if rtc_overlap else None,
                    rtc_inference_delay=vla.get("rtc_inference_delay") if rtc_overlap else None,
                    rtc_validation=vla.get("rtc_validation") if rtc_overlap else None,
                    rtc_continuous=bool(motion.get("rtc_continuous")),
                    rtc_published_steps=motion.get("published_steps"),
                    rtc_remaining_steps=motion.get("remaining_steps"),
                    grounding_views_found=(
                        sum(
                            1
                            for view in (grounding or {}).get("views", {}).values()
                            if view.get("found")
                        )
                        if grounding is not None
                        else None
                    ),
                    grounding_ms=(
                        max(
                            (
                                float(view.get("inference_ms") or 0.0)
                                for view in grounding.get("views", {}).values()
                            ),
                            default=None,
                        )
                        if grounding is not None
                        else None
                    ),
                    # 分段计费：grounding 整段墙钟（3 路等待 + 标注 + sidecar），
                    # VLA 服务端自报分段在 server_timing，执行在 motion_ms，
                    # 总量在 cycle_ms —— 每拍的延迟构成都可追溯。
                    grounding_stage_ms=(grounding or {}).get("stage_ms"),
                    infer_ms=round(float(vla.get("roundtrip_ms") or 0.0), 1),
                    server_infer_ms=server_infer_ms,
                    network_ms=network_ms,
                    server_timing=server_timing,
                    transport_timing=vla.get('transport_timing'),
                    rap_execution_timing=motion.get('rap_execution_timing'),
                    observation_to_prediction_ms=vla.get('observation_to_prediction_ms'),
                    application_timing=vla.get('application_timing'),
                    image_preparation=vla.get('image_preparation'),
                    adapter_timing=vla.get('adapter_timing'),
                    application_roundtrip_ms=vla.get('application_roundtrip_ms'),
                    capture_timing=(observation or {}).get('capture_timing') or vla.get('capture_timing'),
                    capture_source=(observation or {}).get('capture_source') or vla.get('capture_source'),
                    # F3.4: ms 级起点（旧 0.1s 精度对齐帧级回放不够用）。
                    elapsed_s=round(time.monotonic() - started, 3),
                    source="cerebellum_robot",
                )
                if motion.get("stream_end_reason") == "episode_succeeded":
                    environment_ended = True
                    environment = terminal_environment_state(bridge) or dict(
                        episode_id=motion.get("episode_id"), done=True, success=True)
                    log("stopping", reason="environment_terminal", cycles=cycle, environment=environment)
                    break
            except rtc_stream.RtcCandidateExpired:
                # No Write was issued. The accepted trajectory keeps playing
                # while the next iteration captures a fresh observation.
                continue
            except rtc_stream.RtcInstructionTransition as exc:
                # Soft handoff: the candidate/observation was discarded before
                # any load RPC.  Keep the accepted plan, session and device
                # streaming; the next iteration reads the latest instruction.
                transition = exc.request or {}
                log(
                    "cycle_instruction_transition_deferred",
                    ts=time.time(),
                    cycle=cycle,
                    reason=transition.get("reason") or "instruction_changed",
                    source=transition.get("source") or "submit",
                    old=transition.get("baseline"),
                    new=transition.get("identity"),
                    session_id=(continuous.session_id() if continuous is not None else None),
                    applied_identity=(
                        continuous.applied_identity() if continuous is not None else None
                    ),
                    elapsed_s=round(time.monotonic() - started, 3),
                )
                consecutive_failures = 0
                time.sleep(0.01)
                continue
            except rtc_stream.RtcReanchorRequired as exc:
                if continuous is not None:
                    continuous.stop("rtc_reanchor_required")
                    continuous.close()
                    continuous = None
                _drop_rtc_prefix("rtc_reanchor_required")
                log("rtc_reanchor", error=str(exc)[:400])
                continue
            except rtc_stream.RtcLatencyBudgetExceeded as exc:
                # Wait for confirmed stop before obtaining a new observation
                # or sending a serial chunk. Never act on the expired reply.
                if continuous is not None:
                    continuous.stop("rtc_latency_budget_exceeded")
                    continuous.close()
                    continuous = None
                if simulation_pacing is not None and not stop_file.exists():
                    simulation_pacing.recover(force=True)
                with rtc_lock:
                    rtc_run["latency_blocked"] = True
                    rtc_run["latency_history"].clear()
                    if rtc_run["public_jpeg_quality"] is not None:
                        from cerebellum_robot.action_public import RTC_CONGESTED_JPEG_QUALITY
                        rtc_run["public_jpeg_quality"] = RTC_CONGESTED_JPEG_QUALITY
                _drop_rtc_prefix("rtc_latency_budget_exceeded")
                log("rtc_auto_sync", **({"layer": "playback_load", "reason": str(exc)} | exc.budget))
                continue
            except Exception as exc:
                if continuous is not None:
                    # No old prediction may keep running through retry/backoff or
                    # a new instruction. Failed stop confirmation aborts the loop.
                    continuous.stop(f"cycle_error:{type(exc).__name__}")
                if isinstance(exc, rtc_stream.RtcStreamContractError):
                    fatal_rtc_contract = True
                    log("stopping", reason="rtc_contract_invalid", cycles=cycle,
                        error=str(exc))
                    break
                if isinstance(exc, MOTION_FAILURE_TYPES) and exc.result.get("execution_adapter") == "serial_pose":
                    stage = exc.result.get("failed_stage")
                    if stage in ("tracking_lost", "prepare"):
                        # A native rejection or sustained TCP error needs a new approach.
                        # Retrying an unchanged goal as a transport failure can move again.
                        fatal_cycle_failure = True
                        reason = "tracking_lost" if stage == "tracking_lost" else "native_target_rejected"
                        log("stopping", reason=reason, cycles=cycle, target=exc.result.get("failed_target"),
                            executed_steps=exc.result.get("executed_steps"), error=str(exc))
                        break
                environment = (terminal_environment_state(bridge)
                               if isinstance(exc, (rtc_stream.RtcStreamReset,) + MOTION_FAILURE_TYPES) else None)
                if environment is not None:
                    # A simulator's finished episode cannot accept more motion.
                    # Preserve its outcome instead of issuing five more requests
                    # and misreporting this as a model-service circuit failure.
                    log("stopping", reason="environment_terminal", cycles=cycle,
                        environment=environment, last_error=f"{type(exc).__name__}: {exc}")
                    environment_ended = True
                    break
                if isinstance(exc, MOTION_FAILURE_TYPES) and exc.result.get("requested_completion") == "target_reached":
                    # A native terminal receipt may follow partially executed motion.
                    # A fresh prediction must not silently replace an unconfirmed endpoint.
                    fatal_cycle_failure = True
                    log("stopping", reason="trajectory_endpoint_unconfirmed", cycles=cycle,
                        completion=exc.result.get("completion"), requested_steps=exc.result.get("requested_steps"),
                        executed_steps=exc.result.get("executed_steps"), feedback=exc.result.get("feedback"),
                        endpoint_position_error_m=exc.result.get("endpoint_position_error_m"),
                        endpoint_rotation_error_rad=exc.result.get("endpoint_rotation_error_rad"), error=str(exc))
                    break
                if (simulation_pacing is not None and isinstance(exc, rtc_stream.RtcStreamReset)
                        and not stop_file.exists()):
                    simulation_pacing.recover(force=True)
                consecutive_failures += 1
                retry_s = (0.05 if isinstance(exc, rtc_stream.RtcStreamReset)
                           else min(30.0, float(2 ** (consecutive_failures - 1))))
                log(
                    "cycle_failed",
                    error=f"{type(exc).__name__}: {exc}",
                    traceback=traceback.format_exc()[-8000:],
                    cycle=cycle,
                    failure_streak=consecutive_failures,
                    runtime_revision=runtime_last_revision,
                    vla_backend=cycle_vla_backend,
                    retry_s=retry_s,
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    # Retry exhaustion is a failed run, not a normal cycle
                    # budget exit. Returning 0 here made run_launch record
                    # legacy_run_exit (and exit.json rc=0) after the loop had
                    # already given up with the VLA circuit open.
                    fatal_cycle_failure = True
                    log(
                        "stopping",
                        reason="vla_circuit_open",
                        cycles=cycle,
                        failures=consecutive_failures,
                    )
                    break
                # 退避分小步睡：停止/接管哨兵不被 retry_s（最长 30s）拖住——
                # 「接管」要求按下就停，连失败重试窗也要即时让位。
                deadline = time.monotonic() + retry_s
                while (
                    time.monotonic() < deadline
                    and not stop_file.exists()
                    and not takeover_requested(takeover_file)
                ):
                    time.sleep(max(0.0, min(0.2, deadline - time.monotonic())))

    finally:
        if continuous is not None:
            try:
                continuous.close(drain=(not stop_file.exists() and not timed_out and cycle >= cycle_limit))
            except rtc_stream.RtcStreamReset as exc:
                environment = terminal_environment_state(bridge)
                if environment is None:
                    raise
                environment_ended = True
                log("stopping", reason="environment_terminal", cycles=cycle,
                    environment=environment, last_error=f"{type(exc).__name__}: {exc}")

    if simulation_pacing is not None:
        simulation_pacing.close()
    capture_pool.shutdown(wait=False)
    if infer_pool is not None:
        infer_pool.shutdown(wait=False)
    if grounding_pool is not None:
        grounding_pool.shutdown(wait=False)
    if prefetch_grounding_pool is not None:
        prefetch_grounding_pool.shutdown(wait=False)
    if not timed_out and not environment_ended and cycle >= cycle_limit:
        log("stopping", reason="cycles_exhausted", cycles=cycle, budget=cycle_limit)
    log("cycle_complete", final=True, cycles=cycle, source="cerebellum_robot")
    return 1 if (fatal_rtc_contract or fatal_cycle_failure) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
