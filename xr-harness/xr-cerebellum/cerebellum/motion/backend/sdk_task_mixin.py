#!/usr/bin/env python3
"""SDK 任务与控制器切换（SdkTaskMixin）：任务生命周期与实控模式切换。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。SDK 任务（起停/查询/执行器保活）与 controller 模式切换（主从跟随的物理前提）同组。"""

import collections
import json
import math
import os
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol, Sequence
from concurrent.futures import ThreadPoolExecutor

import grpc

import vendor_sdk as sdkpb

from .core import REALTIME_MODE_IDLE, REALTIME_MODE_STATUS_SUCCESS

# 永不置位的哨兵：老 harness / 未初始化订阅需求事件的实例用它兜底（= 无需求）。
_NEVER = threading.Event()


class SdkTaskMixin:
    """SDK 任务与模式切换（原 2241-2431 段）。"""

    def _task_spin(self) -> None:
        """按需 spin：有在飞 service 调用，或本节点的订阅正在被使用时才 spin。

        2026-09-11 卡顿排查（SIGUSR2 线程普查 + 6s 两次差值）实测本线程常驻
        23% 核（每消息 dispatch 成本 × 高订阅速率），于是改成按需：

        **事故与教训（同日二次修复）**：初版只认「在飞 service 调用」，没把订阅
        当成一等需求——当年接管桥的主臂位姿/扳机订阅就挂在这个节点上，回调被
        一起饿死，现场表现为接管在 vendor_start 阶段 DEADLINE_EXCEEDED「主臂
        位姿数据未就绪，未启动接管桥」（runs/<task>/takeover.jsonl 有据），而
        主臂话题实测 200 Hz 一直在发。所以现在有两类需求：_task_inflight（RPC
        在飞）与 _task_bridge_demand（订阅在用，由使用方显式登记）。两者都没
        有时线程只睡（0% 空转）——这才是原本要省的那 23%。

        2026-09-16：接管桥迁到独立节点 + 独立 executor（teleop_mixin
        ._ensure_bridge_ros，「接管不丝滑」B5 整改——回调内发布不再与厂商
        service RPC 共享本执行器），_task_bridge_demand 暂无使用者，机制
        保留兜底。

        2026-09-11 资源审计补记：第三类需求「控制会话期间的夹爪反馈订阅」已经
        消失——那份订阅与状态线程 Ros2StateReader 订的是同两条 400Hz topic，
        双份反序列化让本线程在控制会话（含 600s 热待机）期间恒定烧 23% 核。
        现在夹爪反馈由状态线程喂 _gripper_fb，本线程回到「只有接管桥或 RPC
        在飞才醒」。
        """
        while not self._task_stop.is_set():
            if not (self._task_inflight.is_set()
                    or getattr(self, "_task_bridge_demand", _NEVER).is_set()):
                time.sleep(0.05)
                continue
            try:
                self._task_executor.spin_once(timeout_sec=0.05)
            except Exception as exc:
                if self._task_stop.is_set():
                    return
                # 动态销毁接管订阅/发布器时，rclpy 偶尔抛出瞬态 InvalidHandle。
                # 旧逻辑直接杀死唯一 executor 线程，之后所有厂商 service 都只会
                # 超时。保留线程继续 spin，并留下可诊断日志。
                print(
                    "[vendor-task] ROS executor transient error; continuing: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                time.sleep(0.02)

    def _ensure_task_executor_alive(self) -> None:
        """在 service 调用前恢复意外退出的后台 ROS executor。"""
        thread = getattr(self, "_task_thread", None)
        if thread is not None and thread.is_alive():
            return
        recovery_lock = getattr(self, "_task_executor_recovery_lock", None)
        if recovery_lock is None:
            recovery_lock = threading.Lock()
            self._task_executor_recovery_lock = recovery_lock
        with recovery_lock:
            thread = getattr(self, "_task_thread", None)
            if thread is not None and thread.is_alive():
                return
            if getattr(self, "_task_stop", None) is None \
                    or self._task_stop.is_set():
                raise RuntimeError("vendor task ROS executor is stopped")
            from rclpy.executors import SingleThreadedExecutor
            old_executor = getattr(self, "_task_executor", None)
            node = getattr(self, "_task_node", None)
            if node is None:
                raise RuntimeError("vendor task ROS node is unavailable")
            if old_executor is not None:
                try:
                    old_executor.remove_node(node)
                except Exception:
                    pass
            executor = SingleThreadedExecutor()
            executor.add_node(node)
            self._task_executor = executor
            self._task_thread = threading.Thread(
                target=self._task_spin,
                name="agent-control-ros2-recovered",
                daemon=True,
            )
            self._task_thread.start()
            print(
                "[vendor-task] ROS executor thread recovered",
                flush=True,
            )

    def _task_call(self, client, request, timeout_s: float):
        call_lock = getattr(self, "_task_call_lock", None)
        if call_lock is None:
            call_lock = threading.RLock()
            self._task_call_lock = call_lock
        with call_lock:
            self._ensure_task_executor_alive()
            if not client.wait_for_service(timeout_sec=min(timeout_s, 1.0)):
                raise RuntimeError("vendor task service unavailable")
            self._task_inflight.set()
            try:
                future = client.call_async(request)
                deadline = time.monotonic() + timeout_s
                while not future.done() and time.monotonic() < deadline:
                    # 20ms polling added a visible command tail on short ROS
                    # service calls.  Keep the bounded loop, but sample at
                    # 1ms so a completed vendor acknowledgement is returned
                    # in the same control tick.
                    time.sleep(0.001)
                if not future.done():
                    thread = getattr(self, "_task_thread", None)
                    state = "alive" if thread is not None and thread.is_alive() \
                        else "dead"
                    raise RuntimeError(
                        f"vendor task service timed out (executor={state})")
                error = future.exception()
                if error is not None:
                    raise error
                return future.result()
            finally:
                # 在飞窗口关闭：spin 线程回到睡眠（0.25s 兜底轮询防漏事件）。
                self._task_inflight.clear()

    def _query_task_info(self):
        from protocol.srv import GetCurrentTaskInfo
        return self._task_call(
            self._task_info_client, GetCurrentTaskInfo.Request(), 1.0
        ).task_info

    def _start_sdk_task(self, timeout_s: float = 6.0) -> None:
        """START the SDK task (type 5) carrying the current desired
        master_arm_mode, then wait for RUNNING (type=5, status=3).
        master_arm_mode is latched vendor-side at START and NOT echoed back on
        this firmware (InferenceInfo stays zero for type-5 sessions), so the
        mode we just started with is recorded locally as the session's truth."""
        from protocol.srv import TaskOperation
        req = TaskOperation.Request()
        req.operation_type = 1  # START
        req.task_type = 5  # TASK_TYPE_SDK
        # 主从跟随: 厂商 InferenceTaskRequest.master_arm_mode（0=HOMING 主臂不动 /
        # 1=FOLLOW 主臂实时镜像从臂）——控制器据此切到 JOINT/POSE_INFERENCE_FOLLOW。
        req.task_operation_request.inference_task_request.master_arm_mode = (
            1 if self._master_follow else 0
        )
        req.is_from_remote = True
        # The vendor drops a just-released session only behind its heartbeat
        # timeout, so START retries behind the same settle window homing/teleop use.
        deadline = time.time() + 3.0
        while True:
            res = self._task_call(self._task_op_client, req, 2.0)
            if getattr(res, "res", True):
                break
            if time.time() >= deadline:
                raise RuntimeError(
                    f"task_operation(1,5) rejected error_code={int(res.error_code)}"
                )
            time.sleep(0.5)
        deadline = time.time() + timeout_s
        last_info = None
        while time.time() < deadline:
            time.sleep(0.1)
            info = self._query_task_info()
            last_info = info
            if int(info.type) == 5 and int(info.status) == 3:
                self._sdk_started_mode = 1 if self._master_follow else 0
                return
        if last_info is None:
            detail = "no task status reply"
        else:
            detail = (
                f"last_type={int(last_info.type)} "
                f"last_status={int(last_info.status)} "
                f"last_error_code={int(getattr(last_info, 'error_code', 0))}"
            )
        raise RuntimeError(
            "SDK task did not enter RUNNING after task_operation(1,5); "
            + detail
        )

    def _stop_sdk_task(self, timeout_s: float = 4.0) -> None:
        """STOP the SDK task (type 5) and wait for it to leave RUNNING. The vendor
        drops a just-released session only behind its heartbeat timeout, so the
        STOP call retries behind the same settle window homing/teleop use."""
        from protocol.srv import TaskOperation
        req = TaskOperation.Request()
        req.operation_type = 2  # STOP
        req.task_type = 5  # TASK_TYPE_SDK
        req.is_from_remote = True
        deadline = time.time() + 3.0
        while True:
            res = self._task_call(self._task_op_client, req, 2.0)
            if getattr(res, "res", True):
                break
            if time.time() >= deadline:
                raise RuntimeError(
                    f"task_operation(2,5) rejected error_code={int(res.error_code)}"
                )
            time.sleep(0.5)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(0.1)
            info = self._query_task_info()
            if int(info.type) != 5 or int(info.status) != 3:
                self._sdk_started_mode = None
                return
        raise RuntimeError("SDK task still RUNNING after task_operation(2,5)")

    # ---- 主从跟随：软件镜像 ---------------------------------------------

    def _switch_ros_controllers(
        self, *, activate: list, deactivate: list, timeout_s: float = 3.0
    ) -> None:
        from controller_manager_msgs.srv import SwitchController

        self._ensure_task_ros()
        client = self._task_node.create_client(
            SwitchController, "/controller_manager/switch_controller"
        )
        request = SwitchController.Request()
        request.activate_controllers = list(activate)
        request.deactivate_controllers = list(deactivate)
        request.strictness = SwitchController.Request.BEST_EFFORT
        response = self._task_call(client, request, timeout_s)
        if not bool(getattr(response, "ok", False)):
            raise RuntimeError(
                f"switch_controller 被拒: activate={activate} "
                f"deactivate={deactivate}"
            )

    def _switch_realtime_mode(self, mode: int, timeout_s: float = 3.0) -> None:
        from protocol.srv import SwitchControllerMode

        self._ensure_task_ros()
        client = self._task_node.create_client(
            SwitchControllerMode,
            "/realtime_controller_manager/switch_controller_mode",
        )
        request = SwitchControllerMode.Request()
        request.mode = mode
        response = self._task_call(client, request, timeout_s)
        status = int(getattr(response, "status", 2))
        if status != REALTIME_MODE_STATUS_SUCCESS:
            raise RuntimeError(
                f"realtime 模式切换被拒: mode={mode} status={status}"
            )
