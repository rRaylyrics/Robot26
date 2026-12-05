"""Thread-safe Python client for the Robocontrol RPC service."""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
import threading

_VLA_LOG_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vla-log")
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path

import grpc

from . import motion_pb2 as pb
from .rap_transport import RapTransport, MessageToDict

# Legacy ROS2 camera helpers are explicit opt-ins (see ros2_views.py): the
# default VLA/RAP path reads cameras through motion, so importing this module
# must not pull in the ROS2 bindings (rclpy/sensor_msgs and the camera topic
# tables) unless one of these exported names is actually requested.
_LEGACY_CAMERA_EXPORTS = frozenset(
    {"DEFAULT_CAMERA_TOPICS", "Ros2CameraProvider"}
)


class RobotRpcError(RuntimeError):
    pass


class RtcChunkPreparationError(ValueError):
    """RTC candidate rejected locally before sending a motion Write."""


def _clamp_follow_grippers(rows, caps):
    """Clamp VLA gripper rows into the adapter's declared action range.

    Models can overshoot a hard limit by a few thousandths (for example 4.067
    against a 4.0 rad range). RAP validates the action schema before the
    adapter sees it, so one boundary value would otherwise abort the whole
    trajectory.
    """
    for instance, offset in (("slave_left", 0), ("slave_right", 7)):
        cap = next((item for item in caps
                    if item.instance_id == instance and item.capability == "follow_trajectory"), None)
        if cap is None:
            continue
        bounds = MessageToDict(cap.definition.semantics).get("gripper_range")
        if (not isinstance(bounds, (list, tuple)) or len(bounds) != 2
                or not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                           for value in bounds)):
            continue
        low, high = float(bounds[0]), float(bounds[1])
        for row in rows:
            if row[offset + 6] is not None:
                row[offset + 6] = max(low, min(high, row[offset + 6]))
    return rows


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


def _rtc_stream_dict(response) -> dict:
    """Queue ACKs count published commands, never measured arm completion."""
    return {
        name: getattr(response, name)
        for name in (
            "ok", "session_id", "request_id", "active", "published_steps",
            "remaining_steps", "accepted_start", "accepted_end",
            "load_published_steps", "control_dt_s", "error", "queue_drained",
            "observation_published_steps", "observation_clock_valid",
        )
    }


def _arm_dict(arm) -> dict:
    return {
        "end_pose": list(arm.end_pose),
        "gripper": float(arm.gripper),
        **({"policy_state": list(arm.policy_state),
            "policy_pose_reference": arm.policy_pose_reference} if arm.policy_state else {}),
        **({"gripper_native": arm.gripper_native} if arm.HasField("gripper_native") else {}),
        **({"gripper_range": list(arm.gripper_range)} if arm.gripper_range else {}),
        **({"gripper_unit": arm.gripper_unit} if arm.gripper_unit else {}),
        "joints_pos": list(arm.joints_pos),
        "joints_vel": list(arm.joints_vel),
        "joints_cur": list(getattr(arm, "joints_cur", None) or []),
        "wrench_local": list(arm.wrench_local),
        # 夹爪电机力矩/电流（2026-10-26 抓取判定用；RAP 直连路径经
        # rap_transport 从 gripper_effort 映射进来）。
        "gripper_effort": float(getattr(arm, "gripper_effort", 0.0) or 0.0),
    }


def _state_dict(state) -> dict:
    result = {
        "timestamp_unix_ms": int(state.timestamp_unix_ms),
        "backend": state.backend,
        "busy": bool(state.busy),
        "left": _arm_dict(state.left),
        "right": _arm_dict(state.right),
        "last_stop_reason": state.last_stop_reason,
        "error": state.error,
        # 时间对齐原则：header=遥测头戳 / mixed / read=读取时刻；旧服务
        # 无此字段 → ""（未知）。
        "timestamp_source": getattr(state, "timestamp_source", "") or "",
    }
    if hasattr(state, "body") and state.HasField("body"):
        body = state.body
        result["body"] = {
            "head_pos": list(body.head_pos),
            "lift": list(body.lift),
            "velocity_decomposed": list(body.velocity_decomposed),
            "timestamp_unix_ms": int(body.timestamp_unix_ms),
            "timestamp_source": body.timestamp_source,
            "error": body.error,
            "expires_at_unix_ms": int(body.expires_at_unix_ms),
        }
    return result


def observed_state(transport, frame, targets, *, paired=False):
    """Keep model-relevant RAP references from the exact selected state samples."""
    description = getattr(transport, '_native_description', None) if paired else None
    result=_state_dict(transport._robot_state(frame,targets))
    samples={(s.target.instance_id,s.target.capability):s for s in frame.samples}
    sources = []
    for side,target in zip(transport._arm_sides,transport._tx_targets(targets)):
        sample=samples[(target.instance_id,target.capability)]
        values=MessageToDict(sample.values,preserving_proto_field_name=True)
        for key in ('policy_reference','spatial_reference','episode_id'):
            if key in values:result[side][key]=values[key]
        if 'spatial_reference' in values:
            from .rap_arm_mapping import measured_pose
            result[side]['end_pose'] = measured_pose(values)
        if paired:
            epoch, separator, sequence = sample.frame_id.rpartition(':')
            if not epoch or not separator or not sequence.isdecimal():
                raise ValueError('RAP paired state is missing its observation source identity')
            sources.append((side, target.instance_id, epoch))
    if paired:
        from .action_binding import PairedState
        return PairedState(result, transport, tuple(sources), description)
    return result


