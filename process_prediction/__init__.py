import numpy as np


def process_prediction(reply, expected_embodiment):
    if "error" in reply:
        return reply
    if reply.get("embodiment") != expected_embodiment:
        raise ValueError("embodiment mismatch")
    gripper_max = {
        "quanta_x1_pro": 1.526,
        "quanta_x1_pro/gripper-g": 1.526,
        "quanta_x1_pro/gripper-h": 4.6,
        "teletwin_desktop/gripper-g": 1.526,
        "teletwin_desktop/gripper-h": 4.6,
    }[expected_embodiment]
    for arm in ("left_ee", "right_ee"):
        block = reply["actions"][arm]
        for key, shape in (("position", (32, 3)), ("rotation_rpy", (32, 3)), ("gripper", (32,))):
            value = np.asarray(block[key], dtype=float)
            if value.shape != shape or not np.isfinite(value).all():
                raise ValueError(f"invalid actions: {arm}.{key}")
            if key == "gripper" and ((value < 0).any() or (value > gripper_max).any()):
                raise ValueError(f"gripper out of range: {arm}.{key}")
    return reply
