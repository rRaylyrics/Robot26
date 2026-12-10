import base64
from dataclasses import dataclass
import json
import re

import numpy as np

from .qwen_vision import QwenError


CAMERA_NAMES = {"front": "正面相机", "left_wrist": "左腕相机", "right_wrist": "右腕相机"}
ARMS = ("left_ee", "right_ee")


def camera_inputs(observation):
    images = observation.get("images")
    if not isinstance(images, dict):
        return {}
    available = {}
    for name in CAMERA_NAMES:
        frame = images.get(name)
        if isinstance(frame, str):
            try:
                frame = base64.b64decode(frame, validate=True)
            except ValueError:
                continue
        if not isinstance(frame, bytes):
            continue
        if frame.startswith(b"\xff\xd8"):
            available[name] = ("image/jpeg", frame)
        elif frame.startswith(b"\x89PNG\r\n\x1a\n"):
            available[name] = ("image/png", frame)
    return available


def state_value(value):
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Unsupported state value: {type(value).__name__}")


def encode_context(context):
    try:
        return json.dumps(context, default=state_value, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError):
        raise QwenError("当前观测包含无法解析的实测状态。") from None


def read_json_object(text):
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text.strip(), flags=re.DOTALL | re.IGNORECASE)
    try:
        result = json.loads(fenced.group(1) if fenced else text)
    except ValueError:
        raise QwenError("千问未返回有效的 JSON 对象。") from None
    if not isinstance(result, dict):
        raise QwenError("千问必须返回一个 JSON 对象。")
    return result


@dataclass(frozen=True)
class Observation:
    number: int
    state: dict
    images: dict

    @classmethod
    def from_payload(cls, payload, number):
        observation = payload.get("observation")
        if not isinstance(observation, dict):
            return cls(number, {}, {})
        state = observation.get("state")
        return cls(number, state if isinstance(state, dict) else {}, camera_inputs(observation))

    def has_measured_arms(self):
        for name in ARMS:
            arm = self.state.get(name)
            if not isinstance(arm, dict):
                return False
            for key, shape in (("position", (3,)), ("rotation_rpy", (3,)), ("gripper", ())):
                try:
                    values = np.asarray(arm.get(key), dtype=float)
                except (ValueError, TypeError):
                    return False
                if values.shape != shape or not np.isfinite(values).all():
                    return False
        return True
