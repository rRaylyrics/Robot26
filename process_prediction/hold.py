"""Build a fixed target for the synchronous EX001 Client during a handoff."""

import numpy as np

from harness_protocol import ProtocolError

from . import process_prediction


GRIPPER_ZERO_TOLERANCE = 0.1


def hold_prediction(embodiment, state, last_grippers):
    actions = {}
    for name in ("left_ee", "right_ee"):
        arm = state.get(name)
        if not isinstance(arm, dict):
            raise ProtocolError("Holding requires measured state for both arms")
        if last_grippers is None:
            gripper = float(arm.get("gripper"))
            # A homed gripper can report a slightly negative measured position.
            if -GRIPPER_ZERO_TOLERANCE <= gripper < 0:
                gripper = 0.0
        else:
            gripper = float(last_grippers[name])
        actions[name] = {
            "position": [np.asarray(arm.get("position"), dtype=float).tolist()] * 32,
            "rotation_rpy": [np.asarray(arm.get("rotation_rpy"), dtype=float).tolist()] * 32,
            "gripper": [gripper] * 32,
        }
    return process_prediction({"embodiment": embodiment, "actions": actions}, embodiment)
