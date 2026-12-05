#!/usr/bin/env python3
"""遥操接管桥（TeleopMixin）：接管桥的建立/收尾与手动对齐。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。接管桥有三种进入形态（回放/交接/遥操），物理动作与握手对齐集中在此。"""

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

from .core import (REALTIME_MODE_ENDPOSE_TELEOP, REALTIME_MODE_IDLE,
                   REALTIME_MODE_SLAVE_END_POSE, _percentile, _scalar,
                   _teleop_frame_worth_recording)

# 夹爪指令去重容差：与模型发布路径（pose_mixin 夹爪去重）同款 abs_tol。
_GRIPPER_ABS_TOL = 1e-6


def _env_float(env_name: str, default: float, lo: float, hi: float) -> float:
    """浮点环境旋钮：缺省/非法 → 内建默认；越界 → 钳到 [lo, hi]。"""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        return float(default)
    return min(float(hi), max(float(lo), value))


def _quat_dot(a, b) -> float:
    """两四元数内积（a、b 均为 [x,y,z,w]）。"""
    return (a[0] * b[0] + a[1] * b[1] +
            a[2] * b[2] + a[3] * b[3])


def _quat_slerp_t(a, b, t: float):
    """按比例 t 插值两四元数（返回 [x,y,z,w]）。

    2026-09-16 teleop_diag 台账判据：快速转腕时从臂姿态误差 p50≈22°，
    scmd→spose 互相关滞后≈0ms——是幅度跟不上（控制器速度饱和），不是
    延迟。所以姿态整形用最短弧 slerp 限每拍角增量，与位置限步同款。"""
    dot = _quat_dot(a, b)
    # 最短弧：反向时翻转 b，避免绕远路。
    if dot < 0.0:
        b = (-b[0], -b[1], -b[2], -b[3])
        dot = -dot
    if dot > 1.0:
        dot = 1.0
    theta = math.acos(dot)
    if theta < 1e-6:
        # 近重合：线性外推即可，避免 0/0。
        return tuple(v + (w - v) * t for v, w in zip(a, b))
    sin_theta = math.sin(theta)
    wa = math.sin((1.0 - t) * theta) / sin_theta
    wb = math.sin(t * theta) / sin_theta
    return tuple(wa * x + wb * y for x, y in zip(a, b))


class _PoseShaper:
    """单侧位姿速度整形器（2026-09-16「跟手」第二档：指令整形）。

    teleop_diag 台账（20260916-183035）：主臂快动时帧级指令速度冲到
    1.4-1.5 m/s，从臂 cartesian 控制器（ZVD 整形 + se3 低通 + QP 限幅 +
    MIT 大阻尼的 200Hz 位置跟踪器）实际天花板 ~0.5 m/s，差值积分成
    5-13cm 跟踪误差，停手后还要追 0.3-1.1s——「快了就跟不上」的根因。

    整形策略：维护一个 shaped 位姿，每收到新目标，沿差向量推进至多
    v_max·Δt（Δt 取与上一拍的真实间隔，钳 [1/bridge_hz 上限, 0.05]s）；
    姿态同拍限 ω_max·Δt（slerp 参数 = 角预算/角距）。效果：误差从开环
    堆积变为 ≤ v_max·Δt 的有界滞后，从臂满速平滑跟。

    语义保证：
      - 慢速/静止零影响：步长预算内 shaped == target 直通（数值原样）；
      - 首帧直接采用目标（起桥瞬间从当前位姿出发不产生附加跳变——
        桥本身先发 hold、软离合匹配后才动，此时从臂就在目标附近）；
      - 目标回退（主臂往回走）同样被推进逻辑覆盖：差向量变向即反追，
        无需特殊分支。

    线程模型：仅订阅回调线程调用（桥 executor 单线程），无锁。"""

    __slots__ = ("v_max", "w_max", "_last_t", "_shaped", "_target")

    def __init__(self, v_max: float, w_max: float):
        self.v_max = float(v_max)
        self.w_max = float(w_max)
        self._last_t = None
        self._shaped = None
        self._target = None

    def shape(self, values, now: float):
        """输入主臂位姿元组，返回应发布的 (shaped_tuple, was_clipped)。

        was_clipped：本拍是否被限幅（打点统计用；直通时 False）。"""
        target = tuple(float(v) for v in values)
        if self._shaped is None:
            # 首帧：以目标为起点（见类注释）。
            self._shaped = target
            self._last_t = now
            self._target = target
            return target, False
        dt = now - self._last_t
        # 主臂瞬时断流后的首拍 dt 会偏大，钳到 50ms：不把停顿当成
        # 「允许一次大步跳」的预算；上界 1ms 防除零/时钟回退。
        dt = min(0.05, max(1e-3, dt))
        self._last_t = now
        self._target = target
        shaped = self._shaped
        # 位置：沿差向量推进 v_max·dt。
        dx = target[0] - shaped[0]
        dy = target[1] - shaped[1]
        dz = target[2] - shaped[2]
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        budget = self.v_max * dt
        clipped = False
        if dist <= budget or dist < 1e-12:
            new_pos = (target[0], target[1], target[2])
        else:
            scale = budget / dist
            new_pos = (shaped[0] + dx * scale,
                       shaped[1] + dy * scale,
                       shaped[2] + dz * scale)
            clipped = True
        # 姿态：slerp 参数 = 角预算 / 角距。
        dot = _quat_dot(shaped[3:7], target[3:7])
        if dot < 0.0:
            dot = -dot
        angle = 2.0 * math.acos(min(1.0, dot))
        angle_budget = self.w_max * dt
        if angle <= angle_budget or angle < 1e-9:
            new_quat = (target[3], target[4], target[5], target[6])
        else:
            new_quat = _quat_slerp_t(shaped[3:7], target[3:7],
                                     angle_budget / angle)
            clipped = True
        self._shaped = new_pos + new_quat
        return self._shaped, clipped


