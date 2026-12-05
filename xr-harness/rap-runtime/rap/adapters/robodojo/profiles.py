"""Capabilities for the loaded dual-X5 simulator."""
from ...model import struct, dictionary
from ...protocol import rap_pb2 as pb

from .constants import TRACK_LOSS_STEPS, TRACK_POSITION_ERROR_M, TRACK_ROTATION_ERROR_RAD
from .constants import (ARMS, CAMERAS, CAMERA_MOUNT, CAMERA_SIDE,
                       CAMERA_VIEW, GRIPPER_OF_ARM, SIDE_OF_ARM)

EEF_FRAME_DESCRIPTION = (
    "Absolute end-effector pose [x, y, z, qx, qy, qz, qw]: metres and XYZW quaternion "
    "in environment_world, the SAME environment frame and origin for left and right arms, "
    "not an arm-base frame, camera frame or relative displacement. +X points from the left "
    "arm toward the right arm; +Y points from the robot side into the table workspace; +Z is up "
    "in the configured RoboDojo dual-X5 layout. (0,0,0) is the environment scene origin at "
    "the ground reference, not the tabletop or either arm base. The same pose denotes the "
    "same world location/orientation for either arm. Selecting instance_id changes only the "
    "executing arm: do not mirror coordinates/quaternion signs or subtract the arm base. "
    "RAP/native planning performs the world-to-base transform internally. Native RoboDojo "
    "uses WXYZ internally; RAP inputs and end_pose outputs use XYZW, so do not reorder them. "
    "This is the fixed grasp-center TCP derived from USD finger contact geometry. RAP converts it to the native EEF link for planning; it is not an object centre or grasp-success claim."
)

GRIPPER_DESCRIPTION = (
    "Commands retain native RoboDojo/VLA normalization: clamp u to [0,1], then X5 drive "
    "target = -0.01 + 0.054*u metres. Agent state/measured.gripper is instead physical "
    "opening in [0,1]: clip(actual primary finger position / 0.044,0,1) for X5. "
    "Physical closure reads 0 and full opening reads 1. gripper_native is the last "
    "feedback-limited native drive, matching official ObsManager policy "
    "state, NOT measured opening or the original RAP request. VLA observations use gripper_native. "
    "Omitting gripper on arm motion retains the last executed RAP gripper target, including closing preload, until explicitly changed or reset. "
    "Command and observed fractions differ: command 0.5 reaches physical gripper about "
    "0.386364. Compare against effective_target_gripper, the joint-limit-clipped target "
    "in physical opening units, not target_gripper (native command). "
    "Read gripper_physical.jaw_opening_m for total inner-face gap; opening_m is only primary finger travel. Describe arm state semantics.tcp_geometry.jaw_opening gives the asset-derived formula and range. Read gripper_physical for finger positions/closed state. Closed/reached/error do not "
    "establish contact or a held object; grasp_status is unknown."
)


def object_schema(properties=None, required=()):
    return dict(type="object", properties=properties or {}, required=list(required), additionalProperties=False)


