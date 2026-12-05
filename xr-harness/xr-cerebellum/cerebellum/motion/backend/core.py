#!/usr/bin/env python3
"""backend 共享内核：机械臂状态/观测数据形状 + Ros2StateReader + 厂商 SDK 常量。

从 motion/backend.py（2026-09 拆分）平移：dataclass 字段、时间戳来源判定、机器人状态读口与 REALTIME_MODE_* 常量逐字不变。其余 backend 模块只从本模块取这些定义，于是「数据形状」与「某个 SDK 适配器」解耦：离线回放、测试与上层协议只依赖数据形状，不需要 grpc 许可或活着的 ROS2 节点。"""

import collections
import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Mapping, Protocol, Sequence

import grpc

from camera_hub import DEFAULT_CAMERA_TOPICS, CameraFrame, Ros2CameraHub
from .body_state import BodyStateCache

@dataclass
class ArmStateData:
    end_pose: list[float]
    gripper: float
    joints_pos: list[float] = field(default_factory=list)
    joints_vel: list[float] = field(default_factory=list)
    wrench_local: list[float] = field(default_factory=list)
    # 关节电流（上游 JointState.effort；为空保持 []，导出侧如实留空）
    joints_cur: list[float] = field(default_factory=list)
    # 夹爪电机电流（夹爪 joint_states 的 effort[0]；抓夹零点校准（独立维护
    # 操作）与状态面板共用。无该信号的后端保持 0）。
    gripper_effort: float = 0.0


@dataclass
class BodyStateData:
    head_pos: list[float] = field(default_factory=list)
    lift: list[float] = field(default_factory=list)
    velocity_decomposed: list[float] = field(default_factory=list)
    timestamp_unix_ms: int = 0
    timestamp_source: str = ""
    error: str = ""
    expires_at_unix_ms: int = 0


@dataclass
class RobotStateData:
    timestamp_unix_ms: int
    backend: str
    left: ArmStateData
    right: ArmStateData
    # 时间对齐原则：timestamp_unix_ms 的来源。header = 每条遥测样本自带
    # 消息头戳（状态产生时刻）；mixed = 部分样本缺头戳（那些样本用接收
    # 时刻补齐）；read = 读取时刻（本地墙钟）。
    timestamp_source: str = "read"
    body: BodyStateData | None = None


@dataclass
class EncodedImageData:
    data: bytes
    format: str
    frame_id: str
    timestamp_unix_ms: int
    # header = 消息头戳（帧产生时刻，t_frame 真源）；fallback = 头戳缺失/
    # 为零时用本地接收墙钟顶替——消费方必须按读取时刻对待，不可当 t_frame。
    timestamp_source: str = "header"
    # 该相机流的帧序号（ROS2 hub 按流单调自增）：判断「这一拍抓到的是不是新
    # 帧」的唯一无歧义判据。头戳做不到——它是毫秒量化的墙钟（同一张图被两拍
    # 读到会给同一个头戳），而且 hub 为凑齐同步三帧回退到旧锚点时头戳会倒退，
    # 头戳判重会把那张旧帧当成新帧存成乱序。非 hub 源（vendor SDK 兜底）恒
    # 0 = 无身份，消费方退化回头戳判重。
    sequence: int = 0


@dataclass
class RobotRgbObservationData:
    timestamp_unix_ms: int
    camera_front: EncodedImageData
    camera_left: EncodedImageData
    camera_right: EncodedImageData
    # header = 全部相机头戳取 max（帧产生时刻）；mixed/fallback = 有帧缺
    # 头戳被读取时刻顶替过 —— 枢轴消费方（replay 采样）据此标记可信度。
    timestamp_source: str = "header"


