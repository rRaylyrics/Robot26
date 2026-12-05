#!/usr/bin/env python3
"""遥操主 RPC（TeleopRpcMixin）：厂商遥操任务的起停与状态查询。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。teleoperation() 是遥操唯一入口（operation 1/2/3 = 起/停/查状态），_teleop_op_rpc 是它拆出的单次 RPC 调用。"""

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

from .core import (REALTIME_MODE_ENDPOSE_TELEOP, REALTIME_MODE_SLAVE_END_POSE)

import teleop_diag


class TeleopRpcMixin:
    """遥操 RPC 起停与状态查询（原 1759-2069 段）。"""

    def teleoperation(self, operation: int, tele_mode: int = 0,
                      teleoperator_type: int = 0, takeover: bool = False,
                      request_id: str = "") -> dict:
        """Start/stop the teleoperation session, or read the current vendor
        task state (operation 3). 主臂人工遥操（接管与运动执行方案=人工
        的纯遥操同一语义）默认直接走小脑接管桥
        (ENDPOSE_TELEOP + soft-pickup)，不创建厂商 PURE 任务——该固件的
        PURE START 会无条件插入 ALL_HOMING，且厂商 PURE 的夹爪由
        databridge 按原始量直传，System0 抓夹反转开关对它无效。非主臂
        遥操设备（手套/摇杆）或 CEREBELLUM_MOTION_PURE_DIRECT=0 时回落
        厂商 PURE 路径：TaskOperation {operation_type, task_type=1,
        tele_operation_task_request{type=PURE, ...}}（厂商控制台「遥操作」
        start/stop 同款）。

        模型 run 的 /takeover 接管。接管优先复用厂商
        INFERENCE_TAKEOVER + REALTIME_START，但该接口只接受厂商自己的
        TASK_TYPE_INFERENCE。本平台 VLA 使用 TASK_TYPE_SDK，因此保留 SDK
        任务与心跳，直接热切厂商 ENDPOSE_TELEOP 控制器矩阵和
        databridge 遥操设备通道。该路径不创建 PURE 任务：实机日志
        证实此固件的 PURE START 会无条件先组装 ALL_HOMING，即使
        need_homing=false 也会将主从臂和夹爪全部回零。

        START also runs 主臂映射对齐 (_master_align_begin/_finish): when
        主从跟随 is engaged the master already mirrors the slave (seamless);
        otherwise a 50 Hz stream holds the master at the slave's current pose
        THROUGH the vendor START — there is no unheld gap between the align
        window and teleop RUNNING (an unheld master mechanically droops back,
        which operators saw as 「对齐后自动归零」), so the master-to-slave
        handoff is direct continuation. The 1-second align is the only custom
        bridge; controller switching and master-to-slave data remain vendor
        components.

        START releases any stale control hold first for the same reason as
        homing: the vendor task manager rejects new tasks while an SDK
        heartbeat session (task_type 5) still owns the robot. STOP is accepted
        while other control holds exist (stopping is monotonic-safe), but the
        vendor may gate it the same way, so the stale hold is released too.

        tele_mode / teleoperator_type: request value (>0) wins, else env
        (CEREBELLUM_MOTION_TELEOP_MODE / CEREBELLUM_MOTION_TELEOPERATOR), else
        the master-arm defaults above."""
        operation = int(operation)
        takeover = bool(takeover)
        if operation not in (1, 2, 3):
            raise ValueError("teleoperation operation must be 1 (start), 2 (stop) or 3 (query)")
        if operation == 1 and takeover:
            # A confirmed replay hands the control lease to teleop.  The
            # temporary replay mirror must not survive that boundary, whether
            # this firmware uses the native takeover task or the direct SDK
            # bridge path.
            self._replay_master_follow_active = False
        self._ensure_task_ros()
        from protocol.srv import GetCurrentTaskInfo
        align_ctx = None
        pickup_state = None
        task_before = None
        native_takeover = False
        direct_takeover = False
        pure_direct = False
        if operation == 1 and takeover:
            try:
                task_before = self._query_task_info()
            except Exception:
                # Unknown ownership is treated as the SDK direct-compatible
                # path; guessing native takeover caused a deterministic 8-10s
                # failure on this firmware whenever the active task was SDK.
                task_before = None
            native_takeover = bool(
                task_before is not None
                and int(task_before.type) == self._TASK_TYPE_INFERENCE
                and int(task_before.status) in (2, 3, 4)
            )
            direct_takeover = not native_takeover
            if direct_takeover:
                # Keep one SDK owner/heartbeat across model -> human -> model.
                # This also cancels any pending idle-grace expiry. When the
                # previous chunk already released the session it recreates the
                # SDK task before alignment, still without a homing task.
                self.begin_control("teleop-takeover")
        if operation == 1:
            # 接管衔接：主从跟随未开时先把主臂物理映射到从臂当前位姿，
            # 否则遥操 RUNNING 瞬间从臂会“跳”向主臂所在的外界位姿；投送
            # 线程持续到遥操 RUNNING，交接无悬空帧（主臂不会失保持回落）。
            # 纯人工任务沿用 best-effort；模型接管必须确认对齐链路成功，
            # 否则按钮直通后可能产生位姿跳变，禁止交权。
            operator = self._teleop_cfg(
                teleoperator_type, "CEREBELLUM_MOTION_TELEOPERATOR",
                self._TELE_OPERATOR_DEFAULT, 1, 5)
            # 纯人工遥操（主臂）：与接管同一条小脑桥。厂商 PURE 任务的
            # 夹爪由 databridge 按原始量直传，System0 抓夹反转开关对它
            # 无效；且此固件的 PURE START 会无条件插入 ALL_HOMING。
            # 走桥 = 不发厂商任务、自己持 SDK 会话+心跳、夹爪方向遵循
            # 反转开关。非主臂遥操设备（手套/摇杆）仍走厂商 PURE 路径。
            pure_direct = (not takeover
                           and operator == self._TELE_OPERATOR_DEFAULT
                           and self._pure_direct_enabled())
            if pure_direct:
                self.begin_control("teleop-pure")
            try:
                align_ctx = self._master_align_begin(operator)
            except Exception as exc:
                align_ctx = None
                if pure_direct:
                    try:
                        self.end_control("teleop_pure_align_failed")
                    except Exception:
                        pass
                    raise RuntimeError(
                        "主臂映射对齐失败，未启动人工遥操桥"
                    ) from exc
                if takeover:
                    raise RuntimeError(
                        "主臂映射对齐失败，未执行按钮直接接管"
                    ) from exc
                print(
                    f"[teleop-align] 主臂映射对齐失败（跳过，直接启动遥操）: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
            if takeover:
                # 按钮就是人工交权确认：页面/实体键一旦请求接管，对齐完成后立即
                # 切 mode 13，不再读取或等待左右扳机。夹爪仍由接管桥在建立时
                # 抓取两侧真实开度，并各自走 soft-pickup，因而按钮交权不会造成
                # 夹爪跳变，也不会让夹爪离合阻塞双臂。
                print(
                    "[teleop-takeover] 主臂已对齐；按钮请求直接交权"
                    "（不等待双扳机）",
                    flush=True,
                )
        if operation in (1, 2):
            try:
                if operation == 1 and takeover and not \
                        self._takeover_request_alive(request_id):
                    raise RuntimeError("接管确认已取消，模型继续驱动")
                if direct_takeover:
                    self._takeover_direct_start(
                        pickup_state,
                        request_id=request_id,
                    )
                elif pure_direct:
                    try:
                        self._takeover_direct_start(
                            pickup_state,
                            request_id=request_id,
                            kind="pure_direct",
                        )
                    except Exception:
                        # 纯遥操底下没有模型会话可退回：起桥失败立即
                        # 收掉刚建的 SDK 会话，不把驱动权悬在半空。
                        self.end_control("teleop_pure_start_failed")
                        raise
                elif operation == 2 and getattr(
                        self, "_teleop_task_kind", "pure") == "takeover_direct":
                    self._takeover_direct_stop()
                elif operation == 2 and getattr(
                        self, "_teleop_task_kind", "pure") == "pure_direct":
                    self._pure_direct_stop()
                else:
                    self._teleop_op_rpc(
                        operation, tele_mode, teleoperator_type,
                        takeover=(takeover and operation == 1),
                        release_stale=not takeover,
                    )
            except Exception:
                if align_ctx is not None:
                    self._master_align_finish(
                        align_ctx, restore=True, reason="遥操 START 失败，恢复模型模式")
                    align_ctx = None
                    # 独立 manual/PURE 会话保留旧行为：某些固件在
                    # INFERENCE_FOLLOW 对齐矩阵下会拒绝 PURE START，
                    # 回退 realtime 后按厂商普通遥操路径再试一次。
                    # pure_direct 不重试厂商 PURE——起桥失败的原因多半
                    # 仍在，且 PURE START 会带回零、夹爪方向也不受开关管。
                    if not takeover and not pure_direct:
                        time.sleep(0.3)
                        self._teleop_op_rpc(
                            operation, tele_mode, teleoperator_type,
                            takeover=False, release_stale=True,
                        )
                        continue_after_retry = True
                    else:
                        continue_after_retry = False
                else:
                    continue_after_retry = False
                if not continue_after_retry:
                    raise
        if align_ctx is not None:
            # 遥操控制通道已投入：只收对齐投送，绝不回退
            # realtime（回退 = 主臂在交接瞬间失保持）。
            self._master_align_finish(
                align_ctx, restore=False, reason="遥操通道已接管")
        if operation == 1 and takeover and self._teleop_task_kind == "takeover_native":
            # 会话对账：厂商已原生接管推理会话——本端心跳/主臂镜像若继续持有
            # 会顶掉遥操矩阵：解除主臂镜像（不切 realtime，矩阵已归遥操任务），
            # 本地结束 SDK 控制会话（best-effort，遥操不顺此失败）。
            try:
                self._master_follow_disengage(
                    "teleop_takeover", switch_mode=False)
            except Exception as exc:  # noqa: BLE001
                print(f"[teleop-takeover] 主臂镜像收尾异常: {exc}", flush=True)
            try:
                self.end_control("teleop_takeover")
            except Exception as exc:  # noqa: BLE001
                print(f"[teleop-takeover] 本地会话收尾异常: {exc}", flush=True)
        info = self._task_call(
            self._task_info_client, GetCurrentTaskInfo.Request(), 1.0
        ).task_info
        # 诊断录制启停（best-effort，见 _teleop_diag_hook 注释）：op2 的停录
        # 会先被 _takeover_bridge_finish 的兜底钩子触发一次，此处幂等收口。
        self._teleop_diag_hook(
            operation, takeover=takeover, request_id=request_id)
        return {"task_type": int(info.type), "task_status": int(info.status)}

    def _teleop_diag_hook(self, operation: int, *, takeover: bool = False,
                           request_id: str = "") -> None:
        """遥操诊断录制（teleop_diag.py）的启停挂点：START 成功后开录、
        STOP 收尾落摘要（含每通道样本数/频率）。

        诊断 best-effort——任何异常只打日志，teleoperation() 的成败与
        返回值绝不受录制影响（诊断反噬遥操 = 本末倒置）。记录器实例常驻
        backend（_teleop_diag_recorder），跨会话复用 tap 节点/writer 线程。
        CEREBELLUM_MOTION_TELEOP_DIAG=0 时钩子整体旁路（连记录器都不建）。"""
        try:
            if os.environ.get("CEREBELLUM_MOTION_TELEOP_DIAG", "").strip().lower() \
                    in ("0", "false", "no", "off"):
                return
            recorder = getattr(self, "_teleop_diag_recorder", None)
            if recorder is None:
                if operation != 1:
                    return  # 只有 START 才需要惰性创建
                recorder = teleop_diag.TeleopDiagRecorder()
                self._teleop_diag_recorder = recorder
            if operation == 1:
                info = recorder.start({
                    "request_id": request_id,
                    "takeover": bool(takeover),
                    "kind": str(getattr(self, "_teleop_task_kind", "") or ""),
                })
                if info and not info.get("already_active"):
                    print(
                        f"[teleop-diag] 本次遥操会话录制 -> {info.get('file')}",
                        flush=True,
                    )
            elif operation == 2:
                recorder.stop(f"teleop_rpc_op2 {request_id}")
        except Exception as exc:  # noqa: BLE001
            print(f"[teleop-diag] hook error (teleop unaffected): "
                  f"{type(exc).__name__}: {exc}", flush=True)

    def _teleop_diag_stop_hook(self, reason: str) -> None:
        """桥收尾/内部拆除路径的兜底停录（幂等：未在录 = 空操作）。"""
        recorder = getattr(self, "_teleop_diag_recorder", None)
        if recorder is None or not recorder.is_active:
            return
        try:
            recorder.stop(reason)
        except Exception as exc:  # noqa: BLE001
            print(f"[teleop-diag] stop hook error: {type(exc).__name__}: {exc}",
                  flush=True)

    def _teleop_op_rpc(self, operation: int, tele_mode: int,
                       teleoperator_type: int, takeover: bool = False,
                       release_stale: bool = True,
                       settle_s: float | None = None) -> None:
        """One teleop START/STOP exchange: optionally release stale SDK hold,
        TaskOperation with the heartbeat-settle retry, and (START only) wait
        for RUNNING.

        takeover=True builds the vendor-native 推理中接管 request
        (TELE_OPERATION_TYPE_INFERENCE_TAKEOVER + REQUEST_TYPE_REALTIME_START
        —— 跳过厂商主臂对齐与接管后回零)；recorded as _teleop_task_kind so the
        later STOP mirrors the vendor console's 「退出接管」（继续推理）。"""
        from protocol.srv import TaskOperation, GetCurrentTaskInfo
        if release_stale:
            self._release_stale_control(f"teleop_op{operation}_takeover")
        req = TaskOperation.Request()
        req.operation_type = operation  # 1 START / 2 STOP
        req.task_type = self._TASK_TYPE_TELEOPERATION
        if operation == 1:
            tor = req.task_operation_request.tele_operation_task_request
            tor.type = (self._TELE_OP_TYPE_INFERENCE_TAKEOVER if takeover
                        else self._TELE_OP_TYPE_PURE)
            tor.tele_mode = self._teleop_cfg(
                tele_mode, "CEREBELLUM_MOTION_TELEOP_MODE",
                self._TELE_MODE_DEFAULT, 1, 4)
            tor.teleoperator_type = self._teleop_cfg(
                teleoperator_type, "CEREBELLUM_MOTION_TELEOPERATOR",
                self._TELE_OPERATOR_DEFAULT, 1, 5)
            if takeover:
                tor.take_over_request.request_type = \
                    self._TAKEOVER_REQUEST_REALTIME_START
                tor.take_over_request.reason = "cerebellum /takeover"
        if operation == 2 and getattr(
                self, "_teleop_task_kind", "pure") == "takeover_native":
            # 退出接管（厂商 UI exit_infer_takeover 同语义：退出后推理侧继续）
            tor = req.task_operation_request.tele_operation_task_request
            tor.type = self._TELE_OP_TYPE_INFERENCE_TAKEOVER
            # 厂商 RealtimeTakeoverButton 的 STOP 也带 REALTIME_START；
            # 不带是另一条“对齐接管”的退出语义。
            tor.take_over_request.request_type = \
                self._TAKEOVER_REQUEST_REALTIME_START
        # 显式声明「模式切换不做厂商全身回零」（字段语义见
        # TaskOperationRequest.msg）。注：实机观察 PURE START 在该字段缺省
        # False 时仍双臂回零——真正跳过回零的是接管链路的
        # TELE_OPERATION_TYPE_INFERENCE_TAKEOVER + REALTIME_START 语义。
        req.task_operation_request.need_homing = False
        # The vendor console's 遥操作 start/stop from a *remote* web client
        # passes is_from_remote=true (its browser is external); mirror that
        # (remote homing never drives the arm, but remote TELEOP works —
        # this is how the vendor data-collection UI launches pure teleop).
        req.is_from_remote = True
        res = None
        # Same settle window as homing: the vendor drops the just-released
        # SDK session only after its heartbeat times out, so retry behind it.
        window = settle_s if settle_s is not None else (6.0 if operation == 1 else 3.0)
        deadline = time.time() + window
        while True:
            res = self._task_call(self._task_op_client, req, 2.0)
            if getattr(res, "res", True):
                break
            if time.time() >= deadline:
                state = ""
                try:
                    current = self._task_call(
                        self._task_info_client,
                        GetCurrentTaskInfo.Request(),
                        1.0,
                    ).task_info
                    state = (
                        f" vendor_task(type={int(current.type)},"
                        f"status={int(current.status)})"
                    )
                except Exception:
                    pass
                raise RuntimeError(
                    f"teleop task_operation({operation},1) rejected "
                    f"error_code={int(res.error_code)}{state}"
                )
            time.sleep(0.5)
        # START: the task manager transitions through INITING (2) — wait for
        # teleop actually RUNNING (type=1, status=3) before reporting ok,
        # same contract as _ensure_sdk_task_running.
        if operation == 1:
            run_deadline = time.time() + 10.0
            while True:
                info = self._task_call(
                    self._task_info_client, GetCurrentTaskInfo.Request(), 1.0
                ).task_info
                if int(info.type) == self._TASK_TYPE_TELEOPERATION \
                        and int(info.status) == 3:
                    break
                if time.time() >= run_deadline:
                    raise RuntimeError(
                        f"teleop task did not enter RUNNING after START "
                        f"(type={int(info.type)}, status={int(info.status)})"
                    )
                time.sleep(0.2)
        # 记账：STOP 出院后种类归 pure——下一次 START 重新决定。
        self._teleop_task_kind = (
            "takeover_native" if (operation == 1 and takeover) else "pure"
        )
