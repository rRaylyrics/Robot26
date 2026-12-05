"""Persistent ROS2 camera subscriptions with timestamp-aware snapshots."""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# ── 相机话题来源（M2 2026-09-17）─────────────────────────────────────────────
# 这里原先写死 4 条厂商话题字面量，与 robot 工具集的 ros2_views.py 各写一遍。
# 现在**唯一来源是机器档案**（machine_profiles/<id>/bindings.yaml），由通道层
# 的 bindings/vendor_camera.py 解析；换 system0 只改档案，本文件零改动。
_BINDINGS_ROOT = str(Path(__file__).resolve().parents[1])
if _BINDINGS_ROOT not in sys.path:
    sys.path.insert(0, _BINDINGS_ROOT)

from bindings.vendor_camera import (  # noqa: E402
    CANONICAL_STREAMS,
    DEPTH_STREAM,
    RGB_STREAMS as _BINDINGS_RGB_STREAMS,
    camera_topics,
    canonical_stream,
)

# 订阅吞吐治理（2026-09 相机链路实测）：
# - sensor-data QoS（keep_last 5）：运动进程内 GIL 争抢把单线程 executor 的
#   拾取节拍压到 ~10/s，队列里 2/3 的帧被直接丢——GetObs 有效新帧率跟着塌到
#   ~9fps（源话题实测 29-30fps）。队列加深到 60 后争抢间隙批量追回，代价仅
#   ~60×150KB×4 流的缓存。CEREBELLUM_MOTION_CAMERA_QOS_DEPTH 可调。
# - MultiThreadedExecutor + 每流独立 callback group：4 路订阅并行反序列化，
#   单线程在 116msg/s×~150KB 下没有冗余。CEREBELLUM_MOTION_CAMERA_HUB_THREADS
#   可调（1 = 回退单线程行为）。
DEFAULT_CAMERA_QOS_DEPTH = max(
    5, min(300, int(os.environ.get("CEREBELLUM_MOTION_CAMERA_QOS_DEPTH", "60"))))
DEFAULT_CAMERA_HUB_THREADS = max(
    1, min(8, int(os.environ.get("CEREBELLUM_MOTION_CAMERA_HUB_THREADS", "4"))))
# 相机线的相对优先级：**默认 0 = 与控制线同档**（2026-09-11 测后改）。
#
# 先试过「相机线让位（+8）」想把位姿发布救出来，结果观测路径反而更慢：
# 相机 hub 是 VLA 的输入端（capture_ms），把它压低一档后 capture 从 7–13ms
# 涨到 25–134ms、obs_age（首条命令 − 采图时刻）从 0.2s 涨到 0.5–1.4s —— 动作
# 是拿旧画面算的，机械臂照样"卡"。结论：**整个 motion 进程是一条控制回路**，
# 内部再分高低只会把瓶颈挤到另一段；对外抬一档（server.py 的
# _apply_control_priority，默认 nice -5）才是对的方向。
# 线程 nice 在 Linux 上是 per-thread 且被新线程继承：_spin 里调一次 os.nice(N)，
# executor 工作线程随后创建即继承。设 >0 才是"相机让位"（可回退的观测阀门）。
DEFAULT_CAMERA_HUB_NICE = max(
    0, min(19, int(os.environ.get("CEREBELLUM_MOTION_CAMERA_HUB_NICE", "0"))))


CAMERA_STREAMS = CANONICAL_STREAMS
RGB_STREAMS = _BINDINGS_RGB_STREAMS

# 流名 → 厂商话题，解析自机器档案（唯一来源）。深度流一定在表里：`depth` 是
# 规范流名，档案缺它会在 `camera_topics()` 里直接报错，不会静默少一路。
DEFAULT_CAMERA_TOPICS = camera_topics()

__all__ = [
    "CAMERA_STREAMS",
    "RGB_STREAMS",
    "DEPTH_STREAM",
    "DEFAULT_CAMERA_TOPICS",
    "canonical_stream",
    "CameraFrame",
    "CameraCache",
    "Ros2CameraHub",
]


