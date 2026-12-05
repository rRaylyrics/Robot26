"""Wall-X VLA observation encoding and WebSocket inference helpers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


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


VlaInstruction = str | Mapping[str, str]
VLA_INFER_MODE = "flow"


def normalize_vla_instruction(instruction: VlaInstruction) -> str | dict[str, str]:
    """Validate and normalize task-only or structured VLA instructions."""

    def normalize_text(name: str, value: Any, *, required: bool) -> str:
        if not isinstance(value, str):
            raise VLAProtocolError(f"instruction.{name} must be a string")
        text = " ".join(value.strip().split())
        if required and not text:
            raise VLAProtocolError(f"instruction.{name} must not be empty")
        if len(text) > 1000:
            raise VLAProtocolError(
                f"instruction.{name} exceeds 1000 characters"
            )
        if len(text.split()) > 256:
            raise VLAProtocolError(f"instruction.{name} exceeds 256 words")
        return text

    if isinstance(instruction, str):
        text = " ".join(instruction.strip().split())
        if not text or len(text) > 1000:
            raise VLAProtocolError("instruction must contain 1..1000 characters")
        if len(text.split()) > 256:
            raise VLAProtocolError("instruction exceeds 256 words")
        return text
    if not isinstance(instruction, Mapping):
        raise VLAProtocolError(
            "instruction must be a string or a task/subtask object"
        )
    unknown = set(instruction) - {"task", "subtask", "detail"}
    if unknown:
        raise VLAProtocolError(
            "instruction contains unsupported fields: "
            + ", ".join(sorted(str(key) for key in unknown))
        )
    task = normalize_text("task", instruction.get("task"), required=True)
    subtask = normalize_text(
        "subtask", instruction.get("subtask", ""), required=False
    )
    detail = normalize_text(
        "detail", instruction.get("detail", ""), required=False
    )
    if subtask and detail and subtask != detail:
        raise VLAProtocolError(
            "instruction.subtask and instruction.detail conflict"
        )
    return {"task": task, "subtask": subtask or detail}


def vla_execution_label(instruction: VlaInstruction) -> str:
    """Return the string label stored with robot motion and recordings."""
    normalized = normalize_vla_instruction(instruction)
    if isinstance(normalized, str):
        return normalized
    return normalized["subtask"] or normalized["task"]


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


def normalize_vla_state(state: Mapping[str, Any]) -> dict[str, list[float]]:
    """Normalize either a VLA state or robot RPC state result."""
    if "follow1_pos" in state or "follow2_pos" in state:
        if "follow1_pos" not in state or "follow2_pos" not in state:
            raise VLAProtocolError(
                "state must contain both follow1_pos and follow2_pos"
            )
        return {
            "follow1_pos": _finite_vector(
                "state.follow1_pos", state["follow1_pos"], 7
            ),
            "follow2_pos": _finite_vector(
                "state.follow2_pos", state["follow2_pos"], 7
            ),
        }

    if "left" not in state or "right" not in state:
        raise VLAProtocolError(
            "state must be a VLA state or robot RPC state result"
        )

    def arm_state(name: str) -> list[float]:
        arm = state[name]
        if not isinstance(arm, Mapping):
            raise VLAProtocolError(f"state.{name} must be a mapping")
        pose = _finite_vector(f"state.{name}.end_pose", arm["end_pose"], 7)
        euler = _quaternion_to_euler_xyz(pose[3:])
        # RAP exposes physical opening to the Agent, but policy input keeps
        # its trained native normalization. Explicit model vectors stay intact.
        field = "gripper_native" if "gripper_native" in arm else "gripper"
        if "gripper_physical" in arm and "opening_normalized" in arm["gripper_physical"] and field != "gripper_native":
            raise VLAProtocolError(f"state.{name} requires gripper_native for VLA observation")
        gripper = _finite_vector(f"state.{name}.{field}", [arm[field]], 1)[0]
        return pose[:3] + euler + [gripper]

    return {
        "follow1_pos": arm_state("left"),
        "follow2_pos": arm_state("right"),
    }


def _encode_pil_image(image: Any, quality: int) -> bytes:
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
    image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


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

    encoded: dict[str, str] = {}
    info: dict[str, dict[str, Any]] = {}
    for name in REQUIRED_VIEWS:
        data = _view_bytes(name, aliased[name], int(image_quality))
        encoded[name] = base64.b64encode(data).decode("ascii")
        info[name] = {
            "encoded_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return encoded, info


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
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


def _matrix7(name: str, value: Any) -> list[list[float]]:
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        value = tolist()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise VLAProtocolError(f"VLA response {name} must be a [T,7] array")
    rows = list(value)
    if rows and not isinstance(rows[0], Sequence):
        rows = [rows]
    return [
        _finite_vector(f"VLA response {name}[{index}]", row, 7)
        for index, row in enumerate(rows)
    ]


def response_to_actions(
    response: Mapping[str, Any],
    *,
    skip_first_step: bool = True,
    max_action_steps: int | None = 256,
) -> list[list[float]]:
    if not isinstance(response, Mapping):
        raise VLAProtocolError("VLA response must be a mapping")
    if response.get("error"):
        raise VLAProtocolError(f"VLA service error: {response['error']}")
    body = response.get("pred", response)
    if not isinstance(body, Mapping):
        raise VLAProtocolError("VLA response pred must be a mapping")
    if "follow1_pos" not in body or "follow2_pos" not in body:
        raise VLAProtocolError(
            "VLA response must contain follow1_pos and follow2_pos"
        )
    left = _matrix7("follow1_pos", body["follow1_pos"])
    right = _matrix7("follow2_pos", body["follow2_pos"])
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
    if max_action_steps is not None and len(left) > int(max_action_steps):
        raise VLAProtocolError(
            f"VLA response has {len(left)} steps; maximum is {max_action_steps}"
        )
    return [left_step + right_step for left_step, right_step in zip(left, right)]


async def _websocket_request_async(
    uri: str,
    observation: dict,
    timeout_s: float,
) -> tuple[dict, dict]:
    try:
        import msgpack
        import msgpack_numpy
        import websockets
    except ImportError as exc:
        raise VLAProtocolError(
            "VLA dependencies are missing; install the MCP VLA dependencies"
        ) from exc

    msgpack_numpy.patch()
    payload = msgpack.packb(observation, use_bin_type=True)
    async with websockets.connect(
        uri,
        compression=None,
        max_size=None,
        ping_interval=None,
        open_timeout=timeout_s,
        close_timeout=min(5.0, timeout_s),
    ) as websocket:
        raw_metadata = await asyncio.wait_for(
            websocket.recv(), timeout=timeout_s
        )
        if isinstance(raw_metadata, str):
            raw_metadata = raw_metadata.encode("utf-8")
        metadata = msgpack.unpackb(raw_metadata, raw=False)

        await websocket.send(payload)
        raw_response = await asyncio.wait_for(
            websocket.recv(), timeout=timeout_s
        )
        if isinstance(raw_response, str):
            raise VLAProtocolError(
                f"VLA service returned a text error: {raw_response[:1000]}"
            )
        try:
            response = msgpack.unpackb(raw_response, raw=False)
        except msgpack.ExtraData as exc:
            response = exc.unpacked
    return metadata, response


def _websocket_request_sync(
    uri: str,
    observation: dict,
    timeout_s: float,
) -> tuple[dict, dict]:
    # Running the event loop in a short-lived worker makes the synchronous API
    # usable from notebooks and other processes that already own an asyncio loop.
    result: list[tuple[dict, dict]] = []
    error: list[BaseException] = []

    def run() -> None:
        try:
            result.append(
                asyncio.run(
                    _websocket_request_async(uri, observation, timeout_s)
                )
            )
        except BaseException as exc:
            error.append(exc)

    import threading

    thread = threading.Thread(target=run, name="wallx-vla-request", daemon=True)
    thread.start()
    thread.join(timeout=timeout_s * 2.0 + 10.0)
    if thread.is_alive():
        raise TimeoutError("VLA request worker did not stop after its deadline")
    if error:
        raise error[0]
    if not result:
        raise VLAProtocolError("VLA request produced no result")
    return result[0]


def infer_action_chunk(
    *,
    instruction: VlaInstruction,
    views: Mapping[str, Any],
    state: Mapping[str, Any],
    uri: str | None = None,
    request_id: str | None = None,
    timeout_s: float = 120.0,
    image_quality: int = 90,
    skip_first_step: bool = True,
    max_action_steps: int | None = 256,
    transport: Callable[[str, dict, float], Any] | None = None,
) -> dict:
    instruction = normalize_vla_instruction(instruction)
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

    normalized_views, view_info = normalize_views(
        views, image_quality=image_quality
    )
    normalized_state = normalize_vla_state(state)
    observation = {
        "state": normalized_state,
        "views": normalized_views,
        "instruction": instruction,
        "infer_mode": VLA_INFER_MODE,
    }

    started = time.perf_counter()
    if transport is None:
        metadata, response = _websocket_request_sync(
            uri, observation, timeout_s
        )
    else:
        transported = transport(uri, observation, timeout_s)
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
    actions = response_to_actions(
        response,
        skip_first_step=skip_first_step,
        max_action_steps=max_action_steps,
    )
    return {
        "ok": True,
        "request_id": request_id,
        "instruction": instruction,
        "infer_mode": VLA_INFER_MODE,
        "uri": uri,
        "roundtrip_ms": roundtrip_ms,
        "action_count": len(actions),
        "actions": actions,
        "state": normalized_state,
        "views": view_info,
        "metadata": _jsonable(metadata),
        "server_timing": _jsonable(response.get("server_timing", {})),
        "response": _jsonable(response),
    }


__all__ = [
    "VlaInstruction",
    "VLAProtocolError",
    "VLA_INFER_MODE",
    "infer_action_chunk",
    "normalize_vla_instruction",
    "normalize_views",
    "normalize_vla_state",
    "response_to_actions",
    "vla_execution_label",
]