def _obs_timestamp_source(*images: EncodedImageData | None) -> str:
    """观测枢轴 ts 的来源：全真 = header；部分顶替 = mixed；全部顶替 = fallback。"""
    sources = [
        getattr(image, "timestamp_source", "header")
        for image in images if image is not None
    ]
    if not sources:
        return "header"
    headers = sum(1 for source in sources if source == "header")
    return ("header" if headers == len(sources)
            else "fallback" if not headers else "mixed")


def _percentile(values: Sequence[float], q: float) -> float:
    """最近邻分位（不插值）：q∈[0,1]，空输入返回 0.0。

    发布节奏台账一个 chunk 只有 ~321 个样本，插值与最近邻的差别远小于我们要
    分辨的量级（6.26ms vs 30-42ms），取最近邻换零依赖与可复现。"""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return 0.0
    index = int(round(max(0.0, min(1.0, float(q))) * (len(ordered) - 1)))
    return ordered[index]


@dataclass
class RobotObservationData(RobotRgbObservationData):
    # None = rgb_only fetch (proto GetObs rgb_only=True skips the vendor depth read).
    depth: EncodedImageData | None = None


class StateReader(Protocol):
    def get_state(self) -> RobotStateData: ...

    def close(self) -> None: ...


class Ros2StateReader:
    """Continuously cache the robot state topics in one read-only ROS2 node."""

    # 话题不再由本类自带（M1 2026-09-17）：一律从机器档案取，见
    # bindings/vendor_state.py 的 reader_topics()。保留 _TOPICS 只为两件事：
    #   1. 读口键的**形状**（(side, kind)）与所需条数（8 条，缺一即启动超时）；
    #   2. 构造方未注入 topics 时的显式兜底（旧调用点/mock 路径），值为空串会让
    #      _wait_until_ready 立刻报"缺话题"，而不是静默订到错话题。
    # ⚠️ 注入的 topics **必须恰好**是这 8 个键（多也不行）：多出来的通道（例如
    # 主臂遥操输入镜像）会被一起等待/判新鲜，真机不发布它们时 motion 直接起不来
    # ——2026-09-17 首次重建镜像就是这个回归（§9.11）。构造时明确拒绝，别等超时。
    _TOPICS: dict[tuple[str, str], str] = {
        ("left", "pose"): "",
        ("right", "pose"): "",
        ("left", "joints"): "",
        ("right", "joints"): "",
        ("left", "wrench"): "",
        ("right", "wrench"): "",
        ("left", "gripper"): "",
        ("right", "gripper"): "",
    }

    def __init__(
        self,
        *,
        backend_name: str,
        max_age_s: float = 0.25,
        startup_timeout_s: float = 10.0,
        node_name: str = "agent_control_state_reader",
        gripper_sink: Callable[[str, float], None] | None = None,
        topics: Mapping[tuple[str, str], str] | None = None,
        body_topics: Mapping[str, str] | None = None,
        shadow: object | None = None,
    ):
        self._backend_name = str(backend_name)
        # 影分身比对（M1 第四片，D4 安全阀）：`CEREBELLUM_BUS_STATE=shadow|on` 时
        # 由 backend/state_shadow.StateShadow 提供；缺省 None = 逐字不变的行为。
        # 它只读、只记账，任何异常都在 get_state() 里被吞掉，绝不影响权威链路。
        self._shadow = shadow
        # 状态话题来源（M1）：调用方从 bindings/vendor_state.reader_topics() 传入；
        # 未传则退回本类 _TOPICS（空串 = 明确"没人给我话题"，启动即报缺话题）。
        # 校验按**必需读口键**（_TOPICS 的形状）来判，而不是按"调用方给了几条"——
        # 否则传个空字典反而静默通过，读口一个话题都不订。
        self._topics: dict[tuple[str, str], str] = dict(
            topics if topics is not None else self._TOPICS)
        missing_topics = sorted(
            f"{key[0]}/{key[1]}" for key in self._TOPICS
            if not str(self._topics.get(key) or "").strip())
        if missing_topics:
            raise ValueError(
                "Ros2StateReader 缺少状态话题（应由机器档案提供，见 "
                "bindings/vendor_state.reader_topics）: " + ", ".join(missing_topics))
        extra_topics = sorted(
            f"{key[0]}/{key[1]}" for key in self._topics if key not in self._TOPICS)
        if extra_topics:
            raise ValueError(
                "Ros2StateReader 只接受控制环读口（"
                + ", ".join(f"{key[0]}/{key[1]}" for key in self._TOPICS)
                + "）；多出来的通道会被一起等待并判新鲜，真机不发布它们时本服务起不来。"
                "遥操输入镜像（主臂/主夹爪）请留在通道层，用 "
                "bindings/vendor_state.reader_topics() 取读口话题。多传了: "
                + ", ".join(extra_topics))
        # 夹爪反馈的去处（2026-09-11 单源化）：本节点已经以 400Hz 收
        # /<side>_gripper/joint_states，把同一个值顺手交给 backend 的
        # _gripper_fb，替掉 SDK 任务节点上那份重复订阅——那份订阅让任务节点
        # 常驻 23% 核（唤醒 ~800/s = 2 topic × 400Hz 的同进程二次反序列化）。
        self._gripper_sink = gripper_sink
        self._max_age_s = float(max_age_s)
        self._startup_timeout_s = float(startup_timeout_s)
        if self._max_age_s <= 0 or self._startup_timeout_s <= 0:
            raise ValueError("ROS2 state timeouts must be positive")

        self._condition = threading.Condition()
        self._samples: dict[
            tuple[str, str], tuple[tuple[float, ...], float, int]
        ] = {}
        self._closed = False
        self._rclpy = None
        self._owns_context = False
        self._node = None
        self._executor = None
        self._thread: threading.Thread | None = None
        self._subscriptions = []
        self._body_topics = dict(body_topics or {})
        self._body = (BodyStateCache(max_age_s=self._max_age_s, configured=self._body_topics)
                      if self._body_topics else None)
        # P0 卡顿归因（2026-09-11）：状态这条线是本进程里除相机之外的第二大
        # GIL 占用——实测 /left_arm/joint_states 与 wrench 各 200 Hz，4 条流
        # 合计 800+ 回调/秒全落在这一个单线程 executor 上。这里只累计「回调
        # 进入→样本落缓存」的耗时与条数，5 s 打一行；rclpy/DDS 的反序列化在
        # executor 里、发生在这之前，二者之差即 executor 侧开销。
        self._stats: dict[str, float] = {
            "pose": 0, "joints": 0, "wrench": 0, "gripper": 0,
            "cb_ms": 0.0, "cb_count": 0,
        }
        self._stats_lock = threading.Lock()
        self._metrics_thread: threading.Thread | None = None

        try:
            import rclpy
            from geometry_msgs.msg import PoseStamped, WrenchStamped
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.qos import (
                DurabilityPolicy,
                HistoryPolicy,
                QoSProfile,
                ReliabilityPolicy,
            )
            from sensor_msgs.msg import JointState

            self._rclpy = rclpy
            if not rclpy.ok():
                rclpy.init(args=None)
                self._owns_context = True
            self._node = rclpy.create_node(node_name)
            self._executor = SingleThreadedExecutor()
            self._executor.add_node(self._node)
            qos = QoSProfile(
                history=HistoryPolicy.KEEP_LAST,
                depth=1,
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.VOLATILE,
            )
            for side in ("left", "right"):
                self._subscriptions.extend(
                    [
                        self._node.create_subscription(
                            PoseStamped,
                            self._topics[(side, "pose")],
                            lambda message, arm=side: self._dispatch(
                                "pose", arm, self._on_pose, message),
                            qos,
                        ),
                        self._node.create_subscription(
                            JointState,
                            self._topics[(side, "joints")],
                            lambda message, arm=side: self._dispatch(
                                "joints", arm, self._on_joints, message),
                            qos,
                        ),
                        self._node.create_subscription(
                            WrenchStamped,
                            self._topics[(side, "wrench")],
                            lambda message, arm=side: self._dispatch(
                                "wrench", arm, self._on_wrench, message),
                            qos,
                        ),
                        self._node.create_subscription(
                            JointState,
                            self._topics[(side, "gripper")],
                            lambda message, arm=side: self._dispatch(
                                "gripper", arm, self._on_gripper, message),
                            qos,
                        ),
                    ]
                )
            if self._body is not None:
                # Optional measured body channels share this read-only node;
                # they never enter the eight mandatory arm topics/cache.
                body_qos = QoSProfile(
                    history=HistoryPolicy.KEEP_LAST, depth=1,
                    reliability=ReliabilityPolicy.BEST_EFFORT,
                    durability=DurabilityPolicy.VOLATILE,
                )
                for key, topic in self._body_topics.items():
                    try:
                        message_type = JointState
                        if key == "odom":
                            from nav_msgs.msg import Odometry
                            message_type = Odometry
                        self._subscriptions.append(self._node.create_subscription(
                            message_type, topic,
                            lambda message, kind=key: self._body.update(kind, message),
                            body_qos,
                        ))
                    except Exception as exc:
                        self._body.unavailable(key, f"subscription unavailable ({exc})")
            self._thread = threading.Thread(
                target=self._spin,
                name="agent-control-state-ros2",
                daemon=True,
            )
            self._thread.start()
            self._metrics_thread = threading.Thread(
                target=self._metrics_loop,
                name="agent-control-state-metrics",
                daemon=True,
            )
            self._metrics_thread.start()
            self._wait_until_ready()
        except Exception:
            self.close()
            raise

    @staticmethod
    def _header_stamp_ms(message) -> int:
        """消息自带头戳（毫秒）；缺头/零戳返回 0 —— 不在这里静默顶替。"""
        header = getattr(message, "header", None)
        stamp = getattr(header, "stamp", None)
        if stamp is None:
            return 0
        value = int(getattr(stamp, "sec", 0)) * 1000 + int(
            getattr(stamp, "nanosec", 0)) // 1_000_000
        return value if value > 0 else 0

    def _store(self, side: str, field: str, values: Sequence[float],
               stamp_unix_ms: int = 0) -> None:
        sample = (
            tuple(float(value) for value in values),
            time.monotonic(),
            int(time.time() * 1000),
            # 时间对齐原则：样本的产生时刻（消息头戳）；0 = 消息没带，
            # 组装时按接收时刻补齐并在 timestamp_source 里如实标记。
            int(stamp_unix_ms or 0),
        )
        with self._condition:
            if self._closed:
                return
            self._samples[(side, field)] = sample
            self._condition.notify_all()

    def _dispatch(self, kind: str, side: str, handler, message) -> None:
        """回调入口计时（P0 归因）：比裸回调只多两次 perf_counter。"""
        started = time.perf_counter()
        try:
            handler(side, message)
        finally:
            with self._stats_lock:
                self._stats[kind] = self._stats.get(kind, 0) + 1
                self._stats["cb_ms"] = (
                    self._stats.get("cb_ms", 0.0)
                    + (time.perf_counter() - started) * 1000.0)
                self._stats["cb_count"] = self._stats.get("cb_count", 0) + 1

    def _metrics_loop(self) -> None:
        """每 5 s 一行状态回调吞吐（与 camera-hub 指标行同款口径）。

        只覆盖回调体（Python 侧）；rclpy/DDS 反序列化发生在 executor 里、在这
        之前——发布线程的 run_delay 与断口能把「卡在回调」和「卡在反序列化」
        分开。"""
        kinds = ("pose", "joints", "wrench", "gripper")
        previous = {kind: 0 for kind in kinds}
        last = time.monotonic()
        while not self._closed:
            time.sleep(5.0)
            now = time.monotonic()
            elapsed = max(1e-6, now - last)
            with self._stats_lock:
                current = {
                    kind: int(self._stats.get(kind, 0)) for kind in kinds
                }
                cb_ms = float(self._stats.get("cb_ms", 0.0))
                cb_count = int(self._stats.get("cb_count", 0))
                self._stats["cb_ms"] = 0.0
                self._stats["cb_count"] = 0
            if self._closed:
                return
            rates = ", ".join(
                f"{kind}={(current[kind] - previous[kind]) / elapsed:.1f}"
                for kind in kinds
            )
            print(
                f"[state-reader] inbound msg/s: {rates}"
                f" | cb_ms={cb_ms:.1f} callbacks={cb_count}",
                flush=True,
            )
            previous = current
            last = now

    def status(self) -> dict:
        """指标读口（测试与诊断）：计数不重置。"""
        with self._stats_lock:
            return dict(self._stats)

    def _on_pose(self, side: str, message) -> None:
        pose = message.pose
        self._store(
            side,
            "pose",
            (
                pose.position.x,
                pose.position.y,
                pose.position.z,
                pose.orientation.x,
                pose.orientation.y,
                pose.orientation.z,
                pose.orientation.w,
            ),
            self._header_stamp_ms(message),
        )

    def _on_joints(self, side: str, message) -> None:
        position = tuple(message.position)
        velocity = tuple(message.velocity)
        if not position:
            return
        # effort = 关节电流（云端解析的 follow_*_joint_cur）；上游可能整段缺省，
        # 此时保持空段，解码侧按「count,pos,vel,cur?」兼容。
        effort = tuple(message.effort) if message.effort else ()
        self._store(side, "joints", (len(position), *position, *velocity, *effort),
                    self._header_stamp_ms(message))

    def _on_wrench(self, side: str, message) -> None:
        wrench = message.wrench
        self._store(
            side,
            "wrench",
            (
                wrench.force.x,
                wrench.force.y,
                wrench.force.z,
                wrench.torque.x,
                wrench.torque.y,
                wrench.torque.z,
            ),
            self._header_stamp_ms(message),
        )

    def _on_gripper(self, side: str, message) -> None:
        if message.position:
            value = float(message.position[0])
            # 电机电流一并落缓存（effort 可能整段缺省或缺字段，如实记 0）——
            # 抓夹零点校准与状态面板靠它辅助判断，位置冻结时它比位置诚实。
            effort_seq = getattr(message, "effort", None) or ()
            effort = float(effort_seq[0]) if effort_seq else 0.0
            self._store(side, "gripper", (value, effort),
                        self._header_stamp_ms(message))
            sink = self._gripper_sink
            if sink is not None:
                try:
                    sink(side, value)
                except Exception:  # noqa: BLE001 - 兜底反馈坏了不影响状态主路径
                    pass

    def _spin(self) -> None:
        try:
            subs = [
                sub
                for sub in getattr(self, "_subscriptions", ())
                if hasattr(sub, "handle")
                and hasattr(sub, "callback")
                and hasattr(sub, "msg_type")
            ]
            if not subs:
                self._executor.spin()
                return
            poll_s = max(
                0.0005,
                float(os.environ.get("CEREBELLUM_STATE_POLL_S", "0.002")),
            )
            while not self._closed:
                any_msg = False
                for sub in subs:
                    while not self._closed:
                        with sub.handle:
                            msg_info = sub.handle.take_message(
                                sub.msg_type, False
                            )
                        if msg_info is None:
                            break
                        any_msg = True
                        sub.callback(msg_info[0])
                if not any_msg:
                    time.sleep(poll_s)
        except Exception as exc:
            if not self._closed:
                print(
                    f"[robocontrol-rpc] ROS2 state executor failed: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )

    def _missing_locked(self) -> list[str]:
        return [
            topic
            for key, topic in self._topics.items()
            if key not in self._samples
        ]

    def _wait_until_ready(self) -> None:
        deadline = time.monotonic() + self._startup_timeout_s
        with self._condition:
            while not self._closed:
                missing = self._missing_locked()
                if not missing:
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "timed out waiting for ROS2 state topics: "
                        + ", ".join(missing)
                    )
                self._condition.wait(remaining)
        raise RuntimeError("ROS2 state reader closed during startup")

    def get_state(self) -> RobotStateData:
        now = time.monotonic()
        with self._condition:
            if self._closed:
                raise RuntimeError("ROS2 state reader is closed")
            missing = self._missing_locked()
            if missing:
                raise RuntimeError(
                    "ROS2 state topics have no data: " + ", ".join(missing)
                )
            stale = [
                f"{self._topics[key]}={now - sample[1]:.3f}s"
                for key, sample in self._samples.items()
                if now - sample[1] > self._max_age_s
            ]
            if stale:
                raise RuntimeError(
                    f"ROS2 state is stale (limit {self._max_age_s:.3f}s): "
                    + ", ".join(sorted(stale))
                )
            samples = dict(self._samples)

        def arm(side: str) -> ArmStateData:
            joints = samples[(side, "joints")][0]
            joint_count = int(joints[0])
            # 兼容两种存储形态：旧 (count, pos, vel) / 新 (count, pos, vel, cur)。
            tail = len(joints) - 1 - joint_count
            has_cur = tail > joint_count
            gripper_sample = samples[(side, "gripper")][0]
            return ArmStateData(
                end_pose=list(samples[(side, "pose")][0]),
                gripper=float(gripper_sample[0]),
                # 兼容旧一元组 (pos,) / 新二元组 (pos, effort)。
                gripper_effort=(float(gripper_sample[1])
                                if len(gripper_sample) > 1 else 0.0),
                joints_pos=list(joints[1 : 1 + joint_count]),
                joints_vel=list(joints[1 + joint_count
                                        : 1 + 2 * joint_count]),
                joints_cur=(list(joints[1 + 2 * joint_count
                                        : 1 + 3 * joint_count])
                            if has_cur else []),
                wrench_local=list(samples[(side, "wrench")][0]),
            )

        # 时间对齐原则：单样本时间戳优先用消息头戳（产生时刻）；缺的样本用
        # 接收时刻补齐并在来源里如实标记——观察侧拿到的 ts 不再是「读取时刻
        # 冒充产生时刻」。
        sample_list = list(samples.values())
        stamped = sum(1 for sample in sample_list if sample[3] > 0)
        source = ("header" if stamped == len(sample_list)
                  else "mixed" if stamped else "read")
        result = RobotStateData(
            timestamp_unix_ms=max(
                sample[3] or sample[2] for sample in sample_list),
            backend=self._backend_name,
            left=arm("left"),
            right=arm("right"),
            timestamp_source=source,
            body=(BodyStateData(**self._body.snapshot()) if self._body is not None else None),
        )
        # 影分身（D4）：同一拍交给通道层比对，只记账、不参与返回。
        # 这里必须"不可能抛"——比对坏了也不许影响运动控制的状态读口。
        shadow = self._shadow
        if shadow is not None:
            try:
                shadow.compare_state(result)
            except Exception:  # noqa: BLE001 - 权威链路优先
                pass
        return result

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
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
        # 影分身总线也一起关（它自己开了一条额外的订阅；不关会把 DDS 节点留成孤儿）。
        shadow, self._shadow = self._shadow, None
        if shadow is not None:
            try:
                shadow.close()
            except Exception:  # noqa: BLE001 - 关停失败不向上抛
                pass



