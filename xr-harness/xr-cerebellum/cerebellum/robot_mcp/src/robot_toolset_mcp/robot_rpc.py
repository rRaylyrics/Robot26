"""Thread-safe Python client for the Robocontrol RPC service."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.struct_pb2 import Struct
from google.protobuf.json_format import MessageToDict

from . import motion_pb2 as pb
from . import motion_pb2_grpc as pbg
from .action_chunk_alignment import trim_action_chunk_to_current_pose


class RobotRpcError(RuntimeError):
    pass


class MotionFailed(RobotRpcError):
    def __init__(self, result: dict):
        super().__init__(result["error"] or result.get("stop_reason", "motion failed"))
        self.result = result


class RecordFailed(RobotRpcError):
    def __init__(self, result: dict):
        super().__init__(
            result["error"]
            or result.get("recorder_error", "")
            or "Record operation failed"
        )
        self.result = result


class VLAInferenceError(RobotRpcError):
    def __init__(self, message: str, result: dict | None = None):
        super().__init__(message)
        self.result = result or {}


def _arm_dict(arm) -> dict:
    return {
        "end_pose": list(arm.end_pose),
        "gripper": float(arm.gripper),
        "joints_pos": list(arm.joints_pos),
        "joints_vel": list(arm.joints_vel),
        "wrench_local": list(arm.wrench_local),
    }


def _state_dict(state) -> dict:
    return {
        "timestamp_unix_ms": int(state.timestamp_unix_ms),
        "timestamp_source": state.timestamp_source,
        "backend": state.backend,
        "busy": bool(state.busy),
        "left": _arm_dict(state.left),
        "right": _arm_dict(state.right),
        "last_stop_reason": state.last_stop_reason,
        "error": state.error,
    }


def _decode_observation_image(data: bytes, *, depth: bool):
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise RobotRpcError(
            "decoding observations requires NumPy and Pillow; "
            "install the MCP vision dependencies or pass decode=False"
        ) from exc
    payload = data
    if depth:
        # sensor_msgs/CompressedImage with compressedDepth prepends a small
        # transport header before the PNG payload.
        signature = b"\x89PNG\r\n\x1a\n"
        offset = payload.find(signature)
        if offset < 0:
            raise RobotRpcError(
                "depth observation does not contain a PNG payload"
            )
        payload = payload[offset:]
    try:
        with Image.open(io.BytesIO(payload)) as image:
            if depth:
                return np.asarray(image, dtype=np.uint16).copy()
            return np.asarray(image.convert("RGB")).copy()
    except Exception as exc:
        kind = "depth" if depth else "RGB"
        raise RobotRpcError(f"failed to decode {kind} observation: {exc}") from exc


def _observation_dict(response, *, decode: bool) -> dict:
    names = ("camera_front", "camera_left", "camera_right", "depth")
    encoded = {name: getattr(response, name) for name in names}
    metadata = {
        name: {
            "format": image.format,
            "frame_id": image.frame_id,
            "timestamp_unix_ms": int(image.timestamp_unix_ms),
            "timestamp_source": image.timestamp_source,
            "encoded_size": len(image.data),
        }
        for name, image in encoded.items()
    }
    values = {
        name: (
            _decode_observation_image(bytes(image.data), depth=name == "depth")
            if decode and image.data
            else bytes(image.data)
        )
        for name, image in encoded.items()
    }
    return {
        "timestamp_unix_ms": int(response.timestamp_unix_ms),
        "rgb": {
            "camera_front": values["camera_front"],
            "camera_left": values["camera_left"],
            "camera_right": values["camera_right"],
        },
        "depth": values["depth"],
        "metadata": metadata,
        "error": response.error,
    }


def _operation_dict(response) -> dict:
    return {
        "ok": bool(response.ok),
        "request_id": response.request_id,
        "elapsed_ms": float(response.elapsed_ms),
        "deduplicated": bool(response.deduplicated),
        "error": response.error,
        "final_state": _state_dict(response.final_state),
    }


def _action_dict(response) -> dict:
    return {
        "ok": bool(response.ok),
        "request_id": response.request_id,
        "requested_steps": int(response.requested_steps),
        "interpolated_steps": int(response.interpolated_steps),
        "executed_steps": int(response.executed_steps),
        "elapsed_ms": float(response.elapsed_ms),
        "deduplicated": bool(response.deduplicated),
        "stop_reason": response.stop_reason,
        "error": response.error,
        "final_state": _state_dict(response.final_state),
    }


def _record_status_dict(response) -> dict:
    return {
        "status": int(response.status),
        "status_name": response.status_name,
        "upload_status": int(response.upload_status),
        "upload_percent": int(response.upload_percent),
        "bag_num": int(response.bag_num),
        "recording_duration_sec": int(response.recording_duration_sec),
        "session_owned": bool(response.session_owned),
        "bag_name": response.bag_name,
        "topic_name": response.topic_name,
        "instruction": response.instruction,
        "correlation_id": response.correlation_id,
        "started_at_unix_ms": int(response.started_at_unix_ms),
        "unexpected_stop": bool(response.unexpected_stop),
        "error": response.error,
    }


def _record_operation_dict(response) -> dict:
    return {
        "ok": bool(response.ok),
        "request_id": response.request_id,
        "recording_token": response.recording_token,
        "bag_name": response.bag_name,
        "deduplicated": bool(response.deduplicated),
        "already_stopped": bool(response.already_stopped),
        "compression_observed": bool(response.compression_observed),
        "record_failed_topics": list(response.record_failed_topics),
        "recorder_error": response.recorder_error,
        "elapsed_ms": float(response.elapsed_ms),
        "error": response.error,
        "status": _record_status_dict(response.status),
    }


class RobotRpc:
    """MCP-internal connection to the robot RPC service."""

    def __init__(
        self,
        address: str | None = None,
        *,
        timeout_s: float = 5.0,
        observation_timeout_s: float = 15.0,
        motion_timeout_s: float = 120.0,
        record_timeout_s: float = 930.0,
        vla_uri: str | None = None,
        vla_timeout_s: float = 120.0,
        vla_log_path: str | None = None,
        vla_transport: Callable[[str, dict, float], object] | None = None,
    ):
        self.address = address or os.environ.get(
            "ROBOCONTROL_RPC_ADDR", "localhost:50054"
        )
        self.timeout_s = float(timeout_s)
        self.observation_timeout_s = float(observation_timeout_s)
        self.motion_timeout_s = float(motion_timeout_s)
        self.record_timeout_s = float(record_timeout_s)
        self.vla_uri = (
            vla_uri
            if vla_uri is not None
            else os.environ.get("VLA_WS_URI", "")
        )
        self.vla_timeout_s = float(vla_timeout_s)
        self.vla_log_path = (
            vla_log_path
            if vla_log_path is not None
            else os.environ.get(
                "ROBOCONTROL_VLA_LOG_PATH",
                "/tmp/robocontrol_vla.jsonl",
            )
        )
        self._vla_transport = vla_transport
        self._vla_log_lock = threading.Lock()
        self._channel = grpc.insecure_channel(
            self.address,
            options=[
                ("grpc.max_send_message_length", 16 * 1024 * 1024),
                ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ],
        )
        self._stub = pbg.CerebellumMotionStub(self._channel)

    def _adapter(self, method: str) -> dict:
        call = self._channel.unary_unary(
            f"/cerebellum.system0.v1.Adapter/{method}",
            request_serializer=Empty.SerializeToString,
            response_deserializer=Struct.FromString,
        )
        return MessageToDict(call(Empty(), timeout=self.timeout_s))

    def describe(self) -> dict:
        """Discover the same System0 contract used by the test platform."""
        return self._adapter("Describe")

    def status(self) -> dict:
        return self._adapter("Status")

    def require_interface(self, method: str) -> dict:
        descriptor = self.describe()
        if method not in descriptor.get("interfaces", []):
            raise RobotRpcError(
                f"System0 {descriptor.get('id', self.address)!r} does not support {method}"
            )
        return descriptor

    def get_video_streams(self) -> dict:
        response = self._stub.GetVideoStreams(
            pb.GetVideoStreamsRequest(), timeout=self.timeout_s,
        )
        return {
            "webrtc_port": int(response.webrtc_port), "error": response.error,
            "streams": [{
                "camera": stream.camera, "path": stream.path,
                "ready": bool(stream.ready), "codecs": list(stream.codecs),
                "webrtc_page_path": stream.webrtc_page_path,
                "whep_path": stream.whep_path,
                "reader_count": int(stream.reader_count),
            } for stream in response.streams],
        }

    def reset(self) -> dict:
        descriptor = self.require_interface("Reset")
        if descriptor.get("kind") != "simulation":
            raise RobotRpcError("robot_reset is only supported for simulation System0 backends")
        # Reset is an optional System0 method, deliberately absent from the
        # Desktop proto. It uses the existing empty request/OperationResponse.
        call = self._channel.unary_unary(
            "/cerebellum.motion.v1.CerebellumMotion/Reset",
            request_serializer=Empty.SerializeToString,
            response_deserializer=pb.OperationResponse.FromString,
        )
        result = _operation_dict(call(Empty(), timeout=self.motion_timeout_s))
        if not result["ok"]:
            raise MotionFailed(result)
        return result

    @property
    def metadata(self) -> tuple[tuple[str, str], ...]:
        return ()

    def wait_ready(self, timeout_s: float = 10.0) -> None:
        grpc.channel_ready_future(self._channel).result(timeout=timeout_s)

    def health(self) -> dict:
        response = self._stub.Health(
            pb.HealthRequest(),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return {
            "healthy": bool(response.healthy),
            "version": response.version,
            "backend": response.backend,
            "robot_ready": bool(response.robot_ready),
            "busy": bool(response.busy),
            "record_ready": bool(response.record_ready),
            "record_status": int(response.record_status),
            "record_status_name": response.record_status_name,
            "error": response.error,
        }

    def get_state(self) -> dict:
        response = self._stub.GetState(
            pb.GetStateRequest(),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _state_dict(response)

    def get_obs(self, *, decode: bool = False, rgb_only: bool = False) -> dict:
        """Read three RGB views and head depth without acquiring a control lease.

        Encoded JPEG/compressedDepth bytes are returned by default so the core
        client remains grpc/protobuf-only. Pass ``decode=True`` to receive RGB
        uint8 and depth uint16 NumPy arrays (requires the ``vision`` extra).
        """
        response = self._stub.GetObs(
            pb.GetObsRequest(rgb_only=bool(rgb_only)),
            timeout=self.observation_timeout_s,
            metadata=self.metadata,
        )
        return _observation_dict(response, decode=decode)

    def stream_state(self, rate_hz: float = 5.0) -> Iterator[dict]:
        responses = self._stub.StreamState(
            pb.StreamStateRequest(rate_hz=float(rate_hz)),
            metadata=self.metadata,
        )
        for response in responses:
            yield _state_dict(response)

    def _write_vla_log(self, event: str, **payload) -> None:
        if not self.vla_log_path:
            return
        record = {
            "timestamp_unix_ms": int(time.time() * 1000),
            "event": event,
            **payload,
        }
        path = Path(self.vla_log_path)
        try:
            with self._vla_log_lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(
                        json.dumps(
                            record,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
        except Exception as exc:
            raise RobotRpcError(
                f"failed to write VLA log {path}: {exc}"
            ) from exc

    def _resolve_views(
        self,
        views,
        observation_provider,
    ) -> Mapping[str, object]:
        source = views if views is not None else observation_provider
        if source is None:
            try:
                observation = self.get_obs(rgb_only=True)
                if observation.get("error"):
                    raise RobotRpcError(observation["error"])
                return observation["rgb"]
            except Exception as exc:
                raise VLAInferenceError(
                    "automatic RPC camera capture failed; pass views or an "
                    f"observation_provider explicitly: {type(exc).__name__}: "
                    f"{exc}"
                ) from exc
        if callable(source):
            source = source()
        elif hasattr(source, "capture"):
            source = source.capture()
        if not isinstance(source, Mapping):
            raise VLAInferenceError(
                "camera provider must return a mapping of three camera views"
            )
        return source

    def send_vla_request(
        self,
        instruction: str | Mapping[str, str],
        views: Mapping[str, object] | Callable[[], Mapping[str, object]] | None = None,
        *,
        observation_provider=None,
        state: Mapping[str, object] | None = None,
        vla_uri: str | None = None,
        request_id: str | None = None,
        timeout_s: float | None = None,
        image_quality: int = 90,
        skip_first_step: bool = True,
        max_action_steps: int | None = 256,
    ) -> dict:
        """Send one Wall-X request and return a validated VLA 14D action chunk."""
        from .vla import VLAProtocolError, infer_action_chunk

        request_id = request_id or str(uuid.uuid4())
        try:
            resolved_views = self._resolve_views(views, observation_provider)
            resolved_state = state if state is not None else self.get_state()
            result = infer_action_chunk(
                instruction=instruction,
                views=resolved_views,
                state=resolved_state,
                uri=vla_uri or self.vla_uri,
                request_id=request_id,
                timeout_s=(
                    self.vla_timeout_s if timeout_s is None else timeout_s
                ),
                image_quality=image_quality,
                skip_first_step=skip_first_step,
                max_action_steps=max_action_steps,
                transport=self._vla_transport,
            )
        except Exception as exc:
            error_result = getattr(exc, "result", {}) or {}
            error_result = {
                **error_result,
                "ok": False,
                "request_id": request_id,
                "instruction": instruction,
                "error": f"{type(exc).__name__}: {exc}",
            }
            try:
                self._write_vla_log("vla_inference_error", **error_result)
            except Exception:
                pass
            if isinstance(exc, VLAInferenceError):
                raise
            if isinstance(exc, VLAProtocolError):
                raise VLAInferenceError(str(exc), error_result) from exc
            raise VLAInferenceError(
                f"VLA request failed: {type(exc).__name__}: {exc}",
                error_result,
            ) from exc

        self._write_vla_log(
            "vla_inference",
            request_id=result["request_id"],
            instruction=result["instruction"],
            uri=result["uri"],
            roundtrip_ms=result["roundtrip_ms"],
            action_count=result["action_count"],
            state=result["state"],
            views=result["views"],
            metadata=result["metadata"],
            infer_mode=result["infer_mode"],
            server_timing=result["server_timing"],
            actions=result["actions"],
        )
        return result

    def infer_action_chunk(
        self,
        instruction: str | Mapping[str, str],
        views: Mapping[str, object] | Callable[[], Mapping[str, object]] | None = None,
        **kwargs,
    ) -> dict:
        """Alias for send_vla_request()."""
        return self.send_vla_request(instruction, views, **kwargs)

    @staticmethod
    def _auto_bag_name(request_id: str) -> str:
        component = re.sub(r"[^A-Za-z0-9._-]+", "-", request_id).strip("-._")
        if not component:
            component = uuid.uuid4().hex
        if not component[0].isalnum():
            component = f"r-{component}"
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        return f"agenticVLA_{component}_{timestamp}"[:160]

    def infer_and_execute(
        self,
        instruction: str | Mapping[str, str],
        views: Mapping[str, object] | Callable[[], Mapping[str, object]] | None = None,
        *,
        observation_provider=None,
        state: Mapping[str, object] | None = None,
        vla_uri: str | None = None,
        vla_request_id: str | None = None,
        request_id: str | None = None,
        vla_timeout_s: float | None = None,
        image_quality: int = 90,
        skip_first_step: bool = True,
        max_action_steps: int | None = 256,
        execute_steps: int = 0,
        align_to_current_pose: bool = False,
        alignment_arms: Sequence[str] = ("left", "right"),
        alignment_orientation_weight_m_per_rad: float = 0.1,
        control_dt_s: float = 0.0,
        interpolation: int = 0,
        interpolation_mode: str = "",
        desktop_compat: bool = False,
        record: bool = False,
        bag_name: str = "",
        topic_name: str = "vla_infer_execute",
        correlation_id: str = "",
        collection_id: str = "",
        task_id: str = "",
        data_id: str = "",
    ) -> dict:
        """Infer one action chunk and execute it without trimming by default."""
        from .vla import normalize_vla_instruction, vla_execution_label

        instruction = normalize_vla_instruction(instruction)
        execution_instruction = vla_execution_label(instruction)
        action_request_id = (request_id or str(uuid.uuid4())).strip()
        if not action_request_id or len(action_request_id) > 128:
            raise RobotRpcError(
                "request_id must contain 1..128 characters"
            )
        inference_request_id = (
            vla_request_id or f"{action_request_id}-vla"
        )
        if len(inference_request_id) > 128:
            inference_request_id = str(uuid.uuid4())
        correlation_id = correlation_id or action_request_id

        record_started = None
        record_stopped = None
        if record:
            bag_name = bag_name or self._auto_bag_name(action_request_id)

        primary_error = None
        try:
            self._write_vla_log(
                "vla_execute_start",
                request_id=action_request_id,
                vla_request_id=inference_request_id,
                instruction=instruction,
                correlation_id=correlation_id,
                bag_name=bag_name if record else "",
            )
            inference = self.send_vla_request(
                instruction,
                views,
                observation_provider=observation_provider,
                state=state,
                vla_uri=vla_uri,
                request_id=inference_request_id,
                timeout_s=vla_timeout_s,
                image_quality=image_quality,
                skip_first_step=skip_first_step,
                max_action_steps=max_action_steps,
            )
            execution_actions = inference["actions"]
            if align_to_current_pose:
                execution_actions, alignment = (
                    trim_action_chunk_to_current_pose(
                        execution_actions,
                        self.get_state(),
                        arms=alignment_arms,
                        orientation_weight_m_per_rad=(
                            alignment_orientation_weight_m_per_rad
                        ),
                    )
                )
            else:
                alignment = {
                    "enabled": False,
                    "arms": list(alignment_arms),
                    "original_action_count": len(execution_actions),
                    "start_index": 0,
                    "discarded_action_count": 0,
                    "remaining_action_count": len(execution_actions),
                }
            inference["execution_alignment"] = alignment
            if execute_steps:
                execute_steps = int(execute_steps)
                if execute_steps < 1:
                    raise RobotRpcError("execute_steps must be zero or positive")
                execution_actions = execution_actions[:execute_steps]
                if not execution_actions:
                    raise RobotRpcError("no VLA actions remain after alignment")
            inference["execution_limit"] = {
                "requested_steps": int(execute_steps),
                "executed_action_count": len(execution_actions),
            }
            self._write_vla_log(
                "vla_action_chunk_aligned",
                request_id=action_request_id,
                vla_request_id=inference_request_id,
                instruction=instruction,
                **alignment,
            )
            if record:
                try:
                    record_started = self.start_record(
                        bag_name,
                        topic_name,
                        instruction=execution_instruction,
                        correlation_id=correlation_id,
                        collection_id=collection_id,
                        task_id=task_id,
                        data_id=data_id,
                        request_id=(
                            f"{action_request_id}-record-start"[:128]
                        ),
                    )
                except RecordFailed as exc:
                    cleanup_token = exc.result.get("recording_token", "")
                    if cleanup_token:
                        try:
                            self.stop_record(cleanup_token)
                        except Exception:
                            pass
                    raise
            motion = self.execute_action_chunk(
                execution_actions,
                instruction=execution_instruction,
                request_id=action_request_id,
                control_dt_s=control_dt_s,
                interpolation=interpolation,
                interpolation_mode=interpolation_mode,
                alignment=alignment,
                desktop_compat=desktop_compat,
            )
        except BaseException as exc:
            primary_error = exc
            try:
                self._write_vla_log(
                    "vla_execute_error",
                    request_id=action_request_id,
                    vla_request_id=inference_request_id,
                    instruction=instruction,
                    correlation_id=correlation_id,
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception:
                pass
            raise
        finally:
            if record_started is not None:
                try:
                    record_stopped = self.stop_record(
                        record_started["recording_token"],
                        request_id=f"{action_request_id}-record-stop"[:128],
                    )
                except Exception:
                    if primary_error is None:
                        raise

        result = {
            "ok": bool(motion["ok"]),
            "request_id": action_request_id,
            "instruction": instruction,
            "correlation_id": correlation_id,
            "vla": inference,
            "motion": motion,
            "record": (
                {
                    "started": record_started,
                    "stopped": record_stopped,
                }
                if record_started is not None
                else None
            ),
        }
        self._write_vla_log(
            "vla_execute_end",
            request_id=action_request_id,
            vla_request_id=inference_request_id,
            instruction=instruction,
            correlation_id=correlation_id,
            action_count=inference["action_count"],
            execution_action_count=(
                inference["execution_alignment"]["remaining_action_count"]
            ),
            discarded_action_count=(
                inference["execution_alignment"]["discarded_action_count"]
            ),
            executed_steps=motion["executed_steps"],
            motion_elapsed_ms=motion["elapsed_ms"],
            bag_name=record_started["bag_name"] if record_started else "",
            record_status=(
                record_stopped["status"]["status_name"]
                if record_stopped is not None
                else ""
            ),
        )
        return result

    def execute_action_chunk(
        self,
        actions: Iterable[Sequence[float]],
        *,
        instruction: str = "",
        request_id: str | None = None,
        control_dt_s: float = 0.0,
        interpolation: int = 0,
        interpolation_mode: str = "",
        alignment: Mapping[str, object] | None = None,
        desktop_compat: bool = False,
    ) -> dict:
        descriptor = self.require_interface("ExecuteActionChunk")
        execution = descriptor.get("execution", {})
        if execution.get("max_action_interpolation") == 0:
            # Backends that own their interpolation need a real policy period.
            # The default is the 20 Hz timeline used by the VLA tool.
            if not control_dt_s:
                control_dt_s = 0.05
            if interpolation or (alignment and alignment.get("enabled")):
                raise RobotRpcError("System0 does not support external interpolation/alignment")
            if desktop_compat:
                raise RobotRpcError("desktop_compat is not supported by this System0")
        request = pb.ExecuteActionChunkRequest(
            request_id=request_id or str(uuid.uuid4()),
            instruction=instruction,
            control_dt_s=float(control_dt_s),
            interpolation=int(interpolation),
            interpolation_mode=interpolation_mode,
            desktop_compat=bool(desktop_compat),
        )
        request.steps.extend(
            pb.ActionStep(values=[float(value) for value in action])
            for action in actions
        )
        if alignment is not None:
            request.alignment.CopyFrom(
                pb.ActionChunkAlignment(
                    enabled=bool(alignment.get("enabled", False)),
                    arms=[str(arm) for arm in alignment.get("arms", ())],
                    original_action_count=int(
                        alignment.get("original_action_count", 0)
                    ),
                    start_index=int(alignment.get("start_index", 0)),
                    discarded_action_count=int(
                        alignment.get("discarded_action_count", 0)
                    ),
                    remaining_action_count=int(
                        alignment.get("remaining_action_count", 0)
                    ),
                    closest_score=float(alignment.get("closest_score", 0.0)),
                    closest_position_error_m=float(
                        alignment.get("closest_position_error_m", 0.0)
                    ),
                    closest_orientation_error_rad=float(
                        alignment.get("closest_orientation_error_rad", 0.0)
                    ),
                    orientation_weight_m_per_rad=float(
                        alignment.get("orientation_weight_m_per_rad", 0.0)
                    ),
                )
            )
        response = self._stub.ExecuteActionChunk(
            request,
            timeout=self.motion_timeout_s,
            metadata=self.metadata,
        )
        result = _action_dict(response)
        managed = execution.get("max_action_interpolation") == 0
        result.update({
            "control_dt_s": control_dt_s or "rpc_default",
            "interpolation_mode": "backend_managed" if managed else (interpolation_mode or "rpc_default"),
            "interpolation_steps_per_segment": "backend_managed" if managed else (interpolation or "rpc_default"),
        })
        if not result["ok"]:
            raise MotionFailed(result)
        return result

    def set_grippers(
        self,
        left: float,
        right: float,
        *,
        duration_s: float = 1.0,
        request_id: str | None = None,
    ) -> dict:
        self.require_interface("SetGrippers")
        response = self._stub.SetGrippers(
            pb.SetGrippersRequest(
                request_id=request_id or str(uuid.uuid4()),
                left=float(left),
                right=float(right),
                duration_s=float(duration_s),
            ),
            timeout=self.motion_timeout_s,
            metadata=self.metadata,
        )
        result = _operation_dict(response)
        if not result["ok"]:
            raise MotionFailed(result)
        return result

    def safe_stop(self, reason: str = "client_safe_stop") -> dict:
        response = self._stub.SafeStop(
            pb.SafeStopRequest(reason=reason),
            timeout=max(self.timeout_s, 10.0),
            metadata=self.metadata,
        )
        result = _operation_dict(response)
        if not result["ok"]:
            raise MotionFailed(result)
        return result

    def return_home(
        self,
        *,
        duration_s: float = 0.0,
        gripper_open_position: float = 0.0,
        gripper_open_duration_s: float = 0.0,
        request_id: str | None = None,
    ) -> dict:
        self.require_interface("ReturnHome")
        response = self._stub.ReturnHome(
            pb.ReturnHomeRequest(
                request_id=request_id or str(uuid.uuid4()),
                duration_s=float(duration_s),
                gripper_open_position=float(gripper_open_position),
                gripper_open_duration_s=float(gripper_open_duration_s),
            ),
            timeout=self.motion_timeout_s,
            metadata=self.metadata,
        )
        result = _operation_dict(response)
        if not result["ok"]:
            raise MotionFailed(result)
        return result

    def get_record_status(self) -> dict:
        self.require_interface("GetRecordStatus")
        response = self._stub.GetRecordStatus(
            pb.GetRecordStatusRequest(),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _record_status_dict(response)

    def start_record(
        self,
        bag_name: str,
        topic_name: str,
        *,
        instruction: str = "",
        correlation_id: str = "",
        collection_id: str = "",
        task_id: str = "",
        data_id: str = "",
        wait_for_idle_timeout_s: float = 0.0,
        wait_for_recording_timeout_s: float = 0.0,
        request_id: str | None = None,
    ) -> dict:
        self.require_interface("StartRecord")
        response = self._stub.StartRecord(
            pb.StartRecordRequest(
                request_id=request_id or str(uuid.uuid4()),
                bag_name=bag_name,
                topic_name=topic_name,
                instruction=instruction,
                correlation_id=correlation_id,
                collection_id=collection_id,
                task_id=task_id,
                data_id=data_id,
                wait_for_idle_timeout_s=float(wait_for_idle_timeout_s),
                wait_for_recording_timeout_s=float(
                    wait_for_recording_timeout_s
                ),
            ),
            timeout=self.record_timeout_s,
            metadata=self.metadata,
        )
        result = _record_operation_dict(response)
        if not result["ok"]:
            raise RecordFailed(result)
        return result

    def stop_record(
        self,
        recording_token: str = "",
        *,
        wait_for_idle_timeout_s: float = 0.0,
        request_id: str | None = None,
    ) -> dict:
        self.require_interface("StopRecord")
        response = self._stub.StopRecord(
            pb.StopRecordRequest(
                recording_token=recording_token,
                request_id=request_id or str(uuid.uuid4()),
                wait_for_idle_timeout_s=float(wait_for_idle_timeout_s),
            ),
            timeout=self.record_timeout_s,
            metadata=self.metadata,
        )
        result = _record_operation_dict(response)
        if not result["ok"]:
            raise RecordFailed(result)
        return result

    @contextlib.contextmanager
    def recording(
        self,
        bag_name: str,
        topic_name: str,
        *,
        instruction: str = "",
        correlation_id: str = "",
        collection_id: str = "",
        task_id: str = "",
        data_id: str = "",
        wait_for_idle_timeout_s: float = 0.0,
        wait_for_recording_timeout_s: float = 0.0,
        wait_for_stop_idle_timeout_s: float = 0.0,
    ) -> Iterator[dict]:
        try:
            started = self.start_record(
                bag_name,
                topic_name,
                instruction=instruction,
                correlation_id=correlation_id,
                collection_id=collection_id,
                task_id=task_id,
                data_id=data_id,
                wait_for_idle_timeout_s=wait_for_idle_timeout_s,
                wait_for_recording_timeout_s=wait_for_recording_timeout_s,
            )
        except RecordFailed as exc:
            cleanup_token = exc.result.get("recording_token", "")
            if cleanup_token:
                try:
                    self.stop_record(
                        cleanup_token,
                        wait_for_idle_timeout_s=wait_for_stop_idle_timeout_s,
                    )
                except Exception:
                    pass
            raise
        body_error = None
        try:
            yield started
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            try:
                self.stop_record(
                    started["recording_token"],
                    wait_for_idle_timeout_s=wait_for_stop_idle_timeout_s,
                )
            except Exception:
                if body_error is None:
                    raise

    def close(self) -> None:
        self._channel.close()

    def __enter__(self) -> "RobotRpc":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = [
    "MotionFailed",
    "RecordFailed",
    "RobotRpc",
    "RobotRpcError",
    "VLAInferenceError",
    "trim_action_chunk_to_current_pose",
]
