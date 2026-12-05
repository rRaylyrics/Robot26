# Calibrated RoboDojo observations

MCP excludes the RAP `depth` capability from discovery and all reads. Explicit
depth targets fail locally before any RAP request. RGB and calibration remain available.

Use `robot_describe(instance_id=<camera>, capability="camera_geometry", section="semantics")`
for native `calibration`: K, dimensions, distortion, optical frame and fixed
`mount.parent_frame` / `mount.T_parent_camera`. Arm `state` semantics name the TCP
and its source link. World poses are live State data, not cached Describe values.

When RAP advertises `camera_geometry`, `robot_get_obs` includes it in the same
Read as the corresponding RGB, even with explicit RGB targets or
`include_state=false`. Other RAP backends continue to work without calibration.

Native samples remain in `full_result_artifact` (or `samples[].values` for an explicit geometry-only read), with
`camera_id`, `K`, `T_world_camera`, native dimensions, projection/axis conventions,
`episode_id`, `simulation_step`, and `capture_id`. For image coordinates measured
in MCP ImageContent, use the single copy in `visual_feedback.frames[].camera_geometry`:
its dimensions and K account for the display thumbnail, including pixel-center
translation: `u_display = sx * (u_native + 0.5) - 0.5` (and likewise v). The source
sample is unchanged. Frame timestamps and native dimensions must agree or visual
feedback fails closed. A matrix calibrated for the native image must not be used
with thumbnail pixels.

When arm State provides `tcp_frame` and `T_world_tcp`, each returned image geometry
also contains `T_tcp_camera`, keyed by TCP frame. It is computed as
`inverse(T_world_tcp) @ T_world_camera`; all samples must have matching timestamps,
clocks, episode, simulation step and capture ID. Camera-only requests do not
invent TCP poses. Image resizing changes K, not the extrinsics or fixed mount.
Camera-to-camera transforms use `inverse(T_world_cameraA) @ T_world_cameraB`.
`T_A_B` maps column vectors from B to A; matrices are row-major and translations are metres.

## Fixed grasp TCP

RoboDojo now defines `end_pose`, `T_world_tcp` and `move_eef.target_pose` at the
fixed grasp center derived from USD finger contact geometry. Describe arm-state
semantics contain `T_eef_tcp` and `tcp_geometry` with source mesh paths and closed
reference joints. Native link6 remains `eef_frame` / `T_world_eef` / `eef_pose` in
State. RAP converts TCP targets to native link6 internally; do not apply the same
offset again. Existing `T_tcp_camera` matrices now use this actual grasp TCP.

OpenPI joint14 inputs/actions are unchanged. An EEF VLA binding must explicitly
set `tool_reference: grasp_center` and its training frame must match; a model
trained on native link6 poses cannot be silently rebound by changing this label.