@dataclass(frozen=True)
class CameraFrame:
    data: bytes
    format: str
    frame_id: str
    timestamp_unix_ms: int
    received_monotonic: float
    sequence: int
    # 时间对齐原则：header = ROS 消息头戳（帧产生时刻 t_frame 真源）；
    # fallback = 头戳缺失/零戳时用 hub 接收墙钟顶替——消费方必须按读取
    # 时刻对待。
    timestamp_source: str = "header"


class CameraCache:
    """Bounded multi-camera cache shared by ROS callbacks and RPC readers."""

    def __init__(
        self,
        *,
        history_size: int = 64,
        max_age_s: float = 0.5,
        rgb_sync_tolerance_ms: int = 80,
        depth_sync_tolerance_ms: int = 100,
    ):
        self.history_size = int(history_size)
        self.max_age_s = float(max_age_s)
        self.rgb_sync_tolerance_ms = int(rgb_sync_tolerance_ms)
        self.depth_sync_tolerance_ms = int(depth_sync_tolerance_ms)
        if self.history_size < 2:
            raise ValueError("camera history_size must be at least 2")
        if self.max_age_s <= 0:
            raise ValueError("camera max_age_s must be positive")
        if self.rgb_sync_tolerance_ms < 0:
            raise ValueError("camera RGB sync tolerance must be non-negative")
        if self.depth_sync_tolerance_ms < 0:
            raise ValueError("camera depth sync tolerance must be non-negative")

        self._condition = threading.Condition()
        self._frames = {
            name: deque(maxlen=self.history_size) for name in CAMERA_STREAMS
        }
        self._sequences = {name: 0 for name in CAMERA_STREAMS}
        # 快照合并 memo：同一代流序号下的最近一次选帧结果直接复用——消费方并发
        #（VLA 环 / watcher / WebUI / 采样器，合计 100+/s snapshot）只对最新
        # 批次做一次 O(history) 同步扫描，其余 O(1) 命中。流序号推进即失效。
        self._memo: dict[
            str, tuple[tuple[int, ...], dict[str, "CameraFrame"]]
        ] = {}
        # 吞吐观测计数（hub 指标循环定期读取并清零）。cb_ms/cb_bytes 是
        # 2026-09-11 卡顿归因新增：4 路 30 Hz 压缩图订阅在 motion 进程里是最
        # 大的 GIL 占用，必须把「回调体耗时」与「executor/DDS 反序列化」分开
        # 记账（后者不在回调里，两者之差即它的开销）。
        self._stats = {
            "snapshots": 0, "memo_hits": 0, "waits": 0,
            "cb_ms": 0.0, "cb_bytes": 0, "cb_count": 0,
        }
        # 累计台账（2026-09 现场要求「录制帧率/丢帧要可对账」）：_stats 每 30s
        # 被指标循环清零，只够看「最近 30 秒」；这里从进程启动起只增不减，
        # 收窗时随录制健康档落进包里——一份 run 的相机线到底收了多少帧、
        # 在同步三元组上等了多少次，从此是包内可查的数字而不是日志里的瞬时值。
        self._totals = {
            "snapshots": 0, "memo_hits": 0, "waits": 0,
            "cb_ms": 0.0, "cb_bytes": 0, "cb_count": 0,
        }
        self._closed = False
        self._error = ""

    def note_callback(self, *, duration_ms: float, nbytes: int) -> None:
        """记一次订阅回调的耗时与字节数（指标循环读取并清零）。

        只做累加：两次浮点加法 + 一次取锁，相对于每帧 40-150 KB 的反序列化与
        拷贝可以忽略，但它是把「相机线到底占了多少 GIL」变成可对账数字的唯一
        手段。"""
        with self._condition:
            self._stats["cb_ms"] += float(duration_ms)
            self._stats["cb_bytes"] += int(nbytes)
            self._stats["cb_count"] += 1
            self._totals["cb_ms"] += float(duration_ms)
            self._totals["cb_bytes"] += int(nbytes)
            self._totals["cb_count"] += 1

    def totals(self) -> dict:
        """进程启动以来的累计吞吐台账（只增不减；收窗时落进录制健康档）。

        `streams[name].pushed` = 该流累计入缓存帧数（`_sequences` 本就是单调
        计数器）——除以 run 时长即该路的**真实入流帧率**，与录制样本率一比
        就知道「源慢」还是「采样慢」。`waits` = 消费方在同步三元组上等待的
        次数（>0 说明三路对齐在拖后腿，正是收紧容差时要盯的数字）。"""
        with self._condition:
            totals = dict(self._totals)
            streams = {
                name: {"pushed": int(sequence),
                       "latest_timestamp_unix_ms": (
                           self._frames[name][-1].timestamp_unix_ms
                           if self._frames[name] else 0)}
                for name, sequence in self._sequences.items()
            }
            return {
                "streams": streams,
                "selects": int(totals["snapshots"]),
                "memo_hits": int(totals["memo_hits"]),
                "waits": int(totals["waits"]),
                "callback_count": int(totals["cb_count"]),
                "callback_ms": round(float(totals["cb_ms"]), 3),
                "callback_bytes": int(totals["cb_bytes"]),
                "closed": bool(self._closed),
                "error": self._error,
            }

    def push(
        self,
        name: str,
        *,
        data: bytes,
        format: str,
        frame_id: str,
        timestamp_unix_ms: int,
        received_monotonic: float | None = None,
        timestamp_source: str = "header",
    ) -> None:
        if name not in self._frames:
            raise ValueError(f"unknown camera stream: {name}")
        payload = bytes(data)
        if not payload:
            return
        timestamp = int(timestamp_unix_ms)
        source = str(timestamp_source or "header")
        if timestamp <= 0:
            # 时间对齐原则：零戳顶替必须留痕——落进缓存的 ts 自此按读取
            # 时刻对待，t_frame 绑定消费方不允许把它当帧产生时刻。
            timestamp = int(time.time() * 1000)
            source = "fallback"
        received = (
            time.monotonic()
            if received_monotonic is None
            else float(received_monotonic)
        )
        with self._condition:
            if self._closed:
                return
            self._sequences[name] += 1
            self._frames[name].append(
                CameraFrame(
                    data=payload,
                    format=str(format),
                    frame_id=str(frame_id),
                    timestamp_unix_ms=timestamp,
                    received_monotonic=received,
                    sequence=self._sequences[name],
                    timestamp_source=source,
                )
            )
            # 只在锚点流（front）与检测流（depth）到达时唤醒等待方：左/右腕
            # 到达不能独自构成/失效同步三帧组的下一次选择基底，唤醒是纯惊群
            # ——4 流 @30Hz 下 120 次/秒无唤醒开销可省，回调拾取节拍让位。
            if name in ("camera_front", "depth"):
                self._condition.notify_all()

    def fail(self, error: BaseException | str) -> None:
        with self._condition:
            self._error = (
                str(error)
                if isinstance(error, str)
                else f"{type(error).__name__}: {error}"
            )
            self._condition.notify_all()

    @staticmethod
    def _nearest(
        frames: deque[CameraFrame], timestamp_unix_ms: int
    ) -> CameraFrame | None:
        if not frames:
            return None
        return min(
            frames,
            key=lambda frame: abs(
                frame.timestamp_unix_ms - timestamp_unix_ms
            ),
        )

    def _select_locked(
        self, *, include_depth: bool, now: float
    ) -> dict[str, CameraFrame] | None:
        required = CAMERA_STREAMS if include_depth else RGB_STREAMS
        mode = "full" if include_depth else "rgb"
        tag = tuple(self._sequences[name] for name in required)
        memo = self._memo.get(mode)
        if memo is not None and memo[0] == tag:
            anchor = memo[1]["camera_front"]
            if now - anchor.received_monotonic <= self.max_age_s:
                self._stats["memo_hits"] += 1
                self._totals["memo_hits"] += 1
                return memo[1]
        self._stats["snapshots"] += 1
        self._totals["snapshots"] += 1
        for anchor in reversed(self._frames["camera_front"]):
            if now - anchor.received_monotonic > self.max_age_s:
                continue
            selected = {"camera_front": anchor}
            valid = True
            for name in required[1:]:
                frame = self._nearest(
                    self._frames[name], anchor.timestamp_unix_ms
                )
                if frame is None or now - frame.received_monotonic > self.max_age_s:
                    valid = False
                    break
                tolerance = (
                    self.depth_sync_tolerance_ms
                    if name == "depth"
                    else self.rgb_sync_tolerance_ms
                )
                if (
                    abs(frame.timestamp_unix_ms - anchor.timestamp_unix_ms)
                    > tolerance
                ):
                    valid = False
                    break
                selected[name] = frame
            if valid:
                result = {name: selected[name] for name in required}
                self._memo[mode] = (tag, result)
                return result
        return None

    def _diagnostic_locked(self, now: float) -> str:
        parts = []
        for name in CAMERA_STREAMS:
            frames = self._frames[name]
            if not frames:
                parts.append(f"{name}=missing")
                continue
            latest = frames[-1]
            age_ms = max(0.0, (now - latest.received_monotonic) * 1000.0)
            parts.append(
                f"{name}=seq:{latest.sequence},age:{age_ms:.1f}ms,"
                f"stamp:{latest.timestamp_unix_ms}"
            )
        return "; ".join(parts)

    def snapshot(
        self,
        *,
        include_depth: bool,
        timeout_s: float = 1.0,
    ) -> dict[str, CameraFrame]:
        timeout = float(timeout_s)
        if timeout < 0:
            raise ValueError("camera snapshot timeout must be non-negative")
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                if self._closed:
                    raise RuntimeError("camera cache is closed")
                if self._error:
                    raise RuntimeError(f"camera subscription failed: {self._error}")
                now = time.monotonic()
                selected = self._select_locked(
                    include_depth=include_depth,
                    now=now,
                )
                if selected is not None:
                    return selected
                remaining = deadline - now
                if remaining <= 0:
                    raise TimeoutError(
                        "timed out waiting for a fresh synchronized camera "
                        f"snapshot: {self._diagnostic_locked(now)}"
                    )
                self._stats["waits"] += 1
                self._totals["waits"] += 1
                self._condition.wait(remaining)

    def status(self) -> dict:
        now = time.monotonic()
        with self._condition:
            streams = {}
            for name, frames in self._frames.items():
                latest = frames[-1] if frames else None
                streams[name] = {
                    "received": bool(latest),
                    "sequence": latest.sequence if latest else 0,
                    "timestamp_unix_ms": (
                        latest.timestamp_unix_ms if latest else 0
                    ),
                    "age_ms": (
                        max(
                            0.0,
                            (now - latest.received_monotonic) * 1000.0,
                        )
                        if latest
                        else None
                    ),
                    "frame_id": latest.frame_id if latest else "",
                    "format": latest.format if latest else "",
                    "encoded_size": len(latest.data) if latest else 0,
                }
            return {
                "healthy": not self._closed and not self._error,
                "error": self._error,
                "streams": streams,
            }

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()


