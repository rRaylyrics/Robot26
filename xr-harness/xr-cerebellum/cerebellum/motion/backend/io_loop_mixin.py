#!/usr/bin/env python3
"""状态刷新与图像读口（IoLoopMixin）：GetState 快照、相机图像与 close 收尾。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。读侧三件事：StateReader 刷新、相机图像（hub 优先/SDK 回落）、close 释放。"""

import collections
import json
import math
import os
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol, Sequence

import grpc

import vendor_sdk as sdkpb

from camera_hub import CameraFrame, Ros2CameraHub

from .core import (ArmStateData, EncodedImageData, RobotObservationData,
                   RobotRgbObservationData, RobotStateData, _float_list,
                   _obs_timestamp_source)

class IoLoopMixin:
    """状态刷新与图像读口（原 2817-3057 段）。"""

    @staticmethod
    def _pose_values(message) -> list[float]:
        pose = message.pose
        return [
            float(pose.position.x),
            float(pose.position.y),
            float(pose.position.z),
            float(pose.orientation.x),
            float(pose.orientation.y),
            float(pose.orientation.z),
            float(pose.orientation.w),
        ]

    def _arm_state(self, side: str) -> ArmStateData:
        calls = self._arm_calls[side]
        empty = sdkpb.Empty()
        pose = self._call(calls["get_pose"], empty)
        joints = self._call(calls["get_joints"], empty)
        wrench = self._call(calls["get_wrench"], empty).wrench
        with self._gripper_fb_lock:
            gripper = self._gripper_fb.get(side)
        if gripper is None:
            # Fallback only before the joint_states subscriber's first sample.
            gripper = float(self._call(self._gripper_calls[side]["get"], empty).position)
        return ArmStateData(
            end_pose=self._pose_values(pose),
            gripper=float(gripper),
            joints_pos=_float_list(joints.position),
            joints_vel=_float_list(joints.velocity),
            # 厂商 get_joints 是完整 JointState：effort = 关节电流。
            joints_cur=_float_list(getattr(joints, "effort", []) or []),
            wrench_local=[
                float(wrench.force.x),
                float(wrench.force.y),
                float(wrench.force.z),
                float(wrench.torque.x),
                float(wrench.torque.y),
                float(wrench.torque.z),
            ],
        )

    def get_state(self) -> RobotStateData:
        """Return a recent state snapshot without touching vendor SDK RPCs.

        The hot motion path (and every state poller) gets an instant answer
        from the refresher-thread cache; a synchronous SDK read happens only
        on the very first call (startup readiness probe) when no snapshot
        exists yet.
        """
        if self._state_reader is not None:
            try:
                return self._state_reader.get_state()
            except Exception as exc:
                if not self._ros_state_fallback_sdk:
                    raise
                now = time.monotonic()
                if now - self._last_state_fallback_warning >= 5.0:
                    self._last_state_fallback_warning = now
                    print(
                        f"[cerebellum-motion] ROS2 state unavailable; "
                        f"falling back to SDK: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
        with self._state_lock:
            snapshot = self._state_cache
        if snapshot is not None:
            return snapshot
        snapshot = self._build_state_snapshot()
        with self._state_lock:
            self._state_cache = snapshot
            self._state_cache_unix_ms = time.time()
        self._ensure_state_refresher()
        return snapshot

    def _ensure_state_refresher(self) -> None:
        with self._state_lock:
            if self._state_refresh_thread is not None:
                return
            thread = threading.Thread(
                target=self._state_refresh_loop,
                name="native-sdk-state-refresher",
                daemon=True,
            )
            self._state_refresh_thread = thread
            thread.start()

    def _state_refresh_loop(self) -> None:
        """Keep the state snapshot fresh in the background.

        Refresh at the active cadence while a control session is live so the
        chunk-end final_state is recent, and at a slow idle cadence otherwise.
        A failed read keeps the last good snapshot; transient vendor telemetry
        gaps never surface to callers (mirrors final_state_retry.patch).

        空闲「热待机」（会话保活但没人发指令）按空闲档走：一次 get_state 要
        0.25–0.6s，按活跃档空转等于白烧半个核（本机 CPU 已过载，见
        provision 的负载说明）；待机期间机械臂保持不动，缓存旧一点无影响。
        """
        while True:
            interval = (
                self._state_refresh_active_s
                if (self._control_active and not self._control_standby)
                else self._state_refresh_idle_s
            )
            if self._state_refresh_stop.wait(interval):
                return
            try:
                snapshot = self._build_state_snapshot()
            except Exception:
                continue
            with self._state_lock:
                self._state_cache = snapshot
                self._state_cache_unix_ms = time.time()

    def _build_state_snapshot(self) -> RobotStateData:
        if self._state_reader is not None:
            return self._state_reader.get_state()
        return RobotStateData(
            timestamp_unix_ms=int(time.time() * 1000),
            backend=self.name,
            left=self._arm_state("left"),
            right=self._arm_state("right"),
            timestamp_source="read",
        )


    @staticmethod
    def _encoded_image(message, name: str) -> EncodedImageData:
        data = bytes(message.data)
        if not data:
            raise RuntimeError(f"native SDK returned an empty {name} image")
        stamp = message.header.stamp
        timestamp = int(stamp.sec) * 1000 + int(stamp.nanosec) // 1_000_000
        source = "header"
        if timestamp <= 0:
            # 时间对齐原则：头戳缺失时读取时刻顶替必须留痕，不允许静默
            # 混进 t_frame 真源通道。
            timestamp = int(time.time() * 1000)
            source = "fallback"
        return EncodedImageData(
            data=data,
            format=str(message.format),
            frame_id=str(message.header.frame_id),
            timestamp_unix_ms=timestamp,
            timestamp_source=source,
        )

    def _get_camera_images_unlocked(
        self, *, include_depth: bool
    ) -> dict[str, EncodedImageData]:
        """Fetch SDK camera RPCs concurrently for fallback and diagnostics."""
        calls = {
            "front": (self._get_front, "front RGB"),
            "left": (self._get_left_camera, "left-arm RGB"),
            "right": (self._get_right_camera, "right-arm RGB"),
        }
        if include_depth:
            calls["depth"] = (self._get_depth, "front depth")
        futures = {
            name: self._rpc_executor.submit(self._call, call, sdkpb.Empty())
            for name, (call, _) in calls.items()
        }
        return {
            name: self._encoded_image(futures[name].result(), label)
            for name, (_, label) in calls.items()
        }

    @staticmethod
    def _hub_image(frame: CameraFrame) -> EncodedImageData:
        return EncodedImageData(
            data=bytes(frame.data),
            format=str(frame.format),
            frame_id=str(frame.frame_id),
            timestamp_unix_ms=int(frame.timestamp_unix_ms),
            timestamp_source=getattr(frame, "timestamp_source", "header"),
            # 帧身份随像素一起上浮：采样侧靠它判「这一拍抓到的是不是新帧」——
            # 头戳在 4ms 量化 + 30Hz 下会并列，序号不会（见 EncodedImageData）。
            sequence=int(getattr(frame, "sequence", 0) or 0),
        )

    def _get_hub_images(
        self, *, include_depth: bool
    ) -> dict[str, EncodedImageData]:
        if self._camera_hub is None:
            raise RuntimeError("ROS2 camera hub is not configured")
        frames = self._camera_hub.snapshot(
            include_depth=include_depth,
            timeout_s=self._ros_camera_snapshot_timeout_s,
        )
        return {
            name: self._hub_image(frame) for name, frame in frames.items()
        }

    def _warn_camera_fallback(self, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._last_camera_fallback_warning < 5.0:
            return
        self._last_camera_fallback_warning = now
        print(
            f"[cerebellum-motion] ROS2 camera hub unavailable; falling back "
            f"to SDK: {type(exc).__name__}: {exc}",
            flush=True,
        )

    def _camera_images(
        self, *, include_depth: bool
    ) -> dict[str, EncodedImageData]:
        # If the ROS hub failed during startup, keep serving the explicitly
        # configured SDK fallback while a background recovery probe watches for
        # the camera driver to return.  Without this call the process remains
        # stuck on the high-latency SDK path until the whole motion service is
        # restarted.
        if self._camera_hub is None:
            schedule = getattr(self, "_schedule_camera_hub_recovery", None)
            if schedule is not None:
                schedule()
        if self._camera_hub is not None:
            try:
                images = self._get_hub_images(include_depth=include_depth)
                self._camera_hub_failure_streak = 0
                return images
            except Exception as exc:
                if not self._ros_camera_fallback_sdk:
                    raise
                note_failure = getattr(self, "_note_camera_hub_failure", None)
                if note_failure is not None:
                    note_failure(exc)
                self._warn_camera_fallback(exc)
        with self._camera_lock:
            sdk_images = self._get_camera_images_unlocked(
                include_depth=include_depth
            )
        result = {
            "camera_front": sdk_images["front"],
            "camera_left": sdk_images["left"],
            "camera_right": sdk_images["right"],
        }
        if include_depth:
            result["depth"] = sdk_images["depth"]
        return result

    @staticmethod
    def _rgb_observation(
        images: Mapping[str, EncodedImageData]
    ) -> RobotRgbObservationData:
        front = images["camera_front"]
        left = images["camera_left"]
        right = images["camera_right"]
        return RobotRgbObservationData(
            timestamp_unix_ms=max(
                front.timestamp_unix_ms,
                left.timestamp_unix_ms,
                right.timestamp_unix_ms,
            ),
            camera_front=front,
            camera_left=left,
            camera_right=right,
            timestamp_source=_obs_timestamp_source(front, left, right),
        )

    def get_rgb_obs(self) -> RobotRgbObservationData:
        return self._rgb_observation(
            self._camera_images(include_depth=False)
        )

    # 2026-09-10 补回：拆分时本段整体漏搬（字段名与私有 helper 都在、公开入口却缺席），
    # 生产实测才暴露——容器里 GetObs RPC 报 "'VendorSdkBackend' object has no attribute
    # 'get_obs'"。以下方法体自 ebacbec^ 的原 backend.py 逐字复制，未改一行。
    def get_obs(self, *, include_depth: bool = True) -> RobotObservationData:
        # Hub-or-SDK images resolved by _camera_images（ROS2 路径优先、被 fallback 片副
        # 与vendor_sdk 并发扇出）; include_depth=False 即为 rgb_only 紧身裤——按需启用
        # vendor depth 读； hub 无深度时按 none 填充。
        images = self._camera_images(include_depth=include_depth)
        front = images["camera_front"]
        left = images["camera_left"]
        right = images["camera_right"]
        depth = images.get("depth") if include_depth else None
        stamps = [front.timestamp_unix_ms, left.timestamp_unix_ms, right.timestamp_unix_ms]
        if depth is not None:
            stamps.append(depth.timestamp_unix_ms)
        return RobotObservationData(
            timestamp_unix_ms=max(stamps),
            camera_front=front,
            camera_left=left,
            camera_right=right,
            depth=depth,
            timestamp_source=_obs_timestamp_source(
                front, left, right, depth),
        )

    def close(self) -> None:
        self.end_control("backend_close")
        self._pose_worker_stop.set()
        self._pose_pending_event.set()
        if (
            self._pose_worker_thread is not None
            and self._pose_worker_thread is not threading.current_thread()
        ):
            self._pose_worker_thread.join(timeout=1.0)
        self._gripper_worker_stop.set()
        self._gripper_pending_event.set()
        if (
            self._gripper_worker_thread is not None
            and self._gripper_worker_thread is not threading.current_thread()
        ):
            self._gripper_worker_thread.join(timeout=1.0)
        self._state_refresh_stop.set()
        if (
            self._state_refresh_thread is not None
            and self._state_refresh_thread is not threading.current_thread()
        ):
            self._state_refresh_thread.join(timeout=1.0)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            state_reader = self._state_reader
            self._state_reader = None
            camera_hub = self._camera_hub
            self._camera_hub = None
            self._channel.close()
        try:
            try:
                if camera_hub is not None:
                    camera_hub.close()
            finally:
                if state_reader is not None:
                    state_reader.close()
        finally:
            try:
                self._close_ros_core()
            finally:
                self._rpc_executor.shutdown(wait=True)