def _teleop_frame_worth_recording(
        published_sequence: dict, recorded_sequence: dict) -> bool:
    """遥操桥记点门（F5.2，replay-alignment-audit.md 症状 3）。

    旧门要求左右臂**都**发了新位姿才记一点——操作员单臂完全静止（该侧 DDS
    源不再发帧）时 accepted_both 永假，整个会话 0 个轨迹点，回放里人工段只剩
    区间没有轨迹。任一臂有真实发过的帧就是一条实际离开本桥的双臂指令：照记，
    两侧序号各自独立消费（静止侧记的是它被持续重发的最新保持值——那同样是
    该臂真实在执行的命令）。"""
    return any(
        published_sequence.get(side, 0) > recorded_sequence.get(side, 0)
        for side in ("left", "right")
    )


class RobotBackend(Protocol):
    name: str

    def begin_control(self, client_id: str) -> None: ...

    def end_control(self, reason: str = "") -> None: ...

    def get_state(self) -> RobotStateData: ...

    def get_rgb_obs(self) -> RobotRgbObservationData: ...

    def get_obs(self, *, include_depth: bool = True) -> RobotObservationData: ...

    def camera_totals(self) -> dict:
        """相机线累计吞吐台账（可选能力；缺省 = 该后端没有相机线可报）。

        消费方（录制健康档）必须容忍这个缺省形状——mock/网关后端没有 ROS2
        相机 hub，报「不可用 + 原因」比编一组 0 诚实。"""
        return {"source": "none", "available": False,
                "reason": "backend has no camera hub", "streams": {},
                "config": {}}

    def send_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
        left_gripper: float,
        right_gripper: float,
    ) -> None: ...

    def send_arm_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> None: ...

    def send_grippers(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool = False,
    ) -> None: ...

    def close(self) -> None: ...


