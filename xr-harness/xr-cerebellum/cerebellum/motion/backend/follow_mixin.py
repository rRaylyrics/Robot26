#!/usr/bin/env python3
"""主从跟随（FollowMixin）：镜像跟随的投入/解除与回放跟随时序。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。镜像发布到主臂 QPIK 的 mode 21/6/1 三段语义集中在此。"""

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

from .core import (REALTIME_MODE_IDLE, REALTIME_MODE_POSE_INFERENCE_FOLLOW,
                   REALTIME_MODE_SLAVE_END_POSE, REALTIME_MODE_STATUS_SUCCESS)

class FollowMixin:
    """主从跟随投入/解除（原 2432-2621 / 2538-2558 段）。"""

    def _master_follow_engage(self, force: bool = False) -> None:
        """把主臂投入末端镜像跟随（仅模型运动控制会话内）。best-effort 由调用方
        包住——跟随是可选增强，失败只记 detail，绝不阻断从臂运动。"""
        if self._master_follow_active:
            return
        if not ((self._master_follow or force) and self._master_follow_supported):
            return
        publishers = {}
        try:
            # 一步切换全局 realtime 到 INFERENCE_FOLLOW：矩阵自动激活
            # 从臂+主臂笛卡尔 QPIK，绝不能走 MasterXArm/SetControlMode
            # （那会切到主臂独有的 mode 19，顶掉从臂控制）。
            self._switch_realtime_mode(REALTIME_MODE_POSE_INFERENCE_FOLLOW)
            self._ensure_task_ros()
            from geometry_msgs.msg import PoseStamped

            for side in ("left", "right"):
                publishers[side] = self._task_node.create_publisher(
                    PoseStamped,
                    f"/master_{side}_arm_cartesian_controller/pose_cmd",
                    20,
                )
            self._master_pose_pubs = publishers
            self._master_follow_active = True
            self._master_follow_failed = ""
            print(
                "[master-follow] 主臂镜像已投入"
                "（realtime POSE_INFERENCE_FOLLOW + 主臂 QPIK）",
                flush=True,
            )
        except Exception as exc:
            for publisher in publishers.values():
                try:
                    self._task_node.destroy_publisher(publisher)
                except Exception:
                    pass
            try:
                # 会话还在就退回从臂独控模式，否则回空闲。
                self._switch_realtime_mode(
                    REALTIME_MODE_SLAVE_END_POSE
                    if self._control_active
                    else REALTIME_MODE_IDLE
                )
            except Exception:
                pass
            self._master_follow_failed = f"{type(exc).__name__}: {exc}"
            # 服务/消息彻底缺失（如未来无主臂底层）→ 标记不受支持，不再重复尝试。
            message = str(exc)
            if "ImportError" in type(exc).__name__ or "wait_for_service" in message or "service unavailable" in message.lower():
                self._master_follow_supported = False
            print(f"[master-follow] 主臂镜像投入失败: {exc}", flush=True)

    def set_replay_follow(self, enabled: bool) -> dict:
        """Enable a non-persistent mirror overlay for takeover replay."""
        enabled = bool(enabled)
        self._replay_master_follow_active = enabled
        if enabled:
            with self._control_lock:
                control_active = self._control_active
            if control_active:
                self._master_follow_engage(force=True)
            return {
                "ok": bool(self._master_follow_active),
                "enabled": bool(self._master_follow_active),
                "error": self._master_follow_failed,
            }
        # If the persisted setting is off, release the temporary master hold;
        # otherwise leave the user's regular mirror untouched.
        if not self._master_follow:
            self._master_follow_disengage("replay_follow_off")
        with self._control_lock:
            control_active = self._control_active
        if control_active:
            self.end_control("motion_complete")
        return {"ok": True, "enabled": False, "error": ""}

    def _master_follow_disengage(self, reason: str = "",
                                 switch_mode: bool = True) -> None:
        """解除主臂镜像：停订阅目标流 → realtime 切回从臂独控（会话存活）或
        IDLE（会话结束）。INFERENCE_FOLLOW 的矩阵切换会自动停用主臂 QPIK。
        switch_mode=False 用于「矩阵已被外部接管」的收尾（厂商遥操任务接管
        控制器矩阵后）：只收本地 publisher/状态，绝不回切 realtime——回切会
        顶掉遥操任务的矩阵。只在曾经投入过时才触碰硬件；全部 best-effort。"""
        was_active = self._master_follow_active
        publishers = self._master_pose_pubs
        self._master_follow_active = False
        self._master_pose_pubs = {}
        if not was_active and not publishers:
            return
        for publisher in publishers.values():
            try:
                self._task_node.destroy_publisher(publisher)
            except Exception:
                pass
        if switch_mode:
            target = (
                REALTIME_MODE_SLAVE_END_POSE
                if self._control_active
                else REALTIME_MODE_IDLE
            )
            try:
                self._switch_realtime_mode(target)
            except Exception as exc:
                print(f"[master-follow] realtime 回 {target} 失败: {exc}", flush=True)
        print(f"[master-follow] 主臂镜像已解除（{reason or 'control_end'}）", flush=True)

    def _ensure_sdk_task_running(self, timeout_s: float = 6.0) -> None:
        """This vendor requires the SDK task (type 5) to be STARTED via the ROS2
        task manager (/application/request/task_operation op=1) before the SDK
        gRPC SetWorkMode/SetManipulatorControlMode will accept control. The
        in-tree XR Harness adapter does this; the reference vendor_sdk backend did
        not, which is why activation failed here. Start it (idempotent) then
        wait for RUNNING (type=5, status=3).

        主从跟随不再参与会话对账：此固件的 SDK 任务根本不消费 master_arm_mode
        ——跟随由 `_master_follow_engage/_disengage` 的笛卡尔镜像在控制会话
        内完成，任何归属/模式的运行中 SDK 会话都直接复用，不 STOP/START 翻转。
        master_arm_mode 仍随 START 前向兼容地下发（未来固件若消费则自动生效），
        _sdk_started_mode 仅作信息记账。"""
        self._ensure_task_ros()
        info = self._query_task_info()
        sdk_running = int(info.type) == 5 and int(info.status) == 3
        if sdk_running:
            return
        self._sdk_started_mode = None  # 账本与厂商现实对齐
        # The vendor task manager keeps a failed SDK task (type=5/status=4)
        # as the current task.  A subsequent START is then treated as an
        # idempotent request for the already-existing task and can never
        # recover it.  Explicitly stop that stale task before starting a new
        # session; this is also safe for an INITING/PAUSED SDK task because no
        # motion command has been accepted while it is not RUNNING.
        if int(info.type) == 5:
            try:
                self._stop_sdk_task(timeout_s=min(timeout_s, 4.0))
            except Exception as exc:
                raise RuntimeError(
                    "stale SDK task cleanup failed "
                    f"(status={int(info.status)}, "
                    f"error_code={int(getattr(info, 'error_code', 0))}): {exc}"
                ) from exc
        self._start_sdk_task(timeout_s=timeout_s)

    def set_master_follow(self, enabled: bool) -> dict:
        """主从跟随开关: 期望的主臂镜像状态（软件镜像实现）。

        存储期望；当前处于模型运动控制会话（含 idle-grace 重用窗口）则立即
        投入/解除主臂镜像并 applied=True，否则 pending=True 等待下一次
        begin_control 按期望投入。运动中由控制器层拒绝本调用。

        注意 master_arm_mode 字段仅为前向兼容保留（恒 -1）：此固件的
        TASK_TYPE_SDK 不消费它，follow 的真值以小脑的镜像状态为准。"""
        enabled = bool(enabled)
        self._master_follow = enabled
        if enabled and not self._master_follow_supported:
            return {
                "enabled": enabled,
                "task_type": -1,
                "task_status": -1,
                "master_arm_mode": -1,
                "applied": False,
                "pending": False,
                "detail": (
                    "主从跟随暂不可用：底层厂商服务缺失（跟随是可选增强，"
                    "从臂运动不受影响）"
                ),
            }
        task_type = -1
        task_status = -1
        try:
            self._ensure_task_ros()
            info = self._query_task_info()
            task_type = int(info.type)
            task_status = int(info.status)
        except Exception:
            pass
        result = {
            "enabled": enabled,
            "task_type": task_type,
            "task_status": task_status,
            "master_arm_mode": -1,
            "applied": False,
            "pending": False,
        }
        with self._control_lock:
            control_active = self._control_active
        if not control_active:
            result["pending"] = True
            result["detail"] = "未处于模型运动控制会话——下一次模型运动启动时生效"
            return result
        if enabled:
            self._master_follow_engage()
            result["applied"] = self._master_follow_active
            if self._master_follow_active:
                result["detail"] = "主臂镜像已投入——模型运动期间主臂将实时跟动"
            else:
                result["detail"] = (
                    f"主臂镜像投入失败: {self._master_follow_failed}"
                    "（跟随不可用，但运动不受影响）"
                )
        else:
            self._master_follow_disengage("toggle_off")
            result["applied"] = True
            result["detail"] = "主臂镜像已解除——主臂回到空闲模式"
        return result
