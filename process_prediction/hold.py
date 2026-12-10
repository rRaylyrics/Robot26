"""Build a fixed target for the synchronous EX001 Client during a handoff."""

import numpy as np

from . import process_prediction


def hold_prediction(embodiment, state, last_grippers):
    actions = {}
    for name in ("left_ee", "right_ee"):
        arm = state.get(name)
        if not isinstance(arm, dict):
            raise ValueError("Holding requires measured state for both arms")
        gripper = arm.get("gripper") if last_grippers is None else last_grippers[name]
        actions[name] = {
            "position": [np.asarray(arm.get("position"), dtype=float).tolist()] * 32,
            "rotation_rpy": [np.asarray(arm.get("rotation_rpy"), dtype=float).tolist()] * 32,
            "gripper": [float(gripper)] * 32,
        }
    return process_prediction({"embodiment": embodiment, "actions": actions}, embodiment)
