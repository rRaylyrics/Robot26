"""MCP-internal client for the remote MoveIt collision gRPC service."""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Iterable, Sequence
from typing import Any

import grpc

from . import collision_service_pb2 as pb
from . import collision_service_pb2_grpc as pbg


_addr = os.environ.get("COLLISION_GRPC_ADDR", "localhost:50055")
_channel = None
_stub = None
_lock = threading.Lock()
_ARM_JOINTS = 6
_DEFAULT_GROUP = "both_arms"
_CHANNEL_OPTS = [
    ("grpc.max_send_message_length", 32 * 1024 * 1024),
    ("grpc.max_receive_message_length", 32 * 1024 * 1024),
]


class CollisionRpcError(RuntimeError):
    """Raised for invalid requests or collision-service errors."""


def set_address(addr: str) -> None:
    """Point the module client at another host and reset its channel."""
    global _addr, _channel, _stub
    with _lock:
        _addr = addr
        if _channel is not None:
            _channel.close()
        _channel = None
        _stub = None


def _get_stub() -> pbg.CollisionServiceStub:
    global _channel, _stub
    if _stub is not None:
        return _stub
    with _lock:
        if _stub is None:
            _channel = grpc.insecure_channel(_addr, options=_CHANNEL_OPTS)
            _stub = pbg.CollisionServiceStub(_channel)
    return _stub


def _arm_values(values: Sequence[float] | None, name: str) -> list[float]:
    if values is None:
        return []
    result = [float(value) for value in values]
    if len(result) != _ARM_JOINTS:
        raise CollisionRpcError(
            f"{name} needs exactly {_ARM_JOINTS} joint values, got {len(result)}"
        )
    if not all(math.isfinite(value) for value in result):
        raise CollisionRpcError(f"{name} contains non-finite joint values")
    return result


def _make_positions(
    left_arm: Sequence[float] | None,
    right_arm: Sequence[float] | None,
    left_gripper: float | None,
    right_gripper: float | None,
) -> pb.JointPositions:
    message = pb.JointPositions()
    message.left_arm.extend(_arm_values(left_arm, "left_arm"))
    message.right_arm.extend(_arm_values(right_arm, "right_arm"))
    if left_gripper is not None:
        message.left_gripper = float(left_gripper)
    if right_gripper is not None:
        message.right_gripper = float(right_gripper)
    if not message.left_arm and not message.right_arm:
        raise CollisionRpcError("at least one arm's joint values are required")
    return message


def _positions_dict(state: pb.JointPositions) -> dict[str, Any]:
    result: dict[str, Any] = {
        "left_arm": [float(value) for value in state.left_arm],
        "right_arm": [float(value) for value in state.right_arm],
    }
    if state.HasField("left_gripper"):
        result["left_gripper"] = float(state.left_gripper)
    if state.HasField("right_gripper"):
        result["right_gripper"] = float(state.right_gripper)
    return result


def _contacts(values) -> list[dict[str, str]]:
    return [
        {"body_1": contact.body_1, "body_2": contact.body_2}
        for contact in values
    ]


def check_state(
    left_arm: Sequence[float] | None = None,
    right_arm: Sequence[float] | None = None,
    *,
    left_gripper: float | None = None,
    right_gripper: float | None = None,
    group_name: str = _DEFAULT_GROUP,
    timeout_s: float | None = None,
    visualize: bool = False,
) -> dict[str, Any]:
    """Check one joint configuration for robot/environment collision."""
    positions = _make_positions(
        left_arm, right_arm, left_gripper, right_gripper
    )
    response = _get_stub().CheckState(
        pb.CheckStateRequest(
            state=positions,
            group_name=group_name.strip(),
            visualize=bool(visualize),
        ),
        timeout=timeout_s,
    )
    if response.error:
        raise CollisionRpcError(f"server error: {response.error}")
    return {
        "valid": bool(response.valid),
        "contacts": _contacts(response.contacts),
        "group_name": response.group_name,
        "joints": _positions_dict(positions),
        "inference_ms": float(response.inference_ms),
    }


def check_trajectory(
    states: Iterable[Any],
    *,
    group_name: str = _DEFAULT_GROUP,
    check_all: bool = False,
    timeout_s: float | None = None,
    visualize: bool = False,
) -> dict[str, Any]:
    """Check ordered joint states, stopping at the first collision by default."""
    points: list[pb.JointPositions] = []
    for index, state in enumerate(states):
        if not isinstance(state, dict):
            raise CollisionRpcError(
                f"trajectory point {index} must be a mapping, "
                f"got {type(state).__name__}"
            )
        points.append(
            _make_positions(
                state.get("left_arm"),
                state.get("right_arm"),
                state.get("left_gripper"),
                state.get("right_gripper"),
            )
        )
    if not points:
        raise CollisionRpcError("states must not be empty")
    response = _get_stub().CheckTrajectory(
        pb.CheckTrajectoryRequest(
            states=points,
            group_name=group_name.strip(),
            check_all=bool(check_all),
            visualize=bool(visualize),
        ),
        timeout=timeout_s,
    )
    if response.error:
        raise CollisionRpcError(f"server error: {response.error}")
    return {
        "valid": bool(response.valid),
        "point_valid": [bool(value) for value in response.point_valid],
        "first_invalid_index": int(response.first_invalid_index),
        "first_invalid_contacts": _contacts(response.first_invalid_contacts),
        "points_checked": int(response.points_checked),
        "group_name": group_name.strip() or _DEFAULT_GROUP,
        "inference_ms": float(response.inference_ms),
    }


def get_model_info(timeout_s: float | None = None) -> dict[str, Any]:
    """Read model metadata for internal diagnostics."""
    response = _get_stub().GetModelInfo(pb.ModelInfoRequest(), timeout=timeout_s)
    if response.error:
        raise CollisionRpcError(f"server error: {response.error}")
    return {
        "robot_name": response.robot_name,
        "groups": list(response.groups),
        "joint_names": list(response.joint_names),
        "environment_links": list(response.environment_links),
    }


def health(timeout_s: float | None = None) -> dict[str, Any]:
    """Return collision-service and move_group readiness."""
    response = _get_stub().Health(pb.HealthRequest(), timeout=timeout_s)
    return {
        "healthy": bool(response.healthy),
        "version": response.version,
        "move_group_ready": bool(response.move_group_ready),
    }


def close() -> None:
    """Close the module-level gRPC channel."""
    global _channel, _stub
    with _lock:
        if _channel is not None:
            _channel.close()
        _channel = None
        _stub = None


__all__ = [
    "CollisionRpcError",
    "set_address",
    "check_state",
    "check_trajectory",
    "get_model_info",
    "health",
    "close",
]
