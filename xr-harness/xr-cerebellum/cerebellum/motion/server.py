#!/usr/bin/env python3
"""Agent-control gRPC server with safety, recording, and disk replay."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable
from concurrent import futures

import grpc

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import motion_pb2 as pb  # noqa: E402
import motion_pb2_grpc as pbg  # noqa: E402
# 执行适配器注册表（M3 第一片）：机器档案的 actuator.adapter 是权威默认值，
# 环境变量/命令行是显式覆盖；未实现的适配器**明确报错**——不再出现
# 「档案里写了 adapter、起服务时却被环境变量顶掉且没人知道」。
from backend.adapters import (  # noqa: E402
    adapter_names,
    build_backend,
    build_record_backend,
    list_adapters,
    resolve_adapter_name,
)
from controller import (  # noqa: E402
    ActionController,
    ControllerBusy,
    ControlError,
    InvalidArgument,
    LeaseBusy,
    LeaseError,
    MotionAborted,
    StateSnapshot,
    load_config,
)
# 高频链路指标（2026-09-14 系统监视 v1.5）：grpc 拦截器全方法打点（RPC
# 频率/延迟）+ 周期差分聚合位姿发布/状态读入/相机集线量表，落到共享卷的
# motion-stats.json 供平台 sysmon 井入样本。零协议变更、零新端口。
from metrics import REGISTRY, make_interceptor, start_dump_thread  # noqa: E402
from recording import RecordManager  # noqa: E402
from legacy_rpc import add_legacy_service_to_server  # noqa: E402


DEFAULT_PORT = int(os.environ.get("CEREBELLUM_MOTION_PORT", "50054"))
# 适配器的**名字**不再在这里定默认值（解析在 backend/adapters.resolve_adapter_name()，
# 优先级：命令行 > 环境 > 机器档案 > 明确报错）；`DEFAULT_BACKEND` 仅作历史常量保留。
# 适配器的**配置**（SDK 地址、状态/相机来源、各项超时、录制后端选择）也已搬到
# `backend/adapters/vendor_sdk.py`（M3 第三片）——本文件不再持有任何 CEREBELLUM_* 调参。
DEFAULT_BACKEND = os.environ.get("CEREBELLUM_MOTION_BACKEND", "vendor_sdk")


def _arm_state_pb(arm) -> pb.ArmState:
    return pb.ArmState(
        end_pose=arm.end_pose,
        gripper=arm.gripper,
        joints_pos=arm.joints_pos,
        joints_vel=arm.joints_vel,
        # 旧客户端按编号解码，加字段后向兼容；无电流数据时为空数组。
        joints_cur=list(getattr(arm, "joints_cur", None) or []),
        gripper_effort=float(getattr(arm, "gripper_effort", 0.0) or 0.0),
        wrench_local=arm.wrench_local,
    )


def _state_pb(snapshot: StateSnapshot) -> pb.RobotState:
    return pb.RobotState(
        timestamp_unix_ms=snapshot.robot.timestamp_unix_ms,
        backend=snapshot.robot.backend,
        busy=snapshot.busy,
        lease_client_id=snapshot.lease_client_id,
        lease_expires_in_ms=snapshot.lease_expires_in_ms,
        left=_arm_state_pb(snapshot.robot.left),
        right=_arm_state_pb(snapshot.robot.right),
        last_stop_reason=snapshot.last_stop_reason,
        timestamp_source=getattr(snapshot.robot, "timestamp_source", "read"),
    )


def _encoded_image_pb(image) -> pb.EncodedImage:
    return pb.EncodedImage(
        data=image.data,
        format=image.format,
        frame_id=image.frame_id,
        timestamp_unix_ms=image.timestamp_unix_ms,
        timestamp_source=getattr(image, "timestamp_source", "header"),
        source_sequence=int(getattr(image, "sequence", 0) or 0),
    )


def _observation_pb(observation) -> pb.RobotObservation:
    images = (observation.camera_front, observation.camera_left,
              observation.camera_right)
    sequences = [int(getattr(image, "sequence", 0) or 0) for image in images]
    batch_id = "obs-{}-{}-{}".format(*sequences)
    return pb.RobotObservation(
        timestamp_unix_ms=observation.timestamp_unix_ms,
        camera_front=_encoded_image_pb(observation.camera_front),
        camera_left=_encoded_image_pb(observation.camera_left),
        camera_right=_encoded_image_pb(observation.camera_right),
        # rgb_only requests skip the vendor depth read entirely (backend depth=None).
        depth=_encoded_image_pb(observation.depth) if observation.depth is not None else None,
        batch_id=batch_id,
        capture_timestamp_unix_ms=int(observation.timestamp_unix_ms),
    )


def _replay_status_pb(status: dict) -> pb.ReplayStatus:
    return pb.ReplayStatus(
        running=status["running"],
        window_s=status["window_s"],
        sample_hz=status["sample_hz"],
        sample_count=status["sample_count"],
        buffered_s=status["buffered_s"],
        earliest_timestamp_unix_ms=status[
            "earliest_timestamp_unix_ms"
        ],
        latest_timestamp_unix_ms=status["latest_timestamp_unix_ms"],
        disk_bytes=status["disk_bytes"],
        max_disk_bytes=status["max_disk_bytes"],
        started_at_unix_ms=status["started_at_unix_ms"],
        last_capture_unix_ms=status["last_capture_unix_ms"],
        attempt_count=status["attempt_count"],
        capture_count=status["capture_count"],
        error_count=status["error_count"],
        last_error=status["last_error"],
        storage_path=status["storage_path"],
        already_running=status.get("already_running", False),
        cleared=status.get("cleared", False),
        owner=status.get("owner", ""),
        denied=bool(status.get("denied", False)),
    )


def _replay_control_pb(status: dict) -> pb.ReplayControlStatus:
    return pb.ReplayControlStatus(
        ok=bool(status.get("ok", True)),
        active=bool(status.get("active", False)),
        cursor_index=float(status.get("cursor_index", 0.0)),
        cursor_total=int(status.get("cursor_total", 0)),
        cursor_fraction=float(status.get("cursor_fraction", 0.0)),
        axis=float(status.get("axis", 0.0)),
        direction=str(status.get("direction") or ""),
        speed=float(status.get("speed", 0.0)),
        at_earliest=bool(status.get("at_earliest", False)),
        at_latest=bool(status.get("at_latest", False)),
        trajectory_point_count=int(status.get("trajectory_point_count", 0)),
        trajectory_generation=int(status.get("trajectory_generation", 0)),
        error=str(status.get("error") or ""),
    )


def _replay_sample_pb(sample: dict) -> pb.ReplaySample:
    def image(name: str) -> pb.EncodedImage:
        value = sample["images"][name]
        return pb.EncodedImage(
            data=value["data"],
            format=value["format"],
            frame_id=value["frame_id"],
            timestamp_unix_ms=value["timestamp_unix_ms"],
            timestamp_source=value.get("timestamp_source", ""),
        )

    state = sample["state"]
    state_pb = pb.RobotState(
        timestamp_unix_ms=state["timestamp_unix_ms"],
        backend=state["backend"],
        left=pb.ArmState(**state["left"]),
        right=pb.ArmState(**state["right"]),
        timestamp_source=state.get("timestamp_source", ""),
    )
    return pb.ReplaySample(
        timestamp_unix_ms=sample["timestamp_unix_ms"],
        requested_timestamp_unix_ms=sample.get(
            "requested_timestamp_unix_ms", 0
        ),
        requested_delta_ms=sample.get("requested_delta_ms", 0),
        camera_front=image("camera_front"),
        camera_left=image("camera_left"),
        camera_right=image("camera_right"),
        state=state_pb,
    )


def _camera_action_pb(result: dict) -> pb.CameraPointToActionResponse:
    return pb.CameraPointToActionResponse(
        ok=result["ok"],
        error=result["error"],
        camera_frame=result["camera_frame"],
        arm=result["arm"],
        point_neutral_xyz=result["point_neutral_xyz"],
        target_tcp_pose=result["target_tcp_pose"],
        target_flange_pose=result["target_flange_pose"],
        action_14d=result["action_14d"],
        transform_neutral_from_camera=result[
            "transform_neutral_from_camera"
        ],
        calibration_date=result["calibration_date"],
        robot_sn=result["robot_sn"],
        state_timestamp_unix_ms=result["state_timestamp_unix_ms"],
        orientation_mode=result["orientation_mode"],
        tcp_offset=result["tcp_offset"],
    )


def _operation_pb(result: dict) -> pb.OperationResponse:
    response = pb.OperationResponse(
        ok=result["ok"],
        request_id=result["request_id"],
        elapsed_ms=result["elapsed_ms"],
        deduplicated=result["deduplicated"],
        error=result["error"],
    )
    response.final_state.CopyFrom(_state_pb(result["final_state"]))
    return response


def _action_pb(result: dict) -> pb.ExecuteActionChunkResponse:
    response = pb.ExecuteActionChunkResponse(
        ok=result["ok"],
        request_id=result["request_id"],
        requested_steps=result["requested_steps"],
        interpolated_steps=result["interpolated_steps"],
        executed_steps=result["executed_steps"],
        elapsed_ms=result["elapsed_ms"],
        deduplicated=result["deduplicated"],
        stop_reason=result["stop_reason"],
        error=result["error"],
        # F3.3: ground-truth execution window (0 = unknown / older caller).
        first_command_unix_ms=int(result.get("first_command_unix_ms") or 0),
        last_command_unix_ms=int(result.get("last_command_unix_ms") or 0),
        # 时间对齐原则：送达真值。0（字段缺省）留给旧服务「未测量」语义；
        # 本服务恒给出（ros_topic 实测 / 同步传输 = executed）。
        delivered_steps=int(result.get("delivered_steps") or 0),
        superseded_steps=int(result.get("superseded_steps") or 0),
    )
    response.final_state.CopyFrom(_state_pb(result["final_state"]))
    return response


def _record_status_pb(status: dict) -> pb.RecordStatus:
    return pb.RecordStatus(
        status=status["status"],
        status_name=status["status_name"],
        upload_status=status["upload_status"],
        upload_percent=status["upload_percent"],
        bag_num=status["bag_num"],
        recording_duration_sec=status["recording_duration_sec"],
        session_owned=status["session_owned"],
        bag_name=status["bag_name"],
        topic_name=status["topic_name"],
        instruction=status["instruction"],
        correlation_id=status["correlation_id"],
        started_at_unix_ms=status["started_at_unix_ms"],
        unexpected_stop=status["unexpected_stop"],
        record_backend=status.get("record_backend", ""),
        bag_process_mode=status.get("bag_process_mode", 1),
        error=status["error"],
    )


def _record_operation_pb(result: dict) -> pb.RecordOperationResponse:
    response = pb.RecordOperationResponse(
        ok=result["ok"],
        request_id=result["request_id"],
        recording_token=result["recording_token"],
        bag_name=result["bag_name"],
        deduplicated=result["deduplicated"],
        already_stopped=result["already_stopped"],
        compression_observed=result["compression_observed"],
        record_failed_topics=result["record_failed_topics"],
        recorder_error=result["recorder_error"],
        elapsed_ms=result["elapsed_ms"],
        error=result["error"],
    )
    response.status.CopyFrom(_record_status_pb(result["status"]))
    return response


class CerebellumMotionServicer(pbg.CerebellumMotionServicer):
    def __init__(
        self,
        controller: ActionController,
        recorder: RecordManager,
    ):
        self.controller = controller
        self.recorder = recorder
        # Set by serve() to the graceful-stop routine; Shutdown uses it so the
        # exec'd front process exits and the container settles as stopped.
        self._stop_server: Callable[[], None] | None = None
        # A synchronous streaming RPC occupies one worker for its lifetime.
        # Keep enough workers free so SafeStop can never be starved by streams.
        self._stream_slots = threading.BoundedSemaphore(2)
        self._obs_stream_slots = threading.BoundedSemaphore(2)
        self._replay_stream_slots = threading.BoundedSemaphore(2)

    @staticmethod
    def _abort(context, exc: Exception):
        if isinstance(exc, InvalidArgument):
            status = grpc.StatusCode.INVALID_ARGUMENT
        elif isinstance(exc, LeaseBusy):
            status = grpc.StatusCode.RESOURCE_EXHAUSTED
        elif isinstance(exc, LeaseError):
            status = grpc.StatusCode.FAILED_PRECONDITION
        elif isinstance(exc, ControllerBusy):
            status = grpc.StatusCode.RESOURCE_EXHAUSTED
        elif isinstance(exc, TimeoutError):
            status = grpc.StatusCode.DEADLINE_EXCEEDED
        elif isinstance(exc, ControlError):
            status = grpc.StatusCode.ABORTED
        else:
            traceback.print_exc()
            status = grpc.StatusCode.INTERNAL
        context.abort(status, str(exc))

    def Health(self, request, context):
        try:
            state = self.controller.get_state()
            lease = self.controller.lease_snapshot()
            record = self.recorder.get_status()
            replay = self.controller.replay_status()
            return pb.HealthResponse(
                healthy=True,
                version=self.controller.version,
                backend=self.controller.backend.name,
                robot_ready=True,
                busy=state.busy,
                lease_held=lease["held"],
                lease_client_id=lease["client_id"],
                record_ready=not bool(record["error"]),
                record_status=record["status"],
                record_status_name=record["status_name"],
                replay_running=replay["running"],
                replay_sample_count=replay["sample_count"],
                replay_earliest_timestamp_unix_ms=replay[
                    "earliest_timestamp_unix_ms"
                ],
                replay_latest_timestamp_unix_ms=replay[
                    "latest_timestamp_unix_ms"
                ],
            )
        except Exception as exc:
            return pb.HealthResponse(
                healthy=False,
                version=self.controller.version,
                backend=self.controller.backend.name,
                robot_ready=False,
                error=f"{type(exc).__name__}: {exc}",
            )

    def AcquireLease(self, request, context):
        try:
            result = self.controller.acquire_lease(
                request.client_id, request.ttl_ms
            )
            return pb.LeaseResponse(**result)
        except Exception as exc:
            self._abort(context, exc)

    def RenewLease(self, request, context):
        try:
            result = self.controller.renew_lease(
                request.lease_token, request.ttl_ms
            )
            return pb.LeaseResponse(**result)
        except Exception as exc:
            self._abort(context, exc)

    def ReleaseLease(self, request, context):
        try:
            return _operation_pb(
                self.controller.release_lease(
                    request.lease_token, request.reason
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def GetState(self, request, context):
        try:
            return _state_pb(self.controller.get_state())
        except Exception as exc:
            self._abort(context, exc)

    def GetObs(self, request, context):
        try:
            return _observation_pb(self.controller.get_obs(rgb_only=request.rgb_only))
        except Exception as exc:
            self._abort(context, exc)

    def StreamObs(self, request, context):
        rate_hz = request.rate_hz or 30.0
        if not 0.5 <= rate_hz <= 60.0:
            self._abort(context, InvalidArgument("rate_hz must be in [0.5, 60]"))
        if not self._obs_stream_slots.acquire(blocking=False):
            context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                          "at most two observation streams are allowed")
        period = 1.0 / rate_hz
        try:
            while context.is_active():
                started = time.monotonic()
                try:
                    yield _observation_pb(
                        self.controller.get_obs(rgb_only=bool(request.rgb_only)))
                except Exception as exc:
                    self._abort(context, exc)
                remaining = period - (time.monotonic() - started)
                if remaining > 0:
                    time.sleep(remaining)
        finally:
            self._obs_stream_slots.release()

    def StreamInput(self, request, context):
        # Input ownership is adapter-specific.  Returning an explicit gRPC
        # status lets discovery distinguish “no master input” from a dead
        # motion service instead of hanging a caller on an empty stream.
        context.abort(grpc.StatusCode.UNIMPLEMENTED,
                      "master input stream is not provided by this adapter")

    def CameraPointToAction(self, request, context):
        try:
            result = self.controller.camera_point_to_action(
                camera_frame=request.camera_frame,
                point_xyz=request.point_xyz,
                arm=request.arm,
                orientation_mode=request.orientation_mode,
                orientation_rpy=request.orientation_rpy,
                approach_offset_xyz=request.approach_offset_xyz,
                override_gripper=request.override_gripper,
                gripper_command=request.gripper_command,
            )
            return _camera_action_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    def StreamState(self, request, context):
        rate_hz = request.rate_hz or 5.0
        if not 0.5 <= rate_hz <= 20.0:
            self._abort(
                context, InvalidArgument("rate_hz must be in [0.5, 20]")
            )
        if not self._stream_slots.acquire(blocking=False):
            context.abort(
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                "at most two state streams are allowed",
            )
        period = 1.0 / rate_hz
        try:
            while context.is_active():
                started = time.monotonic()
                try:
                    yield _state_pb(self.controller.get_state())
                except Exception as exc:
                    self._abort(context, exc)
                remaining = period - (time.monotonic() - started)
                if remaining > 0:
                    time.sleep(remaining)
        finally:
            self._stream_slots.release()

    def GetReplayStatus(self, request, context):
        try:
            return _replay_status_pb(self.controller.replay_status())
        except Exception as exc:
            self._abort(context, exc)

    def StartReplay(self, request, context):
        try:
            return _replay_status_pb(
                self.controller.replay_start(
                    window_s=request.window_s,
                    sample_hz=request.sample_hz,
                    clear_buffer=request.clear_buffer,
                    owner=request.owner,
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def StopReplay(self, request, context):
        try:
            return _replay_status_pb(
                self.controller.replay_stop(
                    clear_buffer=request.clear_buffer,
                    owner=request.owner,
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def GetReplayFrame(self, request, context):
        try:
            return _replay_sample_pb(
                self.controller.replay_get_frame(
                    timestamp_unix_ms=request.timestamp_unix_ms,
                    offset_ms=request.offset_ms,
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def PreviewReplay(self, request, context):
        # 当前 platform 侧已无调用方（2026-08 死链清理，旧回放 nudge worker
        # 已移除），保留 RPC 以维持 proto 兼容。
        try:
            return _replay_sample_pb(
                self.controller.replay_preview(
                    lease_token=request.lease_token,
                    request_id=request.request_id,
                    timestamp_unix_ms=request.timestamp_unix_ms,
                    offset_ms=request.offset_ms,
                    duration_s=request.duration_s,
                    is_active=context.is_active,
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def SetReplayFollow(self, request, context):
        try:
            result = self.controller.replay_follow(
                request_id=request.request_id,
                enabled=bool(request.enabled),
            )
            return _operation_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    def StartReplayControl(self, request, context):
        try:
            return _replay_control_pb(
                self.controller.replay_control_start(
                    request_id=request.request_id,
                    start_index=request.start_index,
                    max_speed_ratio=(request.max_speed_ratio
                                     if request.max_speed_ratio else None),
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def UpdateReplayControl(self, request, context):
        try:
            return _replay_control_pb(
                self.controller.replay_control_update(
                    request_id=request.request_id,
                    axis=request.axis,
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def StopReplayControl(self, request, context):
        try:
            return _replay_control_pb(
                self.controller.replay_control_stop(
                    request_id=request.request_id,
                    reason=request.reason,
                )
            )
        except Exception as exc:
            self._abort(context, exc)

    def StreamReplay(self, request, context):
        if not self._replay_stream_slots.acquire(blocking=False):
            context.abort(
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                "at most two replay streams are allowed",
            )
        try:
            for sample in self.controller.replay_stream(
                start_timestamp_unix_ms=request.start_timestamp_unix_ms,
                start_offset_ms=request.start_offset_ms,
                duration_ms=request.duration_ms,
                max_samples=request.max_samples,
            ):
                if not context.is_active():
                    return
                yield _replay_sample_pb(sample)
        except Exception as exc:
            self._abort(context, exc)
        finally:
            self._replay_stream_slots.release()

    def ExecuteActionChunk(self, request, context):
        return self._execute_action_chunk(
            request,
            context,
            desktop_compat=False,
        )

    def SubmitRtcChunk(self, request, context):
        try:
            result = self.controller.submit_rtc_chunk(
                session_id=request.session_id, request_id=request.request_id,
                instruction=request.instruction, actions=[step.values for step in request.steps],
                control_dt_s=request.control_dt_s, interpolation=request.interpolation,
                interpolation_mode=request.interpolation_mode, first_chunk=request.first_chunk,
                source_request_id=request.source_request_id,
                origin_published_steps=request.origin_published_steps,
                prefix_steps=request.prefix_steps, anchor=list(request.anchor),
            )
            return pb.RtcStreamState(**result)
        except Exception as exc:
            self._abort(context, exc)

    def GetRtcState(self, request, context):
        try:
            return pb.RtcStreamState(**self.controller.get_rtc_state(
                request.session_id, request.observation_timestamp_unix_ms))
        except Exception as exc:
            self._abort(context, exc)

    def FinishRtcStream(self, request, context):
        try:
            return pb.RtcStreamState(**self.controller.finish_rtc_stream(
                request.session_id, request.request_id, request.drain, request.reason))
        except Exception as exc:
            self._abort(context, exc)

    def ExecuteLegacyActionChunk(
        self,
        request,
        context,
        *,
        desktop_compat: bool,
    ):
        """Legacy entry point preserving the lease-free desktop profile."""

        return self._execute_action_chunk(
            request,
            context,
            desktop_compat=desktop_compat,
        )

    def _execute_action_chunk(
        self,
        request,
        context,
        *,
        desktop_compat: bool,
    ):
        try:
            result = self.controller.execute_action_chunk(
                lease_token=request.lease_token,
                request_id=request.request_id,
                instruction=request.instruction,
                actions=[step.values for step in request.steps],
                control_dt_s=request.control_dt_s,
                interpolation=request.interpolation,
                interpolation_mode=request.interpolation_mode,
                desktop_compat=desktop_compat,
                is_active=context.is_active,
            )
            return _action_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    def SetGrippers(self, request, context):
        try:
            result = self.controller.set_grippers(
                lease_token=request.lease_token,
                request_id=request.request_id,
                left=request.left,
                right=request.right,
                duration_s=request.duration_s,
                is_active=context.is_active,
            )
            return _operation_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    def SafeStop(self, request, context):
        try:
            return _operation_pb(self.controller.safe_stop(request.reason))
        except Exception as exc:
            self._abort(context, exc)

    def Shutdown(self, request, context):
        """Graceful service shutdown (关闭服务): SafeStop, then stop this gRPC
        server so the container's exec'd front process exits (the platform's
        restart policy keeps a clean exit down)."""
        try:
            result = _operation_pb(self.controller.safe_stop(request.reason))
        except Exception as exc:
            self._abort(context, exc)
            return
        threading.Thread(
            target=self._deferred_shutdown, name="motion-shutdown", daemon=True
        ).start()
        return result

    def _deferred_shutdown(self):
        time.sleep(0.3)  # let the gRPC reply flush before tearing the server down
        if self._stop_server is not None:
            self._stop_server()
        os._exit(0)

    # ── 手眼自动标定（F9）：start 受理/拒单都 200 语义在 response，忙碌与
    # 参数错才走 gRPC 错误码（与平台对指调宽拒信相容）。 ──────────────────────
    def StartHandEyeCalibration(self, request, context):
        try:
            result = self.controller.hand_eye_start(
                request_id=request.request_id,
                arm=request.arm,
                marker_color=request.marker_color,
                fx=request.fx, fy=request.fy, cx=request.cx, cy=request.cy,
                speed_hint_mps=request.speed_hint_mps,
            )
        except InvalidArgument as exc:
            return pb.HandEyeCalibrationStartResponse(
                accepted=False, error=str(exc), reason="invalid")
        except (ControllerBusy, MotionAborted) as exc:
            return pb.HandEyeCalibrationStartResponse(
                accepted=False, error=str(exc), reason="busy")
        except Exception as exc:
            self._abort(context, exc)
        return pb.HandEyeCalibrationStartResponse(
            accepted=True,
            message=(
                f"accepted: {result['waypoints']} waypoints on the "
                f"{result['arm']} arm ({result['color']} marker), "
                f"~{result['applied_speed_mps']:.3f} m/s slow grid"),
        )

    def HandEyeCalibrationStatus(self, request, context):
        try:
            snap = self.controller.hand_eye_status()
        except Exception as exc:
            self._abort(context, exc)
        result = snap.get("result") or {}
        return pb.HandEyeCalibrationStatusResponse(
            busy=bool(snap.get("busy")),
            arm=snap.get("arm", ""),
            marker_color=snap.get("color", ""),
            applied_speed_mps=float(snap.get("speed_mps") or 0.0),
            done=int(snap.get("done", 0)),
            sampled=int(snap.get("sampled", 0)),
            points=[pb.HandEyeCalibrationPoint(
                index=int(p["index"]),
                target=[float(v) for v in p["target"]],
                phase=p["phase"],
                neutral_xyz=[float(v) for v in (p["neutral_xyz"] or [])],
                camera_xyz=[float(v) for v in (p["camera_xyz"] or [])],
                residual_px=float(
                    p["residual_px"] if p["residual_px"] is not None else -1.0),
            ) for p in snap.get("points", [])],
            active_waypoint=int(
                snap["active_waypoint"]
                if snap.get("active_waypoint") is not None else -1),
            error=str(snap.get("error") or ""),
            camera_from_neutral=[
                float(v) for v in (result.get("camera_from_neutral") or [])],
            rms_px=float(result.get("rms_px") or 0.0),
            pairs_used=int(result.get("pairs") or 0),
            pairs_rejected=int(result.get("rejected") or 0),
            solved=bool(result),
        )

    def CancelHandEyeCalibration(self, request, context):
        try:
            result = self.controller.hand_eye_cancel(
                request_id=request.request_id)
        except Exception as exc:
            self._abort(context, exc)
        return pb.OperationResponse(
            ok=bool(result.get("ok")), message=result.get("request_id", ""))

    def ReturnHome(self, request, context):
        try:
            result = self.controller.return_home(
                lease_token=request.lease_token,
                request_id=request.request_id,
                duration_s=request.duration_s,
                gripper_open_position=request.gripper_open_position,
                gripper_open_duration_s=request.gripper_open_duration_s,
                is_active=context.is_active,
            )
            return _operation_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    def CalibrateGripperZero(self, request, context):
        try:
            result = self.controller.calibrate_gripper_zero(
                request_id=request.request_id,
            )
            return pb.CalibrateGripperZeroResponse(
                ok=bool(result.get("ok")),
                request_id=result.get("request_id", ""),
                elapsed_ms=float(result.get("elapsed_ms", 0.0)),
                error=result.get("error", ""),
                left=pb.GripperZeroSideResult(**result.get("left", {})),
                right=pb.GripperZeroSideResult(**result.get("right", {})),
            )
        except Exception as exc:
            self._abort(context, exc)

    def Teleoperation(self, request, context):
        try:
            result = self.controller.teleoperation(
                lease_token=request.lease_token,
                request_id=request.request_id,
                operation=int(request.operation),
                tele_mode=int(request.tele_mode),
                teleoperator_type=int(request.teleoperator_type),
                takeover=bool(getattr(request, "takeover", False)),
            )
            return pb.TeleoperationResponse(
                ok=bool(result.get("ok")),
                request_id=result.get("request_id", ""),
                operation=int(result.get("operation", request.operation)),
                task_type=int(result.get("task_type") or 0),
                task_status=int(result.get("task_status") or 0),
            )
        except Exception as exc:
            self._abort(context, exc)

    def SetMasterFollow(self, request, context):
        try:
            result = self.controller.set_master_follow(
                lease_token=request.lease_token,
                request_id=request.request_id,
                enabled=bool(request.enabled),
            )
            return pb.MasterFollowResponse(
                ok=bool(result.get("ok")),
                request_id=result.get("request_id", ""),
                enabled=bool(result.get("enabled")),
                applied=bool(result.get("applied")),
                pending=bool(result.get("pending")),
                task_type=int(result.get("task_type") or 0),
                task_status=int(result.get("task_status") or 0),
                master_arm_mode=int(result.get("master_arm_mode", -1)),
                detail=str(result.get("detail") or ""),
            )
        except Exception as exc:
            self._abort(context, exc)

    def GetRecordStatus(self, request, context):
        return _record_status_pb(self.recorder.get_status())

    def StartRecord(self, request, context):
        try:
            result = self.recorder.start(
                lease_token=request.lease_token,
                request_id=request.request_id,
                bag_name=request.bag_name,
                topic_name=request.topic_name,
                instruction=request.instruction,
                correlation_id=request.correlation_id,
                collection_id=request.collection_id,
                task_id=request.task_id,
                data_id=request.data_id,
                wait_for_idle_timeout_s=request.wait_for_idle_timeout_s,
                wait_for_recording_timeout_s=(
                    request.wait_for_recording_timeout_s
                ),
                # Wire: 0 = server config default, 1 = local-only,
                # 2 = vendor upload queue (vendor value 0).
                bag_process_mode=(
                    {0: None, 1: 1, 2: 0}[request.bag_process_mode]
                    if request.bag_process_mode in (0, 1, 2)
                    else self._reject_mode(request.bag_process_mode)
                ),
            )
            return _record_operation_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    @staticmethod
    def _reject_mode(value):
        raise InvalidArgument(
            f"bag_process_mode must be 0 (default), 1 (local-only) or 2 (upload queue), got {value}"
        )

    def StopRecord(self, request, context):
        try:
            result = self.recorder.stop(
                recording_token=request.recording_token,
                lease_token=request.lease_token,
                request_id=request.request_id,
                wait_for_idle_timeout_s=request.wait_for_idle_timeout_s,
            )
            return _record_operation_pb(result)
        except Exception as exc:
            self._abort(context, exc)

    def UploadRecordBags(self, request, context):
        try:
            result = self.recorder.upload_bags(
                request_id=request.request_id,
                action=request.action,
                bag_names=tuple(request.bag_names),
                correlation_id=request.correlation_id,
                task_id=request.task_id,
                data_id=request.data_id,
            )
            response = pb.RecordUploadResponse(
                ok=result["ok"],
                request_id=result["request_id"],
                elapsed_ms=result["elapsed_ms"],
                error=result["error"],
            )
            for failed in result["failed_bags"]:
                response.failed_bags.add(
                    bag_name=failed["bag_name"], error_code=failed["error_code"]
                )
            return response
        except Exception as exc:
            self._abort(context, exc)

    def ListRecordBags(self, request, context):
        try:
            result = self.recorder.list_bags(
                start_index=request.start_index,
                max_nums=request.max_nums,
            )
            return pb.ListRecordBagsResponse(
                ok=result["ok"], bags=result["bags"], error=result["error"]
            )
        except Exception as exc:
            self._abort(context, exc)

    def CheckRecordBag(self, request, context):
        try:
            result = self.recorder.check_bag(bag_name=request.bag_name)
            return pb.CheckRecordBagResponse(
                ok=result["ok"],
                complete=result["complete"],
                missing_topics=result["missing_topics"],
                error=result["error"],
            )
        except Exception as exc:
            self._abort(context, exc)

    def DeleteRecordBags(self, request, context):
        try:
            result = self.recorder.delete_bags(
                request_id=request.request_id,
                bag_names=tuple(request.bag_names),
                delete_all=request.delete_all,
            )
            return pb.DeleteRecordBagsResponse(
                ok=result["ok"],
                request_id=result["request_id"],
                error=result["error"],
            )
        except Exception as exc:
            self._abort(context, exc)


def build_runtime(backend_name: str, config_path: str | None, log_path: str | None):
    config = load_config(
        config_path,
        log_path=log_path,
        record_bag_process_mode=int(
            os.environ.get("CEREBELLUM_MOTION_RECORD_BAG_PROCESS_MODE", "1")),
    )
    # 构造交给适配器注册表（M3 第三片）：本函数只负责"解析名字 → 造后端 → 造录制
    # → 组装 controller/recorder"。厂商地址/超时/录制后端选择都在
    # backend/adapters/vendor_sdk.py 里，server 不再持有 if/elif 分支。
    # 名字未注册/未实现会在 build_backend 里明确报错（不再落到 else: unknown backend）。
    backend = build_backend(backend_name)
    try:
        record_backend = build_record_backend(backend_name, backend)
    except Exception:
        backend.close()
        raise
    try:
        controller = ActionController(backend, config)
    except Exception:
        record_backend.close()
        backend.close()
        raise
    try:
        recorder = RecordManager(record_backend, controller, config)
    except Exception:
        record_backend.close()
        controller.close()
        raise
    return controller, recorder


def _build_link_provider(controller):
    """1s 差分聚合链路量表。provider 每个 dump 拍被调；计数值全是底层线程
    维护的现成计数，这里只做差分，不进任何回调热环。"""
    backend = controller.backend
    prev: dict = {"ts": None, "pose": {}, "state": {}, "cam_seq": {}, "cam_stats": {}}

    def _delta(cur: dict, old: dict, key: str, dt: float) -> float:
        return (cur.get(key, 0) - old.get(key, cur.get(key, 0))) / dt

    def provider() -> dict:
        out: dict = {}
        now = time.monotonic()
        dt = None
        if prev["ts"] is not None:
            dt = max(0.05, now - prev["ts"])
        prev["ts"] = now
        if dt is None:
            return out
        try:  # 位姿发布（160Hz pose_cmd → 从臂跟随指令质量的直接证据）
            stats = backend.pose_delivery_stats()
            out["pose_publisher"] = {
                "publish_hz": round(_delta(stats, prev["pose"], "pose_cmd_seq", dt), 1),
                "superseded_per_s": round(_delta(stats, prev["pose"], "superseded_total", dt), 2),
                "dropped_takeover_total": stats["dropped_takeover_total"],
                "publish_failed_total": stats["publish_failed_total"],
                "seq_total": stats["pose_cmd_seq"],
            }
            prev["pose"] = stats
        except Exception:  # noqa: BLE001 - mock backend 无此 mix-in 时安静缺席
            pass
        try:  # 厂商状态读入（400Hz pose/joints/wrench/gripper 回调）
            reader = getattr(backend, "_state_reader", None)
            if reader is not None:
                stats = reader.status()
                kinds = ("pose", "joints", "wrench", "gripper")
                events = _delta(stats, prev["state"], "cb_count", dt)
                out["state_reader"] = {
                    **{f"{k}_hz": round(_delta(stats, prev["state"], k, dt), 1)
                       for k in kinds},
                    "cb_ms_avg": round(
                        _delta(stats, prev["state"], "cb_ms", dt) / max(1e-6, events), 2),
                    "callbacks_per_s": round(events, 1),
                }
                prev["state"] = stats
        except Exception:  # noqa: BLE001
            pass
        try:  # 相机集线（四路入向帧率 + 回调耗时 + 字节吞吐）
            hub = getattr(backend, "_camera_hub", None)
            if hub is not None:
                cache = hub._cache
                seq = dict(cache._sequences)
                stats = dict(cache._stats)
                events = _delta(stats, prev["cam_stats"], "cb_count", dt)
                out["camera_hub"] = {
                    **{f"{k}_hz": round(_delta(seq, prev["cam_seq"], k, dt), 1)
                       for k, v in seq.items()},
                    "cb_ms_avg": round(
                        _delta(stats, prev["cam_stats"], "cb_ms", dt) / max(1e-6, events), 2),
                    "mb_per_s": round(
                        _delta(stats, prev["cam_stats"], "cb_bytes", dt) / 1e6, 2),
                    "callbacks_per_s": round(events, 1),
                }
                prev["cam_seq"] = seq
                prev["cam_stats"] = stats
        except Exception:  # noqa: BLE001
            pass
        return out

    return provider


def serve(
    *,
    port: int,
    backend_name: str,
    config_path: str | None,
    log_path: str | None,
    max_workers: int,
) -> None:
    # 执行适配器清单（一次性，给运维看"这台机器可以用哪些适配器、哪个已实现"）。
    _adapter_inventory = ", ".join(
        f"{entry['name']}{'' if entry['implemented'] else '(planned)'}"
        for entry in list_adapters())
    print(f"[adapters] 已注册执行适配器: {_adapter_inventory}；本机选用 "
          f"{backend_name}", flush=True)
    controller, recorder = build_runtime(backend_name, config_path, log_path)
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=max_workers),
        interceptors=[make_interceptor(REGISTRY)],
        options=[
            ("grpc.max_send_message_length", 16 * 1024 * 1024),
            ("grpc.max_receive_message_length", 16 * 1024 * 1024),
        ],
    )
    # 链路量表（1s 差分）：位姿发布速率/superseded、厂商 400Hz 状态入向、
    # 相机四路帧率与字节吞吐。读的全是现成的计数器（pose_mixin 发布台账、
    # state-reader status()、camera-hub _cache._sequences/_stats）——不在任
    # 何热环里打点，指标面本身不给控制链路添负载。
    start_dump_thread(REGISTRY, link_provider=_build_link_provider(controller))
    servicer = CerebellumMotionServicer(controller, recorder)
    pbg.add_CerebellumMotionServicer_to_server(servicer, server)
    add_legacy_service_to_server(servicer, server)
    if server.add_insecure_port(f"[::]:{port}") == 0:
        recorder.close()
        controller.close()
        raise RuntimeError(f"failed to bind the cerebellum motion server to :{port}")

    stopping = threading.Event()

    def stop(signum=None, frame=None):
        if stopping.is_set():
            return
        stopping.set()
        print(
            f"[xr-cerebellum] stopping"
            f"{f' on signal {signum}' if signum else ''}",
            flush=True,
        )
        controller.request_stop("service_shutdown")
        server.stop(grace=2.0)

    servicer._stop_server = stop
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        server.start()
        print(
            f"[xr-cerebellum] backend={backend_name} listening on :{port}; "
            "services=cerebellum.motion.v1.CerebellumMotion,"
            "robocontrol.rpc.v1.RobocontrolService",
            flush=True,
        )
        stopping.wait()
    finally:
        server.stop(grace=0).wait()
        recorder.close()
        controller.close()


def _apply_control_priority() -> None:
    """把整个运动进程抬高一档调度优先级（best-effort）。

    2026-09-11 现场：机器满载（load 18/11，浏览器 + 厂商栈 + 我们的服务）时，
    160Hz 位姿发布线程与相机/其它 nice 0 线程同权，排不上队 → 每拍掉 25–35% 的
    命令帧（cycle 台账 superseded 1–3 → 85–118）→ 机械臂走走停停。
    Linux 的 nice 是 per-thread 且被新线程继承，所以在进程早期调一次即可覆盖
    控制线程（gRPC 处理线程 + 位姿/夹爪发布线程）。相机线在 camera_hub 里再
    `os.nice(+8)` 让位（相对值，最终 = 本值 + 8）。
    降 nice 需要 CAP_SYS_NICE；
    没有该能力时只打一行日志，行为退回旧样。

    ⚠️ **只在"我们自己驱动机械臂"时才抬优先级**（2026-09-17 现场：接管通路
    `databridge` 时机器由**厂商**驱动，我们的位姿发布不发命令，可整进程仍是
    nice -5 ⇒ 我们的观测线程（状态读口 ~1540 msg/s、诊断录制、相机 hub）反过来
    抢占厂商的相机/推流与浏览器；快速遥操时页面视频 30 → 5 → 1 fps）。
    所以按**机器档案里的接管通路**决定：
      * `bridge`（我们驱动）→ 保持 -5，跟手优先；
      * `databridge`（厂商驱动）→ **不抬**（nice 0），把 CPU 让给真正在控制的
        厂商栈与视频链。
    站点仍可用 `CEREBELLUM_MOTION_CONTROL_NICE` 显式覆盖（正数 = 继续让位）。
    """
    try:
        raw = os.environ.get("CEREBELLUM_MOTION_CONTROL_NICE", "").strip()
        target = int(float(raw)) if raw else None
    except (TypeError, ValueError):
        target = None
    if target is None:
        try:
            from backend.adapters import takeover_actuator_name  # noqa: PLC0415

            actuator = takeover_actuator_name()
        except Exception as exc:  # noqa: BLE001 - 档案读不到时按"我们自己驱动"处理
            print(f"[motion] 接管通路解析失败（{type(exc).__name__}: {exc}）——"
                  "按我们自己驱动处理（控制线优先）", flush=True)
            actuator = "bridge"
        if actuator == "databridge":
            print("[motion] control nice=0（接管通路=databridge：厂商驱动，"
                  "我们的观测线程不跟厂商相机/推流争 CPU）", flush=True)
            return
        target = -5
    if target >= 0:
        return
    try:
        applied = os.nice(target)
        print(f"[motion] control nice={applied}（控制线优先；"
              f"CEREBELLUM_MOTION_CONTROL_NICE 可调）", flush=True)
    except (OSError, PermissionError):
        print("[motion] control nice 未生效（缺 CAP_SYS_NICE）——"
              "仍按默认优先级运行", flush=True)


def _tune_gil_switch_interval() -> None:
    """把 GIL 让出周期从 5ms 压到 1ms（默认 5ms 的等待上限对 160Hz 太粗）。

    2026-09-11 卡顿机制：motion 是单 GIL 进程，ROS2 摄取（状态 1540 msg/s +
    相机 100 msg/s）常驻烧掉 ~0.6 核；发布线程每帧只需要 GIL 几百微秒，却要等
    当前持有者走到 switch interval 边界。5ms → 1ms 把「持有者正在跑」情形下的
    等待上限降 5 倍（持有者被 CFS 抢占的情形仍需靠降载，见收尾让路门）。
    CEREBELLUM_MOTION_GIL_SWITCH_S 可调（0 = 不改）。"""
    try:
        value = float(os.environ.get("CEREBELLUM_MOTION_GIL_SWITCH_S", "0.001"))
    except (TypeError, ValueError):
        value = 0.001
    if value <= 0:
        return
    try:
        sys.setswitchinterval(value)
        print(f"[motion] GIL switch interval = {value:g}s", flush=True)
    except Exception as exc:  # noqa: BLE001 - 调不了就按解释器默认跑
        print(f"[motion] setswitchinterval failed: {exc}", flush=True)


def _install_stack_dump_handler() -> None:
    """SIGUSR1 → 把**每个线程**的 Python 栈打一行进 stdout（docker logs）。

    2026-09-11 卡顿排查留下的运维手段：容器没有 CAP_SYS_PTRACE（gdb/py-spy 都
    attach 不上），而「进程里到底哪个线程在烧 CPU」必须能回答——发布线程被饿死
    时，唯一可行的办法是让进程自己把栈吐出来。

    用法：
        docker exec xr-cerebellum kill -USR1 $(pgrep -f 'motion/server.py')
        docker logs --tail 200 xr-cerebellum

    faulthandler 是异步信号安全的（不需要 GIL，也不会打断正在跑的线程），所以
    在「谁把 GIL 占住了」这类问题上，它比任何外部采样器都可靠。
    """
    try:
        import faulthandler
        faulthandler.register(
            signal.SIGUSR1, file=sys.stdout, all_threads=True, chain=False)
        print("[motion] SIGUSR1 = 全线程栈转储（排查用）", flush=True)
    except Exception as exc:  # noqa: BLE001 - 诊断能力缺失不影响控制面
        print(f"[motion] stack dump handler unavailable: {exc}", flush=True)


def _install_thread_census_handler() -> None:
    """SIGUSR2 → 每个线程一行：累计 CPU(ticks) · TID · 名字 · 当前 Python 栈。

    与 SIGUSR1 的分工：faulthandler 是异步信号安全的（进程卡死也能吐栈），但只
    有栈、没有名字和 CPU；普查走 Python 信号处理（需要 GIL），换来「谁在烧 CPU」
    能一眼看出。两次普查的 cpu 差值 = 该线程这段时间吃了多少 tick。

    用法：
        docker exec xr-cerebellum kill -USR2 $(pgrep -f 'motion/server.py')
        docker logs --tail 60 xr-cerebellum
    """
    def _census(signum, frame):
        frames = sys._current_frames()
        rows = []
        for thread in threading.enumerate():
            frame = frames.get(thread.ident)
            stack = traceback.extract_stack(frame) if frame is not None else []
            tip = " <- ".join(
                f"{os.path.basename(entry.filename)}:{entry.lineno}:{entry.name}"
                for entry in stack[-4:]
            )
            ticks = -1
            try:
                with open(f"/proc/self/task/{thread.native_id}/stat",
                          encoding="utf-8") as handle:
                    fields = handle.read().rsplit(")", 1)[1].split()
                ticks = int(fields[11]) + int(fields[12])
            except Exception:  # noqa: BLE001 - 采不到就记 -1，不影响其余行
                pass
            rows.append((ticks, thread.name, thread.native_id, len(stack), tip))
        rows.sort(key=lambda row: row[0], reverse=True)
        print(f"[thread-census] {len(rows)} threads "
              "(cumulative cpu ticks desc; 两次差值 = 期间占用)", flush=True)
        for ticks, name, tid, depth, tip in rows[:26]:
            print(f"  cpu={ticks:>9} tid={tid} {str(name)[:26]:26} "
                  f"depth={depth:2} {tip}", flush=True)

    try:
        signal.signal(signal.SIGUSR2, _census)
        print("[motion] SIGUSR2 = 线程普查（排查用）", flush=True)
    except Exception as exc:  # noqa: BLE001 - 诊断能力缺失不影响控制面
        print(f"[motion] thread census handler unavailable: {exc}", flush=True)


def main() -> None:
    _apply_control_priority()
    _tune_gil_switch_interval()
    _install_stack_dump_handler()
    _install_thread_census_handler()
    parser = argparse.ArgumentParser(
        description="Robot agent-control gRPC service"
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--backend",
        choices=tuple(adapter_names()),
        default=None,
        help="执行适配器（缺省：环境 CEREBELLUM_MOTION_BACKEND > 机器档案 "
             "actuator.adapter）",
    )
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-path", default=None)
    parser.add_argument("--max-workers", type=int, default=8)
    args = parser.parse_args()
    # 适配器解析唯一入口（档案是权威默认值；环境/命令行是显式覆盖）。
    resolved_backend = resolve_adapter_name(args.backend)
    serve(
        port=args.port,
        backend_name=resolved_backend,
        config_path=args.config,
        log_path=args.log_path,
        max_workers=args.max_workers,
    )


if __name__ == "__main__":
    main()
