"""The public_v2 synchronous robot protocol and local arm trajectory generation."""

import base64
from dataclasses import dataclass
from io import BytesIO
from math import hypot

import msgpack
import msgpack_numpy
import numpy as np
from PIL import Image


MAX_FRAME_SIZE = 64 * 1024 * 1024
HORIZON = 32
# Keyboard Teleop Pro's nominal axis rates over one 1.12-second chunk.
MAX_TRANSLATION_MM = 39.2
MAX_ROTATION_DEG = 11.2
MAX_GRIPPER_DELTA = 0.616
GRIPPER_TOLERANCE = 0.01
_TIME = np.clip(np.arange(HORIZON, dtype=float) / 24, 0, 1)
_PROGRESS = _TIME**2 * (3 - 2 * _TIME)
CAMERAS = ("front", "left_wrist", "right_wrist")
ARMS = ("left_ee", "right_ee")
GRIPPER_LIMIT = {
    "quanta_x1_pro": 1.526,
    "quanta_x1_pro/gripper-g": 1.526,
    "quanta_x1_pro/gripper-h": 4.6,
    "teletwin_desktop/gripper-g": 1.526,
    "teletwin_desktop/gripper-h": 4.6,
}
RTC_FIELDS = ("prev_action_chunk", "inference_delay", "execution_horizon", "rtc_params")


class ProtocolError(ValueError):
    """A protocol failure with a message that can be shared with the operator."""


def decode_numeric_array(value):
    # msgpack_numpy's object-dtype format loads pickles. Only accept numeric arrays.
    if b"nd" in value:
        dtype = value.get(b"type")
        if (
            not isinstance(dtype, (str, bytes))
            or value.get(b"kind", b"") != b""
            or np.dtype(dtype).kind not in "biuf"
        ):
            raise ProtocolError("MessagePack NumPy fields must use a plain numeric dtype.")
    if b"complex" in value:
        raise ProtocolError("Complex NumPy fields are not supported.")
    return msgpack_numpy.decode(value)


def unpack(frame):
    if not isinstance(frame, bytes):
        raise ProtocolError("Expected a binary MessagePack frame.")
    try:
        message = msgpack.unpackb(frame, raw=False, object_hook=decode_numeric_array)
    except ProtocolError:
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        raise ProtocolError("Invalid MessagePack frame.") from exc
    if not isinstance(message, dict):
        raise ProtocolError("Expected a MessagePack map.")
    return message


def pack(message):
    return msgpack.packb(message, use_bin_type=True, default=msgpack_numpy.encode)


def number_array(value, shape, label):
    try:
        values = np.asarray(value)
        if shape == () and values.shape == (1,):
            values = values.reshape(())
        if values.shape == shape and values.dtype.kind in "iuf" and np.isfinite(values).all():
            return values
    except (ValueError, TypeError, OverflowError):
        pass
    raise ProtocolError(f"{label} must contain finite numbers with shape {shape}.")


def read_arms(data):
    if not isinstance(data, dict):
        raise ProtocolError("Expected a map with both arms.")
    arms = {}
    for name in ARMS:
        arm = data.get(name)
        if not isinstance(arm, dict):
            raise ProtocolError(f"Missing {name}.")
        arms[name] = {
            key: number_array(arm.get(key), shape, f"{name}.{key}")
            for key, shape in (
                ("position", (3,)),
                ("rotation_rpy", (3,)),
                ("gripper", ()),
            )
        }
    return arms


