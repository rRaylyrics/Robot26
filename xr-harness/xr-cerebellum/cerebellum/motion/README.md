# Motion control service

English | [中文](README.zh.md)

The Cerebellum motion gRPC service on port 50054 connects to the vendor SDK on port 50051 for modes, heartbeat, and state. It publishes Cartesian `pose_cmd` and gripper commands on ROS 2 and exposes action execution, state and observation reads, recording, replay, and stop.

- The maintained `robocontrol_rpc` integration adds ROS 2 gripper commands, idle control session keepalive, and state caching. See [VENDOR_SOURCES.md](../../docs/reference/VENDOR_SOURCES.md).
- Port 50054 registers both `cerebellum.motion.v1.CerebellumMotion` and `robocontrol.rpc.v1.RobocontrolService`. They share the controller, backend, action lock, Recorder, Replay, and SDK heartbeat.
- The compatible wire follows `robocontrol_service.proto`, with no lease and with `ExecuteActionChunk.desktop_compat`. The shim translates protobuf and does not start the old per-point SDK `SetEndPose` backend.
- `generate_proto.sh` regenerates stubs for both protocols during image builds.
- The [upstream manual](使用手册.md) contains historical upstream paths.

| Environment variable | Default | Purpose |
|---|---|---|
| `CEREBELLUM_MOTION_PORT` | `50054` | gRPC port |
| `CEREBELLUM_MOTION_BACKEND` | Empty | Explicit override of profile `actuator.adapter` with vendor_sdk, mock, or robocontrol |
| `CEREBELLUM_VENDOR_SDK_ADDR` | `127.0.0.1:50051` | Vendor SDK address |
| `CEREBELLUM_MOTION_CONFIG` | `config.json` | SafetyConfig path |
| `CEREBELLUM_MOTION_PYTHON` | `python3` | Interpreter |
| `CEREBELLUM_MOTION_LOG_PATH` | Empty | Log path |
| `CEREBELLUM_MOTION_CONTROL_GRACE_S` | `5.0` | Control keepalive between chunks |
| `CEREBELLUM_MOTION_IDLE_KEEPALIVE_S` | `600` | Hot standby after grace expires. Release master-arm mirroring while retaining the SDK session. `0` returns control immediately. The next action can avoid a vendor mode switch, measured at 0.02–10 seconds. |
| `CEREBELLUM_MOTION_ACTIVATION_TIMEOUT_S` | `12` | Deadline for activation heartbeat and mode RPCs. The vendor task operation allows 10 seconds. |
| `CEREBELLUM_MOTION_ACTIVATION_RETRY_DELAY_S` | `2.0` | Linear retry backoff base. Use at least the vendor mode-switch time to avoid queueing retries. |
| `CEREBELLUM_MOTION_ARM_COMMAND_TRANSPORT` | `ros_topic` | End-effector trajectory transport. Deployment uses ROS 2 topics. |

### Teleoperation and takeover bridge

`backend/teleop_mixin.py` defaults to `databridge`. `_takeover_bridge_begin` starts with `publish=False` and subscribes to master poses and triggers without a publisher or gripper thread. After switching to `ENDPOSE_TELEOP`, `_takeover_direct_start` enables the vendor bridge for both arms and grippers. Its one-second log checks master movement against slave movement. An enable failure disables databridge and rebuilds the Cerebellum publishing bridge within the same takeover. Use `CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge` for soft clutch or gripper reversal.

| Environment variable | Default | Purpose |
|---|---|---|
| `CEREBELLUM_MOTION_TAKEOVER_ACTUATOR` | Empty, from `actuator.takeover_actuator`, falling back to `databridge` | `databridge` uses the vendor C++ path and disables Cerebellum's soft clutch and System0 reversal. `bridge` uses Cerebellum forwarding and retains them. Changes apply on the next takeover and can live in site `deploy.env`. |
| `CEREBELLUM_MOTION_PURE_DIRECT` | `1` | Human master-arm teleoperation through Cerebellum. `0` invokes vendor PURE, which forces ALL_HOMING. This is independent of the actuator path. |
| `CEREBELLUM_MOTION_TELEOP_MODE` | `1` | Vendor PURE `tele_mode`, with 1 for joint and 2 for end-effector pose control |
| `CEREBELLUM_MOTION_TELEOPERATOR` | `1` | Master arm is 1. Other values use vendor PURE. |
| `CEREBELLUM_MOTION_TELEOP_ALIGN_S` | `1.0` | Master-arm alignment window. `0` disables it. |
| `CEREBELLUM_MOTION_TAKEOVER_BRIDGE_HZ` | `160` | Watchdog and gripper thread rate. Pose callbacks publish directly. |
| `CEREBELLUM_MOTION_TAKEOVER_WATCHDOG_FACTOR` | `3.0` | Timeout is max(1.5 × bridge period, factor × measured master period), capped at 100 ms. A fixed threshold previously duplicated frames at 100 Hz. |
| `CEREBELLUM_MOTION_TAKEOVER_GRIPPER_PICKUP_TOLERANCE_PERCENT` | `5.0` | Soft-clutch pickup tolerance, checked in the trigger callback |
| `CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX` | `0.0` | Linear shaping limit in m/s. Zero disables shaping. |
| `CEREBELLUM_MOTION_TAKEOVER_SHAPE_W_MAX_DEG` | `180` | Angular limit in deg/s. Shaping requires nonzero V_MAX. |
| `CEREBELLUM_MOTION_G_GRIPPER_JOY_SPLIT` | `0.8` | G trigger-to-opening breakpoint. The desktop vendor configuration uses 0.7. |
| `CEREBELLUM_MOTION_TELEOP_DIAG` | Site provision sets `0`, code defaults on | Record diagnostics. Capturing 15 high-rate channels cost 46.8% of one core in the observed case and reduced camera rates. Enable for a targeted trace. |
| `CEREBELLUM_MOTION_TELEOP_DIAG_DIR` | `/data/cerebellum/teleop-diag` | JSONL directory, with module directory fallback if unwritable |
| `CEREBELLUM_MOTION_TELEOP_DIAG_MAX_MB` | `512` | File limit. Reaching it stops capture, while teleoperation continues. |
| `CEREBELLUM_MOTION_TELEOP_DIAG_CHANNELS` | All except wrench | Comma-separated allowlist |

