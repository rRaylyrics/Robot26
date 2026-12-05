#!/usr/bin/env python3
"""无机器人后端（MockBackend）：无 ROS/NumPy/GPU 依赖，供测试与离线演练。

从 motion/backend.py（2026-09 拆分）平移，行为零变化。数据形状全部来自 core，因此本模块在最小镜像里也能 import——这正是测试依赖它的原因。"""

import collections
import json
import math
import os
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol, Sequence

from .core import (ArmStateData, EncodedImageData, RobotObservationData,
                   RobotRgbObservationData, RobotStateData, _float_list,
                   _obs_timestamp_source)

class MockBackend:
    """Deterministic in-memory backend for development and CI."""

    name = "mock"

    def __init__(
        self,
        *,
        left_pose: Sequence[float] = (0, 0, 0, 0, 0, 0, 1),
        right_pose: Sequence[float] = (0, 0, 0, 0, 0, 0, 1),
        left_gripper: float = 3.9,
        right_gripper: float = 3.9,
        fail_at_command: int | None = None,
        state_transform: Callable[[RobotStateData], RobotStateData] | None = None,
    ):
        self._lock = threading.RLock()
        self._left_pose = _float_list(left_pose)
        self._right_pose = _float_list(right_pose)
        self._left_gripper = float(left_gripper)
        self._right_gripper = float(right_gripper)
        self._fail_at_command = fail_at_command
        self._state_transform = state_transform
        self.command_count = 0
        self.arm_command_count = 0
        self.gripper_command_count = 0
        self.arm_commands: list[tuple[list[float], list[float]]] = []
        self.gripper_commands: list[tuple[float, float]] = []
        self._last_commanded_left_gripper: float | None = None
        self._last_commanded_right_gripper: float | None = None
        self.control_active = False
        self.control_client_id = ""
        self.closed = False
        self.gripper_zero_calls: list[dict] = []
        self.gripper_zero_error: Exception | None = None

    def publish_arm_end_pose_sync(self, left_pose, right_pose) -> int:
        self.send_arm_end_pose(left_pose, right_pose)
        return int(time.time() * 1000)

    def begin_control(self, client_id: str) -> None:
        with self._lock:
            if self.closed:
                raise RuntimeError("mock backend is closed")
            if self.control_active:
                raise RuntimeError("mock control is already active")
            self.control_active = True
            self.control_client_id = client_id

    def end_control(self, reason: str = "", *, keep_session: bool | None = None) -> None:
        del reason, keep_session
        with self._lock:
            self.control_active = False
            self.control_client_id = ""

    def get_state(self) -> RobotStateData:
        with self._lock:
            state = RobotStateData(
                timestamp_unix_ms=int(time.time() * 1000),
                backend=self.name,
                left=ArmStateData(
                    end_pose=list(self._left_pose),
                    gripper=self._left_gripper,
                    joints_pos=[0.0] * 6,
                    joints_vel=[0.0] * 6,
                    joints_cur=[0.0] * 6,
                    wrench_local=[0.0] * 6,
                ),
                right=ArmStateData(
                    end_pose=list(self._right_pose),
                    gripper=self._right_gripper,
                    joints_pos=[0.0] * 6,
                    joints_vel=[0.0] * 6,
                    joints_cur=[0.0] * 6,
                    wrench_local=[0.0] * 6,
                ),
            )
            return self._state_transform(state) if self._state_transform else state

    def calibrate_gripper_zero(
        self,
        *,
        recal_timeout_s: float,
        min_run_s: float,
        close_position: float,
        close_band_rad: float,
    ) -> dict:
        """确定性假校准：两侧夹爪记为已到 close_position，读数恒在带内。

        ``gripper_zero_error`` 挂异常时抛它（上层失败路径测试用）。
        """
        with self._lock:
            self.gripper_zero_calls.append(
                {
                    "recal_timeout_s": float(recal_timeout_s),
                    "min_run_s": float(min_run_s),
                    "close_position": float(close_position),
                    "close_band_rad": float(close_band_rad),
                }
            )
            if self.gripper_zero_error is not None:
                raise self.gripper_zero_error
            self._left_gripper = float(close_position)
            self._right_gripper = float(close_position)
            result = {}
            for side in ("left", "right"):
                result[side] = {
                    "stop_position": float(close_position),
                    "stop_effort": 0.0,
                    "within_band": True,
                    "settled_position": float(close_position),
                }
            return result

    def get_obs(self, *, include_depth: bool = True) -> RobotObservationData:
        with self._lock:
            timestamp = int(time.time() * 1000)

            def image(data: bytes, image_format: str, frame_id: str):
                return EncodedImageData(
                    data=data,
                    format=image_format,
                    frame_id=frame_id,
                    timestamp_unix_ms=timestamp,
                )

            return RobotObservationData(
                timestamp_unix_ms=timestamp,
                camera_front=image(
                    b"mock-front-jpeg", "rgb8; jpeg compressed bgr8", "mock_front"
                ),
                camera_left=image(
                    b"mock-left-jpeg", "rgb8; jpeg compressed bgr8", "mock_left"
                ),
                camera_right=image(
                    b"mock-right-jpeg", "rgb8; jpeg compressed bgr8", "mock_right"
                ),
                depth=image(
                    b"mock-depth-png",
                    "16UC1; compressedDepth png",
                    "mock_depth",
                ) if include_depth else None,
            )

    def get_rgb_obs(self) -> RobotRgbObservationData:
        observation = self.get_obs()
        return RobotRgbObservationData(
            timestamp_unix_ms=observation.timestamp_unix_ms,
            camera_front=observation.camera_front,
            camera_left=observation.camera_left,
            camera_right=observation.camera_right,
        )

    def send_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
        left_gripper: float,
        right_gripper: float,
    ) -> None:
        with self._lock:
            self._before_command()
            self._set_arm_end_pose(left_pose, right_pose)
            self._set_grippers(left_gripper, right_gripper, force=False)

    def send_arm_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> None:
        with self._lock:
            self._before_command()
            self._set_arm_end_pose(left_pose, right_pose)

    def send_grippers(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool = False,
    ) -> None:
        with self._lock:
            self._before_command()
            self._set_grippers(left_gripper, right_gripper, force=force)

    def _before_command(self) -> None:
        if self.closed:
            raise RuntimeError("mock backend is closed")
        self.command_count += 1
        if (
            self._fail_at_command is not None
            and self.command_count == self._fail_at_command
        ):
            raise RuntimeError("injected mock command failure")

    def _set_arm_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> None:
        for name, pose in (("left", left_pose), ("right", right_pose)):
            if len(pose) != 7 or not all(math.isfinite(v) for v in pose):
                raise ValueError(f"invalid {name} pose")
        self._left_pose = _float_list(left_pose)
        self._right_pose = _float_list(right_pose)
        self.arm_command_count += 1
        self.arm_commands.append((list(self._left_pose), list(self._right_pose)))

    def _set_grippers(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool,
    ) -> None:
        left = float(left_gripper)
        right = float(right_gripper)
        left_unchanged = (
            self._last_commanded_left_gripper is not None
            and math.isclose(
                left,
                self._last_commanded_left_gripper,
                rel_tol=0.0,
                abs_tol=1e-6,
            )
        )
        right_unchanged = (
            self._last_commanded_right_gripper is not None
            and math.isclose(
                right,
                self._last_commanded_right_gripper,
                rel_tol=0.0,
                abs_tol=1e-6,
            )
        )
        if left_unchanged and right_unchanged and not force:
            return
        if not math.isfinite(left) or not math.isfinite(right):
            raise ValueError("invalid gripper command")
        self._left_gripper = left
        self._right_gripper = right
        self._last_commanded_left_gripper = left
        self._last_commanded_right_gripper = right
        self.gripper_command_count += 1
        self.gripper_commands.append((left, right))

    def close(self) -> None:
        with self._lock:
            self.closed = True