@dataclass(frozen=True)
class Observation:
    state: dict
    images: dict

    @classmethod
    def read(cls, frame, expected_embodiment):
        request = unpack(frame)
        if request.get("embodiment") != expected_embodiment:
            raise ProtocolError(f"Robot Client must use embodiment {expected_embodiment}.")
        if request.get("normalization") != "provided":
            raise ProtocolError("Robot Client must use normalization=provided.")
        if request.get("use_rtc", False) is not False or any(key in request for key in RTC_FIELDS):
            raise ProtocolError("Robot Client must use synchronous inference.")
        observation = request.get("observation")
        if not isinstance(observation, dict) or not isinstance(observation.get("images"), dict):
            raise ProtocolError("Robot Client did not send observation.images.")
        images = {}
        for camera in CAMERAS:
            jpeg = observation["images"].get(camera)
            if isinstance(jpeg, str):
                try:
                    jpeg = base64.b64decode(jpeg, validate=True)
                except ValueError as exc:
                    raise ProtocolError(f"Invalid base64 from {camera}.") from exc
            if not isinstance(jpeg, bytes) or not jpeg.startswith(b"\xff\xd8"):
                raise ProtocolError(f"Missing or invalid JPEG from {camera}.")
            images[camera] = jpeg

        measured = observation.get("state")
        state = {
            arm: {key: value.tolist() for key, value in fields.items()}
            for arm, fields in read_arms(measured).items()
        }
        for key, shape in (("head_pose", (2,)), ("lift", ()), ("car_pose", (3,))):
            if key in measured:
                state[key] = number_array(measured[key], shape, f"state.{key}").tolist()
        return cls(state, images)

    def previews(self):
        frames = {}
        for name, raw in self.images.items():
            try:
                with Image.open(BytesIO(raw), formats=("JPEG",)) as image:
                    if image.width * image.height > 16_777_216:
                        raise ProtocolError(f"JPEG from {name} exceeds the camera size limit.")
                    image.draft("RGB", (768, 768))
                    image.thumbnail((768, 768))
                    preview = BytesIO()
                    image.convert("RGB").save(preview, "JPEG", quality=85)
                    frames[name] = preview.getvalue()
            except (OSError, Image.DecompressionBombError) as exc:
                raise ProtocolError(f"Could not decode the JPEG from {name}.") from exc
        return frames


def arm_increment(embodiment, state, arm, translation_mm, rotation_deg, gripper_delta):
    """Build one 32-frame absolute trajectory from a measured pose and a bounded increment."""
    if arm not in ARMS:
        raise ProtocolError("Arm must be left_ee or right_ee.")
    translation = number_array(translation_mm, (3,), "translation_mm")
    rotation = number_array(rotation_deg, (3,), "rotation_deg")
    gripper = float(number_array(gripper_delta, (), "gripper_delta"))
    if hypot(*translation) > MAX_TRANSLATION_MM:
        raise ProtocolError(f"Translation magnitude exceeds {MAX_TRANSLATION_MM:g} mm.")
    if hypot(*rotation) > MAX_ROTATION_DEG:
        raise ProtocolError(f"RPY increment magnitude exceeds {MAX_ROTATION_DEG:g} degrees.")
    if abs(gripper) > MAX_GRIPPER_DELTA:
        raise ProtocolError(f"Gripper increment exceeds {MAX_GRIPPER_DELTA:g}.")

    limit = GRIPPER_LIMIT[embodiment]
    actions = {}
    for name in ARMS:
        measured = state[name]
        measured_gripper = measured["gripper"]
        if not -GRIPPER_TOLERANCE <= measured_gripper <= limit + GRIPPER_TOLERANCE:
            raise ProtocolError(f"Measured {name}.gripper is outside its operating range.")
        hold = {**measured, "gripper": min(limit, max(0.0, measured_gripper))}
        actions[name] = {
            key: np.repeat(np.asarray([value], dtype=float), HORIZON, axis=0)
            for key, value in hold.items()
        }

    moving = actions[arm]
    start_gripper = float(moving["gripper"][0])
    target_gripper = min(limit, max(0.0, start_gripper + gripper))
    applied_gripper = target_gripper - start_gripper
    if not (translation.any() or rotation.any() or applied_gripper):
        raise ProtocolError("The motion would make no change. Provide a reachable nonzero increment.")

    moving["position"] += _PROGRESS[:, None] * (translation / 1000)
    moving["rotation_rpy"] += _PROGRESS[:, None] * np.deg2rad(rotation)
    moving["gripper"] += _PROGRESS * applied_gripper
    motion = {
        "arm": arm,
        "translation_mm": translation.tolist(),
        "rotation_deg": rotation.tolist(),
        "gripper_delta": applied_gripper,
        "gripper_target": target_gripper,
    }
    return pack({"embodiment": embodiment, "actions": actions}), motion