def _float_list(value) -> list[float]:
    return [float(item) for item in value]


def _scalar(value) -> float:
    if isinstance(value, (list, tuple)):
        if not value:
            raise RuntimeError("empty gripper state")
        value = value[0]
    else:
        try:
            value = value.item()
        except AttributeError:
            pass
        if not isinstance(value, (int, float)):
            try:
                value = list(value)[0]
            except (TypeError, IndexError):
                pass
    return float(value)


def _check_command_result(name: str, result) -> None:
    if result not in (None, 0):
        raise RuntimeError(f"{name} rejected command: {result!r}")


# 主从跟随（软件镜像）：厂商 realtime 控制器模式（protocol/msg/EnumControllerMode）。
# 关键实机结论（2026-08-27）：
# - realtime 模式全局互斥。Master{Left,Right}Arm/SetControlMode(END_POSE=0) 让
#   sdk_server 把整机切到 CONTROLLER_MODE_MASTER_ARM_POSE(19)——主臂独有模式，
#   会顶掉从臂姿态控制的 mode 6（从臂停摆，实测"只有主臂动、从臂不动"）。
# - 正解是厂商自带的 INFERENCE_FOLLOW 模式（为推理中"主臂跟随+随时接管"设计）：
#   mode 21 (POSE_INFERENCE_FOLLOW) 的控制器矩阵同时激活从臂笛卡尔 QPIK 和
#   主臂笛卡尔 QPIK（实机 ListControllers 验证）；mode 20 是对应的关节版。
#   我们把发给从臂的同一 PoseStamped 镜像发布到主臂 QPIK 的 pose_cmd 话题即可。
# - 解除跟随：会话仍存活时切回从臂独控的 mode 6（不打断从臂姿态保持），
#   会话结束时切回 IDLE(1)。
REALTIME_MODE_IDLE = 1
REALTIME_MODE_SLAVE_END_POSE = 6  # sdk_server 从臂末端姿态控制的常规模式
REALTIME_MODE_ENDPOSE_TELEOP = 13  # 从臂笛卡尔 + 主臂重力补偿（无回零任务）
REALTIME_MODE_POSE_INFERENCE_FOLLOW = 21  # 从臂+主臂笛卡尔 QPIK 同激活
REALTIME_MODE_STATUS_SUCCESS = 1  # SwitchControllerMode: STATUS_SUCCESS
