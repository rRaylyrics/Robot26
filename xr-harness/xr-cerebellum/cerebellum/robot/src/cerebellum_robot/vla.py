"""Wall-X VLA observation encoding and WebSocket inference helpers.

Observation/Response shapes are driven by a VLA profile (see
``cerebellum_robot.vla_profile``): which state vectors, which camera views,
first-frame policy, and response layout. ``profile=None`` resolves to the
Wall-X dual-arm default — byte-identical to the historical hardcoded shape.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import math
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlparse
import atexit
import threading

from .vla_profile import (
    FIRST_FRAME_SOURCE,
    VLAProfileError,
    resolve_profile,
)


REQUIRED_VIEWS = ("camera_front", "camera_left", "camera_right")
VIEW_ALIASES = {
    "front": "camera_front",
    "left": "camera_left",
    "right": "camera_right",
}


class VLAProtocolError(RuntimeError):
    """The VLA request, response, or action chunk is invalid."""

    def __init__(self, message: str, *, result: dict | None = None):
        super().__init__(message)
        self.result = result or {}


class VLAServiceError(VLAProtocolError):
    """An identified model service rejected a request, not an unknown wire."""
    def __init__(self,message,*,status=None,code=None):
        super().__init__(message)
        self.service_status=status
        self.service_code=code


class VLARequestPreempted(RuntimeError):
    """The in-flight VLA inference was abandoned on a platform preempt signal
    (stop sentinel / takeover request / human hold / instruction hot-swap).

    不是推理失败：调用方（robot_rpc.infer_and_execute）把它折算成与「执行期
    抢占」同形的 preempted 结果，运动环于是能即刻响应 /terminate——否则停止
    哨兵要等这一拍的阻塞推理（最长 timeout_s=120s）自行超时后才被看见。"""

    def __init__(self, reason: str):
        super().__init__(f"VLA request preempted: {reason}")
        self.preempt_reason = str(reason)


_FIRST_REPLY_ENV = "CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S"

#: 密钥**不进注册表**（注册表会被导出、随任务卡走、详情整份回显）：
#: 优先级 = 调用方显式 api_key > 环境变量 VLA_API_KEY。
_VLA_API_KEY_ENV = "VLA_API_KEY"


def _vla_auth_headers(api_key: str | None = None) -> dict[str, str]:
    key = str(api_key or os.environ.get(_VLA_API_KEY_ENV) or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}
_FIRST_REPLY_DEFAULT_S = 10.0


def _first_reply_wait_s(timeout_s: float) -> float:
    """首回包探测窗（秒）：新会话的第一帧推理若超过此值仍无回包，直接判本会话
    半死——断线重连、按剩余预算重发一次（远端会话卡住时重连即恢复，实测服务端
    对健康会话的推理仅 ~50ms；10s 已极其宽裕）。完整 timeout_s 仍是总上限。"""
    try:
        probe = float(os.environ.get(_FIRST_REPLY_ENV, ""))
    except ValueError:
        probe = _FIRST_REPLY_DEFAULT_S
    if not math.isfinite(probe) or probe <= 0:
        probe = _FIRST_REPLY_DEFAULT_S
    return max(1.0, min(float(timeout_s), probe))


async def _ws_recv(websocket, timeout_s: float, cancel_check=None):
    """websocket.recv with a deadline and optional platform-cancel polling.

    cancel_check() 返回非空 reason → 立即抛 VLARequestPreempted（socket 由调用方
    disconnect），让在飞推理不再等满整个 timeout_s。切片等待时用 wait_for 包
    recv——websockets 的 recv 可安全取消重入。"""
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    while True:
        if cancel_check is not None:
            reason = cancel_check()
            if reason:
                raise VLARequestPreempted(str(reason))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()  # 对齐 3.11+ asyncio.wait_for 的内置 TimeoutError
        # Cancellation is the safety/control path.  A 200 ms polling slice
        # made takeover and watcher verdicts visibly lag while a VLA response
        # was in flight.  Keep the normal receive deadline unchanged, but
        # observe human preemption at a 10 ms cadence.
        slice_s = remaining if cancel_check is None else min(remaining, 0.01)
        try:
            return await asyncio.wait_for(websocket.recv(), timeout=slice_s)
        except TimeoutError:
            if cancel_check is None:
                raise
            # 抢占轮询切片到期：回到循环复查哨兵/截止线。


def _finite_vector(name: str, values: Sequence[float], length: int) -> list[float]:
    try:
        result = [float(value) for value in values]
    except (TypeError, ValueError) as exc:
        raise VLAProtocolError(f"{name} must be a numeric vector") from exc
    if len(result) != length:
        raise VLAProtocolError(
            f"{name} has {len(result)} values; expected {length}"
        )
    if not all(math.isfinite(value) for value in result):
        raise VLAProtocolError(f"{name} contains non-finite values")
    return result


def _quaternion_to_euler_xyz(quaternion: Sequence[float]) -> list[float]:
    x, y, z, w = _finite_vector("end-pose quaternion", quaternion, 4)
    norm = math.sqrt(x * x + y * y + z * z + w * w)
    if norm < 1e-12:
        raise VLAProtocolError("end-pose quaternion has zero norm")
    x, y, z, w = (value / norm for value in (x, y, z, w))

    sin_roll_cos_pitch = 2.0 * (w * x + y * z)
    cos_roll_cos_pitch = 1.0 - 2.0 * (x * x + y * y)
    roll = math.atan2(sin_roll_cos_pitch, cos_roll_cos_pitch)

    sin_pitch = 2.0 * (w * y - z * x)
    pitch = math.asin(max(-1.0, min(1.0, sin_pitch)))

    sin_yaw_cos_pitch = 2.0 * (w * z + x * y)
    cos_yaw_cos_pitch = 1.0 - 2.0 * (y * y + z * z)
    yaw = math.atan2(sin_yaw_cos_pitch, cos_yaw_cos_pitch)
    return [roll, pitch, yaw]


def _normalize_state_profiled(
    state: Mapping[str, Any],
    state_spec: Mapping[str, Any],
    *, pose_reference: str = 'native', gripper_convention: str | None = None,
    gripper_calibration: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize state per profile: arm keys + pose format."""
    left_key = str(state_spec["left_key"])
    right_key = str(state_spec["right_key"])
    pose_format = str(state_spec.get("pose") or "euler_xyz")
    dims = 7 if pose_format == "euler_xyz" else 8

    if left_key in state or right_key in state:
        if pose_reference != 'native':
            raise VLAProtocolError('explicit pose reference requires same-capture robot policy state')
        if left_key not in state or right_key not in state:
            raise VLAProtocolError(
                f"state must contain both {left_key} and {right_key}"
            )
        normalized = {
            left_key: _finite_vector(f"state.{left_key}", state[left_key], dims),
            right_key: _finite_vector(
                f"state.{right_key}", state[right_key], dims
            ),
        }
        if state_spec.get("include_body"):
            normalized.update(_normalize_body_state(state))
        return normalized

    if "left" not in state or "right" not in state:
        raise VLAProtocolError(
            "state must be a VLA state or robot RPC state result"
        )

    def arm_state(name: str) -> list[float]:
        arm = state[name]
        if not isinstance(arm, Mapping):
            raise VLAProtocolError(f"state.{name} must be a mapping")
        if pose_reference == 'init_ee_pose':
            if arm.get('policy_pose_reference') != pose_reference:
                raise VLAProtocolError(f'state.{name} lacks declared {pose_reference} policy state')
            row = _finite_vector(f'state.{name}.policy_state', arm.get('policy_state'), 7)
            if gripper_convention == 'native':
                native = _finite_vector(f'state.{name}.gripper_native', [arm.get('gripper_native')], 1)[0]
                if gripper_calibration is None:
                    raise VLAProtocolError('native model gripper requires explicit checkpoint calibration')
                from .model_gripper import native_to_normalized
                index = 0 if name == 'left' else 1
                native = native_to_normalized(native, gripper_calibration['arms'][index])
                if arm.get('gripper_unit') != 'normalized_0_1':
                    raise VLAProtocolError(f'state.{name} must declare normalized_0_1 feedback')
                measured = _finite_vector(f'state.{name}.gripper', [arm.get('gripper')], 1)[0]
                # Feedback is a measured joint fraction, not a command. Physics
                # can overshoot an endpoint; preserve the finite measurement
                # through the declared linear map instead of clipping/rejecting it.
                from .model_gripper import normalized_to_native
                row[6] = normalized_to_native(measured, gripper_calibration['arms'][index])
            elif gripper_convention != 'normalized_01':
                raise VLAProtocolError('init_ee_pose requires an explicit gripper_convention')
            if pose_format == 'quat_xyzw':
                from .rap_control import quaternion
                return row[:3]+quaternion(row[3:6])+[row[6]]
            return row
        pose = _finite_vector(f"state.{name}.end_pose", arm["end_pose"], 7)
        gripper = _finite_vector(
            f"state.{name}.gripper", [arm["gripper"]], 1
        )[0]
        if pose_format == "quat_xyzw":
            return pose + [gripper]
        euler = _quaternion_to_euler_xyz(pose[3:])
        return pose[:3] + euler + [gripper]

    normalized = {
        left_key: arm_state("left"),
        right_key: arm_state("right"),
    }
    if state_spec.get("include_body"):
        normalized.update(_normalize_body_state(state))
    return normalized


def _normalize_body_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """Encode measured body inputs within the collector's freshness deadline.

    RPC observations carry a ``body`` section, including acquisition errors
    and timestamp provenance. Direct model-format inputs carry the three
    vectors beside the arm keys. Neither form gets synthetic default values.
    """
    import numpy as np

    nested = "body" in state or "left" in state or "right" in state
    source = state.get("body") if nested else state
    name = "state.body" if nested else "state"
    if not isinstance(source, Mapping):
        raise VLAProtocolError(f"{name} is required when profile.state.include_body is true")
    if source.get("error"):
        raise VLAProtocolError(f"{name} is unavailable: {source['error']}")
    if nested:
        expires = source.get("expires_at_unix_ms", 0)
        if type(expires) is not int or expires < 0:
            raise VLAProtocolError(
                f"{name}.expires_at_unix_ms must be a positive integer or 0 (unspecified)")
        if expires and time.time() * 1000 >= expires:
            raise VLAProtocolError(
                f"body observation expired at {expires} ms; capture a fresh state/observation")
    normalized = {}
    for key, width in (("head_pos", 2), ("lift", 1), ("velocity_decomposed", 3)):
        if key not in source:
            raise VLAProtocolError(f"{name}.{key} is required when profile.state.include_body is true")
        try:
            with np.errstate(over="ignore", invalid="ignore"):
                vector = np.asarray(source[key], dtype=np.float32)
        except (TypeError, ValueError, OverflowError) as exc:
            raise VLAProtocolError(f"{name}.{key} must be a numeric [{width}] vector") from exc
        if vector.shape != (width,):
            raise VLAProtocolError(f"{name}.{key} has shape {vector.shape}; expected ({width},)")
        if not bool(np.isfinite(vector).all()):
            raise VLAProtocolError(f"{name}.{key} contains non-finite float32 values")
        normalized[key] = vector.copy()
    return normalized


def normalize_vla_state(state: Mapping[str, Any]) -> dict[str, list[float]]:
    """Normalize either a VLA state or robot RPC state result."""
    return _normalize_state_profiled(
        state, {"left_key": "follow1_pos", "right_key": "follow2_pos",
                "pose": "euler_xyz"}
    )


VIEW_ENCODINGS = ("base64_jpeg", "jpeg_bytes", "base64_png", "png_bytes")
_VIEW_ENCODING_ALIASES = {
    "base64": "base64_jpeg",
    "jpeg": "base64_jpeg",
    "jpg": "base64_jpeg",
    "base64_jpeg": "base64_jpeg",
    "jpeg_bytes": "jpeg_bytes",
    "base64_png": "base64_png",
    "png": "base64_png",
    "png_bytes": "png_bytes",
}


