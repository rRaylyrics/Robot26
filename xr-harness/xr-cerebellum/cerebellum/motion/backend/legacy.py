#!/usr/bin/env python3
"""遗留 ROS2 后端（RobocontrolBackend）：回滚用，需要 rclpy 才可实例化。

从 motion/backend.py（2026-09 拆分）平移，行为零变化。默认生产后端是 VendorSdkBackend；本后端保留作为回滚路径，并把 ROS2 依赖隔离在此文件里，让不需要它的进程/测试不必碰 rclpy。"""

import collections
import json
import math
import os
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol, Sequence

from camera_hub import CameraFrame, Ros2CameraHub

from .core import (ArmStateData, EncodedImageData, RobotObservationData,
                   RobotRgbObservationData, RobotStateData,
                   _check_command_result, _float_list, _obs_timestamp_source,
                   _scalar)

class RobocontrolBackend:
    """Adapter for the SDK installed in ``robocontrol-env-1``."""

    name = "robocontrol"

    def __init__(self, mode_settle_s: float = 1.0):
        self._lock = threading.RLock()
        self._camera_lock = threading.Lock()
        self._robot = None
        self._last_left_gripper: float | None = None
        self._last_right_gripper: float | None = None
        try:
            from robocontrol.xrrobot import RobotAccessor

            robot = RobotAccessor().get_robot("desktop")
            if robot is None:
                raise RuntimeError("RobotAccessor returned None for desktop")
            left_mode = robot.left_arm.set_mode("end_pose")
            right_mode = robot.right_arm.set_mode("end_pose")
            if left_mode is False or right_mode is False:
                raise RuntimeError(
                    "failed to set end_pose mode: "
                    f"left={left_mode!r}, right={right_mode!r}"
                )
            self._robot = robot
            time.sleep(max(0.0, float(mode_settle_s)))
            # Force one complete read so startup fails before the port is exposed.
            self.get_state()
        except Exception:
            if self._robot is not None:
                self._robot.destroy()
                self._robot = None
            raise

    def begin_control(self, client_id: str) -> None:
        del client_id

    def end_control(self, reason: str = "") -> None:
        del reason

    @property
    def robot(self):
        if self._robot is None:
            raise RuntimeError("Robocontrol backend is closed")
        return self._robot

    @property
    def ros_node(self):
        return self.robot.node

    def _arm_state(self, arm, gripper) -> ArmStateData:
        return ArmStateData(
            end_pose=_float_list(arm.get_state_end_pose()),
            gripper=_scalar(gripper.get_state()),
            joints_pos=_float_list(arm.get_state_joints_pos()),
            joints_vel=_float_list(arm.get_state_joints_vel()),
            wrench_local=_float_list(
                arm.get_state_end_effort_wrench_local()
            ),
        )

    def get_state(self) -> RobotStateData:
        with self._lock:
            robot = self.robot
            return RobotStateData(
                timestamp_unix_ms=int(time.time() * 1000),
                backend=self.name,
                left=self._arm_state(robot.left_arm, robot.left_ee),
                right=self._arm_state(robot.right_arm, robot.right_ee),
                timestamp_source="read",
            )

    @staticmethod
    def _encoded_image(sensor, state_name: str) -> EncodedImageData:
        message = sensor.get_single_state(state_name)
        if message is None:
            raise RuntimeError(f"camera returned no {state_name} message")
        data = bytes(message.data)
        if not data:
            raise RuntimeError(f"camera returned empty {state_name} data")
        header = getattr(message, "header", None)
        stamp = getattr(header, "stamp", None)
        sec = int(getattr(stamp, "sec", 0))
        nanosec = int(getattr(stamp, "nanosec", 0))
        timestamp_unix_ms = sec * 1000 + nanosec // 1_000_000
        source = "header"
        if timestamp_unix_ms <= 0:
            # 时间对齐原则：头戳缺失的顶替必须留痕（fallback = 读取时刻）。
            timestamp_unix_ms = int(time.time() * 1000)
            source = "fallback"
        return EncodedImageData(
            data=data,
            format=str(getattr(message, "format", "")),
            frame_id=str(getattr(header, "frame_id", "")),
            timestamp_unix_ms=timestamp_unix_ms,
            timestamp_source=source,
        )

    def _get_rgb_obs_unlocked(self) -> RobotRgbObservationData:
        robot = self.robot
        camera_front = self._encoded_image(robot.head_camera, "rgb")
        camera_left = self._encoded_image(robot.left_camera, "rgb")
        camera_right = self._encoded_image(robot.right_camera, "rgb")
        return RobotRgbObservationData(
            timestamp_unix_ms=max(
                camera_front.timestamp_unix_ms,
                camera_left.timestamp_unix_ms,
                camera_right.timestamp_unix_ms,
            ),
            camera_front=camera_front,
            camera_left=camera_left,
            camera_right=camera_right,
            timestamp_source=_obs_timestamp_source(
                camera_front, camera_left, camera_right),
        )

    def get_rgb_obs(self) -> RobotRgbObservationData:
        with self._camera_lock:
            return self._get_rgb_obs_unlocked()

    def get_obs(self, *, include_depth: bool = True) -> RobotObservationData:
        with self._camera_lock:
            robot = self.robot
            rgb = self._get_rgb_obs_unlocked()
            depth = self._encoded_image(robot.head_camera, "depth") if include_depth else None
            return RobotObservationData(
                timestamp_unix_ms=rgb.timestamp_unix_ms
                if depth is None else max(rgb.timestamp_unix_ms, depth.timestamp_unix_ms),
                camera_front=rgb.camera_front,
                camera_left=rgb.camera_left,
                camera_right=rgb.camera_right,
                depth=depth,
                timestamp_source=_obs_timestamp_source(
                    rgb.camera_front, rgb.camera_left, rgb.camera_right, depth),
            )

    def send_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
        left_gripper: float,
        right_gripper: float,
    ) -> None:
        with self._lock:
            self._send_arm_end_pose_locked(left_pose, right_pose)
            self._send_grippers_locked(left_gripper, right_gripper, force=False)

    def send_arm_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> None:
        """Command only the arms; never refresh a latched gripper target."""

        with self._lock:
            self._send_arm_end_pose_locked(left_pose, right_pose)

    def _send_arm_end_pose_locked(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> None:
        robot = self.robot
        _check_command_result(
            "left_arm", robot.left_arm.send_cmd_end_pose(list(left_pose))
        )
        _check_command_result(
            "right_arm", robot.right_arm.send_cmd_end_pose(list(right_pose))
        )

    def send_grippers(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool = False,
    ) -> None:
        """Command only grippers and suppress unchanged VLA target refreshes."""

        with self._lock:
            self._send_grippers_locked(left_gripper, right_gripper, force=force)

    def _send_grippers_locked(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool,
    ) -> None:
        robot = self.robot
        commands = (
            (
                "left_gripper",
                robot.left_ee,
                float(left_gripper),
                self._last_left_gripper,
                "_last_left_gripper",
            ),
            (
                "right_gripper",
                robot.right_ee,
                float(right_gripper),
                self._last_right_gripper,
                "_last_right_gripper",
            ),
        )
        for name, controller, target, previous, attribute in commands:
            unchanged = previous is not None and math.isclose(
                target, previous, rel_tol=0.0, abs_tol=1e-6
            )
            if unchanged and not force:
                continue
            _check_command_result(name, controller.send_cmd(target))
            setattr(self, attribute, target)

    def close(self) -> None:
        with self._lock:
            if self._robot is not None:
                self._robot.destroy()
                self._robot = None