def capabilities(control_dt_s, joint_counts, *, camera_calibration, tcp_frames, rgb_stream=False, simulation_clock=False):
    number = {"type": "number"}
    matrix = {"type": "array", "minItems": 4, "maxItems": 4, "items": {
        "type": "array", "minItems": 4, "maxItems": 4, "items": number}}
    pose = {"type": "array", "items": number, "minItems": 7, "maxItems": 7,
            "description": EEF_FRAME_DESCRIPTION}
    opening = {"type": "number", "description": GRIPPER_DESCRIPTION}
    observed_opening = {"type": "number", "minimum": 0, "maximum": 1,
                        "description": "Physical opening fraction; X5 clip(q_actual/0.044,0,1). " + GRIPPER_DESCRIPTION}
    require_gripper = {"type": "boolean", "default": False, "description":
        "Also require the measured finger opening to reach its target for arm action target_reached. "
        "By default arm motion is judged on the arm; check gripper_reached separately."}
    native_opening = {"type": "number", "minimum": 0, "maximum": 1,
                      "description": "Last feedback-limited native drive in [0,1], matching official policy observation; not the original RAP request, measured opening or grasp detection."}
    physical = {"type": "object", "description": "Actual prismatic finger joints; not an estimated object width.",
        "properties": {
            "joint_names": {"type": "array", "items": {"type": "string"}},
            "joint_positions_m": {"type": "array", "items": number},
            "joint_limits_m": {"type": "array", "items": {"type": "array", "items": number}},
            "opening_m": {"type": "number", "description": "Primary finger travel from physical closed limit, NOT total jaw gap."},
            "jaw_opening_m": {"type": "number", "description": "Total inner finger contact-plane gap from asset geometry and both measured finger joints, in metres; not object width or grasp detection."},
            "opening_normalized": observed_opening,
            "opening_reference": {"type": "string"},
            "closed": {"type": "boolean", "description": "All finger joints within closed_tolerance_m of their closed limits; NOT grasp success."},
            "closed_tolerance_m": number,
            "reachable_normalized_range": {"type": "array", "items": number, "description": "Reachable native policy range, not physical opening fraction."},
            "grasp_status": {"const": "unknown"}}}
    result = {"type": "object", "required": ["episode_id", "executed_steps", "feedback", "completion"],
              "properties": {"episode_success": {"type": "boolean", "description": "Official episode success, not target arrival."},
                  "stream_end_reason": {"const": "episode_succeeded", "description": "Official success ended the stream early; remaining targets were not executed. Measured target_reached remains unchanged."},
                  "planned_steps": {"type": "integer", "description": "RAP-computed maximum control steps, including settling; executed_steps may be lower."}, "feedback": {"type": "object", "additionalProperties": {
                  "type": "object", "properties": {
                      "gripper_error": {"type": "number", "description": "Maximum per-finger error to the effective physical target, in native normalized units; tolerance 0.1."},
                      "target_gripper": opening,
                      "effective_target_gripper": {"type": "number", "description": "Primary joint-limit-clipped target in physical opening units, comparable to measured.gripper."},
                      "gripper_target": {"type": "object", "description": "requested_joint_positions_m, effective_joint_positions_m, effective_normalized (physical), effective_native_normalized and limited; requested drive targets remain unchanged."},
                      "gripper_physical_error_m": {"type": "number", "description": "Maximum per-finger error to the effective target in metres."},
                      "arm_reached": {"type": "boolean", "description": "Arm pose or joints within tolerance, for arm motion targets."},
                      "gripper_reached": {"type": "boolean"},
                      "grasp_status": {"const": "unknown"},
                      "measured": {"type": "object", "properties": {"gripper": observed_opening, "gripper_native": native_opening, "gripper_physical": physical}}}}},
                  "recording": {"type": "object", "description":
                  "Terminal-only automatic clip metadata: status/error, action_id, recording_id, files "
                  "with server path, frames, duration_s and size_bytes; state_trace references the frame-aligned gzip JSONL for offline review."}}}
    items = []

    def add(instance, capability, kind, profile, input_schema, output, **semantics):
        dependencies, resources = [], []
        if kind == "action":
            dependencies.append(pb.CapabilityDependency(
                target=pb.TargetRef(instance_id=instance, capability="state"),
                reason="Planning/timing and completion feedback require this device's measured state; "
                       "the worker reads it directly, without a recursive State.Read call."))
            resources.append(instance)
            if instance in ARMS:
                # Arm actions can command the coupled gripper in the same batch.
                resources.append(GRIPPER_OF_ARM[instance])
            semantics["resource_scope"] = (
                "Explicit command resources; arm actions reserve their optional gripper conservatively. "
                "RoboDojo also advances one shared environment and may hold omitted arms: "
                "Runtime serializes all actions/reset/stop, even for disjoint device resources.")
        version = 3 if kind == "action" else 2
        if capability == "move_eef":
            version = 4
        items.append(pb.CapabilityInstance(instance_id=instance, capability=capability,
            dependencies=dependencies, dependencies_complete=False, resources=resources,
            verification="simulated", definition=pb.CapabilityDefinition(
                profile=f"rap://robodojo/{profile}/v{version}", summary=capability,
                kind=kind, access="write" if kind == "action" else "read", input=struct(input_schema), output=struct(output),
                semantics=struct(semantics))))

    if simulation_clock:
        add('simulation', 'clock', 'state', 'episode-clock', object_schema(), object_schema({
            'episode_id': {'type': 'string'}, 'physics_step': {'type': 'integer', 'minimum': 0},
            'physics_dt_s': {'type': 'number', 'exclusiveMinimum': 0},
            'decimation': {'type': 'integer', 'minimum': 1},
            'simulation_time_s': {'type': 'number', 'minimum': 0}},
            ['episode_id', 'physics_step', 'physics_dt_s', 'decimation', 'simulation_time_s']),
            recording_clock={'kind': 'simulation', 'unit': 's', 'time_field': 'simulation_time_s',
                'epoch_field': 'episode_id', 'advancement': 'completed native physics steps only; reads, inference and idle do not advance the world'},
            source='native completed env.step counter * configured physics_dt_s; epoch begins after reset initialization', max_rate_hz=20)
        add('simulation', 'recording_frame', 'observation', 'recording-frame', object_schema(),
            {'type': 'object', 'required': ['clock', 'images', 'states', 'capture_id']},
            payload='simulation_synchronized_frame', max_rate_hz=25,
            synchronization='all camera pixels and measured state from one owner-thread capture at a completed native physics step',
            time_axis='physics_step * physics_dt_s; episode_id is the epoch',
            sampling='latest completed control frame; missing frames reported, never interpolated',
            idle='same physics step reuses original capture identity and timestamps',
            preview='independent WHEP is not an exposure clock; Read never advances physics')
    for arm in ARMS:
        common = dict(side=SIDE_OF_ARM[arm], reference_frame="environment_world",
                      tool_reference="grasp_center",
                      pose_format="xyz_xyzw", position_unit="m", gripper_unit="normalized_0_1",
                      coordinate_convention=EEF_FRAME_DESCRIPTION,
                      gripper_feedback=GRIPPER_DESCRIPTION,
                      gripper_range=[0, 1], gripper_out_of_range="clamp", control_dt_s=control_dt_s)
        add(arm, "move_joints", "action", "move-joints", object_schema({
            "expected_episode_id": {"type": "string", "minLength": 1},
            "joint_positions": {"type": "array", "items": number, "minItems": joint_counts[arm], "maxItems": joint_counts[arm],
                                "description": "Joint angles in radians, ordered as state.joints_pos; not XYZ or an EEF pose. Preserve the VLA arm binding; do not mirror joint values when selecting an arm."},
            "gripper": opening,
            "require_gripper_reached": require_gripper,
            "completion": {"enum": ["target_reached", "commands_sent"], "default": "target_reached",
                           "description": "Check measured joint arrival after the native control interval. commands_sent acknowledges dispatched commands only; neither option adds a wait for arrival."},
            "joint_tolerance_rad": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.2},
        }, ["joint_positions"]), result, joint_unit="rad", joint_order="same as state.joints_pos",
            gripper_unit="normalized_0_1", gripper_range=[0, 1], gripper_out_of_range="clamp",
            gripper_feedback=GRIPPER_DESCRIPTION,
            execution="official EvalEnv.process_control_info: first 80% of physics samples interpolate measured joints to target, last 20% hold; no RAP velocity/acceleration/jerk limits, IK or path collision checking",
            control_dt_s=control_dt_s, duration="one native control interval for joint-only batches, independent of target distance; no extra settling or steps input; mixed EEF batches last for the EEF path",
            default_completion="target_reached", default_joint_tolerance_rad=0.05,
            synchronous_targets=True, pausable=False)
        add(arm, "move_eef", "action", "move-eef", object_schema({
            "target_pose": pose, "gripper": opening,
            "mode": {"enum": ["plan", "track"], "default": "plan",
                     "description": "plan follows a collision-checked path; track applies a rate-limited native IK reference without path collision checking."},
            "require_gripper_reached": require_gripper,
            "completion": {"enum": ["target_reached", "commands_sent"], "default": "target_reached",
                           "description": "Planned arm motion defaults to measured arrival. Explicit commands_sent only acknowledges dispatched commands; track defaults to commands_sent and also accepts explicit target_reached."},
            "position_tolerance_m": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.1},
            "orientation_tolerance_rad": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
            "stop_on_tracking_loss": {"type": "boolean", "default": False},
        }, ["target_pose"]), result, **common, pausable=True,
            tracking_loss=dict(position_error_m=TRACK_POSITION_ERROR_M, orientation_error_rad=TRACK_ROTATION_ERROR_RAD,
                consecutive_steps=TRACK_LOSS_STEPS, scope="per arm, consecutive guarded tracking intervals in the same Write"),
            cancellation="between_official_action_steps; planning and current step are not preempted",
            trajectory="plan uses official cuRobo plan_path and executes every physics-dt waypoint and velocity without re-interpolation; track dispatches bounded joint references toward the native IK goal",
            collision_scope="official cuRobo configured robot collision spheres and table cuboid; self_collision_check=True; does not scan USD scene geometry or add camera stands, other arms, movable objects or grasped attachments",
            duration="track dispatches one control interval for commands_sent or waits up to 0.4 simulated seconds for measured target_reached; plan executes the native path plus up to 0.4 s settling, ending early on stable feedback; no steps input; reject before motion if remaining episode budget is insufficient",
            default_completion="target_reached", track_completion="commands_sent", track_completions=["commands_sent", "target_reached"],
            track_reference="the lower of 0.8 rad/s and the loaded joint velocity limit, 2 rad/s^2 reference acceleration, sampled at native physics dt; on Isaac 6.1 cuRobo is seeded from the last executed IK branch",
            default_position_tolerance_m=0.02, default_orientation_tolerance_rad=0.1,
            gripper_tolerance=0.1, step_accounting="one completed interpolation row = one official action",
            synchronous_targets=True, omitted_arms="hold measured joints in plan; brake the previous track reference to rest in track; retain gripper targets",
            target_frame=tcp_frames[arm]['tcp_frame'],
            clearance="Grasp TCP is not the fingertips. Read arm state semantics.tcp_geometry.fingertip_extent and per-finger collision bounds; TCP above a surface does not imply finger clearance. Offset is expressed in TCP coordinates, not world Z.",
            native_target_conversion="T_world_eef_target = T_world_tcp_target @ inverse(T_eef_tcp); performed inside RAP before native planning.")
        add(GRIPPER_OF_ARM[arm], "set_gripper_position", "action", "set-gripper", object_schema({
            "position": opening,
            "completion": {"enum": ["target_reached", "commands_sent"], "default": "commands_sent"},
        }, ["position"]), result, **common, pausable=False, default_completion="commands_sent",
            duration="RAP uses measured finger travel and asset velocity limits plus up to 0.4 s settling; stable contact-blocked fingers end without claiming grasp success; no steps input")
        add(GRIPPER_OF_ARM[arm], "state", "state", "gripper-state", object_schema(),
            object_schema({"position": observed_opening, "commanded_position": native_opening,
                           "physical": physical, "episode_id": {"type": "string"},
                           "simulation_step": {"type": "integer"}},
                          ["position", "commanded_position", "physical", "episode_id", "simulation_step"]),
            position_unit="normalized_0_1", position_source="measured physical opening",
            jaw_opening=tcp_frames[arm].get("tcp_geometry", {}).get("jaw_opening", {}),
            command_normalization="native_policy", internal_joints="coupled fingers, not independent devices",
            max_rate_hz=20, timestamp_quality="wall clock at simulation snapshot acquisition")
        add(arm, "state", "state", "arm-state", object_schema(),
            object_schema({"end_pose": pose, "gripper": observed_opening, "gripper_native": native_opening, "gripper_physical": physical,
                           "tcp_frame": {"type": "string"}, "T_world_tcp": matrix,
                           "eef_frame": {"type": "string"}, "T_world_eef": matrix, "eef_pose": pose,
                           "capture_id": {"type": "string"},
                           "joints_pos": {"type": "array", "items": number},
                           "episode_id": {"type": "string"}, "simulation_step": {"type": "integer"}},
                          ["end_pose", "gripper", "gripper_native", "joints_pos", "episode_id", "simulation_step", "tcp_frame", "T_world_tcp", "capture_id", "eef_frame", "T_world_eef", "eef_pose"]),
            **tcp_frames[arm],
            **common, gripper_normalization="physical_joint_limits",
            vla_gripper_field="gripper_native", vla_gripper_normalization="native_policy", max_rate_hz=20, timestamp_quality="wall clock at simulation snapshot acquisition")
    for camera in CAMERAS:
        if rgb_stream:
            add(camera, "rgb_stream", "state", "rgb-stream", object_schema(),
                object_schema({
                    "url": {"type": "string", "format": "uri"},
                    "transport": {"enum": ["http", "whep"]}, "encoding": {"enum": ["mjpeg", "h264"]},
                    "media_type": {"type": "string"}, "instance_id": {"type": "string"},
                    "max_rate_hz": {"type": "number"},
                }, ["url", "transport", "encoding", "media_type", "instance_id", "max_rate_hz"]),
                read_mode="ONCE recommended; returns a stream descriptor, not image bytes",
                max_rate_hz=25, lossless=False, purpose="preview; use rgb for lossless model observations",
                synchronization="independent camera streams; preview is not frame-synchronized; use State.Read for aligned RGBD",
                lifecycle="URL valid while this deployment is running; reconnect after capture interruption",
                timestamp_quality="descriptor read time, not image capture time")
        add(camera, "rgb", "observation", "rgb-image", object_schema(),
            {"type": "string", "contentEncoding": "binary", "contentMediaType": "image/png"},
            encoding="png", lossless=True, max_rate_hz=20, color_space="RGB",
            mount=CAMERA_MOUNT[camera], view=CAMERA_VIEW[camera],
            role=[CAMERA_VIEW[camera]],
            timestamp_quality="wall clock at simulation snapshot acquisition")
        add(camera, "depth", "observation", "depth-image", object_schema(),
            {"type": "string", "contentEncoding": "binary", "contentMediaType": "application/x-npy"},
            encoding="npy", dtype="float32", unit="m", depth_kind="distance_to_image_plane",
            invalid_pixels="nonfinite or nonpositive", max_rate_hz=20,
            synchronization="same raw capture as RGB and camera_geometry in a single Read")
        add(camera, "camera_geometry", "state", "camera-geometry", object_schema(),
            {"type": "object", "required": ["K", "T_world_camera", "width", "height",
                "episode_id", "simulation_step", "capture_id"]},
            calibration=camera_calibration[camera],
            reference_frame="environment_world", optical_axes="+X right, +Y down, +Z forward",
            transform="T_world_camera maps optical column vectors to environment_world; row-major; metres",
            intrinsic_source="native camera SDK; K corresponds to native RGB dimensions",
            synchronization="request RGB and camera_geometry in the same Read for a matching capture_id",
            timestamp_quality="wall clock at fixed-physics snapshot acquisition", max_rate_hz=20)
    image = object_schema({
        "target": object_schema({"instance_id": {"enum": list(CAMERAS)}, "capability": {"const": "rgb"}}, ["instance_id", "capability"]),
        "data": {"type": "string", "minLength": 1, "contentEncoding": "base64", "contentMediaType": "image/png"},
        "encoding": {"const": "png"}, "frame_id": {"type": "string"},
        "timestamp_unix_ns": {"type": "string", "pattern": "^[1-9][0-9]*$"},
        "clock_id": {"const": "robodojo:unix"}, "timestamp_source": {"const": "simulated"},
    }, ["target", "data", "encoding", "frame_id", "timestamp_unix_ns", "clock_id", "timestamp_source"])
    add("cam", "rgb", "observation", "rgb-group", object_schema(), object_schema({
        "images": {"type": "array", "minItems": len(CAMERAS), "maxItems": len(CAMERAS), "items": image},
        "capture_id": {"type": "string"}, "episode_id": {"type": "string"}, "simulation_step": {"type": "integer"},
    }, ["images", "capture_id", "episode_id", "simulation_step"]),
        encoding="application/json", payload="image_collection", lossless=True, max_rate_hz=20,
        members=[{"instance_id": c, "capability": "rgb"} for c in CAMERAS],
        synchronization="All three lossless PNGs come from one native capture; missing any camera fails the whole Read. Can share Read with arm state and camera_geometry.",
        topology="Logical camera group; no physical coordinate frame. Camera installation is declared by camera_geometry.calibration.mount.",
        timestamp_quality="Original snapshot timestamp; nested int64 timestamps are decimal strings, never floating point.")
    # A declared conformance suite changes the pinned body, so use a new version.
    items[-1].definition.profile = 'rap://robodojo/rgb-group/v3'
    items[-1].dependencies.extend(pb.CapabilityDependency(
        target=pb.TargetRef(instance_id=c, capability="rgb"),
        reason="One member of the synchronized RGB collection; reads the shared native capture, not a recursive RPC.") for c in CAMERAS)
    if rgb_stream:
        stream = next(c for c in items if c.capability == 'rgb_stream')
        add('cam', 'rgb_stream', 'state', 'rgb-stream-group', object_schema(),
            object_schema({'streams': {'type': 'array', 'minItems': len(CAMERAS),
                'maxItems': len(CAMERAS), 'items': dictionary(stream.definition.output)}}, ['streams']),
            max_rate_hz=25, payload='stream_collection',
            synchronization='Independent previews; no frame synchronization guarantee',
            lifecycle='URLs valid while this deployment is running; reconnect after capture interruption')
        items[-1].dependencies.extend(pb.CapabilityDependency(
            target=pb.TargetRef(instance_id=c, capability='rgb_stream'),
            reason='Preview descriptor of one group member') for c in CAMERAS)
    return items