`_apply_control_priority()` uses nice -5 for `bridge`, where the Cerebellum process publishes poses, and nice 0 for `databridge`, where the vendor owns control. This keeps camera and browser load from dropping 160 Hz bridge poses, and keeps the observer from starving the vendor path. A priority inversion reduced camera rates from 30 to 5 to 1 fps in the recorded case. Override site priority with `CEREBELLUM_MOTION_CONTROL_NICE`. Positive values yield more CPU time.

### State topic bindings

Machine profiles supply the eight slave-state topics to `backend/core.Ros2StateReader` through `bindings/vendor_state.state_topics()`. Missing required topics prevent construction. The channel bus shares the resolved bindings.

- Update `machine_profiles/<id>/bindings.yaml` to change machines or topics.
- Motion `camera_hub.DEFAULT_CAMERA_TOPICS` and robot `ros2_views.DEFAULT_CAMERA_TOPICS` use `bindings/vendor_camera.py`. Canonical streams are `camera_front`, `camera_left`, `camera_right`, and `depth`. Normalize old keys at the boundary with `canonical_stream()`.
- `camera_hub` owns the ROS 2 camera subscriptions. Platform, watcher, and robot tools read motion GetObs and normalize `data/format/frame_id/timestamp_unix_ms/timestamp_source` through `bindings/frame_source.normalize_frames()`.
- To add a channel, register it in `system0_registry.yaml` and add a `STATE_CHANNELS` mapping in `bindings/vendor_state.py`.
- `bindings/decoders.py` normalizes schema fields, including pose `{x,y,z,qx..qw}`, joints `{pos,vel,cur}`, and wrench `{fx..tz}`. Missing values use NaN and keep their keys. Zero remains a valid value.
- Container startup logs `[channel-layer] machine=… bus_modes=…` and the channel, kind, rate, and topic table.
- `CEREBELLUM_BUS_STATE=off|shadow|on` defaults to `off`. In `shadow`, `backend/state_shadow.py` calls read-only `bus.compare()` without affecting state reads. Enable `on` after `bus.shadow_ok()`. Status logs appear every five seconds.
- Header timestamps are transport metadata. A mismatch is `skew`. Equal millisecond timestamps can still identify distinct samples at 350 Hz. The measured comparison tolerances are pose 5e-4, joints 0.1, wrench 0.5, and gripper 5e-3. The recorded run had 2104 eight-channel matches, zero deviations, zero failed reads, and `shadow_ok=True`.

### Execution adapters

The profile `actuator` block supplies defaults. Environment variables and CLI options explicitly override them.

```
--backend <name>  >  CEREBELLUM_MOTION_BACKEND  >  machine_profiles/<id>/profile.yaml 的 actuator.adapter
```

- `backend/adapters.resolve_adapter_name()` reports the selection and its source.
- Unregistered, unimplemented, and `adapter_status: planned` adapters fail explicitly without a fallback to `vendor_sdk`.
- If the profile cannot be read, startup logs the error and can still use the vendor stack.
- Registered options are `vendor_sdk`, `mock` for hardware-free CI, `robocontrol` for compatibility, and planned `http_gateway`.
- `takeover_actuator_name()` resolves environment, profile, and `databridge` in that order. Invalid values fail explicitly. A profile read failure falls back to databridge.

Set `XR_HARNESS_MACHINE=<id>` to choose the machine and its adapter. `motion/tests/test_adapter_conformance.py` covers adapter selection invariants.

### Teleoperation measurement tools

- `teleop_diag.py` preserves diagnostic JSONL names and values while resolving ROS topics and types from the profile. Channels without a ROS topic are skipped with a reason. Add a wire type to the profile to record another channel.
- `tools/teleop_native_probe.sh` reads vendor topic names, publisher counts, QoS, frequencies, actual `tele_mode`, and controller status. See the [development guide](../../docs/development.md).
- `tools/teleop_ab.py` compares data age, execution and tracking error, duplicate frame ratio, and gripper delay. For example, use `python3 tools/teleop_ab.py vendor.jsonl ours.jsonl --label-a vendor --label-b ours`. See the [development guide](../../docs/development.md) for the current workflow.

Motion sends end-effector `pose_cmd` and gripper commands through the ROS 2 controllers. The SDK at port 50051 starts tasks, switches SDK/END_POSE modes, and maintains heartbeat and watchdog. Compatibility RPCs use the shared execution path.
