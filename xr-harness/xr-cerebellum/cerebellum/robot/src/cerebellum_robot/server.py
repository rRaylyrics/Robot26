"""FastMCP server exposing the cerebellum robot toolset clients."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from .audit import ToolAuditLogger
from .bridge import ToolsetBridge
from .config import McpConfig, load_config
from .policy import PolicyRegistry, extract_replay_observations


INSTRUCTIONS = """
Use the perception tools for SAM3 segmentation, CAD-free object localization,
6D pose, grasp estimation, synchronous VLM queries, and synchronous VLA
inference. The plan tool predicts the current and next robot subtask from one
or three ordered, synchronized observations; its output is advisory and must
never be sent directly to an actuator. RGB/depth/mask/camera inputs are local file paths on
the machine running this MCP server. Depth must be aligned to RGB when using a
2D mask. Robot motion tools only execute when confirm_motion=true; inspect the
current robot state and preview targets first. Never invent camera extrinsics or
coordinate-frame transforms. VLA inference alone never moves the robot;
infer-and-execute follows the same explicit motion-confirmation rule.
Use policy_list/policy_get to inspect registered declarative workflows before
policy_run. Registered policies are allowlisted and declare robot_motion=false.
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


def build_mcp(
    config: McpConfig,
    *,
    http_host: str = "127.0.0.1",
    http_port: int = 8000,
) -> FastMCP:
    bridge = ToolsetBridge(config)
    audit = ToolAuditLogger(
        config.log_path,
        plan_image_dir=(
            config.plan_log_image_dir if config.plan_log_input_images else None
        ),
        plan_allowed_image_roots=config.plan_allowed_image_roots,
    )
    policies = PolicyRegistry(config.policy_dir)
    mcp = FastMCP(
        "robot-toolset",
        instructions=INSTRUCTIONS,
        host=http_host,
        port=http_port,
        stateless_http=True,
        json_response=True,
    )

    @mcp.tool()
    @audit.tool("toolset_health")
    def toolset_health(
        services: list[str] = ["sam3", "pose", "grasp", "robot"],
    ) -> dict[str, Any]:
        """Check configured gRPC services independently; one failure does not hide others."""
        return bridge.health(services)

    @mcp.tool()
    @audit.tool("sam3_detect")
    def sam3_detect(
        image_path: str,
        prompt: str,
        confidence_threshold: float = 0.5,
    ) -> dict[str, Any]:
        """Detect all matching objects in one RGB image and return boxes, not masks."""
        return bridge.sam3_detect(image_path, prompt, confidence_threshold)

    @mcp.tool()
    @audit.tool("sam3_segment")
    def sam3_segment(
        image_path: str,
        prompt: str,
        confidence_threshold: float = 0.5,
    ) -> dict[str, Any]:
        """Segment the best matching object; saves its mask as a reusable PNG artifact."""
        return bridge.sam3_segment(image_path, prompt, confidence_threshold)

    @mcp.tool()
    @audit.tool("sam3_segment_all")
    def sam3_segment_all(
        image_path: str,
        prompt: str,
        confidence_threshold: float = 0.5,
    ) -> list[dict[str, Any]]:
        """Segment every matching object and save each mask as a PNG artifact."""
        return bridge.sam3_segment_all(image_path, prompt, confidence_threshold)

    @mcp.tool()
    @audit.tool("object_locate")
    def object_locate(
        image_path: str,
        depth_path: str,
        prompt: str,
        camera_intrinsics: dict[str, float],
        confidence_threshold: float = 0.5,
        frame_id: str = "",
        min_depth_m: float = 0.05,
        max_depth_m: float = 10.0,
        min_valid_pixels: int = 20,
    ) -> dict[str, Any]:
        """Run SAM3 then CAD-free RGB-D localization; output XYZ is in frame_id/camera frame."""
        return bridge.locate_object(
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

    @mcp.tool()
    @audit.tool("object_locate_from_mask")
    def object_locate_from_mask(
        mask_path: str,
        depth_path: str,
        camera_intrinsics: dict[str, float],
        prompt: str = "",
        frame_id: str = "",
        min_depth_m: float = 0.05,
        max_depth_m: float = 10.0,
        min_valid_pixels: int = 20,
    ) -> dict[str, Any]:
        """CAD-free localization from an existing mask PNG and RGB-aligned depth."""
        return bridge.locate_from_mask(
            mask_path,
            depth_path,
            camera_intrinsics,
            prompt,
            frame_id,
            min_depth_m,
            max_depth_m,
            min_valid_pixels,
        )

    @mcp.tool()
    @audit.tool("object_pose_estimate")
    def object_pose_estimate(
        image_path: str,
        depth_path: str,
        prompt: str,
        camera_intrinsics: dict[str, float],
        mesh_path: str = "",
        server_mesh_path: str = "",
        backend: str = "foundationpose",
        confidence_threshold: float = 0.5,
    ) -> dict[str, Any]:
        """Estimate T_camera_from_object; FoundationPose requires depth and a CAD mesh."""
        return bridge.estimate_object_pose(
            image_path,
            depth_path,
            prompt,
            camera_intrinsics,
            mesh_path,
            server_mesh_path,
            backend,
            confidence_threshold,
        )

    @mcp.tool()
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

    @mcp.tool()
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

    @mcp.tool()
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

    @mcp.tool()
    @audit.tool("vla_infer")
    def vla_infer(
        instruction: str,
        views: dict[str, str],
        state: dict[str, Any] | None = None,
        timeout_s: float = 120.0,
        image_quality: int = 90,
        skip_first_step: bool = True,
        max_action_steps: int = 256,
    ) -> dict[str, Any]:
        """Synchronously infer one Wall-X 14D action chunk without robot motion."""
        return bridge.vla_infer(
            instruction,
            views,
            state,
            timeout_s,
            image_quality,
            skip_first_step,
            max_action_steps,
        )

    @mcp.tool()
    @audit.tool("vla_infer_and_execute")
    def vla_infer_and_execute(
        instruction: str,
        views: dict[str, str],
        state: dict[str, Any] | None = None,
        timeout_s: float = 120.0,
        image_quality: int = 90,
        skip_first_step: bool = True,
        max_action_steps: int = 256,
        control_dt_s: float = 0.0,
        interpolation: int = 0,
        interpolation_mode: str = "",
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Synchronously infer and optionally execute VLA; motion needs explicit confirmation."""
        return bridge.vla_infer_and_execute(
            instruction,
            views,
            state,
            timeout_s,
            image_quality,
            skip_first_step,
            max_action_steps,
            control_dt_s,
            interpolation,
            interpolation_mode,
            confirm_motion,
        )

    @mcp.tool()
    @audit.tool("robot_health")
    def robot_health() -> dict[str, Any]:
        """Check robot RPC readiness and current lease/busy status without moving."""
        return bridge.robot_health()

    @mcp.tool()
    @audit.tool("robot_get_state")
    def robot_get_state() -> dict[str, Any]:
        """Read both arms' current poses, joints, grippers and forces without moving."""
        return bridge.robot_state()

    @mcp.tool()
    @audit.tool("robot_get_obs")
    def robot_get_obs(with_depth: bool = False) -> dict[str, Any]:
        """Read three RGB views and save them as local image artifacts.

        ``with_depth=True`` additionally fetches head depth and saves a
        ``*-depth.png`` artifact (needed by object_locate / object_pose_estimate
        / grasp_estimate).  Default False: the VLA loop does not consume depth
        and fetching it costs a four-stream alignment + a depth read per cycle.
        """
        return bridge.robot_obs(with_depth=bool(with_depth))

    @mcp.tool()
    @audit.tool("robot_record_status")
    def robot_record_status() -> dict[str, Any]:
        """Read RecorderAct status without starting or stopping a recording."""
        return bridge.record_status()

    @mcp.tool()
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

    @mcp.tool()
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

    @mcp.tool()
    @audit.tool("robot_replay_status")
    def robot_replay_status() -> dict[str, Any]:
        """Query the robot-side rolling RGB/state store and its timestamp range.

        Sampling is on demand: running=false at idle is normal, not a fault —
        the robot writes nothing to disk until robot_replay_start is called.
        Stored samples stay readable while stopped; compare
        latest_timestamp_unix_ms against the current time to judge freshness.
        """
        return bridge.replay_status()

    @mcp.tool()
    @audit.tool("robot_replay_start")
    def robot_replay_start(
        window_s: float = 30.0,
        sample_hz: float = 5.0,
        clear_buffer: bool = False,
    ) -> dict[str, Any]:
        """Start/configure the robot-side disk replay store; this never moves the robot.

        Until this is called the robot stores nothing at idle; get_frame/get_clip
        then return the tail of the previous run. Note that starting re-trims the
        buffer to the new window, so read the old tail before you start a new one.
        A window with no owner stops itself after replay_idle_close_s (default
        300 s) without a frame read — call start again to resume. This never
        moves the robot.
        """
        return bridge.replay_start(window_s, sample_hz, clear_buffer)

    @mcp.tool()
    @audit.tool("robot_replay_stop")
    def robot_replay_stop(clear_buffer: bool = False) -> dict[str, Any]:
        """Stop robot-side replay capture; stored samples remain unless clear_buffer=true."""
        return bridge.replay_stop(clear_buffer)

    @mcp.tool()
    @audit.tool("robot_replay_get_frame")
    def robot_replay_get_frame(
        timestamp_unix_ms: int = 0,
        offset_ms: int = 0,
    ) -> dict[str, Any]:
        """Fetch the nearest synchronized RGB/state sample by timestamp plus offset.

        With timestamp_unix_ms=0 and offset_ms=0 this is the newest stored sample,
        which may be the last run's tail rather than live: check
        robot_replay_status first, and call robot_replay_start when you need
        genuinely live frames.
        """
        return bridge.replay_get_frame(timestamp_unix_ms, offset_ms)

    @mcp.tool()
    @audit.tool("robot_replay_get_clip")
    def robot_replay_get_clip(
        start_timestamp_unix_ms: int = 0,
        start_offset_ms: int = -30_000,
        duration_ms: int = 30_000,
        max_samples: int = 1000,
        transcode_mp4: bool = True,
    ) -> dict[str, Any]:
        """Fetch a robot-side time range and save three local MJPEG/MP4 streams plus state.

        Like robot_replay_get_frame, this reads whatever is stored: with no window
        running that is the last run's tail, not live video.
        """
        return bridge.replay_get_clip(
            start_timestamp_unix_ms,
            start_offset_ms,
            duration_ms,
            max_samples,
            transcode_mp4,
        )

    @mcp.tool()
    @audit.tool("robot_camera_point_to_action")
    def robot_camera_point_to_action(
        point_xyz: list[float],
        camera_frame: str = "head",
        arm: str = "right",
        orientation_mode: str = "keep_current",
        orientation_rpy: list[float] = [],
        approach_offset_xyz: list[float] = [],
        gripper_command: float | None = None,
    ) -> dict[str, Any]:
        """Convert one calibrated head-camera XYZ point to a 14D action without moving."""
        return bridge.camera_point_to_action(
            point_xyz,
            camera_frame,
            arm,
            orientation_mode,
            orientation_rpy,
            approach_offset_xyz,
            gripper_command,
        )

    @mcp.tool()
    @audit.tool("robot_camera_grasp_to_action_chunk")
    def robot_camera_grasp_to_action_chunk(
        grasp: dict[str, Any],
        camera_frame: str = "head",
        arm: str = "auto",
        pregrasp_distance_m: float = 0.10,
        retreat_distance_m: float = 0.10,
        approach_axis: int = 0,
        approach_sign: int = 1,
        approach_vector: list[float] = [],
        open_gripper_command: float | None = None,
        close_gripper_command: float | None = None,
        max_translation_step_m: float = 0.05,
        max_rotation_step_rad: float = 0.25,
    ) -> dict[str, Any]:
        """Plan a calibrated pregrasp/grasp/retreat 14D chunk; never moves the robot."""
        return bridge.camera_grasp_to_action_chunk(
            grasp,
            camera_frame,
            arm,
            pregrasp_distance_m,
            retreat_distance_m,
            approach_axis,
            approach_sign,
            approach_vector,
            open_gripper_command,
            close_gripper_command,
            max_translation_step_m,
            max_rotation_step_rad,
        )

    @mcp.tool()
    @audit.tool("robot_execute_action_chunk")
    def robot_execute_action_chunk(
        actions: list[list[float]],
        instruction: str = "",
        control_dt_s: float = 0.0,
        interpolation: int = 0,
        interpolation_mode: str = "",
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Preview or execute 14D dual-arm actions; execution requires confirm_motion=true."""
        return bridge.execute_action_chunk(
            actions,
            instruction,
            control_dt_s,
            interpolation,
            interpolation_mode,
            confirm_motion,
        )

    @mcp.tool()
    @audit.tool("robot_set_grippers")
    def robot_set_grippers(
        left: float,
        right: float,
        duration_s: float = 1.0,
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Preview or set both grippers; execution requires confirm_motion=true."""
        return bridge.set_grippers(
            left, right, duration_s, confirm_motion
        )

    @mcp.tool()
    @audit.tool("robot_return_home")
    def robot_return_home(
        duration_s: float = 0.0,
        gripper_open_position: float = 0.0,
        gripper_open_duration_s: float = 0.0,
        confirm_motion: bool = False,
    ) -> dict[str, Any]:
        """Preview or return both arms home; execution requires confirm_motion=true."""
        return bridge.return_home(
            duration_s,
            gripper_open_position,
            gripper_open_duration_s,
            confirm_motion,
        )

    @mcp.tool()
    @audit.tool("robot_safe_stop")
    def robot_safe_stop(reason: str = "mcp_safe_stop") -> dict[str, Any]:
        """Immediately request the robot RPC safety stop; no control lease is required."""
        return bridge.safe_stop(reason)

    @mcp.tool()
    @audit.tool("policy_list")
    def policy_list() -> dict[str, Any]:
        """List allowlisted declarative MCP workflows and their safety declarations."""
        registered = policies.list()
        return {
            "policy_dir": str(policies.directory) if policies.directory else "",
            "policy_count": len(registered),
            "policies": registered,
        }

    @mcp.tool()
    @audit.tool("policy_get")
    def policy_get(name: str) -> dict[str, Any]:
        """Describe one registered policy, including parameters and safety metadata."""
        return policies.get(name).to_dict()

    @mcp.tool()
    @audit.tool("policy_run")
    def policy_run(
        name: str,
        arguments: dict[str, Any] = {},
    ) -> dict[str, Any]:
        """Run one allowlisted policy; registered policies never execute robot motion."""
        definition = policies.get(name)
        values = definition.resolve_arguments(arguments)

        if definition.implementation == "plan_latest_replay":
            task = str(values["task"]).strip()
            previous_subtask = str(values["previous_subtask"])
            language = str(values["language"])
            duration_ms = int(values["duration_ms"])
            predict_time = bool(values["predict_time"])
            max_new_tokens = int(values["max_new_tokens"])
            if not task or len(task) > 2_000:
                raise ValueError("task must contain 1..2000 characters")
            if len(previous_subtask) > 500:
                raise ValueError("previous_subtask must contain at most 500 characters")
            if language not in {"en", "zh"}:
                raise ValueError("language must be en or zh")
            if not 200 <= duration_ms <= 30_000:
                raise ValueError("duration_ms must be in [200, 30000]")
            if not 1 <= max_new_tokens <= 512:
                raise ValueError("max_new_tokens must be in [1, 512]")

            clip: dict[str, Any] | None = None
            observations: list[dict[str, Any]] | None = None
            used_duration_ms = duration_ms
            replay_attempts = 0
            for replay_attempts in range(1, 4):
                clip = robot_replay_get_clip(
                    start_timestamp_unix_ms=0,
                    start_offset_ms=-used_duration_ms,
                    duration_ms=used_duration_ms,
                    max_samples=100,
                    transcode_mp4=False,
                )
                if int(clip.get("sample_count", 0)) >= 3:
                    observations = extract_replay_observations(clip)
                    break
                used_duration_ms = min(
                    30_000,
                    max(used_duration_ms + 800, used_duration_ms * 2),
                )
            if clip is None or observations is None:
                sample_count = int(clip.get("sample_count", 0)) if clip else 0
                raise RuntimeError(
                    "Replay did not provide three samples after "
                    f"{replay_attempts} attempts; last sample_count={sample_count}"
                )
            analysis = plan(
                task=task,
                observations=[PlanObservation(**item) for item in observations],
                previous_subtask=previous_subtask,
                language=language,
                predict_time=predict_time,
                max_new_tokens=max_new_tokens,
            )
            return {
                "policy": definition.to_dict(),
                "clip_output_dir": clip["output_dir"],
                "clip_sample_count": clip["sample_count"],
                "requested_duration_ms": duration_ms,
                "used_duration_ms": used_duration_ms,
                "replay_attempts": replay_attempts,
                "frame_indices": [
                    int(item["frame_index"]) for item in observations
                ],
                "plan": analysis,
                "executed": False,
            }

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

        raise RuntimeError(
            f"policy implementation is not registered: {definition.implementation}"
        )

    return mcp


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Robot Toolset MCP bridge")
    parser.add_argument(
        "--config",
        default=os.environ.get("CEREBELLUM_ROBOT_CONFIG", ""),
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
