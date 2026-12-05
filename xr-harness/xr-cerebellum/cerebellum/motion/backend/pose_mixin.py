#!/usr/bin/env python3
"""位姿/夹爪下行（PoseMixin）：ROS2 发布环与「发过才算发」的序号记账。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。两个发布线程与指令入队同组；它们只把状态送出去，不做控制决策。"""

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
                   RobotRgbObservationData, RobotStateData,
                   _obs_timestamp_source, _percentile)

class PoseMixin:
    """位姿/夹爪发布环与指令入队（原 2070-2240 / 3080-3210 段）。"""

    def _ensure_gripper_ros(self) -> None:
        """Add the ROS2 gripper command publishers (gripper-G).

        gripper-G is driven by /<side>_gripper_controller/commands
        (Float64MultiArray); the SDK gRPC SetPosition does not move it. The
        gripper value (0..4 from the VLA) is published unchanged, matching the
        in-tree XR Harness adapter (_publish_gripper); the controller saturates at
        the physical stroke. Idempotent.

        2026-09-11（资源审计）：夹爪**反馈**订阅从这里删掉了。
        /left_gripper/joint_states 与 /right_gripper/joint_states（实测各
        400Hz）在状态线程 Ros2StateReader 里已经订了同一份（core.py 的
        _TOPICS），这里再订一遍等于同进程、同 topic 双份反序列化——实测 SDK
        任务节点为此常驻 23% 核（唤醒 ~800/s = 2 topic × 400Hz），且控制会话
        含 600s 热待机时可长达整个操作时段。反馈值改由状态线程的回调经
        gripper_sink 写进 _gripper_fb，语义不变。"""
        if self._gripper_ros_ready:
            return
        self._ensure_ros_core()
        from std_msgs.msg import Float64MultiArray
        for side in ("left", "right"):
            self._gripper_pubs[side] = self._task_node.create_publisher(
                Float64MultiArray, f"/{side}_gripper_controller/commands", 10
            )
        self._gripper_ros_ready = True
        self._gripper_worker_thread = threading.Thread(
            target=self._gripper_publish_loop,
            name="native-sdk-gripper-publisher",
            daemon=True,
        )
        self._gripper_worker_thread.start()

    def _gripper_publish_loop(self) -> None:
        """Publish only the newest gripper target outside the arm loop.

        The vendor gripper topics are Reliable and can block when recorder or
        databridge subscribers fall behind. Grippers are low-rate devices, so
        retaining only the newest target preserves behavior while preventing
        DDS backpressure from stalling the 160 Hz Cartesian stream.
        """
        from std_msgs.msg import Float64MultiArray

        while not self._gripper_worker_stop.is_set():
            self._gripper_pending_event.wait(0.1)
            self._gripper_pending_event.clear()
            with self._gripper_pending_lock:
                pending = self._gripper_pending
                self._gripper_pending = {}
            for side, target in pending.items():
                try:
                    self._gripper_pubs[side].publish(
                        Float64MultiArray(data=[float(target)])
                    )
                except Exception:
                    # Motion must not be stalled by a recorder/subscriber
                    # failure; the next target will retry the channel.
                    continue

    def _ensure_pose_ros(self) -> None:
        """Create publishers for the vendor Cartesian controller's native stream.

        SDK work mode and its heartbeat still own activation and state readback. Only
        the high-rate pose samples use the same PoseStamped sink as DesktopClient;
        ``sdk_grpc`` remains available as a configuration-level rollback transport.
        """
        if self._pose_ros_ready:
            return
        self._ensure_ros_core()
        from geometry_msgs.msg import PoseStamped

        for side in ("left", "right"):
            self._pose_pubs[side] = self._task_node.create_publisher(
                PoseStamped, f"/{side}_arm_cartesian_controller/pose_cmd", 20
            )
        self._pose_ros_ready = True
        self._pose_worker_thread = threading.Thread(
            target=self._pose_publish_loop,
            name="native-sdk-pose-publisher",
            daemon=True,
        )
        self._pose_worker_thread.start()

    def _journal_pose_delivery(self, event: str, seq: int,
                               ts_unix_ms: int = 0) -> None:
        """发布事实台账（t_consume 真源）：published=真上总线（带墙钟）、
        superseded=入队后被更新帧顶替从未发送、dropped_takeover=交接期被安全
        丢弃、publish_failed=DDS 抛出。controller 在 chunk 边界回读。"""
        with self._pose_delivery_lock:
            journal = self._pose_delivery_journal
            index = self.__dict__.setdefault("_pose_delivery_index", {})
            if journal.maxlen and len(journal) == journal.maxlen:
                expired = journal[0]
                # Repeated sequence events retain their newest result until
                # that specific entry, rather than an older duplicate, expires.
                if index.get(expired["seq"]) is expired:
                    del index[expired["seq"]]
            entry = {
                "event": event,
                "seq": int(seq),
                "ts_unix_ms": int(ts_unix_ms),
            }
            journal.append(entry)
            if journal.maxlen != 0:
                index[entry["seq"]] = entry
            condition = getattr(self, "_pose_delivery_condition", None)
            if condition is not None:
                condition.notify_all()

    def publish_arm_end_pose_sync(self, left_pose, right_pose) -> int:
        """Wait for this exact dual-arm frame's ROS publication.

        RTC submits one frame at a time through the existing publisher, so
        newest-wins cannot silently advance its command clock. This is a DDS
        publication acknowledgement, never a claim of measured convergence.
        """
        seq = self.send_arm_end_pose(left_pose, right_pose)
        if seq is None:
            return int(time.time() * 1000)
        deadline = time.monotonic() + float(os.environ.get("CEREBELLUM_MOTION_RTC_POSE_ACK_TIMEOUT_S", "1.0"))
        with self._pose_delivery_condition:
            index = self.__dict__.setdefault("_pose_delivery_index", {})
            while True:
                event = index.get(seq)
                if event is not None:
                    if event["event"] != "published":
                        raise RuntimeError(f"RTC pose publication {event['event']}: seq={seq}")
                    return int(event["ts_unix_ms"])
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    raise RuntimeError(f"RTC pose publication acknowledgement timeout: seq={seq}")
                self._pose_delivery_condition.wait(remaining)

    def pose_delivery_events(self, *, after_seq: int = 0) -> list[dict]:
        """返回 seq > after_seq 的发布事实（按发生顺序）。"""
        with self._pose_delivery_lock:
            return [entry for entry in self._pose_delivery_journal
                    if entry["seq"] > int(after_seq)]

    def pose_delivery_stats(self) -> dict:
        return {
            "pose_cmd_seq": self._pose_cmd_seq,
            "superseded_total": self._pose_superseded_total,
            "dropped_takeover_total": self._pose_dropped_takeover_total,
            "publish_failed_total": self._pose_publish_failed_total,
        }

    def _raise_publish_thread_priority(self) -> None:
        """把发布线程在同进程内再抬一档（默认 nice -8，进程整体 -5）。

        Linux 的 nice 是 per-thread：进程已整体 -5，这里再抬 3 档，让 160Hz 发布
        在「与本进程的相机/状态回调抢 CPU」时排在前面。注意它治不了 GIL 等待
        （那是 switch interval 的事），但被抢占后重新排队的时间会短很多。
        降 nice 需要 CAP_SYS_NICE；缺能力时静默跳过（行为退回进程档）。
        """
        try:
            target = int(float(os.environ.get(
                "CEREBELLUM_MOTION_POSE_PUBLISH_NICE", "-8")))
        except (TypeError, ValueError):
            target = -8
        if target >= -5:
            return
        try:
            # who=0 = 调用线程自身（Linux 上 nice 按线程生效）。
            os.setpriority(os.PRIO_PROCESS, 0, target)
        except (AttributeError, OSError, PermissionError):
            pass

    def _pose_publish_loop(self) -> None:
        """Publish the newest Cartesian frame outside the control scheduler.

        P0 卡顿归因（2026-09-11「连续快起快停第二轮开始卡」）：本线程的节拍就是
        机械臂看到的指令节拍。每帧走 _note_pose_publish 记 {入队→发布中继、
        构帧、DDS 调用、相邻发布间隔、本线程 run_delay}，chunk 边界由 controller
        汇总成 p50/p95/max 落台账——「机械臂走走停停」的直接真值是这里的断口，
        不是厂商侧的执行参数。"""
        self._raise_publish_thread_priority()
        while not self._pose_worker_stop.is_set():
            if not self._pose_pending_event.wait(0.1):
                continue
            while not self._pose_worker_stop.is_set():
                with self._pose_pending_lock:
                    pending = self._pose_pending
                    self._pose_pending = None
                if pending is None:
                    self._pose_pending_event.clear()
                    break
                left_pose, right_pose, seq, enqueued_mono = pending
                # A direct takeover owns the Cartesian command topics during
                # its transition and active window. Drop any model frame that
                # was queued before the handoff instead of letting it arrive
                # after the first master-arm sample.
                if (getattr(self, "_takeover_bridge_transition", False)
                        or getattr(self, "_takeover_bridge_ctx", None) is not None):
                    self._pose_dropped_takeover_total += 1
                    self._journal_pose_delivery("dropped_takeover", seq)
                    continue
                try:
                    left_build_ms, left_publish_ms = self._publish_pose(
                        "left", left_pose)
                    right_build_ms, right_publish_ms = self._publish_pose(
                        "right", right_pose)
                    # 指令真正落到 DDS 总线的墙钟 —— 「机械臂消费时刻」在本
                    # 栈里能拿到的最诚实近似（DDS→控制器链路毫秒级）。
                    self._journal_pose_delivery(
                        "published", seq, int(time.time() * 1000))
                except Exception:
                    # A transient DDS failure must not stop the publisher or
                    # block the motion scheduler; the next frame supersedes it.
                    self._pose_publish_failed_total += 1
                    self._journal_pose_delivery("publish_failed", seq)
                    continue
                self._note_pose_publish(
                    enqueued_mono=enqueued_mono,
                    build_ms=left_build_ms + right_build_ms,
                    publish_ms=left_publish_ms + right_publish_ms,
                )

    def _publish_pose(
        self, side: str, values: Sequence[float]
    ) -> tuple[float, float]:
        """发布一臂的一帧；返回 (构帧耗时, DDS 调用耗时)。

        两段分开计时的理由：构帧是纯 Python（要 GIL），DDS 调用在 C++ 里（可
        能与慢订阅者背压）。归因时一段涨 = 卡在我们自己的线程里，二段涨 =
        卡在总线/订阅者（厂商 recorder 以 RELIABLE 订阅同一条命令话题）。"""
        from geometry_msgs.msg import PoseStamped

        build_started = time.perf_counter()
        pose = self._pose_message(values)
        message = PoseStamped()
        message.header.stamp = self._task_node.get_clock().now().to_msg()
        message.pose.position.x = pose.position.x
        message.pose.position.y = pose.position.y
        message.pose.position.z = pose.position.z
        message.pose.orientation.x = pose.orientation.x
        message.pose.orientation.y = pose.orientation.y
        message.pose.orientation.z = pose.orientation.z
        message.pose.orientation.w = pose.orientation.w
        build_ms = (time.perf_counter() - build_started) * 1000.0
        publish_started = time.perf_counter()
        self._pose_pubs[side].publish(message)
        # 主从跟随软件镜像：同一笛卡尔目标（各臂中性位姿坐标系，厂商约定主从
        # 一致）同时喂给主臂 QPIK 控制器。失败静默——跟随不阻断从臂运动。
        master_pub = self._master_pose_pubs.get(side)
        if master_pub is not None:
            try:
                master_pub.publish(message)
            except Exception:
                pass
        publish_ms = (time.perf_counter() - publish_started) * 1000.0
        return build_ms, publish_ms

    # 发布节奏台账（P0 归因）：每 N 帧采一次「等 CPU」计数就够了——一次采样
    # 覆盖的那段等待会整段记在采样帧上，汇总看总量与峰值即可，不必每帧读
    # /proc（160 帧/秒的 open+read 白白多花 syscall）。
    _POSE_RUN_DELAY_EVERY = 16

    def _note_pose_publish(self, *, enqueued_mono: float, build_ms: float,
                           publish_ms: float) -> None:
        """记一帧发布节奏；采样只在内存，chunk 边界由 pose_publish_timing 收口。"""
        finished = time.monotonic()
        with self._pose_publish_lock:
            previous = self._pose_publish_last_mono
            self._pose_publish_last_mono = finished
            # -1 = 本 chunk 第一帧（没有上一帧可比），汇总时剔除。
            gap_ms = (finished - previous) * 1000.0 if previous else -1.0
            self._pose_publish_frame_index += 1
            run_delay_ms = 0.0
            if self._pose_publish_frame_index % self._POSE_RUN_DELAY_EVERY == 0:
                run_delay_ms = self._read_pose_thread_run_delay_ms()
            self._pose_publish_samples.append((
                gap_ms,
                (finished - float(enqueued_mono)) * 1000.0,
                float(build_ms),
                float(publish_ms),
                run_delay_ms,
            ))

    def _read_pose_thread_run_delay_ms(self) -> float:
        """本线程累计 run_delay（就绪但等 CPU 的纳秒）自上次采样以来的增量。

        schedstat 第 2 列就是 runqueue 等待时间：它随发布断口一起涨 = 线程被
        外部负载挤掉 CPU；它不涨而断口仍在 = 卡在 GIL 或 DDS。"""
        try:
            with open(
                f"/proc/self/task/{threading.get_native_id()}/schedstat",
                encoding="utf-8",
            ) as handle:
                fields = handle.read().split()
            current = int(fields[1])
        except (OSError, IndexError, ValueError):
            return 0.0
        previous = self._pose_run_delay_last_ns
        self._pose_run_delay_last_ns = current
        if previous <= 0 or current < previous:
            return 0.0
        return (current - previous) / 1_000_000.0

    def pose_publish_timing(self) -> dict:
        """回读并清空发布节奏台账（chunk 边界调用）。

        分位用最近邻取法（不做插值）：一个 chunk 321 帧，够用且零依赖。返回
        空 dict 表示本 chunk 没有发布样本（sdk_grpc 传输或刚清过账）。"""
        with self._pose_publish_lock:
            samples = list(self._pose_publish_samples)
            self._pose_publish_samples.clear()
        if not samples:
            return {}
        gaps = [sample[0] for sample in samples if sample[0] >= 0]
        relays = [sample[1] for sample in samples]
        builds = [sample[2] for sample in samples]
        publishes = [sample[3] for sample in samples]
        run_delays = [sample[4] for sample in samples]
        result = {
            "timing_frames": len(samples),
            "gap_over_12ms": sum(1 for gap in gaps if gap > 12.0),
            "relay_p95_ms": round(_percentile(relays, 0.95), 2),
            "relay_max_ms": round(max(relays), 2),
            "build_p95_ms": round(_percentile(builds, 0.95), 3),
            "publish_p95_ms": round(_percentile(publishes, 0.95), 3),
            "publish_max_ms": round(max(publishes), 3),
            "run_delay_total_ms": round(sum(run_delays), 2),
            "run_delay_max_ms": round(max(run_delays), 2),
        }
        if gaps:
            result["gap_p50_ms"] = round(_percentile(gaps, 0.5), 2)
            result["gap_p95_ms"] = round(_percentile(gaps, 0.95), 2)
            result["gap_max_ms"] = round(max(gaps), 2)
        return result

    def note_gripper_feedback(self, side: str, position: float) -> None:
        """状态线程的夹爪回调入口（Ros2StateReader 的 gripper_sink）。

        与旧的任务节点订阅回调语义一致：记最新一次 joint_states 的
        position[0]，供 SDK 兜底状态路径（io_loop_mixin._arm_state）与接管
        兜底（teleop_mixin）读取。差别只在数据来源——状态线程本来就以 400Hz
        收这两条 topic，不必再让任务节点单独订一份。"""
        with self._gripper_fb_lock:
            self._gripper_fb[side] = float(position)


    @staticmethod
    def _pose_message(values: Sequence[float]):
        if len(values) != 7 or not all(math.isfinite(float(v)) for v in values):
            raise ValueError("end pose must contain seven finite values")
        pose = sdkpb.Pose()
        pose.position.x, pose.position.y, pose.position.z = map(float, values[:3])
        (
            pose.orientation.x,
            pose.orientation.y,
            pose.orientation.z,
            pose.orientation.w,
        ) = map(float, values[3:7])
        return pose


    def _enqueue_arm_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> int | None:
        """ros_topic：入队并返回帧序号（发布事实经 pose_delivery_events 异步
        回读，superseded/dropped 的帧从未送达机械臂）；sdk_grpc：调用返回时
        厂商已受理，无序号可追踪，返回 None。"""
        if self._closed:
            raise RuntimeError("native SDK backend is closed")
        if self._arm_command_transport == "ros_topic":
            self._ensure_pose_ros()
            # Validate before enqueueing, then retain only the newest frame.
            # Intermediate interpolation points are intentionally superseded
            # only if DDS itself is slower than the requested 160 Hz cadence.
            left = tuple(float(value) for value in left_pose)
            right = tuple(float(value) for value in right_pose)
            self._pose_message(left)
            self._pose_message(right)
            with self._pose_pending_lock:
                self._pose_cmd_seq += 1
                seq = self._pose_cmd_seq
                previous = self._pose_pending
                # 第 4 项 = 入队墙钟：发布线程据此算「入队→发布」中继时长
                # （relay），把「控制环发得晚」与「发布线程醒得晚」分开。
                self._pose_pending = (left, right, seq, time.monotonic())
            # 被整条覆盖的旧 pending：这条指令从未到达机械臂，记入台账——
            # 轨迹点之后据此打 delivered=False，不再伪装成已执行。
            if previous is not None:
                self._pose_superseded_total += 1
                self._journal_pose_delivery("superseded", previous[2])
            self._pose_pending_event.set()
            return seq
        # A VLA row is one dual-arm control frame. Dispatch both independent SDK
        # services together; serial RPCs cost roughly 80 ms per frame on the real
        # controller and make a nominal 16 Hz / 32-step chunk take about 2.7 s.
        # grpc channels and unary call futures are thread-safe, so concurrent
        # dispatch preserves the frame boundary while allowing the 62.5 ms cadence.
        pending = [
            (
                side,
                self._arm_calls[side]["set_pose"].future(
                    self._pose_message(values), timeout=self._rpc_timeout_s
                ),
            )
            for side, values in (("left", left_pose), ("right", right_pose))
        ]
        for side, future in pending:
            result = future.result(timeout=self._rpc_timeout_s)
            self._check_execution(f"{side} SetEndPose", result)
        # sdk_grpc 是同步受理路径：返回时指令已被厂商受理，无可追踪序号，
        # controller 按「调用返回即送达」打戳（与轨迹 append 的既有语义一致）。
        return None


    def _enqueue_grippers(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool,
    ) -> None:
        from std_msgs.msg import Float64MultiArray
        self._ensure_gripper_ros()
        commands = (
            ("left", float(left_gripper), self._last_left_gripper),
            ("right", float(right_gripper), self._last_right_gripper),
        )
        for side, target, previous in commands:
            if not math.isfinite(target):
                raise ValueError(f"invalid {side} gripper command")
            if (
                previous is not None
                and math.isclose(target, previous, rel_tol=0.0, abs_tol=1e-6)
                and not force
            ):
                continue
            # gripper-G is driven via the ROS2 gripper controller topic; queue
            # only the newest target so Reliable DDS cannot block arm commands.
            with self._gripper_pending_lock:
                self._gripper_pending[side] = target
            self._gripper_pending_event.set()
            if side == "left":
                self._last_left_gripper = target
            else:
                self._last_right_gripper = target

    # 2026-09-10 补回：拆分时本段整体漏搬（字段名与私有 helper 都在、公开入口却缺席），
    # 生产实测才暴露——容器里 GetObs RPC 报 "'VendorSdkBackend' object has no attribute
    # 'get_obs'"。以下方法体自 ebacbec^ 的原 backend.py 逐字复制，未改一行。
    def send_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
        left_gripper: float,
        right_gripper: float,
    ) -> int | None:
        # Hot path: only the control-session guard and the per-stream pending
        # locks are taken. State readback, cameras and lifecycle transitions
        # never contend with the 160 Hz trajectory cadence here.
        self._require_control()
        seq = self._enqueue_arm_end_pose(left_pose, right_pose)
        self._enqueue_grippers(left_gripper, right_gripper, force=False)
        return seq

    def send_arm_end_pose(
        self,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
    ) -> int | None:
        self._require_control()
        return self._enqueue_arm_end_pose(left_pose, right_pose)

    def send_grippers(
        self,
        left_gripper: float,
        right_gripper: float,
        *,
        force: bool = False,
    ) -> None:
        self._require_control()
        self._enqueue_grippers(left_gripper, right_gripper, force=force)