def model_observation_snapshot(transport, address, *, timeout, image_policy):
    """Shared Action input path for task workers and application RAP calls."""
    import base64
    from . import platform_observations
    from .rap_protocol import rap_pb2

    targets = transport.arm_targets(timeout)
    observation = platform_observations.read_model_snapshot(address, timeout=timeout,
        state_targets=transport._tx_targets(targets), **image_policy)
    frame = rap_pb2.DataFrame.FromString(base64.b64decode(observation.pop('state_frame')))
    state = observed_state(transport, frame, targets, paired=True)
    # Control-plane busy is unknown here. The model consumes only paired state.
    state.pop('busy', None)
    observation['state_metadata'] = [dict(frame_id=sample.frame_id, clock_id=sample.clock_id,
        instance=sample.target.instance_id, capability=sample.target.capability,
        timestamp_unix_ns=sample.timestamp_unix_ns, timestamp_source=sample.timestamp_source)
        for sample in frame.samples]
    return observation, state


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
            "encoded_size": len(image.data),
        }
        for name, image in encoded.items()
    }
    values = {
        name: (
            _decode_observation_image(bytes(image.data), depth=name == "depth")
            if decode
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


def _command_window_ms(value) -> int:
    """执行窗口字段的防御性归一：只接受「2001 年以后」的正毫秒墙钟。

    现场 run-a0c1857660d4 的 robot_rpc.jsonl 里出现过
    ``first_command_unix_ms = -1793004769.033``（负值 = 某些路径把
    ``-run.started_at`` 之类写进了字段），下游 `or 0` 判不出来，相减更会
    得出负时间戳，回放只能退回估算。这里统一：非正/非数字/早于 2001 年
    一律记 0（= 未知，契约语义），并保留原始值供排障（见调用处的 raw 键）。
    """
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return number if number >= 1_000_000_000_000 else 0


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
        # F3.3 (replay-alignment-audit.md): ground-truth wall clocks of the
        # first/last command that physically left in this chunk. 0 = unknown
        # (older motion service / nothing sent / motion 回传了非法值)。
        "first_command_unix_ms": _command_window_ms(getattr(
            response, "first_command_unix_ms", 0)),
        "last_command_unix_ms": _command_window_ms(getattr(
            response, "last_command_unix_ms", 0)),
        # 时间对齐原则：送达真值。0 = 旧 motion 服务未测量；本服务恒给出
        # （ros_topic 实测 / 同步传输 = executed_steps）。
        "delivered_steps": int(getattr(
            response, "delivered_steps", 0) or 0),
        "superseded_steps": int(getattr(
            response, "superseded_steps", 0) or 0),
        "final_state": _state_dict(response.final_state),
    }


def _camera_action_dict(response) -> dict:
    return {
        "ok": bool(response.ok),
        "error": response.error,
        "camera_frame": response.camera_frame,
        "arm": response.arm,
        "point_neutral_xyz": list(response.point_neutral_xyz),
        "target_tcp_pose": list(response.target_tcp_pose),
        "target_flange_pose": list(response.target_flange_pose),
        "action_14d": list(response.action_14d),
        "transform_neutral_from_camera": list(
            response.transform_neutral_from_camera
        ),
        "calibration_date": response.calibration_date,
        "robot_sn": response.robot_sn,
        "state_timestamp_unix_ms": int(response.state_timestamp_unix_ms),
        "orientation_mode": response.orientation_mode,
        "tcp_offset": list(response.tcp_offset),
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


def _replay_status_dict(response) -> dict:
    return {
        "running": bool(response.running),
        "window_s": float(response.window_s),
        "sample_hz": float(response.sample_hz),
        "sample_count": int(response.sample_count),
        "buffered_s": float(response.buffered_s),
        "earliest_timestamp_unix_ms": int(
            response.earliest_timestamp_unix_ms
        ),
        "latest_timestamp_unix_ms": int(
            response.latest_timestamp_unix_ms
        ),
        "disk_bytes": int(response.disk_bytes),
        "max_disk_bytes": int(response.max_disk_bytes),
        "started_at_unix_ms": int(response.started_at_unix_ms),
        "last_capture_unix_ms": int(response.last_capture_unix_ms),
        "attempt_count": int(response.attempt_count),
        "capture_count": int(response.capture_count),
        "error_count": int(response.error_count),
        "last_error": response.last_error,
        "storage_path": response.storage_path,
        "already_running": bool(response.already_running),
        "cleared": bool(response.cleared),
        # 会话归属（旧 motion 无此字段 → 空/False 兼容）：denied=True 表示
        # 录制会话归某运行中任务，本匿名请求被原样打回、对方分毫未动。
        "owner": getattr(response, "owner", "") or "",
        "denied": bool(getattr(response, "denied", False)),
    }


class RobotRpc:
    """MCP-internal connection to the robot RPC service."""

    def __init__(
        self,
        address: str | None = None,
        *,
        timeout_s: float = 5.0,
        motion_timeout_s: float = 120.0,
        record_timeout_s: float = 930.0,
        vla_uri: str | None = None,
        vla_timeout_s: float = 120.0,
        vla_log_path: str | None = None,
        vla_transport: Callable[[str, dict, float], object] | None = None,
        vla_transport_name: str | None = None,
        vla_profile: dict | None = None,
        unified_options: Mapping[str, object] | None = None,
        api_key: str | None = None,
        command_routing: Mapping[str, object] | None = None,
        action_model_rap_address: str | None = None,
        action_model_id: str | None = None,
        command_pose_feedback: bool = False,
    ):
        self.address = address or os.environ.get(
            "CEREBELLUM_MOTION_ADDR", "localhost:50055"
        )
        self.timeout_s = float(timeout_s)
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
                "CEREBELLUM_MOTION_VLA_LOG_PATH",
                "/tmp/cerebellum_vla.jsonl",
            )
        )
        self.action_model_rap_address = (action_model_rap_address if action_model_rap_address is not None
            else os.environ.get("CEREBELLUM_ACTION_MODEL_RAP_ADDR", ""))
        self.action_model_id = (action_model_id if action_model_id is not None
            else os.environ.get("CEREBELLUM_ACTION_MODEL_ID", ""))
        self._action_model_rap_client = None
        self._public_history_scope = uuid.uuid4().hex
        self._vla_transport = vla_transport
        # 统一模型服务（wallx-unified）专有参数：policy_mode / flow_init_noise /
        # RTC 三件套等。只有该 transport 用到，旧 transport 一律忽略。
        self.vla_unified_options: dict = dict(unified_options if unified_options is not None else
            json.loads(os.environ.get("CEREBELLUM_ACTION_MODEL_OPTIONS", "{}")))
        # 统一服务鉴权密钥：条目里若填了就传，否则 infer 侧回落到 VLA_API_KEY 环境变量。
        self.vla_api_key: str = str(api_key or "")
        self.vla_transport_name = (
            vla_transport_name
            if vla_transport_name is not None
            else os.environ.get("VLA_TRANSPORT", "harrix-msgpack")
        )
        if vla_profile is not None:
            self.vla_profile = vla_profile
        else:
            raw_profile = os.environ.get("VLA_PROFILE_JSON", "").strip()
            if raw_profile:
                try:
                    parsed_profile = json.loads(raw_profile)
                except ValueError as exc:
                    raise ValueError(
                        f"invalid VLA_PROFILE_JSON: {exc}"
                    ) from exc
                if not isinstance(parsed_profile, dict):
                    raise ValueError("VLA_PROFILE_JSON must be a JSON object")
                self.vla_profile = parsed_profile
            else:
                self.vla_profile = None
        self._vla_log_lock = threading.Lock()
        self._channel = grpc.insecure_channel(
            self.address,
            options=[
                ("grpc.max_send_message_length", 16 * 1024 * 1024),
                ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ],
        )
        self._stub = RapTransport(self._channel, address=self.address,
                                  command_routing=command_routing)
        self._stub.command_pose_feedback = bool(command_pose_feedback)
        self.follow_config = None
        self.vla_rap_pose_frame = None
        raw_frame = os.environ.get("CEREBELLUM_VLA_RAP_POSE_FRAME", "").strip()
        if raw_frame and self.vla_transport_name != "wallx-public-v2":
            try:
                parsed_frame = json.loads(raw_frame)
            except ValueError:
                parsed_frame = None
            if isinstance(parsed_frame, dict):
                self.vla_rap_pose_frame = parsed_frame.get("world_from_vla") or None

    @staticmethod
    def _quat_rotate(quat, vector):
        from .rap_control import inverse, multiply
        return multiply(multiply(quat, [*vector, 0.0]), inverse(quat))[:3]

    @staticmethod
    def _quat_mul(left, right):
        from .rap_control import multiply
        return multiply(left, right)

    @staticmethod
    def _quat_inv(value):
        from .rap_control import inverse
        return inverse(value)

    def _get_action_model_client(self):
        from .action_rap import Client
        lock=self.__dict__.setdefault('_action_model_client_lock',threading.RLock())
        with lock:
            client=getattr(self,'_action_model_rap_client',None)
            if client is None or client.model_id!=self.action_model_id:
                if client is not None:client.close()
                self._action_model_rap_client=Client(self.action_model_rap_address,self.action_model_id)
            return self._action_model_rap_client

    def warmup_action_model(self,timeout_s=10):
        client=self._get_action_model_client()
        metadata=client.warmup(timeout_s, connection_scope=self.address,
            device_runtime_id=lambda: self._stub.describe(min(self.timeout_s, timeout_s)).runtime_id)
        self._refresh_action_model_contract()
        return metadata

    def _refresh_action_model_contract(self):
        client=self._get_action_model_client()
        if client.capability is None:client.describe(min(self.vla_timeout_s,10))
        self.vla_transport_name=client.transport or self.vla_transport_name
        from .action_rap import model_image_policy
        self.action_model_contract = client.action_contract
        self.action_model_image_policy = model_image_policy(client.action_contract)
        embodiment=client.action_contract.get('source_embodiment')
        if embodiment:self.vla_unified_options={**self.vla_unified_options,'embodiment':embodiment}

    def _model_uses_device_binding(self):
        from .action_rap import model_uses_device_binding

        contract = getattr(self, 'action_model_contract', None)
        if contract is not None:
            return model_uses_device_binding(contract)
        # The standalone SDK can still connect directly without model RAP.
        return getattr(self, 'vla_transport_name', None) == 'wallx-public-v2'

    def action_model_binding(self,state=None):
        from .action_binding import bind_observation, bind_state
        if state is not None:
            return bind_observation(self._stub, state, self.timeout_s)
        # Execution and standalone revalidation always refresh device facts.
        binding = self._stub.action_binding(self.timeout_s)
        return bind_state(binding, self.get_model_state())

    def get_model_state(self):
        targets=self._stub.arm_targets(self.timeout_s)
        frame=self._stub._once(self._stub.state.Read,targets,self.timeout_s,max_age_ms=500)
        return observed_state(self._stub,frame,targets)

    def _vla_state_from_world(self, state, profile=None):
        """Feed the EEF policy its training (desktop) frame, not RoboDojo world."""
        from .vla_profile import resolve_profile
        if resolve_profile(profile if profile is not None else self.vla_profile).get('pose_reference') != 'native':
            return state
        if not self.vla_rap_pose_frame or not isinstance(state, Mapping):
            return state
        transformed = dict(state)
        for side in ("left", "right"):
            arm = transformed.get(side)
            frame = self.vla_rap_pose_frame.get(side)
            if not isinstance(arm, Mapping) or not isinstance(frame, Mapping):
                continue
            pose = list(arm.get("end_pose") or [])
            if len(pose) != 7:
                continue
            rot = self._quat_inv(frame["rotation"])
            translation = frame["translation"]
            position = self._quat_rotate(rot, [pose[i] - translation[i] for i in range(3)])
            quaternion = self._quat_mul(rot, pose[3:])
            updated = dict(arm)
            updated["end_pose"] = position + quaternion
            transformed[side] = updated
        return transformed

    def _vla_row_to_world(self, row):
        """Map one 14D EEF row from desktop training frame to RoboDojo world."""
        if not self.vla_rap_pose_frame:
            return list(row)
        from .rap_control import quaternion, rpy
        output = list(row)
        for side, offset in (("left", 0), ("right", 7)):
            frame = self.vla_rap_pose_frame.get(side)
            if not isinstance(frame, Mapping):
                continue
            values = row[offset:offset + 7]
            position = self._quat_rotate(
                frame["rotation"], values[:3]
            )
            position = [position[i] + frame["translation"][i] for i in range(3)]
            orientation = self._quat_mul(frame["rotation"], quaternion(values[3:6]))
            output[offset:offset + 7] = (
                position + rpy(orientation) + [min(1.0, max(0.0, float(values[6])))]
            )
        return output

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
            "replay_running": bool(response.replay_running),
            "replay_sample_count": int(response.replay_sample_count),
            "replay_earliest_timestamp_unix_ms": int(
                response.replay_earliest_timestamp_unix_ms
            ),
            "replay_latest_timestamp_unix_ms": int(
                response.replay_latest_timestamp_unix_ms
            ),
            "error": response.error,
        }

    def get_state(self) -> dict:
        response = self._stub.GetState(
            pb.GetStateRequest(),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _state_dict(response)

    def get_obs(self, *, decode: bool = False,
                rgb_only: bool | None = None) -> dict:
        """Read the RGB views (and, optionally, head depth) without moving.

        Encoded JPEG/compressedDepth bytes are returned by default so the core
        client remains grpc/protobuf-only. Pass ``decode=True`` to receive RGB
        uint8 and depth uint16 NumPy arrays (requires the ``vision`` extra).

        ``rgb_only`` 默认 **True**（2026-09-17）：VLA 模型侧与实际消费方都不使用
        深度——`vla.py build_observation` 的线包只有 ``state`` / ``views`` /
        指令，`build_observation` 里 depth 出现 0 次；`platform/motion_loop.py`
        只取 ``observation["rgb_paths"]``；`platform/memory_lane.py:180-181`
        亦注明"no snapshot consumer needs the depth channel"。
        取深度不是"多一张图"那么便宜：motion 侧 `include_depth=True` 会让
        `camera_hub` 按**四路对齐**等 depth（100ms 容差），depth 缺/慢时整包回落
        **SDK 取图**；并且每拍还会落一张 `obs-*-depth.png` 产物。
        需要全量（含深度）时显式传 ``rgb_only=False``，或设
        ``CEREBELLUM_ROBOT_OBS_DEPTH=1``（一键回退，下一次取图生效）。
        """
        if rgb_only is None:
            raw = os.environ.get(
                "CEREBELLUM_ROBOT_OBS_DEPTH", "").strip().lower()
            rgb_only = raw not in ("1", "true", "yes", "on")
        response = self._stub.GetObs(
            pb.GetObsRequest(rgb_only=bool(rgb_only)),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _observation_dict(response, decode=decode)

    def get_replay_status(self) -> dict:
        response = self._stub.GetReplayStatus(
            pb.GetReplayStatusRequest(),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _replay_status_dict(response)

    def start_replay(
        self,
        *,
        window_s: float = 0.0,
        sample_hz: float = 0.0,
        clear_buffer: bool = False,
    ) -> dict:
        response = self._stub.StartReplay(
            pb.StartReplayRequest(
                window_s=float(window_s),
                sample_hz=float(sample_hz),
                clear_buffer=bool(clear_buffer),
            ),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _replay_status_dict(response)

    def stop_replay(self, *, clear_buffer: bool = False) -> dict:
        response = self._stub.StopReplay(
            pb.StopReplayRequest(clear_buffer=bool(clear_buffer)),
            timeout=max(self.timeout_s, 45.0),
            metadata=self.metadata,
        )
        return _replay_status_dict(response)

    def stream_state(self, rate_hz: float = 5.0, *, timeout_s=None) -> Iterator[dict]:
        responses = self._stub.StreamState(
            pb.StreamStateRequest(rate_hz=float(rate_hz)),
            metadata=self.metadata,
            timeout=timeout_s,
        )
        try:
            for response in responses:
                yield _state_dict(response)
        finally:
            responses.close()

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

    @staticmethod
    def _resolve_views(
        views,
        observation_provider,
        motion_observation=None,
    ) -> Mapping[str, object]:
        """三路视图的解析顺序（M2 2026-09-17：**全系统只有一个相机订阅点**）。

        1. 调用方显式给的 `views`；
        2. 调用方显式给的 `observation_provider`（平台通常传这个）；
        3. **本工具集自己的 motion GetObs 客户端**（`motion_observation`）——
           默认路径。motion 的 `camera_hub` 是全系统唯一的 ROS2 相机订阅点，
           其余消费者一律做它的客户端；
        4. 都没有时给出明确错误（不静默换成第二份 ROS2 订阅）。

        历史上第 3 步是"自己建一个 ROS2 节点订三路话题"（`Ros2CameraProvider`），
        于是系统里有两份互相独立的相机订阅实现——换机器要对两遍配置。现在默认
        走 motion；`Ros2CameraProvider` 退为**显式注入**的退路（本地 ROS2 直连场景）。
        """
        source = views if views is not None else observation_provider
        if source is None and motion_observation is not None:
            try:
                observation = motion_observation() or {}
            except Exception as exc:
                raise VLAInferenceError(
                    "motion GetObs 取图失败；请显式传 views 或 observation_provider："
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            error = observation.get("error") if isinstance(observation, Mapping) else None
            if error:
                raise VLAInferenceError(f"motion GetObs 报错：{error}")
            rgb = observation.get("rgb") if isinstance(observation, Mapping) else None
            if not isinstance(rgb, Mapping) or not rgb:
                raise VLAInferenceError(
                    "motion GetObs 没有返回三路 RGB 视图")
            return {str(key): value for key, value in rgb.items()}
        if source is None:
            raise VLAInferenceError(
                "没有相机来源：请传 views / observation_provider，"
                "或使用带 motion 观测的客户端")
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
        instruction: str,
        views: Mapping[str, object] | Callable[[], Mapping[str, object]] | None = None,
        *,
        observation_provider=None,
        state: Mapping[str, object] | None = None,
        vla_uri: str | None = None,
        request_id: str | None = None,
        timeout_s: float | None = None,
        image_quality: int | None = None,
        skip_first_step: bool = True,
        max_action_steps: int = 256,
        task: str | None = None,
        prompt_variant: str | None = None,
        vla_profile: dict | None = None,
        use_rtc: bool = False,
        rtc: Mapping[str, object] | None = None,
        cancel_check: Callable[[], str | None] | None = None,
        isolated_connection: bool = False,
        connection_scope: str = "",
    ) -> dict:
        """Send one VLA request and return a validated VLA 14D action chunk.

        ``cancel_check`` 透传到内建 WebSocket 传输：使在飞推理（最长阻塞
        timeout_s）可以被平台停止/接管/悬停哨兵即刻抢占，而不必等超时。"""
        from .vla import (
            VLAProtocolError,
            VLARequestPreempted,
            infer_action_chunk,
        )

        request_id = request_id or str(uuid.uuid4())
        try:
            resolved_views = self._resolve_views(
                views, observation_provider,
                # 默认相机来源 = 本客户端的 motion GetObs（全系统唯一订阅点的客户端）。
                # 注意 `get_obs()` 返回的是 `{"rgb": {...}, "depth": ..., ...}`，
                # `_resolve_views` 会取其中的 `rgb`。
                motion_observation=self.get_obs)
            resolved_state = state if state is not None else self.get_state()
            if getattr(self,'action_model_rap_address','') and getattr(self,'action_model_id',''):
                self._refresh_action_model_contract()
            bound_model = self._model_uses_device_binding()
            if bound_model:
                from .action_binding import PairedState
                try:binding=self.action_model_binding(resolved_state)
                except ValueError:
                    if isinstance(resolved_state, PairedState):
                        raise  # Keep the selected images and state together.
                    # A legacy UI state projection may omit the body/tool
                    # reference. Read its complete RAP sample, never guess it.
                    resolved_state=self.get_model_state()
                    binding=self.action_model_binding(resolved_state)
                resolved_state = {**resolved_state, "_action_rap_binding": binding}
            else:
                resolved_state = self._vla_state_from_world(resolved_state,
                    vla_profile if vla_profile is not None else self.vla_profile)
            infer = infer_action_chunk
            if getattr(self,"action_model_rap_address","") and getattr(self,"action_model_id",""):
                infer = self._get_action_model_client().infer
            source_options = self.vla_unified_options
            if bound_model and infer is infer_action_chunk:
                from functools import partial
                from .public_model_profiles import infer_bound_public
                infer = partial(infer_bound_public, infer_action_chunk, binding=binding)
            result = infer(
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
                task=task,
                prompt_variant=prompt_variant,
                transport=self._vla_transport,
                transport_name=self.vla_transport_name,
                profile=(
                    vla_profile if vla_profile is not None else self.vla_profile
                ),
                use_rtc=use_rtc,
                rtc_mode=str(
                    (rtc or {}).get("mode")
                    or (rtc or {}).get("rtc_mode")
                    or "inference_time"
                ),
                prev_action_chunk=(
                    None if rtc is None else rtc.get("prev_action_chunk")
                ),
                inference_delay=(
                    None if rtc is None else rtc.get("inference_delay")
                ),
                s_model=None if rtc is None else rtc.get("s_model"),
                execute_horizon=(
                    None if rtc is None else rtc.get("execute_horizon")
                ),
                num_flow_steps=(
                    None if rtc is None else rtc.get("num_flow_steps")
                ),
                predict_action_offset=(
                    1 if rtc is None or rtc.get("predict_action_offset") is None
                    else int(rtc["predict_action_offset"])
                ),
                max_inference_delay=(
                    30 if rtc is None or rtc.get("max_inference_delay") is None
                    else int(rtc["max_inference_delay"])
                ),
                cancel_check=cancel_check,
                unified_options=source_options,
                api_key=self.vla_api_key or None,
                public_history_scope=getattr(self, "_public_history_scope", ""),
                connection_scope=(connection_scope or self.address
                                  if self.vla_transport_name == "wallx-public-v2" or infer is not infer_action_chunk
                                  else connection_scope),
                isolated_connection=isolated_connection,
            )
        except VLARequestPreempted:
            # 平台抢占：不是推理故障——不记 vla_inference_error、不二次包装，
            # 原样上浮给 infer_and_execute 折算成 preempted 结果。
            raise
        except Exception as exc:
            error_result = getattr(exc, "result", {}) or {}
            error_result = {
                **error_result,
                "ok": False,
                "request_id": request_id,
                "task": task,
                "instruction": instruction,
                "prompt_variant": prompt_variant,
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

        if bound_model:
            prediction = result.get('prediction') or {}
            self.bind_model_prediction(prediction, binding=binding, source_embodiment=result.get('source_embodiment'))
        log_kwargs = dict(
            request_id=result["request_id"],
            task=result.get("task"),
            instruction=result["instruction"],
            prompt_variant=result.get("prompt_variant"),
            uri=result["uri"],
            roundtrip_ms=result["roundtrip_ms"],
            action_count=result["action_count"],
            state=result["state"],
            views=result["views"],
            metadata=result["metadata"],
            server_timing=result["server_timing"],
            transport_timing=result.get("transport_timing"),
            rtc_validation=result.get("rtc_validation"),
            actions=result["actions"],
        )
        if result.get("transport") == "wallx-public-v2":
            log_kwargs.update(source_embodiment=result.get("source_embodiment")
                              or (result.get("response") or {}).get("embodiment"),
                              image_preparation=result.get("image_preparation"))
            if result.get("embodiment_mapping"):
                log_kwargs["embodiment_mapping"] = result["embodiment_mapping"]
        if (
            use_rtc
            and getattr(self._write_vla_log, "__func__", None)
            is RobotRpc._write_vla_log
        ):
            _VLA_LOG_POOL.submit(self._write_vla_log, "vla_inference", **log_kwargs)
        else:
            self._write_vla_log("vla_inference", **log_kwargs)
        return result

    def infer_action_chunk(
        self,
        instruction: str,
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
        instruction: str,
        views: Mapping[str, object] | Callable[[], Mapping[str, object]] | None = None,
        *,
        observation_provider=None,
        state: Mapping[str, object] | None = None,
        vla_uri: str | None = None,
        vla_request_id: str | None = None,
        request_id: str | None = None,
        vla_timeout_s: float | None = None,
        image_quality: int | None = None,
        skip_first_step: bool = True,
        max_action_steps: int = 256,
        control_dt_s: float = 0.0,
        interpolation: int = 0,
        interpolation_mode: str = "",
        record: bool = False,
        bag_name: str = "",
        topic_name: str = "vla_infer_execute",
        correlation_id: str = "",
        collection_id: str = "",
        task_id: str = "",
        data_id: str = "",
        task: str | None = None,
        prompt_variant: str | None = None,
        preempt_check: Callable[[], str | None] | None = None,
        preempt_poll_s: float = 0.05,
        pause_check: Callable[[], bool] | None = None,
        vla_profile: dict | None = None,
        use_rtc: bool = False,
    ) -> dict:
        """Infer one action chunk and execute it.

        ``preempt_check`` is a lightweight in-run guard driven by the platform
        motion loop.  A non-empty reason discards an action chunk that became
        stale during inference, or cancels only the in-flight
        ``ExecuteActionChunk`` RPC while the chunk streams.  Reasons are an
        instruction hot-swap (§4.2 correction / step advance) or a terminal
        judge verdict (stop sentinel) — both supersede the chunk in hand.
        This deliberately does not use the service-wide ``SafeStop`` path.
        """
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
            from .vla import VLARequestPreempted as _VLAPreempted

            try:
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
                    task=task,
                    prompt_variant=prompt_variant,
                    vla_profile=vla_profile,
                    use_rtc=use_rtc,
                    # 平台哨兵在推理等待期（最长 timeout_s）可即时刻断——
                    # /terminate、接管、人工悬停不再被在飞推理拖住。
                    cancel_check=preempt_check,
                )
            except _VLAPreempted as exc:
                reason = str(exc.preempt_reason or exc)
                self._write_vla_log(
                    "vla_action_chunk_preempted",
                    request_id=action_request_id,
                    vla_request_id=inference_request_id,
                    instruction=instruction,
                    phase="inference",
                    reason=reason,
                    execution_started=False,
                )
                motion = self._preempted_action_result(
                    request_id=action_request_id,
                    requested_steps=0,
                    reason=reason,
                    execution_started=False,
                )
                return {
                    "ok": bool(motion["ok"]),
                    "request_id": action_request_id,
                    "instruction": instruction,
                    "correlation_id": correlation_id,
                    "vla": {
                        "request_id": inference_request_id,
                        "instruction": instruction,
                        "preempted": True,
                        "preempt_reason": reason,
                    },
                    "motion": motion,
                    "record": None,
                }
            execution_actions = inference["actions"]
            from . import action_public
            synchronous_public = not use_rtc and inference.get("transport") == action_public.TRANSPORT
            if synchronous_public:
                binding = getattr(self, "_model_execution_binding", None) or {}
                execution_actions = action_public.synchronous_execution_rows(execution_actions, binding)
            preempt_reason = preempt_check() if preempt_check is not None else None
            if preempt_reason:
                motion = self._preempted_action_result(
                    request_id=action_request_id,
                    requested_steps=len(execution_actions),
                    reason=str(preempt_reason),
                    execution_started=False,
                )
                self._write_vla_log(
                    "vla_action_chunk_preempted",
                    request_id=action_request_id,
                    vla_request_id=inference_request_id,
                    instruction=instruction,
                    reason=str(preempt_reason),
                    execution_started=False,
                )
            elif record:
                try:
                    record_started = self.start_record(
                        bag_name,
                        topic_name,
                        instruction=instruction,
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
            if not preempt_reason:
                motion = self.execute_action_chunk(
                    execution_actions,
                    skip_endpoint_convergence=None if synchronous_public else True,
                    background_recording=True,
                    instruction=instruction,
                    request_id=action_request_id,
                    control_dt_s=control_dt_s,
                    interpolation=interpolation,
                    interpolation_mode=interpolation_mode,
                    preempt_check=preempt_check,
                    preempt_poll_s=preempt_poll_s,
                    pause_check=pause_check,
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
            execution_action_count=len(execution_actions),
            completion=motion.get('completion'), convergence_checked=motion.get('convergence_checked'),
            executed_steps=motion["executed_steps"],
            motion_elapsed_ms=motion["elapsed_ms"],
            rap_execution_timing=motion.get("rap_execution_timing"),
            first_command_unix_ms=motion.get("first_command_unix_ms"),
            last_command_unix_ms=motion.get("last_command_unix_ms"),
            bag_name=record_started["bag_name"] if record_started else "",
            record_status=(
                record_stopped["status"]["status_name"]
                if record_stopped is not None
                else ""
            ),
            final_state_error=motion.get("final_state_error"),
            preempted=bool(motion.get("preempted")),
            preempt_reason=motion.get("preempt_reason"),
        )
        return result

    def execute_prepared_chunk(
        self,
        actions: Iterable[Sequence[float]],
        *,
        instruction: str,
        request_id: str | None = None,
        vla_request_id: str | None = None,
        max_action_steps: int = 256,
        control_dt_s: float = 0.0,
        interpolation: int = 0,
        interpolation_mode: str = "",
        preempt_check: Callable[[], str | None] | None = None,
        preempt_poll_s: float = 0.05,
        pause_check: Callable[[], bool] | None = None,
    ) -> dict:
        """Execute a previously-prefetched action chunk (RTC overlap path).

        Mirrors the post-inference section of ``infer_and_execute`` (pre-execute
        preempt gate + execution): a chunk inferred moments ago by a prefetch
        worker is executed exactly as inferred. No per-chunk recording.
        Returns ``{"motion": ...}``.
        """
        action_request_id = (request_id or str(uuid.uuid4())).strip()
        if not action_request_id or len(action_request_id) > 128:
            raise RobotRpcError("request_id must contain 1..128 characters")
        inference_request_id = (vla_request_id or f"{action_request_id}-vla")
        execution_actions = [list(action) for action in actions]
        if len(execution_actions) > int(max_action_steps):
            execution_actions = execution_actions[: int(max_action_steps)]
        if not execution_actions:
            raise RobotRpcError("prepared action chunk is empty")
        # chunk 裁剪（对齐丢弃）已整链移除（2026-09-10）：预取 chunk 同样原样执行。
        preempt_reason = preempt_check() if preempt_check is not None else None
        if preempt_reason:
            motion = self._preempted_action_result(
                request_id=action_request_id,
                requested_steps=len(execution_actions),
                reason=str(preempt_reason),
                execution_started=False,
            )
            self._write_vla_log(
                "vla_action_chunk_preempted",
                request_id=action_request_id,
                vla_request_id=inference_request_id,
                instruction=instruction,
                reason=str(preempt_reason),
                execution_started=False,
            )
        else:
            motion = self.execute_action_chunk(
                execution_actions,
                background_recording=True,
                instruction=instruction,
                request_id=action_request_id,
                control_dt_s=control_dt_s,
                interpolation=interpolation,
                interpolation_mode=interpolation_mode,
                preempt_check=preempt_check,
                preempt_poll_s=preempt_poll_s,
                pause_check=pause_check,
            )
        self._write_vla_log(
            "vla_execute_end",
            request_id=action_request_id,
            vla_request_id=inference_request_id,
            instruction=instruction,
            prepared=True,
            executed_steps=motion["executed_steps"],
            motion_elapsed_ms=motion["elapsed_ms"],
            rap_execution_timing=motion.get("rap_execution_timing"),
            first_command_unix_ms=motion.get("first_command_unix_ms"),
            last_command_unix_ms=motion.get("last_command_unix_ms"),
            preempted=bool(motion.get("preempted")),
            preempt_reason=motion.get("preempt_reason"),
        )
        return {"motion": motion}

    def _preempted_action_result(
        self,
        *,
        request_id: str,
        requested_steps: int,
        reason: str,
        execution_started: bool,
        final_state: Mapping[str, object] | None = None,
        idle_confirmed: bool = True,
    ) -> dict:
        return {
            "ok": False,
            "request_id": request_id,
            "requested_steps": int(requested_steps),
            # A cancelled unary RPC intentionally has no server response, so
            # the exact partial command count is unavailable to the client.
            "interpolated_steps": None,
            "executed_steps": None,
            "elapsed_ms": None,
            "deduplicated": False,
            "stop_reason": reason,
            "error": "",
            # Cancelled unary RPC carries no server receipt; the real prefix
            # window only exists in the motion-side trajectory (F3.5 archive).
            "first_command_unix_ms": 0,
            "last_command_unix_ms": 0,
            "final_state": dict(final_state or self.get_state()),
            "preempted": True,
            "preempt_reason": reason,
            "execution_started": bool(execution_started),
            "idle_confirmed": bool(idle_confirmed),
        }

    def _execution_trajectory_capabilities(self, capabilities=None):
        if capabilities is None:
            capabilities = self._stub.describe(self.timeout_s).capabilities
        caps = {c.instance_id: c for c in capabilities if c.capability == 'follow_trajectory'}
        resolver = getattr(self._stub, '_tx_target', None)
        arms = getattr(self._stub, 'arm_targets', None)
        targets = ([resolver(ref).instance_id for ref in arms()]
                   if callable(resolver) and callable(arms)
                   else ['slave_left', 'slave_right'])
        return [caps.get(target) for target in targets]

    def rtc_minimum_control_dt_s(self):
        """Strictest declared command interval across the selected execution arms."""
        values = []
        for cap in self._execution_trajectory_capabilities():
            if cap is None:
                continue
            semantics = {**MessageToDict(cap.definition.semantics),
                         **(MessageToDict(cap.parameters) if hasattr(cap, "parameters") else {})}
            value = semantics.get('rtc_minimum_control_dt_s')
            if value is not None:
                if isinstance(value, bool) or not math.isfinite(float(value)) or float(value) <= 0:
                    raise ValueError('invalid declared RTC command interval')
                values.append(float(value))
        return max(values, default=0.005)

    def supports_action_pause(self) -> bool:
        caps = self._execution_trajectory_capabilities()
        return bool(caps) and all(cap is not None and
            MessageToDict(cap.definition.semantics).get('pausable', False) for cap in caps)

    def supports_continuous_rtc(self) -> bool:
        """Continuous RTC requires the dense prefix contract on every frame.

        RoboDojo simulator exposes absolute move_eef (no follow_trajectory
        frames), so the RTC chunk target builder would emit ``slave_left`` and
        the runtime rejects it with ``unknown capability``.  More importantly,
        a runtime that only declares FollowTrajectory but not the dense
        origin/prefix/load contract would replay already-published commands.
        Callers therefore fall back to serial ExecuteAction before any motion
        unless every FollowTrajectory capability negotiated density.
        """
        caps = self._execution_trajectory_capabilities()
        self.rtc_row_tick_limit = 0
        if not caps or any(cap is None for cap in caps):
            return False
        for cap in caps:
            contract = MessageToDict(cap.definition.semantics).get("dense_rtc")
            if (not isinstance(contract, dict)
                    or int(contract.get("version", 0) or 0) < 1
                    or contract.get("prefix_unit", "control_ticks") != "control_ticks"):
                return False
        limits = []
        for cap in caps:
            schema = MessageToDict(cap.definition.input).get('properties', {})
            limit = schema.get('rtc_row_ticks', {}).get('items', {}).get('maximum')
            if (MessageToDict(cap.definition.semantics)['dense_rtc'].get('row_ticks')
                    != 'explicit_per_model_interval' or not isinstance(limit, (int, float))
                    or not 1 <= limit <= 256 or int(limit) != limit):
                break
            limits.append(int(limit))
        if len(limits) == len(caps):
            self.rtc_row_tick_limit = min(limits)
        return True

    def env_read(self, method: str, timeout: float | None = None) -> dict:
        """Read the declared environment through this client's pinned transport."""
        return self._stub.env_read(method, timeout=self.timeout_s if timeout is None else timeout)

    def set_simulation_time_scale(self, scale):
        """Use a declared simulation action; never reinterpret arm command dt."""
        description = self._stub.describe(self.timeout_s)
        worlds = [d.instance_id for d in description.devices if d.type == 'simulation']
        if len(worlds) != 1:
            raise ValueError('execution source is not a declared simulation')
        world = worlds[0]
        if not any(c.instance_id == world and c.capability == 'set_time_scale'
                   and c.definition.kind == 'action' for c in description.capabilities):
            raise ValueError('simulation does not declare set_time_scale')
        terminal, _, _ = self._stub.execute([{'instance_id': world,
            'capability': 'set_time_scale', 'action': {'time_scale': scale}}], timeout=self.motion_timeout_s)
        if terminal.status != 'succeeded':
            raise RuntimeError(terminal.error or 'simulation pacing update failed')
        self._stub._simulation_time_scale = scale
        return terminal

    def drain_rtc_chunk_windows(self, session_id: str) -> list[dict]:
        native = getattr(self._stub, "drain_rtc_chunk_windows", None)
        if callable(native):
            return native(session_id)
        return []

    def rtc_published_cursor(self, session_id, request_id):
        if isinstance(self._stub, RapTransport):
            return self._stub.rtc_published_cursor(session_id, request_id)
        return None

    def wait_rtc_progress(self, session_id, sequence, published):
        if isinstance(self._stub, RapTransport):
            return self._stub.get_rtc_state(session_id, progress_after=(sequence, published))
        return self.get_rtc_state(session_id)

    def get_rtc_state(
        self, session_id: str, *, observation_timestamp_unix_ms: int = 0,
    ) -> dict:
        native = getattr(self._stub, "get_rtc_state", None)
        if callable(native):
            return native(
                session_id,
                observation_timestamp_unix_ms=int(observation_timestamp_unix_ms),
            )
        return _rtc_stream_dict(self._stub.GetRtcState(
            pb.GetRtcStateRequest(
                session_id=session_id,
                observation_timestamp_unix_ms=int(observation_timestamp_unix_ms),
            ),
            timeout=min(self.motion_timeout_s, 2.0), metadata=self.metadata,
        ))

    def submit_rtc_chunk(
        self, actions: Iterable[Sequence[float]], *, session_id: str,
        request_id: str, instruction: str, anchor: Sequence[float],
        control_dt_s: float, interpolation: int, first_chunk: bool,
        source_request_id: str = "", origin_published_steps: int = 0,
        prefix_steps: int = 0, row_ticks: Sequence[int] | None = None,
    ) -> dict:
        rows = list(actions)
        # The native Write stream pins its capability bindings on admission.
        # Re-reading the entire Describe before every replacement consumes the
        # very prefix being replaced. Refresh on each new/cold session; a rebind
        # within a stream is still rejected by the stream's wire digest.
        cached = getattr(self, '_rtc_description', None)
        if first_chunk or cached is None or cached[0] != session_id:
            cached = (session_id, self._stub.describe(self.timeout_s))
            self._rtc_description = cached
        caps = cached[1].capabilities
        try:
            prepared, pose_reference = self._prepare_model_trajectory_rows(
                [*rows, list(anchor)], caps, request_id, anchor_index=len(rows))
        except ValueError as exc:
            raise RtcChunkPreparationError(str(exc)) from exc
        rows, anchor = prepared[:-1], prepared[-1]
        native_options = ({'cmd_frame': pose_reference} if pose_reference != 'native' else {})
        if row_ticks is not None:
            native_options['row_ticks'] = row_ticks
        native = getattr(self._stub, "submit_rtc_chunk", None)
        if callable(native):
            return native(
                rows, session_id=session_id, request_id=request_id,
                instruction=instruction, anchor=anchor,
                control_dt_s=control_dt_s, interpolation=interpolation,
                first_chunk=first_chunk, source_request_id=source_request_id,
                origin_published_steps=origin_published_steps,
                prefix_steps=prefix_steps, **native_options,
            )
        if row_ticks is not None:
            raise ValueError("explicit RTC row ticks require the negotiated RAP transport")
        request = pb.SubmitRtcChunkRequest(
            session_id=session_id, request_id=request_id, instruction=instruction,
            anchor=list(anchor), control_dt_s=control_dt_s,
            interpolation=interpolation, interpolation_mode="linear",
            first_chunk=first_chunk, source_request_id=source_request_id,
            origin_published_steps=origin_published_steps, prefix_steps=prefix_steps,
        )
        request.steps.extend(pb.ActionStep(values=list(row)) for row in rows)
        return _rtc_stream_dict(self._stub.SubmitRtcChunk(
            request, timeout=min(self.motion_timeout_s, 3.0), metadata=self.metadata,
        ))

    def finish_rtc_stream(self, session_id: str, *, drain: bool = False) -> dict:
        native = getattr(self._stub, "finish_rtc_stream", None)
        if callable(native):
            return native(session_id, drain=drain)
        return _rtc_stream_dict(self._stub.FinishRtcStream(
            pb.FinishRtcStreamRequest(
                session_id=session_id, request_id=str(uuid.uuid4()), drain=drain,
            ),
            timeout=min(self.motion_timeout_s, 10.0), metadata=self.metadata,
        ))

    def bind_model_prediction(self, prediction, *, binding=None, source_embodiment=None):
        """Use the prediction's frozen observation and model units on the execution client."""
        self._model_execution_binding = prediction.get('execution_binding') or binding
        self._model_prediction_gripper_range = prediction.get('gripper_range')
        self._model_wire_embodiment = source_embodiment or prediction.get('source_embodiment')

    def _prepare_model_trajectory_rows(self, actions, caps, request_id=None, *, anchor_index=None):
        """Apply the checkpoint frame and gripper contract equally to finite and RTC rows.

        Work on copies so the model prefix history retains its native units.
        """
        rows = [[None if v is None else float(v) for v in row] for row in actions]
        if self._model_uses_device_binding():
            from .action_binding import robot_actions, source_embodiment
            binding=self.action_model_binding()
            frozen=getattr(self,'_model_execution_binding',None)
            if frozen is not None and frozen!=binding:
                raise ValueError('RAP body/tool/episode binding changed after model inference')
            frames={arm['cmd_frame'] for arm in binding['arms'].values()}
            if len(frames)!=1:raise ValueError("RAP pair requires a common command-frame selection")
            embodiment = source_embodiment(self.vla_unified_options.get('embodiment'), binding)
            wire = getattr(self, '_model_wire_embodiment', None)
            if wire and wire != embodiment:
                if wire not in binding.get('compatible_embodiments', ()):
                    raise ValueError('prediction uses an undeclared device/model conversion')
                embodiment = wire
            bounds = getattr(self, '_model_prediction_gripper_range', None)
            if bounds is None:
                # Direct SDK execution has no RAP prediction contract.
                from .action_public import GRIPPER_MAX
                bounds = [0, GRIPPER_MAX[embodiment]]
            if wire and binding.get('compatible_embodiments'):
                from .action_public import GRIPPER_MAX
                if bounds != [0, GRIPPER_MAX[wire]]:
                    raise ValueError('prediction gripper range differs from negotiated model profile')
            if (not isinstance(bounds, (tuple, list)) or len(bounds) != 2 or bounds[0] != 0
                    or isinstance(bounds[1], bool) or not isinstance(bounds[1], (int, float))
                    or not math.isfinite(bounds[1]) or bounds[1] <= 0):
                raise ValueError('model RAP prediction must declare a valid opening range')
            return (robot_actions(rows, binding, bounds[1], anchor_index=anchor_index, embodiment=embodiment),
                    next(iter(frames)) or 'native')
        from .vla_profile import resolve_profile
        model_profile = resolve_profile(self.vla_profile)
        pose_reference = model_profile['pose_reference']
        if pose_reference != 'native':
            # Frame is part of the model contract. Require every selected arm's
            # trajectory schema to accept it before constructing any Write.
            for index, ref in enumerate(self._stub.arm_targets()):
                device = self._stub._tx_target(ref).instance_id
                cap = next((c for c in caps if c.instance_id == device
                            and c.capability == 'follow_trajectory'), None)
                schema = MessageToDict(cap.definition.input) if cap else {}
                frames = schema.get('properties', {}).get('cmd_frame', {}).get('enum', [])
                parameters = MessageToDict(cap.parameters) if cap and hasattr(cap, 'parameters') else {}
                if (pose_reference not in frames or
                        parameters.get('policy_init_ee_pose_supported') is False):
                    raise ValueError(f'{device}: trajectory does not declare model frame {pose_reference}')
                if model_profile['gripper_convention'] == 'native':
                    semantics = {**MessageToDict(cap.definition.semantics), **parameters}
                    normalized = ('official normalized gripper target: 0 closed, 1 open; '
                                  'the official action manager maps it to its raw joint range')
                    if (semantics.get('gripper_normalization') == normalized
                            and (semantics.get('gripper_closed') != 0
                                 or not isinstance(semantics.get('gripper_open'), (int, float))
                                 or semantics['gripper_open'] <= 0)):
                        raise ValueError(f'{device}: normalized gripper conversion requires feedback bounds')
                    if (semantics.get('gripper_normalization') != normalized and
                            (not isinstance(semantics.get('gripper_closed'), (int, float))
                             or not isinstance(semantics.get('gripper_open'), (int, float))
                             or semantics['gripper_open'] <= semantics['gripper_closed'])):
                        raise ValueError(f'{device}: native gripper conversion requires declared bounds')
                    calibration = model_profile['gripper_calibration']
                    if calibration is None:
                        raise ValueError('native model gripper requires explicit checkpoint calibration')
                    from .model_gripper import native_to_normalized
                    arm = calibration['arms'][index]
                    for row_index, row in enumerate(rows):
                        raw = row[index*7+6]
                        converted = native_to_normalized(raw, arm)
                        if calibration.get('out_of_range', 'reject') == 'saturate':
                            if not math.isfinite(converted):
                                raise ValueError('model gripper must be finite')
                            bounded = min(1.0, max(0.0, converted))
                            if bounded != converted:
                                self._write_vla_log('vla_gripper_saturation',
                                    request_id=request_id, arm=device, row=row_index,
                                    source_value=raw, normalized_value=converted,
                                    target_value=bounded, calibration=arm,
                                    policy='saturate')
                            converted = bounded
                        row[index*7+6] = converted
        return rows, pose_reference

    def execute_action_chunk(
        self, actions, *, instruction="", request_id=None, control_dt_s=0.0,
        interpolation=0, interpolation_mode="", skip_endpoint_convergence=True,
        lease_token=None, preempt_check=None, preempt_poll_s=0.05, pause_check=None,
        background_recording=False,
    ) -> dict:
        """Send a finite chunk. None negotiates endpoint convergence for synchronous predictions."""
        rows = [[None if v is None else float(v) for v in row] for row in actions]
        action = {"steps": rows, "control_dt_s": control_dt_s or .01,
                  "interpolation": interpolation or 1,
                  "interpolation_mode": interpolation_mode or "linear",
                  "completion": "commands_sent" if skip_endpoint_convergence else "target_reached"}
        from .rap_transport import trajectory_targets
        from .rap_connection import dictionary as wire_dictionary

        def native_event(event):
            if (getattr(self, 'vla_log_path', None) and event.HasField('native_wire')
                    and event.native_wire.fields):
                self._write_vla_log('native_wire_event', request_id=event.action.request_id,
                    native_wire=wire_dictionary(event.native_wire))
        options = dict(request_id=request_id, timeout=self.motion_timeout_s,
            preempt_check=preempt_check, pause_check=pause_check, poll_s=preempt_poll_s)
        follow_path = os.environ.get("RAP_FOLLOW_CONFIG")
        follow = self.follow_config or (json.loads(Path(follow_path).read_text()) if follow_path else None)
        caps = self._stub.describe(self.timeout_s).capabilities
        rows, pose_reference = self._prepare_model_trajectory_rows(rows, caps, request_id)
        action['steps'] = rows
        if pose_reference != 'native':
            action['cmd_frame'] = pose_reference
        move_eef = {(c.instance_id, c.capability) for c in caps
                    if c.capability == "move_eef"
                    and (c.definition.profile or "").startswith("rap://robodojo/move-eef")}
        absolute_pose = ({("left", "move_eef"), ("right", "move_eef")} <= move_eef)
        from .motion_bridge import serial_pose_adapter, supports_trajectory_arrival
        native_description=getattr(self._stub,'_native_description',None)
        public=MessageToDict(native_description,preserving_proto_field_name=True) if native_description is not None else {}
        descriptor = {'protocol_version': public.get('protocol_version'),
                      'rap_devices': public.get('devices', []), 'rap_capabilities': public.get('capabilities', [])}
        serial = serial_pose_adapter(descriptor)
        if skip_endpoint_convergence is None:
            # Synchronous inference waits for measured arrival when both bound
            # trajectory controllers declare that terminal completion.
            action['completion'] = 'target_reached' if supports_trajectory_arrival(descriptor) else 'commands_sent'
        absolute_pose = absolute_pose or serial is not None
        native = all(t.instance_id in ("left", "right") for t in self._stub.arm_targets())
        if not absolute_pose and pose_reference == 'native':
            rows = _clamp_follow_grippers(rows, caps)
        if absolute_pose and self.vla_rap_pose_frame:
            rows = [self._vla_row_to_world(row) for row in rows]
        if serial:
            if interpolation not in (0,1):
                raise ValueError('serial pose execution preserves native intervals and does not support row interpolation')
            if not rows or any(len(row)!=14 or any(v is None for v in row) for row in rows):
                raise ValueError('serial pose execution requires nonempty complete dual-arm rows')
            from .rap_control import quaternion
            from .action_public import ROBODOJO_ARX5
            binding = self.action_model_binding() if self._model_uses_device_binding() else {}
            paced_track = binding.get('feedback_paced_track') and binding.get('model_embodiment') == ROBODOJO_ARX5
            batches=[]
            for row in rows:
                targets=[]
                for index,cap in enumerate(serial['targets']):
                    values=row[index*7:index*7+7]
                    definition=cap['definition'];fields=definition['input']['properties']
                    semantics={**definition.get('semantics',{}),**cap.get('parameters',{})}
                    command=dict(target_pose=values[:3]+quaternion(values[3:6]),gripper=values[6],completion='commands_sent')
                    if 'track' in fields.get('mode',{}).get('enum',[]) and semantics.get('track_completion')=='commands_sent':
                        command['mode']='track'
                        if paced_track:
                            command['completion']='target_reached'
                        if 'stop_on_tracking_loss' in fields:
                            command['stop_on_tracking_loss'] = True
                    if pose_reference in fields.get('cmd_frame',{}).get('enum',[]):
                        command['cmd_frame']=pose_reference
                    targets.append(dict(instance_id=cap['instance_id'],capability=cap['capability'],action=command))
                batches.append(targets)
            # Ordered inputs on one real RAP operation preserve recording,
            # cancellation and per-row completion. No trajectory/RTC alias.
            if follow:
                from .rap_control import mirror
                elapsed, absolute_executed = 0., 0
                for index, batch in enumerate(batches):
                    row_options = dict(options)
                    if row_options.get("request_id"):
                        row_options["request_id"] += f"-serial-{index}"
                    status, row_elapsed, reason = mirror(
                        self._stub, batch, follow, event_callback=native_event, **row_options)
                    elapsed += row_elapsed
                    absolute_executed += int(status.executed_sequence or 0)
                    if status.status != "succeeded":
                        break
            else:
                status,elapsed,reason=self._stub.execute_batches(batches,event_callback=native_event,**options)
                absolute_executed=int(status.executed_sequence or 0)
        elif absolute_pose:
            if follow:
                raise ValueError("Desktop follow mapping is unavailable for RoboDojo move_eef")
            if not rows or any(len(row) != 14 or any(v is None for v in row) for row in rows):
                raise ValueError("RoboDojo move_eef requires nonempty rows of 14 numbers")
            from .rap_control import quaternion
            batches = []
            for row in rows:
                targets = []
                for side, offset in (("left", 0), ("right", 7)):
                    values = row[offset:offset + 7]
                    pose = values[:3] + quaternion(values[3:6])
                    targets.append(dict(instance_id=side, capability="move_eef", action=dict(
                        target_pose=pose, gripper=values[6], steps=100,
                        completion="commands_sent")))
                batches.append(targets)
            # RoboDojo move_eef is not pausable on the runtime side, so implement
            # chunk-level pause between absolute-pose commands: while the platform
            # pause sentinel is set, don't send the next target.  The robot holds
            # the last accepted target; resume continues with the next row.
            eef_options = {key: value for key, value in options.items() if key != "pause_check"}
            status = None
            elapsed = 0.0
            absolute_executed = 0
            for index, targets in enumerate(batches):
                while pause_check and pause_check():
                    time.sleep(0.05)
                # RAP rejects a reused request_id with different targets; each
                # EEF row is a distinct action input.
                row_options = dict(eef_options)
                if row_options.get("request_id"):
                    row_options["request_id"] = f"{row_options['request_id']}-eef-{index}"
                status, step_elapsed, reason = self._stub.execute_batches(
                    [targets], event_callback=native_event, **row_options)
                elapsed += step_elapsed
                absolute_executed += int(status.executed_sequence or 0)
                if status.status != "succeeded":
                    break
            if status is None:
                raise ValueError("RoboDojo move_eef produced no targets")
        elif native:
            if control_dt_s and abs(control_dt_s - .04) > 1e-9:
                raise ValueError("RoboDojo joint14 uses a native 0.04 s control interval")
            if follow:
                raise ValueError("Desktop follow mapping is unavailable for native joint actions")
            if not rows or any(len(row) != 14 or any(v is None for v in row) for row in rows):
                raise ValueError("native joint actions require nonempty rows of 14 numbers")
            batches = [[dict(instance_id=side, capability="move_joints", action=dict(
                joint_positions=row[offset:offset + 6], gripper=row[offset + 6],
                steps=1, completion="commands_sent"))
                for side, offset in (("left", 0), ("right", 7))] for row in rows]
            status, elapsed, reason = self._stub.execute_batches(
                batches, event_callback=native_event, **options)
        else:
            if background_recording:
                options["background_recording"] = True
            targets = trajectory_targets(action)
            if follow:
                from .rap_control import mirror
                status, elapsed, reason = mirror(
                    self._stub, targets, follow, event_callback=native_event, **options)
            else:
                status, elapsed, reason = self._stub.execute(targets, event_callback=native_event, **options)
        from .platform_observations import ObservationClientError
        # A timed-out telemetry read cannot invalidate a terminal RAP receipt.
        final_state = None
        final_state_error = None
        try:
            final_state = self.get_state()
        except ObservationClientError as exc:
            if exc.code not in {"deadline_exceeded", "status_deadline_exceeded"}:
                raise
            final_state_error = exc.code
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.DEADLINE_EXCEEDED:
                raise
            final_state_error = "deadline_exceeded"

        payload = MessageToDict(status.result)
        if serial and payload.get('failed_stage') == 'tracking_lost':
            absolute_executed = max(absolute_executed, int(payload['applied_sequence']))
        result = {"ok": status.status == "succeeded", "request_id": status.request_id,
                  **{key: payload[key] for key in ('failed_stage', 'failed_target', 'completion', 'convergence_checked',
                      'endpoint_position_error_m', 'endpoint_rotation_error_rad', 'endpoint_hold_elapsed_ms',
                      'endpoint_hold_reason') if key in payload},
                  "action_id": status.action_id, "requested_steps": len(rows),
                  "executed_steps": (absolute_executed if absolute_pose else
                                      status.executed_sequence if native else
                                      payload.get("executed_steps")),
                  "recording": payload.get("recording"),
                  **({key: payload[key] for key in ("stream_end_reason", "episode_id") if key in payload}
                     if payload.get("stream_end_reason") else {}),
                  **({'execution_adapter':'serial_pose','dense_rtc':False,
                      'source_row_dt_s':control_dt_s,
                      'native_control_intervals_s':[c['definition'].get('semantics',{}).get('control_dt_s') for c in serial['targets']]}
                     if serial else {}),
                  "interpolated_steps": None, "elapsed_ms": elapsed,
                  "rap_execution_timing": payload.get("rap_execution_timing"),
                  "deduplicated": False, "stop_reason": reason or "",
                  "error": status.error, "preempted": status.status == "cancelled",
                  "preempt_reason": reason, "idle_confirmed": status.status != "running",
                  # 首/末条命令真墙钟（RAP runtime 的 action 结果里带；0=未知，
                  # 老 runtime 不回传时退回推算）。回放时间轴的执行窗口用它做
                  # 实测锚——F3.8 起 RAP 直连路径此前一直是 0，窗口只能估算。
                  "first_command_unix_ms": _command_window_ms(
                      payload.get("first_command_unix_ms")),
                  "last_command_unix_ms": _command_window_ms(
                      payload.get("last_command_unix_ms")),
                  "delivered_steps": payload.get("delivered_steps"),
                  "superseded_steps": payload.get("superseded_steps"),
                  "final_state": final_state,
                  **({"final_state_error": final_state_error} if final_state_error else {})}
        if skip_endpoint_convergence is None and not absolute_pose and not native and action["completion"] == "target_reached":
            result["requested_completion"] = "target_reached"
            result["feedback"] = payload.get("feedback") or {}
            episode_success = (payload.get("completion") == "episode_success"
                               and payload.get("stream_end_reason") == "episode_succeeded")
            arrived = payload.get("completion") == "target_reached" and payload.get("convergence_checked") is not False
            if result["ok"] and not arrived and not episode_success:
                result.update(ok=False, error="RAP did not confirm requested target_reached completion")
        if not result["ok"] and not result["preempted"]:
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
        response = self._stub.GetRecordStatus(
            pb.GetRecordStatusRequest(),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _record_status_dict(response)

    def camera_point_to_action(
        self,
        point_xyz: Sequence[float],
        *,
        camera_frame: str = "head",
        arm: str = "right",
        orientation_mode: str = "keep_current",
        orientation_rpy: Sequence[float] = (),
        approach_offset_xyz: Sequence[float] = (),
        gripper_command: float | None = None,
    ) -> dict:
        """Build a validated 14D action without moving."""
        response = self._stub.CameraPointToAction(
            pb.CameraPointToActionRequest(
                camera_frame=camera_frame,
                point_xyz=[float(value) for value in point_xyz],
                arm=arm,
                orientation_mode=orientation_mode,
                orientation_rpy=[float(value) for value in orientation_rpy],
                approach_offset_xyz=[
                    float(value) for value in approach_offset_xyz
                ],
                override_gripper=gripper_command is not None,
                gripper_command=(
                    float(gripper_command)
                    if gripper_command is not None
                    else 0.0
                ),
            ),
            timeout=self.timeout_s,
            metadata=self.metadata,
        )
        return _camera_action_dict(response)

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

    @property
    def command_owner(self):
        """Identity used by this client's managed platform motion proxy."""
        return self._stub.motion.owner

    def close(self) -> None:
        model_client=getattr(self,"_action_model_rap_client",None)
        if model_client is not None:
            model_client.close()
            self._action_model_rap_client=None
        close=getattr(self._stub,'close',None)
        if close is not None: close()
        self._channel.close()

    def __enter__(self) -> "RobotRpc":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def __getattr__(name: str):
    """Resolve legacy camera exports without importing ROS2 on cold start.

    ``from cerebellum_robot.robot_rpc import Ros2CameraProvider`` (and
    ``... import *`` via ``__all__``) still works because Python falls back to
    this hook.  Assigning the name first (for example in a test monkeypatch)
    shadows the lazy value exactly like the old eager module attribute.
    """
    if name in _LEGACY_CAMERA_EXPORTS:
        from . import ros2_views

        value = getattr(ros2_views, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "DEFAULT_CAMERA_TOPICS",
    "MotionFailed",
    "RecordFailed",
    "RobotRpc",
    "RobotRpcError",
    "Ros2CameraProvider",
    "VLAInferenceError",
]
