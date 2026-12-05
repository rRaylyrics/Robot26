"""Align a VLA action chunk with the robot's current measured pose."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from .vla import VLAProtocolError, normalize_vla_state


_ARM_SLICES = {
    "left": (slice(0, 3), slice(3, 6)),
    "right": (slice(7, 10), slice(10, 13)),
}


def _normalize_action(action: Sequence[float], index: int) -> list[float]:
    try:
        values = [float(value) for value in action]
    except (TypeError, ValueError) as exc:
        raise VLAProtocolError(
            f"action chunk step {index} must be a numeric vector"
        ) from exc
    if len(values) != 14:
        raise VLAProtocolError(
            f"action chunk step {index} has {len(values)} values; expected 14"
        )
    if not all(math.isfinite(value) for value in values):
        raise VLAProtocolError(
            f"action chunk step {index} contains non-finite values"
        )
    return values


def _state_action(state: Mapping[str, Any]) -> list[float]:
    normalized = normalize_vla_state(state)
    return [
        *normalized["follow1_pos"],
        *normalized["follow2_pos"],
    ]


def _angle_delta(a: float, b: float) -> float:
    """Return the shortest signed angular distance from b to a."""
    return math.atan2(math.sin(a - b), math.cos(a - b))


def trim_action_chunk_to_current_pose(
    actions: Sequence[Sequence[float]],
    current_state: Mapping[str, Any],
    *,
    arms: Sequence[str] = ("left", "right"),
    orientation_weight_m_per_rad: float = 0.1,
) -> tuple[list[list[float]], dict[str, Any]]:
    """Discard actions before the step closest to the current measured pose.

    The score combines Cartesian position error with wrapped Euler-angle error:

    ``sqrt(position_error² + (orientation_weight * rotation_error)²)``.

    Gripper values are intentionally excluded because they are not part of the
    end-effector pose. The closest step itself is retained.
    """
    if not isinstance(actions, Sequence) or isinstance(
        actions, (str, bytes, bytearray)
    ):
        raise VLAProtocolError("action chunk must be a sequence")
    normalized_actions = [
        _normalize_action(action, index)
        for index, action in enumerate(actions)
    ]
    if not normalized_actions:
        raise VLAProtocolError("action chunk is empty")

    selected_arms = tuple(dict.fromkeys(str(arm).strip().lower() for arm in arms))
    if not selected_arms:
        raise VLAProtocolError("at least one arm is required for alignment")
    unknown = sorted(set(selected_arms) - set(_ARM_SLICES))
    if unknown:
        raise VLAProtocolError(
            f"unknown alignment arm(s): {', '.join(unknown)}"
        )

    weight = float(orientation_weight_m_per_rad)
    if not math.isfinite(weight) or weight < 0.0:
        raise VLAProtocolError(
            "orientation_weight_m_per_rad must be finite and non-negative"
        )

    measured = _state_action(current_state)
    closest_index = 0
    closest_score = math.inf
    closest_position_error = math.inf
    closest_orientation_error = math.inf

    for index, action in enumerate(normalized_actions):
        position_sq = 0.0
        orientation_sq = 0.0
        for arm in selected_arms:
            position_slice, orientation_slice = _ARM_SLICES[arm]
            position_sq += sum(
                (predicted - current) ** 2
                for predicted, current in zip(
                    action[position_slice],
                    measured[position_slice],
                )
            )
            orientation_sq += sum(
                _angle_delta(predicted, current) ** 2
                for predicted, current in zip(
                    action[orientation_slice],
                    measured[orientation_slice],
                )
            )
        position_error = math.sqrt(position_sq)
        orientation_error = math.sqrt(orientation_sq)
        score = math.sqrt(
            position_sq + (weight * orientation_error) ** 2
        )
        if score < closest_score:
            closest_index = index
            closest_score = score
            closest_position_error = position_error
            closest_orientation_error = orientation_error

    trimmed = normalized_actions[closest_index:]
    report = {
        "enabled": True,
        "arms": list(selected_arms),
        "original_action_count": len(normalized_actions),
        "start_index": closest_index,
        "discarded_action_count": closest_index,
        "remaining_action_count": len(trimmed),
        "closest_score": closest_score,
        "closest_position_error_m": closest_position_error,
        "closest_orientation_error_rad": closest_orientation_error,
        "orientation_weight_m_per_rad": weight,
    }
    return trimmed, report


__all__ = ["trim_action_chunk_to_current_pose"]
