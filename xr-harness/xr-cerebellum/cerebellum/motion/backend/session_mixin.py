#!/usr/bin/env python3
"""SDK 会话与进程基建（SessionMixin）：句柄构建、心跳、会话初始化与关闭。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。本组是「连接/进程」关注点：__init__ 建通道与线程、_build_calls 缓存 RPC 句柄、_ensure/_close_ros_core 管 ROS2 上下文、_release_stale_control 清掉上一进程遗留的控制权。"""

import collections
import json
import math
import os
import sys
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol, Sequence
from concurrent.futures import ThreadPoolExecutor

import grpc

import vendor_sdk as sdkpb

from camera_hub import (
    DEFAULT_CAMERA_HUB_THREADS,
    DEFAULT_CAMERA_QOS_DEPTH,
    CameraFrame,
    Ros2CameraHub,
)

from .core import DEFAULT_CAMERA_TOPICS, Ros2StateReader
from .core import ArmStateData, RobotStateData, StateReader
from .core import _check_command_result, _float_list, _scalar

# 激活期厂商 RPC 的「瞬态」错误白名单：与 platform/server_obs.py 的
# _preflight_robot_state 同口径（超时/连接抖动可重试，厂商明确拒绝不可重试）。
# 2026-09-10 实测：停止上一个 run 后立即重跑，begin_control 的第一个厂商 RPC 撞上
# 3s deadline → 整个 cycle 被判失败；平台重试又撞上正在收尾的动作锁
# （"another motion operation is active"），白丢 3 拍才恢复。
_TRANSIENT_RPC_CODES = frozenset({"DEADLINE_EXCEEDED", "UNAVAILABLE"})


# 通道层（L1.5 叶子包 bindings/）在 cerebellum/ 根下；motion 进程的 sys.path 只有
# motion/，故显式挂进来。挂不上/装了包但档案坏了 ⇒ 明确告警并让 Ros2StateReader
# 拒起（不静默订到空话题）。挂载只做一次，不在热路径里。
_BINDINGS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _state_topics_from_machine_profile() -> dict:
    """从机器档案取**控制环读口**话题（唯一来源：machine_profiles/<id>/bindings.yaml）。

    M1（2026-09-17）：状态读口的 8 条话题字面量从 motion 侧移除，改由通道层解析。
    这里返回 `{(side, kind): topic}`（左右臂位姿/关节/力 + 夹爪开合，共 8 条）；
    任何失败都抛出去让调用方决定（当前策略是"明确失败"——状态读口订不到正确话题
    比进程起不来危险得多）。

    ⚠️ 用 `vendor_state.reader_topics()` 而不是 `state_topics()`：后者是**通道层视图**
    （12 条，含主臂/主夹爪遥操输入镜像）。把主臂塞给 `Ros2StateReader` 会让 motion
    启动时去等真机当前 build **不发布**的 `/master_*/...`，15 s 后超时崩溃
    （2026-09-17 首次重建镜像时踩到，见 docs/BINDINGS_MIGRATION.md §9.11）。
    """
    if _BINDINGS_ROOT not in sys.path:
        sys.path.insert(0, _BINDINGS_ROOT)
    from bindings import vendor_state as _vendor_state  # noqa: PLC0415

    topics = _vendor_state.reader_topics()
    if not topics:
        raise RuntimeError(
            "[channel-layer] 机器档案没有解析出任何状态族话题"
            "（bindings.yaml 缺 arm.*/gripper.* 绑定？）")
    return topics


