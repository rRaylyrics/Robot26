"""WALLX public_v2 action API. Absolute metres / XYZ RPY radians, arms only.

This is a separate wire contract from wallx-unified and harrix-msgpack.
The documented synchronous response contains 32 future rows, with no echo row.
RTC prefixes use the documented public schema; B7 wire fields are never sent.
"""
from __future__ import annotations

import base64
import math
from collections import deque
from collections.abc import Mapping
from functools import lru_cache
from numbers import Integral

TRANSPORT = "wallx-public-v2"
RTC_PROTOCOL = "wallx_public_v2"
ROW_DT_S = 0.0337
HORIZON = 32
SYNC_EXECUTION_HORIZON = 16
SERIAL_TRACK_SYNC_HORIZON = 6
CAMERA_WIDTH = 448
JPEG_QUALITY = 85
RTC_CONGESTED_JPEG_QUALITY = 75
RTC_FAST_RTT_MS = 115.0
CONTROL_CONTEXT_SLOTS = (
    "eff_delay_ms", "lpf_T_ms", "grip_delay_ms", "grip_gain", "grip_offset",
    "z_offset_mm", "rot_offset_deg",
)
PUBLIC_OPTION_KEYS = ("normalization", "use_history", "control_context", "return_body")
BODY_FIELDS = frozenset(("car_pose", "head_pose", "lift"))
ROBODOJO_ARX5 = "robotwin30_arx5"
GRIPPER_MAX = {ROBODOJO_ARX5: 1.0, "quanta_x1_pro": 1.526,
               "quanta_x1_pro/gripper-g": 1.526,
               "quanta_x1_pro/gripper-h": 5.5,
               "teletwin_desktop/gripper-g": 1.526,
               "teletwin_desktop/gripper-h": 5.5}


def synchronous_execution_rows(rows, binding):
    """Execute valid synchronous predictions within the negotiated device contract."""
    if (binding or {}).get('feedback_paced_track') and binding.get('model_embodiment') == ROBODOJO_ARX5:
        return rows
    if (binding or {}).get("serial_track"):
        return rows[:SERIAL_TRACK_SYNC_HORIZON]
    return rows


class PublicActionError(ValueError):
    pass


