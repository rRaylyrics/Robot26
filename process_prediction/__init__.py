import numpy as np

from harness_protocol import ProtocolError


def process_prediction(reply, expected_embodiment):
    if "error" in reply:
        return reply
    if reply.get("embodiment") != expected_embodiment:
        raise ProtocolError("embodiment mismatch")
    gripper_max = {
        "quanta_x1_pro": 1.526,
        "quanta_x1_pro/gripper-g": 1.526,
        "quanta_x1_pro/gripper-h": 4.6,
        "teletwin_desktop/gripper-g": 1.526,
        "teletwin_desktop/gripper-h": 4.6,
    }.get(expected_embodiment)
    if gripper_max is None:
        raise ProtocolError("unsupported Client embodiment")
    for arm in ("left_ee", "right_ee"):
        block = reply["actions"][arm]
        for key, shape in (("position", (32, 3)), ("rotation_rpy", (32, 3)), ("gripper", (32,))):
            value = np.asarray(block[key], dtype=float)
            if value.shape != shape or not np.isfinite(value).all():
                raise ProtocolError(
                    f"invalid actions: {arm}.{key}, expected finite values with shape {shape}, got {value.shape}"
                )
            if key == "gripper" and ((value < 0).any() or (value > gripper_max).any()):
                raise ProtocolError(
                    f"gripper out of range: {arm}.{key}, got [{value.min():.9g}, {value.max():.9g}], "
                    f"expected [0, {gripper_max}]"
                )
    return reply
