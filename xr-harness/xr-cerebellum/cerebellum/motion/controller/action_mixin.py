#!/usr/bin/env python3
"""动作执行（ActionMixin）：动作块、抓取、归位、遥操与手眼标定。

从 motion/controller.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。ActionController 在 action_mixin.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。这是真正的运动执行面：位姿/夹爪下行、端点保持、抓取换手、归位与人工遥操，以及手眼标定的起停。读实现按方法名直达，不必再翻两千多行的单文件。
"""

from .core import *  # noqa: F401,F403

import math
import time

from backend import RobotBackend, RobotStateData
from hand_eye_calibration import Intrinsics
from motion_math import (  # noqa: F401  纯几何/插值工具
    _clip, _distance, _euler_xyz_to_quat, _quat_angle, _quat_nlerp,
    _quat_normalize, _quat_to_euler_xyz, _quat_to_rotation_matrix,
    _smootherstep, _transform_point)
from replay import ReplayStore, TrajectoryPoint

class _HomePreempted(MotionAborted):
    """归零让路信号（内部，不外泄）：新动作请求「在场归零」立刻收手。

    只在 return_home 的循环里抛出、并在同一个 try 里被专门捕获——走通用 except
    会调 request_stop，stop_pending 会把新动作的 _begin_motion 直接拒掉，等于
    把「直接开始」变成「谁都别动」。"""


