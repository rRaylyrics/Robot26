"""可选：直连 ROS2 的三路相机提供者（本地 ROS2 场景的退路）。

**默认路径不在这里**（M2 2026-09-17）：全系统的 ROS2 相机订阅点只有 motion 的
`camera_hub` 一处，其它消费者（platform / watcher / 本工具集）都是它的客户端
（motion GetObs）。本类退为**显式注入**的退路——给"只有本地 ROS2、够不到 motion"
的部署用，不再作为 `_resolve_views` 的自动兜底（那会让系统里有两份互相独立的
订阅实现，换机器要对两遍配置）。

它产出的仍然是**规范帧**（`bindings.frame_source`）：数据/格式/坐标系/头戳/戳来源
一样不缺，与其它三条链同形。"""

from __future__ import annotations

import sys
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

# 相机话题来源（M2 2026-09-17）：本文件原先自带一份三路话题字面量（与
# motion/camera_hub.py 的常量重复）。现在唯一来源是机器档案，由通道层解析。
# cerebellum/robot/src/cerebellum_robot/ros2_views.py → parents[3] = cerebellum/
_BINDINGS_ROOT = str(Path(__file__).resolve().parents[3])
if _BINDINGS_ROOT not in sys.path:
    sys.path.insert(0, _BINDINGS_ROOT)

from bindings.frame_source import FrameSet, normalize_frame  # noqa: E402
from bindings.vendor_camera import (  # noqa: E402
    RGB_STREAMS,
    camera_topics,
    canonical_stream,
)

# VLA 只要三路 RGB（深度不属于 VLA 输入，见 docs：VLA 环路不带 depth）。
DEFAULT_CAMERA_TOPICS = camera_topics(include_depth=False)


class Ros2CameraProvider:
    """Capture one fresh CompressedImage from each desktop camera topic."""

    def __init__(
        self,
        topics: Mapping[str, str] | None = None,
        *,
        timeout_s: float = 8.0,
    ):
        try:
            import rclpy
            from rclpy.qos import qos_profile_sensor_data
            from sensor_msgs.msg import CompressedImage
        except ImportError as exc:
            raise RuntimeError(
                "Ros2CameraProvider must run in a ROS2 environment with "
                "rclpy and sensor_msgs"
            ) from exc

        self._rclpy = rclpy
        self._CompressedImage = CompressedImage
        self._qos = qos_profile_sensor_data
        # 传进来的键名在**边界上**归一（`front_rgb` → `camera_front`）：历史键名
        # 只允许出现在 bindings/vendor_camera.py 的别名表里，进程内部一律规范流名。
        incoming = dict(topics or DEFAULT_CAMERA_TOPICS)
        self.topics = {canonical_stream(key): value for key, value in incoming.items()}
        missing = sorted(set(DEFAULT_CAMERA_TOPICS) - set(self.topics))
        if missing:
            raise ValueError(
                f"camera topics are missing keys: {', '.join(missing)}"
            )
        self.timeout_s = float(timeout_s)
        if not 0.1 <= self.timeout_s <= 60.0:
            raise ValueError("timeout_s must be in [0.1, 60]")
        self._lock = threading.Lock()
        # 存**规范帧**而不是裸字节：头戳/坐标系/格式与其余三条链同形，
        # `capture()` 需要裸字节时再从规范帧取。
        self._frames: dict[str, dict] = {}
        self._closed = False
        self._owns_context = not rclpy.ok()
        if self._owns_context:
            rclpy.init()
        name = f"cerebellum_vla_camera_{uuid.uuid4().hex[:8]}"
        self._node = rclpy.create_node(name)
        self._subscriptions = []
        for key, topic in self.topics.items():
            subscription = self._node.create_subscription(
                CompressedImage,
                topic,
                lambda message, camera_key=key: self._on_image(
                    camera_key, message
                ),
                self._qos,
            )
            self._subscriptions.append(subscription)

    def _on_image(self, key: str, message) -> None:
        if not bytes(message.data):
            return
        frame = normalize_frame(message, stream=key)
        # 头戳缺失（零戳）时如实标 fallback——不把"接收时刻"冒充"帧产生时刻"。
        frame["timestamp_source"] = (
            "header" if int(frame["timestamp_unix_ms"]) > 0 else "fallback")
        with self._lock:
            self._frames[key] = frame

    def capture_frames(self, timeout_s: float | None = None) -> FrameSet:
        """取**一整套新帧**（先清空再等齐，语义与迁移前一致）。"""
        if self._closed:
            raise RuntimeError("Ros2CameraProvider is closed")
        timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        if not 0.1 <= timeout <= 60.0:
            raise ValueError("timeout_s must be in [0.1, 60]")
        with self._lock:
            self._frames.clear()
        deadline = time.monotonic() + timeout
        required = set(self.topics)
        while time.monotonic() < deadline:
            self._rclpy.spin_once(
                self._node,
                timeout_sec=min(0.2, max(0.0, deadline - time.monotonic())),
            )
            with self._lock:
                if required.issubset(self._frames):
                    frames = {key: dict(self._frames[key]) for key in RGB_STREAMS
                              if key in self._frames}
                    captured = max((int(f["timestamp_unix_ms"]) for f in frames.values()),
                                   default=0)
                    return FrameSet(
                        frames=frames,
                        captured_at_unix_ms=captured,
                        timestamp_source=("header" if captured > 0 else "fallback"),
                        source="ros2_views",
                    )
        with self._lock:
            missing = sorted(required - set(self._frames))
        raise TimeoutError(
            "timed out waiting for fresh camera frames: "
            + ", ".join(missing)
        )

    def capture(self, timeout_s: float | None = None) -> dict[str, bytes]:
        """三路 RGB 的**裸字节**映射（VLA 直接吃；键固定为规范流名）。"""
        frame_set = self.capture_frames(timeout_s)
        return {name: bytes(frame["data"]) for name, frame in frame_set.frames.items()}

    def __call__(self) -> dict[str, bytes]:
        return self.capture()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._node.destroy_node()
        finally:
            if self._owns_context and self._rclpy.ok():
                self._rclpy.shutdown()

    def __enter__(self) -> "Ros2CameraProvider":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = ["DEFAULT_CAMERA_TOPICS", "RGB_STREAMS", "Ros2CameraProvider", "canonical_stream"]
