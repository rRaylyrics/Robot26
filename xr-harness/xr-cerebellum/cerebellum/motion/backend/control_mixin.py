#!/usr/bin/env python3
"""控制权租约（ControlMixin）：begin/end_control 与心跳。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。这是「谁在驱动机器人」的唯一入口：租约、心跳、空闲回收都在本组。"""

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

class ControlMixin:
    """控制权租约（原 2622-2816 段）。"""

    def begin_control(self, client_id: str) -> None:
        """Enter vendor SDK/end-pose mode for one motion operation.

        两条路径：会话还活着（含空闲「热待机」，见 _enter_hot_standby）时直接复用
        —— 一条厂商 RPC 都不发；否则走完整激活（心跳 → SetWorkMode(SDK) →
        SetManipulatorControlMode(END_POSE)）。复用路径是「停一个任务立刻起下一个」
        不等待的关键：厂商那两跳模式切换实测 0.02–10s。"""

        activation_started = time.monotonic()
        print(f"[control] begin_control start client={client_id}", flush=True)
        client_id = client_id.strip()
        if not client_id:
            raise ValueError("control client_id must not be empty")
        vendor_client_id = (
            f"agent-control-{client_id[:64]}-{uuid.uuid4().hex[:8]}"
        )
        reused = False
        dead_session = False
        with self._control_lock:
            if self._closed:
                raise RuntimeError("native SDK backend is closed")
            self._cancel_control_timers_locked()
            if self._control_active and self._heartbeat_thread is not None:
                if self._heartbeat_error:
                    # 心跳看护线程已死 = 会话事实上不可用（热待机期间也可能发生）。
                    # 就地作废，落到下面的完整激活；直接抛错会把会话卡到热待机
                    # 到期为止——厂商那边看到没有心跳本来也会自动停掉 SDK 模式。
                    dead_session = True
                    stop_event = self._heartbeat_stop
                    self._control_active = False
                    self._heartbeat_thread = None
                    self._control_client_id = ""
                    self._control_standby = False
                    if stop_event is not None:
                        stop_event.set()
                else:
                    # 让任何已触发但还没进临界区的旧定时器回调作废。
                    self._control_generation += 1
                    reused = True
            if not reused:
                if self._heartbeat_thread is not None:
                    raise RuntimeError(
                        f"native SDK control is already active for "
                        f"{self._control_client_id!r}"
                    )
                self._heartbeat_error = ""
                self._heartbeat_stop = threading.Event()
                self._control_client_id = vendor_client_id
                # 会话重建期的第一跳最容易瞬态超时（上一个会话刚收起）：心跳带瞬时重试。
                self._send_heartbeat(vendor_client_id, tolerate_transient=True)
                thread = threading.Thread(
                    target=self._heartbeat_loop,
                    args=(vendor_client_id, self._heartbeat_stop),
                    name="native-sdk-heartbeat",
                    daemon=True,
                )
                self._heartbeat_thread = thread
                thread.start()

        if dead_session:
            # 镜像 publisher 还在往主臂发目标：先干净地退掉，再走完整激活重新投入。
            try:
                self._master_follow_disengage("heartbeat_lost")
            except Exception as exc:  # noqa: BLE001
                print(f"[master-follow] 主臂镜像解除异常: {exc}", flush=True)
        if reused:
            self._resume_hot_session(client_id, activation_started)
            return

        try:
            self._ensure_sdk_task_running()
            print(
                f"[control] sdk_ready elapsed_ms={round((time.monotonic() - activation_started) * 1000.0, 1)}",
                flush=True,
            )
            result = self._call_activation(
                self._set_work_mode,
                sdkpb.RobotModeParam(mode=sdkpb.SDK_WORK_MODE),
                what="SetWorkMode(SDK)",
            )
            self._check_execution("SetWorkMode(SDK)", result)
            time.sleep(max(0.0, self._mode_settle_s))
            print(
                f"[control] work_mode_ready elapsed_ms={round((time.monotonic() - activation_started) * 1000.0, 1)}",
                flush=True,
            )
            self._raise_if_heartbeat_failed()
            last_result = None
            for _attempt in range(10):
                result = self._call_activation(
                    self._set_manipulator_mode,
                    sdkpb.ManipulatorControlModeParam(
                        mode=sdkpb.MANIPULATOR_END_POSE
                    ),
                    what="SetManipulatorControlMode(END_POSE)",
                )
                last_result = result
                if getattr(result, "is_success", False):
                    break
                # Vendor has not finished switching into SDK work mode yet
                # (this backend does not poll task/status like the in-tree
                # adapter does); retry until the mode switch lands.
                time.sleep(0.5)
            self._check_execution("SetManipulatorControlMode(END_POSE)", last_result)
            print(
                f"[control] end_pose_ready elapsed_ms={round((time.monotonic() - activation_started) * 1000.0, 1)}",
                flush=True,
            )
            self._raise_if_heartbeat_failed()
            with self._control_lock:
                self._control_active = True
            # 主从跟随软件镜像：从臂已接管后按期望把主臂投入镜像（best-effort，
            # 失败只打日志——跟随绝不阻断运动）。
            try:
                if self._replay_master_follow_active:
                    self._master_follow_engage(force=True)
                else:
                    self._master_follow_engage()
            except Exception as exc:  # noqa: BLE001
                print(f"[master-follow] 主臂镜像投入异常: {exc}", flush=True)
            # Refresh the snapshot once synchronously after (re)activation so
            # the first chunk's interpolation anchor reflects the current arm
            # pose even after a long idle. Runs outside the hot path; a failed
            # read keeps the previous snapshot.
            try:
                snapshot = self._build_state_snapshot()
                with self._state_lock:
                    self._state_cache = snapshot
                    self._state_cache_unix_ms = time.time()
            except Exception:
                pass
            self._ensure_state_refresher()
            print(
                f"[control] begin_control ready elapsed_ms={round((time.monotonic() - activation_started) * 1000.0, 1)}",
                flush=True,
            )
        except Exception:
            self.end_control("activation_failed")
            raise

    def _heartbeat_loop(
        self, client_id: str, stop_event: threading.Event
    ) -> None:
        while not stop_event.wait(self._heartbeat_interval_s):
            try:
                self._send_heartbeat(client_id)
            except Exception as exc:
                with self._control_lock:
                    self._heartbeat_error = f"{type(exc).__name__}: {exc}"
                stop_event.set()
                return

    def _raise_if_heartbeat_failed(self) -> None:
        with self._control_lock:
            error = self._heartbeat_error
        if error:
            raise RuntimeError(f"native SDK heartbeat failed: {error}")

    def _require_control(self) -> None:
        with self._control_lock:
            active = self._control_active
            error = self._heartbeat_error
        if error:
            raise RuntimeError(f"native SDK heartbeat failed: {error}")
        if not active:
            raise RuntimeError(
                "native SDK motion requires an active motion session"
            )

    def _cancel_control_timers_locked(self) -> None:
        """取消空闲宽限与热待机定时器（调用方持 _control_lock）。"""

        if self._control_idle_timer is not None:
            self._control_idle_timer.cancel()
            self._control_idle_timer = None
        timer = self._control_keepalive_timer
        if timer is not None:
            timer.cancel()
            self._control_keepalive_timer = None

    def _finish_idle_control(self, generation: int) -> None:
        with self._control_lock:
            if generation != self._control_generation:
                return
            if not self._control_active or self._closed:
                return
            if self._replay_master_follow_active:
                # Replay adjustment is an explicit user interaction phase;
                # retain the control/mirror hold until it is confirmed or
                # cancelled instead of allowing the idle grace timer to drop
                # the master arm.
                self._control_idle_timer = None
                return
            self._control_idle_timer = None
        if self._control_keepalive_s <= 0:
            self.end_control("idle_grace_expired")
            return
        self._enter_hot_standby(generation)

    def _enter_hot_standby(self, generation: int) -> None:
        """空闲宽限到期：保住会话，只退主臂镜像（热待机）。

        厂商的 SDK 模式切换（StartSdkMode/StopSdkMode）与控制器矩阵切换实测
        0.02–10s，且慢的时候正好落在「停止上一个 run 后马上起下一个」——把控制权
        还回去、下一轮再要一次，就是那几秒的等待和 cycle 判失败
        （failed to activate vendor_sdk control: DEADLINE_EXCEEDED）。
        热待机把这次往返整个省掉：SDK 任务、心跳、租约保持，只退主臂镜像
        （人手可自由摆场景；从臂仍在从臂独控模式下保持，与厂商 StopSdkMode 后
        的物理状态一致）。窗口由 CEREBELLUM_MOTION_IDLE_KEEPALIVE_S 限时，
        到期或任何显式释放（停机/接管/关闭）照旧真退出。
        """

        try:
            self._master_follow_disengage("idle_grace_expired")
        except Exception as exc:  # noqa: BLE001
            print(f"[master-follow] 主臂镜像解除异常: {exc}", flush=True)
        with self._control_lock:
            if (
                generation != self._control_generation
                or not self._control_active
                or self._closed
            ):
                return
            self._control_standby = True
            timer = self._control_keepalive_timer
            if timer is not None:
                timer.cancel()
            timer = threading.Timer(
                self._control_keepalive_s,
                self._finish_keepalive,
                args=(generation,),
            )
            timer.daemon = True
            self._control_keepalive_timer = timer
            timer.start()
        print(
            f"[control] 会话热待机 {self._control_keepalive_s:.0f}s"
            f"（SDK 会话保持，主臂镜像已退）",
            flush=True,
        )

    def _finish_keepalive(self, generation: int) -> None:
        with self._control_lock:
            if generation != self._control_generation:
                return
            if not self._control_active or self._closed:
                return
            self._control_keepalive_timer = None
        self.end_control("keepalive_expired")

    def _resume_hot_session(self, client_id: str, activation_started: float) -> None:
        """热待机复用：会话与心跳都还活着，一条厂商 RPC 都不发。

        空闲期只退了主臂镜像（_enter_hot_standby），这里把它补回来，
        镜像语义与全新激活完全一致；省掉的只有 SetWorkMode(SDK) 与
        SetManipulatorControlMode(END_POSE) 两跳多秒级模式切换。
        """

        with self._control_lock:
            standby = self._control_standby
            self._control_standby = False
        if standby:
            try:
                if self._replay_master_follow_active:
                    self._master_follow_engage(force=True)
                else:
                    self._master_follow_engage()
            except Exception as exc:  # noqa: BLE001
                print(f"[master-follow] 主臂镜像投入异常: {exc}", flush=True)
        print(
            f"[control] begin_control 复用热会话 client={client_id} "
            f"elapsed_ms={round((time.monotonic() - activation_started) * 1000.0, 1)}",
            flush=True,
        )

    def end_control(self, reason: str = "", *,
                    keep_session: bool | None = None) -> None:
        """Stop heartbeats, or defer briefly between normal motion chunks.

        keep_session=True 让这次收尾走空闲宽限（会话保持热态，交给热待机），
        用于「后面马上还有下一位控制者」的交接：chunk 边界、回放确认后转遥操。
        None = 按 reason 判定（motion_complete 保持，其余立即归还控制权）。
        立即归还要付厂商一整轮 SDK/END_POSE 模式切换（实测 0.02–10s，今天
        200–400ms 起），交接场景里那几百毫秒就是操作员手上的「接管变卡」。
        """

        if keep_session is None:
            keep_session = str(reason or "") == "motion_complete"
        if keep_session and self._control_idle_grace_s > 0:
            with self._control_lock:
                if self._closed or not self._control_active:
                    return
                self._control_generation += 1
                self._cancel_control_timers_locked()
                timer = threading.Timer(
                    self._control_idle_grace_s,
                    self._finish_idle_control,
                    args=(self._control_generation,),
                )
                timer.daemon = True
                self._control_idle_timer = timer
                timer.start()
            return

        # 真退出：先把主臂从镜像跟随中解除（best-effort），再放下控制会话。
        self._replay_master_follow_active = False
        try:
            self._master_follow_disengage(reason)
        except Exception as exc:  # noqa: BLE001
            print(f"[master-follow] 主臂镜像解除异常: {exc}", flush=True)
        with self._control_lock:
            self._control_generation += 1
            self._cancel_control_timers_locked()
            self._control_standby = False
            thread = self._heartbeat_thread
            stop_event = self._heartbeat_stop
            self._control_active = False
            self._heartbeat_thread = None
            self._control_client_id = ""
            stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._rpc_timeout_s + 0.5)