def _bridge_pose_shapers(v_max: float, w_max: float):
    """左右各一个整形器；v_max<=0 或 w_max<=0 → 整形整体关闭（直通）。

    关闭语义与 A/B 优化其它 env 开关一致：出问题一键回落旧行为。"""
    if v_max <= 0.0 or w_max <= 0.0:
        return None
    return {"left": _PoseShaper(v_max, w_max),
            "right": _PoseShaper(v_max, w_max)}


def _gripper_command_unchanged(last_published, command, abs_tol) -> bool:
    """夹爪指令未实质变化（厂商 teleoperation「发布即清、不重放陈旧帧」的
    本地版 T2）：静止时不上总线，运动时满速直通。"""
    return last_published is not None and \
        abs(float(command) - float(last_published)) <= abs_tol


class TeleopMixin:
    """接管桥与手动对齐（原 1277-1758 段）。"""

    def _ensure_bridge_ros(self) -> None:
        """接管桥专用 ROS 节点 + executor（幂等，节点常驻复用）。

        B5（2026-09-15「接管不丝滑」根因①的进程内解法）：桥的 4 订阅
        （主臂位姿 200Hz×2 + 扳机）与回调内发布从 _task_node 迁出，不再与
        厂商 service RPC、模型发布器共享单线程 executor——对齐厂商
        databridge「高频链路独立回调组」的隔离等级（upstream/databridge
        high_freq_callback_group.h），也根除了 2026-09-11 的按需 spin
        饿死类事故（桥的 executor 不再依赖需求登记）。自旋线程随桥生灭
        （_takeover_bridge_begin / _takeover_bridge_finish）。"""
        if getattr(self, "_bridge_ros_ready", False):
            return
        self._ensure_ros_core()
        from rclpy.executors import SingleThreadedExecutor
        self._bridge_node = self._task_rclpy.create_node(
            "cerebellum_takeover_bridge")
        self._bridge_executor = SingleThreadedExecutor()
        self._bridge_executor.add_node(self._bridge_node)
        self._bridge_ros_ready = True

    def _bridge_spin(self, stop_event: threading.Event) -> None:
        """桥 executor 自旋：接管窗口要求 200Hz 回调零排队，期间常转。

        瞬态错误处理与 _task_spin 同款：动态销毁订阅/发布器时 rclpy 偶发
        InvalidHandle，杀线程会让桥停摆（从任务节点时期继承的教训）。"""
        # 与 160Hz 模型发布线程同档（-8）：回调内发布是桥的最热路径。
        self._raise_publish_thread_priority()
        while not stop_event.is_set():
            try:
                self._bridge_executor.spin_once(timeout_sec=0.05)
            except Exception as exc:
                if stop_event.is_set():
                    return
                print(
                    "[teleop-takeover] bridge executor transient error; "
                    f"continuing: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                time.sleep(0.02)

    def _takeover_bridge_begin(
        self,
        pickup_state: dict | None = None,
        *,
        trajectory_source: str | None = None,
    ) -> dict:
        """建立 SDK/VLA 人工接管桥，但先不向从臂投送。

        `publish=False`（默认，厂商一致）时本桥只订阅不发布：转发与夹爪交给
        厂商 databridge 的进程内直通；下面是 `publish=True`（小脑桥逃生门）
        的行为。

        厂商 databridge 没有 per-gripper enable，不能用于带夹爪软接管的
        无缝交权。本桥仍使用厂商发布的主臂 Pose/JointState、模式 13 和原生
        控制器 topic；只把转发与夹爪离合放在小脑侧。双臂在确认后立即转发，
        不受夹爪离合状态影响；左右夹爪分别保持接管前反馈值，扳机实际进入
        该侧匹配值 ±tolerance（默认 5%，env 可调）后才独立接通。

        2026-09-16「跟手优化」（对照 upstream/databridge + teleoperation）：
        ①桥迁独立 node+executor（B5）；②扳机订阅 depth 1（T1 只留最新）；
        ③夹爪输出「变化才发」（T2 发布即清，静止零出流）；④链路 1s 打点
        （T6 无观测不调参）；⑤位姿速度整形（teleop_diag 台账定位：从臂
        ~0.5m/s 天花板 vs 1.5m/s 帧级指令 → 误差积分，见 _PoseShaper）。
        """
        self._ensure_task_ros()
        self._ensure_gripper_ros()
        self._ensure_bridge_ros()
        from geometry_msgs.msg import PoseStamped
        from sensor_msgs.msg import JointState
        from std_msgs.msg import Float64MultiArray

        bridge_node = self._bridge_node
        # 执行通路（2026-09-17）：False = 厂商 databridge 一致模式，本桥只订阅
        # 不发布（转发与夹爪交给厂商进程内直通），订阅保留给轨迹录制/诊断/存活观察。
        publish = bool(getattr(self, "_takeover_bridge_publish", True))
        # A3（2026-09-16）：桥节拍与软离合死区环境化，现场可调；默认值与
        # 原类常量一致（安全语义不变）。
        bridge_hz = _env_float(
            "CEREBELLUM_MOTION_TAKEOVER_BRIDGE_HZ",
            self._TAKEOVER_BRIDGE_HZ, 30.0, 500.0)
        pickup_tolerance = _env_float(
            "CEREBELLUM_MOTION_TAKEOVER_GRIPPER_PICKUP_TOLERANCE_PERCENT",
            self._TAKEOVER_GRIPPER_PICKUP_TOLERANCE_PERCENT, 0.0, 50.0)
        # 指令整形（2026-09-16 第二档，默认关闭=对齐厂商直通语义）：
        # 帧帧直通是厂商 databridge/teleoperation 的行为，实测从臂能力
        # （p99≈0.5m/s）高于任何合理钳位，限幅只加滞后（详见 env 注释）。
        # 旋钮保留：现场确需限速时设 SHAPE_V_MAX > 0 打开。
        shapers = _bridge_pose_shapers(
            _env_float("CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX", 0.0,
                       0.0, 2.0),
            _env_float("CEREBELLUM_MOTION_TAKEOVER_SHAPE_W_MAX_DEG", 180.0,
                       0.0, 1440.0) * math.pi / 180.0)

        pickup_state = pickup_state if isinstance(pickup_state, dict) else {}
        trajectory_source = str(
            trajectory_source
            or getattr(self, "_teleop_trajectory_source", "teleop")
            or "teleop"
        )
        holds = pickup_state.get("holds")
        if not isinstance(holds, dict) or any(
                side not in holds for side in ("left", "right")):
            try:
                state = self.get_state()
                holds = {
                    side: max(0.0, min(
                        self._GRIPPER_MAX_POSITION,
                        float(getattr(state, side).gripper),
                    ))
                    for side in ("left", "right")
                }
            except Exception:
                with self._gripper_fb_lock:
                    holds = {
                        side: max(0.0, min(
                            self._GRIPPER_MAX_POSITION,
                            float(self._gripper_fb.get(side) or 0.0),
                        ))
                        for side in ("left", "right")
                    }

        condition = threading.Condition()
        stop_event = threading.Event()
        active_event = threading.Event()
        latest = {
            "poses": {},
            "pose_updated": {},
            "pose_sequence": {"left": 0, "right": 0},
            "published_sequence": {"left": 0, "right": 0},
            "triggers": dict(pickup_state.get("triggers") or {
                "left": None, "right": None}),
            "grippers": dict(holds),
        }
        # D3（2026-09-17 跟手整改）：看门狗阈值按实测主臂周期自适应。旧实现
        # 固定 period*1.5≈9.4ms，而主臂实测约 100Hz(10ms)——每一帧都会被判
        # 「停流」，于是每拍多一路重发（重复帧），既加总线负载，也让
        # teleop_diag 的重复帧比例失真。观测需要 ≥2 个间隔才生效，避免起桥
        # 或长停顿的首拍把阈值抬高；同时给自适应值设上限，看门狗永远保持
        # 「最多 100ms 必有一拍」的安全语义。
        pose_period = {"left": None, "right": None}
        pose_gap_count = {"left": 0, "right": 0}
        pose_last_cb = {"left": 0.0, "right": 0.0}
        stale_factor = _env_float(
            "CEREBELLUM_MOTION_TAKEOVER_WATCHDOG_FACTOR", 3.0, 1.0, 20.0)
        stale_cap_s = 0.10
        configured_reverse = pickup_state.get("gripper_reverse")
        gripper_reverse = (
            configured_reverse if isinstance(configured_reverse, bool)
            else self._system0_gripper_reverse())
        supplied_pickup = pickup_state.get("pickup")
        pickup = (
            dict(supplied_pickup)
            if isinstance(supplied_pickup, dict)
            and all(side in supplied_pickup for side in ("left", "right"))
            else {
                side: self._gripper_to_trigger_percent(
                    value, reverse=gripper_reverse)
                for side, value in holds.items()
            }
        )
        latched = {"left": False, "right": False}
        # 接通首帧仍发 hold，下一帧才跟随扳机，消除越过阈值的采样步进。
        latch_first_frame = {"left": False, "right": False}
        # D4（2026-09-17）：latch 判定前移到扳机回调后，命中信息先落这里，
        # 由夹爪线程（非热路径）打印，回调里绝不 print。
        pending_latch_log = {"left": None, "right": None}
        # A4（2026-09-16）桥链路打点：计数器全部累计，_arm_stream 每秒对
        # 上一个窗口做差汇总（teleoperation control_channel_monitor 同节奏；
        # 热路径上只做原子级自增，不加锁——丢一两个计数不影响对账）。
        stats = {
            "pose_samples": {"left": 0, "right": 0},
            "pose_published": {"left": 0, "right": 0},
            "pose_cb_ms": collections.deque(maxlen=512),
            "trigger_samples": {"left": 0, "right": 0},
            "gripper_published": {"left": 0, "right": 0},
            "gripper_skipped": {"left": 0, "right": 0},
            "watchdog_resends": {"left": 0, "right": 0},
            # 整形打点：被限幅的样本数（另一侧 = 直通样本）。
            "pose_shaped_clipped": {"left": 0, "right": 0},
            "last_snapshot": {},
            "last_summary_mono": time.monotonic(),
        }
        # 厂商一致模式（publish=False）不建任何指令发布器：从臂指令由厂商
        # databridge 发布，本桥再发就是两个写者抢同一条话题。
        publishers = {}
        if publish:
            publishers = {
                side: {
                    "pose": bridge_node.create_publisher(
                        PoseStamped,
                        # Match the vendor databridge's latest-sample queue.  A
                        # deep reliable queue makes a slow controller consume old
                        # master poses and is perceived as teleop lag.
                        f"/{side}_arm_cartesian_controller/pose_cmd", 1),
                    "gripper": bridge_node.create_publisher(
                        Float64MultiArray,
                        # A2（2026-09-16）：输出已「变化才发」去重，队列同样只留
                        # 最新一帧；深队列只会让慢控制器消费旧夹爪目标。
                        f"/{side}_gripper_controller/commands", 1),
                }
                for side in ("left", "right")
            }
        subscriptions = []

        def _pose_callback(side: str):
            def _on_pose(message) -> None:
                pose = getattr(message, "pose", None)
                if pose is None:
                    return
                stats["pose_samples"][side] += 1
                values = (
                    float(pose.position.x), float(pose.position.y),
                    float(pose.position.z), float(pose.orientation.x),
                    float(pose.orientation.y), float(pose.orientation.z),
                    float(pose.orientation.w),
                )
                now_cb = time.monotonic()
                with condition:
                    latest["poses"][side] = values
                    previous_cb = pose_last_cb[side]
                    if previous_cb > 0.0:
                        gap = min(0.5, max(1e-3, now_cb - previous_cb))
                        if pose_gap_count[side] >= 1:
                            current = pose_period[side]
                            pose_period[side] = (
                                gap if current is None else
                                0.9 * current + 0.1 * gap)
                        pose_gap_count[side] += 1
                    pose_last_cb[side] = now_cb
                    latest["pose_updated"][side] = now_cb
                    latest["pose_sequence"][side] += 1
                    sequence = latest["pose_sequence"][side]
                    condition.notify_all()
                # Publish on the input callback's critical path once the
                # controller has handed ownership to the bridge. This removes
                # the extra scheduler tick from the old 160 Hz forwarding loop.
                # The periodic worker below remains a hold/watchdog path.
                if not active_event.is_set() or stop_event.is_set():
                    return
                if not publish:
                    # 厂商一致模式：本桥不下发任何指令；订阅只服务轨迹录制、
                    # teleop_diag 与存活观察。
                    return
                if shapers is not None:
                    shaped_values, clipped = shapers[side].shape(
                        values, time.perf_counter())
                    if clipped:
                        stats["pose_shaped_clipped"][side] += 1
                else:
                    shaped_values = values
                outgoing = PoseStamped()
                outgoing.header.stamp = bridge_node.get_clock().now().to_msg()
                outgoing.pose.position.x = shaped_values[0]
                outgoing.pose.position.y = shaped_values[1]
                outgoing.pose.position.z = shaped_values[2]
                outgoing.pose.orientation.x = shaped_values[3]
                outgoing.pose.orientation.y = shaped_values[4]
                outgoing.pose.orientation.z = shaped_values[5]
                outgoing.pose.orientation.w = shaped_values[6]
                build_done = time.perf_counter()
                try:
                    publishers[side]["pose"].publish(outgoing)
                except Exception:
                    return
                stats["pose_cb_ms"].append(
                    (time.perf_counter() - build_done) * 1000.0)
                stats["pose_published"][side] += 1
                with condition:
                    latest["published_sequence"][side] = sequence
            return _on_pose

        def _trigger_callback(side: str):
            def _on_trigger(message) -> None:
                if not getattr(message, "position", None):
                    return
                try:
                    value = self._master_trigger_percent(
                        float(message.position[0]))
                except (TypeError, ValueError):
                    return
                with condition:
                    latest["triggers"][side] = value
                    stats["trigger_samples"][side] += 1
                    # D4（2026-09-17）：软离合命中在扳机回调里即时判定，不再
                    # 等 160Hz 夹爪线程下一拍——接通延迟从「≤1 拍 + 1 帧」降到
                    # 「≤1 帧」。语义不变：命中当拍仍发 hold（防采样步进），
                    # 下一拍起跟随扳机。夹爪线程保留同一判定作为兜底（测试与
                    # 绕过回调的驱动路径仍然生效），重复判定幂等。
                    if not latched[side] and \
                            abs(value - pickup[side]) <= pickup_tolerance:
                        latched[side] = True
                        latch_first_frame[side] = True
                        pending_latch_log[side] = value
                    condition.notify_all()
            return _on_trigger

        for side in ("left", "right"):
            subscriptions.extend([
                bridge_node.create_subscription(
                    PoseStamped, f"/master_{side}_arm/end_pose",
                    # Keep only the newest master sample.  Matching the
                    # vendor publisher's depth=1 prevents DDS from handing a
                    # slow callback a historical pose sequence.
                    _pose_callback(side), 1),
                bridge_node.create_subscription(
                    JointState, f"/master_{side}_gripper/joint_states",
                    # A1（2026-09-16）：depth 10→1（T1 丢尾到 1 帧）——快速
                    # 扣扳机时不再顺序消化积压的旧样本。旧值 10 是「快速转
                    # 抓夹不跟手」最直接的来源。
                    _trigger_callback(side), 1),
            ])

        if not publish:
            # 厂商一致模式：从臂夹爪指令由 databridge 发布，桥顺手旁听下来——
            # 否则轨迹录制只能记到接管前的 hold 值（失真的产物比没有更糟）。
            # 话题/类型不匹配时静默跳过：诊断绝不反噬遥操作。
            def _vendor_gripper_callback(side: str):
                def _on_vendor_gripper(message) -> None:
                    data = getattr(message, "data", None)
                    if not data:
                        return
                    try:
                        value = float(data[0])
                    except (TypeError, ValueError):
                        return
                    with condition:
                        latest["grippers"][side] = value
                return _on_vendor_gripper

            for side in ("left", "right"):
                try:
                    subscriptions.append(bridge_node.create_subscription(
                        Float64MultiArray,
                        f"/{side}_gripper_controller/commands",
                        _vendor_gripper_callback(side), 1))
                except Exception:
                    pass

        # B5：桥 executor 自旋即刻起——下面的就绪等待也要靠它收主臂位姿。
        spin_stop = threading.Event()
        spin_thread = threading.Thread(
            target=self._bridge_spin, args=(spin_stop,),
            name="teleop-takeover-bridge-ros", daemon=True)
        spin_thread.start()

        def _stats_summary_line() -> str | None:
            """每秒一次汇总打点（A4）：频率做窗口差分，回调→发布耗时算
            分位数。改前改后的跟手度对账以这条日志为准。"""
            now = time.monotonic()
            window = now - stats["last_summary_mono"]
            if window < 1.0:
                return None
            current = {
                "pose_in": sum(stats["pose_samples"].values()),
                "pose_out": sum(stats["pose_published"].values()),
                "trig_in": sum(stats["trigger_samples"].values()),
                "grip_out": sum(stats["gripper_published"].values()),
                "grip_skip": sum(stats["gripper_skipped"].values()),
                "wd": sum(stats["watchdog_resends"].values()),
                "shaped": sum(stats["pose_shaped_clipped"].values()),
            }
            previous = stats["last_snapshot"]
            rates = {key: (current[key] - previous.get(key, 0)) / window
                     for key in current}
            stats["last_snapshot"] = current
            stats["last_summary_mono"] = now
            cb_samples = []
            while stats["pose_cb_ms"]:
                cb_samples.append(stats["pose_cb_ms"].popleft())
            if cb_samples:
                cb_text = (f"p50/p95="
                           f"{_percentile(cb_samples, 0.5):.2f}/"
                           f"{_percentile(cb_samples, 0.95):.2f}ms")
            else:
                cb_text = "无样本"
            periods = [pose_period[s] for s in ("left", "right")
                       if pose_period.get(s)]
            master_period_text = (
                f"{1000.0 * sum(periods) / len(periods):.1f}ms"
                if periods else "n/a")
            if publish:
                path_text = "小脑桥"
                gripper_text = (f"夹爪发{rates['grip_out']:.1f}Hz"
                                f"(去重跳{rates['grip_skip']:.0f}/s) | ")
            else:
                path_text = "厂商databridge"
                gripper_text = "夹爪=厂商原始直通 | "
            return (
                "[teleop-takeover] 桥打点(1s): "
                f"通路{path_text} | "
                f"位姿入{rates['pose_in']:.0f}Hz "
                f"出{rates['pose_out']:.0f}Hz 回调发布{cb_text} | "
                f"扳机入{rates['trig_in']:.0f}Hz | "
                f"{gripper_text}"
                f"看门狗{rates['wd']:.0f}Hz | "
                f"整形限幅{rates['shaped']:.0f}Hz | "
                f"主臂周期{master_period_text}"
            )

        def _arm_stream() -> None:
            period = 1.0 / bridge_hz
            announced = False
            sample_index = 0
            recorded_sequence = {"left": 0, "right": 0}
            # 厂商一致模式（publish=False）下的存活观察：指令源在厂商侧，我们
            # 看不到从臂指令流，只能比较「主臂在动 vs 从臂实际在动」。只观测、
            # 不改控制；任何异常都吞掉（诊断永不反噬遥操）。
            master_travel = {"left": 0.0, "right": 0.0}
            travel_pose = {}
            vendor_probe = {"slave": {}, "windows": 0, "reported": False}
            # 停流补发节流（2026-09-17）：一旦判停流，只在每个 stale_after 窗口补
            # 一帧。旧实现只按 `now - pose_updated` 判停流，判中之后 pose_updated
            # 不再更新 → 每个桥节拍都重发（160Hz 重复帧），对 RELIABLE 订阅者
            # 与记录器都是纯噪音。
            last_resend = {"left": 0.0, "right": 0.0}
            while not stop_event.is_set():
                if not active_event.wait(timeout=period):
                    continue
                with condition:
                    poses = dict(latest["poses"])
                    grippers = dict(latest["grippers"])
                    pose_updated = dict(latest["pose_updated"])
                    pose_sequence = dict(latest["pose_sequence"])
                    published_sequence = dict(latest["published_sequence"])
                    observed_period = dict(pose_period)
                # 主臂行程累积（两侧各自）：只用于厂商通路的存活观察。
                for side, values in poses.items():
                    previous_values = travel_pose.get(side)
                    if previous_values is not None:
                        master_travel[side] += math.sqrt(
                            sum((values[i] - previous_values[i]) ** 2
                                for i in range(3)))
                    travel_pose[side] = values
                stamp = bridge_node.get_clock().now().to_msg()
                # Callback publication is the normal low-latency path. If an
                # input sample pauses, repeat only the newest target as a
                # watchdog; never drain historical commands.
                now = time.monotonic()
                if publish:
                    for side, values in poses.items():
                        # Keep the newest target alive without double-sending at
                        # the master's own rate: 3× the observed master period
                        # (falling back to the bridge period before we have two
                        # measured gaps), capped at 100ms for safety.
                        stale_after = min(
                            max(period * 1.5,
                                stale_factor * (observed_period.get(side) or 0.0)),
                            stale_cap_s)
                        if now - pose_updated.get(side, 0.0) < stale_after:
                            continue
                        # 补发按窗口节流：同一停流窗口内只补一帧。
                        if last_resend.get(side) and \
                                now - last_resend[side] < stale_after:
                            continue
                        # 看门狗重发也发 shaped 值（若整形器有状态）：停流期间
                        # shaped 已停在最后插值点，与回调路径同源；整形器无状态
                        # （None/未初始化）时直发最新目标，语义与旧实现一致。
                        if shapers is not None and \
                                shapers[side]._shaped is not None:
                            resend_values = shapers[side]._shaped
                        else:
                            resend_values = values
                        message = PoseStamped()
                        message.header.stamp = stamp
                        message.pose.position.x = resend_values[0]
                        message.pose.position.y = resend_values[1]
                        message.pose.position.z = resend_values[2]
                        message.pose.orientation.x = resend_values[3]
                        message.pose.orientation.y = resend_values[4]
                        message.pose.orientation.z = resend_values[5]
                        message.pose.orientation.w = resend_values[6]
                        try:
                            publishers[side]["pose"].publish(message)
                            stats["watchdog_resends"][side] += 1
                            last_resend[side] = now
                            with condition:
                                latest["published_sequence"][side] = latest[
                                    "pose_sequence"].get(side, 0)
                        except Exception:
                            pass
                summary = _stats_summary_line()
                if summary is not None:
                    print(summary, flush=True)
                    if not publish:
                        try:
                            state = self.get_state()
                            slave_travel = {}
                            for side in ("left", "right"):
                                position = tuple(
                                    float(v) for v in
                                    getattr(state, side).end_pose[:3])
                                previous = vendor_probe["slave"].get(side)
                                slave_travel[side] = (
                                    0.0 if previous is None else math.sqrt(
                                        sum((position[i] - previous[i]) ** 2
                                            for i in range(3))))
                                vendor_probe["slave"][side] = position
                            moving = [side for side in ("left", "right")
                                      if master_travel[side] > 0.01]
                            stalled = [
                                side for side in moving
                                if slave_travel[side] <
                                0.2 * master_travel[side]]
                            vendor_probe["windows"] = (
                                vendor_probe["windows"] + 1 if stalled else 0)
                            if vendor_probe["windows"] >= 3 and \
                                    not vendor_probe["reported"]:
                                vendor_probe["reported"] = True
                                print(
                                    "[teleop-takeover] 警告：主臂在动但从臂实际"
                                    "几乎没动（厂商 databridge 侧可能未转发或"
                                    "控制器停摆）: 侧=" + str(stalled) +
                                    "；可设 CEREBELLUM_MOTION_TAKEOVER_ACTUATOR"
                                    "=bridge 并重进接管",
                                    flush=True,
                                )
                        except Exception:
                            pass
                    for side in ("left", "right"):
                        master_travel[side] = 0.0
                if not announced and len(poses) == 2:
                    announced = True
                    if publish:
                        print(
                            "[teleop-takeover] 双臂控制流已投入，机械臂立即可动"
                            "（与夹爪软离合完全独立）",
                            flush=True,
                        )
                    else:
                        print(
                            "[teleop-takeover] 已交权厂商 databridge：双臂与夹爪"
                            "均走厂商进程内直通（与 webUI 遥操模式同一条路）",
                            flush=True,
                        )
                # Record the exact dual-arm master command.  The recorder is
                # intentionally outside the DDS/message construction path and
                # never carries camera data.  厂商一致模式下本桥不发布，录制
                # 门改用主臂入流序号（否则 published_sequence 恒为 0，一帧都
                # 不会记）。
                record_sequence = published_sequence if publish else pose_sequence
                recorder = getattr(self, "_trajectory_recorder", None)
                if recorder is not None and _teleop_frame_worth_recording(
                        record_sequence, recorded_sequence):
                    try:
                        recorder(
                            left_pose=poses["left"],
                            right_pose=poses["right"],
                            left_gripper=float(grippers.get(
                                "left", holds["left"])),
                            right_gripper=float(grippers.get(
                                "right", holds["right"])),
                            source_chunk=str(trajectory_source or "teleop"),
                            source_step=sample_index,
                            control_dt_s=period,
                        )
                    except Exception:
                        # Trajectory capture is diagnostic and must not reduce
                        # the responsiveness of the physical teleop stream.
                        pass
                    sample_index += 1
                    recorded_sequence = {
                        "left": record_sequence.get("left", 0),
                        "right": record_sequence.get("right", 0),
                    }
                stop_event.wait(period)

        def _gripper_stream() -> None:
            period = 1.0 / bridge_hz
            # A2（2026-09-16）变化才发：旧实现每拍无条件双发（2×160=320msg/s
            # 恒定，hold 期也灌），厂商记录器以 RELIABLE 订同一条 topic，慢
            # 消费时对本进程发布形成 DDS 背压，是「快速转抓夹不跟手」的主凶
            # 之一。去重后静止零出流、手指真动时满速直通（厂商 teleoperation
            # 「发布即清」T2）；latch 判定/首帧防步进语义不变。发布失败不更新
            # last_published，下一拍自然重试。
            last_published = {"left": None, "right": None}
            while not stop_event.is_set():
                if not active_event.wait(timeout=period):
                    continue
                with condition:
                    triggers = dict(latest["triggers"])
                    latched_log = {side: pending_latch_log[side]
                                   for side in ("left", "right")}
                    for side in ("left", "right"):
                        pending_latch_log[side] = None
                for side, reported in latched_log.items():
                    if reported is not None:
                        # 打印留在本线程（回调热路径上绝不 print）。
                        print(
                            f"[teleop-takeover] {side} 夹爪软接管已接通 "
                            f"(扳机={reported:.1f}%, "
                            f"匹配点={pickup[side]:.1f}%, "
                            f"夹爪={holds[side]:.3f})",
                            flush=True,
                        )
                for side in ("left", "right"):
                    trigger = triggers[side]
                    command = holds[side]
                    if trigger is not None and not latched[side] \
                            and abs(trigger - pickup[side]) <= \
                            pickup_tolerance:
                        # 回调路径已即时判定（D4）；这里保留同一判定作为
                        # 兜底：测试与任何绕过扳机回调的驱动路径仍然生效，
                        # 重复判定幂等。
                        latched[side] = True
                        latch_first_frame[side] = True
                        print(
                            f"[teleop-takeover] {side} 夹爪软接管已接通 "
                            f"(扳机={trigger:.1f}%, 匹配点={pickup[side]:.1f}%, "
                            f"夹爪={holds[side]:.3f})",
                            flush=True,
                        )
                    elif latched[side] and not latch_first_frame[side] \
                            and trigger is not None:
                        command = self._trigger_percent_to_gripper(
                            trigger, reverse=gripper_reverse)
                    if latch_first_frame[side]:
                        # latch 当拍仍不跟随扳机（防采样步进）；hold 已在
                        # 总线上，去重下本拍一般也无真实帧发出。
                        latch_first_frame[side] = False
                    with condition:
                        latest["grippers"][side] = float(command)
                    if _gripper_command_unchanged(
                            last_published[side], command, _GRIPPER_ABS_TOL):
                        stats["gripper_skipped"][side] += 1
                        continue
                    try:
                        publishers[side]["gripper"].publish(
                            Float64MultiArray(data=[float(command)]))
                        last_published[side] = float(command)
                        stats["gripper_published"][side] += 1
                    except Exception:
                        pass
                stop_event.wait(period)

        arm_thread = threading.Thread(
            target=_arm_stream, name="teleop-takeover-arms", daemon=True)
        # 厂商一致模式下没有夹爪指令要发，夹爪线程整体不启动。
        gripper_thread = None
        if publish:
            gripper_thread = threading.Thread(
                target=_gripper_stream,
                name="teleop-takeover-grippers", daemon=True)
        arm_thread.start()
        if gripper_thread is not None:
            gripper_thread.start()
        ctx = {
            "stop": stop_event,
            "active": active_event,
            # thread 保留给旧调试代码；新实现用 threads 明确分离双臂/夹爪。
            "thread": arm_thread,
            "threads": (arm_thread, gripper_thread),
            "node": bridge_node,
            "spin_stop": spin_stop,
            "spin_thread": spin_thread,
            "stats": stats,
            "publishers": publishers,
            "subscriptions": subscriptions,
            "latest": latest,
            "condition": condition,
            "holds": holds,
            "pickup": pickup,
            "latched": latched,
            "gripper_reverse": gripper_reverse,
            "shapers": shapers,
            # 执行通路：publish=False = 厂商 databridge 一致模式（只订阅不发布）。
            "publish": publish,
            "actuator": "bridge" if publish else "databridge",
            "stall_detected": False,
        }
        # B5（2026-09-16）后桥订阅不再挂在任务节点上，2026-09-11 的
        # 「订阅在用登记」机制对桥已无必要（独立 executor 常转，不会被
        # 按需 spin 饿死）；_task_bridge_demand 仅为任务节点上的将来订阅
        # 保留。
        deadline = time.monotonic() + self._TAKEOVER_BRIDGE_READY_TIMEOUT_S
        ready = True
        with condition:
            while len(latest["poses"]) < 2:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    ready = False
                    break
                condition.wait(timeout=min(0.05, remaining))
        if not ready:
            self._takeover_bridge_finish(ctx)
            raise TimeoutError("主臂位姿数据未就绪，未启动接管桥")
        return ctx

    def _takeover_bridge_finish(self, ctx: dict | None = None) -> None:
        """停止并回收小脑接管桥；可用于 START 回滚及正常退出。"""
        ctx = ctx or getattr(self, "_takeover_bridge_ctx", None)
        if not ctx:
            self._takeover_bridge_transition = False
            return
        ctx["stop"].set()
        ctx["active"].set()
        threads = ctx.get("threads") or (ctx.get("thread"),)
        for thread in threads:
            if thread is None:
                continue
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
        # 先停桥 executor，再拆订阅/发布器（无回调并发时的干净拆解）。
        spin_stop = ctx.get("spin_stop")
        if spin_stop is not None:
            spin_stop.set()
        spin_thread = ctx.get("spin_thread")
        if spin_thread is not None:
            try:
                spin_thread.join(timeout=1.0)
            except Exception:
                pass
        node = ctx.get("node") or getattr(self, "_bridge_node", None)
        for subscription in ctx.get("subscriptions", []):
            try:
                node.destroy_subscription(subscription)
            except Exception:
                pass
        for side_publishers in ctx.get("publishers", {}).values():
            for publisher in side_publishers.values():
                try:
                    node.destroy_publisher(publisher)
                except Exception:
                    pass
        if getattr(self, "_takeover_bridge_ctx", None) is ctx:
            self._takeover_bridge_ctx = None
        self._takeover_bridge_transition = False
        # 遥操诊断录制兜底停录（teleop_diag.py）：内部拆除路径（safe_stop 回滚/
        # START 失败收桥等）不走 Teleoperation(2) 时也能落摘要；幂等——未在录
        # 或已由 RPC 钩子停过 = 空操作（_teleop_diag_stop_hook 在 TeleopRpcMixin）。
        diag_stop = getattr(self, "_teleop_diag_stop_hook", None)
        if callable(diag_stop):
            diag_stop("takeover_bridge_finish")

    def _takeover_direct_start(
        self,
        pickup_state: dict | None = None,
        *,
        request_id: str = "",
        kind: str = "takeover_direct",
    ) -> None:
        """SDK/VLA 会话内原地切到人工主臂输入。

        模式 13 是厂商末端遥操矩阵：从臂笛卡尔控制器 +
        主臂重力补偿。它与 VLA/主从跟随的笛卡尔对齐同域，
        所以对齐完可直接交给 databridge，无需创建 PURE 任务。
        """
        # 对齐线程可能正用自己的 publisher 保持主臂；这里只
        # 移除常驻的 master-follow publisher，不回切 mode 6。
        # ReplayControl's temporary master mirror belongs only to the replay
        # phase.  Clear its lifecycle flag before entering formal teleop so an
        # idle-grace callback cannot keep treating the SDK session as a replay
        # session (which would make a later model/teleop handoff feel sticky).
        self._replay_master_follow_active = False
        self._takeover_bridge_transition = True
        # Clear the normal model publisher's pending frame before changing the
        # controller mode. Only the master-arm callback may publish during the
        # direct takeover transition.
        pending_lock = getattr(self, "_pose_pending_lock", None)
        if pending_lock is not None:
            with pending_lock:
                self._pose_pending = None
        pending_event = getattr(self, "_pose_pending_event", None)
        if pending_event is not None:
            pending_event.clear()
        self._master_follow_disengage(
            "teleop_takeover_direct", switch_mode=False)
        bridge_ctx = None
        # 执行通路（2026-09-17 用户决策「全套与厂商一致」）：
        #   databridge（默认）→ 打开厂商 /databridge/enable_control，双臂与夹爪
        #   整条走 databridge 的进程内 C++ 直通（与 webUI 遥操模式同一条路）；
        #   小脑桥只订阅（录制/诊断/存活观察），不发布也不做夹爪软离合。
        #   bridge → 小脑桥自己转发（旧行为），保留软离合与 System0 抓夹反转。
        publish_bridge = self._takeover_actuator_mode() != "databridge"
        self._takeover_bridge_publish = publish_bridge
        if not publish_bridge and self._system0_gripper_reverse():
            print(
                "[teleop-takeover] 警告：厂商一致模式下夹爪为扳机原始直通，"
                "System0 抓夹反转开关不生效；需要反转请设 "
                "CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge",
                flush=True,
            )
        try:
            self._teleop_trajectory_source = f"teleop:{request_id or 'manual'}"
            # Keep the historical one-argument call shape: vendor/test
            # backends may override this bridge method.  The source is read
            # from the backend field above by the implementation.
            bridge_ctx = self._takeover_bridge_begin(pickup_state)
            # Gate the normal model publisher before switching modes so no
            # queued model command can cross into the handoff window.
            self._takeover_bridge_ctx = bridge_ctx
            self._switch_realtime_mode(REALTIME_MODE_ENDPOSE_TELEOP)
            if publish_bridge:
                # DataBridge 没有按夹爪独立 enable；开启它会让当前扳机值直接
                # 改动夹爪。小脑桥路径保持关闭，由带 soft-pickup 的本地桥接管。
                self._set_databridge_control(False)
            else:
                try:
                    self._set_databridge_control(True)
                except Exception as exc:
                    # enable_control 服务不可达/被拒 → 同一次接管内回落小脑桥：
                    # 绝不留「臂无人驱动」。注意这**不覆盖**「enable 成功但厂商
                    # 侧没转发」——那种情况由 _arm_stream 的存活观察打点暴露，
                    # 且现场可用 CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge 回退。
                    print(
                        "[teleop-takeover] databridge 通路不可用，回落小脑桥: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    self._takeover_bridge_finish(bridge_ctx)
                    self._takeover_bridge_publish = True
                    publish_bridge = True
                    # 收桥会把过渡闸清掉；重建期间仍需挡住模型发布器。
                    self._takeover_bridge_transition = True
                    bridge_ctx = self._takeover_bridge_begin(pickup_state)
                    self._takeover_bridge_ctx = bridge_ctx
                    self._set_databridge_control(False)
            bridge_ctx["active"].set()
        except Exception:
            # 局部成功也必须收成单一控制源：先关设备通道，
            # 再恢复模型矩阵。原异常交给上层保持接管悬停。
            try:
                self._set_databridge_control(False)
            except Exception:
                pass
            self._takeover_bridge_finish(bridge_ctx)
            try:
                self._switch_realtime_mode(REALTIME_MODE_SLAVE_END_POSE)
            except Exception:
                pass
            raise
        self._teleop_task_kind = kind
        if not publish_bridge:
            print(
                "[teleop-takeover] 已交权厂商 databridge（与 webUI 遥操模式同一条"
                "通路：双臂+夹爪原始直通、无软离合、无 System0 反转）",
                flush=True,
            )
        elif kind == "pure_direct":
            print(
                "[teleop-takeover] 人工遥操已起桥（不发厂商 PURE——无回零，"
                "夹爪方向遵循 System0 抓夹反转开关；ENDPOSE_TELEOP + "
                "小脑软离合；双臂立即、夹爪回扫匹配后接通）",
                flush=True,
            )
        else:
            print(
                "[teleop-takeover] SDK/VLA 会话内已原地接管"
                "（ENDPOSE_TELEOP + 小脑软离合；双臂立即、夹爪回扫匹配后接通；"
                "无 PURE/无回零）",
                flush=True,
            )

    def _takeover_direct_stop(self) -> None:
        """退出 SDK 原地接管，恢复同一 VLA 会话的控制矩阵。"""
        # 先断人工数据源，再恢复模型矩阵；反序会有一帧
        # 人工/模型共同写从臂的窗口。
        try:
            self._set_databridge_control(False)
        finally:
            # 即使厂商服务异常，也不能把小脑人工流留在从臂控制 topic 上。
            self._takeover_bridge_finish()
        if self._master_follow:
            self._master_follow_engage()
            if not self._master_follow_active:
                raise RuntimeError(
                    "failed to restore master-follow after takeover: "
                    f"{self._master_follow_failed or 'unknown error'}"
                )
        else:
            self._switch_realtime_mode(REALTIME_MODE_SLAVE_END_POSE)
        self._teleop_task_kind = "pure"
        print(
            "[teleop-takeover] 已退出原地接管，恢复 VLA 驱动",
            flush=True,
        )

    def _pure_direct_stop(self) -> None:
        """退出纯人工遥操的小脑桥：收桥 → realtime 回 IDLE → 放下 SDK 会话。

        与 _takeover_direct_stop 不同：纯遥操底下没有待恢复的模型会话，
        交还驱动权即彻底收场。收尾中途失败（databridge/模式切换异常）时
        kind 保持 "pure_direct"，STOP 可重试；桥无论如何都会先收。"""
        try:
            self._set_databridge_control(False)
        finally:
            self._takeover_bridge_finish()
        self._switch_realtime_mode(REALTIME_MODE_IDLE)
        self.end_control("teleop_pure")
        self._teleop_task_kind = "pure"
        print(
            "[teleop-takeover] 人工遥操已退出，realtime 回 IDLE、"
            "SDK 会话已释放",
            flush=True,
        )

    @staticmethod
    def _pure_direct_enabled() -> bool:
        """纯人工遥操（主臂）是否走小脑接管桥（默认开）。

        厂商 PURE 任务的夹爪由 databridge 按原始量直传，System0 抓夹反转
        开关无法生效；与接管同桥后「遥操/接管」语义统一。厂商固件行为
        变化或桥异常时可置 CEREBELLUM_MOTION_PURE_DIRECT=0 回落旧链路
        （仅影响下一次 START）。"""
        raw = str(os.environ.get(
            "CEREBELLUM_MOTION_PURE_DIRECT", "1")).strip().lower()
        return raw not in ("0", "false", "off", "no")

    @staticmethod
    def _takeover_actuator_mode() -> str:
        """接管/纯遥操的执行通路（2026-09-17 用户决策：全套与厂商一致）。

        - ``databridge``：打开厂商 ``/databridge/enable_control``，双臂与夹爪整条走
          databridge 的进程内 C++ 直通——与厂商 webUI「遥操模式」同一条路（同控制器
          模式 13、同话题、零 DDS 中继、零滤波）。小脑桥只订阅（轨迹录制/诊断/存活
          观察），不再下发任何指令，也不再做夹爪软离合（夹爪为厂商扳机原始直通）。
        - ``bridge``：小脑桥自己转发（2026-09-16 之前的行为），保留夹爪软离合
          与 System0 抓夹反转开关。

        来源（M3 第一片起，与执行适配器同一纪律）：环境变量
        ``CEREBELLUM_MOTION_TAKEOVER_ACTUATOR`` > **机器档案**
        ``actuator.takeover_actuator`` > 内置默认 ``databridge``。解析在
        ``backend/adapters.takeover_actuator_name()`` 一处，非法值明确报错——这里
        只做兜底（解析失败时退回 databridge，因为它是"与厂商一致"的安全侧）。
        """
        try:
            from .adapters import takeover_actuator_name  # noqa: PLC0415

            return takeover_actuator_name()
        except Exception as exc:  # noqa: BLE001 - 配置错不该拦接管，但要喊出来
            print(
                f"[teleop-takeover] 接管执行通路解析失败（{type(exc).__name__}: "
                f"{exc}）——退回 databridge（与厂商一致侧）",
                flush=True,
            )
            return "databridge"

    @staticmethod
    def _teleop_cfg(value: int, env_name: str, default: int, lo: int, hi: int) -> int:
        """Request value wins (>0), else env override, else built-in default."""
        if int(value) > 0:
            n = int(value)
        else:
            raw = os.environ.get(env_name, "").strip()
            n = int(raw) if raw.isdigit() else default
        if not lo <= n <= hi:
            raise ValueError(f"{env_name} / teleop parameter must be in [{lo}, {hi}], got {n}")
        return n
