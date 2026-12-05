"""FastMCP server exposing robot_toolset's lightweight clients."""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal, Mapping

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from .audit import ToolAuditLogger
from .bridge import ToolsetBridge
from .calibration_16h5 import (
    estimate_right_camera_from_head,
    load_16h5_calibration,
    right_control_from_head,
    transform_grasp_poses,
)
from .config import McpConfig, load_config
from .motion import MotionCoordinator
from .policy import PolicyRegistry
from .rgbd import align_depth_to_color_target_cloud


INSTRUCTIONS = """
Use the perception tools for SAM3 segmentation, CAD-free object localization,
6D pose, grasp estimation, synchronous VLM queries, and synchronous VLA
inference. VLA tools accept either a task-only string or a structured
{"task": ..., "subtask": ...} instruction. The plan tool predicts the current
and next robot subtask from one or three ordered, synchronized observations;
its standalone output is advisory.
VLA motion through run_vla still requires confirm_motion=true.
RGB/depth/mask/camera
inputs are local file paths on
the machine running this MCP server. Depth must be aligned to RGB when using a
2D mask. Robot motion tools only execute when confirm_motion=true; inspect the
current robot state and preview targets first. execute_action uses control-frame
coordinates, where +Z is upward. Its 14D layout is
[left_x, left_y, left_z, left_roll, left_pitch, left_yaw, left_gripper,
 right_x, right_y, right_z, right_roll, right_pitch, right_yaw, right_gripper];
positions are metres and RPY angles are radians. A Cartesian translation between
consecutive targets must not exceed 0.08 m for either arm; split larger moves
into an N-by-14 action chunk. Never invent camera extrinsics or coordinate-frame
transforms. VLA inference alone never moves the robot;
infer-and-execute follows the same explicit motion-confirmation rule.
collision_check is a read-only MoveIt preflight check for joint states. Omit
states to check the live dual-arm state, pass one state for one configuration,
or multiple states for a fail-fast trajectory check. It can publish the checked
state or trajectory to RViz, but never commands the robot. It does not validate
execute_action's 14D Cartesian targets: those first require IK to produce a
joint trajectory.
Use policy_list/policy_get to inspect registered declarative workflows before
policy_run. Registered policies are allowlisted and declare robot_motion=false.
Use robot_describe to discover backend interfaces, coordinate frames and execution
limits. Only call supported robot tools. Episode reset, stop/pause/cancel and manual
recording are managed by the platform through RAP, not MCP. RGB-only backends return depth_available=false.
Collision checking uses the separately configured MoveIt model; verify that model
matches the selected robot before interpreting its result.
""".strip()


class PlanObservation(BaseModel):
    """One synchronized time point accepted by the plan tool."""

    model_config = ConfigDict(extra="forbid")

    frame_index: int = Field(
        description="Frame number on the model's 20 FPS timeline."
    )
    face_image: str = Field(
        min_length=1,
        description="Absolute path to the front/face RGB image on the MCP host.",
    )
    left_image: str | None = Field(
        default=None,
        description="Optional synchronized left-wrist RGB image absolute path.",
    )
    right_image: str | None = Field(
        default=None,
        description="Optional synchronized right-wrist RGB image absolute path.",
    )


class VlaTaskInstruction(BaseModel):
    """Structured Task/Instruction conditioning for DatasetV2 VLA models."""

    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1, max_length=1000)
    subtask: str = Field(default="", max_length=1000)


def _vla_instruction_value(
    instruction: str | VlaTaskInstruction,
) -> str | dict[str, str]:
    if isinstance(instruction, VlaTaskInstruction):
        return instruction.model_dump()
    return instruction