@lru_cache(maxsize=16)
def _jpeg_quantization(quality):
    """Identify frames already encoded by the platform at the requested quality."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="JPEG", quality=quality)
    buffer.seek(0)
    with Image.open(buffer) as image:
        return image.quantization


def prepare_views(views, *, quality=JPEG_QUALITY, rtc=False):
    """Use native JPEGs for synchronous inference and compact frames for RTC."""
    import io
    from contextlib import nullcontext
    from os import PathLike

    from PIL import Image

    from .vla import _view_bytes

    prepared, derivations = {}, {}
    for name, value in views.items():
        data = None
        try:
            if isinstance(value, Image.Image):
                opened = nullcontext(value)
            elif isinstance(value, (bytes, bytearray, memoryview, str, PathLike)):
                data = _view_bytes(name, value, quality)
                opened = Image.open(io.BytesIO(data))
            else:
                opened = Image.fromarray(value)
            with opened as image:
                original = image.size
                target = original
                if rtc and image.width != CAMERA_WIDTH:
                    target = (CAMERA_WIDTH, max(1, round(image.height * CAMERA_WIDTH / image.width)))
                operation = "identity"
                quality_matches = (not rtc or quality == JPEG_QUALITY or
                                   getattr(image, "quantization", None) == _jpeg_quantization(quality))
                if data is None or image.format != "JPEG" or target != original or not quality_matches:
                    pixels = image.convert("RGB")
                    if target != original:
                        pixels = pixels.resize(target, Image.Resampling.BICUBIC)
                    output = io.BytesIO()
                    pixels.save(output, format="JPEG", quality=quality)
                    raw = output.getvalue()
                    operation = "resize_preserve_aspect" if target != original else "reencode"
                else:
                    raw = data
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise PublicActionError(f"{name}: invalid camera image") from exc
        prepared[name] = raw
        derivations[name] = {
            "source_size": list(original), "model_size": list(target),
            "operation": operation, "width": target[0],
            **({"jpeg_quality": quality} if operation != "identity" else {}),
        }
    return prepared, derivations


def rtc_jpeg_quality(roundtrip_ms, *, sync_fallback=False):
    if sync_fallback or roundtrip_ms > RTC_FAST_RTT_MS:
        return RTC_CONGESTED_JPEG_QUALITY
    return JPEG_QUALITY


class AdaptiveJpegQuality:
    """Filter RTT jitter like the direct client before changing JPEG quality."""

    def __init__(self):
        self._samples = deque(maxlen=8)
        self._ewma_ms = None

    def observe(self, roundtrip_ms, *, sync_fallback=False):
        self._samples.append(roundtrip_ms)
        if self._ewma_ms is None:
            self._ewma_ms = roundtrip_ms
        else:
            weight = 0.45 if roundtrip_ms >= self._ewma_ms else 0.15
            self._ewma_ms += weight * (roundtrip_ms - self._ewma_ms)
        samples = sorted(self._samples)
        recent = samples[-2] if len(samples) >= 3 else samples[-1]
        estimate_ms = max(recent, self._ewma_ms) + 15.0
        return rtc_jpeg_quality(estimate_ms, sync_fallback=sync_fallback)


def request_options(options):
    fields = {name: options[name] for name in PUBLIC_OPTION_KEYS if name in options}
    if "normalization" in fields:
        normalization = fields["normalization"]
        if normalization not in ("provided", "catalog"):
            raise PublicActionError("normalization must be provided")
        fields["normalization"] = "provided"
    if "use_history" in fields and type(fields["use_history"]) is not bool:
        raise PublicActionError("use_history must be a boolean")
    if "return_body" in fields:
        body = fields["return_body"]
        if (not isinstance(body, Mapping) or not set(body) <= BODY_FIELDS
                or any(value is not False for value in body.values())):
            raise PublicActionError("return_body may only disable car_pose, head_pose, or lift for dual-arm execution")
        fields["return_body"] = dict(body)
    if "control_context" in fields:
        context = fields["control_context"]
        if context == "masked":
            context = {side: dict.fromkeys(CONTROL_CONTEXT_SLOTS) for side in ("left", "right")}
        if not isinstance(context, Mapping) or set(context) != {"left", "right"}:
            raise PublicActionError("control_context requires left and right arms")
        for side, slots in context.items():
            if not isinstance(slots, Mapping) or set(slots) != set(CONTROL_CONTEXT_SLOTS):
                raise PublicActionError(f"control_context.{side} requires all seven named slots")
            for name, value in slots.items():
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                          or not math.isfinite(value) or not -1 <= value <= 1):
                    raise PublicActionError(f"control_context.{side}.{name} must be null or in [-1, 1]")
        fields["control_context"] = {side: dict(slots) for side, slots in context.items()}
    return fields


def needs_legacy_normalization(response):
    if not isinstance(response, Mapping):
        return False
    error = response.get("error")
    detail = response.get("error_info")
    if not isinstance(detail, Mapping):
        detail = error if isinstance(error, Mapping) else {}
    return ((error or response.get("status", "ok") != "ok")
            and detail.get("code") == "missing_field"
            and "normalization" in str((detail, error)).lower())


def embodiment_name(value):
    if value not in GRIPPER_MAX:
        raise PublicActionError(f"embodiment must be one of: {', '.join(GRIPPER_MAX)}")
    return value


def validate_metadata(metadata):
    if not isinstance(metadata, Mapping) or metadata.get("error"):
        raise PublicActionError("invalid public_v2 API handshake")
    if metadata.get("model") != "wall-x":
        raise PublicActionError("public_v2 handshake must identify model wall-x")
    if metadata.get("action_horizon", HORIZON) != HORIZON:
        raise PublicActionError("public_v2 handshake action_horizon must be 32")
    dt = metadata.get("row_dt_s", metadata.get("action_dt", ROW_DT_S))
    if isinstance(dt, bool) or not isinstance(dt, (int, float)) or not math.isclose(dt, ROW_DT_S):
        raise PublicActionError("public_v2 handshake row_dt_s must be 0.0337")


def vector(value, length, name):
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (tuple, list)) or len(value) != length:
        raise PublicActionError(f"{name} must have {length} values")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
           for x in value):
        raise PublicActionError(f"{name} must contain finite numbers")
    return [float(x) for x in value]


def gripper(value, embodiment, name):
    result = vector([value], 1, name)[0]
    if not 0 <= result <= GRIPPER_MAX[embodiment]:
        raise PublicActionError(f"{name} outside [0, {GRIPPER_MAX[embodiment]}]")
    return result


def encode_observation(observation, *, embodiment, state_spec, options=None):
    embodiment_name(embodiment)
    instruction = observation.get("instruction", "").strip()
    if not instruction:
        raise PublicActionError("instruction must not be empty")
    if state_spec.get("pose", "euler_xyz") != "euler_xyz":
        raise PublicActionError("public_v2 requires XYZ RPY state (metres/radians)")
    states = {}
    for side in ("left", "right"):
        row = vector(observation["state"].get(state_spec[f"{side}_key"]), 7, side)
        # Preserve measured feedback, including finite sensor overshoot at a
        # closed stop. Never clip observations to manufacture an in-range state.
        states[f"{side}_ee"] = dict(position=row[:3], rotation_rpy=row[3:6], gripper=row[6])
    images = {}
    for source, target in (("camera_front", "front"), ("camera_left", "left_wrist"),
                           ("camera_right", "right_wrist")):
        value = observation["views"].get(source)
        if isinstance(value, str) and value:
            encoded = value.removeprefix("data:image/jpeg;base64,")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise PublicActionError(f"invalid JPEG base64: {source}") from exc
        elif isinstance(value, (bytes, bytearray)) and value:
            raw = bytes(value)
        else:
            raise PublicActionError(f"missing JPEG image: {source}")
        if not raw.startswith(b"\xff\xd8\xff"):
            raise PublicActionError(f"{source} must be JPEG")
        images[target] = raw
    fields = request_options(options or {})
    if embodiment == ROBODOJO_ARX5:
        fields.pop("use_history", None)
        fields["dof_mask"] = {side: {"position": True, "rotation": True, "gripper": True}
                              for side in ("left_ee", "right_ee")}
    else:
        fields.setdefault("use_history", True)
    return dict(embodiment=embodiment, instruction=instruction,
                observation=dict(images=images, state=states), **fields)


def decode_response(response, *, embodiment, max_action_steps=256):
    embodiment_name(embodiment)
    if not isinstance(response, Mapping):
        raise PublicActionError("API response must be an object")
    if response.get("error"):
        error = response["error"]
        if isinstance(error, Mapping):
            raise PublicActionError(f"{error.get('code', 'api_error')}: {error.get('message', '')}")
        raise PublicActionError(str(error))
    if response.get("embodiment") != embodiment:
        raise PublicActionError("response embodiment mismatch")
    if embodiment == ROBODOJO_ARX5 and (response.get("output_source") != "follow" or response.get("valid_rows") != 32):
        raise PublicActionError("robotwin30_arx5 requires 32 follower targets")
    if not isinstance(response.get("actions"), Mapping):
        raise PublicActionError("response actions must be an object")
    ack = response.get("cb_rtc")
    valid_rows = response.get("valid_rows")
    if valid_rows is None and isinstance(ack, Mapping):
        valid_rows = ack.get("valid_rows")
    arms = []
    horizon = None
    for side in ("left_ee", "right_ee"):
        block = (response.get("actions") or {}).get(side)
        if not isinstance(block, Mapping):
            raise PublicActionError(f"missing actions.{side}")
        columns = []
        for key in ("position", "rotation_rpy", "gripper"):
            values = block.get(key)
            if hasattr(values, "tolist"):
                values = values.tolist()
            if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= HORIZON:
                raise PublicActionError(f"actions.{side}.{key} must contain 1..{HORIZON} rows")
            if horizon is None:
                horizon = len(values)
                if valid_rows is None:
                    valid_rows = horizon
                if (isinstance(valid_rows, bool) or not isinstance(valid_rows, Integral)
                        or not 1 <= valid_rows <= horizon):
                    raise PublicActionError("valid_rows must identify a nonempty future action segment")
                if valid_rows > max_action_steps:
                    raise PublicActionError("public_v2 action horizon exceeds max_action_steps")
            if len(values) != horizon:
                raise PublicActionError(f"actions.{side}.{key} disagrees with the wire horizon")
            columns.append(values)
        arms.append([vector(columns[0][i], 3, side+".position")
                     + vector(columns[1][i], 3, side+".rotation_rpy")
                     + [gripper(columns[2][i], embodiment, side+".gripper")]
                     for i in range(valid_rows)])
    return [left+right for left, right in zip(*arms)]


def rtc_contract(*, margin_ms=20, max_delay=4):
    return dict(protocol=RTC_PROTOCOL, execution_requires='dense_rtc_v1',
                action_dt_s=ROW_DT_S, max_inference_delay=max_delay, latency_margin_ms=margin_ms,
                trigger_steps=6)


def rtc_metadata(metadata, *, embodiment=None):
    """Adapter-owned facts from the supplied public v2 contract, not a fake B7 handshake."""
    validate_metadata(metadata)
    value = dict(metadata)
    if metadata.get('rtc') is False or embodiment == ROBODOJO_ARX5:
        value['rtc'] = False
        value['application_rtc']={**rtc_contract(), 'enabled':False}
        return value
    max_delay = trained_delay(metadata)
    value.update(action_dt=ROW_DT_S, rtc={'rtc_mode':'training_time','max_inference_delay':max_delay},
        application_rtc={**rtc_contract(max_delay=max_delay), 'contract_source':'WALL X public v2 documentation'})
    return value


def trained_delay(metadata):
    limit = metadata.get("trained_max_inference_delay")
    return min(4, int(limit)) if type(limit) is int and limit > 0 else 4


def attach_rtc(payload, *, use_rtc=False, previous=None, s_model=None, inference_delay=None,
               execute_horizon=None, num_flow_steps=None):
    report={'sent':False,'mode':None,'anchor':False,'s_model':None,'inference_delay':None}
    if not use_rtc:return report
    if payload['embodiment'] == ROBODOJO_ARX5:
        raise PublicActionError("robotwin30_arx5 supports synchronous follower predictions only")
    report.update(mode='training_time',anchor=previous is None)
    if previous is None:return report
    if hasattr(previous,'tolist'):previous=previous.tolist()
    if not isinstance(previous,(list,tuple)):raise PublicActionError('RTC previous prediction must be a matrix')
    index=0 if s_model is None else s_model
    delay=4 if inference_delay is None else inference_delay
    if isinstance(index,bool) or not isinstance(index,(int,float)) or int(index)!=index or index<0:
        raise PublicActionError('RTC s_model must be a nonnegative integer')
    if isinstance(delay,bool) or not isinstance(delay,(int,float)) or delay not in (1,2,3,4):
        raise PublicActionError('RTC inference_delay must be one of 1, 2, 3, 4')
    rows=[vector(row,14,'RTC prefix') for row in previous[int(index):]]
    delay = min(int(delay), len(rows) - 1)
    if delay < 1:
        report.update(anchor=True, s_model=int(index))
        return report
    # Public v2 discards row zero. It is a wire placeholder, not a measured
    # target: preserve the actual anchor internally and use the first valid
    # future command for its gripper when feedback has mechanical overshoot.
    report['application_anchor']=list(rows[0])
    def prefix_gripper(i,row,offset):
        value=row[offset+6]
        if i==0 and not 0<=value<=GRIPPER_MAX[payload['embodiment']]:value=rows[1][offset+6]
        return gripper(value,payload['embodiment'],'RTC gripper')
    payload.update(use_rtc=True, rtc_mode="training_time", inference_delay=delay,
                   execute_horizon=rtc_contract()["trigger_steps"] if execute_horizon is None else execute_horizon,
                   prev_action_chunk={
        side:{'position':[row[offset:offset+3] for row in rows],
              'rotation_rpy':[row[offset+3:offset+6] for row in rows],
              'gripper':[prefix_gripper(i,row,offset) for i,row in enumerate(rows)]}
        for side,offset in (('left_ee',0),('right_ee',7))})
    for name, value in (("execute_horizon", payload["execute_horizon"]), ("num_flow_steps", num_flow_steps)):
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (float, Integral))
                or not math.isfinite(value) or int(value) != value or value < 1):
            raise PublicActionError(f"{name} must be a positive integer")
        payload[name] = int(value)
    report.update(sent=True,anchor=False,s_model=int(index),inference_delay=delay)
    return report


def prediction_grid(payload, actions, *, application_anchor=None):
    """Build the command grid from the actual committed prefix, preserving raw model output separately."""
    previous=payload.get('prev_action_chunk')
    if previous:
        anchor=[];expected=[]
        for side in ('left_ee','right_ee'):
            b=previous[side];anchor+=b['position'][0]+b['rotation_rpy'][0]+[b['gripper'][0]]
        if application_anchor is not None:anchor=list(application_anchor)
        delay=payload['inference_delay']
        if len(actions) <= delay:
            raise PublicActionError("rtc_insufficient_future_rows: response has no actions after the committed prefix")
        for i in range(delay):
            row=[]
            for side in ('left_ee','right_ee'):
                b=previous[side];row+=b['position'][i+1]+b['rotation_rpy'][i+1]+[b['gripper'][i+1]]
            expected.append(row)
        prefix_error = 0.0
        for actual,wanted in zip(actions,expected):
            for i,(a,b) in enumerate(zip(actual,wanted)):
                delta=(a-b+math.pi)%(2*math.pi)-math.pi if i%7 in (3,4,5) else a-b
                prefix_error = max(prefix_error, abs(delta))
        # Public RTC is model conditioning, not the B7 hard-pin acknowledgment.
        # RAP keeps the already committed rows; never replace them with a new prediction.
        actions = [*expected, *actions[delay:]]
    else:
        anchor=[];delay=0;prefix_error=0.0
        for side in ('left_ee','right_ee'):
            b=payload['observation']['state'][side];anchor+=b['position']+b['rotation_rpy']+[b['gripper']]
    return [anchor,*actions],{'checked':True,'ok':True,'protocol':RTC_PROTOCOL,
        'source_phase_ns':0,'effective_delay':delay,'prefix_rows':delay+1 if previous else 0,
        'anchor_source':'accepted_prefix' if previous else 'application_observation',
        'server_echo_row':False, 'prefix_source':'application_committed_plan' if previous else 'none',
        'model_prefix_max_difference':prefix_error}


def rtc_adaptation(roundtrip_ms, *, margin_ms=20):
    """Use total model request latency, not ping; never enlarge the trained four-row window."""
    from .rtc_budget import evaluate
    return evaluate(roundtrip_ms, rtc_contract(margin_ms=margin_ms))