class Ros2CameraHub:
    """One persistent ROS2 node feeding a timestamp-aware camera cache."""

    def __init__(
        self,
        topics: Mapping[str, str] | None = None,
        *,
        history_size: int = 64,
        max_age_s: float = 0.5,
        rgb_sync_tolerance_ms: int = 80,
        depth_sync_tolerance_ms: int = 100,
        startup_timeout_s: float = 10.0,
        snapshot_timeout_s: float = 1.0,
        node_name: str | None = None,
    ):
        try:
            import rclpy
            from rclpy.callback_groups import MutuallyExclusiveCallbackGroup
            from rclpy.executors import (
                MultiThreadedExecutor,
                SingleThreadedExecutor,
            )
            from rclpy.qos import (
                QoSDurabilityPolicy,
                QoSHistoryPolicy,
                QoSProfile,
                QoSReliabilityPolicy,
            )
            from sensor_msgs.msg import CompressedImage
        except ImportError as exc:
            raise RuntimeError(
                "Ros2CameraHub requires rclpy and sensor_msgs"
            ) from exc

        self.topics = dict(topics or DEFAULT_CAMERA_TOPICS)
        missing = sorted(set(CAMERA_STREAMS) - set(self.topics))
        if missing:
            raise ValueError(
                "camera topics are missing streams: " + ", ".join(missing)
            )
        empty = sorted(
            name for name in CAMERA_STREAMS if not self.topics[name].strip()
        )
        if empty:
            raise ValueError(
                "camera topics must not be empty: " + ", ".join(empty)
            )
        self.startup_timeout_s = float(startup_timeout_s)
        self.snapshot_timeout_s = float(snapshot_timeout_s)
        if self.startup_timeout_s <= 0 or self.snapshot_timeout_s <= 0:
            raise ValueError("camera hub timeouts must be positive")

        self._cache = CameraCache(
            history_size=history_size,
            max_age_s=max_age_s,
            rgb_sync_tolerance_ms=rgb_sync_tolerance_ms,
            depth_sync_tolerance_ms=depth_sync_tolerance_ms,
        )
        self._rclpy = rclpy
        self._closed = False
        self._owns_context = not rclpy.ok()
        self._node = None
        self._executor = None
        self._thread: threading.Thread | None = None
        self._subscriptions = []

        try:
            if self._owns_context:
                rclpy.init(args=None)
            self._node = rclpy.create_node(
                node_name
                or f"agent_control_camera_hub_{uuid.uuid4().hex[:8]}"
            )
            # sensor-data 等价剖面（best_effort / volatile / keep_last），
            # 仅队列加深：GIL 争抢造成的突发积压可追赶而非直接丢帧（丢帧会把
            # GetObs 有效新帧率从 30 源塌到 ~9——2026-09 实测）。
            qos = QoSProfile(
                history=QoSHistoryPolicy.KEEP_LAST,
                depth=DEFAULT_CAMERA_QOS_DEPTH,
                reliability=QoSReliabilityPolicy.BEST_EFFORT,
                durability=QoSDurabilityPolicy.VOLATILE,
            )
            if DEFAULT_CAMERA_HUB_THREADS > 1:
                self._executor = MultiThreadedExecutor(
                    num_threads=DEFAULT_CAMERA_HUB_THREADS)
            else:
                self._executor = SingleThreadedExecutor()
            self._executor.add_node(self._node)
            for name in CAMERA_STREAMS:
                subscription = self._node.create_subscription(
                    CompressedImage,
                    self.topics[name],
                    lambda message, stream=name: self._on_image(
                        stream, message
                    ),
                    qos,
                    callback_group=MutuallyExclusiveCallbackGroup(),
                )
                self._subscriptions.append(subscription)
            self._thread = threading.Thread(
                target=self._spin,
                name="agent-control-camera-hub",
                daemon=True,
            )
            self._thread.start()
            self._metrics_thread = threading.Thread(
                target=self._metrics_loop,
                name="agent-control-camera-hub-metrics",
                daemon=True,
            )
            self._metrics_thread.start()
            self._cache.snapshot(
                include_depth=True,
                timeout_s=self.startup_timeout_s,
            )
        except Exception:
            self.close()
            raise

    def _on_image(self, name: str, message) -> None:
        started = time.perf_counter()
        stamp = message.header.stamp
        timestamp = (
            int(stamp.sec) * 1000 + int(stamp.nanosec) // 1_000_000
        )
        payload = bytes(message.data)
        self._cache.push(
            name,
            data=payload,
            format=str(message.format),
            frame_id=str(message.header.frame_id),
            timestamp_unix_ms=timestamp,
        )
        self._cache.note_callback(
            duration_ms=(time.perf_counter() - started) * 1000.0,
            nbytes=len(payload),
        )

    def _spin(self) -> None:
        if DEFAULT_CAMERA_HUB_NICE > 0:
            # 控制线优先：把相机线（含它创建出来的 executor 工作线程）压低一档，
            # 满载时让 160Hz 位姿发布先拿到 CPU。降低优先级不需要 CAP_SYS_NICE，
            # 提高需要——所以只能压相机，不能抬控制（容器默认没有该 capability）。
            try:
                applied = os.nice(DEFAULT_CAMERA_HUB_NICE)
                print(
                    f"[camera-hub] nice={applied}"
                    f"（相机线让位给控制线；CEREBELLUM_MOTION_CAMERA_HUB_NICE 可调）",
                    flush=True,
                )
            except OSError:
                pass
        try:
            self._executor.spin()
        except Exception as exc:
            if not self._closed:
                self._cache.fail(exc)

    def _metrics_loop(self) -> None:
        """30s 吞吐台账：入站 msg/s、快照选帧/记忆命中/等待计数。相机链路
        出现过「源 30fps、hub 拾取被 GIL 争抢压到 ~9fps」的形态（2026-09），
        这类退化没有错误信号、只在消费端表现为低帧率——此处让它可观测。"""
        period_s = 30.0
        last_seq: dict[str, int] = {}
        while not self._closed:
            for _ in range(int(period_s)):
                if self._closed:
                    return
                time.sleep(1.0)
            if self._closed:
                return
            with self._cache._condition:
                sequences = dict(self._cache._sequences)
                stats = dict(self._cache._stats)
                self._cache._stats = {
                    "snapshots": 0,
                    "memo_hits": 0,
                    "waits": 0,
                    "cb_ms": 0.0,
                    "cb_bytes": 0,
                    "cb_count": 0,
                }
            rates = {}
            for name, seq in sequences.items():
                previous = last_seq.get(name, seq)
                rates[name] = (seq - previous) / period_s
            last_seq = sequences
            # cb_ms = 回调体（Python 侧）耗时；executor/DDS 的反序列化不在
            # 其中。两条线一起看才能分辨「卡在回调」还是「卡在反序列化」。
            print(
                "[camera-hub] inbound msg/s: "
                + ", ".join(f"{name}={rate:.1f}" for name, rate in rates.items())
                + f" | selects={stats['snapshots']} memo_hits={stats['memo_hits']}"
                + f" waits={stats['waits']}"
                + f" cb_ms={stats.get('cb_ms', 0.0):.1f}"
                + f" cb_mb={stats.get('cb_bytes', 0) / 1e6:.2f}"
                + f" callbacks={stats.get('cb_count', 0)}",
                flush=True,
            )

    def snapshot(
        self,
        *,
        include_depth: bool,
        timeout_s: float | None = None,
    ) -> dict[str, CameraFrame]:
        if self._closed:
            raise RuntimeError("camera hub is closed")
        return self._cache.snapshot(
            include_depth=include_depth,
            timeout_s=(
                self.snapshot_timeout_s
                if timeout_s is None
                else float(timeout_s)
            ),
        )

    def status(self) -> dict:
        result = self._cache.status()
        result["topics"] = dict(self.topics)
        return result

    def totals(self) -> dict:
        """累计吞吐台账 + 生效配置（收窗时随录制健康档落进包里，2026-09）。

        配置一并带上：`sync_tolerance_ms` / `max_age_s` / `history_size` /
        `qos_depth` / `threads` 都是「为什么三视角对不齐」的直接输入，而它们
        在部署里由 env 决定——包内自述一份，复盘时不必再去猜现场取值。"""
        result = self._cache.totals()
        result["topics"] = dict(self.topics)
        result["config"] = {
            "sync_tolerance_ms": int(self._cache.rgb_sync_tolerance_ms),
            "depth_sync_tolerance_ms": int(self._cache.depth_sync_tolerance_ms),
            "max_age_s": float(self._cache.max_age_s),
            "history_size": int(self._cache.history_size),
            "qos_depth": int(DEFAULT_CAMERA_QOS_DEPTH),
            "executor_threads": int(DEFAULT_CAMERA_HUB_THREADS),
            "nice": int(DEFAULT_CAMERA_HUB_NICE),
        }
        return result

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cache.close()
        if self._executor is not None:
            try:
                if self._node is not None:
                    self._executor.remove_node(self._node)
            finally:
                self._executor.shutdown(timeout_sec=1.0)
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._node is not None:
            self._node.destroy_node()
            self._node = None
        if (
            self._owns_context
            and self._rclpy is not None
            and self._rclpy.ok()
        ):
            self._rclpy.shutdown()
        self._executor = None
        self._subscriptions = []


__all__ = [
    "CAMERA_STREAMS",
    "RGB_STREAMS",
    "DEPTH_STREAM",
    "DEFAULT_CAMERA_TOPICS",
    "canonical_stream",
    "CameraCache",
    "CameraFrame",
    "Ros2CameraHub",
]
