"""Scheduling helpers for Action model training-time RTC.

The motion loop owns coordination and the previous ``action_pred``. These
functions determine the model clock and which prefix can still be used.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping


def _positive_int(value: object, default: int) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return default
    return parsed


def _declared_positive_int(value: object, name: str) -> int:
    """A present delay bound must be a finite positive integer number.

    Accepts Python ints, integral floats (protobuf Struct/MessageToDict emits
    integer 4 as 4.0) and canonical decimal integer strings (protobuf JSON
    emits int64 as ``"4"``).  Booleans, fractional/non-finite numbers and
    arbitrary text stay protocol errors.
    """
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be a positive integer")
        parsed = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)", text):
            raise ValueError(f"{name} must be a positive integer")
        parsed = int(text)
    else:
        raise ValueError(f"{name} must be a positive integer")
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _mode_from_mapping(value: object) -> str:
    if not isinstance(value, Mapping):
        return ""
    mode = str(value.get("rtc_mode") or value.get("mode") or "").strip().lower()
    if mode in {"training_time", "inference_time"}:
        return mode
    return ""


def contract_from_metadata(
    metadata: object,
    response: object = None,
) -> dict:
    """Read the server's RTC dialect from the handshake and the latest reply.

    An explicit ``training_time`` / ``inference_time`` wins. A bare ``rtc: true``
    capability flag, with no dialect, stays on the historical inference_time
    wire (two fields, no prefix).
    """
    meta = metadata if isinstance(metadata, Mapping) else {}
    reply = response if isinstance(response, Mapping) else {}
    sources = (
        meta.get("rtc"),
        meta.get("cb_rtc"),
        reply.get("rtc"),
        reply.get("cb_rtc"),
    )
    mode = ""
    max_delay = 30
    num_flow = 10
    for source in sources:
        if not mode:
            mode = _mode_from_mapping(source)
        if isinstance(source, Mapping):
            if "max_inference_delay" in source:
                max_delay = _declared_positive_int(
                    source["max_inference_delay"], "max_inference_delay")
            if "num_flow_steps" in source:
                num_flow = _declared_positive_int(
                    source["num_flow_steps"], "num_flow_steps")
    if not mode:
        mode = _mode_from_mapping(meta)
    if not mode and meta.get("rtc") is True:
        mode = "inference_time"
    if not mode:
        caps = meta.get("capabilities")
        if isinstance(caps, (list, tuple)) and any(
            str(item).strip().lower() == "rtc" for item in caps
        ):
            mode = "inference_time"
    from cerebellum_robot.rtc_budget import application_contract
    app_rtc = application_contract(meta)
    cb_sources = tuple(
        source for source in (meta.get("cb_rtc"), reply.get("cb_rtc"))
        if isinstance(source, Mapping)
    )
    action_dt_s = next(
        (source["action_dt_s"] for source in cb_sources
         if source.get("action_dt_s") is not None), None
    )
    if (any(source.get("execution_requires") == "dense_rtc_v1"
            for source in cb_sources) and action_dt_s is None):
        raise ValueError("dense_rtc_v1 requires cb_rtc.action_dt_s")
    if action_dt_s is not None:
        if (isinstance(action_dt_s, bool)
                or not isinstance(action_dt_s, (int, float))
                or not math.isfinite(action_dt_s)
                or action_dt_s <= 0):
            raise ValueError("cb_rtc.action_dt_s must be a positive finite number")
    if app_rtc is not None:
        action_dt_s = app_rtc['action_dt_s']
    # The model contract, not a local constant, says how many model rows may be
    # pinned.  ``future_delay_max`` is the trained delay; ``extended_future_delay_max``
    # is usable only when the server explicitly promises to keep the whole row
    # pinned past that trained delay.  Without that promise, never borrow it.
    future_delay_max = None
    extended_future_delay_max = None
    delay_overflow_policy = ""
    for source in cb_sources:
        if "future_delay_max" in source:
            future_delay_max = _declared_positive_int(
                source["future_delay_max"], "cb_rtc.future_delay_max")
        if "extended_future_delay_max" in source:
            extended_future_delay_max = _declared_positive_int(
                source["extended_future_delay_max"],
                "cb_rtc.extended_future_delay_max")
        policy = str(source.get("delay_overflow_policy") or "").strip().lower()
        if policy:
            delay_overflow_policy = policy
    delay_limit = max_delay
    delay_limit_source = "rtc.max_inference_delay"
    if app_rtc is not None:
        delay_limit = min(max_delay, app_rtc['max_inference_delay'])
        delay_limit_source = 'application_rtc.max_inference_delay'
    elif future_delay_max is not None:
        allowed = future_delay_max
        delay_limit_source = "cb_rtc.future_delay_max"
        if (extended_future_delay_max is not None
                and (extended_future_delay_max == future_delay_max
                     or delay_overflow_policy == "full_row_pin_warn")):
            allowed = extended_future_delay_max
            delay_limit_source = "cb_rtc.extended_future_delay_max"
        delay_limit = min(max_delay, allowed)
        if max_delay < allowed:
            delay_limit_source = "rtc.max_inference_delay"
    return {
        "mode": mode,
        "max_inference_delay": max_delay,
        "delay_limit": delay_limit,
        "delay_limit_source": delay_limit_source,
        "future_delay_max": future_delay_max,
        "extended_future_delay_max": extended_future_delay_max,
        "delay_overflow_policy": delay_overflow_policy,
        "num_flow_steps": num_flow,
        "predict_action_offset": 1,
        "action_dt_s": action_dt_s,
    }


def command_timing(
    action_dt_s: float,
    *,
    target_control_dt_s: float = 0.00625,
    min_control_dt_s: float = 0.005,
    max_control_dt_s: float = 0.1,
    max_interpolation: int = 20,
) -> tuple[float, int, float]:
    """Preserve a server model step with integer motion-RPC interpolation.

    The motion service accepts one fixed number of control ticks per model
    row. Pick the count nearest its existing 6.25 ms command period, then use
    the exact model interval divided by that count. B7's 33.7 ms step becomes
    five 6.74 ms ticks; it must not be rounded to a 16 Hz model clock.
    """
    step = float(action_dt_s)
    if not math.isfinite(step) or step < min_control_dt_s:
        raise ValueError("model action_dt_s is outside the motion control range")
    lower = max(1, math.ceil(step / max_control_dt_s))
    upper = min(max_interpolation, math.floor(step / min_control_dt_s))
    if lower > upper:
        raise ValueError("model action_dt_s cannot fit the motion control range")
    subdivisions = min(upper, max(lower, round(step / target_control_dt_s)))
    return 1.0 / step, subdivisions, step / subdivisions


def is_reanchor_error(message: str) -> bool:
    """True when the server rejected the prefix and a plain request can recover."""
    text = str(message or "").lower()
    return any(
        token in text
        for token in (
            "cb_prefix_mismatch",
            "cb_invalid_prefix",
            "cb_unsupported_mode",
            "re-anchor",
            "inference_delay must",
            "s_model must",
            "rtc_delay_exceeds_training",
            "rtc_insufficient_future_rows",
        )
    )


def model_steps_elapsed(origin: float | None, now: float, hz: float) -> int:
    if origin is None or hz <= 0:
        return 0
    return max(0, int(round((float(now) - float(origin)) * float(hz))))


def executable_plan_row(elapsed: int, *, skip_first: bool, offset: int) -> int:
    """``action_pred`` row that is due ``elapsed`` model steps after the observation.

    With the anchor row skipped, the first command is row ``offset`` (the step
    after the pose echoed at the observation). Once real time catches that row,
    the due row is just the elapsed step.
    """
    step = max(0, int(elapsed))
    if not skip_first:
        return step
    return max(max(0, int(offset)), step)


def executable_skip(plan_row: int, *, skip_first: bool, offset: int) -> int:
    """Index in the executable (anchor-dropped) chunk for ``plan_row``."""
    if not skip_first:
        return max(0, int(plan_row))
    return max(0, int(plan_row) - max(0, int(offset)))


def handoff_plan_row(
    clock_row: int,
    *,
    executed_endpoint_row: int | None,
    s_model: int | None,
    skip_first: bool,
    offset: int,
) -> int:
    """Resume from the last *executed* old-plan row, not elapsed wall time.

    The old chunk stops streaming at its execution window and can spend time
    repeating its endpoint while the robot catches up. Those elapsed seconds
    did not execute any future plan rows. For a pinned RTC reply, row zero
    corresponds to old row ``s_model``; the first executable row is ``offset``
    when the anchor is dropped.
    """
    due = max(0, int(clock_row))
    if executed_endpoint_row is None or s_model is None:
        return due
    first = max(0, int(offset)) if skip_first else 0
    endpoint_in_reply = int(executed_endpoint_row) - int(s_model)
    return min(due, max(first, endpoint_in_reply))


def aligned_s_model(
    elapsed: int,
    *,
    skip_first: bool,
    offset: int,
    rows: int,
) -> int | None:
    """Row of ``action_pred`` that corresponds to the step about to be sent.

    The executable chunk drops the anchor row when ``skip_first`` is set, so
    the plan index is one ahead of the number of model steps already streamed.
    ``None`` means the remaining tail cannot pin even one future row.
    """
    index = max(0, int(elapsed))
    if skip_first:
        index += max(0, int(offset))
    if rows <= 1 or index >= rows - 1 or index < 0:
        return None
    return index


def delay_for_swap(
    delay_steps: int,
    window_steps: int,
    s_model: int,
    max_delay: int,
) -> int:
    """Model steps to pin, covering both measured latency and the current tail."""
    delay = max(1, int(delay_steps))
    if int(window_steps) > int(s_model):
        delay = max(delay, int(window_steps) - int(s_model))
    return min(max(1, int(max_delay)), delay)


def delay_steps_from_roundtrip(roundtrip_ms: float, hz: float, max_delay: int) -> int:
    if roundtrip_ms <= 0 or hz <= 0:
        return 1
    measured = int(math.ceil((float(roundtrip_ms) / 1000.0) * float(hz)))
    return min(max(1, int(max_delay)), max(1, measured + 1))


def prefetch_timing(
    trigger_steps: int,
    hz: float,
    *,
    recent_motion_s: float | None,
    roundtrip_ms: float,
    max_delay: int,
    latest_trigger_s: float | None = None,
) -> tuple[float, int]:
    """Schedule observation near playback and pin through the expected handoff.

    The timer starts before the motion RPC's setup work, so a timer at
    ``trigger_steps / hz`` captures several model steps too early. Use recent
    successful motion duration to move it later, while retaining at least the
    observed inference time plus 80 ms before the expected end. A 200 ms cap
    keeps the timer inside short or unexpectedly fast chunks.
    """
    base = max(0.0, float(trigger_steps) / float(hz))
    measured_delay = delay_steps_from_roundtrip(roundtrip_ms, hz, max_delay)
    if recent_motion_s is None or not math.isfinite(recent_motion_s):
        return base, measured_delay
    lead_s = max(0.18, max(0.0, roundtrip_ms) / 1000.0 + 0.08)
    trigger_s = min(base + 0.2, max(base, recent_motion_s - lead_s))
    if latest_trigger_s is not None:
        trigger_s = min(trigger_s, max(base, float(latest_trigger_s)))
    # Capture takes a few milliseconds after the timer. Leave two model rows
    # for motion-duration variance and RPC setup at the next chunk start.
    expected_age_s = max(0.0, recent_motion_s - trigger_s - 0.015)
    pin_steps = max(measured_delay, int(math.ceil(expected_age_s * hz)) + 2)
    return trigger_s, min(max(1, int(max_delay)), pin_steps)


def boundary_position_jump_m(previous: list | None, following: list) -> float | None:
    """Maximum left/right XYZ target jump at a chunk handoff, for diagnostics."""
    if previous is None or len(previous) < 10 or len(following) < 10:
        return None
    return max(
        math.dist(previous[:3], following[:3]),
        math.dist(previous[7:10], following[7:10]),
    )


def execution_window(action_count: int, trigger_steps: int, delay_steps: int) -> int:
    """How many model steps to stream before handing off to the prefetched chunk.

    The handoff is ``trigger + delay`` steps into the chunk, which is when the
    overlapping request is expected to have returned. Playing the rest of a
    32-step chunk would execute poses the next chunk has already replaced.
    """
    count = max(0, int(action_count))
    if count <= 0:
        return 0
    span = max(1, int(trigger_steps)) + max(1, int(delay_steps))
    return min(count, span)


def drop_elapsed_prefix(actions: list, skip_steps: int) -> list:
    """Drop the prefix whose time has already passed since the observation."""
    skip = max(0, int(skip_steps))
    if skip >= len(actions):
        return []
    if skip == 0:
        return list(actions)
    return list(actions[skip:])
