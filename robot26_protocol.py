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
# One queued plan answers the robot's observations without a language-model turn per chunk.
# 16 chunks is about 18 seconds of continuous motion, inside one tool-call budget.
MAX_PLAN_CHUNKS = 16
MAX_PLAN_SETTLE_CHUNKS = 4
MAX_PLAN_TRANSLATION_MM = 240
MAX_PLAN_ROTATION_DEG = 60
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

    def previews(self, max_px=768, quality=85):
        frames = {}
        for name, raw in self.images.items():
            try:
                with Image.open(BytesIO(raw), formats=("JPEG",)) as image:
                    if image.width * image.height > 16_777_216:
                        raise ProtocolError(f"JPEG from {name} exceeds the camera size limit.")
                    image.draft("RGB", (max_px, max_px))
                    image.thumbnail((max_px, max_px))
                    preview = BytesIO()
                    image.convert("RGB").save(preview, "JPEG", quality=quality, optimize=True)
                    frames[name] = preview.getvalue()
            except (OSError, Image.DecompressionBombError) as exc:
                raise ProtocolError(f"Could not decode the JPEG from {name}.") from exc
        return frames


def increment_arrays(translation_mm, rotation_deg, gripper_delta):
    """Validate one chunk's signed increment and return it as finite numeric arrays."""
    translation = number_array(translation_mm, (3,), "translation_mm")
    rotation = number_array(rotation_deg, (3,), "rotation_deg")
    gripper = float(number_array(gripper_delta, (), "gripper_delta"))
    if hypot(*translation) > MAX_TRANSLATION_MM:
        raise ProtocolError(f"Translation magnitude exceeds {MAX_TRANSLATION_MM:g} mm.")
    if hypot(*rotation) > MAX_ROTATION_DEG:
        raise ProtocolError(f"RPY increment magnitude exceeds {MAX_ROTATION_DEG:g} degrees.")
    if abs(gripper) > MAX_GRIPPER_DELTA:
        raise ProtocolError(f"Gripper increment exceeds {MAX_GRIPPER_DELTA:g}.")
    return translation, rotation, gripper


def hold_actions(embodiment, state):
    """One chunk that keeps both arms and both grippers where they were measured."""
    limit = GRIPPER_LIMIT[embodiment]
    actions = {}
    for name in ARMS:
        measured = state[name]
        gripper = measured["gripper"]
        if not -GRIPPER_TOLERANCE <= gripper <= limit + GRIPPER_TOLERANCE:
            raise ProtocolError(f"Measured {name}.gripper is outside its operating range.")
        held = {**measured, "gripper": min(limit, max(0.0, gripper))}
        actions[name] = {
            key: np.repeat(np.asarray([value], dtype=float), HORIZON, axis=0)
            for key, value in held.items()
        }
    return pack({"embodiment": embodiment, "actions": actions}), {"hold": True}


def plan_specs(steps, settle_chunks=0):
    """Expand blueprint steps into the ordered chunks the bridge answers one by one.

    Each step repeats its bounded increment ``chunks`` times; every chunk starts from the
    pose measured for its own observation, so repeating an increment is closed-loop at
    chunk boundaries rather than one long open-loop extrapolation.
    """
    if not steps:
        raise ProtocolError("Provide at least one motion step.")
    if not 0 <= settle_chunks <= MAX_PLAN_SETTLE_CHUNKS:
        raise ProtocolError(f"settle_chunks must be between 0 and {MAX_PLAN_SETTLE_CHUNKS}.")
    specs = []
    total_mm = 0.0
    total_deg = 0.0
    chunks_total = 0
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise ProtocolError(f"Step {index} must be a map.")
        if step.get("arm") not in ARMS:
            raise ProtocolError(f"Step {index} arm must be left_ee or right_ee.")
        translation, rotation, gripper = increment_arrays(
            step.get("translation_mm", (0, 0, 0)),
            step.get("rotation_deg", (0, 0, 0)),
            step.get("gripper_delta", 0),
        )
        if not (translation.any() or rotation.any() or gripper):
            raise ProtocolError(f"Step {index} would make no change.")
        chunks = step.get("chunks", 1)
        if not isinstance(chunks, int) or isinstance(chunks, bool):
            raise ProtocolError(f"Step {index} chunks must be an integer.")
        if not 1 <= chunks <= MAX_PLAN_CHUNKS:
            raise ProtocolError(f"Step {index} chunks must be between 1 and {MAX_PLAN_CHUNKS}.")
        chunks_total += chunks
        total_mm += hypot(*translation) * chunks
        total_deg += hypot(*rotation) * chunks
        if chunks_total + settle_chunks > MAX_PLAN_CHUNKS:
            raise ProtocolError(f"A plan may contain at most {MAX_PLAN_CHUNKS} chunks in total.")
        specs.extend(
            {
                "arm": step["arm"],
                "translation_mm": translation.tolist(),
                "rotation_deg": rotation.tolist(),
                "gripper_delta": float(gripper),
            }
            for _ in range(chunks)
        )
    if total_mm > MAX_PLAN_TRANSLATION_MM:
        raise ProtocolError(
            f"Total planned translation is {total_mm:.1f} mm; at most {MAX_PLAN_TRANSLATION_MM:g} mm per call."
        )
    if total_deg > MAX_PLAN_ROTATION_DEG:
        raise ProtocolError(
            f"Total planned rotation is {total_deg:.1f} deg; at most {MAX_PLAN_ROTATION_DEG:g} deg per call."
        )
    specs.extend({"hold": True} for _ in range(settle_chunks))
    return specs


def arm_increment(embodiment, state, arm, translation_mm, rotation_deg, gripper_delta):
    """Build one 32-frame absolute trajectory from a measured pose and a bounded increment."""
    if arm not in ARMS:
        raise ProtocolError("Arm must be left_ee or right_ee.")
    translation, rotation, gripper = increment_arrays(translation_mm, rotation_deg, gripper_delta)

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
