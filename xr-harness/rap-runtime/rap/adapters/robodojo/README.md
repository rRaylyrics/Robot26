# RoboDojo native adapter

English | [中文](README.zh.md)

Simulator adapter for official RoboDojo. Start from the [Isaac 5.1 container deployment](deploy/README.md) or [Isaac 6.1 native deployment](docs/isaac61.md) matching the target host. Both document SDK sources and RAP startup.

`adapter.py` and `profiles.py` integrate a pinned official RoboDojo version. `engine.py`, `worker.py`, and `transport.py` manage the native owner. Geometry, grippers, media, and recording each have their own module. `extensions/` and `isaac61/` apply local extensions and overlays. `policy.py` maps native planning and tracking.

## Operations

- `python -m rap.adapters.robodojo.tools.probe --help` documents the probe. The default is read-only. `--exercise` resets the environment, moves the arms, and records.
- `python -m rap.adapters.robodojo.tools.verify_public_model --help` verifies an explicitly isolated engineering instance.
- `python -m rap.adapters.robodojo.tools.verify_camera_group --help` checks alignment and geometry across three cameras.
- `python -m rap.adapters.robodojo.tools.dual_arm_demo --help` documents a dual-arm action stream with control effects.

See the [single-worker image and Compose setup](deploy/README.md) and [Isaac 6.1](docs/isaac61.md).

RAP publishes physical opening semantics for reads and writes automatically when the worker provides calibrated gripper travel. RAP handles native preload and joint mapping. Existing consumers can request the native drive interface with `--no-normalized-gripper`. Follow the [RAP adapter compatibility standard](../../../docs/adapter-compatibility.md) for discovery and binding. The environment catalog advertises `scene_switch_mode=hot`. The existing environment reset reloads the scene and starts a new episode in the same owner process. `seed_selection` indexes officially saved layouts. The platform should support task choice and manual reset. Manual reset is independent of per-action execution and joint homing.

`reset_options` in `environment.description` declares the episode budget. `step_limit` sets the native control-step limit for the new episode, and `disable_step_limit=true` removes it. Use at most one. With both omitted, the selected task's official budget applies. Reset options take effect in the episode created by `environment.reset`. Use `simulation.set_episode_budget` to adjust an unfinished episode with its current `expected_episode_id`. A custom limit must exceed the number of steps already executed. To use a different limit after an episode ends, start a new episode. Both operations preserve task success and failure conditions. In `environment.state`, `native_step_limit` is the task default and `step_limit` is the current episode's budget. Native control steps, physics steps, and application model cycles use distinct units. Custom budgets are incompatible with restoration from a recorded frame.

After the reset settles, RoboDojo captures both arms’ measured joint positions in `state.home_reference` for that episode. When restoring a recorded frame, it captures the initial pose before replaying the prefix. The platform uses the declared `move_joints` capability for [generic joint homing](../../../docs/adapter-compatibility.md#shared-home) within the current scene and episode. The worker checks the episode ID before applying motion. This joint path declares `collision_checking=false`.

Run Describe again when adopting normalized grippers. The old native command scale and measured physical opening use different values. The worker also supplies actual arm bases, a virtual dual-arm assembly frame, and EE/TCP declarations. See the [public model](../../../docs/public-model.md).

End-effector `track` uses native IK. On Isaac 6.1, RAP selects the legal cuRobo solution closest to the reference joints, seeds changed goals with the last executed solution, and reuses identical goals. If native constraints block the closest branch, RAP rejects the batch before advancing the simulation. Joint references advance at each physics substep, with velocity capped by the lower of the asset limit and 0.8 rad/s, and reference acceleration capped at 2 rad/s². The step budget still counts native control intervals. Check measured `arm_reached` for arrival.

Describe reads lightweight metadata from the shared frame ring and checks the capture timestamp and control process without queuing pixel IPC. The CPU media process uses a single OpenCV/BLAS thread. The ring header is a private interprocess format. Upgrade the control, state, recording, and preview children together for an instance. Captured frames and source timestamps are preserved.

`simulation.clock` reports completed native physics steps since episode initialization, the physics time step, and their product. The `recording_clock` semantic lets applications use this measured simulation time for recording. Idle periods, inference, read-only calls, and pauses do not advance physics. Clock reads use ring metadata without moving pixels.

`simulation.recording_frame` exposes three JPEGs, measured dual-arm state, geometry, and the simulation clock from one owner capture. The platform can archive and generate video by simulation step. Captures for the same step reuse their identity and time, and a continuous subscription emits each group once. Polling the cursor reads a shared counter without moving pixels. Report skipped frames and omit synthetic interpolation. WHEP is a separate preview. Its receive timestamp is independent of the simulation exposure clock. This instance does not advertise `set_time_scale`. Clock readings can measure simulation time against wall time.

With WHEP, each camera's `rgb` uses the lossy `rgb-media/v1` contract. Read returns JPEG, and subscriptions can consume advertised WHEP instead of streaming three lossless PNGs. `cam.rgb` still returns the original PNG set from one capture. Instances without WHEP retain the existing per-camera PNG contract. Declare the lossy preview as such.

With `move_eef` in `track` mode, the default `commands_sent` completion advances one native control step. When both arms declare `target_reached` in `track_completions`, a synchronous model can submit its full follower prediction. Each waypoint advances native physics until the measured arms meet their pose tolerances, up to 0.4 simulated seconds. A sustained tracking loss or arrival timeout stops the Write.

See the [repository layout](../../../docs/repository-layout.md) for each file's role. Reuse the implementation for the same model, keep site configuration private, and follow the [read-only deployment workflow](../../../docs/onboarding/deploy-existing.md).

The official ARX-X5 front camera on the pinned layout produces 640 × 480 pixels. RAP preserves the native image and its calibration. WHEP publishes a new completed exposure at most once, up to 30 frames per wall-clock second. While the physics clock is paused, the owner takes a fresh exposure every 0.4 seconds for observation freshness and new viewers. To measure execution speed, divide the change in `simulation.clock.simulation_time_s` by elapsed monotonic wall time within one episode.