def _log_state_channel_table() -> None:
    """启动日志：打印解析后的状态族通道表（换机器时第一眼要看的东西）。

    只读档案（不建任何连接），失败不拦启动——它是给人看的，不是门禁。
    """
    try:
        if _BINDINGS_ROOT not in sys.path:
            sys.path.insert(0, _BINDINGS_ROOT)
        from backend.state_shadow import state_channel_table_lines  # noqa: PLC0415
        from bindings import open_bus  # noqa: PLC0415

        with open_bus() as bus:
            modes = {name: mode for name, mode in bus.modes().items() if mode != "off"}
            print(
                f"[channel-layer] machine={bus.machine_id} "
                f"bus_modes={modes or '（全 off，通道层未启用）'}",
                flush=True,
            )
            for line in state_channel_table_lines(bus):
                print(f"[channel-layer] state\n{line}", flush=True)
    except Exception as exc:  # noqa: BLE001 - 日志失败不影响服务
        print(
            f"[channel-layer] 通道表打印失败（不影响服务）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )


def _task_service(name: str) -> str:
    """厂商任务服务名（M3 第一片）：来自机器档案，环境变量可显式覆盖。

    此前 `/application/request/task_operation` 与 `get_current_task_info` 写死在这里，
    换机器就得改 motion 代码。现在由 `bindings/vendor_task.py` 解析——**内置兜底表也
    在那一层**（厂商名只许住在 bindings/）。解析不出来就返回空串，由调用方明确报错，
    不在 motion 里再抄一份厂商名（那正是这次要消掉的东西）。
    """
    env_name = f"CEREBELLUM_MOTION_TASK_SERVICE_{name.upper()}"
    raw = str(os.environ.get(env_name, "")).strip()
    if raw:
        return raw
    try:
        if _BINDINGS_ROOT not in sys.path:
            sys.path.insert(0, _BINDINGS_ROOT)
        from bindings import vendor_task as _vendor_task  # noqa: PLC0415

        return str(_vendor_task.task_services().get(name) or "")
    except Exception as exc:  # noqa: BLE001 - 解析失败不拦会话建立
        print(
            f"[channel-layer] 任务服务名 {name} 解析失败"
            f"（{type(exc).__name__}: {exc}）",
            flush=True,
        )
        return ""


def _require_task_service(name: str) -> str:
    service = _task_service(name)
    if not service:
        raise RuntimeError(
            f"本机没有解析出任务服务名 {name!r}（机器档案未绑定或通道层不可用）；"
            f"可用 CEREBELLUM_MOTION_TASK_SERVICE_{name.upper()} 显式指定")
    return service


def _state_shadow_from_env() -> object | None:
    """按 `CEREBELLUM_BUS_STATE` 造影分身比对件（`off`/缺省 → None）。

    影分身是**可选**的观测件，缺了不能拦住状态读口——所以这里失败只大声报一行，
    不抛。开关值写错（如 `shdow`）会打出明确原因，现场一眼能看到"没生效、原因是
    拼错"，不会静默变 off。
    """
    try:
        if _BINDINGS_ROOT not in sys.path:
            sys.path.insert(0, _BINDINGS_ROOT)
        from backend.state_shadow import StateShadow  # noqa: PLC0415

        return StateShadow.from_env()
    except Exception as exc:  # noqa: BLE001 - 可选观测件不许拦状态读口
        print(
            f"[state-shadow] 影分身未启用（不影响状态读口）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        return None



def _is_transient_rpc_error(exc: BaseException) -> bool:
    """这个异常是「厂商暂时没答上来」（可重试），还是「厂商拒绝/参数错」（不可重试）。"""
    try:
        code = exc.code()  # grpc.RpcError 才有
    except (AttributeError, TypeError):
        return False
    name = str(getattr(code, "name", code) or "").upper()
    return name in _TRANSIENT_RPC_CODES


class SessionMixin:
    """会话建立与资源收尾（原 backend.py 494-1055 段）。"""

    # 类级默认：离线/测试用 object.__new__ + 手工装属性构造后端（见
    # motion/tests/*）时也要有值，缺省即「保守、不改变旧行为」。
    # 生产值由 __init__ 从 env 解析覆盖。
    _activation_timeout_s: float = 3.0
    _control_keepalive_s: float = 0.0
    _control_keepalive_timer = None
    _control_standby: bool = False

    def __init__(
        self,
        address: str = "127.0.0.1:50051",
        *,
        connect_timeout_s: float = 5.0,
        rpc_timeout_s: float = 3.0,
        heartbeat_interval_s: float = 0.5,
        # The vendor mode switch is followed by an explicit END_POSE retry
        # loop below, so a long unconditional sleep only delays the common
        # fast path.  Keep a short safety settle and let the vendor response
        # determine whether another retry is needed.
        mode_settle_s: float = 0.1,
        state_source: str = "sdk",
        ros_state_max_age_s: float = 0.5,
        ros_state_startup_timeout_s: float = 15.0,
        ros_state_fallback_sdk: bool = False,
        state_reader: StateReader | None = None,
        camera_source: str = "sdk",
        ros_camera_topics: Mapping[str, str] | None = None,
        ros_camera_history_size: int = 64,
        ros_camera_max_age_s: float = 0.5,
        ros_camera_sync_tolerance_ms: int = 80,
        ros_depth_sync_tolerance_ms: int = 100,
        ros_camera_startup_timeout_s: float = 10.0,
        ros_camera_snapshot_timeout_s: float = 1.0,
        ros_camera_fallback_sdk: bool = False,
        camera_hub=None,
    ):
        self.address = address
        self._rpc_timeout_s = float(rpc_timeout_s)
        self._heartbeat_interval_s = float(heartbeat_interval_s)
        self._mode_settle_s = float(mode_settle_s)
        self._state_source = str(state_source).strip().lower()
        if state_reader is not None:
            self._state_source = "ros2"
        if self._state_source not in {"sdk", "ros2"}:
            raise ValueError("state_source must be sdk or ros2")
        self._ros_state_fallback_sdk = bool(ros_state_fallback_sdk)
        self._state_reader: StateReader | None = state_reader
        self._ros_state_max_age_s = float(ros_state_max_age_s)
        self._ros_state_startup_timeout_s = float(
            ros_state_startup_timeout_s
        )
        self._last_state_fallback_warning = 0.0
        self._camera_source = str(camera_source).strip().lower()
        if camera_hub is not None:
            self._camera_source = "ros2"
        if self._camera_source not in {"sdk", "ros2"}:
            raise ValueError("camera_source must be sdk or ros2")
        self._ros_camera_fallback_sdk = bool(ros_camera_fallback_sdk)
        self._camera_hub = camera_hub
        self._ros_camera_topics = dict(
            ros_camera_topics or DEFAULT_CAMERA_TOPICS
        )
        self._ros_camera_history_size = int(ros_camera_history_size)
        self._ros_camera_max_age_s = float(ros_camera_max_age_s)
        self._ros_camera_sync_tolerance_ms = int(
            ros_camera_sync_tolerance_ms
        )
        self._ros_depth_sync_tolerance_ms = int(
            ros_depth_sync_tolerance_ms
        )
        self._ros_camera_startup_timeout_s = float(
            ros_camera_startup_timeout_s
        )
        self._ros_camera_snapshot_timeout_s = float(
            ros_camera_snapshot_timeout_s
        )
        self._last_camera_fallback_warning = 0.0
        if not address.strip():
            raise ValueError("native SDK address must not be empty")
        if min(
            connect_timeout_s,
            self._rpc_timeout_s,
            self._heartbeat_interval_s,
            self._ros_state_max_age_s,
            self._ros_state_startup_timeout_s,
            self._ros_camera_max_age_s,
            self._ros_camera_startup_timeout_s,
            self._ros_camera_snapshot_timeout_s,
        ) <= 0:
            raise ValueError("native SDK timeouts must be positive")

        self._lock = threading.RLock()
        self._camera_lock = threading.Lock()
        self._control_lock = threading.Lock()
        # rclpy 的同一 Node/SingleThreadedExecutor 不能被并发任务服务调用和
        # 动态 pub/sub 回收无序穿插。所有厂商 ROS service RPC 串行化；executor
        # 异常退出时可原地重建，避免一次接管切换把后续退出/回零永久卡死。
        self._task_call_lock = threading.RLock()
        self._task_executor_recovery_lock = threading.Lock()
        # 相机 SDK RPC 读之内共用一个 grpc.Channel —— 多工安全，「并发扇出」统一建在
        # _rpc_executor（见下方部初始化和 _get_camera_images_unlocked），现微线日期为
        # 最大单相机读；dataclass 视图为不可分享帧。
        self._closed = False
        self._control_active = False
        self._control_client_id = ""
        self._heartbeat_error = ""
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._control_idle_grace_s = max(
            0.0, float(os.environ.get("CEREBELLUM_MOTION_CONTROL_GRACE_S", "5.0"))
        )
        # 空闲宽限到期后的「热待机」窗口（见 ControlMixin._enter_hot_standby）：
        # 不退厂商 SDK 会话，只退主臂镜像，下一次 begin_control 直接复用活会话。
        # 0 = 立刻归还控制权（旧行为）。
        self._control_keepalive_s = max(
            0.0,
            float(os.environ.get("CEREBELLUM_MOTION_IDLE_KEEPALIVE_S", "600.0")),
        )
        self._control_keepalive_timer: threading.Timer | None = None
        self._control_standby = False
        # 激活期 RPC 的专属 deadline。厂商自己的 task operation 超时就是 10s，
        # 客户端沿用通用 3s 会在厂商还在切模式时先判 DEADLINE_EXCEEDED——
        # 一个 cycle 就这么白丢（2026-09-11 现场：SetWorkMode 6.5s、
        # SetManipulatorControlMode 6.8s 才返回，机器人其实做成了）。
        self._activation_timeout_s = max(
            0.1,
            float(os.environ.get("CEREBELLUM_MOTION_ACTIVATION_TIMEOUT_S", "12.0")),
        )
        # 激活期瞬态重试预算（见 _call_activation）：0 次 = 关闭重试（旧行为）。
        self._activation_retry_attempts = max(
            1, int(float(os.environ.get("CEREBELLUM_MOTION_ACTIVATION_RETRIES", "3")))
        )
        # 退避必须≥厂商一次模式切换的耗时（实测 0.02–10s）：0.5s 重发只会在
        # 厂商还在忙时把请求排进它的串行队列，越重试越慢。
        self._activation_retry_delay_s = max(
            0.0,
            float(os.environ.get("CEREBELLUM_MOTION_ACTIVATION_RETRY_DELAY_S", "2.0")),
        )
        # 主从跟随（master-slave follow）：软件镜像。此固件的 TASK_TYPE_SDK 任务
        # 在 SDKHandler 里完全忽略 task_operation_request（实测 START 副作用只打
        # operation_type，物理主臂不动；master_arm_mode 仅厂商 INFERENCE 任务消费），
        # 所以 FOLLOW 由小脑自己实现：模型运动控制会话期间，把发给从臂的笛卡尔
        # 目标（厂商约定为各臂中性位姿坐标系，主从一致）同时发布到
        # /master_<side>_arm_cartesian_controller/pose_cmd。
        # realtime 模式全局互斥（实测 2026-08-27）：从臂姿态控制是 mode 6，
        # 主臂 SetControlMode(END_POSE) 会顶成主臂独有的 mode 19 → 只有主臂动、
        # 从臂停摆。正解：投入时把整机切到厂商 INFERENCE_FOLLOW 模式
        # （POSE=21，矩阵同时激活从臂+主臂笛卡尔 QPIK，实机验证）；
        # 解除时会话存活切回 mode 6，会话结束切回 IDLE(1)。
        self._master_follow = os.environ.get(
            "CEREBELLUM_MOTION_MASTER_FOLLOW", "0"
        ).strip().lower() in ("1", "true", "yes", "on")
        # 厂商 realtime 服务缺失/无主臂底层时置 False ——
        # 跟随是可选增强，绝不阻断运动。
        self._master_follow_supported = True
        self._master_follow_active = False
        self._master_follow_failed = ""
        self._master_pose_pubs: dict = {}
        # Replay adjustment temporarily mirrors selected replay poses to the
        # physical master arms without changing the persisted master_follow
        # preference. It remains active between joystick nudges until the
        # platform confirms or cancels takeover.
        self._replay_master_follow_active = False
        # master_arm_mode 的会话归属跟踪：此固件的 TASK_TYPE_SDK 不回填
        # InferenceInfo（实测 echo 恒 0 / controller_mode 恒 0），厂商不回读——
        # 模式只是 START 时前向兼容地下发，真相由「我们用什么模式起的会话」记账。
        # None = 会话不是我们起的或不存在。跟随行为本身不依赖该字段。
        self._sdk_started_mode: int | None = None
        # 活动遥操任务的种类（"pure" | "pure_direct" | "takeover_native" |
        # "takeover_direct"）：厂商真推理任务可走原生快速接管；本平台
        # VLA 走 TASK_TYPE_SDK，厂商任务管理器不允许对 SDK 任务发
        # INFERENCE_TAKEOVER。SDK 接管因此保留原 SDK 任务/心跳，只热切
        # 厂商 ENDPOSE_TELEOP 控制器矩阵和 databridge 控制通道；不启
        # PURE，因为该固件的 PURE START 会无条件插入 ALL_HOMING。
        # 纯人工遥操（主臂）也默认走同一条小脑桥（"pure_direct"）——厂商
        # PURE 任务的夹爪按原始量直传，System0 抓夹反转开关对它无效；
        # env CEREBELLUM_MOTION_PURE_DIRECT=0 才回落厂商 PURE 任务。
        # STOP 必须按实际启动的种类收尾。
        self._teleop_task_kind = "pure"
        # SDK/VLA 原地接管的数据桥。厂商 databridge 只有全局 enable_control，
        # 无法把双臂与左右夹爪分开投入；让厂商桥直接跟随确认后的扳机值，
        # 会把未全闭的夹爪瞬间写成全闭。模型接管改为复用厂商主臂反馈、
        # 控制器模式和原生控制 topic，由本桥对两侧夹爪分别做 soft-pickup。
        self._takeover_bridge_ctx: dict | None = None
        # During the model -> direct-teleop handoff, discard any model frame
        # still waiting in the normal pose publisher.  A stale frame arriving
        # after the first master sample feels like a short backward tug.
        self._takeover_bridge_transition = False
        # Optional task trajectory sink installed by ActionController.  It is
        # called by the teleop bridge only after both arm pose messages have
        # been published, so formal master-arm control becomes replayable.
        self._trajectory_recorder: Callable[..., None] | None = None
        self._teleop_trajectory_source = "teleop"
        self._control_idle_timer: threading.Timer | None = None
        self._control_generation = 0
        self._last_left_gripper: float | None = None
        self._last_right_gripper: float | None = None
        # gripper-G is driven by the ROS2 gripper controller topics, NOT the SDK
        # gRPC SetPosition (verified: SDK SetPosition does not move this gripper;
        # /<side>_gripper_controller/commands does). State readback likewise comes
        # from /<side>_gripper/joint_states; the SDK GetPosition reads ~0 always.
        self._gripper_fb = {"left": None, "right": None}
        self._gripper_fb_lock = threading.Lock()
        self._gripper_pending: dict[str, float] = {}
        self._gripper_pending_lock = threading.Lock()
        self._gripper_pending_event = threading.Event()
        self._gripper_worker_stop = threading.Event()
        self._gripper_worker_thread: threading.Thread | None = None
        self._gripper_ros_ready = False
        self._gripper_pubs = {}
        self._pose_ros_ready = False
        self._pose_pubs = {}
        # Cartesian DDS publication can block when the recorder/databridge
        # subscribers fall behind. Keep the 160 Hz control scheduler free by
        # handing the newest dual-arm frame to a dedicated publisher thread.
        self._pose_pending: (
            tuple[tuple[float, ...], tuple[float, ...], int, float] | None
        ) = None
        self._pose_pending_lock = threading.Lock()
        self._pose_pending_event = threading.Event()
        self._pose_worker_stop = threading.Event()
        self._pose_worker_thread: threading.Thread | None = None
        # 时间对齐原则（t_consume 真源修复）：入队即返回意味着「轨迹点在指令
        # 尚未真正发出时就打了戳」，且 newest-wins 丢弃的旧帧从未到达机械臂
        # 却照样入轨迹。每条入队帧配一个序号，发布循环把「真正 publish 的
        # 墙钟 / 被顶替 / 接管丢弃 / 发布失败」记进这本台账，controller 在
        # chunk 边界回读，把轨迹点戳改写成真实 publish 时刻并标记未送达点。
        self._pose_cmd_seq = 0
        self._pose_delivery_journal: collections.deque = collections.deque(
            maxlen=65536)
        self._pose_delivery_lock = threading.Lock()
        self._pose_delivery_condition = threading.Condition(self._pose_delivery_lock)
        self._pose_superseded_total = 0
        self._pose_dropped_takeover_total = 0
        self._pose_publish_failed_total = 0
        # 发布节奏台账（2026-09-11「连续快起快停第二轮开始卡」归因新增）。
        # 发布线程每帧记 {相邻发布间隔 gap、入队→发布中继 relay、构帧、DDS
        # 调用耗时、本线程 run_delay 增量}；controller 在 chunk 边界汇总成
        # p50/p95/max 落 pose_delivery 台账。这是「指令流本身是否破碎」的直接
        # 真值：干净轮 mean 6.26ms/max 12ms，退化轮 mean 7.5-8.8ms/p99 25-33ms
        # ——机械臂的走走停停就是它的下游表现。`gap` 用 -1 标记「本 chunk 的
        # 第一帧」（没有上一帧可比），汇总时剔除。
        self._pose_publish_samples: collections.deque = collections.deque(
            maxlen=8192)
        self._pose_publish_lock = threading.Lock()
        self._pose_publish_last_mono = 0.0
        self._pose_publish_frame_index = 0
        # /proc/self/task/<tid>/schedstat 第二列（runqueue 等待纳秒）的最近采样：
        # 增量涨 = 「就绪但没 CPU」，不涨而发布仍断口 = GIL 或 DDS 阻塞。
        self._pose_run_delay_last_ns = 0
        # SDK state readback cache: the VLA motion hot path must never wait on
        # vendor state RPCs (one get_state costs 250-600 ms and previously
        # serialized with the 160 Hz pose loop under the backend lock). A
        # dedicated refresher thread keeps a recent snapshot; get_state()
        # returns it instantly so watcher/GUI/diagnostics polling cannot
        # convoy-lock or stall the trajectory pacing loop.
        self._state_lock = threading.Lock()
        self._state_cache: RobotStateData | None = None
        self._state_cache_unix_ms = 0.0
        self._state_refresh_stop = threading.Event()
        self._state_refresh_thread: threading.Thread | None = None
        self._state_refresh_active_s = max(
            0.05, float(os.environ.get("CEREBELLUM_MOTION_STATE_REFRESH_ACTIVE_S", "0.5"))
        )
        self._state_refresh_idle_s = max(
            0.5, float(os.environ.get("CEREBELLUM_MOTION_STATE_REFRESH_IDLE_S", "2.0"))
        )
        self._arm_command_transport = os.environ.get(
            "CEREBELLUM_MOTION_ARM_COMMAND_TRANSPORT", "ros_topic"
        ).strip().lower()
        if self._arm_command_transport not in ("ros_topic", "sdk_grpc"):
            raise ValueError(
                "CEREBELLUM_MOTION_ARM_COMMAND_TRANSPORT must be ros_topic or sdk_grpc"
            )
        self._rpc_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="vendor-sdk-camera",
        )
        self._channel = grpc.insecure_channel(
            address,
            options=[
                ("grpc.max_send_message_length", 16 * 1024 * 1024),
                ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ],
        )
        self._last_camera_hub_error: Exception | None = None
        try:
            grpc.channel_ready_future(self._channel).result(
                timeout=float(connect_timeout_s)
            )
            self._build_calls()
            self._ensure_gripper_ros()  # ROS2 gripper pub/sub ready before the readiness get_state
            if self._arm_command_transport == "ros_topic":
                # Create the high-rate pose publishers during service startup so
                # DDS discovery is complete before the first trajectory begins.
                self._ensure_pose_ros()
            if self._state_source == "ros2" and self._state_reader is None:
                # 启动即打印「本机解析出来的状态通道表」——换 system0 时第一眼看的
                # 就是这几行（话题来自档案，不是代码里的字面量）。
                _log_state_channel_table()
                self._state_reader = Ros2StateReader(
                    backend_name=self.name,
                    max_age_s=self._ros_state_max_age_s,
                    startup_timeout_s=self._ros_state_startup_timeout_s,
                    node_name=f"cerebellum_state_{uuid.uuid4().hex[:8]}",
                    # 夹爪反馈单源化：状态线程顺手喂 _gripper_fb（见
                    # pose_mixin._ensure_gripper_ros 的说明）。
                    gripper_sink=self.note_gripper_feedback,
                    # 状态话题来自机器档案（M1 2026-09-17 起），本文件不再带
                    # 任何厂商话题字面量。解析失败直接抛（订错话题比起不来更贵）。
                    topics=_state_topics_from_machine_profile(),
                    # 影分身比对（D4）：CEREBELLUM_BUS_STATE=shadow|on 才非 None；
                    # 只读只记账，绝不影响状态读口。
                    shadow=_state_shadow_from_env(),
                )
            if self._camera_source == "ros2" and self._camera_hub is None:
                self._camera_hub = self._build_camera_hub()
            # Do not expose our own port until the SDK Server can return a
            # complete state.  Its gRPC channel commonly becomes reachable a
            # few seconds before end-pose / joint telemetry is populated, so a
            # single readiness read makes the container crash-loop during an
            # otherwise normal robot startup.
            self._wait_for_initial_state()
            print(
                f"[cerebellum-motion] state_source={self._state_source}; "
                f"camera_source={self._camera_source}",
                flush=True,
            )
        except Exception:
            if self._camera_hub is not None:
                self._camera_hub.close()
                self._camera_hub = None
            if self._state_reader is not None:
                self._state_reader.close()
                self._state_reader = None
            self._close_ros_core()
            self._channel.close()
            self._rpc_executor.shutdown(wait=True)
            raise

    def _build_camera_hub(self):
        """构造 ROS2 相机 hub；**失败不致命**（降级成 None + 一条说明日志）。

        2026-09-17 现场：前置相机帧率掉到 ~7 fps 的那段时间，hub 在
        `startup_timeout_s`（缺省 10 s）窗口里凑不齐"同步三视图"，构造抛
        `TimeoutError: timed out waiting for a fresh synchronized camera snapshot`
        ⇒ 整个 motion 进程退出 ⇒ `restart: unless-stopped` 把它变成崩溃重启循环；
        每次重启又给相机发布者多挂一个读者，DDS 图上该话题的读者越滚越多
        （实测到 181 个），把相机侧也一起拖垮。

        相机是**观测**，不是控制：这里按不可用降级（`_camera_hub = None`），
        相机读口沿用既有语义——`CEREBELLUM_MOTION_CAMERA_FALLBACK_SDK=true`
        （站点默认）时走 SDK 兜底；为 false 时如实报"相机 hub 未配置"。
        无论如何，**机械臂服务不该被一路相机带走**。
        """
        try:
            hub = Ros2CameraHub(
                self._ros_camera_topics,
                history_size=self._ros_camera_history_size,
                max_age_s=self._ros_camera_max_age_s,
                rgb_sync_tolerance_ms=self._ros_camera_sync_tolerance_ms,
                depth_sync_tolerance_ms=self._ros_depth_sync_tolerance_ms,
                startup_timeout_s=self._ros_camera_startup_timeout_s,
                snapshot_timeout_s=self._ros_camera_snapshot_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 - 相机起不来不该拖垮控制面
            self._last_camera_hub_error = exc
            print(
                f"[cerebellum-motion] 相机 hub 起不来（{type(exc).__name__}: {exc}）"
                "——按**不可用**降级：状态/发令/接管不受影响；相机读口走 "
                "CEREBELLUM_MOTION_CAMERA_FALLBACK_SDK 决定的兜底（缺省 SDK）",
                flush=True,
            )
            return None
        self._last_camera_hub_error = None
        # 相机线生效配置一次性落日志（2026-09）：三视角对不对得齐由
        # sync_tolerance_ms / max_age_s / history_size 三个数决定，而它们全部
        # 来自 env——包内健康档（camera_hub.config）与这行日志互为印证。
        print(
            f"[camera-hub] 生效配置: source={getattr(self, '_camera_source', 'ros2')} "
            f"sync_tolerance_ms={self._ros_camera_sync_tolerance_ms:g} "
            f"depth_sync_tolerance_ms={self._ros_depth_sync_tolerance_ms:g} "
            f"max_age_s={self._ros_camera_max_age_s:g} "
            f"history_size={self._ros_camera_history_size} "
            f"qos_depth={DEFAULT_CAMERA_QOS_DEPTH} "
            f"threads={DEFAULT_CAMERA_HUB_THREADS} "
            f"fallback_sdk={self._ros_camera_fallback_sdk}",
            flush=True)
        return hub

    def _camera_hub_unavailable_reason(self) -> str:
        """相机读口不可用的原因（自检/诊断用；有 hub 或没失败过则返回空串）。"""
        if self._camera_hub is not None:
            return ""
        exc = self._last_camera_hub_error
        return f"{type(exc).__name__}: {exc}" if exc is not None else ""

    def camera_totals(self) -> dict:
        """相机线累计吞吐台账（收窗时落进录制健康档，2026-09）。

        无 hub（SDK 兜底/相机源不是 ros2）→ 如实报 `source` 与原因，而不是
        编一组 0 出来：`pushed=0` 与「根本没有 hub」是两件事。"""
        hub = self._camera_hub
        if hub is None:
            return {
                "source": str(getattr(self, "_camera_source", "") or "none"),
                "available": False,
                "reason": self._camera_hub_unavailable_reason(),
                "streams": {},
                "config": {},
            }
        try:
            result = dict(hub.totals())
        except Exception as exc:  # noqa: BLE001 - 台账是增强，绝不上抛
            return {
                "source": str(getattr(self, "_camera_source", "") or "none"),
                "available": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "streams": {},
                "config": {},
            }
        result["source"] = str(getattr(self, "_camera_source", "") or "ros2")
        result["available"] = True
        result["reason"] = ""
        return result

    def _wait_for_initial_state(self) -> None:
        timeout_s = max(
            0.0,
            float(os.environ.get("CEREBELLUM_SDK_READY_TIMEOUT_S", "180")),
        )
        interval_s = max(
            0.05,
            float(os.environ.get("CEREBELLUM_SDK_READY_INTERVAL_S", "2")),
        )
        deadline = time.monotonic() + timeout_s
        attempt = 0
        last_error: Exception | None = None
        print(
            f"[cerebellum-motion] waiting for SDK state at {self.address} "
            f"(timeout={timeout_s:g}s)",
            flush=True,
        )
        while True:
            attempt += 1
            try:
                self.get_state()
                print(
                    f"[cerebellum-motion] SDK state ready after "
                    f"{attempt} attempt(s)",
                    flush=True,
                )
                return
            except Exception as exc:
                last_error = exc

            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                raise RuntimeError(
                    f"SDK state not ready after {timeout_s:g}s: "
                    f"{type(last_error).__name__}: {last_error}"
                ) from last_error
            if attempt == 1 or attempt % 10 == 0:
                print(
                    f"[cerebellum-motion] SDK state not ready "
                    f"(attempt {attempt}): {type(last_error).__name__}: "
                    f"{last_error}",
                    flush=True,
                )
            time.sleep(min(interval_s, remaining_s))

    def _build_calls(self) -> None:
        self._heartbeat = sdkpb.rpc(
            self._channel, "/xr.sdk.State/HeartBeat", sdkpb.HeartbeatResponse
        )
        self._set_work_mode = sdkpb.rpc(
            self._channel, "/xr.sdk.System/SetWorkMode", sdkpb.ExecutionResult
        )
        self._set_manipulator_mode = sdkpb.rpc(
            self._channel,
            "/xr.sdk.RobotControl/SetManipulatorControlMode",
            sdkpb.ExecutionResult,
        )
        # 主从跟随软件镜像：主臂 SDK 套索模式切换（END_POSE=0 → realtime 19）。
        # GetControlMode 在 realtime 非 18/19 时（如 IDLE=1）会被拒，所以只装
        # SetControlMode。
        self._master_calls = {}
        for side in ("left", "right"):
            service = (
                "MasterLeftArm" if side == "left" else "MasterRightArm"
            )
            self._master_calls[side] = sdkpb.rpc(
                self._channel,
                f"/xr.sdk.{service}/SetControlMode",
                sdkpb.ExecutionResult,
            )

        self._arm_calls = {}
        for side in ("left", "right"):
            service = (
                "LeftArmController" if side == "left" else "RightArmController"
            )
            prefix = f"/xr.sdk.{service}"
            self._arm_calls[side] = {
                "get_pose": sdkpb.rpc(
                    self._channel, f"{prefix}/GetEndPose", sdkpb.PoseStamped
                ),
                "get_joints": sdkpb.rpc(
                    self._channel, f"{prefix}/GetJointStates", sdkpb.JointState
                ),
                "get_wrench": sdkpb.rpc(
                    self._channel,
                    f"{prefix}/GetWrenchExtLocal",
                    sdkpb.WrenchStamped,
                ),
                "set_pose": sdkpb.rpc(
                    self._channel, f"{prefix}/SetEndPose", sdkpb.ExecutionResult
                ),
            }

        self._gripper_calls = {}
        for side in ("left", "right"):
            service = (
                "LeftGripperController"
                if side == "left"
                else "RightGripperController"
            )
            prefix = f"/xr.sdk.{service}"
            self._gripper_calls[side] = {
                "get": sdkpb.rpc(
                    self._channel, f"{prefix}/GetPosition", sdkpb.GripperPosition
                ),
                "set": sdkpb.rpc(
                    self._channel, f"{prefix}/SetPosition", sdkpb.ExecutionResult
                ),
            }

        self._get_front = sdkpb.rpc(
            self._channel,
            "/xr.sdk.HeadCamera/GetRGBImage",
            sdkpb.CompressedImage,
        )
        self._get_depth = sdkpb.rpc(
            self._channel,
            "/xr.sdk.HeadCamera/GetDepthImage",
            sdkpb.CompressedImage,
        )
        self._get_left_camera = sdkpb.rpc(
            self._channel,
            "/xr.sdk.LeftArmCamera/GetRawImage",
            sdkpb.CompressedImage,
        )
        self._get_right_camera = sdkpb.rpc(
            self._channel,
            "/xr.sdk.RightArmCamera/GetRawImage",
            sdkpb.CompressedImage,
        )

    def _call(self, call, request, *, timeout_s: float | None = None):
        if self._closed:
            raise RuntimeError("native SDK backend is closed")
        if timeout_s is None:
            timeout_s = self._rpc_timeout_s
        return call(request, timeout=timeout_s)

    def _call_activation(self, call, request, *, what: str):
        """激活期厂商 RPC（心跳 / SetWorkMode / SetManipulatorControlMode）的瞬态重试。

        激活不是运动指令，重发幂等；而它偏偏最容易撞上瞬态——上一个控制会话刚收起、
        厂商还在切模式时，一次 deadline 超时就会把整个 cycle 判失败。这里只对
        瞬态错误重试，厂商明确拒绝（is_success=False / 参数错）照旧立刻抛出。

        这些 RPC 不用通用 deadline（_rpc_timeout_s，3s，为运动/状态读设的）：
        厂商的模式切换是「等控制栈落定」的多秒操作（实测正常 0.02–1.3s，慢时
        3–10s，厂商自己的 task operation 超时就是 10s），3s 会在机器人其实做成
        了的时候先判超时。改用 CEREBELLUM_MOTION_ACTIVATION_TIMEOUT_S（默认 12s，
        略高于厂商 10s，好让厂商的明确失败浮出来而不是被我们截断）。
        重发预算/退避由 CEREBELLUM_MOTION_ACTIVATION_RETRIES / _RETRY_DELAY_S 调。
        """
        last_exc = None
        for attempt in range(self._activation_retry_attempts):
            try:
                return self._call(
                    call, request, timeout_s=self._activation_timeout_s
                )
            except Exception as exc:  # noqa: BLE001 - 分类型决定是否重试
                if (attempt == self._activation_retry_attempts - 1
                        or not _is_transient_rpc_error(exc)):
                    raise
                last_exc = exc
                delay = self._activation_retry_delay_s * (attempt + 1)
                print(
                    f"[motion-recovery] {what} 瞬态 {type(exc).__name__}: {exc}；"
                    f"{delay:.1f}s 后重试（{attempt + 2}/{self._activation_retry_attempts}）",
                    flush=True,
                )
                time.sleep(delay)
        raise last_exc  # pragma: no cover - 循环内必然 return 或 raise

    @staticmethod
    def _check_execution(name: str, result) -> None:
        if result.is_success:
            return
        detail = result.error_message or "command rejected"
        raise RuntimeError(f"{name}: [{result.error_code}] {detail}")

    def _send_heartbeat(self, client_id: str, *, tolerate_transient: bool = False) -> None:
        request = sdkpb.HeartbeatRequest(client_id=client_id)
        # 周期性心跳（看护线程每一拍调用）不重试：失败在那里是「会话可能已死」的
        # 看护信号，重试只会掩盖它；只有激活期的首跳容忍瞬态（见 begin_control）。
        if tolerate_transient:
            response = self._call_activation(self._heartbeat, request, what="Heartbeat")
        else:
            response = self._call(self._heartbeat, request)
        if not response.success:
            raise RuntimeError("native SDK heartbeat was rejected")

    def _ensure_ros_core(self) -> None:
        """Idempotently init rclpy + one shared node + a background spin
        executor. Used by both the SDK-task starter and the ROS2 gripper path."""
        if getattr(self, "_ros_core_ready", False):
            return
        import rclpy
        from rclpy.executors import SingleThreadedExecutor
        if not rclpy.ok():
            rclpy.init(args=None)
        self._task_rclpy = rclpy
        self._task_node = rclpy.create_node("agent_control_sdk")
        self._task_executor = SingleThreadedExecutor()
        self._task_executor.add_node(self._task_node)
        self._task_stop = threading.Event()
        # 在飞窗口信号（2026-09-11）：只有 _task_call 有请求在路上时 spin 线程
        # 才真正 spin —— 空转 20Hz 白烧 23% 核（线程普查实测）。
        self._task_inflight = threading.Event()
        # 订阅在用信号（2026-09-11 二次修复）：任务节点上若挂订阅，必须显式
        # 登记需求，否则按需 spin 会饿死回调（当年接管桥「主臂位姿数据未就绪」
        # DEADLINE_EXCEEDED 的根因）。2026-09-16 起接管桥迁独立节点/executor
        # （teleop_mixin._ensure_bridge_ros），本事件暂无使用者；保留机制给
        # 任务节点上的将来订阅兜底。
        # （原「控制会话夹爪反馈」需求已于 2026-09-11 资源审计中移除：
        #   那份订阅与状态线程重复，改为由状态线程喂 _gripper_fb。）
        self._task_bridge_demand = threading.Event()
        self._task_thread = threading.Thread(
            target=self._task_spin, name="agent-control-ros2", daemon=True
        )
        self._task_thread.start()
        self._ros_core_ready = True

    def _close_ros_core(self) -> None:
        """Stop the backend-owned ROS executor and release its global context."""
        if not getattr(self, "_ros_core_ready", False):
            return
        stop_event = getattr(self, "_task_stop", None)
        if stop_event is not None:
            stop_event.set()
        executor = getattr(self, "_task_executor", None)
        node = getattr(self, "_task_node", None)
        if executor is not None:
            try:
                if node is not None:
                    executor.remove_node(node)
            finally:
                executor.shutdown(timeout_sec=1.0)
        thread = getattr(self, "_task_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        if node is not None:
            node.destroy_node()
        # 接管桥常驻节点/executor 一并收（桥的订阅/发布器在完成时按 ctx
        # 拆过了，这里只收壳）。若桥仍在活动，spin 线程会随节点失效自行
        # 退出下一个 spin_once；进程级关闭路径允许这个宽松收尾。
        bridge_executor = getattr(self, "_bridge_executor", None)
        bridge_node = getattr(self, "_bridge_node", None)
        if bridge_executor is not None:
            try:
                if bridge_node is not None:
                    bridge_executor.remove_node(bridge_node)
            finally:
                bridge_executor.shutdown(timeout_sec=1.0)
        if bridge_node is not None:
            bridge_node.destroy_node()
        self._bridge_executor = None
        self._bridge_node = None
        self._bridge_ros_ready = False
        rclpy = getattr(self, "_task_rclpy", None)
        if rclpy is not None and rclpy.ok():
            rclpy.shutdown()
        self._task_thread = None
        self._task_executor = None
        self._task_node = None
        self._ros_core_ready = False

    def _ensure_task_ros(self) -> None:
        """Add the two SDK-task services to the shared ROS node. Idempotent."""
        if getattr(self, "_task_ready", False):
            return
        self._ensure_ros_core()
        from protocol.srv import TaskOperation, GetCurrentTaskInfo
        self._task_op_client = self._task_node.create_client(
            TaskOperation, _require_task_service("task_operation"))
        self._task_info_client = self._task_node.create_client(
            GetCurrentTaskInfo, _require_task_service("current_task_info"))
        self._task_ready = True

    def _release_stale_control(self, reason: str) -> None:
        """Immediately end a held control session that survives past inactive
        motion (idle-grace reuse), bypassing the grace timer.

        Vendor TASK operations (homing, teleoperation, …) are rejected while an
        SDK session's heartbeat owns the robot. The controller already refuses
        vendor task ops while a motion operation is busy, so any session still
        up at this point is a stale graceful hold and safe to drop. The vendor
        notices the drop only after heartbeats stop arriving, hence callers
        retry the subsequent vendor call for a short settle window."""
        with self._control_lock:
            held = self._heartbeat_thread is not None
        if held:
            self.end_control(reason)

    # Vendor task manager ids (live firmware EnumTaskType/EnumTeleoperationType/
    # EnumTeleMode/EnumTeleoperatorType — see protocol/*.msg in the vendor image):
    _TASK_TYPE_TELEOPERATION = 1
    _TASK_TYPE_INFERENCE = 2
    _TASK_TYPE_SDK = 5
    _TELE_OP_TYPE_PURE = 1
    # 推理中接管（厂商 EnumTeleoperationType=INFERENCE_TAKEOVER）：原生从在投推理
    # 会话接管。携带 InferenceTakeOverRequest；REQUEST_TYPE_REALTIME_START = 实时
    # 接管——跳过厂商自己的主臂对齐与接管后全身回零（PURE 遥操任务 START 会做
    # 「模式切换全身回零」——双臂退回初始位，本平台的对齐链路已替代其主臂对齐）。
    _TELE_OP_TYPE_INFERENCE_TAKEOVER = 3
    _TAKEOVER_REQUEST_REALTIME_START = 2
    _TELE_OPERATOR_DEFAULT = 1  # TELEOPERATOR_TYPE_MASTER_ARM（机械臂主臂）
    _TELE_MODE_DEFAULT = 1      # TELE_MODE_MASTER_ARM_JOINT_CONTROL（主臂关节控制）

    # 遥操接管前的主臂映射对齐：主从跟随开着时主臂本就在实时镜像从臂——遥操
    # RUNNING 瞬间主从位姿天然一致，衔接无缝；跟随未开时主臂停在任意外界
    # 位姿，厂商任务一 RUNNING 便把主臂当前位姿当从臂目标（从臂会“跳”）。
    # 对齐方式：同跟随镜像走 INFERENCE_FOLLOW 控制器矩阵，把从臂当前
    # end_pose 持续喂给主臂 QPIK（厂家约定主从中性坐标系一致）。
    # 时序关键：投送线程从 begin 一直活到遥操 RUNNING（贯穿释放 SDK 把持与
    # START/RUNNING 等待）——对齐窗口与遥操接管之间绝不能有悬空帧：主臂的
    # 位置保持一撤就会机械回落（操作员看到的“对齐后自动归零”）。
    _TELEOP_ALIGN_DEFAULT_S = 1.0
    _TELEOP_ALIGN_PUB_HZ = 50
    # 实机 databridge 配置：G-gripper 主扳机原始量程 [0, 1.53]，无人扣压
    # 时 joint_states=1.53，完全扣下接近 0。按钮直接交权后，扳机值只用于
    # 左右夹爪各自的 soft-pickup 防跳变，不再作为双臂交权门。
    _MASTER_TRIGGER_RELEASED = 1.53
    _MASTER_TRIGGER_PRESSED = 0.0
    _TAKEOVER_TRIGGER_TIMEOUT_S = 30.0
    # Match the normal Cartesian command cadence closely enough that a master
    # pose update is not made to wait behind a 100 Hz bridge tick.
    _TAKEOVER_BRIDGE_HZ = 160.0
    _TAKEOVER_BRIDGE_READY_TIMEOUT_S = 1.0
    _TAKEOVER_GRIPPER_PICKUP_TOLERANCE_PERCENT = 5.0
    # 当前 System0 使用 G-gripper：实时 controller 与厂商 cx002
    # g_gripper_max_position 都是 1.53。URDF 的 1.89 是机械模型上限，
    # 不是当前控制器接受的有效目标；通用/ARX 夹爪的 4.5 更不能混用。
    _GRIPPER_MAX_POSITION = 1.53

    _SYSTEM0_CONFIG_PATH = "/data/cerebellum/system0.json"
    _TAKEOVER_REQUEST_PREFIX = "platform-takeover-"