class ActionMixin:
    """动作执行/抓取/归位/遥操（原 controller.py 1213-2096 段）。"""

    def camera_point_to_action(
        self,
        *,
        camera_frame: str,
        point_xyz: Sequence[float],
        arm: str,
        orientation_mode: str,
        orientation_rpy: Sequence[float],
        approach_offset_xyz: Sequence[float],
        override_gripper: bool,
        gripper_command: float,
    ) -> dict:
        """Convert one fixed-head camera point into a validated 14D action.

        This method is read-only: it samples robot state but never acquires a
        lease and never sends a command. The returned action must still pass
        through ``ExecuteActionChunk`` before it can move the robot.
        """
        arm = (arm or "right").strip().lower()
        if arm not in {"left", "right"}:
            raise InvalidArgument("arm must be left or right")
        configured_frame = self.config.head_camera_frame.strip()
        frame = (camera_frame or "head").strip()
        if frame not in {"head", configured_frame}:
            raise InvalidArgument(
                f"camera_frame must be head or {configured_frame!r}"
            )
        point = tuple(float(value) for value in point_xyz)
        if len(point) != 3 or not all(math.isfinite(value) for value in point):
            raise InvalidArgument("point_xyz must contain three finite metres")
        approach = tuple(float(value) for value in approach_offset_xyz)
        if not approach:
            approach = (0.0, 0.0, 0.0)
        if len(approach) != 3 or not all(math.isfinite(value) for value in approach):
            raise InvalidArgument(
                "approach_offset_xyz must be empty or contain three finite metres"
            )

        transform = getattr(self.config, f"{arm}_neutral_from_head")
        if len(transform) != 16:
            raise InvalidArgument(
                f"{arm} head-camera calibration is not configured"
            )
        point_neutral = _transform_point(transform, point)
        target_tcp_xyz = tuple(
            value + offset for value, offset in zip(point_neutral, approach)
        )

        state = self.backend.get_state()
        current_arm = getattr(state, arm)
        mode = (orientation_mode or "keep_current").strip().lower()
        if mode == "keep_current":
            target_quat = _quat_normalize(current_arm.end_pose[3:7])
            target_rpy = _quat_to_euler_xyz(target_quat)
        elif mode == "explicit_rpy":
            target_rpy = tuple(float(value) for value in orientation_rpy)
            if len(target_rpy) != 3 or not all(
                math.isfinite(value) for value in target_rpy
            ):
                raise InvalidArgument(
                    "orientation_rpy must contain three finite radians for explicit_rpy"
                )
            target_quat = _euler_xyz_to_quat(*target_rpy)
        else:
            raise InvalidArgument(
                "orientation_mode must be keep_current or explicit_rpy"
            )

        rotation = _quat_to_rotation_matrix(target_quat)
        tcp_offset = getattr(self.config, f"{arm}_tcp_offset")
        rotated_offset = tuple(
            sum(rotation[row][column] * tcp_offset[column] for column in range(3))
            for row in range(3)
        )
        target_flange_xyz = tuple(
            target_tcp_xyz[index] - rotated_offset[index]
            for index in range(3)
        )

        left_rpy = _quat_to_euler_xyz(state.left.end_pose[3:7])
        right_rpy = _quat_to_euler_xyz(state.right.end_pose[3:7])
        action = [
            *state.left.end_pose[:3],
            *left_rpy,
            state.left.gripper,
            *state.right.end_pose[:3],
            *right_rpy,
            state.right.gripper,
        ]
        offset = 0 if arm == "left" else 7
        action[offset : offset + 6] = [*target_flange_xyz, *target_rpy]
        if override_gripper:
            if not math.isfinite(float(gripper_command)):
                raise InvalidArgument("gripper_command must be finite")
            action[offset + 6] = float(gripper_command)
        action = self._normalize_actions([action])[0]

        result = {
            "ok": True,
            "error": "",
            "camera_frame": configured_frame,
            "arm": arm,
            "point_neutral_xyz": point_neutral,
            "target_tcp_pose": (*target_tcp_xyz, *target_quat),
            "target_flange_pose": (*target_flange_xyz, *target_quat),
            "action_14d": action,
            "transform_neutral_from_camera": transform,
            "calibration_date": self.config.camera_calibration_date,
            "robot_sn": self.config.camera_calibration_robot_sn,
            "state_timestamp_unix_ms": state.timestamp_unix_ms,
            "orientation_mode": mode,
            "tcp_offset": tcp_offset,
        }
        self._logger.write(
            "camera_point_to_action",
            camera_frame=configured_frame,
            arm=arm,
            point_camera_xyz=point,
            point_neutral_xyz=point_neutral,
            target_tcp_pose=result["target_tcp_pose"],
            target_flange_pose=result["target_flange_pose"],
            action_14d=action,
            orientation_mode=mode,
            calibration_date=self.config.camera_calibration_date,
            calibration_robot_sn=self.config.camera_calibration_robot_sn,
        )
        return result


    def _start_pose_track(self, request_id: str) -> threading.Event | None:
        """Launch the measured-pose sampler for one chunk; never raises."""
        if not self._pose_track_enabled:
            return None
        stop = threading.Event()
        thread = threading.Thread(
            target=self._pose_track_loop,
            args=(request_id, stop),
            name="pose-track-sampler",
            daemon=True,
        )
        thread.start()
        return stop

    def _pose_track_loop(
        self, request_id: str, stop: threading.Event
    ) -> None:
        period = self._pose_track_period_s
        started = time.perf_counter()
        deadline = math.inf  # streaming phase; set when the chunk ends
        seq = 0
        while True:
            now = time.perf_counter()
            stopping = stop.is_set()
            if stopping:
                if math.isinf(deadline):
                    deadline = now + self._pose_track_tail_s
                if now >= deadline:
                    return
            try:
                state = self.backend.get_state()
                self._pose_logger.write(
                    "pose_track",
                    request_id=request_id,
                    seq=seq,
                    t_ms=round((now - started) * 1000.0, 1),
                    phase="tail" if stopping else "stream",
                    state_timestamp_unix_ms=state.timestamp_unix_ms,
                    left_end_pose=list(state.left.end_pose),
                    right_end_pose=list(state.right.end_pose),
                    left_gripper=state.left.gripper,
                    right_gripper=state.right.gripper,
                )
            except Exception:
                # Telemetry diagnostics must never affect motion.
                pass
            seq += 1
            time.sleep(period)


    def execute_action_chunk(
        self,
        *,
        lease_token: str,
        request_id: str,
        instruction: str,
        actions: Sequence[Sequence[float]],
        control_dt_s: float,
        interpolation: int,
        interpolation_mode: str,
        desktop_compat: bool = False,
        is_active: Callable[[], bool] = lambda: True,
    ) -> dict:
        request_id = self._request_id(request_id)
        client_id = "lease-free"
        cache_key = f"motion:{request_id}"
        cached = self._cached(cache_key)
        if cached is not None:
            return {**cached, "deduplicated": True}
        dt = self._control_dt(control_dt_s)
        interpolation = self._interpolation(interpolation)
        mode = (interpolation_mode or self.config.interpolation_mode).strip().lower()
        if mode not in {"linear", "smootherstep", "pchip"}:
            raise InvalidArgument(
                "interpolation_mode must be pchip, smootherstep, or linear"
            )
        normalized_actions = self._normalize_actions(
            actions,
            enforce_workspace=not desktop_compat,
        )

        if not self._action_lock.acquire(blocking=False):
            # 在场归零先让路（新任务要「直接开始」，不等 2.5s 归零走完）。
            if not self._yield_homing_for_new_action():
                raise ControllerBusy("another motion operation is active")
        started = time.perf_counter()
        executed = 0
        motion_end_reason = "motion_complete"
        # None = 交给后端按 reason 判定（成功收尾走空闲宽限、故障立即归还）。
        keep_session: bool | None = None
        pose_track_stop = None
        # F3.3 (replay-alignment-audit.md): wall clocks of the first and
        # last command that actually reached the backend in THIS chunk —
        # the RPC-level execution window the platform aligns against.
        # Initialised before the try block: exception paths (chunk startup
        # failure, scoped cancel, ...) read them unconditionally below.
        # Stays 0 when nothing was sent, which the contract defines as
        # "unknown".
        first_command_unix_ms = 0
        last_command_unix_ms = 0
        try:
            self._begin_motion(lease_token)
            initial = self.backend.get_state()
            commands = self._commands(
                normalized_actions,
                initial,
                interpolation,
                mode,
                validate_steps=not desktop_compat,
            )
            with self._state_lock:
                stop_sequence = self._stop_sequence
            self._logger.write(
                "action_start",
                request_id=request_id,
                client_id=client_id,
                instruction=instruction,
                input_steps=normalized_actions,
                action_chunk_length=len(normalized_actions),
                requested_steps=len(normalized_actions),
                interpolated_steps=len(commands),
                control_dt_s=dt,
                interpolation=interpolation,
                interpolation_mode=mode,
                safety_profile=(
                    "desktop_compat" if desktop_compat else "guarded"
                ),
            )
            try:
                pose_track_stop = self._start_pose_track(request_id)
            except Exception:
                pose_track_stop = None
            tracking_bad = velocity_bad = 0
            # 时间对齐原则：ros_topic 入队帧的序号 → source_step 映射。发布
            # 事实在 chunk 边界回读（_resolve_pose_delivery），轨迹点戳
            # 随后改写为真实 publish 墙钟；非 ros_topic 传输返回 None，映射
            # 保持为空、语义退回「调用返回即送达」的旧行为。
            pose_seq_by_step: dict[int, int] = {}
            next_command_at = time.perf_counter()
            for index, command in enumerate(commands):
                if index:
                    next_command_at += dt
                    delay_s = next_command_at - time.perf_counter()
                    if delay_s > 0:
                        time.sleep(delay_s)
                    else:
                        # Never burst commands to catch up after a slow SDK/state call.
                        next_command_at = time.perf_counter()
                self._ensure_active(
                    lease_token, stop_sequence, is_active, "action chunk"
                )
                # Cartesian pose interpolation runs at the command cadence;
                # grippers only need one update per model row, not every
                # interpolated control tick. This avoids reliable gripper
                # DDS traffic on every arm pose command and prevents the
                # reliable gripper topics from back-pressuring pose commands.
                pose_seq = self.backend.send_arm_end_pose(
                    command.left_pose,
                    command.right_pose,
                )
                if pose_seq is not None:
                    pose_seq_by_step[index] = int(pose_seq)
                if (
                    index == 0
                    or index == len(commands) - 1
                    or index % interpolation == 0
                ):
                    self.backend.send_grippers(
                        command.left_gripper,
                        command.right_gripper,
                    )
                # The physical replay timeline is made from commands that
                # were actually accepted by the backend.  Append after all
                # sends belonging to this command; a takeover-preempted chunk
                # then naturally contributes only its executed prefix, and a
                # gripper-send failure cannot leave a phantom replay point.
                try:
                    point = self.trajectory.append(
                        left_pose=command.left_pose,
                        right_pose=command.right_pose,
                        left_gripper=command.left_gripper,
                        right_gripper=command.right_gripper,
                        source_chunk=request_id,
                        source_step=index,
                        control_dt_s=dt,
                    )
                    if first_command_unix_ms == 0:
                        first_command_unix_ms = point.timestamp_unix_ms
                    last_command_unix_ms = point.timestamp_unix_ms
                except Exception as exc:
                    # Trajectory capture is diagnostic/replay state and must
                    # never turn a successful physical command into a motion
                    # failure. Keep the failure visible in the RPC log.
                    self._logger.write(
                        "trajectory_append_failed",
                        request_id=request_id,
                        command_index=index,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                executed = index + 1
                if index % self.config.log_every_n_steps == 0:
                    self._logger.write(
                        "command",
                        request_id=request_id,
                        instruction=instruction,
                        command_index=index,
                        left_pose=command.left_pose,
                        right_pose=command.right_pose,
                        left_gripper=command.left_gripper,
                        right_gripper=command.right_gripper,
                    )
                if (
                    not desktop_compat
                    and self.config.software_motion_limits_enabled
                    and (
                        (index + 1) % self.config.state_check_interval == 0
                        or index == len(commands) - 1
                    )
                ):
                    tracking_bad, velocity_bad = self._motion_guard(
                        command, tracking_bad, velocity_bad
                    )
            # Continue publishing the endpoint before resolving the async pose
            # delivery ledger. A ledger read may wait up to 250 ms; placing it
            # here leaves the Cartesian controller without fresh input at the
            # exact chunk boundary.
            stream_ended_at = time.perf_counter()
            endpoint_hold = {}
            if not desktop_compat and self.config.endpoint_hold_timeout_s > 0:
                endpoint_hold = self._hold_endpoint_until_reached(
                    command=commands[-1],
                    control_dt_s=dt,
                    lease_token=lease_token,
                    stop_sequence=stop_sequence,
                    is_active=is_active,
                    request_id=request_id,
                    stream_ended_at=stream_ended_at,
                )
                # F3.3: the hold re-sends physically reach the backend —
                # extend the measured execution window past the last
                # interpolation step or replay alignment would mark the
                # still-servoing window as "no command executing".
                hold_last_unix_ms = int(endpoint_hold.get("last_hold_unix_ms") or 0)
                if hold_last_unix_ms:
                    last_command_unix_ms = max(last_command_unix_ms, hold_last_unix_ms)
            # The ledger only annotates original trajectory steps; endpoint
            # repetitions have their own result field and remain in the timing
            # ledger for this chunk. The journal retains their earlier facts.
            delivery = self._resolve_pose_delivery(request_id, pose_seq_by_step)
            published_ts = sorted(delivery["published_by_step"].values())
            if published_ts:
                first_command_unix_ms = published_ts[0]
                last_command_unix_ms = max(last_command_unix_ms, published_ts[-1])
            result = self._action_result(
                started=started,
                request_id=request_id,
                requested_steps=len(normalized_actions),
                interpolated_steps=len(commands),
                executed_steps=executed,
                first_command_unix_ms=first_command_unix_ms,
                last_command_unix_ms=last_command_unix_ms,
            )
            # 送达真值（时间对齐原则）：ros_topic 有实测，同步传输退化为
            # 「全部被受理」；unresolved = 台账窗口内未见事实（保守按送达计，
            # 日志 unresolved 列可查）。
            result["delivered_steps"] = (
                len(delivery["published_by_step"]) if delivery["published_by_step"]
                else (executed - len(delivery["undelivered_steps"]))
                if pose_seq_by_step else executed)
            result["superseded_steps"] = len(delivery["undelivered_steps"])
            result["unresolved_delivery_steps"] = delivery["unresolved_steps"]
            result.update(endpoint_hold)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            # A client-side scoped cancellation is how motion_loop preempts an
            # in-flight model chunk for takeover/correction.  It is an expected
            # handoff, not a hardware/control failure: keep the SDK heartbeat and
            # master-follow alive through the normal idle grace so takeover can
            # reuse the already-hot control session.  Operator stops (WebUI
            # 终止/SafeStop bumping the stop sequence) are the same kind of
            # handoff — homing or the next run follows immediately — so they
            # keep the session too (see stop_abort below); only real failures
            # take the immediate-release path.
            scoped_rpc_cancel = (
                isinstance(exc, MotionAborted)
                and str(exc).endswith("RPC was cancelled")
            )
            # 「谁按了停」而不是「哪坏了」：stop 序列推进（WebUI「终止任务」/
            # 接管的 SafeStop 就地冻住）是交接而不是故障——紧接着就是关节归零
            # 或下一个 run。会话留着走空闲宽限，否则归零要重付一整轮厂商
            # SDK/END_POSE 模式切换（实测 0.7–3.4s，就是操作员看到的
            # 「终止完了到关节开始动之间那一两秒」）。
            # stop 序列在 chunk 期间推进 = 操作员按了停（WebUI 终止 / 接管
            # SafeStop 就地冻住）。按序列比对而不是按异常文案：_ensure_active
            # 抛的是 _last_stop_reason（"cancelled via /terminate" 之类），
            # 文案匹配会漏。locals().get 防御启动失败路径（stop_sequence 尚未
            # 绑定——见 ExecuteWindowTest 的 UnboundLocalError 回归）。
            with self._state_lock:
                current_stop_sequence = self._stop_sequence
            started_stop_sequence = locals().get("stop_sequence")
            stop_abort = (
                started_stop_sequence is not None
                and current_stop_sequence != started_stop_sequence
            )
            motion_end_reason = (
                "motion_complete" if scoped_rpc_cancel else "motion_failed"
            )
            # 抢占（scoped cancel）已由 reason 表达；停止推进用它自己的
            # motion_failed 记账，但同样要求会话保持热态。
            keep_session = True if stop_abort else None
            if not scoped_rpc_cancel:
                self.request_stop(reason)
            self._hold_current_locked()
            # Preempted chunks: the window of the executed prefix still counts
            # — a scoped cancel carries no client-side receipt, so this (plus
            # the archived trajectory points, F3.5) is the only real record of
            # how far the chunk physically ran.
            delivery = self._resolve_pose_delivery(
                request_id, locals().get("pose_seq_by_step") or {}, wait_s=0.0)
            published_ts = sorted(delivery["published_by_step"].values())
            if published_ts:
                first_command_unix_ms = published_ts[0]
                last_command_unix_ms = max(last_command_unix_ms, published_ts[-1])
            result = self._action_result(
                started=started,
                request_id=request_id,
                requested_steps=len(normalized_actions),
                interpolated_steps=len(locals().get("commands", [])),
                executed_steps=executed,
                error=reason,
                first_command_unix_ms=first_command_unix_ms,
                last_command_unix_ms=last_command_unix_ms,
            )
            result["delivered_steps"] = (
                len(delivery["published_by_step"]) if delivery["published_by_step"]
                else (executed - len(delivery["undelivered_steps"]))
                if locals().get("pose_seq_by_step") else executed)
            result["superseded_steps"] = len(delivery["undelivered_steps"])
            result["unresolved_delivery_steps"] = delivery["unresolved_steps"]
        finally:
            if pose_track_stop is not None:
                # The sampler self-terminates after its convergence tail.
                pose_track_stop.set()
            self._end_motion(motion_end_reason, keep_session=keep_session)
            self._action_lock.release()
        final_state = None
        final_state_error = ""
        for attempt in range(3):
            try:
                final_state = self.get_state()
                break
            except Exception as exc:
                final_state_error = f"{type(exc).__name__}: {exc}"
                if attempt < 2:
                    time.sleep(0.1)
        if final_state is None:
            # The motion command has already completed; a transient vendor
            # telemetry gap must not turn a successful chunk into a retry.
            final_state = initial
            self._logger.write(
                "final_state_unavailable",
                request_id=request_id,
                error=final_state_error,
            )
        result["final_state"] = final_state
        self._logger.write(
            "action_end",
            request_id=request_id,
            ok=result["ok"],
            action_chunk_length=result["requested_steps"],
            executed_steps=result["executed_steps"],
            elapsed_ms=result["elapsed_ms"],
            first_command_unix_ms=result["first_command_unix_ms"],
            last_command_unix_ms=result["last_command_unix_ms"],
            error=result["error"],
            endpoint_hold_steps=result.get("endpoint_hold_steps", 0),
            endpoint_position_error_m=result.get("endpoint_position_error_m"),
            endpoint_rotation_error_rad=result.get("endpoint_rotation_error_rad"),
            last_hold_unix_ms=result.get("last_hold_unix_ms", 0),
        )
        self._cache_result(cache_key, result)
        return result

    def set_grippers(
        self,
        *,
        lease_token: str,
        request_id: str,
        left: float,
        right: float,
        duration_s: float,
        is_active: Callable[[], bool] = lambda: True,
    ) -> dict:
        request_id = self._request_id(request_id)
        cache_key = f"motion:{request_id}"
        cached = self._cached(cache_key)
        if cached is not None:
            return {**cached, "deduplicated": True}
        left = self._gripper(left)
        right = self._gripper(right)
        duration_s = duration_s or 1.0
        if not 0.05 <= duration_s <= 10.0:
            raise InvalidArgument("duration_s must be in [0.05, 10]")
        if not self._action_lock.acquire(blocking=False):
            # 在场归零先让路（与 run_action 同一纪律：新任务必须能直接开始）。
            if not self._yield_homing_for_new_action():
                raise ControllerBusy("another motion operation is active")
        started = time.perf_counter()
        try:
            self._begin_motion(lease_token)
            with self._state_lock:
                stop_sequence = self._stop_sequence
            self._execute_gripper_trajectory(
                lease_token=lease_token,
                stop_sequence=stop_sequence,
                is_active=is_active,
                operation="set grippers",
                left=left,
                right=right,
                timeout_s=duration_s,
                request_id=request_id,
            )
            result = self._operation_result(started, request_id=request_id)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            self.request_stop(reason)
            self._hold_current_locked()
            result = self._operation_result(
                started, request_id=request_id, error=reason
            )
        finally:
            self._end_motion()
            self._action_lock.release()
        result["final_state"] = self.get_state()
        self._cache_result(cache_key, result)
        return result

    def safe_stop(self, reason: str = "") -> dict:
        started = time.perf_counter()
        reason = reason.strip() or "safe_stop_rpc"
        with self._state_lock:
            self._stop_pending += 1
        self.request_stop(reason)
        self._cancel_hand_eye(f"safe_stop:{reason}")
        try:
            with self._action_lock:
                # The active motion catches the stop sequence and sends its
                # final hold before releasing backend control. Acquiring this
                # lock is the completion barrier; when idle there is no SDK
                # session to hold.
                pass
        finally:
            with self._state_lock:
                self._stop_pending -= 1
        self._logger.write("safe_stop_complete", reason=reason)
        return self._operation_result(started)

    # ── 手眼自动标定（F9）───────────────────────────────────────────
    # 互斥纪律与其余长程动作（replay/teleop/return_home）同款：_busy + replay
    # 运行中拒开始；开始后 worker 是唯一占有 send_arm_end_pose 的发令方——
    # 此时段任何 EnterOnly/回放/任务都会被 _busy 门拒，不再叠加控制风波。

    def _cancel_hand_eye(self, reason: str) -> None:
        with self._hand_eye_lock:
            run = self._hand_eye
        if run is not None:
            run.stop(reason)

    def hand_eye_start(self, *, request_id: str, arm: str, marker_color: str,
                       fx: float, fy: float, cx: float, cy: float,
                       speed_hint_mps: float) -> dict:
        request_id = self._request_id(request_id)
        arm = (arm or "right").strip()
        marker_color = (marker_color or "red").strip()
        # 参数校验前移（白名单之外立即拒——攻击面=平台，不等到走一半）。
        if arm not in ("left", "right"):
            raise InvalidArgument(f"arm must be left or right, got {arm!r}")
        if marker_color not in HSV_MARKERS:
            raise InvalidArgument(
                f"marker_color must be one of {sorted(HSV_MARKERS)}, "
                f"got {marker_color!r}")
        for name, value in (("fx", fx), ("fy", fy), ("cx", cx), ("cy", cy)):
            if not math.isfinite(float(value)):
                raise InvalidArgument(f"{name} must be finite")
        intr = Intrinsics(fx=float(fx), fy=float(fy),
                          cx=float(cx), cy=float(cy))
        with self._state_lock:
            if self._closed:
                raise MotionAborted("controller is closing")
            if self._busy or self._stop_pending:
                raise ControllerBusy("a motion operation is active")
        if self.replay.status().get("running"):
            raise ControllerBusy("replay is running (stop it first)")
        with self._hand_eye_lock:
            current = self._hand_eye
            if current is not None and current.status()["busy"]:
                raise ControllerBusy("another hand-eye calibration is running")
            # 上一轮的结果保留可读，新一轮直接整体替换。
            run = HandEyeCalibrationRun(
                self, arm=arm, color=marker_color, intrinsics=intr,
                speed_mps=float(speed_hint_mps) if speed_hint_mps else 0.04)
            self._hand_eye = run
        # 开始 = 锁外起线程；与同刻 start 竞态的保险 = 上面 _busy/replay 双闸
        # 后再过 _hand_eye_lock（同秒双点开始只后一个生效，前一个被拒）。
        self._logger.write(
            "hand_eye_start", request_id=request_id, arm=arm,
            color=marker_color, waypoints=len(run._waypoints))
        run.start()
        return {
            "accepted": True, "request_id": request_id, "arm": arm,
            "color": marker_color,
            "waypoints": len(run._waypoints),
            "applied_speed_mps": round(run.speed_mps, 4),
        }

    def hand_eye_status(self) -> dict:
        with self._hand_eye_lock:
            run = self._hand_eye
        if run is None:
            return {"idle": True, "busy": False, "done": 0, "sampled": 0,
                    "points": [], "active_waypoint": -1,
                    "error": "", "result": None}
        snap = run.status()
        snap["idle"] = False
        return snap

    def hand_eye_cancel(self, *, request_id: str) -> dict:
        request_id = self._request_id(request_id)
        self._cancel_hand_eye(f"rpc_cancel:{request_id}")
        return {"ok": True, "request_id": request_id}

    def teleoperation(self, *, lease_token: str, request_id: str, operation: int,
                      tele_mode: int = 0, teleoperator_type: int = 0,
                      takeover: bool = False) -> dict:
        """Forward the vendor teleoperation task operation (1 start / 2 stop /
        3 query). Only the vendor_sdk backend owns this capability; motion must
        be idle — teleop hands arm authority to the operator, never overlaps a
        motion operation.

        takeover=True marks a 模型 run 接管。backend 按当前厂商 task
        类型选择原生 INFERENCE_TAKEOVER，或对小脑 SDK/VLA 会话
        保留同一 SDK 任务，热切 ENDPOSE_TELEOP + databridge 输入；
        不走会强制 ALL_HOMING 的 PURE START。上层不需要猜测
        厂商 task manager 的会话类型。"""
        request_id = self._request_id(request_id)
        with self._state_lock:
            if self._busy:
                raise ControllerBusy("a motion operation is active")
        backend = self.backend
        teleop_fn = getattr(backend, "teleoperation", None)
        if teleop_fn is None:
            raise InvalidArgument(
                f"backend {getattr(backend, 'name', type(backend).__name__)} "
                "does not support teleoperation tasks"
            )
        self._logger.write(
            "teleoperation_request",
            request_id=request_id,
            operation=int(operation),
            tele_mode=int(tele_mode),
            teleoperator_type=int(teleoperator_type),
            takeover=bool(takeover),
        )
        vendor = teleop_fn(
            int(operation),
            tele_mode=int(tele_mode),
            teleoperator_type=int(teleoperator_type),
            takeover=bool(takeover),
            request_id=request_id,
        )
        return {
            "ok": True,
            "request_id": request_id,
            "operation": int(operation),
            "task_type": vendor.get("task_type"),
            "task_status": vendor.get("task_status"),
        }

    def set_master_follow(self, *, lease_token: str, request_id: str,
                          enabled: bool) -> dict:
        """主从跟随开关（vendor SDK task 的 master_arm_mode）。busying 拒绝——
        热切换要 STOP/START 厂商 SDK 会话，绝不能打断进行中的运动操作。"""
        request_id = self._request_id(request_id)
        with self._state_lock:
            if self._busy:
                raise ControllerBusy("a motion operation is active")
        backend = self.backend
        follow_fn = getattr(backend, "set_master_follow", None)
        if follow_fn is None:
            raise InvalidArgument(
                f"backend {getattr(backend, 'name', type(backend).__name__)} "
                "does not support master-slave follow"
            )
        self._logger.write(
            "master_follow_request",
            request_id=request_id,
            enabled=bool(enabled),
        )
        result = follow_fn(bool(enabled))
        return {
            "ok": True,
            "request_id": request_id,
            "enabled": bool(result.get("enabled")),
            "applied": bool(result.get("applied")),
            "pending": bool(result.get("pending")),
            "task_type": result.get("task_type"),
            "task_status": result.get("task_status"),
            "master_arm_mode": result.get("master_arm_mode", -1),
            "detail": result.get("detail", ""),
        }

    def _yield_homing_for_new_action(self, *, wait_s: float = 0.6) -> bool:
        """新动作进场时先请「在场归零」让路，再决定要不要 busy。

        2026-09-11 用户定调：关节归零在飞时来了新任务，必须**直接开始**——既不
        能等 288 步 / ~2.5s 的归零行程走完，也不能把新任务的第一个 chunk 拒成
        busy（旧行为就是拒 + 上层重试，操作员看到的是「点了运行机械臂不理人，
        过两秒才动」）。

        返回 True = 已拿到动作锁，调用方直接继续；False = 没在归零或让路没等到，
        调用方按原语义抛 ControllerBusy。只有真的在归零时才等待，因此回放/遥操/
        接管之间的互斥语义分毫不变。
        """
        if not getattr(self, "_home_active", False):
            return False
        preempt = getattr(self, "_home_preempt", None)
        if preempt is None:
            return False
        preempt.set()
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while time.monotonic() < deadline:
            if self._action_lock.acquire(timeout=0.05):
                return True
            if not getattr(self, "_home_active", False):
                break
        return self._action_lock.acquire(blocking=False)

    def return_home(
        self,
        *,
        lease_token: str,
        request_id: str,
        duration_s: float,
        gripper_open_position: float,
        gripper_open_duration_s: float,
        is_active: Callable[[], bool] = lambda: True,
    ) -> dict:
        request_id = self._request_id(request_id)
        cache_key = f"motion:{request_id}"
        cached = self._cached(cache_key)
        if cached is not None:
            return {**cached, "deduplicated": True}
        duration_s = duration_s or self.config.home_duration_s
        gripper_open_duration_s = (
            gripper_open_duration_s
            or self.config.home_gripper_open_duration_s
        )
        if not 1.0 <= duration_s <= 30.0:
            raise InvalidArgument("home duration_s must be in [1, 30]")
        if not 0.2 <= gripper_open_duration_s <= 10.0:
            raise InvalidArgument(
                "gripper_open_duration_s must be in [0.2, 10]"
            )
        if not self._action_lock.acquire(blocking=False):
            if not self._yield_homing_for_new_action():
                raise ControllerBusy("another motion operation is active")
        started = time.perf_counter()
        # 让路标志：新动作进来时会置位（见 _yield_homing_for_new_action），本次
        # 归零在下一步跳出——「归零在飞时来新任务直接开始」的落地点。
        preempt = getattr(self, "_home_preempt", None)
        if preempt is not None:
            preempt.clear()
        self._home_active = True
        try:
            self._begin_motion(lease_token)
            with self._state_lock:
                stop_sequence = self._stop_sequence
            initial = self.backend.get_state()
            dt = self.config.control_dt_default_s
            # 抓夹目标：不追求全开（全开可能碰到别的物体），默认在结束时开度上
            # 「多开一点」（current + home_gripper_open_delta），并封顶到 G 抓夹
            # 物理最大开度 home_gripper_open_max（真机 ~1.5）。显式传了固定开度
            # （gripper_open_position > 0）则按显式值。
            if gripper_open_position and gripper_open_position > 0:
                target_left = self._gripper(gripper_open_position)
                target_right = self._gripper(gripper_open_position)
            else:
                target_left = min(
                    float(initial.left.gripper) + self.config.home_gripper_open_delta,
                    self.config.home_gripper_open_max,
                )
                target_right = min(
                    float(initial.right.gripper) + self.config.home_gripper_open_delta,
                    self.config.home_gripper_open_max,
                )
            # 夹爪「张开→保持→闭合」全程与关节归零**同窗推进**：原来先把夹爪
            # 张开（阻塞 gripper_open_duration_s）关节才动，后来张开段并进归零
            # 循环、但闭合仍在到位之后串行执行（多等一段松夹时长）。现在三段
            # 都在归零循环内按同一条 smootherstep 缓动推进——前段张开、中段
            # 保持、末段闭合，最后一拍的命令即闭合位：关节到零位时夹爪已重新
            # 闭合完毕，RPC 不再为闭合多留任何时间（用户定调 2026-10-06：
            # 「归位到零位的同时，抓夹已经重新闭合完了，不用等待」）。
            # 单一写者不变：位姿与夹爪在同一次 send_end_pose 里发出，既不和
            # PCHIP 线程抢目标（force=False 的未变跳过会把中间值顶掉），也
            # 不占额外线程。
            open_left_start = self._gripper(initial.left.gripper)
            open_right_start = self._gripper(initial.right.gripper)
            # 闭合位（归零后的中性开度）提前算好——末段缓动的终点。
            close_position = self._gripper(
                self.config.home_gripper_close_position
            )
            tracking_bad = velocity_bad = 0

            home = Command(
                left_pose=tuple(self.config.home_left_pose),
                right_pose=tuple(self.config.home_right_pose),
                left_gripper=target_left,
                right_gripper=target_right,
            )
            start_command = Command(
                left_pose=tuple(initial.left.end_pose),
                right_pose=tuple(initial.right.end_pose),
                left_gripper=target_left,
                right_gripper=target_right,
            )
            steps = max(2, int(duration_s / dt))
            requested_grip_steps = max(
                1, min(int(round(gripper_open_duration_s / dt)), steps))
            if requested_grip_steps * 2 <= steps:
                open_steps = close_steps = requested_grip_steps
            else:
                # 行程装不下完整「开→合」双缓动（松夹时长配得接近归零行程）：
                # 两段对半平分行程——无论参数多极端，最后一拍仍收敛到闭合位。
                open_steps = max(1, steps // 2)
                close_steps = max(1, steps - open_steps)
            self._logger.write(
                "return_home_start",
                request_id=request_id,
                duration_s=duration_s,
                gripper_open_duration_s=gripper_open_duration_s,
                gripper_open_effective_s=round(open_steps * dt, 4),
                gripper_close_effective_s=round(close_steps * dt, 4),
                gripper_parallel=True,
                start_left_pose=start_command.left_pose,
                start_right_pose=start_command.right_pose,
            )
            # 丝滑归零（用户反馈「归零卡卡的」，主从镜像时尤为明显）：
            # 1) 绝对时间节拍——每步按 start + i·dt 打点，sleep 睡到该时刻，
            #    不再以「推一帧睡一段」的相对节奏走（motion_guard 的同步读与
            #    ROS 发布抖动会从每一步里扣除出节拍空洞，表现为顿挫感）。
            # 2) 守护采样放宽到 return_home 专用间隔（250ms 一次）：归零是
            #    连续平滑插值的慢速安全动作，护栏改稀疏取样后仍保最终步
            #    必检；被卡的中止链路照旧（_ensure_active / MotionAborted）。
            guard_interval = max(
                1, int(self.config.home_state_check_interval_s / dt))
            rail_started = time.perf_counter()
            for index in range(steps):
                if preempt is not None and preempt.is_set():
                    raise _HomePreempted("preempted by a new motion request")
                self._ensure_active(
                    lease_token, stop_sequence, is_active, "return home"
                )
                blend = _smootherstep((index + 1) / steps)
                command = self._lerp_command(start_command, home, blend)
                # 夹爪三段式与关节同拍推进（见上）：前 open_steps 拍从起始开度
                # 缓动到「轻微松开」目标 → 中段保持 → 末 close_steps 拍缓动回
                # 闭合位。归零行程的最后一拍夹爪命令 = 闭合位。
                step_no = index + 1
                if step_no <= open_steps:
                    grip_blend = _smootherstep(step_no / open_steps)
                    left_gripper = (
                        open_left_start
                        + (target_left - open_left_start) * grip_blend)
                    right_gripper = (
                        open_right_start
                        + (target_right - open_right_start) * grip_blend)
                elif step_no > steps - close_steps:
                    grip_blend = _smootherstep(
                        (step_no - (steps - close_steps)) / close_steps)
                    left_gripper = (
                        target_left
                        + (close_position - target_left) * grip_blend)
                    right_gripper = (
                        target_right
                        + (close_position - target_right) * grip_blend)
                else:
                    left_gripper = target_left
                    right_gripper = target_right
                self.backend.send_end_pose(
                    command.left_pose,
                    command.right_pose,
                    left_gripper,
                    right_gripper,
                )
                if index % self.config.log_every_n_steps == 0:
                    self._logger.write(
                        "return_home_command",
                        request_id=request_id,
                        command_index=index,
                        left_pose=command.left_pose,
                        right_pose=command.right_pose,
                        left_gripper=left_gripper,
                        right_gripper=right_gripper,
                    )
                # 本步的绝对发车时刻：节拍健壮性来自累积误差归零而非单步补偿。
                frame_deadline = rail_started + (index + 1) * dt
                frame_slack = frame_deadline - time.perf_counter()
                if frame_slack > 0:
                    time.sleep(frame_slack)
                if (
                    index % guard_interval == 0
                    or index == steps - 1
                ):
                    tracking_bad, velocity_bad = self._motion_guard(
                        command, tracking_bad, velocity_bad
                    )
            # 夹爪「张开→闭合」已在归零行程内同步走完（最后一拍的命令即闭合
            # 位），到位后不再有任何串行闭合段。此处只留一条 best-effort 终态
            # 诊断——读数偏离闭合位（真机夹爪量程/跟踪滞后）只记一行，既不延长
            # 归零，也绝不改变归零终局。
            try:
                final = self.backend.get_state()
                close_error = max(
                    abs(float(final.left.gripper) - close_position),
                    abs(float(final.right.gripper) - close_position),
                )
                if close_error > self.config.gripper_reached_tolerance:
                    self._logger.write(
                        "return_home_gripper_close_best_effort",
                        request_id=request_id,
                        error=(
                            "in-window close ramp did not reach target: "
                            f"max_error={close_error:.4f}"
                        ),
                    )
            except Exception as exc:  # noqa: BLE001 - 诊断绝不打断归零
                self._logger.write(
                    "return_home_gripper_close_check_failed",
                    request_id=request_id,
                    error=f"{type(exc).__name__}: {exc}",
                )
            result = self._operation_result(started, request_id=request_id)
        except _HomePreempted:
            # 让路（新任务在等这把锁）：
            # - 不 request_stop：stop_pending 会把新动作的 _begin_motion 直接拒掉；
            # - 不闭合夹爪：新任务自己决定夹爪目标，别抢它的执行器；
            # - 保持当前位姿（夹爪停在原地）后立刻释放动作锁。
            # 返回 ok=False + preempted 标记：平台侧据此跳过归零后的自动标定。
            self._logger.write(
                "return_home_preempted",
                request_id=request_id,
                reason="new motion request",
                steps=steps,
            )
            self._hold_current_locked()
            result = self._operation_result(
                started, request_id=request_id,
                error="preempted by a new motion request")
            result["preempted"] = True
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            self.request_stop(reason)
            self._hold_current_locked()
            result = self._operation_result(
                started, request_id=request_id, error=reason
            )
        finally:
            self._home_active = False
            self._end_motion()
            self._action_lock.release()
        result["final_state"] = self.get_state()
        self._cache_result(cache_key, result)
        return result

    def calibrate_gripper_zero(self, *, request_id: str = "") -> dict:
        """抓夹零点校准（独立维护操作；用户 2026-09-19 定调：例程 ~20s 太
        长，不并归位——平台设置页专门按钮触发，见 CalibrateGripperZero RPC）。

        互斥与运动动作同一纪律（_action_lock；在场归零让路）。与 set_grippers
        不同：失败**不** request_stop、**不** _begin_motion/_end_motion——
        本校准不发任何臂部运动指令，夹爪全程由厂商例程管理，中途失败把现场
        留给那次例程自己收尾（后端已负责尽力再激活控制器）。
        """
        request_id = self._request_id(request_id)
        if not self._action_lock.acquire(blocking=False):
            # 与 set_grippers 同款：在场归零给新请求让路。
            if not self._yield_homing_for_new_action():
                raise ControllerBusy("another motion operation is active")
        started = time.perf_counter()
        self._logger.write("gripper_zero_calibrate_begin",
                           request_id=request_id)
        sides: dict = {}
        try:
            sides = self.backend.calibrate_gripper_zero(
                recal_timeout_s=self.config.gripper_zero_recal_timeout_s,
                min_run_s=self.config.gripper_zero_min_run_s,
                close_position=self.config.home_gripper_close_position,
                close_band_rad=self.config.gripper_zero_close_band_rad,
            )
            out_of_band = [
                side
                for side in ("left", "right")
                if not sides.get(side, {}).get("within_band", False)
            ]
            error = ""
            if out_of_band:
                error = "闭合验证出带: " + ", ".join(
                    f"{side} pos={sides[side]['stop_position']:+.4f}"
                    f" cur={sides[side]['stop_effort']:+.2f}A"
                    for side in out_of_band
                )
            result = self._operation_result(
                started, request_id=request_id, error=error)
        except Exception as exc:  # noqa: BLE001 - 校准失败如实回报，现场不动
            result = self._operation_result(
                started, request_id=request_id,
                error=f"{type(exc).__name__}: {exc}")
        finally:
            self._action_lock.release()
        for side in ("left", "right"):
            sample = sides.get(side)
            if isinstance(sample, dict):
                result[side] = {
                    "stop_position": float(sample.get("stop_position", 0.0)),
                    "stop_effort": float(sample.get("stop_effort", 0.0)),
                }
        self._logger.write(
            "gripper_zero_calibrate_complete",
            request_id=request_id,
            ok=result["ok"],
            error=result["error"],
            left=result.get("left"),
            right=result.get("right"),
        )
        return result

    def _begin_motion(self, token: str) -> None:
        del token
        with self._state_lock:
            if self._closed:
                raise MotionAborted("controller is closing")
            if self._stop_pending:
                raise MotionAborted("safe stop is pending")
        try:
            self.backend.begin_control("rpc-motion")
        except Exception as exc:
            try:
                self.backend.end_control("activation_failed")
            except Exception as cleanup_exc:
                self._logger.write(
                    "backend_activation_cleanup_failed",
                    error=f"{type(cleanup_exc).__name__}: {cleanup_exc}",
                )
            raise ControlError(
                f"failed to activate {self.backend.name} control: {exc}"
            ) from exc
        with self._state_lock:
            self._backend_control_active = True
            abort_reason = ""
            if self._closed:
                abort_reason = "controller is closing"
            elif self._stop_pending:
                abort_reason = "safe stop is pending"
            else:
                self._busy = True
        if abort_reason:
            self._end_motion()
            raise MotionAborted(abort_reason)

    def _end_motion(self, reason: str = "motion_complete", *,
                    keep_session: bool | None = None) -> None:
        with self._state_lock:
            self._busy = False
            active = self._backend_control_active
            self._backend_control_active = False
        if active:
            try:
                # keep_session=True：这次收尾后面马上还有下一位控制者（回放确认后
                # 转遥操/回模型），会话留给空闲宽限，别走「释放再重激活」——
                # 机器人侧模式切换实测已到 200–400ms，接管手感就卡在这里。
                if keep_session is None:
                    self.backend.end_control(reason)
                else:
                    self.backend.end_control(reason, keep_session=keep_session)
            except Exception as exc:
                self._logger.write(
                    "backend_deactivation_failed",
                    reason=reason,
                    error=f"{type(exc).__name__}: {exc}",
                )

    def _ensure_active(
        self,
        token: str,
        stop_sequence: int,
        is_active: Callable[[], bool],
        operation: str,
    ) -> None:
        del token
        if not is_active():
            raise MotionAborted(f"{operation} RPC was cancelled")
        with self._state_lock:
            if self._closed:
                raise MotionAborted("controller is closing")
            if self._stop_sequence != stop_sequence:
                raise MotionAborted(
                    self._last_stop_reason or f"{operation} was stopped"
                )

    def _normalize_actions(
        self,
        actions: Sequence[Sequence[float]],
        *,
        enforce_workspace: bool = True,
    ) -> list[list[float]]:
        if not actions:
            raise InvalidArgument("action chunk is empty")
        if len(actions) > self.config.max_chunk_steps:
            raise InvalidArgument(
                f"action chunk exceeds {self.config.max_chunk_steps} steps"
            )
        normalized = []
        for index, action in enumerate(actions):
            if len(action) != 14:
                raise InvalidArgument(
                    f"action step {index} has {len(action)} values; expected 14"
                )
            values = [float(value) for value in action]
            if not all(math.isfinite(value) for value in values):
                raise InvalidArgument(f"action step {index} contains non-finite values")
            for offset, arm_name in ((0, "left"), (7, "right")):
                position = (
                    values[offset : offset + 3]
                    if self.config.software_motion_limits_enabled
                    and enforce_workspace
                    else ()
                )
                for axis, (value, low, high) in enumerate(
                    zip(
                        position,
                        self.config.workspace_min,
                        self.config.workspace_max,
                    )
                ):
                    if not low <= value <= high:
                        raise InvalidArgument(
                            f"{arm_name} action {index} axis {axis}={value:.4f} "
                            f"outside [{low:.4f}, {high:.4f}]"
                        )
                values[offset + 6] = self._gripper(values[offset + 6])
            normalized.append(values)
        return normalized

    def _commands(
        self,
        actions: list[list[float]],
        initial: RobotStateData,
        interpolation: int,
        mode: str,
        *,
        validate_steps: bool = True,
    ) -> list[Command]:
        raw = [self._action_to_command(action) for action in actions]
        initial_command = Command(
            left_pose=tuple(initial.left.end_pose),
            right_pose=tuple(initial.right.end_pose),
            # State feedback can overshoot the SDK's accepted command range.
            # Never feed an out-of-range measurement back as an interpolation
            # anchor (for example 4.0045 when the command maximum is 4.0).
            left_gripper=self._gripper(initial.left.gripper),
            right_gripper=self._gripper(initial.right.gripper),
        )
        previous = initial_command
        for index, command in enumerate(raw):
            for arm_name, old_pose, new_pose in (
                ("left", previous.left_pose, command.left_pose),
                ("right", previous.right_pose, command.right_pose),
            ):
                translation = _distance(old_pose[:3], new_pose[:3])
                rotation = _quat_angle(old_pose[3:], new_pose[3:])
                if (
                    self.config.software_motion_limits_enabled
                    and validate_steps
                    and translation > self.config.max_position_step_m
                ):
                    raise InvalidArgument(
                        f"{arm_name} action {index} translation step "
                        f"{translation:.4f} m exceeds "
                        f"{self.config.max_position_step_m:.4f} m"
                    )
                if (
                    self.config.software_motion_limits_enabled
                    and validate_steps
                    and rotation > self.config.max_rotation_step_rad
                ):
                    raise InvalidArgument(
                        f"{arm_name} action {index} rotation step "
                        f"{rotation:.3f} rad exceeds "
                        f"{self.config.max_rotation_step_rad:.3f} rad"
                    )
            previous = command
        # interpolation=1 is the transparent VLA path: preserve the model's
        # poses exactly and let the vendor SDK receive them at model cadence.
        if interpolation == 1:
            return raw
        # The first transition starts at measured state, so a valid but nonzero
        # first model step cannot become a single Cartesian jump.
        anchors = [initial_command, *raw]
        if mode == "pchip":
            return self._pchip_commands(anchors, interpolation)
        result = [initial_command]
        for start, end in zip(anchors, anchors[1:]):
            for substep in range(1, interpolation + 1):
                blend = substep / interpolation
                if mode == "smootherstep":
                    blend = _smootherstep(blend)
                result.append(self._lerp_command(start, end, blend))
        return result

    def _pchip_commands(
        self, anchors: list[Command], interpolation: int
    ) -> list[Command]:
        try:
            import numpy as np
            from scipy.interpolate import PchipInterpolator
        except ImportError as exc:
            raise InvalidArgument(
                "pchip interpolation requires NumPy and SciPy on the server"
            ) from exc

        scalar_anchors = np.asarray(
            [
                [
                    *command.left_pose[:3],
                    command.left_gripper,
                    *command.right_pose[:3],
                    command.right_gripper,
                ]
                for command in anchors
            ],
            dtype=np.float64,
        )
        x = np.arange(len(anchors), dtype=np.float64)
        sample_x = np.linspace(
            0.0,
            float(len(anchors) - 1),
            (len(anchors) - 1) * interpolation + 1,
        )
        samples = PchipInterpolator(x, scalar_anchors, axis=0)(sample_x)
        commands = []
        last_segment = len(anchors) - 2
        for point, sample in zip(sample_x, samples):
            segment = min(int(math.floor(point)), last_segment)
            blend = float(point - segment)
            if point >= len(anchors) - 1:
                segment = last_segment
                blend = 1.0
            start, end = anchors[segment], anchors[segment + 1]
            commands.append(
                Command(
                    left_pose=tuple(float(value) for value in sample[:3])
                    + _quat_nlerp(
                        start.left_pose[3:], end.left_pose[3:], blend
                    ),
                    right_pose=tuple(float(value) for value in sample[4:7])
                    + _quat_nlerp(
                        start.right_pose[3:], end.right_pose[3:], blend
                    ),
                    left_gripper=self._gripper(float(sample[3])),
                    right_gripper=self._gripper(float(sample[7])),
                )
            )
        return commands

    def _action_to_command(self, action: Sequence[float]) -> Command:
        left_quat = _euler_xyz_to_quat(*action[3:6])
        right_quat = _euler_xyz_to_quat(*action[10:13])
        return Command(
            left_pose=tuple(action[:3]) + left_quat,
            right_pose=tuple(action[7:10]) + right_quat,
            left_gripper=self._gripper(action[6]),
            right_gripper=self._gripper(action[13]),
        )

    @staticmethod
    def _lerp_command(start: Command, end: Command, blend: float) -> Command:
        left_position = tuple(
            (1.0 - blend) * a + blend * b
            for a, b in zip(start.left_pose[:3], end.left_pose[:3])
        )
        right_position = tuple(
            (1.0 - blend) * a + blend * b
            for a, b in zip(start.right_pose[:3], end.right_pose[:3])
        )
        return Command(
            left_pose=left_position
            + _quat_nlerp(start.left_pose[3:], end.left_pose[3:], blend),
            right_pose=right_position
            + _quat_nlerp(start.right_pose[3:], end.right_pose[3:], blend),
            left_gripper=(
                (1.0 - blend) * start.left_gripper + blend * end.left_gripper
            ),
            right_gripper=(
                (1.0 - blend) * start.right_gripper + blend * end.right_gripper
            ),
        )

    # 就地保持的提前收工判据（2026-09-11）：连续这么多帧「位置到位 + 关节静止」
    # 就认为机械臂已经停稳，不再重复发同一个目标。
    HOLD_SETTLE_STABLE_FRAMES = 3
    HOLD_SETTLE_VELOCITY_RAD_S = 0.2

    def _hold_current_locked(self) -> tuple[tuple[float, ...], tuple[float, ...]] | None:
        """就地保持：按 measured pose 连发保持帧，停稳即止。

        原来死等满 hold_duration_s（默认 0.25s ÷ dt=6.25ms = 40 帧）——机械臂
        其实在第一帧就停住了，剩下 39 帧只是把同一个目标再发一遍，却把
        「停止/终止 → 归零」和终局事件整体推后 ~250ms（现场：点击→runner
        报停 379ms，其中 250ms 是这段空转 + 60ms 空闲确认）。
        现在每帧后读一次（走缓存、不额外打厂商）状态，连续 3 帧「末端误差在
        endpoint_hold_position_tolerance_m 内、关节速度 < 0.2 rad/s」即提前收工；
        读不到状态或机械臂还在动，照旧走满 hold_duration_s。发帧下限 5 帧，
        保证「保持」这件事真的发生过。
        """
        try:
            state = self.backend.get_state()
            hold_left = tuple(state.left.end_pose)
            hold_right = tuple(state.right.end_pose)
            dt = self.config.control_dt_default_s
            steps = max(1, int(self.config.hold_duration_s / dt))
            min_steps = min(steps, max(1, int(0.03 / dt)))
            tolerant = self.config.endpoint_hold_position_tolerance_m
            stable = 0
            for index in range(steps):
                # SafeStop holds the arms but deliberately does not refresh a
                # gripper target. Gripper position controllers latch their last
                # target; repeatedly publishing it can excite limit hunting.
                self.backend.send_arm_end_pose(
                    hold_left,
                    hold_right,
                )
                time.sleep(dt)
                if index + 1 < min_steps:
                    continue
                try:
                    measured = self.backend.get_state()
                    settled = (
                        _distance(measured.left.end_pose[:3],
                                  hold_left[:3]) <= tolerant
                        and _distance(measured.right.end_pose[:3],
                                      hold_right[:3]) <= tolerant
                        and max(
                            (abs(value) for value in
                             list(measured.left.joints_vel)
                             + list(measured.right.joints_vel)),
                            default=0.0,
                        ) <= self.HOLD_SETTLE_VELOCITY_RAD_S
                    )
                except Exception:  # noqa: BLE001 - 读不到就按未停稳处理
                    settled = False
                stable = stable + 1 if settled else 0
                if stable >= self.HOLD_SETTLE_STABLE_FRAMES:
                    self._logger.write(
                        "hold_settled_early",
                        frames=index + 1,
                        frames_total=steps,
                    )
                    break
            # RTC uses the exact captured target for its final publication
            # acknowledgement. Existing callers may ignore this return value.
            return hold_left, hold_right
        except Exception as exc:
            self._logger.write(
                "hold_failed", error=f"{type(exc).__name__}: {exc}"
            )

    def _execute_gripper_trajectory(
        self,
        *,
        lease_token: str,
        stop_sequence: int,
        is_active: Callable[[], bool],
        operation: str,
        left: float,
        right: float,
        timeout_s: float,
        request_id: str,
    ) -> RobotStateData:
        """Execute a VLA-style, endpoint-clamped PCHIP gripper trajectory.

        ``SetGrippers`` supplies only a measured start and one target, while a
        VLA chunk normally contains many knots. Repeating both endpoints gives
        PCHIP zero slope at the beginning and end, preserving the C1-continuous
        behavior of the known-good run_desktop path without commanding arms.
        State is sampled before and after the trajectory, never in its 200 Hz
        command loop.
        """

        self._ensure_active(
            lease_token, stop_sequence, is_active, operation
        )
        initial = self.backend.get_state()
        start_left = self._gripper(initial.left.gripper)
        start_right = self._gripper(initial.right.gripper)
        dt = self.config.gripper_control_dt_s
        command_count = max(2, int(round(timeout_s / dt)))
        try:
            import numpy as np
            from scipy.interpolate import PchipInterpolator
        except ImportError as exc:
            raise InvalidArgument(
                "VLA-style gripper interpolation requires NumPy and SciPy"
            ) from exc

        knots = np.asarray(
            [
                [start_left, start_right],
                [start_left, start_right],
                [left, right],
                [left, right],
            ],
            dtype=np.float64,
        )
        sample_x = np.linspace(1.0, 2.0, command_count + 1)[1:]
        trajectory = PchipInterpolator(
            np.arange(4, dtype=np.float64), knots, axis=0
        )(sample_x)
        self._logger.write(
            "gripper_trajectory_start",
            request_id=request_id,
            operation=operation,
            start_left_gripper=start_left,
            start_right_gripper=start_right,
            target_left_gripper=left,
            target_right_gripper=right,
            command_count=command_count,
            control_dt_s=dt,
            interpolation_mode="pchip_endpoint_clamped",
        )
        next_tick = time.monotonic()
        for index, sample in enumerate(trajectory):
            self._ensure_active(
                lease_token, stop_sequence, is_active, operation
            )
            left_command = self._gripper(float(sample[0]))
            right_command = self._gripper(float(sample[1]))
            self.backend.send_grippers(
                left_command, right_command, force=True
            )
            if (
                index % self.config.log_every_n_steps == 0
                or index == command_count - 1
            ):
                self._logger.write(
                    "gripper_command",
                    request_id=request_id,
                    command_index=index,
                    left_gripper=left_command,
                    right_gripper=right_command,
                    publish_count=index + 1,
                )
            next_tick += dt
            sleep_s = next_tick - time.monotonic()
            if sleep_s > 0:
                time.sleep(sleep_s)

        state = self.backend.get_state()
        left_error = abs(state.left.gripper - left)
        right_error = abs(state.right.gripper - right)
        if max(left_error, right_error) > self.config.gripper_reached_tolerance:
            raise MotionAborted(
                f"{operation} target not reached after {timeout_s:.3f}s PCHIP "
                f"trajectory: left_error={left_error:.4f}, "
                f"right_error={right_error:.4f}"
            )
        return state


    # ---- 动作块解析/插值、端点保持与结果封装（原 controller.py 2481-2767 段）

    def _motion_guard(
        self,
        command: Command,
        tracking_bad: int,
        velocity_bad: int,
    ) -> tuple[int, int]:
        state = self.backend.get_state()
        tracking = max(
            _distance(state.left.end_pose[:3], command.left_pose[:3]),
            _distance(state.right.end_pose[:3], command.right_pose[:3]),
        )
        velocities = state.left.joints_vel + state.right.joints_vel
        max_velocity = max((abs(value) for value in velocities), default=0.0)
        tracking_bad = (
            tracking_bad + 1
            if tracking > self.config.tracking_error_m
            else 0
        )
        velocity_bad = (
            velocity_bad + 1
            if max_velocity > self.config.max_joint_velocity_rad_s
            else 0
        )
        if tracking_bad >= self.config.tracking_bad_limit:
            raise MotionAborted(
                f"tracking guard tripped at {tracking:.4f} m"
            )
        if velocity_bad >= self.config.velocity_bad_limit:
            raise MotionAborted(
                "joint velocity guard tripped at "
                f"{max_velocity:.3f} rad/s"
            )
        return tracking_bad, velocity_bad

    def _resolve_pose_delivery(
        self,
        request_id: str,
        seq_by_step: dict[int, int],
        *,
        wait_s: float = 0.25,
    ) -> dict:
        """chunk 边界回读发布台账并回填轨迹（时间对齐原则 t_consume 修复）。

        ros_topic 下 send 只是入队：真实 publish 墙钟 / newest-wins 顶替 /
        接管丢弃 / 发布失败由 backend 的 pose_delivery_events 异步记录。此处
        汇总本 chunk 的事实，把已 publish 轨迹点的戳改写成真实 publish 时刻、
        未送达点打 delivered=False（annotate_delivery），并落一行台账日志。
        非 ros_topic（seq_by_step 为空）或老 backend（无 events API）时零等待
        返回空事实——语义退回「同步调用返回即送达」。"""
        empty = {
            "published_by_step": {}, "undelivered_steps": set(),
            "unresolved_steps": 0, "superseded": 0, "dropped_takeover": 0,
            "publish_failed": 0,
        }
        fetch = getattr(self.backend, "pose_delivery_events", None)
        annotate = getattr(self.trajectory, "annotate_delivery", None)
        if not seq_by_step or fetch is None or annotate is None:
            return empty
        seqs = set(seq_by_step.values())
        min_seq = min(seqs)
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while True:
            events = fetch(after_seq=min_seq - 1)
            resolved = {
                entry["seq"] for entry in events if entry["seq"] in seqs
            }
            if resolved == seqs or time.monotonic() >= deadline:
                break
            time.sleep(0.005)
        # seq → 最终事实（同一 seq 至多一条事件；最后一次防御性覆盖）。
        facts: dict[int, dict] = {}
        for entry in events:
            if entry["seq"] in seqs:
                facts[entry["seq"]] = entry
        step_by_seq = {seq: step for step, seq in seq_by_step.items()}
        published_by_step: dict[int, int] = {}
        undelivered_steps: set[int] = set()
        superseded = dropped_takeover = publish_failed = 0
        for seq, fact in sorted(facts.items()):
            step = step_by_seq[seq]
            kind = fact.get("event")
            if kind == "published":
                published_by_step[step] = int(fact.get("ts_unix_ms") or 0)
            else:
                undelivered_steps.add(step)
                if kind == "superseded":
                    superseded += 1
                elif kind == "dropped_takeover":
                    dropped_takeover += 1
                elif kind == "publish_failed":
                    publish_failed += 1
        unresolved = sum(
            1 for seq in seqs if seq not in facts
        )
        annotate(
            source_chunk=request_id,
            published_by_step=published_by_step,
            undelivered_steps=undelivered_steps,
        )
        # 发布节奏（2026-09-11 卡顿归因）：本 chunk 的发布间隔分位、入队→发布
        # 中继、构帧/DDS 分段耗时与发布线程的「等 CPU」时间。它是「机械臂走走
        # 停停」的直接真值——投递台账只说「有没有送到」，节奏台账说「送得匀不
        # 匀」。老 backend 无此读口时只记投递台账（形状零变化）。
        timing_fn = getattr(self.backend, "pose_publish_timing", None)
        timing: dict = {}
        if callable(timing_fn):
            try:
                timing = timing_fn() or {}
            except Exception:
                timing = {}
        self._logger.write(
            "pose_delivery",
            request_id=request_id,
            tracked=len(seqs),
            published=len(published_by_step),
            superseded=superseded,
            dropped_takeover=dropped_takeover,
            publish_failed=publish_failed,
            unresolved=unresolved,
            **timing,
        )
        return {
            "published_by_step": published_by_step,
            "undelivered_steps": undelivered_steps,
            "unresolved_steps": unresolved,
            "superseded": superseded,
            "dropped_takeover": dropped_takeover,
            "publish_failed": publish_failed,
        }

    def _hold_endpoint_until_reached(
        self,
        *,
        command: Command,
        control_dt_s: float,
        lease_token: str,
        stop_sequence: int,
        is_active: Callable[[], bool],
        request_id: str,
        stream_ended_at: float | None = None,
    ) -> dict:
        """Keep publishing the final arm pose until fresh feedback converges.

        Cartesian input filtering is updated by pose callbacks, not by the
        controller update loop. Repeating the endpoint therefore flushes the
        filter to the requested target. Grippers are intentionally excluded.
        """
        timeout_s = self.config.endpoint_hold_timeout_s
        hold_started = time.perf_counter()
        deadline = hold_started + timeout_s
        next_command_at = hold_started
        stable_samples = 0
        hold_steps = 0
        # F3.3: hold re-sends are physical commands reaching the backend —
        # the execution window must not end at the last interpolation step.
        last_hold_unix_ms = 0
        last_timestamp = None
        last_position_error = math.inf
        last_rotation_error = math.inf
        last_state_error = ""
        # A small, steady IK residual can stay just outside the configured
        # 10 mm / 0.05 rad acceptance band for the full three-second timeout.
        # Near-target plateau detection preserves the timeout for distant or
        # changing feedback while handing the next closed-loop chunk a fresh
        # observation promptly.
        plateau_samples: list[tuple[float, float, float]] = []
        plateau_min_s = 0.5
        plateau_window_s = 0.3
        self._logger.write(
            "endpoint_hold_start",
            request_id=request_id,
            timeout_s=timeout_s,
            position_tolerance_m=self.config.endpoint_hold_position_tolerance_m,
            rotation_tolerance_rad=self.config.endpoint_hold_rotation_tolerance_rad,
            stable_samples=self.config.endpoint_hold_stable_samples,
            stream_to_hold_ms=(hold_started - stream_ended_at) * 1000.0
            if stream_ended_at is not None else None,
        )
        while True:
            next_command_at += control_dt_s
            delay_s = next_command_at - time.perf_counter()
            if delay_s > 0:
                time.sleep(delay_s)
            else:
                next_command_at = time.perf_counter()
            self._ensure_active(
                lease_token, stop_sequence, is_active, "endpoint hold"
            )
            self.backend.send_arm_end_pose(command.left_pose, command.right_pose)
            hold_steps += 1
            last_hold_unix_ms = int(time.time() * 1000)
            try:
                state = self.backend.get_state()
                last_state_error = ""
                last_position_error = max(
                    _distance(state.left.end_pose[:3], command.left_pose[:3]),
                    _distance(state.right.end_pose[:3], command.right_pose[:3]),
                )
                last_rotation_error = max(
                    _quat_angle(state.left.end_pose[3:7], command.left_pose[3:7]),
                    _quat_angle(state.right.end_pose[3:7], command.right_pose[3:7]),
                )
                timestamp = state.timestamp_unix_ms
                if timestamp != last_timestamp:
                    last_timestamp = timestamp
                    if (
                        last_position_error
                        <= self.config.endpoint_hold_position_tolerance_m
                        and last_rotation_error
                        <= self.config.endpoint_hold_rotation_tolerance_rad
                    ):
                        stable_samples += 1
                    else:
                        stable_samples = 0
                    if (
                        math.isfinite(last_position_error)
                        and math.isfinite(last_rotation_error)
                        and last_position_error <= (
                            self.config.endpoint_hold_position_tolerance_m + 0.003
                        )
                        and last_rotation_error <= (
                            self.config.endpoint_hold_rotation_tolerance_rad + 0.01
                        )
                    ):
                        elapsed_s = time.perf_counter() - hold_started
                        plateau_samples.append((
                            elapsed_s, last_position_error, last_rotation_error
                        ))
                        plateau_samples = [
                            sample for sample in plateau_samples
                            if sample[0] >= elapsed_s - plateau_window_s
                        ]
                    else:
                        plateau_samples.clear()
                if stable_samples >= self.config.endpoint_hold_stable_samples:
                    elapsed_ms = (time.perf_counter() - hold_started) * 1000.0
                    result = {
                        "endpoint_hold_steps": hold_steps,
                        "endpoint_hold_elapsed_ms": elapsed_ms,
                        "endpoint_hold_reached": True,
                        "endpoint_position_error_m": last_position_error,
                        "endpoint_rotation_error_rad": last_rotation_error,
                        "last_hold_unix_ms": last_hold_unix_ms,
                    }
                    self._logger.write(
                        "endpoint_hold_end",
                        request_id=request_id,
                        ok=True,
                        **result,
                    )
                    return result
                elapsed_s = time.perf_counter() - hold_started
                if (
                    elapsed_s >= plateau_min_s
                    and len(plateau_samples) >= self.config.endpoint_hold_stable_samples
                    and elapsed_s - plateau_samples[0][0] >= plateau_window_s * 0.8
                    and elapsed_s - plateau_samples[-1][0] <= 0.1
                    and max(sample[1] for sample in plateau_samples)
                    - min(sample[1] for sample in plateau_samples) <= 0.0005
                    and max(sample[2] for sample in plateau_samples)
                    - min(sample[2] for sample in plateau_samples) <= 0.003
                ):
                    detail = (
                        f"near-target plateau: position_error={last_position_error:.4f} m, "
                        f"rotation_error={last_rotation_error:.4f} rad"
                    )
                    result = {
                        "endpoint_hold_steps": hold_steps,
                        "endpoint_hold_elapsed_ms": elapsed_s * 1000.0,
                        "endpoint_hold_reached": False,
                        "endpoint_position_error_m": last_position_error,
                        "endpoint_rotation_error_rad": last_rotation_error,
                        "endpoint_hold_warning": detail,
                        "endpoint_hold_reason": "near_target_plateau",
                        "last_hold_unix_ms": last_hold_unix_ms,
                    }
                    self._logger.write(
                        "endpoint_hold_end", request_id=request_id, ok=False, **result
                    )
                    return result
            except Exception as exc:
                last_state_error = f"{type(exc).__name__}: {exc}"
                stable_samples = 0
                plateau_samples.clear()
            if time.perf_counter() >= deadline:
                detail = (
                    f"state_error={last_state_error}"
                    if last_state_error
                    else (
                        f"position_error={last_position_error:.4f} m, "
                        f"rotation_error={last_rotation_error:.4f} rad"
                    )
                )
                # Endpoint hold is a convergence aid for the Cartesian input
                # filter, not a motion-safety boundary.  A small steady-state
                # IK residual must not tear down an otherwise healthy VLA
                # session and make the closed-loop policy retry the same chunk.
                # Keep the diagnostic in the result/log and let the next cycle
                # replan from fresh measured state.  Real transport, vendor and
                # motion-guard failures still abort through their own paths.
                result = {
                    "endpoint_hold_steps": hold_steps,
                    "endpoint_hold_elapsed_ms": (
                        time.perf_counter() - hold_started
                    ) * 1000.0,
                    "endpoint_hold_reached": False,
                    "endpoint_position_error_m": last_position_error,
                    "endpoint_rotation_error_rad": last_rotation_error,
                    "endpoint_hold_warning": detail,
                    "endpoint_hold_reason": "timeout",
                    "last_hold_unix_ms": last_hold_unix_ms,
                }
                self._logger.write(
                    "endpoint_hold_end", request_id=request_id,
                    ok=False, error=detail, **result,
                )
                return result

    def _action_result(
        self,
        *,
        started: float,
        request_id: str,
        requested_steps: int,
        interpolated_steps: int,
        executed_steps: int,
        error: str = "",
        first_command_unix_ms: int = 0,
        last_command_unix_ms: int = 0,
    ) -> dict:
        # F3.3 契约字段必须**每个回执都带**：以前只有成功路径在最后手工塞
        # result["first/last_command_unix_ms"]，异常/提前返回的路径缺键，上层
        # 用 `or 0` / 相减就得到负数甚至负时间戳（现场 run-a0c1857660d4 里
        # robot_rpc 记到 -1793004769.033）。这里统一兜底为 0（= 未知）。
        result = {
            "ok": not error,
            "request_id": request_id,
            "requested_steps": requested_steps,
            "interpolated_steps": interpolated_steps,
            "executed_steps": executed_steps,
            "elapsed_ms": (time.perf_counter() - started) * 1000,
            "deduplicated": False,
            "stop_reason": self._last_stop_reason if error else "",
            "error": error,
            "first_command_unix_ms": int(first_command_unix_ms or 0),
            "last_command_unix_ms": int(last_command_unix_ms or 0),
            "final_state": self.get_state(),
        }
        return result

    def _operation_result(
        self,
        started: float,
        *,
        request_id: str = "",
        error: str = "",
    ) -> dict:
        return {
            "ok": not error,
            "request_id": request_id,
            "elapsed_ms": (time.perf_counter() - started) * 1000,
            "deduplicated": False,
            "error": error,
            "final_state": self.get_state(),
        }