def normalize_view_encoding(value: Any) -> str:
    """Map backend/UI aliases to the four wire encodings we can emit."""
    text = str(value or "base64_jpeg").strip().lower()
    encoding = _VIEW_ENCODING_ALIASES.get(text)
    if encoding is None:
        raise VLAProtocolError(
            f"unsupported VLA view encoding: {value!r}; "
            f"expected one of {', '.join(VIEW_ENCODINGS)}"
        )
    return encoding


def _encode_pil_image(image: Any, quality: int, image_format: str = "JPEG") -> bytes:
    try:
        import io

        from PIL import Image
    except ImportError as exc:
        raise VLAProtocolError(
            "Pillow is required for PIL/numpy image inputs; "
            "install the MCP VLA dependencies"
        ) from exc

    if not isinstance(image, Image.Image):
        try:
            image = Image.fromarray(image)
        except Exception as exc:
            raise VLAProtocolError(
                f"unsupported image value type: {type(image).__name__}"
            ) from exc
    buffer = io.BytesIO()
    if str(image_format).upper() == "PNG":
        image.convert("RGB").save(buffer, format="PNG")
    else:
        image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def _transcode_view_bytes(data: bytes, encoding: str, quality: int) -> bytes:
    """Normalize an image file to the wire format the backend asked for."""
    encoding = normalize_view_encoding(encoding)
    is_jpeg = data.startswith(b"\xff\xd8")
    is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
    if encoding in ("base64_jpeg", "jpeg_bytes") and is_jpeg:
        return data
    if encoding in ("base64_png", "png_bytes") and is_png:
        return data
    try:
        import io

        from PIL import Image
    except ImportError:
        return data
    try:
        with Image.open(io.BytesIO(data)) as image:
            buffer = io.BytesIO()
            if encoding in ("base64_png", "png_bytes"):
                image.convert("RGB").save(buffer, format="PNG")
            else:
                image.convert("RGB").save(buffer, format="JPEG", quality=quality)
            return buffer.getvalue()
    except Exception:
        # Leave the original bytes in place: the server's own error stays
        # actionable instead of being hidden behind a client-side decode error.
        return data


def _view_bytes(name: str, value: Any, quality: int) -> bytes:
    if isinstance(value, os.PathLike):
        path = Path(value)
        if not path.is_file():
            raise VLAProtocolError(f"{name} image does not exist: {path}")
        return path.read_bytes()
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if not data:
            raise VLAProtocolError(f"{name} image is empty")
        return data
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("data:"):
            marker = text.find(",")
            if marker < 0 or ";base64" not in text[:marker]:
                raise VLAProtocolError(f"{name} has an invalid data URL")
            text = text[marker + 1 :]
        elif len(text) < 1024:
            try:
                path = Path(text)
                if path.is_file():
                    return path.read_bytes()
            except OSError:
                pass
        try:
            data = base64.b64decode(text, validate=True)
        except Exception as exc:
            raise VLAProtocolError(
                f"{name} must be base64 JPEG, bytes, a path, PIL image, "
                "or an HWC numpy array"
            ) from exc
        if not data:
            raise VLAProtocolError(f"{name} image is empty")
        return data
    return _encode_pil_image(value, quality)


_PREENCODED_VIEW_LOCK = threading.Lock()
_PREENCODED_VIEW_CACHE: OrderedDict[str, Any] = OrderedDict()
_RAW_BYTES_BY_B64: OrderedDict[str, bytes] = OrderedDict()
_PREENCODE_POOL = ThreadPoolExecutor(
    max_workers=3, thread_name_prefix="vla-preencode"
)
_PREENCODE_TARGETS = {
    "camera_front": (256, 128),
    "camera_left": (256, 192),
    "camera_right": (256, 192),
}


def _resize_jpeg_for_vla(
    cam_key: str, raw: bytes, quality: int
) -> tuple[bytes, str, str]:
    import io
    from PIL import Image

    target = _PREENCODE_TARGETS.get(cam_key)
    data = raw
    if target is not None and raw.startswith(b"\xff\xd8"):
        with Image.open(io.BytesIO(raw)) as im:
            if im.width > target[0] or im.height > target[1]:
                im.draft("RGB", target)
                resized = im.convert("RGB").resize(target, Image.BICUBIC)
                buf = io.BytesIO()
                resized.save(buf, format="JPEG", quality=int(quality))
                data = buf.getvalue()
    b64_str = base64.b64encode(data).decode("ascii")
    sha256_hex = hashlib.sha256(data).hexdigest()
    with _PREENCODED_VIEW_LOCK:
        _RAW_BYTES_BY_B64[b64_str] = data
        while len(_RAW_BYTES_BY_B64) > 72:
            _RAW_BYTES_BY_B64.popitem(last=False)
    return data, b64_str, sha256_hex


