"""Offline tests for matching a VLA chunk to the measured robot pose."""

from __future__ import annotations

import math
import sys
from pathlib import Path


CLIENT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT_ROOT / "src"))

from robot_toolset_mcp.action_chunk_alignment import (  # noqa: E402
    trim_action_chunk_to_current_pose,
)


def _action(left_x: float, right_x: float, yaw: float = 0.0) -> list[float]:
    return [
        left_x, 0, 0, 0, 0, yaw, 0.0,
        right_x, 0, 0, 0, 0, yaw, 0.0,
    ]


def _state(left_x: float, right_x: float, yaw: float = 0.0) -> dict:
    half = yaw / 2.0
    quaternion = [0.0, 0.0, math.sin(half), math.cos(half)]
    return {
        "left": {
            "end_pose": [left_x, 0, 0, *quaternion],
            "gripper": 3.9,
        },
        "right": {
            "end_pose": [right_x, 0, 0, *quaternion],
            "gripper": 3.9,
        },
    }


def main() -> None:
    actions = [
        _action(0.00, 0.00),
        _action(0.04, -0.04),
        _action(0.05, -0.05),
        _action(0.06, -0.06),
    ]
    trimmed, report = trim_action_chunk_to_current_pose(
        actions,
        _state(0.052, -0.052),
    )
    assert report["start_index"] == 2
    assert report["discarded_action_count"] == 2
    assert report["remaining_action_count"] == 2
    assert trimmed == actions[2:]

    # Euler angles close across the -pi/+pi boundary must remain close.
    wrapped, wrapped_report = trim_action_chunk_to_current_pose(
        [
            _action(0.0, 0.0, math.pi - 0.01),
            _action(0.0, 0.0, 0.0),
        ],
        _state(0.0, 0.0, -math.pi + 0.01),
    )
    assert wrapped_report["start_index"] == 0
    assert len(wrapped) == 2
    assert wrapped_report["closest_orientation_error_rad"] < 0.04

    # Gripper differences do not affect pose matching.
    gripper_actions = [
        _action(0.0, 0.0),
        _action(0.01, 0.01),
    ]
    gripper_actions[0][6] = gripper_actions[0][13] = -0.1
    gripper_actions[1][6] = gripper_actions[1][13] = 3.9
    _, gripper_report = trim_action_chunk_to_current_pose(
        gripper_actions,
        _state(0.0, 0.0),
    )
    assert gripper_report["start_index"] == 0

    print("VLA action chunk alignment tests passed")


if __name__ == "__main__":
    main()
