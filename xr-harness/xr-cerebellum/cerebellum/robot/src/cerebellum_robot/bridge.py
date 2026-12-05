"""JSON-safe bridge from MCP tools to internal service connections."""

from __future__ import annotations

import atexit
import io
import json
import math
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
from PIL import Image

from .config import McpConfig
from .plan import WallxPlanClient
from .services import McpServiceConnections
from .vlm import query_vlm


class ArtifactStore:
    """Persist large array results so MCP responses stay compact and reusable."""

    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        # 深度缺失提示只打一次（见 save_observation）：默认口径下深度本就为空，
        # 每拍一行会把日志刷爆。
        self._depth_missing_logged = False
        self._recent_obs_files: deque[Path] = deque()

    def save_mask(self, mask: Any, prefix: str) -> dict[str, Any]:
        array = np.asarray(mask, dtype=bool)
        name = f"{prefix}-{uuid.uuid4().hex}.png"
        path = self.root / name
        Image.fromarray(array.astype(np.uint8) * 255, mode="L").save(path)
        return {
            "mask_path": str(path),
            "mask_shape": list(array.shape),
            "mask_pixels": int(array.sum()),
        }

    def save_observation(self, observation: Mapping[str, Any]) -> dict[str, Any]:
        observation_id = uuid.uuid4().hex
        rgb_paths: dict[str, str] = {}
        shapes: dict[str, list[int]] = {}
        from .vla import preencode_observation_views

        for name in observation["rgb"].keys():
            rgb_paths[name] = str(self.root / f"obs-{observation_id}-{name}.jpg")
        preencode_observation_views(rgb_paths, observation["rgb"])
        for name, data in observation["rgb"].items():
            payload = bytes(data)
            path = Path(rgb_paths[name])
            path.write_bytes(payload)
            self._recent_obs_files.append(path)
            with Image.open(io.BytesIO(payload)) as image:
                shapes[name] = [int(image.height), int(image.width), 3]
        while len(self._recent_obs_files) > 90:
            old_path = self._recent_obs_files.popleft()
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass

        depth_payload = observation.get("depth")
        # 深度是**可选通道**（2026-09-17）：相机缺失/深度断流时上游 obs 给出空载荷
        # （protobuf bytes 缺省 = b""）。旧实现在这里直接抛 ValueError，把整条
        # 观测链（VLA 环每拍取图）一起打断——而 RGB 三视图才是硬契约。现在改为
        # 如实标记缺失并继续，由调用方决定（用 depth 的工具会收到空 depth_path）。
        depth_path = ""
        depth_shape: list[int] = []
        depth_dtype = ""
        depth_error = ""
        if depth_payload:
            payload_bytes = bytes(depth_payload)
            signature = b"\x89PNG\r\n\x1a\n"
            offset = payload_bytes.find(signature)
            if offset < 0:
                depth_error = "compressed depth does not contain a PNG payload"
            else:
                depth_png = payload_bytes[offset:]
                path = self.root / f"obs-{observation_id}-depth.png"
                path.write_bytes(depth_png)
                with Image.open(io.BytesIO(depth_png)) as image:
                    depth_array = np.asarray(image)
                    # Pillow 10 把 16bit 灰度 PNG 解成 mode "I"（int32）；深度
                    # 契约是 16UC1，且 decode=True 路径本来就强制
                    # `np.asarray(image, dtype=np.uint16)`（robot_rpc.py:99-100）
                    # —— 两条路径的 dtype 必须一致，否则下游按 dtype 分支会
                    # 误判（2026-09-17 修）。
                    if image.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N"):
                        depth_array = depth_array.astype(np.uint16, copy=False)
                depth_path = str(path)
                depth_shape = list(depth_array.shape)
                depth_dtype = str(depth_array.dtype)
        else:
            depth_error = "observation has no depth payload"
        if depth_error and not self._depth_missing_logged:
            # 每个 store 实例只提示一次：新默认口径（rgb_only）下深度本就为空，
            # 逐拍打点会把日志刷爆；首个实例仍留一条可检索的事实。
            self._depth_missing_logged = True
            print(json.dumps({
                "event": "observation_depth_missing",
                "observation_id": observation_id,
                "reason": depth_error,
                "note": "only logged once per process; set "
                        "CEREBELLUM_ROBOT_OBS_DEPTH=1 to restore depth",
            }, ensure_ascii=False), flush=True)

        shapes_out = dict(shapes)
        if depth_shape:
            shapes_out["depth"] = depth_shape
        return {
            "timestamp_unix_ms": int(observation["timestamp_unix_ms"]),
            "rgb_paths": rgb_paths,
            "depth_path": depth_path,
            "depth_missing": bool(depth_error),
            "depth_error": depth_error,
            "shapes": shapes_out,
            "depth_dtype": depth_dtype,
            "metadata": _jsonable(observation["metadata"]),
        }

    def save_replay_frame(self, sample: Mapping[str, Any]) -> dict[str, Any]:
        timestamp = int(sample["timestamp_unix_ms"])
        output_dir = self.root / f"replay-frame-{timestamp}-{uuid.uuid4().hex[:8]}"
        output_dir.mkdir(parents=True)
        image_paths: dict[str, str] = {}
        image_metadata: dict[str, Any] = {}
        for camera, value in sample["images"].items():
            path = output_dir / f"{camera}.jpg"
            path.write_bytes(bytes(value["data"]))
            image_paths[camera] = str(path)
            image_metadata[camera] = {
                key: item for key, item in value.items() if key != "data"
            }
        state_path = output_dir / "robot_state.json"
        state_path.write_text(
            json.dumps(sample["state"], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        metadata = {
            "timestamp_unix_ms": timestamp,
            "requested_timestamp_unix_ms": int(
                sample["requested_timestamp_unix_ms"]
            ),
            "requested_delta_ms": int(sample["requested_delta_ms"]),
            "images": image_metadata,
            "image_paths": image_paths,
            "state_path": str(state_path),
        }
        metadata_path = output_dir / "metadata.json"
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {
            "output_dir": str(output_dir),
            "metadata_path": str(metadata_path),
            **metadata,
        }

    def save_replay_clip(
        self,
        samples,
        *,
        transcode_mp4: bool,
    ) -> dict[str, Any]:
        clip_id = uuid.uuid4().hex
        final_dir = self.root / f"replay-clip-{clip_id}"
        partial_dir = self.root / f".replay-clip-{clip_id}.partial"
        partial_dir.mkdir(parents=True)
        cameras = ("camera_front", "camera_left", "camera_right")
        mjpeg_paths = {
            camera: partial_dir / f"{camera}.mjpeg" for camera in cameras
        }
        streams = {
            camera: path.open("wb") for camera, path in mjpeg_paths.items()
        }
        state_path = partial_dir / "robot_state.jsonl"
        frames_path = partial_dir / "frames.jsonl"
        offsets = {camera: 0 for camera in cameras}
        timestamps: list[int] = []
        count = 0
        try:
            with state_path.open("w", encoding="utf-8") as states, frames_path.open(
                "w", encoding="utf-8"
            ) as frames:
                for sample in samples:
                    timestamp = int(sample["timestamp_unix_ms"])
                    timestamps.append(timestamp)
                    states.write(
                        json.dumps(
                            {
                                "sample_index": count,
                                "timestamp_unix_ms": timestamp,
                                "state": sample["state"],
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
                    for camera in cameras:
                        image = sample["images"][camera]
                        payload = bytes(image["data"])
                        streams[camera].write(payload)
                        frames.write(
                            json.dumps(
                                {
                                    "sample_index": count,
                                    "camera": camera,
                                    "timestamp_unix_ms": timestamp,
                                    "image_timestamp_unix_ms": int(
                                        image["timestamp_unix_ms"]
                                    ),
                                    "format": image["format"],
                                    "frame_id": image["frame_id"],
                                    "byte_offset": offsets[camera],
                                    "encoded_size": len(payload),
                                },
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
                        offsets[camera] += len(payload)
                    count += 1
        except Exception:
            shutil.rmtree(partial_dir, ignore_errors=True)
            raise
        finally:
            for stream in streams.values():
                stream.close()
        if not count:
            shutil.rmtree(partial_dir, ignore_errors=True)
            raise RuntimeError("robot replay stream returned no samples")

        duration_s = (
            max(0, timestamps[-1] - timestamps[0]) / 1000.0
            if count > 1
            else 0.0
        )
        fps = (count - 1) / duration_s if duration_s > 0 else 1.0
        fps = max(0.2, min(30.0, fps))
        ffmpeg = shutil.which("ffmpeg") if transcode_mp4 else None
        videos: dict[str, dict[str, Any]] = {}
        for camera in cameras:
            detail: dict[str, Any] = {
                "mjpeg_path": str(final_dir / mjpeg_paths[camera].name),
                "mp4_path": "",
                "error": "",
                "frame_count": count,
                "fps": round(fps, 3),
            }
            if transcode_mp4 and ffmpeg:
                mp4_path = partial_dir / f"{camera}.mp4"
                completed = subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-loglevel",
                        "error",
                        "-framerate",
                        f"{fps:.6f}",
                        "-f",
                        "mjpeg",
                        "-i",
                        str(mjpeg_paths[camera]),
                        "-an",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-pix_fmt",
                        "yuv420p",
                        str(mp4_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=max(30.0, duration_s * 2.0),
                    check=False,
                )
                if completed.returncode == 0 and mp4_path.is_file():
                    detail["mp4_path"] = str(final_dir / mp4_path.name)
                else:
                    detail["error"] = (
                        (completed.stderr or completed.stdout).strip()[-1000:]
                        or "ffmpeg failed"
                    )
            elif transcode_mp4:
                detail["error"] = "ffmpeg not found; MJPEG was preserved"
            videos[camera] = detail

        manifest = {
            "sample_count": count,
            "first_timestamp_unix_ms": timestamps[0],
            "last_timestamp_unix_ms": timestamps[-1],
            "actual_duration_s": round(duration_s, 3),
            "state_path": str(final_dir / state_path.name),
            "frames_path": str(final_dir / frames_path.name),
            "videos": videos,
        }
        manifest_path = partial_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        partial_dir.rename(final_dir)
        return {
            "output_dir": str(final_dir),
            "manifest_path": str(final_dir / manifest_path.name),
            **manifest,
        }

    @staticmethod
    def read_mask(path: str | Path) -> np.ndarray:
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"mask file does not exist: {resolved}")
        return np.asarray(Image.open(resolved).convert("L")) > 127


def _jsonable(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, bytes):
        return {"type": "bytes", "length": len(value)}
    return value


def _existing_file(path: str | Path, label: str) -> str:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"{label} file does not exist: {resolved}")
    return str(resolved)


def _intrinsics(value: Mapping[str, float | int]) -> dict[str, float | int]:
    required = ("fx", "fy", "cx", "cy", "width", "height")
    missing = [key for key in required if key not in value]
    if missing:
        raise ValueError(f"camera_intrinsics missing fields: {', '.join(missing)}")
    return {
        "fx": float(value["fx"]),
        "fy": float(value["fy"]),
        "cx": float(value["cx"]),
        "cy": float(value["cy"]),
        "width": int(value["width"]),
        "height": int(value["height"]),
    }


def _finite_vector(value: Sequence[float], size: int, label: str) -> np.ndarray:
    array = np.asarray(value, dtype=np.float64).reshape(-1)
    if array.size != size or not np.isfinite(array).all():
        raise ValueError(f"{label} must contain exactly {size} finite values")
    return array


def _quat_to_euler_xyz(quaternion: Sequence[float]) -> list[float]:
    x, y, z, w = _finite_vector(quaternion, 4, "quaternion")
    norm = float(np.linalg.norm([x, y, z, w]))
    if norm < 1e-9:
        raise ValueError("quaternion norm must be positive")
    x, y, z, w = (np.asarray([x, y, z, w]) / norm).tolist()
    roll = math.atan2(2.0 * (w * x + y * z), 1.0 - 2.0 * (x * x + y * y))
    pitch = math.asin(max(-1.0, min(1.0, 2.0 * (w * y - z * x))))
    yaw = math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))
    return [roll, pitch, yaw]


def _rotation_to_euler_xyz(rotation: np.ndarray) -> list[float]:
    pitch = math.asin(max(-1.0, min(1.0, -float(rotation[2, 0]))))
    if abs(math.cos(pitch)) > 1e-7:
        roll = math.atan2(float(rotation[2, 1]), float(rotation[2, 2]))
        yaw = math.atan2(float(rotation[1, 0]), float(rotation[0, 0]))
    else:
        roll = math.atan2(-float(rotation[1, 2]), float(rotation[1, 1]))
        yaw = 0.0
    return [roll, pitch, yaw]


def _state_action(state: Mapping[str, Any]) -> list[float]:
    output: list[float] = []
    for name in ("left", "right"):
        arm = state.get(name)
        if not isinstance(arm, Mapping):
            raise ValueError(f"robot state is missing {name} arm")
        pose = _finite_vector(arm.get("end_pose", ()), 7, f"state.{name}.end_pose")
        gripper = float(arm.get("gripper"))
        if not math.isfinite(gripper):
            raise ValueError(f"state.{name}.gripper must be finite")
        output.extend([*pose[:3].tolist(), *_quat_to_euler_xyz(pose[3:]), gripper])
    return output


def _wrapped_angle_delta(start: float, end: float) -> float:
    return (end - start + math.pi) % (2.0 * math.pi) - math.pi


def _densify_action_targets(
    initial: Sequence[float],
    targets: Sequence[tuple[str, Sequence[float]]],
    *,
    max_translation_step_m: float,
    max_rotation_step_rad: float,
) -> tuple[list[list[float]], list[dict[str, Any]]]:
    if not 0.001 <= max_translation_step_m <= 0.25:
        raise ValueError("max_translation_step_m must be in [0.001, 0.25]")
    if not 0.01 <= max_rotation_step_rad <= math.pi:
        raise ValueError("max_rotation_step_rad must be in [0.01, pi]")
    previous = [float(value) for value in initial]
    actions: list[list[float]] = []
    phases: list[dict[str, Any]] = []
    angle_indexes = (3, 4, 5, 10, 11, 12)
    for phase, raw_target in targets:
        target = [float(value) for value in raw_target]
        translations = [
            float(np.linalg.norm(np.asarray(target[offset : offset + 3]) - previous[offset : offset + 3]))
            for offset in (0, 7)
        ]
        rotations = [
            math.sqrt(
                sum(
                    _wrapped_angle_delta(previous[index], target[index]) ** 2
                    for index in range(offset + 3, offset + 6)
                )
            )
            for offset in (0, 7)
        ]
        count = max(
            1,
            math.ceil(max(translations) / max_translation_step_m),
            math.ceil(max(rotations) / max_rotation_step_rad),
        )
        start_index = len(actions)
        for step in range(1, count + 1):
            fraction = step / count
            action = [
                old + (new - old) * fraction
                for old, new in zip(previous, target)
            ]
            for index in angle_indexes:
                action[index] = previous[index] + _wrapped_angle_delta(
                    previous[index], target[index]
                ) * fraction
            actions.append(action)
        phases.append(
            {
                "phase": phase,
                "start_index": start_index,
                "end_index": len(actions) - 1,
                "generated_steps": count,
            }
        )
        previous = target
    return actions, phases


class ToolsetBridge:
    """One lazily-created service set shared by all MCP tool handlers."""

    def __init__(self, config: McpConfig):
        self.config = config
        self.artifacts = ArtifactStore(config.artifact_dir)
        self.plan_client = WallxPlanClient(
            base_url=config.plan_base_url,
            api_key=config.plan_api_key,
            model=config.plan_model,
            timeout_s=config.plan_timeout_s,
            allowed_image_roots=config.plan_allowed_image_roots,
            max_concurrency=config.plan_max_concurrency,
            max_pending=config.plan_max_pending,
        )
        self._client: McpServiceConnections | None = None
        self._lock = threading.Lock()
        atexit.register(self.close)

    def observation_generation(self):
        from . import platform_observations
        if not platform_observations.configured():
            return None
        return platform_observations.source_generations(self.config.robot_address)

    @property
    def client(self) -> McpServiceConnections:
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = McpServiceConnections(
                        sam3_address=self.config.sam3_address,
                        pose_address=self.config.pose_address,
                        grasp_address=self.config.grasp_address,
                        robot_address=self.config.robot_address,
                        timeout_s=self.config.timeout_s,
                        motion_timeout_s=self.config.motion_timeout_s,
                    )
        return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None

    def health(self, services: Sequence[str]) -> dict[str, Any]:
        return _jsonable(self.client.health(services))

    def sam3_detect(
        self, image_path: str, prompt: str, confidence_threshold: float
    ) -> dict[str, Any]:
        result = self.client.sam3.detect_object(
            _existing_file(image_path, "image"),
            prompt=prompt,
            confidence_threshold=confidence_threshold,
        )
        return _jsonable(result)

    def sam3_segment(
        self, image_path: str, prompt: str, confidence_threshold: float
    ) -> dict[str, Any]:
        result = dict(
            self.client.sam3.segment_object(
                _existing_file(image_path, "image"),
                prompt=prompt,
                confidence_threshold=confidence_threshold,
            )
        )
        mask = result.pop("mask", None)
        if mask is not None:
            result.update(self.artifacts.save_mask(mask, "sam3-mask"))
        return _jsonable(result)

    def sam3_segment_all(
        self, image_path: str, prompt: str, confidence_threshold: float
    ) -> list[dict[str, Any]]:
        results = self.client.sam3.detect_object_all(
            _existing_file(image_path, "image"),
            prompt=prompt,
            confidence_threshold=confidence_threshold,
        )
        output = []
        for item in results:
            converted = dict(item)
            mask = converted.pop("mask", None)
            if mask is not None:
                converted.update(self.artifacts.save_mask(mask, "sam3-mask"))
            output.append(_jsonable(converted))
        return output

    def locate_object(
        self,
        image_path: str,
        depth_path: str,
        prompt: str,
        camera_intrinsics: Mapping[str, float | int],
        confidence_threshold: float,
        frame_id: str,
        min_depth_m: float,
        max_depth_m: float,
        min_valid_pixels: int,
    ) -> dict[str, Any]:
        image = _existing_file(image_path, "image")
        depth = _existing_file(depth_path, "depth")
        segmented = self.client.sam3.segment_object(
            image,
            prompt=prompt,
            confidence_threshold=confidence_threshold,
        )
        if not segmented.get("found"):
            return {
                "found": False,
                "reason": "SAM3 did not find the requested object",
                "prompt": prompt,
                "source_score": None,
            }
        located = self.client.pose.locate_object(
            segmented,
            depth,
            _intrinsics(camera_intrinsics),
            frame_id=frame_id or None,
            min_depth_m=min_depth_m,
            max_depth_m=max_depth_m,
            min_valid_pixels=min_valid_pixels,
        )
        located["mask_artifact"] = self.artifacts.save_mask(
            segmented["mask"], "locate-mask"
        )
        return _jsonable(located)

    def locate_from_mask(
        self,
        mask_path: str,
        depth_path: str,
        camera_intrinsics: Mapping[str, float | int],
        prompt: str,
        frame_id: str,
        min_depth_m: float,
        max_depth_m: float,
        min_valid_pixels: int,
    ) -> dict[str, Any]:
        result = self.client.pose.locate_object(
            {
                "found": True,
                "mask": self.artifacts.read_mask(mask_path),
                "prompt": prompt,
            },
            _existing_file(depth_path, "depth"),
            _intrinsics(camera_intrinsics),
            frame_id=frame_id or None,
            min_depth_m=min_depth_m,
            max_depth_m=max_depth_m,
            min_valid_pixels=min_valid_pixels,
        )
        return _jsonable(result)

    def estimate_object_pose(
        self,
        image_path: str,
        depth_path: str,
        prompt: str,
        camera_intrinsics: Mapping[str, float | int],
        mesh_path: str,
        server_mesh_path: str,
        backend: str,
        confidence_threshold: float,
    ) -> dict[str, Any]:
        if mesh_path and server_mesh_path:
            raise ValueError("pass mesh_path or server_mesh_path, not both")
        result = dict(
            self.client.pose.estimate_object_pose(
                _existing_file(image_path, "image"),
                prompt=prompt or None,
                depth=_existing_file(depth_path, "depth") if depth_path else None,
                mesh=_existing_file(mesh_path, "mesh") if mesh_path else None,
                server_mesh_path=server_mesh_path or None,
                camera_intrinsics=_intrinsics(camera_intrinsics),
                backend=backend,
                use_sam3=True,
                sam3_address=self.config.sam3_address,
                confidence_threshold=confidence_threshold,
            )
        )
        mask = result.pop("mask", None)
        if mask is not None:
            result.update(self.artifacts.save_mask(mask, "pose-mask"))
        return _jsonable(result)

    def estimate_grasps(
        self,
        pointcloud_path: str,
        target_mask_path: str,
        depth_path: str,
        camera_intrinsics: Mapping[str, float | int] | None,
        gripper_width: float,
        top_k: int,
        backend: str,
    ) -> list[dict[str, Any]]:
        mask = self.artifacts.read_mask(target_mask_path) if target_mask_path else None
        if mask is not None and (not depth_path or camera_intrinsics is None):
            raise ValueError(
                "target_mask_path requires depth_path and camera_intrinsics"
            )
        result = self.client.grasp.estimate_grasp_poses(
            _existing_file(pointcloud_path, "point cloud"),
            target_mask_2d=mask,
            depth=_existing_file(depth_path, "depth") if depth_path else None,
            camera_intrinsics=(
                _intrinsics(camera_intrinsics)
                if camera_intrinsics is not None
                else None
            ),
            gripper_width=gripper_width,
            top_k=top_k,
            backend=backend,
        )
        return _jsonable(result)

    def camera_point_to_action(
        self,
        point_xyz: Sequence[float],
        camera_frame: str,
        arm: str,
        orientation_mode: str,
        orientation_rpy: Sequence[float],
        approach_offset_xyz: Sequence[float],
        gripper_command: float | None,
    ) -> dict[str, Any]:
        """Convert a calibrated head-camera point into one read-only 14D plan."""
        point = _finite_vector(point_xyz, 3, "point_xyz")
        result = self.client.robot.camera_point_to_action(
            point.tolist(),
            camera_frame=camera_frame,
            arm=arm,
            orientation_mode=orientation_mode,
            orientation_rpy=[float(value) for value in orientation_rpy],
            approach_offset_xyz=[float(value) for value in approach_offset_xyz],
            gripper_command=(
                None if gripper_command is None else float(gripper_command)
            ),
        )
        return {"executed": False, **_jsonable(result)}

    def camera_grasp_to_action_chunk(
        self,
        grasp: Mapping[str, Any],
        camera_frame: str,
        arm: str,
        pregrasp_distance_m: float,
        retreat_distance_m: float,
        approach_axis: int,
        approach_sign: int,
        approach_vector: Sequence[float],
        open_gripper_command: float | None,
        close_gripper_command: float | None,
        max_translation_step_m: float,
        max_rotation_step_rad: float,
    ) -> dict[str, Any]:
        """Plan, but never execute, a calibrated 14D chunk from one grasp pose."""
        if not isinstance(grasp, Mapping):
            raise TypeError("grasp must be a mapping returned by grasp_estimate")
        point = _finite_vector(grasp.get("position", ()), 3, "grasp.position")
        orientation = _finite_vector(
            np.asarray(grasp.get("orientation", ())).reshape(-1),
            9,
            "grasp.orientation",
        ).reshape(3, 3)
        determinant = float(np.linalg.det(orientation))
        orthogonality_error = float(
            np.linalg.norm(orientation.T @ orientation - np.eye(3))
        )
        if determinant <= 0.0 or orthogonality_error > 0.15:
            raise ValueError(
                "grasp.orientation must be a right-handed rotation matrix "
                f"(det={determinant:.4f}, orthogonality_error={orthogonality_error:.4f})"
            )
        u, _, vt = np.linalg.svd(orientation)
        orientation = u @ vt
        if np.linalg.det(orientation) < 0:
            u[:, -1] *= -1
            orientation = u @ vt

        pregrasp_distance_m = float(pregrasp_distance_m)
        retreat_distance_m = float(retreat_distance_m)
        if not 0.0 <= pregrasp_distance_m <= 0.30:
            raise ValueError("pregrasp_distance_m must be in [0, 0.30]")
        if not 0.0 <= retreat_distance_m <= 0.30:
            raise ValueError("retreat_distance_m must be in [0, 0.30]")
        if approach_vector:
            direction = _finite_vector(
                approach_vector, 3, "approach_vector"
            )
        else:
            if int(approach_axis) not in (0, 1, 2):
                raise ValueError("approach_axis must be 0, 1, or 2")
            if int(approach_sign) not in (-1, 1):
                raise ValueError("approach_sign must be -1 or 1")
            direction = orientation[:, int(approach_axis)] * int(approach_sign)
        direction_norm = float(np.linalg.norm(direction))
        if direction_norm < 1e-9:
            raise ValueError("approach direction norm must be positive")
        direction = direction / direction_norm
        pregrasp_point = point - direction * pregrasp_distance_m
        retreat_point = point - direction * retreat_distance_m

        requested_arm = (arm or "auto").strip().lower()
        if requested_arm not in {"auto", "left", "right"}:
            raise ValueError("arm must be auto, left, or right")
        for name, value in (
            ("open_gripper_command", open_gripper_command),
            ("close_gripper_command", close_gripper_command),
        ):
            if value is not None and not math.isfinite(float(value)):
                raise ValueError(f"{name} must be finite when provided")

        state = self.client.robot.get_state()
        current_action = _state_action(state)

        def plan_for(candidate_arm: str) -> dict[str, Any]:
            probe = self.client.robot.camera_point_to_action(
                point.tolist(),
                camera_frame=camera_frame,
                arm=candidate_arm,
                orientation_mode="keep_current",
            )
            transform = _finite_vector(
                probe.get("transform_neutral_from_camera", ()),
                16,
                "transform_neutral_from_camera",
            ).reshape(4, 4)
            rotation_neutral_from_camera = transform[:3, :3]
            rotation_neutral_from_grasp = (
                rotation_neutral_from_camera @ orientation
            )
            target_rpy = _rotation_to_euler_xyz(rotation_neutral_from_grasp)

            def waypoint(
                phase: str,
                camera_point: np.ndarray,
                gripper_command: float | None,
            ) -> tuple[str, list[float], dict[str, Any]]:
                plan = self.client.robot.camera_point_to_action(
                    camera_point.tolist(),
                    camera_frame=camera_frame,
                    arm=candidate_arm,
                    orientation_mode="explicit_rpy",
                    orientation_rpy=target_rpy,
                    gripper_command=(
                        None
                        if gripper_command is None
                        else float(gripper_command)
                    ),
                )
                action = self._actions([plan["action_14d"]])[0]
                selected_offset = 0 if candidate_arm == "left" else 7
                idle_offset = 7 if candidate_arm == "left" else 0
                action[idle_offset : idle_offset + 7] = current_action[
                    idle_offset : idle_offset + 7
                ]
                if gripper_command is None:
                    action[selected_offset + 6] = current_action[selected_offset + 6]
                return phase, action, plan

            targets: list[tuple[str, list[float], dict[str, Any]]] = [
                waypoint("pregrasp", pregrasp_point, open_gripper_command),
                waypoint("grasp", point, open_gripper_command),
            ]
            if close_gripper_command is not None:
                targets.append(
                    waypoint("close", point, close_gripper_command)
                )
            retreat_gripper = (
                close_gripper_command
                if close_gripper_command is not None
                else open_gripper_command
            )
            targets.append(
                waypoint("retreat", retreat_point, retreat_gripper)
            )
            selected_offset = 0 if candidate_arm == "left" else 7
            pregrasp_action = targets[0][1]
            translation_cost = float(
                np.linalg.norm(
                    np.asarray(
                        pregrasp_action[selected_offset : selected_offset + 3]
                    )
                    - current_action[selected_offset : selected_offset + 3]
                )
            )
            rotation_cost = math.sqrt(
                sum(
                    _wrapped_angle_delta(
                        current_action[index], pregrasp_action[index]
                    )
                    ** 2
                    for index in range(
                        selected_offset + 3, selected_offset + 6
                    )
                )
            )
            return {
                "arm": candidate_arm,
                "cost": translation_cost + 0.1 * rotation_cost,
                "translation_cost_m": translation_cost,
                "rotation_cost_rad": rotation_cost,
                "target_rpy": target_rpy,
                "transform_neutral_from_camera": transform.tolist(),
                "calibration_date": probe.get("calibration_date", ""),
                "robot_sn": probe.get("robot_sn", ""),
                "targets": targets,
            }

        candidates = (
            ("left", "right") if requested_arm == "auto" else (requested_arm,)
        )
        feasible: dict[str, dict[str, Any]] = {}
        feasibility: dict[str, dict[str, Any]] = {}
        for candidate_arm in candidates:
            try:
                planned = plan_for(candidate_arm)
                feasible[candidate_arm] = planned
                feasibility[candidate_arm] = {
                    "feasible": True,
                    "cost": planned["cost"],
                    "translation_cost_m": planned["translation_cost_m"],
                    "rotation_cost_rad": planned["rotation_cost_rad"],
                }
            except Exception as exc:
                feasibility[candidate_arm] = {
                    "feasible": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        if not feasible:
            return _jsonable(
                {
                    "executed": False,
                    "planned": False,
                    "selected_arm": None,
                    "selection_reason": "no requested arm passed robot RPC workspace validation",
                    "feasibility": feasibility,
                    "camera_frame": camera_frame,
                    "grasp_position_camera": point,
                    "grasp_orientation_camera": orientation,
                    "approach_vector_camera": direction,
                    "pregrasp_position_camera": pregrasp_point,
                    "retreat_position_camera": retreat_point,
                    "grasp_width_m": grasp.get("width"),
                    "grasp_score": grasp.get("score"),
                    "target_actions": [],
                    "phases": [],
                    "actions": [],
                    "action_count": 0,
                    "warnings": [
                        "Plan only: no robot motion was executed.",
                        "No requested arm can reach the candidate within the configured workspace.",
                    ],
                }
            )
        selected_arm = min(feasible, key=lambda name: feasible[name]["cost"])
        selected = feasible[selected_arm]
        raw_targets = [
            (phase, action) for phase, action, _ in selected["targets"]
        ]
        actions, phases = _densify_action_targets(
            current_action,
            raw_targets,
            max_translation_step_m=float(max_translation_step_m),
            max_rotation_step_rad=float(max_rotation_step_rad),
        )
        if len(actions) > 256:
            raise ValueError(
                f"planned action chunk has {len(actions)} steps; maximum is 256"
            )
        target_actions = [
            {
                "phase": phase,
                "action": action,
                "target_tcp_pose": plan.get("target_tcp_pose"),
                "target_flange_pose": plan.get("target_flange_pose"),
            }
            for phase, action, plan in selected["targets"]
        ]
        warnings = [
            "Plan only: no robot motion was executed.",
            "No collision model or IK solver is evaluated; robot RPC workspace validation only.",
            "The grasp orientation is assumed to be expressed in the camera frame.",
        ]
        if not approach_vector:
            warnings.append(
                "Approach direction was derived from the requested orientation matrix column."
            )
        if close_gripper_command is None:
            warnings.append(
                "No close_gripper_command was provided; the plan does not close the gripper."
            )
        return _jsonable(
            {
                "executed": False,
                "planned": True,
                "selected_arm": selected_arm,
                "selection_reason": (
                    "lowest feasible current-to-pregrasp motion cost"
                    if requested_arm == "auto" and len(feasible) > 1
                    else "only requested/feasible arm"
                ),
                "feasibility": feasibility,
                "camera_frame": camera_frame,
                "grasp_position_camera": point,
                "grasp_orientation_camera": orientation,
                "approach_vector_camera": direction,
                "pregrasp_position_camera": pregrasp_point,
                "retreat_position_camera": retreat_point,
                "grasp_width_m": grasp.get("width"),
                "grasp_score": grasp.get("score"),
                "target_rpy": selected["target_rpy"],
                "transform_neutral_from_camera": selected[
                    "transform_neutral_from_camera"
                ],
                "calibration_date": selected["calibration_date"],
                "robot_sn": selected["robot_sn"],
                "target_actions": target_actions,
                "phases": phases,
                "actions": actions,
                "action_count": len(actions),
                "warnings": warnings,
            }
        )

    def robot_health(self) -> dict[str, Any]:
        return _jsonable(self.client.robot.health())

    def robot_state(self) -> dict[str, Any]:
        return _jsonable(self.client.robot.get_state())

    def robot_model_snapshot(self, *, image_quality=None, rtc_images=False):
        """Images and arm state selected together by the resident platform."""
        import os
        from . import platform_observations
        from .robot_rpc import model_observation_snapshot
        if not platform_observations.configured():
            return self.robot_obs(), self.robot_state()
        started = time.monotonic()
        robot=self.client.robot
        if getattr(robot,'action_model_rap_address','') and getattr(robot,'action_model_id',''):
            robot._refresh_action_model_contract()
        policy=getattr(robot,'action_model_image_policy',None)
        if policy is None:
            # Standalone SDK compatibility. Platform connections always obtain
            # this policy from their own model RAP contract above.
            from .vla import _PREENCODE_TARGETS
            resize = (getattr(robot, 'vla_transport_name', '') != 'wallx-public-v2'
                      and os.environ.get('CEREBELLUM_VLA_PRE_RESIZE', '1').lower() not in ('0', 'false', 'no', 'off'))
            policy={'view_sizes':_PREENCODE_TARGETS if resize else {},
                    **({'image_width': 0} if getattr(robot, 'vla_transport_name', '') == 'wallx-public-v2' else {}),
                    'quality':int(os.environ.get('CEREBELLUM_VLA_PRE_RESIZE_QUALITY','75')) if resize else 90}
        if rtc_images and policy.get("image_width") == 0:
            from .action_rap import model_image_policy
            from .action_public import CAMERA_WIDTH
            contract = getattr(robot, 'action_model_contract', None)
            policy = model_image_policy(contract, rtc=True) if contract else {**policy, "image_width": CAMERA_WIDTH}
        if image_quality is not None and policy.get("image_width") is not None:
            policy = {**policy, "quality": image_quality}
        observation, state = model_observation_snapshot(robot._stub, robot.address,
            timeout=robot.timeout_s, image_policy=policy)
        observation.setdefault('capture_timing', {})['bridge_total_ms'] = (time.monotonic()-started)*1000
        return observation, state

    def robot_model_obs(self) -> dict[str, Any]:
        """Consume shared RGB in platform workers; keep standalone SDK behavior."""
        from . import platform_observations
        if not platform_observations.configured():
            return self.robot_obs()
        return platform_observations.read_rgb(self.client.robot.address,
                                              timeout=self.client.robot.timeout_s)

    def _model_artifacts(self, observation):
        """Materialize Grounding's file inputs from the already selected frame set."""
        arrays=observation.get('rgb_arrays')
        if observation.get('jpeg_views'):
            import base64
            artifacts=self.artifacts.save_observation({'rgb':{name:base64.b64decode(value) for name,value in observation['jpeg_views'].items()},
                'metadata':observation.get('metadata',{}),'timestamp_unix_ms':observation.get('timestamp_unix_ms',0)})
            result={**observation,**artifacts};result.pop('jpeg_views',None)
            return result
        if not arrays: return observation
        encoded={}
        for name,array in arrays.items():
            output=io.BytesIO()
            Image.fromarray(array).save(output,format='JPEG',quality=95)
            encoded[name]=output.getvalue()
        artifacts=self.artifacts.save_observation({
            'rgb':encoded,'metadata':observation.get('metadata',{}),
            'timestamp_unix_ms':observation.get('timestamp_unix_ms') or max(
                (item.get('timestamp_unix_ms',0) for item in observation.get('metadata',{}).values()),default=0)})
        return {**observation,**artifacts}

    def robot_grounding_obs(self):
        return self._model_artifacts(self.robot_model_obs())

    def robot_grounding_snapshot(self, *, image_quality=None, rtc_images=False):
        kwargs = {"image_quality": image_quality} if image_quality is not None else {}
        if rtc_images:
            kwargs["rtc_images"] = True
        observation,state=self.robot_model_snapshot(**kwargs)
        return self._model_artifacts(observation),state

    def robot_obs(self, *, with_depth: bool = False) -> dict[str, Any]:
        """Read the three RGB views（可选带头深度）并落成本地图像产物。

        默认不取深度（2026-09-17）：VLA 环（`platform/motion_loop.py` 每拍
        `robot_obs()`）与模型线包都不消费深度，取它会让 motion 走四路对齐并
        每拍落一张 depth PNG。深度工具面（`object_locate` /
        `object_locate_from_mask` / `object_pose_estimate` / `grasp_estimate`
        都吃 `depth_path`）用 `with_depth=True` 显式取，不依赖全局回退开关。
        """
        observation = self.client.robot.get_obs(
            decode=False, rgb_only=not with_depth
        )
        return self.artifacts.save_observation(observation)

    def record_status(self) -> dict[str, Any]:
        return _jsonable(self.client.robot.get_record_status())

    def record_start(
        self,
        bag_name: str,
        topic_name: str,
        instruction: str,
        correlation_id: str,
        collection_id: str,
        task_id: str,
        data_id: str,
        wait_for_idle_timeout_s: float,
        wait_for_recording_timeout_s: float,
    ) -> dict[str, Any]:
        return _jsonable(
            self.client.robot.start_record(
                bag_name,
                topic_name,
                instruction=instruction,
                correlation_id=correlation_id,
                collection_id=collection_id,
                task_id=task_id,
                data_id=data_id,
                wait_for_idle_timeout_s=wait_for_idle_timeout_s,
                wait_for_recording_timeout_s=(
                    wait_for_recording_timeout_s
                ),
            )
        )

    def record_stop(
        self,
        recording_token: str,
        wait_for_idle_timeout_s: float,
    ) -> dict[str, Any]:
        return _jsonable(
            self.client.robot.stop_record(
                recording_token,
                wait_for_idle_timeout_s=wait_for_idle_timeout_s,
            )
        )

    def replay_status(self) -> dict[str, Any]:
        return _jsonable(self.client.robot.get_replay_status())

    def replay_start(
        self,
        window_s: float,
        sample_hz: float,
        clear_buffer: bool,
    ) -> dict[str, Any]:
        return _jsonable(
            self.client.robot.start_replay(
                window_s=window_s,
                sample_hz=sample_hz,
                clear_buffer=clear_buffer,
            )
        )

    def replay_stop(self, clear_buffer: bool) -> dict[str, Any]:
        return _jsonable(
            self.client.robot.stop_replay(clear_buffer=clear_buffer)
        )

    def replay_get_frame(
        self,
        timestamp_unix_ms: int,
        offset_ms: int,
    ) -> dict[str, Any]:
        sample = self.client.robot.get_replay_frame(
            timestamp_unix_ms=timestamp_unix_ms,
            offset_ms=offset_ms,
        )
        return self.artifacts.save_replay_frame(sample)

    def replay_get_clip(
        self,
        start_timestamp_unix_ms: int,
        start_offset_ms: int,
        duration_ms: int,
        max_samples: int,
        transcode_mp4: bool,
    ) -> dict[str, Any]:
        samples = self.client.robot.stream_replay(
            start_timestamp_unix_ms=start_timestamp_unix_ms,
            start_offset_ms=start_offset_ms,
            duration_ms=duration_ms,
            max_samples=max_samples,
        )
        return self.artifacts.save_replay_clip(
            samples,
            transcode_mp4=transcode_mp4,
        )

    def vlm_query(
        self,
        prompt: str,
        images: Sequence[str],
        model: str,
        max_tokens: int,
        temperature: float,
        timeout_s: float,
    ) -> dict[str, Any]:
        resolved_model = model or self.config.vlm_model
        response = query_vlm(
            model=resolved_model,
            prompt=prompt,
            images=images,
            base_url=self.config.vlm_base_url,
            api_key=self.config.vlm_api_key,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
            chat_template_kwargs=self.config.vlm_chat_template_kwargs,
        )
        return {
            "model": resolved_model,
            "response": response,
            "image_count": len(images),
        }

    def plan(
        self,
        task: str,
        observations: Sequence[Mapping[str, Any]],
        previous_subtask: str,
        language: str,
        predict_time: bool,
        max_new_tokens: int,
    ) -> dict[str, Any]:
        return self.plan_client.infer(
            task=task,
            observations=observations,
            previous_subtask=previous_subtask,
            language=language,
            predict_time=predict_time,
            max_new_tokens=max_new_tokens,
        )

    @staticmethod
    def _vla_views(views: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(views, Mapping):
            raise TypeError("views must map camera names to encoded images, paths or RGB arrays")
        resolved = {}
        for name, value in views.items():
            if isinstance(value, np.ndarray):
                if (value.dtype != np.uint8 or value.ndim != 3 or value.shape[2] != 3
                        or not value.shape[0] or not value.shape[1]):
                    raise ValueError(f"VLA view {name} must be a nonempty HWC uint8 RGB array")
                resolved[str(name)] = value
            elif isinstance(value,(bytes,bytearray,memoryview)):
                if not value:raise ValueError(f"VLA view {name} must not be empty")
                resolved[str(name)]=bytes(value)
            elif isinstance(value,str) and (value.startswith('/9j/') or value.startswith('data:image/')):
                from .vla import _view_bytes
                resolved[str(name)]=_view_bytes(str(name),value,90)
            else:
                resolved[str(name)] = _existing_file(value, f"VLA view {name}")
        return resolved

    def vla_infer(
        self,
        instruction: str,
        views: Mapping[str, Any],
        state: Mapping[str, Any] | None,
        timeout_s: float,
        image_quality: int,
        skip_first_step: bool,
        max_action_steps: int,
        task: str | None = None,
        prompt_variant: str | None = None,
        vla_profile: Mapping[str, Any] | None = None,
        use_rtc: bool = False,
        rtc: Mapping[str, Any] | None = None,
        vla_uri: str | None = None,
        cancel_check: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        effective_uri = str(vla_uri or self.config.vla_uri or "").strip()
        if not effective_uri:
            raise RuntimeError("VLA WebSocket URI is not configured")
        result = self.client.robot.send_vla_request(
            instruction,
            views=self._vla_views(views),
            state=state,
            vla_uri=effective_uri,
            timeout_s=timeout_s,
            image_quality=image_quality,
            skip_first_step=skip_first_step,
            max_action_steps=max_action_steps,
            task=task,
            prompt_variant=prompt_variant,
            vla_profile=dict(vla_profile) if vla_profile is not None else None,
            use_rtc=use_rtc,
            rtc=dict(rtc) if rtc is not None else None,
            cancel_check=cancel_check,
        )
        return result

    def vla_infer_and_execute(
        self,
        instruction: str,
        views: Mapping[str, Any],
        state: Mapping[str, Any] | None,
        timeout_s: float,
        image_quality: int,
        skip_first_step: bool,
        max_action_steps: int,
        control_dt_s: float,
        interpolation: int,
        interpolation_mode: str,
        confirm_motion: bool,
        task: str | None = None,
        prompt_variant: str | None = None,
        preempt_check: Callable[[], str | None] | None = None,
        preempt_poll_s: float = 0.05,
        pause_check: Callable[[], bool] | None = None,
        vla_profile: Mapping[str, Any] | None = None,
        use_rtc: bool = False,
        vla_uri: str | None = None,
    ) -> dict[str, Any]:
        resolved_views = self._vla_views(views)
        if not confirm_motion:
            inference = self.vla_infer(
                instruction,
                resolved_views,
                state,
                timeout_s,
                image_quality,
                skip_first_step,
                max_action_steps,
                task,
                prompt_variant,
                vla_profile=vla_profile,
                vla_uri=vla_uri,
            )
            return {
                "executed": False,
                "requires_confirmation": True,
                "message": "VLA inference completed; set confirm_motion=true to execute.",
                "vla": inference,
            }
        effective_uri = str(vla_uri or self.config.vla_uri or "").strip()
        if not effective_uri:
            raise RuntimeError("VLA WebSocket URI is not configured")
        result = self.client.robot.infer_and_execute(
            instruction,
            views=resolved_views,
            state=state,
            vla_uri=effective_uri,
            vla_timeout_s=timeout_s,
            image_quality=image_quality,
            skip_first_step=skip_first_step,
            max_action_steps=max_action_steps,
            task=task,
            prompt_variant=prompt_variant,
            control_dt_s=control_dt_s,
            interpolation=interpolation,
            interpolation_mode=interpolation_mode,
            record=False,
            preempt_check=preempt_check,
            preempt_poll_s=preempt_poll_s,
            pause_check=pause_check,
            vla_profile=dict(vla_profile) if vla_profile is not None else None,
            use_rtc=use_rtc,
        )
        return {"executed": True, **_jsonable(result)}

    def vla_execute_prepared(
        self,
        actions: Sequence[Sequence[float]],
        instruction: str,
        *,
        control_dt_s: float,
        interpolation: int,
        interpolation_mode: str,
        max_action_steps: int,
        preempt_check: Callable[[], str | None] | None = None,
        preempt_poll_s: float = 0.05,
        pause_check: Callable[[], bool] | None = None,
        vla_request_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a prefetched action chunk, anchored to the LIVE pose right
        before streaming (RTC overlap path). Wraps robot_rpc.execute_prepared_chunk."""
        result = self.client.robot.execute_prepared_chunk(
            self._actions(actions),
            instruction=instruction,
            vla_request_id=vla_request_id,
            max_action_steps=max_action_steps,
            control_dt_s=control_dt_s,
            interpolation=interpolation,
            interpolation_mode=interpolation_mode,
            preempt_check=preempt_check,
            preempt_poll_s=preempt_poll_s,
            pause_check=pause_check,
        )
        return {"executed": True, **_jsonable(result)}

    @staticmethod
    def _actions(actions: Sequence[Sequence[float]]) -> list[list[float]]:
        output = []
        for index, action in enumerate(actions):
            values = [float(value) for value in action]
            if len(values) != 14:
                raise ValueError(f"action {index} must contain exactly 14 values")
            if not all(math.isfinite(value) for value in values):
                raise ValueError(f"action {index} contains a non-finite value")
            output.append(values)
        if not output:
            raise ValueError("actions must not be empty")
        return output

    def rtc_minimum_control_dt_s(self) -> float:
        return self.client.robot.rtc_minimum_control_dt_s()

    def supports_continuous_rtc(self) -> bool:
        """Whether the connected RAP runtime supports FollowTrajectory RTC chunks."""
        method = getattr(self.client.robot, "supports_continuous_rtc", None)
        return bool(method()) if callable(method) else True

    def execute_action_chunk(
        self,
        actions: Sequence[Sequence[float]],
        instruction: str,
        control_dt_s: float,
        interpolation: int,
        interpolation_mode: str,
        confirm_motion: bool,
    ) -> dict[str, Any]:
        normalized = self._actions(actions)
        if not confirm_motion:
            return {
                "executed": False,
                "requires_confirmation": True,
                "action_count": len(normalized),
                "first_action": normalized[0],
                "last_action": normalized[-1],
                "message": "Set confirm_motion=true to execute on the robot.",
            }
        result = self.client.robot.execute_action_chunk(
            normalized,
            instruction=instruction,
            control_dt_s=control_dt_s,
            interpolation=interpolation,
            interpolation_mode=interpolation_mode,
        )
        return {"executed": True, **_jsonable(result)}

    def set_grippers(
        self,
        left: float,
        right: float,
        duration_s: float,
        confirm_motion: bool,
    ) -> dict[str, Any]:
        preview = {"left": float(left), "right": float(right), "duration_s": duration_s}
        if not confirm_motion:
            return {
                "executed": False,
                "requires_confirmation": True,
                "preview": preview,
            }
        result = self.client.robot.set_grippers(left, right, duration_s=duration_s)
        return {"executed": True, **_jsonable(result)}

    def return_home(
        self,
        duration_s: float,
        gripper_open_position: float,
        gripper_open_duration_s: float,
        confirm_motion: bool,
    ) -> dict[str, Any]:
        if not confirm_motion:
            return {
                "executed": False,
                "requires_confirmation": True,
                "duration_s": duration_s,
                "gripper_open_position": gripper_open_position,
            }
        result = self.client.robot.return_home(
            duration_s=duration_s,
            gripper_open_position=gripper_open_position,
            gripper_open_duration_s=gripper_open_duration_s,
        )
        return {"executed": True, **_jsonable(result)}

    def safe_stop(self, reason: str) -> dict[str, Any]:
        return _jsonable(self.client.robot.safe_stop(reason=reason))
