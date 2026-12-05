"""JSON-safe bridge from MCP tools to internal service connections."""

from __future__ import annotations

import atexit
import io
import json
import math
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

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
        if observation.get("error"):
            raise ValueError(f"robot observation failed: {observation['error']}")
        observation_id = uuid.uuid4().hex
        rgb_paths: dict[str, str] = {}
        shapes: dict[str, list[int]] = {}
        for name, data in observation["rgb"].items():
            payload = bytes(data)
            path = self.root / f"obs-{observation_id}-{name}.jpg"
            path.write_bytes(payload)
            with Image.open(io.BytesIO(payload)) as image:
                shapes[name] = [int(image.height), int(image.width), 3]
            rgb_paths[name] = str(path)

        depth_payload = bytes(observation["depth"])
        if not depth_payload:
            return {
                "timestamp_unix_ms": int(observation["timestamp_unix_ms"]),
                "rgb_paths": rgb_paths, "shapes": shapes,
                "depth_path": "", "depth_dtype": "", "depth_available": False,
                "metadata": _jsonable(observation["metadata"]),
            }
        signature = b"\x89PNG\r\n\x1a\n"
        offset = depth_payload.find(signature)
        if offset < 0:
            raise ValueError("compressed depth does not contain a PNG payload")
        depth_png = depth_payload[offset:]
        depth_path = self.root / f"obs-{observation_id}-depth.png"
        depth_path.write_bytes(depth_png)
        with Image.open(io.BytesIO(depth_png)) as image:
            depth_array = np.asarray(image)

        return {
            "timestamp_unix_ms": int(observation["timestamp_unix_ms"]),
            "rgb_paths": rgb_paths,
            "depth_path": str(depth_path),
            "shapes": {**shapes, "depth": list(depth_array.shape)},
            "depth_dtype": str(depth_array.dtype),
            "depth_available": True,
            "metadata": _jsonable(observation["metadata"]),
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


class ToolsetBridge:
    """One lazily-created service set shared by all MCP tool handlers."""

    def __init__(self, config: McpConfig, *, robot_client=None):
        self.config = config
        self._robot_client = robot_client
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

    @property
    def client(self) -> McpServiceConnections:
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = McpServiceConnections(
                        robot_client=self._robot_client,
                        sam3_address=self.config.sam3_address,
                        pose_address=self.config.pose_address,
                        grasp_address=self.config.grasp_address,
                        robot_address=self.config.robot_address,
                        collision_address=self.config.collision_address,
                        timeout_s=self.config.timeout_s,
                        observation_timeout_s=(
                            self.config.observation_timeout_s
                        ),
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

    def sam3_segment(
        self,
        image_path: str,
        prompt: str,
        confidence_threshold: float,
        all_matches: bool = False,
    ) -> dict[str, Any]:
        image = _existing_file(image_path, "image")
        if all_matches:
            raw_instances = self.client.sam3.detect_object_all(
                image,
                prompt=prompt,
                confidence_threshold=confidence_threshold,
            )
        else:
            best = dict(
                self.client.sam3.segment_object(
                    image,
                    prompt=prompt,
                    confidence_threshold=confidence_threshold,
                )
            )
            raw_instances = [best] if best.get("found", False) else []

        instances = []
        for item in raw_instances:
            converted = dict(item)
            converted.pop("found", None)
            converted.pop("prompt", None)
            mask = converted.pop("mask", None)
            if mask is not None:
                converted.update(self.artifacts.save_mask(mask, "sam3-mask"))
            instances.append(_jsonable(converted))

        return {
            "found": bool(instances),
            "count": len(instances),
            "prompt": prompt,
            "instances": instances,
        }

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

    def object_pose(
        self,
        depth_path: str,
        camera_intrinsics: Mapping[str, float | int],
        image_path: str,
        prompt: str,
        mask_path: str,
        mesh_path: str,
        server_mesh_path: str,
        frame_id: str,
        backend: str,
        confidence_threshold: float,
        min_depth_m: float,
        max_depth_m: float,
        min_valid_pixels: int,
    ) -> dict[str, Any]:
        """Dispatch one public object-pose request to 3D or 6D estimation."""
        has_mesh = bool(mesh_path or server_mesh_path)
        if has_mesh:
            if mask_path:
                raise ValueError("mask_path cannot be combined with a CAD mesh")
            if not image_path or not prompt:
                raise ValueError("6D pose requires image_path and prompt")
            result = self.estimate_object_pose(
                image_path,
                depth_path,
                prompt,
                camera_intrinsics,
                mesh_path,
                server_mesh_path,
                backend,
                confidence_threshold,
            )
            return {**result, "pose_kind": "6d", "source": "sam3_prompt"}
        if mask_path:
            result = self.locate_from_mask(
                mask_path,
                depth_path,
                camera_intrinsics,
                prompt,
                frame_id,
                min_depth_m,
                max_depth_m,
                min_valid_pixels,
            )
            return {**result, "pose_kind": "position_3d", "source": "mask"}
        if not image_path or not prompt:
            raise ValueError(
                "3D localization requires mask_path or both image_path and prompt"
            )
        result = self.locate_object(
            image_path,
            depth_path,
            prompt,
            camera_intrinsics,
            confidence_threshold,
            frame_id,
            min_depth_m,
            max_depth_m,
            min_valid_pixels,
        )
        return {**result, "pose_kind": "position_3d", "source": "sam3_prompt"}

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

    def robot_state(self) -> dict[str, Any]:
        return _jsonable(self.client.robot.get_state())

    def collision_check(
        self,
        states: Sequence[Mapping[str, Any]] | None = None,
        visualize: bool = False,
    ) -> dict[str, Any]:
        """Check a live joint state, explicit state, or joint trajectory."""
        if states is None:
            state = self.client.robot.get_state()
            points = [
                {
                    "left_arm": state["left"]["joints_pos"],
                    "right_arm": state["right"]["joints_pos"],
                }
            ]
            source = "current_robot_state"
        else:
            points = list(states)
            source = "explicit_state" if len(points) == 1 else "trajectory"

        has_left = any(point.get("left_arm") is not None for point in points)
        has_right = any(point.get("right_arm") is not None for point in points)
        group_name = (
            "both_arms"
            if has_left and has_right
            else "left_arm"
            if has_left
            else "right_arm"
            if has_right
            else "both_arms"
        )
        if len(points) == 1:
            point = points[0]
            result = self.client.collision.check_state(
                point.get("left_arm"),
                point.get("right_arm"),
                left_gripper=point.get("left_gripper"),
                right_gripper=point.get("right_gripper"),
                group_name=group_name,
                visualize=visualize,
            )
        else:
            result = self.client.collision.check_trajectory(
                points,
                group_name=group_name,
                check_all=False,
                visualize=visualize,
            )
        result["source"] = source
        result["visualization_requested"] = bool(visualize)
        return _jsonable(result)

    def robot_obs(self, rgb_only: bool = False) -> dict[str, Any]:
        observation = self.client.robot.get_obs(decode=False, rgb_only=rgb_only)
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
    def _vla_views(views: Mapping[str, str]) -> dict[str, str]:
        if not isinstance(views, Mapping):
            raise TypeError("views must be a mapping of camera name to image path")
        return {
            str(name): _existing_file(path, f"VLA view {name}")
            for name, path in views.items()
        }

    def vla_infer(
        self,
        instruction: str | Mapping[str, str],
        views: Mapping[str, str],
        state: Mapping[str, Any] | None,
        timeout_s: float,
        image_quality: int,
        skip_first_step: bool,
        max_action_steps: int,
    ) -> dict[str, Any]:
        if not self.config.vla_uri:
            raise RuntimeError("VLA WebSocket URI is not configured")
        result = self.client.robot.send_vla_request(
            instruction,
            views=self._vla_views(views),
            state=state,
            vla_uri=self.config.vla_uri,
            timeout_s=timeout_s,
            image_quality=image_quality,
            skip_first_step=skip_first_step,
            max_action_steps=max_action_steps,
        )
        return _jsonable(result)

    def vla_infer_and_execute(
        self,
        instruction: str | Mapping[str, str],
        views: Mapping[str, str],
        confirm_motion: bool,
    ) -> dict[str, Any]:
        # Keep the MCP schema intentionally small. These execution semantics are
        # fixed here so an LLM cannot accidentally enable chunk trimming, retain
        # the protocol seed step, or choose a discontinuous interpolation mode.
        state = None
        timeout_s = 180.0
        image_quality = 90
        # The flow service returns one complete 33-step chunk. Preserve all
        # steps; the RPC interpolates safely from current measured state.
        skip_first_step = False
        max_action_steps = None
        align_to_current_pose = False
        alignment_arms = ("left", "right")
        control_dt_s = self.config.control_dt_s
        interpolation = 0
        interpolation_mode = "pchip"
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
            )
            return {
                "executed": False,
                "requires_confirmation": True,
                "message": "VLA inference completed; set confirm_motion=true to execute.",
                "vla": inference,
            }
        if not self.config.vla_uri:
            raise RuntimeError("VLA WebSocket URI is not configured")
        result = self.client.robot.infer_and_execute(
            instruction,
            views=resolved_views,
            state=state,
            vla_uri=self.config.vla_uri,
            vla_timeout_s=timeout_s,
            image_quality=image_quality,
            skip_first_step=skip_first_step,
            max_action_steps=max_action_steps,
            align_to_current_pose=align_to_current_pose,
            alignment_arms=tuple(alignment_arms),
            control_dt_s=control_dt_s,
            interpolation=interpolation,
            interpolation_mode=interpolation_mode,
            desktop_compat=self.config.vla_desktop_compat,
            record=False,
        )
        return {"executed": True, **_jsonable(result)}

    @staticmethod
    def _vla_round_summary(index: int, result: Mapping[str, Any]) -> dict[str, Any]:
        vla = result.get("vla", result)
        motion = result.get("motion")
        summary: dict[str, Any] = {
            "round": index,
            "executed": bool(result.get("executed", False)),
        }
        if isinstance(vla, Mapping):
            summary["vla"] = {
                key: _jsonable(vla[key])
                for key in ("request_id", "action_count", "roundtrip_ms")
                if key in vla
            }
        if isinstance(motion, Mapping):
            summary["motion"] = {
                key: _jsonable(motion[key])
                for key in (
                    "ok",
                    "request_id",
                    "requested_steps",
                    "interpolated_steps",
                    "executed_steps",
                    "elapsed_ms",
                    "error",
                )
                if key in motion
            }
        return summary

    def run_vla(
        self,
        task: str,
        subtask: str,
        confirm_motion: bool,
        rounds: int,
    ) -> dict[str, Any]:
        if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
            raise ValueError("rounds must be a positive integer")
        instruction = {"task": task, "subtask": subtask}
        summaries: list[dict[str, Any]] = []
        last_result: dict[str, Any] = {}
        for index in range(1, rounds + 1):
            observation = self.robot_obs(rgb_only=True)
            current_views = dict(observation["rgb_paths"])
            last_result = self.vla_infer_and_execute(
                instruction,
                current_views,
                confirm_motion,
            )
            summary = self._vla_round_summary(index, last_result)
            summary["observation_timestamp_unix_ms"] = int(
                observation["timestamp_unix_ms"]
            )
            summaries.append(summary)
        return {
            **last_result,
            "task": task,
            "subtask": subtask,
            "infer_mode": "flow",
            "requested_rounds": rounds,
            "completed_rounds": len(summaries),
            "round_summaries": summaries,
        }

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

    @classmethod
    def _action_input(
        cls,
        actions: Sequence[float] | Sequence[Sequence[float]],
    ) -> tuple[list[list[float]], str]:
        if isinstance(actions, (str, bytes)) or not isinstance(actions, Sequence):
            raise TypeError("actions must be one 14D action or an action chunk")
        if not actions:
            raise ValueError("actions must not be empty")
        first = actions[0]
        is_chunk = isinstance(first, Sequence) and not isinstance(
            first, (str, bytes)
        )
        candidates = actions if is_chunk else [actions]
        return cls._actions(candidates), "chunk" if is_chunk else "single"

    def execute_action(
        self,
        actions: Sequence[float] | Sequence[Sequence[float]],
        instruction: str,
        confirm_motion: bool,
    ) -> dict[str, Any]:
        normalized, input_type = self._action_input(actions)
        execution = {
            "input_type": input_type,
            "interpolation_start": "current_robot_state",
            "control_dt_s": self.config.control_dt_s or "backend_default",
            "interpolation_mode": "backend_dependent",
            "interpolation_steps_per_segment": "rpc_default",
        }
        if not confirm_motion:
            return {
                "executed": False,
                "requires_confirmation": True,
                "action_count": len(normalized),
                "first_action": normalized[0],
                "last_action": normalized[-1],
                **execution,
                "message": "Set confirm_motion=true to execute on the robot.",
            }
        result = self.client.robot.execute_action_chunk(
            normalized,
            instruction=instruction,
            control_dt_s=self.config.control_dt_s,
            interpolation=0,
            interpolation_mode="pchip",
        )
        return {"executed": True, **execution, **_jsonable(result)}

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