def build_mcp(
    config: McpConfig,
    *,
    http_host: str = "127.0.0.1",
    http_port: int = 8000,
    _tool_names: set[str] | None = None,
    _robot_client=None,
    _policy_names: set[str] | None = None,
    _instructions: str | None = None,
    _tools=None,
    _bridge=None,
    _trajectory=None,
    _connection_factory=None,
) -> FastMCP:
    if config.rap_endpoint and _tool_names is None:
        from .rap_server import build_rap_mcp
        return build_rap_mcp(config, http_host=http_host, http_port=http_port,
                             connection_factory=_connection_factory)
    bridge = _bridge if _bridge is not None else ToolsetBridge(config, robot_client=_robot_client)
    audit = ToolAuditLogger(
        config.log_path,
        plan_image_dir=(
            config.plan_log_image_dir if config.plan_log_input_images else None
        ),
        plan_allowed_image_roots=config.plan_allowed_image_roots,
    )
    policies = PolicyRegistry(config.policy_dir)
    motions = MotionCoordinator()
    from .trajectory import TracedMCP
    factory = functools.partial(TracedMCP, trajectory=_trajectory) if _trajectory else FastMCP
    mcp = factory(
        "robot-toolset",
        tools=_tools,
        instructions=_instructions or INSTRUCTIONS,
        host=http_host,
        port=http_port,
        stateless_http=True,
        json_response=True,
    )

    def register_tool():
        def register(fn):
            if _tool_names is None or fn.__name__ in _tool_names:
                if _robot_client is not None:
                    @functools.wraps(fn)
                    async def threaded(**kwargs):
                        return await asyncio.to_thread(fn, **kwargs)
                    mcp.add_tool(threaded)
                else:
                    mcp.add_tool(fn)
            return fn
        return register

    @register_tool()
    @audit.tool("toolset_health")
    def toolset_health(
        services: list[str] = [
            "sam3",
            "pose",
            "grasp",
            "robot",
            "collision",
        ],
    ) -> dict[str, Any]:
        """Check configured gRPC services independently; one failure does not hide others."""
        return bridge.health(services)

    @register_tool()
    @audit.tool("object_segment")
    def object_segment(
        image_path: str,
        prompt: str,
        all_matches: bool = False,
        confidence_threshold: float = 0.5,
    ) -> dict[str, Any]:
        """Segment the best or all SAM3 matches; return boxes, scores, and mask artifacts."""
        return bridge.sam3_segment(
            image_path,
            prompt,
            confidence_threshold,
            all_matches,
        )

    @register_tool()
    @audit.tool("object_pose")
    def object_pose(
        depth_path: str,
        camera_intrinsics: dict[str, float],
        image_path: str = "",
        prompt: str = "",
        mask_path: str = "",
        mesh_path: str = "",
        server_mesh_path: str = "",
        frame_id: str = "",
        backend: str = "foundationpose",
        confidence_threshold: float = 0.5,
        min_depth_m: float = 0.05,
        max_depth_m: float = 10.0,
        min_valid_pixels: int = 20,
    ) -> dict[str, Any]:
        """Estimate 3D position from prompt/mask, or 6D pose when a CAD mesh is supplied."""
        return bridge.object_pose(
            depth_path,
            camera_intrinsics,
            image_path,
            prompt,
            mask_path,
            mesh_path,
            server_mesh_path,
            frame_id,
            backend,
            confidence_threshold,
            min_depth_m,
            max_depth_m,
            min_valid_pixels,
        )

    @register_tool()
    @audit.tool("grasp_estimate")
    def grasp_estimate(
        pointcloud_path: str,
        target_mask_path: str = "",
        depth_path: str = "",
        camera_intrinsics: dict[str, float] | None = None,
        gripper_width: float = 0.08,
        top_k: int = 10,
        backend: str = "gsnet",
    ) -> list[dict[str, Any]]:
        """Estimate 6D grasps from NPY/PLY; optional 2D mask requires aligned depth and intrinsics."""
        return bridge.estimate_grasps(
            pointcloud_path,
            target_mask_path,
            depth_path,
            camera_intrinsics,
            gripper_width,
            top_k,
            backend,
        )

    @register_tool()
    @audit.tool("vlm_query")
    def vlm_query(
        prompt: str,
        images: list[str] = [],
        model: str = "",
        max_tokens: int = 1024,
        temperature: float = 0.0,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        """Synchronously query the configured OpenAI-compatible VLM and return text."""
        return bridge.vlm_query(
            prompt,
            images,
            model,
            max_tokens,
            temperature,
            timeout_s,
        )

    @register_tool()
    @audit.tool("plan")
    def plan(
        task: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2_000,
                description="Overall robot manipulation task.",
            ),
        ],
        observations: Annotated[
            list[PlanObservation],
            Field(
                min_length=1,
                max_length=3,
                description="One or three time points ordered oldest to newest.",
            ),
        ],
        previous_subtask: Annotated[
            str,
            Field(
                max_length=500,
                description="Last externally confirmed completed subtask, or empty.",
            ),
        ] = "",
        language: Literal["en", "zh"] = "zh",
        predict_time: bool = False,
        max_new_tokens: Annotated[int, Field(ge=1, le=512)] = 256,
    ) -> dict[str, Any]:
        """Analyze 1 or 3 oldest-to-newest robot observations and predict the current/next subtask; this never generates or executes robot actions.

        Every observation requires frame_index and face_image. Synchronized
        left_image/right_image paths are optional, but a supplied view must be
        present at every time point. Prefer three points spaced by 8 frames.
        Paths must be absolute and inside WALLX_VLM_ALLOWED_IMAGE_ROOTS.
        """
        return bridge.plan(
            task,
            [item.model_dump(exclude_none=True) for item in observations],
            previous_subtask,
            language,
            predict_time,
            max_new_tokens,
        )

    @register_tool()
    @audit.tool("vla_infer")
    def vla_infer(
        instruction: str | VlaTaskInstruction,
        views: dict[str, str],
        state: dict[str, Any] | None = None,
        timeout_s: float = 120.0,
        image_quality: int = 90,
        skip_first_step: bool = True,
        max_action_steps: int = 256,
    ) -> dict[str, Any]:
        """Synchronously infer one Wall-X 14D action chunk without robot motion."""
        return bridge.vla_infer(
            _vla_instruction_value(instruction),
            views,
            state,
            timeout_s,
            image_quality,
            skip_first_step,
            max_action_steps,
        )

    @register_tool()
    @audit.tool("run_vla")
    def run_vla(
        task: Annotated[
            str,
            Field(
                min_length=1,
                max_length=1000,
                description="Coarse-grained task for VLA conditioning.",
            ),
        ],
        subtask: Annotated[
            str,
            Field(
                max_length=1000,
                description=(
                    "Fine-grained instruction; sent as the formal subtask field."
                ),
            ),
        ] = "",
        confirm_motion: bool = False,
        rounds: Annotated[int, Field(ge=1)] = 1,
    ) -> dict[str, Any]:
        """Run flow-mode VLA rounds; every round captures fresh robot state and three RGB views."""

        def invoke():
            return bridge.run_vla(
                task,
                subtask,
                confirm_motion,
                rounds,
            )

        if not confirm_motion:
            return invoke()
        with motions.external_motion("mcp:run_vla"):
            return invoke()

    @register_tool()
    @audit.tool("robot_describe")
    def robot_describe() -> dict[str, Any]:
        """Read System0 interfaces, capabilities, action frames, limits and cameras."""
        return bridge.client.robot.describe()

    @register_tool()
    @audit.tool("robot_status")
    def robot_status() -> dict[str, Any]:
        """Read System0 scene readiness and media status without changing the scene."""
        return bridge.client.robot.status()

    @register_tool()
    @audit.tool("robot_get_video_streams")
    def robot_get_video_streams() -> dict[str, Any]:
        """Read camera stream paths, readiness and WHEP port from the robot RPC."""
        return bridge.client.robot.get_video_streams()

    @register_tool()
    @audit.tool("robot_get_state")
    def robot_get_state() -> dict[str, Any]:
        """Read both arms' current poses, joints, grippers and forces without moving."""
        return bridge.robot_state()

    @register_tool()
    @audit.tool("collision_check")
    def collision_check(
        states: Annotated[
            list[dict[str, Any]] | None,
            Field(
                min_length=1,
                description="Optional ordered joint states. Omit to check the "
                "live robot; one state checks one configuration; multiple "
                "states check a trajectory. Each state uses left_arm and/or "
                "right_arm arrays of six radians, with optional gripper values.",
            ),
        ] = None,
        visualize: Annotated[
            bool,
            Field(
                description="Publish the checked state or trajectory segment "
                "to RViz's display_planned_path topic."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Check the live robot, one joint state, or a joint trajectory.

        The MoveIt group is inferred from the arm fields. Trajectories stop at
        the first invalid point. This is read-only and never commands the robot.
        """
        return bridge.collision_check(states, visualize=visualize)

    @register_tool()
    @audit.tool("robot_get_obs")
    def robot_get_obs(rgb_only: bool = False) -> dict[str, Any]:
        """Save three RGB views and optional depth; depth_available states whether depth exists."""
        return bridge.robot_obs(rgb_only=rgb_only)

    @register_tool()
    @audit.tool("robot_record_status")
    def robot_record_status() -> dict[str, Any]:
        """Read RecorderAct status without starting or stopping a recording."""
        return bridge.record_status()

    @register_tool()
    @audit.tool("robot_record_start")
    def robot_record_start(
        bag_name: Annotated[
            str,
            Field(
                pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$",
                description="Robot-side recording bag name.",
            ),
        ],
        topic_name: Annotated[
            str,
            Field(
                pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$",
                description="Recorder topic/session label.",
            ),
        ] = "mcp_record",
        instruction: Annotated[str, Field(max_length=1000)] = "",
        correlation_id: Annotated[str, Field(max_length=128)] = "",
        collection_id: Annotated[str, Field(max_length=128)] = "",
        task_id: Annotated[str, Field(max_length=128)] = "",
        data_id: Annotated[str, Field(max_length=128)] = "",
        wait_for_idle_timeout_s: Annotated[
            float, Field(ge=0.0, le=1800.0)
        ] = 0.0,
        wait_for_recording_timeout_s: Annotated[
            float, Field(ge=0.0, le=60.0)
        ] = 0.0,
    ) -> dict[str, Any]:
        """Start a robot-side recording and return its recording_token."""
        return bridge.record_start(
            bag_name,
            topic_name,
            instruction,
            correlation_id,
            collection_id,
            task_id,
            data_id,
            wait_for_idle_timeout_s,
            wait_for_recording_timeout_s,
        )

    @register_tool()
    @audit.tool("robot_record_stop")
    def robot_record_stop(
        recording_token: Annotated[str, Field(max_length=256)] = "",
        wait_for_idle_timeout_s: Annotated[
            float, Field(ge=0.0, le=1800.0)
        ] = 0.0,
    ) -> dict[str, Any]:
        """Stop recording; pass StartRecord's token, or empty for recovery fallback."""
        return bridge.record_stop(
            recording_token,
            wait_for_idle_timeout_s,
        )

    @register_tool()
    @audit.tool("execute_action")
    def execute_action(
        actions: list[float] | list[list[float]],
        instruction: str = "",
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Preview or execute control-frame Cartesian targets.

        Accepts one 14D action or an N-by-14 chunk, ordered as left
        [x, y, z, roll, pitch, yaw, gripper] followed by right in the same
        order. Positions use metres, RPY uses radians, and +Z is upward.
        Consecutive targets may translate each arm by at most 0.08 m, so split
        larger moves across multiple chunk entries. Execution is interpolated
        from the current measured state and requires confirm_motion=true.
        """
        def invoke():
            return bridge.execute_action(
                actions,
                instruction,
                confirm_motion,
            )

        if not confirm_motion:
            return invoke()
        with motions.external_motion("mcp:execute_action"):
            return invoke()

    @register_tool()
    @audit.tool("robot_set_grippers")
    def robot_set_grippers(
        left: float,
        right: float,
        duration_s: float = 1.0,
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Preview or set both grippers; execution requires confirm_motion=true."""
        if not confirm_motion:
            return bridge.set_grippers(left, right, duration_s, False)
        with motions.external_motion("mcp:robot_set_grippers"):
            return bridge.set_grippers(left, right, duration_s, True)

    @register_tool()
    @audit.tool("robot_return_home")
    def robot_return_home(
        duration_s: float = 0.0,
        gripper_open_position: float = 0.0,
        gripper_open_duration_s: float = 0.0,
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Preview or return both arms home; execution requires confirm_motion=true."""
        if not confirm_motion:
            return bridge.return_home(
                duration_s,
                gripper_open_position,
                gripper_open_duration_s,
                False,
            )
        with motions.external_motion("mcp:robot_return_home"):
            return bridge.return_home(
                duration_s,
                gripper_open_position,
                gripper_open_duration_s,
                True,
            )

    @register_tool()
    @audit.tool("policy_list")
    def policy_list() -> dict[str, Any]:
        """List allowlisted declarative MCP workflows and their safety declarations."""
        registered = [p for p in policies.list() if _policy_names is None or p["name"] in _policy_names]
        return {
            "policy_dir": str(policies.directory) if policies.directory else "",
            "policy_count": len(registered),
            "policies": registered,
        }

    @register_tool()
    @audit.tool("policy_get")
    def policy_get(name: str) -> dict[str, Any]:
        """Describe one registered policy, including parameters and safety metadata."""
        if _policy_names is not None and name not in _policy_names:
            raise ValueError(f"policy is not supported by this backend: {name}")
        return policies.get(name).to_dict()

    @register_tool()
    @audit.tool("policy_run")
    def policy_run(
        name: str,
        arguments: dict[str, Any] = {},
    ) -> dict[str, Any]:
        """Run one allowlisted policy; registered policies never execute robot motion."""
        if _policy_names is not None and name not in _policy_names:
            raise ValueError(f"policy is not supported by this backend: {name}")
        definition = policies.get(name)
        values = definition.resolve_arguments(arguments)

        if definition.implementation == "backfill_plan_query_images":
            if audit.plan_image_dir is None:
                raise RuntimeError("Plan input-image logging is disabled")
            artifact_root = config.artifact_dir.expanduser().resolve()
            manifest_path = Path(str(values["manifest_path"])).expanduser().resolve(
                strict=True
            )
            if not manifest_path.is_relative_to(artifact_root):
                raise ValueError("manifest_path must be inside artifact_dir")
            document = json.loads(manifest_path.read_text(encoding="utf-8"))
            queries = document.get("queries")
            if not isinstance(queries, list) or not queries:
                raise ValueError("manifest queries must be a non-empty list")
            source = (
                "policy_backfill:"
                f"{document.get('experiment_id', manifest_path.stem)}"
            )
            image_count = 0
            call_ids: list[str] = []
            for query in queries:
                if not isinstance(query, dict):
                    raise ValueError("manifest query must be a mapping")
                call_id = str(query["call_id"])
                observations = query.get("observations")
                if not isinstance(observations, list) or not observations:
                    raise ValueError("manifest observations must be a non-empty list")
                attachments = audit.log_plan_image_backfill(
                    call_id,
                    observations,
                    source=source,
                )
                failures = [
                    item for item in attachments if "attachment_error" in item
                ]
                if failures:
                    raise RuntimeError(
                        f"failed to attach images for {call_id}: {failures}"
                    )
                image_count += len(attachments)
                call_ids.append(call_id)
            return {
                "policy": definition.to_dict(),
                "manifest_path": str(manifest_path),
                "query_count": len(call_ids),
                "image_count": image_count,
                "call_ids": call_ids,
                "executed": False,
            }

        if definition.implementation == "head_rgbd_target_cloud":
            calibration_path = Path(str(values["calibration_path"])).expanduser()
            if not calibration_path.is_absolute():
                calibration_path = definition.source.parent / calibration_path
            result = align_depth_to_color_target_cloud(
                depth_path=str(values["depth_path"]),
                mask_path=str(values["mask_path"]),
                calibration_path=calibration_path,
                output_dir=config.artifact_dir,
                min_depth_mm=int(values["min_depth_mm"]),
                max_depth_mm=int(values["max_depth_mm"]),
                mask_dilation_px=int(values["mask_dilation_px"]),
            )
            return {
                "policy": definition.to_dict(),
                **result,
                "executed": False,
            }

        if definition.implementation == "object_name_to_grasp_pose":
            object_name = str(values["obj_name"]).strip()
            if not object_name or len(object_name) > 200:
                raise ValueError("obj_name must contain 1..200 characters")

            def setting(name: str) -> Any:
                specification = definition.settings.get(name)
                if isinstance(specification, Mapping) and "value" in specification:
                    return specification["value"]
                if specification is None:
                    raise ValueError(
                        f"policy {definition.name} is missing setting {name}"
                    )
                return specification

            def setting_path(name: str) -> Path:
                path = Path(str(setting(name))).expanduser()
                if not path.is_absolute():
                    path = definition.source.parent / path
                return path.resolve()

            d2c_calibration_path = setting_path("d2c_calibration_path")
            handeye_calibration_path = setting_path("handeye_calibration_path")

            observation = bridge.robot_obs()
            state = bridge.robot_state()
            if bool(state.get("busy", False)):
                raise RuntimeError(
                    "robot must be stationary while the Head/Right 16h5 images are captured"
                )
            rgb_paths = observation.get("rgb_paths") or {}
            image_path = str(rgb_paths.get("camera_front") or "")
            right_image_path = str(rgb_paths.get("camera_right") or "")
            depth_path = str(observation.get("depth_path") or "")
            if not image_path or not right_image_path or not depth_path:
                raise RuntimeError(
                    "robot observation is missing Head RGB, Right RGB, or Head depth"
                )
            observation_timestamp_ms = int(observation.get("timestamp_unix_ms") or 0)
            state_timestamp_ms = int(state.get("timestamp_unix_ms") or 0)
            timestamp_skew_ms = abs(state_timestamp_ms - observation_timestamp_ms)
            if timestamp_skew_ms > int(setting("max_observation_state_skew_ms")):
                raise RuntimeError(
                    "robot state is too far from the RGB observation for live hand-eye "
                    f"conversion: skew={timestamp_skew_ms} ms"
                )

            segmentation = bridge.sam3_segment(
                image_path,
                object_name,
                float(setting("confidence_threshold")),
            )
            if not bool(segmentation.get("found", False)):
                return {
                    "policy": definition.to_dict(),
                    "object_name": object_name,
                    "object_found": False,
                    "grasp_found": False,
                    "reason": "SAM3 did not find the requested object",
                    "observation": observation,
                    "segmentation": segmentation,
                    "executed": False,
                }

            instances = segmentation.get("instances") or []
            mask_path = str(instances[0].get("mask_path") or "")
            if not mask_path:
                raise RuntimeError("SAM3 found the object but returned no mask artifact")
            rgbd = align_depth_to_color_target_cloud(
                depth_path=depth_path,
                mask_path=mask_path,
                calibration_path=d2c_calibration_path,
                output_dir=config.artifact_dir,
                min_depth_mm=int(setting("min_depth_mm")),
                max_depth_mm=int(setting("max_depth_mm")),
                mask_dilation_px=int(setting("mask_dilation_px")),
            )
            candidates = bridge.estimate_grasps(
                str(rgbd["pointcloud_path"]),
                mask_path,
                str(rgbd["aligned_depth_path"]),
                rgbd["camera_intrinsics"],
                float(setting("gripper_width_m")),
                int(setting("top_k")),
                str(setting("backend")),
            )
            calibration = load_16h5_calibration(handeye_calibration_path)
            live_calibration = estimate_right_camera_from_head(
                image_path,
                right_image_path,
                calibration,
            )
            transform = right_control_from_head(
                live_calibration,
                state,
                calibration,
            )
            grasp_poses = transform_grasp_poses(
                candidates,
                transform,
                calibration,
            )
            calibration_result = {
                key: value
                for key, value in live_calibration.items()
                if key != "transform_right_camera_from_head"
            }
            calibration_result.update(
                {
                    "method": "live_tag16h5_head_and_right_rgb",
                    "source": calibration["source"],
                    "calibration_date": calibration["calibration_date"],
                    "robot_sn": calibration["robot_sn"],
                    "tag_size_m": calibration["tag_size_m"],
                    "observation_timestamp_unix_ms": observation_timestamp_ms,
                    "state_timestamp_unix_ms": state_timestamp_ms,
                    "observation_state_skew_ms": timestamp_skew_ms,
                    "transform_right_camera_from_head": live_calibration[
                        "transform_right_camera_from_head"
                    ].tolist(),
                    "transform_right_control_from_head": transform.tolist(),
                    "tcp_offset_from_flange_m": calibration[
                        "tcp_offset_from_flange_m"
                    ].tolist(),
                    "grasp_rotation_correction": "Rx(pi)",
                }
            )

            return {
                "policy": definition.to_dict(),
                "object_name": object_name,
                "object_found": True,
                "grasp_found": bool(grasp_poses),
                "grasp_pose": grasp_poses[0] if grasp_poses else None,
                "grasp_poses": grasp_poses,
                "grasp_candidates": candidates,
                "candidate_count": len(candidates),
                "source_camera_frame": rgbd["frame_id"],
                "output_control_frame": "right_arm_neutral",
                "calibration": calibration_result,
                "observation": observation,
                "robot_state": state,
                "segmentation": segmentation,
                "rgbd": rgbd,
                "executed": False,
            }

        raise RuntimeError(
            f"policy implementation is not registered: {definition.implementation}"
        )

    return mcp


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Robot Toolset MCP bridge")
    parser.add_argument(
        "--config",
        default=os.environ.get("ROBOT_TOOLSET_CONFIG", ""),
        help="deployment YAML, e.g. config/server.yaml",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=None,
        help="override the transport configured in YAML",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind host (streamable-http only)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP bind port (streamable-http only)",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    config_path = args.config or None
    if config_path is None:
        source_default = Path(__file__).resolve().parents[2] / "mcp.yaml"
        if source_default.is_file():
            config_path = str(source_default)
    config = load_config(config_path)
    transport = args.transport or config.transport
    if transport not in ("stdio", "streamable-http"):
        raise ValueError(
            "MCP transport must be 'stdio' or 'streamable-http', "
            f"got {transport!r}"
        )
    server = build_mcp(
        config,
        http_host=args.host or config.http_host,
        http_port=args.port or config.http_port,
    )
    server.run(transport=transport)


if __name__ == "__main__":
    main()