def preencode_observation_views(
    rgb_paths: Mapping[str, str],
    raw_rgb: Mapping[str, Any],
    *,
    quality: int = 75,
) -> None:
    if os.environ.get("CEREBELLUM_VLA_PRE_RESIZE", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return
    q = int(os.environ.get("CEREBELLUM_VLA_PRE_RESIZE_QUALITY", str(quality)))
    tasks = []
    for name, path_str in rgb_paths.items():
        raw = bytes(raw_rgb.get(name) or b"")
        if not raw.startswith(b"\xff\xd8"):
            continue
        cam_key = VIEW_ALIASES.get(str(name), str(name))
        tasks.append((str(path_str), cam_key, raw))
    if not tasks:
        return
    with _PREENCODED_VIEW_LOCK:
        for path_str, cam_key, raw in tasks:
            _PREENCODED_VIEW_CACHE[path_str] = _PREENCODE_POOL.submit(
                _resize_jpeg_for_vla, cam_key, raw, q
            )
        while len(_PREENCODED_VIEW_CACHE) > 36:
            _PREENCODED_VIEW_CACHE.popitem(last=False)


def normalize_views(
    views: Mapping[str, Any],
    *,
    image_quality: int = 90,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    if not isinstance(views, Mapping):
        raise VLAProtocolError("views must be a mapping")
    if not 1 <= int(image_quality) <= 100:
        raise VLAProtocolError("image_quality must be in [1, 100]")

    aliased: dict[str, Any] = {}
    for key, value in views.items():
        normalized_key = VIEW_ALIASES.get(str(key), str(key))
        aliased[normalized_key] = value
    missing = [key for key in REQUIRED_VIEWS if aliased.get(key) is None]
    if missing:
        raise VLAProtocolError(
            f"views are missing required cameras: {', '.join(missing)}"
        )

    encoded, info = _normalize_views_profiled(
        aliased,
        ({"key": name, "source": name} for name in REQUIRED_VIEWS),
        image_quality=image_quality,
    )
    # Legacy shape: no "source" annotation in the per-view info records.
    for entry in info.values():
        entry.pop("source", None)
    return encoded, info


def _normalize_views_profiled(
    aliased_views: Mapping[str, Any],
    view_specs: Sequence[Mapping[str, str]],
    *,
    image_quality: int,
    view_encoding: str = "base64_jpeg",
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Encode exactly the views a profile declares, under the model's keys.

    ``aliased_views`` keys are platform-side source names (VIEW_ALIASES already
    applied); each spec maps source -> the key the remote model expects.
    """
    specs = list(view_specs)
    missing = [spec["source"] for spec in specs if aliased_views.get(spec["source"]) is None]
    if missing:
        raise VLAProtocolError(
            f"views are missing required cameras: {', '.join(missing)}"
        )

    encoding = normalize_view_encoding(view_encoding)
    encoded: dict[str, Any] = {}
    info: dict[str, dict[str, Any]] = {}
    for spec in specs:
        key = spec["key"]
        raw_val = aliased_views[spec["source"]]
        cached = None
        if encoding == "base64_jpeg" and isinstance(raw_val, (str, os.PathLike)):
            lookup_key = str(raw_val).strip()
            with _PREENCODED_VIEW_LOCK:
                entry = _PREENCODED_VIEW_CACHE.get(lookup_key)
            if entry is not None:
                if hasattr(entry, "result"):
                    try:
                        cached = entry.result(timeout=1.0)
                        with _PREENCODED_VIEW_LOCK:
                            _PREENCODED_VIEW_CACHE[lookup_key] = cached
                    except Exception:
                        cached = None
                else:
                    cached = entry
        if cached is not None:
            data, b64_str, sha256_hex = cached
        else:
            # Shared RGB enters the model adapter directly. Preserve the existing
            # platform pre-resize policy, encoding only at the model wire boundary.
            quality = int(image_quality)
            if (type(raw_val).__module__.startswith("numpy") and encoding == "base64_jpeg"
                    and os.environ.get("CEREBELLUM_VLA_PRE_RESIZE", "1").strip().lower()
                    not in {"0", "false", "no", "off"}):
                from PIL import Image
                target = _PREENCODE_TARGETS.get(spec["source"])
                if target and (raw_val.shape[1] > target[0] or raw_val.shape[0] > target[1]):
                    raw_val = Image.fromarray(raw_val).resize(target, Image.BICUBIC)
                    quality = int(os.environ.get("CEREBELLUM_VLA_PRE_RESIZE_QUALITY", "75"))
            data = _view_bytes(key, raw_val, quality)
            data = _transcode_view_bytes(data, encoding, quality)
            b64_str = base64.b64encode(data).decode("ascii")
            sha256_hex = hashlib.sha256(data).hexdigest()
            if data.startswith(b"\xff\xd8"):
                with _PREENCODED_VIEW_LOCK:
                    _RAW_BYTES_BY_B64[b64_str] = data
                    while len(_RAW_BYTES_BY_B64) > 72:
                        _RAW_BYTES_BY_B64.popitem(last=False)
        encoded[key] = data if encoding.endswith("_bytes") else b64_str
        info[key] = {
            "source": spec["source"],
            "encoded_bytes": len(data),
            "sha256": sha256_hex,
        }
    return encoded, info


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if type(value).__module__.startswith("numpy"):
        tolist = getattr(value, "tolist", None)
        if callable(tolist):
            return tolist()
        item = getattr(value, "item", None)
        if callable(item):
            return item()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, bytes):
        return {
            "type": "bytes",
            "length": len(value),
            "sha256": hashlib.sha256(value).hexdigest(),
        }
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return _jsonable(tolist())
    item = getattr(value, "item", None)
    if callable(item):
        return _jsonable(item())
    return repr(value)


# OpenPI X2Real uses the same WebSocket/msgpack_numpy envelope as the Harrix
# service, but a different payload: HWC uint8 images, one flat 20-D state and
# one flat [T,20] action array.  ManaEnv's CerebellumMotion boundary remains
# the existing 14-D absolute EE contract.  The adapter below mirrors
# policy_space/openpi_x2robot: [xyz, Euler XYZ, gripper] * 2 <->
# [xyz, rotation-6D, gripper] * 2, and anchors the model wire pose to the first
# state observed by this per-run motion_loop process.
OPENPI_TRANSPORT = "openpi-msgpack"
OPENPI_JOINT14_TRANSPORT = "openpi-joint14"
#: 统一模型服务（wallx-unified，2026-10-29）：与旧 harrix 直连并存的第二种传输。
#: 契约见 ``cerebellum_robot.vla_unified`` 模块头；旧 transport 一行不动。
from . import action_public

from .vla_unified import (UNIFIED_TRANSPORT, UnifiedProtocolError,  # noqa: E402
                          decode_response as unified_decode_response,
                          encode_observation as unified_encode_observation,
                          to_action_chunk as unified_to_action_chunk)
_OPENPI_MODEL_DIM = 20
_OPENPI_WIRE_DIM = 14
_OPENPI_RAW_GRIPPER_OPEN = 1.89
_PLATFORM_GRIPPER_OPEN = 4.0
_OPENPI_HOME_LOCK = threading.Lock()
_OPENPI_HOME_BY_URI: dict[str, Any] = {}


def _openpi_pack_array(value: Any) -> Any:
    """Match openpi_client.msgpack_numpy's on-wire NumPy representation."""
    import numpy as np

    if isinstance(value, (np.ndarray, np.generic)) \
            and value.dtype.kind in ("V", "O", "c"):
        raise VLAProtocolError(f"OpenPI cannot encode dtype {value.dtype}")
    if isinstance(value, np.ndarray):
        return {
            b"__ndarray__": True,
            b"data": value.tobytes(),
            b"dtype": value.dtype.str,
            b"shape": value.shape,
        }
    if isinstance(value, np.generic):
        return {
            b"__npgeneric__": True,
            b"data": value.item(),
            b"dtype": value.dtype.str,
        }
    raise TypeError(f"cannot msgpack {type(value).__name__}")


def _openpi_unpack_array(value: dict) -> Any:
    import numpy as np

    if b"__ndarray__" in value:
        return np.ndarray(
            buffer=value[b"data"],
            dtype=np.dtype(value[b"dtype"]),
            shape=value[b"shape"],
        )
    if b"__npgeneric__" in value:
        return np.dtype(value[b"dtype"]).type(value[b"data"])
    return value


def openpi_packb(value: Any) -> bytes:
    """Encode exactly like openpi_client.msgpack_numpy.Packer().pack()."""
    import msgpack

    return msgpack.Packer(default=_openpi_pack_array).pack(value)


def openpi_unpackb(payload: bytes) -> Any:
    """Decode exactly like openpi_client.msgpack_numpy.unpackb()."""
    import msgpack

    return msgpack.unpackb(payload, object_hook=_openpi_unpack_array)


def _pack_transport(value: Any, transport_name: str) -> bytes:
    if transport_name in {OPENPI_TRANSPORT, OPENPI_JOINT14_TRANSPORT}:
        return openpi_packb(value)
    import msgpack
    import msgpack_numpy

    return msgpack.packb(
        value, default=msgpack_numpy.encode, use_bin_type=True
    )


def _unpack_transport(payload: bytes, transport_name: str) -> Any:
    if transport_name in {OPENPI_TRANSPORT, OPENPI_JOINT14_TRANSPORT}:
        return openpi_unpackb(payload)
    import msgpack
    import msgpack_numpy

    return msgpack.unpackb(
        payload, raw=False, object_hook=msgpack_numpy.decode
    )


def _euler_xyz_to_matrix(euler_xyz: Any):
    import numpy as np

    euler = np.asarray(euler_xyz, dtype=np.float64)
    if euler.ndim < 1 or euler.shape[-1] != 3:
        raise VLAProtocolError(
            f"Euler rotation must have shape (..., 3), got {euler.shape}"
        )
    x, y, z = (euler[..., index] for index in range(3))
    cx, cy, cz = np.cos(x), np.cos(y), np.cos(z)
    sx, sy, sz = np.sin(x), np.sin(y), np.sin(z)
    matrix = np.empty((*euler.shape[:-1], 3, 3), dtype=np.float64)
    matrix[..., 0, 0] = cz * cy
    matrix[..., 0, 1] = cz * sy * sx - sz * cx
    matrix[..., 0, 2] = cz * sy * cx + sz * sx
    matrix[..., 1, 0] = sz * cy
    matrix[..., 1, 1] = sz * sy * sx + cz * cx
    matrix[..., 1, 2] = sz * sy * cx - cz * sx
    matrix[..., 2, 0] = -sy
    matrix[..., 2, 1] = cy * sx
    matrix[..., 2, 2] = cy * cx
    return matrix


def _matrix_to_euler_xyz(matrix: Any):
    import numpy as np

    rotation = np.asarray(matrix, dtype=np.float64)
    if rotation.ndim < 2 or rotation.shape[-2:] != (3, 3):
        raise VLAProtocolError(
            f"rotation matrix must have shape (..., 3, 3), got {rotation.shape}"
        )
    flat = rotation.reshape(-1, 3, 3)
    output = np.empty((len(flat), 3), dtype=np.float64)
    for index, item in enumerate(flat):
        pitch = math.asin(max(-1.0, min(1.0, -float(item[2, 0]))))
        if abs(math.cos(pitch)) > 1e-7:
            roll = math.atan2(float(item[2, 1]), float(item[2, 2]))
            yaw = math.atan2(float(item[1, 0]), float(item[0, 0]))
        else:
            roll = math.atan2(-float(item[1, 2]), float(item[1, 1]))
            yaw = 0.0
        output[index] = (roll, pitch, yaw)
    return output.reshape(*rotation.shape[:-2], 3)


def _euler_xyz_to_rot6d(euler_xyz: Any):
    import numpy as np

    matrices = _euler_xyz_to_matrix(euler_xyz)
    return np.swapaxes(matrices[..., :, :2], -2, -1).reshape(
        *matrices.shape[:-2], 6
    ).astype(np.float32, copy=False)


def _rot6d_to_euler_xyz(rot6d: Any):
    import numpy as np

    rotation = np.asarray(rot6d, dtype=np.float64)
    if rotation.ndim < 1 or rotation.shape[-1] != 6:
        raise VLAProtocolError(
            f"rotation-6D must have shape (..., 6), got {rotation.shape}"
        )
    leading = rotation.shape[:-1]
    flat = rotation.reshape(-1, 6)
    col0, col1 = flat[:, :3], flat[:, 3:]
    matrices = np.stack((col0, col1, np.cross(col0, col1, axis=-1)), axis=-1)
    left, _singular_values, right_t = np.linalg.svd(matrices)
    normalized = left @ right_t
    reflection = np.linalg.det(normalized) < 0
    if np.any(reflection):
        left = left.copy()
        left[reflection, :, -1] *= -1
        normalized[reflection] = left[reflection] @ right_t[reflection]
    return _matrix_to_euler_xyz(normalized).reshape(*leading, 3).astype(
        np.float32, copy=False
    )


def _wire_to_openpi_pose(wire_pose: Any):
    import numpy as np

    wire = np.asarray(wire_pose, dtype=np.float32)
    if wire.ndim < 1 or wire.shape[-1] != _OPENPI_WIRE_DIM:
        raise VLAProtocolError(
            f"EE wire pose must have shape (..., 14), got {wire.shape}"
        )
    arms = []
    for start in (0, 7):
        arm = wire[..., start : start + 7]
        arms.append(
            np.concatenate(
                [arm[..., :3], _euler_xyz_to_rot6d(arm[..., 3:6]), arm[..., 6:7]],
                axis=-1,
            )
        )
    return np.ascontiguousarray(np.concatenate(arms, axis=-1), dtype=np.float32)


def _openpi_to_wire_pose(model_pose: Any):
    import numpy as np

    model = np.asarray(model_pose, dtype=np.float32)
    if model.ndim < 1 or model.shape[-1] != _OPENPI_MODEL_DIM:
        raise VLAProtocolError(
            f"OpenPI pose must have shape (..., 20), got {model.shape}"
        )
    arms = []
    for start in (0, 10):
        arm = model[..., start : start + 10]
        arms.append(
            np.concatenate(
                [arm[..., :3], _rot6d_to_euler_xyz(arm[..., 3:9]), arm[..., 9:10]],
                axis=-1,
            )
        )
    return np.ascontiguousarray(np.concatenate(arms, axis=-1), dtype=np.float32)


def _absolute_to_home_relative(wire_pose: Any, home_pose: Any):
    import numpy as np

    wire = np.asarray(wire_pose, dtype=np.float32)
    home = np.asarray(home_pose, dtype=np.float32).reshape(_OPENPI_WIRE_DIM)
    output = np.array(wire, dtype=np.float32, copy=True)
    for start in (0, 7):
        output[..., start : start + 3] -= home[start : start + 3]
        current = _euler_xyz_to_matrix(wire[..., start + 3 : start + 6])
        reference = _euler_xyz_to_matrix(home[start + 3 : start + 6])
        relative = current @ np.swapaxes(reference, -2, -1)
        output[..., start + 3 : start + 6] = _matrix_to_euler_xyz(relative)
        output[..., start + 6] *= (
            _OPENPI_RAW_GRIPPER_OPEN / _PLATFORM_GRIPPER_OPEN
        )
    return output


def _home_relative_to_absolute(wire_pose: Any, home_pose: Any):
    import numpy as np

    wire = np.asarray(wire_pose, dtype=np.float32)
    home = np.asarray(home_pose, dtype=np.float32).reshape(_OPENPI_WIRE_DIM)
    output = np.array(wire, dtype=np.float32, copy=True)
    for start in (0, 7):
        output[..., start : start + 3] += home[start : start + 3]
        relative = _euler_xyz_to_matrix(wire[..., start + 3 : start + 6])
        reference = _euler_xyz_to_matrix(home[start + 3 : start + 6])
        absolute = relative @ reference
        output[..., start + 3 : start + 6] = _matrix_to_euler_xyz(absolute)
        output[..., start + 6] *= (
            _PLATFORM_GRIPPER_OPEN / _OPENPI_RAW_GRIPPER_OPEN
        )
    return output


def openpi_encode_observation(
    observation: Mapping[str, Any], home_pose: Any | None = None
) -> tuple[dict[str, Any], Any]:
    """Convert the platform's Wall-X-shaped observation to OpenPI native."""
    import io

    import numpy as np

    try:
        from PIL import Image
    except ImportError as exc:
        raise VLAProtocolError("Pillow is required for OpenPI image decoding") from exc

    state = observation.get("state")
    views = observation.get("views")
    if not isinstance(state, Mapping) or not isinstance(views, Mapping):
        raise VLAProtocolError("OpenPI transport requires state and views mappings")
    absolute = np.asarray(
        _finite_vector("state.follow1_pos", state.get("follow1_pos", ()), 7)
        + _finite_vector("state.follow2_pos", state.get("follow2_pos", ()), 7),
        dtype=np.float32,
    )
    home = (
        absolute.copy()
        if home_pose is None
        else np.asarray(home_pose, dtype=np.float32).reshape(_OPENPI_WIRE_DIM).copy()
    )
    relative = _absolute_to_home_relative(absolute, home)

    camera_map = {
        "camera_front": "cam_high",
        "camera_left": "cam_left_wrist",
        "camera_right": "cam_right_wrist",
    }
    images: dict[str, Any] = {}
    for source, target in camera_map.items():
        if source not in views:
            raise VLAProtocolError(f"OpenPI transport is missing view {source}")
        encoded = _view_bytes(source, views[source], 90)
        try:
            with Image.open(io.BytesIO(encoded)) as image:
                images[target] = np.ascontiguousarray(
                    np.asarray(image.convert("RGB"), dtype=np.uint8)
                )
        except Exception as exc:
            raise VLAProtocolError(f"OpenPI view {source} is not a valid image") from exc

    prompt = str(observation.get("instruction") or observation.get("task") or "").strip()
    if not prompt:
        raise VLAProtocolError("OpenPI transport requires a non-empty prompt")
    return {
        "images": images,
        "state": _wire_to_openpi_pose(relative),
        "prompt": prompt,
    }, home


def openpi_decode_response(
    response: Mapping[str, Any], home_pose: Any
) -> dict[str, Any]:
    """Convert OpenPI's [T,20] result to the platform's absolute EE14 result."""
    import numpy as np

    if response.get("error"):
        raise VLAProtocolError(f"VLA service error: {response['error']}")
    actions = np.asarray(response.get("actions"), dtype=np.float32)
    if actions.ndim != 2 or actions.shape[0] <= 0 or actions.shape[1] != 20:
        raise VLAProtocolError(
            f"OpenPI response actions must have shape (T, 20), got {actions.shape}"
        )
    if not np.isfinite(actions).all():
        raise VLAProtocolError("OpenPI response actions contain NaN/Inf")
    relative = _openpi_to_wire_pose(actions)
    absolute = _home_relative_to_absolute(relative, home_pose)
    timing = response.get("policy_timing") or response.get("server_timing") or {}
    return {
        "pred": {
            "follow1_pos": absolute[:, :7],
            "follow2_pos": absolute[:, 7:],
        },
        "server_timing": timing,
        "openpi_action_shape": list(actions.shape),
    }


def openpi_joint14_encode_observation(
    state: Mapping[str, Any],
    views: Mapping[str, Any],
    prompt: str,
    *,
    image_quality: int = 90,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, list[float]]]:
    """Encode RoboDojo's native joint policy request.

    State/action order is ``left joint6, left gripper, right joint6, right
    gripper``.  Images use the XPolicyLab/OpenPI CHW uint8 contract.
    """
    import io

    import numpy as np
    try:
        from PIL import Image
    except ImportError as exc:
        raise VLAProtocolError("Pillow is required for OpenPI image decoding") from exc

    if not isinstance(state, Mapping) or not isinstance(views, Mapping):
        raise VLAProtocolError("OpenPI joint14 requires state and views mappings")
    arms: list[list[float]] = []
    normalized_state: dict[str, list[float]] = {}
    for side in ("left", "right"):
        arm = state.get(side)
        if not isinstance(arm, Mapping):
            raise VLAProtocolError(f"state.{side} must be a mapping")
        values = _finite_vector(
            f"state.{side}.joints_pos", arm.get("joints_pos", ()), 6
        ) + _finite_vector(f"state.{side}.gripper_native", [arm.get("gripper_native")], 1)
        arms.append(values)
        normalized_state[f"{side}_joint6_gripper"] = values

    camera_map = {
        "camera_front": "cam_high",
        "camera_left": "cam_left_wrist",
        "camera_right": "cam_right_wrist",
    }
    aliased = {
        VIEW_ALIASES.get(str(key), str(key)): value for key, value in views.items()
    }
    images: dict[str, Any] = {}
    view_info: dict[str, dict[str, Any]] = {}
    for source, target in camera_map.items():
        if source not in aliased:
            raise VLAProtocolError(f"OpenPI joint14 is missing view {source}")
        encoded = _view_bytes(source, aliased[source], image_quality)
        try:
            with Image.open(io.BytesIO(encoded)) as image:
                rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
                images[target] = np.ascontiguousarray(rgb.transpose(2, 0, 1))
        except Exception as exc:
            raise VLAProtocolError(f"OpenPI view {source} is not a valid image") from exc
        view_info[target] = {
            "source": source,
            "encoded_bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }
    prompt = str(prompt or "").strip()
    if not prompt:
        raise VLAProtocolError("OpenPI joint14 requires a non-empty prompt")
    return {
        "images": images,
        "state": np.asarray(arms[0] + arms[1], dtype=np.float32),
        "prompt": prompt,
    }, view_info, normalized_state


def openpi_joint14_decode_response(response: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a native [T,14] joint chunk and expose the common dual-7 body.

    Clamp finite gripper predictions to [0, 1], matching native RAP semantics.
    """
    import numpy as np

    if response.get("error"):
        raise VLAProtocolError(f"VLA service error: {response['error']}")
    actions = np.asarray(response.get("actions"), dtype=np.float32)
    if actions.ndim != 2 or actions.shape[0] <= 0 or actions.shape[1] != 14:
        raise VLAProtocolError(
            f"OpenPI joint14 actions must have shape (T, 14), got {actions.shape}"
        )
    if not np.isfinite(actions).all():
        raise VLAProtocolError("OpenPI joint14 actions contain NaN/Inf")
    grippers = actions[:, [6, 13]]
    actions = actions.copy()
    actions[:, [6, 13]] = np.clip(grippers, 0.0, 1.0)
    timing = response.get("policy_timing") or response.get("server_timing") or {}
    return {
        "pred": {
            "follow1_pos": actions[:, :7],
            "follow2_pos": actions[:, 7:],
        },
        "server_timing": timing,
        "openpi_action_shape": list(actions.shape),
    }


def _matrix7(name: str, value: Any) -> list[list[float]]:
    # A 2-D ndarray converts in one shot. Wall-X training_time replies instead
    # send a Python list whose rows are each a 1-D ndarray; those rows are not
    # Sequences, and wrapping the whole list as one vector makes float() reject
    # them. Flatten both layouts to lists before measuring the row length.
    tolist = getattr(value, "tolist", None)
    if callable(tolist) and not isinstance(value, (str, bytes)):
        value = tolist()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise VLAProtocolError(f"VLA response {name} must be a [T,7] array")
    rows = []
    for row in value:
        row_list = getattr(row, "tolist", None)
        if callable(row_list):
            row = row_list()
        rows.append(row)
    if rows and not isinstance(rows[0], Sequence):
        rows = [rows]
    return [
        _finite_vector(f"VLA response {name}[{index}]", row, 7)
        for index, row in enumerate(rows)
    ]


def _response_to_actions_profiled(
    response: Mapping[str, Any],
    response_spec: Mapping[str, Any],
    *,
    skip_first_step: bool = True,
    max_action_steps: int = 256,
) -> list[list[float]]:
    if not isinstance(response, Mapping):
        raise VLAProtocolError("VLA response must be a mapping")
    if response.get("error"):
        raise VLAProtocolError(f"VLA service error: {response['error']}")
    container = str(response_spec.get("container", "pred"))
    left_key = str(response_spec["left_key"])
    right_key = str(response_spec["right_key"])
    if container == "pred":
        body = response.get("pred", response)
    elif container == "":
        body = response
    else:
        if container not in response:
            raise VLAProtocolError(
                f"VLA response is missing the configured container: {container}"
            )
        body = response[container]
    if not isinstance(body, Mapping):
        raise VLAProtocolError("VLA response pred must be a mapping")
    if left_key not in body or right_key not in body:
        raise VLAProtocolError(
            f"VLA response must contain {left_key} and {right_key}"
        )
    left = _matrix7(left_key, body[left_key])
    right = _matrix7(right_key, body[right_key])
    if len(left) != len(right):
        raise VLAProtocolError(
            "VLA response arm chunks have different lengths: "
            f"left={len(left)}, right={len(right)}"
        )
    if not left:
        raise VLAProtocolError("VLA response action chunk is empty")
    if skip_first_step and len(left) > 1:
        left = left[1:]
        right = right[1:]
    if len(left) > int(max_action_steps):
        raise VLAProtocolError(
            f"VLA response has {len(left)} steps; maximum is {max_action_steps}"
        )
    return [left_step + right_step for left_step, right_step in zip(left, right)]


def response_to_actions(
    response: Mapping[str, Any],
    *,
    skip_first_step: bool = True,
    max_action_steps: int = 256,
) -> list[list[float]]:
    return _response_to_actions_profiled(
        response,
        resolve_profile(None)["response"],
        skip_first_step=skip_first_step,
        max_action_steps=max_action_steps,
    )


def build_observation(
    profile: Mapping[str, Any] | None,
    *,
    state: Mapping[str, Any],
    views: Mapping[str, Any],
    instruction: str,
    task: str = "",
    prompt_variant: str | None = None,
    image_quality: int = 90,
    view_encoding: str = "base64_jpeg",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build the wire observation per a resolved VLA profile.

    Returns (observation, view_info, normalized_state). For the default
    (Wall-X) profile this is exactly the historically hardcoded payload.
    """
    resolved = resolve_profile(profile)

    normalized_state = _normalize_state_profiled(state, resolved["state"],
        pose_reference=resolved['pose_reference'], gripper_convention=resolved['gripper_convention'],
        gripper_calibration=resolved['gripper_calibration'])

    if not isinstance(views, Mapping):
        raise VLAProtocolError("views must be a mapping")
    aliased: dict[str, Any] = {}
    for key, value in views.items():
        normalized_key = VIEW_ALIASES.get(str(key), str(key))
        aliased[normalized_key] = value

    first = resolved["task_first_frame"]
    view_specs: list[dict[str, str]] = [dict(spec) for spec in resolved["views"]]
    if first["enabled"]:
        # The runner injects the frozen launch frame under FIRST_FRAME_SOURCE;
        # the model receives it under the profile-declared key.
        view_specs.append({"key": first["key"], "source": FIRST_FRAME_SOURCE})
    if not 1 <= int(image_quality) <= 100:
        raise VLAProtocolError("image_quality must be in [1, 100]")
    encoding = normalize_view_encoding(view_encoding)
    encoded, view_info = _normalize_views_profiled(
        aliased, view_specs, image_quality=image_quality, view_encoding=encoding
    )

    ins_spec = resolved["instruction"]
    observation: dict[str, Any] = {
        "state": normalized_state,
        "views": encoded,
        ins_spec["key"]: instruction,
    }
    if encoding.endswith("_bytes"):
        observation["view_encoding"] = encoding
    if ins_spec["prompt_variant"] and prompt_variant:
        observation["prompt_variant"] = prompt_variant
    if task:
        observation[ins_spec["task_key"]] = task
    return observation, view_info, normalized_state


def parse_response(
    profile: Mapping[str, Any] | None,
    response: Mapping[str, Any],
    *,
    skip_first_step: bool = True,
    max_action_steps: int = 256,
) -> list[list[float]]:
    """Parse a remote response into 14D action steps per the profile."""
    resolved = resolve_profile(profile)
    return _response_to_actions_profiled(
        response,
        resolved["response"],
        skip_first_step=skip_first_step,
        max_action_steps=max_action_steps,
    )


async def _websocket_request_async(
    uri: str,
    observation: dict,
    timeout_s: float,
    cancel_check=None,
    transport_name: str = "harrix-msgpack",
    api_key: str | None = None,
    prepare_observation: Callable[[Any], dict[str, Any] | None] | None = None,
    timing: dict | None = None,
) -> tuple[dict, dict]:
    try:
        import msgpack
        import websockets
    except ImportError as exc:
        raise VLAProtocolError(
            "VLA dependencies are missing; install the MCP VLA dependencies"
        ) from exc

    # Keep the historical pre-pack path for every request that does not need a
    # post-handshake decision. Only the narrow re-anchoring case pays for a
    # payload built after the server metadata arrives.
    started = time.perf_counter()
    pre_packed = (
        None if prepare_observation is not None
        else _pack_transport(observation, transport_name)
    )
    headers = _vla_auth_headers(api_key)
    if timing is not None and pre_packed is not None:
        timing["pack_ms"] = (time.perf_counter() - started) * 1000
    opening = time.perf_counter()
    async with websockets.connect(
        uri,
        compression=None,
        max_size=None,
        ping_interval=None,
        open_timeout=timeout_s,
        close_timeout=min(5.0, timeout_s),
        **({"additional_headers": headers} if headers else {}),
    ) as websocket:
        opened = time.perf_counter()
        if timing is not None:
            timing["connect_ms"] = (opened - opening) * 1000
        raw_metadata = await _ws_recv(websocket, timeout_s, cancel_check)
        if isinstance(raw_metadata, str):
            raw_metadata = raw_metadata.encode("utf-8")
        metadata = msgpack.unpackb(raw_metadata, raw=False)
        ready = time.perf_counter()
        if timing is not None:
            timing["metadata_ms"] = (ready - opened) * 1000
        if prepare_observation is None:
            payload = pre_packed
        else:
            # The server speaks first: negotiate the request dialect on this
            # exact handshake before sending. No extra handshake or RPC.
            prepared = prepare_observation(metadata)
            prepared = observation if prepared is None else prepared
            payload = (prepared if transport_name == action_public.TRANSPORT else
                       _pack_transport(prepared, transport_name))
            if timing is not None:
                timing["pack_ms"] = (time.perf_counter() - ready) * 1000

        response = await _exchange_payload(
            websocket, payload, timeout_s, cancel_check, transport_name, timing)
    return metadata, response


async def _exchange_payload(websocket, payload, timeout_s, cancel_check, transport_name,
                            timing, public_session=None):
    if not isinstance(payload, Mapping):
        return await _exchange_ws(websocket, payload, timeout_s, cancel_check, transport_name, timing)

    # Public-v2 state belongs to both a socket and its current run. The
    # handshake can be prewarmed and a socket may survive consecutive runs.
    session = {} if public_session is None else public_session
    wire = dict(payload)
    signature = (wire.pop("_platform_history_scope", ""), wire["embodiment"])
    history = wire.get("use_history") is True
    if history and session.get("history") != signature:
        wire["reset_history"] = True
    if session.get("legacy_normalization"):
        wire.setdefault("normalization", "provided")

    deadline = time.monotonic() + timeout_s

    async def exchange():
        if cancel_check is not None:
            reason = cancel_check()
            if reason:
                raise VLARequestPreempted(str(reason))
        packing = time.perf_counter()
        encoded = _pack_transport(wire, transport_name)
        if timing is not None:
            timing["pack_ms"] = (time.perf_counter() - packing) * 1000
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("public_v2 request exceeded its reply deadline")
        return await _exchange_ws(websocket, encoded, remaining, cancel_check, transport_name, timing)

    response = await exchange()
    if "normalization" not in wire and action_public.needs_legacy_normalization(response):
        # This specific validation error occurs before inference or history
        # accumulation. Retry it once within the original request budget.
        wire["normalization"] = "provided"
        if timing is not None:
            timing["legacy_normalization_retry"] = True
        response = await exchange()
        if not action_public.needs_legacy_normalization(response):
            session["legacy_normalization"] = True
    if (isinstance(response, Mapping) and not response.get("error")
            and response.get("status", "ok") == "ok" and isinstance(response.get("actions"), Mapping)):
        if history:
            session["history"] = signature
        else:
            session.pop("history", None)
    return response


async def _exchange_ws(websocket, payload, timeout_s, cancel_check, transport_name, timing):
    import msgpack

    started = time.perf_counter()
    await websocket.send(payload)
    sent = time.perf_counter()
    if timing is not None:
        # send() measures client-side buffering/backpressure, not wire delivery.
        timing["request_bytes"] = len(payload)
        timing["send_ms"] = (sent - started) * 1000
    try:
        raw_response = await _ws_recv(websocket, timeout_s, cancel_check)
    finally:
        received = time.perf_counter()
        if timing is not None:
            timing["reply_wait_ms"] = (received - sent) * 1000
    if isinstance(raw_response, str):
        raise VLAProtocolError(
            f"VLA service returned a text error: {raw_response[:1000]}"
        )
    try:
        response = _unpack_transport(raw_response, transport_name)
    except msgpack.ExtraData as exc:
        response = exc.unpacked
    if timing is not None:
        timing["response_bytes"] = len(raw_response)
        timing["unpack_ms"] = (time.perf_counter() - received) * 1000
    return response


class _PersistentWebSocket:
    """One serialized, reconnecting WebSocket session per VLA URI."""

    def __init__(self, uri: str, api_key: str | None = None):
        self.uri = uri
        # 鉴权头在建链时带上；统一服务（maas-api）没有它直接 401。
        self._headers = _vla_auth_headers(api_key)
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._closed = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"vla-ws-{urlparse(uri).port or 'default'}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise VLAProtocolError("persistent VLA WebSocket loop did not start")

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._request_lock = asyncio.Lock()
        # 建链（connect + 消费 metadata 帧）必须串行。warmup() 不持 request_lock，
        # 首拍推理与 warmup 并发进 _ensure_connected 时若各自 connect，后完成的
        # 那条 TCP 会覆盖 self._websocket：先建的变成孤儿连接，而另一方
        # _ensure_connected 里的 metadata recv 会在覆盖后的 socket 上偷读帧——
        # 推理协程于是永远等不到 metadata、观测帧永不发出，客户端/服务端互等
        # 满 120s（线上「新 run 首帧挂死」事故根因）。
        self._connect_lock = asyncio.Lock()
        self._websocket = None
        self._metadata = None
        self._public_session = {}
        self._ready.set()
        self._loop.run_forever()
        pending = asyncio.all_tasks(self._loop)
        for task in pending:
            task.cancel()
        if pending:
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        self._loop.run_until_complete(self._disconnect())
        self._loop.close()

    async def _disconnect(self) -> None:
        websocket = self._websocket
        self._websocket = None
        self._metadata = None
        self._public_session.clear()
        if websocket is not None:
            await self._close_socket(websocket)

    @staticmethod
    async def _close_socket(websocket) -> None:
        # A peer that never acknowledges CLOSE must not delay the next inference.
        closing = asyncio.create_task(websocket.close())
        try:
            done, _ = await asyncio.wait({closing}, timeout=0.1)
            if done:
                with contextlib.suppress(Exception):
                    closing.result()
        finally:
            if not closing.done():
                transport = getattr(websocket, "transport", None)
                if transport is not None:
                    transport.abort()
                closing.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await closing

    async def _ensure_connected(self, timeout_s: float, timing: dict | None = None) -> None:
        """Establish the persistent session and consume its metadata frame."""
        import msgpack
        import websockets

        if self._closed.is_set():
            raise RuntimeError("VLA connection is closed")
        if self._websocket is not None:
            if timing is not None:
                timing["connection_reused"] = True
            return
        waiting = time.perf_counter()
        async with self._connect_lock:
            opening = time.perf_counter()
            if timing is not None:
                timing["connect_lock_ms"] = (opening - waiting) * 1000
                timing["connection_reused"] = self._websocket is not None
            if self._closed.is_set():
                raise RuntimeError("VLA connection is closed")
            if self._websocket is not None:
                return
            websocket = await websockets.connect(
                self.uri,
                compression=None,
                max_size=None,
                ping_interval=None,
                open_timeout=timeout_s,
                close_timeout=min(5.0, timeout_s),
                **({"additional_headers": self._headers} if self._headers else {}),
            )
            opened = time.perf_counter()
            if timing is not None:
                timing["connect_ms"] = (opened - opening) * 1000
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                sock = transport.get_extra_info("socket")
                if sock is not None:
                    with contextlib.suppress(Exception):
                        import socket

                        sock.setsockopt(
                            socket.IPPROTO_TCP, socket.TCP_NODELAY, 1
                        )
            try:
                raw_metadata = await asyncio.wait_for(websocket.recv(), timeout=timeout_s)
                if isinstance(raw_metadata, str):
                    raw_metadata = raw_metadata.encode("utf-8")
                metadata = msgpack.unpackb(raw_metadata, raw=False)
            except BaseException:
                await self._close_socket(websocket)
                raise
            finally:
                if timing is not None:
                    timing["metadata_ms"] = (time.perf_counter() - opened) * 1000
            # Publish the socket and its handshake together. The fast reuse
            # path can run while warmup is still waiting for metadata.
            self._metadata = metadata
            self._websocket = websocket

    async def _request_async(self, build_payload: bytes | Callable[[Any], bytes],
                             timeout_s: float,
                             cancel_check=None,
                             transport_name: str = "harrix-msgpack",
                             timing: dict | None = None,
                             submitted: float | None = None):
        waiting = time.perf_counter()
        async with self._request_lock:
            if timing is not None:
                timing["dispatch_ms"] = (waiting - submitted) * 1000
                timing["request_lock_ms"] = (time.perf_counter() - waiting) * 1000
                timing["attempts"] = []
            deadline = time.monotonic() + float(timeout_s)
            attempts = 0
            while True:
                attempts += 1
                if time.monotonic() >= deadline:
                    raise TimeoutError("VLA request exceeded its deadline")
                probe_first = attempts == 1
                attempt = {} if timing is not None else None
                if timing is not None:
                    timing["attempts"].append(attempt)
                try:
                    await self._ensure_connected(
                        max(0.05, deadline - time.monotonic()), attempt)

                    # Build after the handshake so the effective request matches
                    # the metadata on the connection that actually sends it.
                    packing = time.perf_counter()
                    payload = (
                        build_payload(self._metadata)
                        if callable(build_payload) else build_payload
                    )
                    if attempt is not None and callable(build_payload):
                        attempt["pack_ms"] = (time.perf_counter() - packing) * 1000
                    response = await _exchange_payload(
                        self._websocket, payload,
                        (_first_reply_wait_s(timeout_s)
                         if probe_first
                         else max(0.05, deadline - time.monotonic())),
                        cancel_check, transport_name, attempt, self._public_session,
                    )
                    return self._metadata, response
                except VLARequestPreempted:
                    # 平台抢占：断掉半死会话，下一拍 / 下一个 run 走全新连接。
                    await self._disconnect()
                    raise
                except TimeoutError:
                    disconnecting = time.perf_counter()
                    await self._disconnect()
                    if attempt is not None:
                        attempt["outcome"] = "timeout"
                        attempt["disconnect_ms"] = (time.perf_counter() - disconnecting) * 1000
                    if not probe_first:
                        raise
                    # 首回包探测超时：本会话半死（服务端不回帧）。断开重连、
                    # 按剩余预算重发一次——实测远端恢复后 50ms 内回包。
                    # 记入运动环 stdout（合并进 vla.log），服务端卡顿从此可见。
                    print(json.dumps({
                        "phase": "vla_reconnect",
                        "reason": "first_reply_probe_timeout",
                        "uri": self.uri,
                        "attempt": attempts,
                    }, ensure_ascii=False), flush=True)
                    continue
                except BaseException:
                    await self._disconnect()
                    raise

    def request(self, build_payload: bytes | Callable[[Any], bytes],
                timeout_s: float, cancel_check=None,
                transport_name: str = "harrix-msgpack", *, timing: dict | None = None):
        if self._closed.is_set():
            raise RuntimeError("VLA connection is closed")
        submitted = time.perf_counter()
        future = asyncio.run_coroutine_threadsafe(
            self._request_async(
                build_payload, timeout_s, cancel_check, transport_name, timing, submitted),
            self._loop
        )
        return future.result(timeout=timeout_s * 2.0 + 5.0)

    def warmup(self, timeout_s: float) -> None:
        if self._closed.is_set():
            raise RuntimeError("VLA connection is closed")
        future = asyncio.run_coroutine_threadsafe(
            self._ensure_connected(timeout_s), self._loop
        )
        future.result(timeout=timeout_s * 2.0 + 5.0)

    @property
    def metadata(self) -> dict | None:
        """Handshake metadata (capability advertisement) of the live session.

        Written by ``_ensure_connected`` on the event-loop thread; safe to read
        from the caller thread after ``warmup()``/``request()`` returned because
        the future result establishes the happens-before edge.
        """
        return self._metadata

    def close(self) -> None:
        self._closed.set()
        if not self._loop.is_running():
            return
        future = asyncio.run_coroutine_threadsafe(
            self._disconnect(), self._loop
        )
        with contextlib.suppress(Exception):
            future.result(timeout=0.5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=0.5)


_PERSISTENT_WS_LOCK = threading.Lock()
_PERSISTENT_WS: dict[str, _PersistentWebSocket] = {}
_PROBE_SCOPES: set[str] = set()


@contextlib.contextmanager
def model_probe_scope():
    """Reuse a socket for a bounded probe without touching task RTC history."""
    scope = 'rtc-probe:' + uuid.uuid4().hex
    suffix = '#scope:' + hashlib.sha256(scope.encode()).hexdigest()
    with _PERSISTENT_WS_LOCK:
        _PROBE_SCOPES.add(scope)
    try:
        yield scope
    finally:
        with _PERSISTENT_WS_LOCK:
            _PROBE_SCOPES.discard(scope)
            clients = [_PERSISTENT_WS.pop(key) for key in list(_PERSISTENT_WS) if key.endswith(suffix)]
        for client in clients:
            client.close()


def is_model_probe_scope(scope):
    if not scope.startswith('rtc-probe:'):
        return False
    with _PERSISTENT_WS_LOCK:
        return scope in _PROBE_SCOPES


def _persistent_websocket(uri: str, api_key: str | None, connection_scope: str) -> _PersistentWebSocket:
    # Keep credentials and each device's model history isolated. Warmup and
    # requests must use the same cache key.
    key = str(api_key or os.environ.get(_VLA_API_KEY_ENV) or "").strip()
    cache_key = uri if not key else f"{uri}#{hashlib.sha256(key.encode()).hexdigest()[:12]}"
    if connection_scope:
        cache_key += '#scope:' + hashlib.sha256(connection_scope.encode()).hexdigest()
    with _PERSISTENT_WS_LOCK:
        client = _PERSISTENT_WS.get(cache_key)
        if client is None:
            if len(_PERSISTENT_WS) >= 32:
                raise VLAProtocolError("model connection capacity reached")
            client = _PersistentWebSocket(uri, key)
            _PERSISTENT_WS[cache_key] = client
        return client


def _persistent_websocket_request(
    uri: str, observation: dict, timeout_s: float, cancel_check=None,
    transport_name: str = "harrix-msgpack", api_key: str | None = None,
    prepare_observation: Callable[[Any], dict[str, Any] | None] | None = None,
    connection_scope: str = "",
    timing: dict | None = None,
) -> tuple[dict, dict]:
    def wire_observation(source: Mapping[str, Any]) -> dict[str, Any]:
        wire_obs = source
        if (
            os.environ.get("CEREBELLUM_VLA_VIEW_ENCODING", "jpeg_bytes")
            .strip()
            .lower()
            == "jpeg_bytes"
        ):
            views = source.get("views")
            if (
                isinstance(views, Mapping)
                and views
                and all(
                    isinstance(v, str) and v.startswith("/9j/")
                    for v in views.values()
                )
            ):
                raw_views: dict[str, bytes] = {}
                with _PREENCODED_VIEW_LOCK:
                    for k, v in views.items():
                        raw = _RAW_BYTES_BY_B64.get(v)
                        if raw is not None:
                            raw_views[str(k)] = raw
                if len(raw_views) != len(views):
                    raw_views = {
                        str(k): (raw_views.get(str(k)) or base64.b64decode(v))
                        for k, v in views.items()
                    }
                wire_obs = dict(source)
                wire_obs["views"] = raw_views
                wire_obs["view_encoding"] = "jpeg_bytes"
        return wire_obs

    started = time.perf_counter()
    client = _persistent_websocket(uri, api_key, connection_scope)
    if timing is not None:
        timing["mode"] = "persistent"
        timing["pool_ms"] = (time.perf_counter() - started) * 1000
    if prepare_observation is None:
        # Historical hot path: encode and pack before entering the per-session
        # lock. Guided RTC, non-RTC and non-harrix requests keep their exact
        # pre-negotiation call path.
        packing = time.perf_counter()
        payload = _pack_transport(wire_observation(observation), transport_name)
        if timing is not None:
            timing["pack_ms"] = (time.perf_counter() - packing) * 1000
        return client.request(payload, timeout_s, cancel_check, transport_name, timing=timing)

    def build_payload(metadata: Any) -> bytes:
        # Only the narrow legacy-RTC re-anchor case defers packing: the server
        # handshake decides whether this attempt keeps or drops the two fields.
        prepared = prepare_observation(metadata)
        target = observation if prepared is None else prepared
        if transport_name == action_public.TRANSPORT:
            return target
        return _pack_transport(wire_observation(target), transport_name)

    return client.request(build_payload, timeout_s, cancel_check, transport_name, timing=timing)


def warmup_vla_connection(uri: str, timeout_s: float = 10.0, *,
                          api_key: str | None = None, connection_scope: str = "") -> dict | None:
    """Open the persistent VLA session without sending an inference payload.

    Returns the handshake metadata when a session exists (the server's capability
    advertisement: ``model``/``action_horizon``/``action_dt``/``cb_rtc`` ...), or
    ``None`` when the persistent session is disabled/unavailable.  Returning the
    metadata is additive: callers that only need the side effect can ignore it,
    while the motion loop uses it to align its time base with the model.
    """
    if not uri or os.environ.get("VLA_PERSISTENT_WS", "1").strip().lower() in {
        "0", "false", "no", "off"
    }:
        return None
    client = _persistent_websocket(uri, api_key, connection_scope)
    client.warmup(timeout_s)
    return client.metadata


def _close_persistent_websockets() -> None:
    with _PERSISTENT_WS_LOCK:
        clients = list(_PERSISTENT_WS.values())
        _PERSISTENT_WS.clear()
    for client in clients:
        client.close()


atexit.register(_close_persistent_websockets)


def _oneshot_ws_request(
    uri: str, observation: dict, timeout_s: float, cancel_check=None,
    transport_name: str = "harrix-msgpack", api_key: str | None = None,
    prepare_observation: Callable[[Any], dict[str, Any] | None] | None = None,
    *, timing: dict | None = None,
) -> tuple[dict, dict]:
    # Running the event loop in a short-lived worker makes the synchronous API
    # usable from notebooks and other processes that already own an asyncio loop.
    result: list[tuple[dict, dict]] = []
    error: list[BaseException] = []
    attempt = {"connection_reused": False} if timing is not None else None
    if timing is not None:
        timing["mode"] = "one_shot"
        timing.setdefault("attempts", []).append(attempt)

    def run() -> None:
        try:
            result.append(
                asyncio.run(
                    _websocket_request_async(
                        uri, observation, timeout_s, cancel_check,
                        transport_name, api_key, prepare_observation, attempt)
                )
            )
        except BaseException as exc:
            error.append(exc)

    thread = threading.Thread(
        target=run, name="wallx-vla-request", daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout_s * 2.0 + 10.0
    while thread.is_alive():
        thread.join(timeout=0.2)
        if cancel_check is not None:
            reason = cancel_check()
            if reason:
                # 在飞的一次性连接留给 daemon 线程自行随 timeout 收尾（独立
                # socket，互不串包）；这里先把控制权交还给平台抢占语义。
                raise VLARequestPreempted(str(reason))
        if time.monotonic() >= deadline:
            break
    if thread.is_alive():
        raise TimeoutError("VLA request worker did not stop after its deadline")
    if error:
        if attempt is not None and isinstance(error[0], TimeoutError):
            attempt["outcome"] = "timeout"
        raise error[0]
    if not result:
        raise VLAProtocolError("VLA request produced no result")
    return result[0]


def _websocket_request_sync(
    uri: str,
    observation: dict,
    timeout_s: float,
    cancel_check=None,
    transport_name: str = "harrix-msgpack",
    api_key: str | None = None,
    prepare_observation: Callable[[Any], dict[str, Any] | None] | None = None,
    connection_scope: str = "",
    *, timing: dict | None = None,
) -> tuple[dict, dict]:
    if os.environ.get("VLA_PERSISTENT_WS", "1").strip().lower() not in {
        "0", "false", "no", "off"
    }:
        return _persistent_websocket_request(
            uri, observation, timeout_s, cancel_check, transport_name, api_key,
            prepare_observation, connection_scope, timing)
    # 一次性连接（VLA_PERSISTENT_WS=0 回退）：同样带首回包探测——
    # 首个连接在探测窗内不回帧即换新连接重发一次。
    probe_s = _first_reply_wait_s(timeout_s)
    for attempt in (0, 1):
        limit_s = probe_s if attempt == 0 else float(timeout_s)
        try:
            return _oneshot_ws_request(
                uri, observation, limit_s, cancel_check, transport_name, api_key,
                prepare_observation, timing=timing)
        except VLARequestPreempted:
            raise
        except TimeoutError:
            if attempt:
                raise


def _float_matrix(value: Any, columns: int) -> Any:
    import numpy as np

    array = np.asarray(value, dtype=np.float32)
    if array.ndim != 2 or array.shape[1] != columns or array.shape[0] < 1:
        raise VLAProtocolError(
            f"RTC prefix must be a finite [N,{columns}] matrix"
        )
    if not bool(np.isfinite(array).all()):
        raise VLAProtocolError("RTC prefix must be finite")
    return array


def _action_pred_matrix(response: Mapping[str, Any]) -> list[list[float]] | None:
    """Raw model plan, including the anchor row, for the next RTC prefix.

    ``follow1_pos`` / ``follow2_pos`` are the fallback when a gateway omits
    ``action_pred`` but still returns the split arms. The executable chunk
    drops the anchor separately; this matrix must stay uncropped.
    """
    raw = response.get("action_pred")
    if raw is None:
        left = response.get("follow1_pos")
        right = response.get("follow2_pos")
        if left is None or right is None:
            return None
        try:
            import numpy as np

            stacked = np.concatenate(
                [
                    np.asarray(left, dtype=np.float32),
                    np.asarray(right, dtype=np.float32),
                ],
                axis=1,
            )
        except (TypeError, ValueError):
            return None
        raw = stacked
    try:
        matrix = _float_matrix(raw, 14)
    except (VLAProtocolError, TypeError, ValueError):
        return None
    return matrix.tolist()


_DENSE_TRAINING_TIME_SIGNATURE = {
    "version": 1,
    "enabled": True,
    "mode": "training_time",
    "r_repr": "master",
    "pin": "row",
    "training_d_includes_row_zero": True,
    "execution_requires": "dense_rtc_v1",
}


def _training_time_contract(metadata: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The strict B7/dense_rtc_v1 contract, or None when not advertised.

    ``rtc: true`` or a mode name alone is not enough: generic inference_time
    servers must keep their historical two-field request.
    """
    contract = metadata.get("cb_rtc")
    if not isinstance(contract, Mapping) or any(
        type(contract.get(key)) is not type(value)
        or contract[key] != value
        for key, value in _DENSE_TRAINING_TIME_SIGNATURE.items()
    ):
        return None
    return contract


def _negotiate_rtc_request(
    observation: dict[str, Any],
    metadata: Mapping[str, Any],
    *,
    transport_name: str = "harrix-msgpack",
) -> dict[str, Any] | None:
    """Make an RTC request match the dialect declared in this handshake.

    A strict B7 server only accepts training_time requests that carry a real
    prefix. A standalone preview/single inference has no previous plan, so its
    correct first request is the plain anchor used by the first cold-start
    cycle: omit ``use_rtc`` and the RTC fields entirely. Never invent a delay,
    and never send an inference_time request to a server that declared only
    training_time.

    Only the built-in harrix wire uses these observation fields. Unified/OpenPI
    transports keep their own request contracts. Returns an effective RTC
    report only when the request was changed; otherwise ``None``.
    """
    if transport_name != "harrix-msgpack":
        return None
    if observation.get("use_rtc") is not True:
        return None
    requested_mode = str(
        observation.get("rtc_mode") or "inference_time"
    ).strip().lower()
    if requested_mode == "training_time":
        # attach_rtc_fields already emits anchor/no-prefix or a real prefix.
        return None
    if _training_time_contract(metadata) is None:
        return None
    if observation.get("prev_action_chunk") is not None:
        # A prefix without the training_time-only fields cannot be mapped
        # safely. Leave the existing explicit request untouched.
        return None
    for key in (
        "use_rtc", "rtc_mode", "prev_action_chunk", "inference_delay",
        "s_model", "execute_horizon", "num_flow_steps", "current_master_action",
    ):
        observation.pop(key, None)
    return {
        "sent": False,
        "mode": "training_time",
        "anchor": True,
        "s_model": None,
        "inference_delay": None,
    }


def _validate_training_time_response(
    metadata: Mapping[str, Any],
    request: Mapping[str, Any],
    response: Mapping[str, Any],
) -> tuple[Mapping[str, Any], dict[str, Any]]:
    """Validate the explicitly advertised master/row RTC contract.

    Generic training-time servers need not implement this B7 acknowledgement
    dialect. Do not infer it from ``rtc: true`` or the mode name alone. Row
    zero belongs to the prefix; ``valid_rows`` counts the future intervals.
    """
    contract = _training_time_contract(metadata)
    if contract is None:
        return response, {"checked": False, "reason": "contract_not_declared"}

    def invalid(reason: str) -> NoReturn:
        raise VLAProtocolError(
            f"cb_rtc_response_invalid: {reason}",
            result={"rtc_validation": {
                "checked": True, "ok": False, "reason": reason,
            }},
        )

    def integer(value: Any, name: str, minimum: int = 0) -> int:
        if type(value) is not int or value < minimum:
            invalid(f"{name} must be an integer >= {minimum}")
        return value

    import numpy as np

    if response.get("error"):
        raise VLAProtocolError(f"VLA service error: {response['error']}")
    valid_rows = integer(contract.get("valid_rows"), "valid_rows", 1)
    if metadata.get("action_horizon", valid_rows + 1) != valid_rows + 1:
        invalid("action_horizon disagrees with valid_rows and row zero")
    ack = response.get("cb_rtc")
    if (not isinstance(ack, Mapping) or type(ack.get("version")) is not int
            or ack["version"] != 1):
        invalid("missing version 1 acknowledgement")
    if integer(ack.get("valid_rows"), "ack.valid_rows", 1) != valid_rows:
        invalid("ack.valid_rows disagrees with the handshake")
    try:
        prediction = _float_matrix(response.get("action_pred"), 14)
        left = _float_matrix(response.get("follow1_pos"), 7)
        right = _float_matrix(response.get("follow2_pos"), 7)
    except (VLAProtocolError, TypeError, ValueError) as exc:
        invalid(f"invalid physical command matrix: {exc}")
    wire_rows = len(prediction)
    if wire_rows not in (valid_rows + 1, valid_rows + 2):
        invalid("action_pred must contain row zero and the advertised valid rows")
    if (left.shape != (wire_rows, 7) or right.shape != (wire_rows, 7)
            or not np.array_equal(left, prediction[:, :7])
            or not np.array_equal(right, prediction[:, 7:])):
        invalid("executed arm commands disagree with action_pred")

    guided = request.get("use_rtc") is True
    delay = (
        integer(request.get("inference_delay"), "inference_delay", 1)
        if guided else 0
    )
    if (ack.get("enabled") is not guided
            or integer(ack.get("effective_delay"), "ack.effective_delay") != delay
            or integer(ack.get("cb_d"), "ack.cb_d") != (delay + 1 if guided else 0)):
        invalid("server did not acknowledge the requested prefix length")
    phase = integer(request.get("source_phase_ns", 0), "source_phase_ns")
    if guided and contract.get("source_phase_ns") is True:
        if integer(ack.get("source_phase_ns"), "ack.source_phase_ns") != phase:
            invalid("source phase was not acknowledged")
    if phase:
        # This adapter currently sends model-grid requests only. Fail closed
        # if a future caller adds a fractional phase without SO(3) resampling.
        invalid("fractional source phase requires prefix resampling")
    if guided:
        shift = integer(request.get("s_model"), "s_model")
        if shift + delay > valid_rows:
            invalid("requested prefix extends into wire padding")
        maximum = integer(contract.get("future_delay_max"), "future_delay_max", 1)
        extended = integer(contract.get("extended_future_delay_max", maximum),
                           "extended_future_delay_max", 1)
        if (extended != maximum
                and contract.get("delay_overflow_policy") != "full_row_pin_warn"):
            invalid("extended delay lacks the full-row pin contract")
        if delay > extended:
            invalid("requested prefix exceeds the advertised inference delay")
        try:
            previous = _float_matrix(request.get("prev_action_chunk"), 14)
        except (VLAProtocolError, TypeError, ValueError) as exc:
            invalid(f"invalid requested prefix: {exc}")
        if (len(previous) < delay + 1
                or not np.array_equal(prediction[:delay + 1], previous[:delay + 1])):
            invalid("committed physical prefix changed, including row zero")

    trimmed = dict(response)
    for key, value in (("action_pred", prediction), ("follow1_pos", left),
                       ("follow2_pos", right)):
        trimmed[key] = value[:valid_rows + 1].copy()
    return trimmed, {
        "checked": True, "ok": True, "protocol": "cb_rtc_v1",
        "valid_rows": valid_rows, "wire_rows": wire_rows,
        "padding_rows": wire_rows - valid_rows - 1,
        "effective_delay": delay, "prefix_rows": delay + 1 if guided else 0,
        "source_phase_ns": phase,
    }


def attach_rtc_fields(
    observation: dict[str, Any],
    *,
    use_rtc: bool,
    rtc_mode: str = "inference_time",
    prev_action_chunk: Any = None,
    inference_delay: int | None = None,
    s_model: int | None = None,
    execute_horizon: int | None = None,
    num_flow_steps: int | None = None,
    predict_action_offset: int = 1,
    max_inference_delay: int = 30,
) -> dict[str, Any]:
    """Write the RTC fields this server dialect actually accepts.

    ``inference_time`` keeps the historical two-field request. ``training_time``
    (Wall-X B7 / dense_rtc_v1) rejects that pair: the first request on a
    session must be a plain observation, and every later request must carry
    ``prev_action_chunk`` starting at row ``s_model`` of the plan this same
    socket returned. A prefix that cannot be aligned is omitted so the caller
    re-anchors instead of opening the circuit on ``cb_invalid_prefix``.
    """
    report: dict[str, Any] = {
        "sent": False,
        "mode": None,
        "anchor": False,
        "s_model": None,
        "inference_delay": None,
    }
    if not use_rtc:
        return report
    mode = str(rtc_mode or "inference_time").strip().lower()
    if mode != "training_time":
        observation["use_rtc"] = True
        observation["rtc_mode"] = mode or "inference_time"
        report["sent"] = True
        report["mode"] = observation["rtc_mode"]
        return report
    report["mode"] = "training_time"
    if prev_action_chunk is None:
        report["anchor"] = True
        return report
    try:
        previous = _float_matrix(prev_action_chunk, 14)
        index = int(s_model if s_model is not None else 0)
        delay = int(inference_delay if inference_delay is not None else 1)
        limit = int(max_inference_delay)
    except (TypeError, ValueError, VLAProtocolError):
        report["anchor"] = True
        return report
    if index < 0 or limit < 1 or index >= previous.shape[0] - 1:
        report["anchor"] = True
        return report
    delay = max(1, min(limit, delay))
    tail = previous[index:]
    # Row 0 of the tail is the current step; the server also wants ``delay``
    # future rows. Zero-padding would no longer match the plan it stored.
    if tail.shape[0] < delay + 1:
        delay = int(tail.shape[0]) - 1
    if delay < 1:
        report["anchor"] = True
        return report
    observation["use_rtc"] = True
    observation["rtc_mode"] = "training_time"
    observation["prev_action_chunk"] = tail.copy()
    observation["inference_delay"] = delay
    observation["s_model"] = index
    observation["execute_horizon"] = max(1, int(execute_horizon or 1))
    observation["num_flow_steps"] = max(1, int(num_flow_steps or 10))
    master_index = index - max(0, int(predict_action_offset))
    if 0 <= master_index < previous.shape[0]:
        observation["current_master_action"] = previous[master_index].copy()
    report["sent"] = True
    report["s_model"] = index
    report["inference_delay"] = delay
    return report


def infer_action_chunk(
    *,
    instruction: str,
    views: Mapping[str, Any],
    state: Mapping[str, Any],
    task: str | None = None,
    prompt_variant: str | None = None,
    uri: str | None = None,
    request_id: str | None = None,
    timeout_s: float = 120.0,
    image_quality: int | None = None,
    view_encoding: str | None = None,
    skip_first_step: bool = True,
    max_action_steps: int = 256,
    transport: Callable[[str, dict, float], Any] | None = None,
    transport_name: str | None = None,
    profile: Mapping[str, Any] | None = None,
    use_rtc: bool = False,
    rtc_mode: str = "inference_time",
    prev_action_chunk: Any = None,
    inference_delay: int | None = None,
    s_model: int | None = None,
    execute_horizon: int | None = None,
    num_flow_steps: int | None = None,
    predict_action_offset: int = 1,
    max_inference_delay: int = 30,
    cancel_check: Callable[[], str | None] | None = None,
    # ── 统一模型服务（wallx-unified，2026-10-29）────────────────────────
    # policy_mode / flow_init_noise / prev_action_chunk / inference_delay
    # / num_flow_steps / rtc_mode —— 只在 UNIFIED_TRANSPORT 下生效，
    # 其它 transport 忽略（旧服务端会把未知字段丢掉，但这里干脆不发送）。
    unified_options: Mapping[str, Any] | None = None,
    # 鉴权：统一服务（maas-api）要 Bearer。优先级 = 本参数 > 环境变量 VLA_API_KEY。
    # 密钥绝不进注册表条目（注册表会导出、随任务卡走、详情整份回显）。
    api_key: str | None = None,
    connection_scope: str = "",
    isolated_connection: bool = False,
    public_history_scope: str = "",
) -> dict:
    unified_options = dict(unified_options or {})
    try:
        resolved_profile = resolve_profile(profile)
    except VLAProfileError as exc:
        raise VLAProtocolError(f"invalid vla profile: {exc}") from exc
    instruction = instruction.strip()
    task = task.strip() if isinstance(task, str) else ""
    if not instruction and not task:
        raise VLAProtocolError("task or instruction must contain 1..1000 characters")
    if len(instruction) > 1000 or len(task) > 1000:
        raise VLAProtocolError("task and instruction must contain at most 1000 characters")
    if prompt_variant is None or not str(prompt_variant).strip():
        prompt_variant = (
            "task_instruction" if task and instruction
            else "task_only" if task
            else "instruction_only"
        )
    prompt_variant = str(prompt_variant).strip()
    if prompt_variant not in {
        "task_instruction",
        "instruction_only",
        "task_only",
        "natural_instruction",
    }:
        raise VLAProtocolError(
            "prompt_variant must be task_instruction, instruction_only, "
            "task_only, or natural_instruction"
        )
    request_id = (request_id or str(uuid.uuid4())).strip()
    if not request_id or len(request_id) > 128:
        raise VLAProtocolError("VLA request_id must contain 1..128 characters")
    uri = (uri or os.environ.get("VLA_WS_URI", "")).strip()
    parsed = urlparse(uri)
    if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
        raise VLAProtocolError(
            "VLA WebSocket URI is required, for example "
            "wss://vla.example.com/infer"
        )
    timeout_s = float(timeout_s)
    if not math.isfinite(timeout_s) or not 0.1 <= timeout_s <= 1800.0:
        raise VLAProtocolError("VLA timeout_s must be in [0.1, 1800]")
    if cancel_check is not None and not callable(cancel_check):
        raise VLAProtocolError(
            "cancel_check must be a callable returning a reason or None")
    transport_name = str(
        transport_name or os.environ.get("VLA_TRANSPORT", "harrix-msgpack")
    ).strip()
    if transport_name not in {
        "harrix-msgpack", OPENPI_TRANSPORT, OPENPI_JOINT14_TRANSPORT, UNIFIED_TRANSPORT, action_public.TRANSPORT
    }:
        raise VLAProtocolError(f"unsupported VLA transport: {transport_name}")

    public = transport_name == action_public.TRANSPORT
    if image_quality is None:
        image_quality = action_public.JPEG_QUALITY if public else 90
    selected_view_encoding = "jpeg_bytes" if public else normalize_view_encoding(
        view_encoding
        or os.environ.get("CEREBELLUM_VLA_VIEW_ENCODING")
        or "base64_jpeg"
    )
    if public:
        try:views,image_preparation=action_public.prepare_views(views, quality=int(image_quality), rtc=use_rtc)
        except ValueError as exc:raise VLAProtocolError(f'public_v2 image preparation invalid: {exc}') from exc
    if transport_name == OPENPI_JOINT14_TRANSPORT:
        observation, view_info, normalized_state = openpi_joint14_encode_observation(
            state, views, instruction or task, image_quality=image_quality
        )
    else:
        observation, view_info, normalized_state = build_observation(
            resolved_profile,
            state=state,
            views=views,
            instruction=instruction,
            task=task,
            prompt_variant=prompt_variant,
            image_quality=image_quality,
            view_encoding=selected_view_encoding,
        )
    # Keep the request-level wire conversion in _persistent_websocket_request
    # consistent with this call's negotiated encoding.
    if not public:
        os.environ["CEREBELLUM_VLA_VIEW_ENCODING"] = selected_view_encoding
    rtc_report = attach_rtc_fields(
        observation,
        use_rtc=use_rtc and not public,
        rtc_mode=rtc_mode,
        prev_action_chunk=prev_action_chunk,
        inference_delay=inference_delay,
        s_model=s_model,
        execute_horizon=execute_horizon,
        num_flow_steps=num_flow_steps,
        predict_action_offset=predict_action_offset,
        max_inference_delay=max_inference_delay,
    )

    wire_observation = observation
    unified_extra: dict[str, Any] = {}
    if public:
        try:
            wire_observation = action_public.encode_observation(
                {**observation, "instruction": instruction or task},
                embodiment=unified_options.get("embodiment", "quanta_x1_pro/gripper-g"),
                state_spec=resolved_profile["state"], options=unified_options)
            rtc_report = action_public.attach_rtc(wire_observation, use_rtc=use_rtc,
                previous=prev_action_chunk, s_model=s_model, inference_delay=inference_delay,
                execute_horizon=execute_horizon,
                num_flow_steps=unified_options.get("num_flow_steps", num_flow_steps))
        except (ValueError, KeyError) as exc:
            raise VLAProtocolError(f"public_v2 observation invalid: {exc}") from exc
    if transport_name == UNIFIED_TRANSPORT:
        # 统一服务的入参是它自己的契约（不是 harrix 的 state/views 形状）：
        # 用平台已归一化的 state/views 重新编码，缺路缺臂都显式报错。
        try:
            wire_observation = unified_encode_observation(
                state=state,
                views=views,
                instruction=instruction or task,
                policy_mode=unified_options.get("policy_mode"),
                flow_init_noise=unified_options.get("flow_init_noise"),
                use_rtc=bool(use_rtc),
                prev_action_chunk=unified_options.get("prev_action_chunk"),
                inference_delay=unified_options.get("inference_delay"),
                num_flow_steps=unified_options.get("num_flow_steps"),
                rtc_mode=unified_options.get("rtc_mode"),
            )
        except UnifiedProtocolError as exc:
            raise VLAProtocolError(f"unified observation invalid: {exc}") from exc
    openpi_home = None
    if transport_name == OPENPI_TRANSPORT:
        with _OPENPI_HOME_LOCK:
            existing_home = _OPENPI_HOME_BY_URI.get(uri)
        wire_observation, candidate_home = openpi_encode_observation(
            observation, existing_home
        )
        with _OPENPI_HOME_LOCK:
            openpi_home = _OPENPI_HOME_BY_URI.setdefault(uri, candidate_home)
        if existing_home is None and openpi_home is not candidate_home:
            wire_observation, _ = openpi_encode_observation(
                observation, openpi_home
            )

    started = time.perf_counter()
    # Keep the pre-handshake request as the immutable baseline. Each attempt
    # derives a fresh observation from it, so a B7 anchor cannot stick when the
    # replacement connection negotiates a legacy/non-B7 dialect.
    baseline_wire_observation = wire_observation
    validation_observation = observation
    effective_report = rtc_report

    # Only the harrix legacy inference_time request without a prefix needs a
    # post-handshake decision: a strict B7 handshake must turn that exact
    # attempt into a plain anchor. Guided training_time prefixes and every
    # non-harrix request keep the historical pre-packed path.
    negotiation_required = (
        transport_name == "harrix-msgpack"
        and rtc_report.get("sent") is True
        and str(rtc_report.get("mode") or "").strip().lower() != "training_time"
        and observation.get("prev_action_chunk") is None
    )

    def prepare_rtc_observation(metadata: Any) -> dict[str, Any]:
        nonlocal validation_observation, effective_report
        candidate = dict(baseline_wire_observation)
        if isinstance(metadata, Mapping):
            negotiated = _negotiate_rtc_request(
                candidate, metadata, transport_name=transport_name)
            effective_report = (
                negotiated if negotiated is not None else rtc_report)
        validation_observation = candidate
        return candidate

    def prepare_public_observation(metadata):
        try:
            action_public.validate_metadata(metadata)
            if wire_observation.get("use_rtc"):
                if metadata.get("rtc") is False:
                    raise ValueError("Action model service explicitly disables RTC")
                if wire_observation["inference_delay"] > action_public.trained_delay(metadata):
                    raise ValueError("rtc_delay_exceeds_training: model handshake reduced the trained delay")
        except ValueError as exc:
            raise VLAProtocolError(str(exc)) from exc
        return {**wire_observation, "_platform_history_scope": public_history_scope}

    prepare = prepare_public_observation if public else (prepare_rtc_observation if negotiation_required else None)
    transport_timing = {}
    if transport is None:
        request_transport = _oneshot_ws_request if isolated_connection else _websocket_request_sync
        metadata, response = request_transport(
            uri, wire_observation, timeout_s, cancel_check, transport_name, api_key,
            prepare, timing=transport_timing,
            **({"connection_scope":connection_scope} if connection_scope and not isolated_connection else {}),
        )
    else:
        # 自定义 transport 走固定 (uri, observation, timeout_s) 签名——
        # 平台抢占通道（cancel_check）只在内建 WebSocket 链上生效。
        transported = transport(uri, wire_observation, timeout_s)
        if (
            isinstance(transported, tuple)
            and len(transported) == 2
        ):
            metadata, response = transported
        else:
            metadata, response = {}, transported
    roundtrip_ms = (time.perf_counter() - started) * 1000.0
    if not isinstance(metadata, Mapping):
        raise VLAProtocolError("VLA metadata must be a mapping")
    if not isinstance(response, Mapping):
        raise VLAProtocolError("VLA response must be a mapping")
    # xinfer retains the connection after admission/engine failures. A packet
    # containing actions must still fail whenever its explicit status is not ok.
    if "status" in response and response["status"] != "ok":
        detail=response.get("error_info") or {}
        code=detail.get("code") if isinstance(detail,Mapping) else None
        raise VLAServiceError(f"Action model service {response['status']}"
            f"{('/'+str(code)) if code else ''}: {str(response.get('error') or 'request failed')[:1000]}",status=response['status'],code=code)
    # Report and validate the last request the server handshake actually chose,
    # not the pre-handshake intent.
    rtc_report = effective_report
    rtc_validation: dict[str, Any] = {}
    action_pred = None
    if public:
        try:
            action_public.validate_metadata(metadata)
            actions = action_public.decode_response(response,
                embodiment=unified_options.get("embodiment", "quanta_x1_pro/gripper-g"),
                max_action_steps=max_action_steps)
            action_pred, rtc_validation = action_public.prediction_grid(wire_observation, actions,
                application_anchor=rtc_report.get('application_anchor'))
            metadata = action_public.rtc_metadata(metadata, embodiment=wire_observation["embodiment"])
        except ValueError as exc:
            raise VLAProtocolError(f"public_v2 response invalid: {exc}") from exc
    elif transport_name == UNIFIED_TRANSPORT:
        # 统一服务：follow1_pos/follow2_pos 是 [32,7] euler 绝对位姿，直接拼成 14 维块；
        # predict_action_norm 是 26 维归一化输出（含底盘/升降/头部），只透传不解释。
        try:
            unified_extra = unified_decode_response(response)
            actions = unified_to_action_chunk(
                unified_extra, skip_first_step=skip_first_step,
                max_action_steps=max_action_steps)
        except UnifiedProtocolError as exc:
            raise VLAProtocolError(f"unified response invalid: {exc}") from exc
        response = {**response, **{k: v for k, v in unified_extra.items()
                                     if k in ("usage", "metainfo", "timing",)}}
    else:
        if transport_name == OPENPI_TRANSPORT:
            response = openpi_decode_response(response, openpi_home)
        elif transport_name == OPENPI_JOINT14_TRANSPORT:
            response = openpi_joint14_decode_response(response)
        contract = metadata.get("cb_rtc") if isinstance(metadata, Mapping) else None
        # Validate whenever the server actually acknowledged cb_rtc.  Cold-start
        # requests carry no use_rtc (the model still returns action_pred, which
        # the continuous client needs to seed its first plan), so gating
        # validation on rtc_report mode would drop both action_pred and the
        # checked validation record on the very first cycle.
        if (rtc_report.get("mode") == "training_time"
                or (isinstance(contract, Mapping)
                    and isinstance(response.get("cb_rtc"), Mapping))):
            response, rtc_validation = _validate_training_time_response(
                metadata, validation_observation, response
            )
            action_pred = _action_pred_matrix(response)
        if action_pred is None:
            action_pred = _action_pred_matrix(response)
        actions = _response_to_actions_profiled(
            response,
            resolved_profile["response"],
            skip_first_step=skip_first_step,
            max_action_steps=max_action_steps,
        )
    return {
        "ok": True,
        "request_id": request_id,
        "task": task or None,
        "instruction": instruction,
        "prompt_variant": prompt_variant,
        "use_rtc": bool(use_rtc),
        "transport": transport_name,
        "rtc_sent": bool(rtc_report["sent"]),
        "rtc_mode": rtc_report["mode"],
        "rtc_anchor": bool(rtc_report["anchor"]),
        "rtc_s_model": rtc_report["s_model"],
        "rtc_inference_delay": rtc_report["inference_delay"],
        "rtc_validation": rtc_validation,
        "action_pred": action_pred,
        "uri": uri,
        "view_encoding": selected_view_encoding,
        **({'image_preparation':image_preparation} if public else {}),
        "roundtrip_ms": roundtrip_ms,
        **({"transport_timing": transport_timing} if transport_timing else {}),
        "action_count": len(actions),
        "actions": actions,
        "state": _jsonable(normalized_state),
        "views": view_info,
        "metadata": _jsonable(metadata),
        "server_timing": _jsonable(response.get("server_timing", {})),
        "response": _jsonable(response),
        # 统一服务专有：token 计费 / 模型身份 / 服务端耗时（其它 transport 为空）。
        **({"usage": _jsonable(unified_extra["usage"])} if "usage" in unified_extra else {}),
        **({"metainfo": _jsonable(unified_extra["metainfo"])}
           if "metainfo" in unified_extra else {}),
        **({"unified_timing": _jsonable(unified_extra["timing"])}
           if "timing" in unified_extra else {}),
    }


__all__ = [
    "VLAProtocolError",
    "attach_rtc_fields",
    "build_observation",
    "infer_action_chunk",
    "openpi_decode_response",
    "openpi_encode_observation",
    "openpi_joint14_decode_response",
    "openpi_joint14_encode_observation",
    "openpi_packb",
    "openpi_unpackb",
    "warmup_vla_connection",
    "normalize_views",
    "normalize_vla_state",
    "parse_response",
    "response_to_actions",
    "UNIFIED_TRANSPORT",
]
