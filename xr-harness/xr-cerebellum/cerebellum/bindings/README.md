# XR Harness channel bindings

English | [中文](README.zh.md)

Keep vendor topic and service literals here or in the registrations in `../machine_profiles/*/bindings.yaml` and `../system0_registry.yaml`. Consumers use canonical channels such as `camera.front.rgb`, `arm.left.pose`, and `gripper.right.cmd`.

Motion (L2), platform (L3), and the robot toolset depend on this leaf package. Keep dependencies pointing toward the leaf. See `XR_HARNESS_ARCHITECTURE.md` §1.

## Files

| File | Responsibility | Milestone |
|---|---|---|
| `registry.py` | Load and validate capabilities, machine profiles, and channels | M1 |
| `bus.py` | Channel access through `read / subscribe / write / snapshot / compare` | M1 |
| `transports.py` | ROS 2 topic, in-process, vendor service, and CI fake transports | M1 |
| `decoders.py` | Normalize wire values to canonical pose, joint, wrench, scalar, joystick, and image fields | M1 |
| `vendor_state.py` | Arm pose, joints, and wrench, gripper opening, and master-arm/gripper state. `reader_topics()` has eight control topics and `state_topics()` has twelve channel topics. | M1 |
| `vendor_camera.py` | `camera.*.rgb`, `camera.face.depth`, and stream aliases such as `front_rgb` → `camera_front` | M2 |
| `frame_source.py` | Common frame fields, `CallableFrameSource`, and `ChannelFrameSource` | M2 |
| `vendor_input.py` | Joysticks, master gripper triggers, and default takeover topic | M2 |
| `vendor_task.py` | Task and takeover service names for `task.vendor`, `task.current_info`, and `teleop.databridge_control` | M3 |
| `vendor_record.py` | `record.bag` RecorderAct family with six services and a status topic, and `log.bundle` | M3 |
| `vendor_telemetry.py` | Three vendor monitor topics for `telemetry.host`, `.process`, and `.storage`, respecting `absent_channels` | M3 |
| `profile_purity.py` | AST gate against L2–L5 branching or lookups by machine-profile ID and direct `XR_HARNESS_MACHINE` reads | M4 |
| ~~`vendor_diag.py`~~ | The diagnostic tap owns its product payload and uses registry entries for topics and message types. The 16 topics from `motion/teleop_diag.py` moved into bindings. | M2 |

Output channels such as `arm.*.pose_cmd` and `gripper.*.cmd` go from `bus.write()` to `transports.py` using the binding selected by the profile.

## Canonical values

Consumers see canonical fields only. `system0_registry.yaml` defines `schema.fields`. Tests compare those fields against `decoders.CANONICAL_FIELDS`.

```
pose            {"x","y","z","qx","qy","qz","qw"}
joints          {"pos": [...], "vel": [...], "cur": [...]}      # cur = 厂商 effort（电流）
wrench          {"fx","fy","fz","tx","ty","tz"}
gripper_opening float
trigger_value   float
joystick        {"joy_button","sw1","sw2","sw3","sw4","joystick_x"}
video.rgb/depth {"data": bytes, "format", "frame_id", "stamp_ms"}
```

Preserve missing fields as NaN so the key set is stable for `value_equal()`. Zero is a valid pose or closed gripper value. NaN means the vendor has no data for the axis.

## Camera stream names

Use `camera_front`, `camera_left`, `camera_right`, and `depth`. Topics come from the machine profile and `vendor_camera.py` maps them.

```
camera.face.rgb  ↔ camera_front      camera.left.rgb  ↔ camera_left
camera.right.rgb ↔ camera_right      camera.face.depth ↔ depth
```

Register `face` and `front` explicitly as channel and stream names for the same camera. Keep old keys such as `front_rgb`, `left_wrist_rgb`, `right_wrist_rgb`, `front`, `left`, and `right` in `LEGACY_STREAM_ALIASES`. Call `canonical_stream()` at input boundaries. It returns unknown names unchanged so callers can reject them.

Observation `stream_id`, grounding manifests and prompts, WebUI keys, and L4 view labels use canonical names. `platform/grounding.py` normalizes historical grounding manifests in `grounding_manifest()`.

## Binding forms

Each binding routes one canonical channel to an interface. `registry.binding_form()` determines the form by the populated field.

| Form | Declaration | Transport | Status |
|---|---|---|---|
| `topic` | `topic: /left_arm/end_pose` and `type:` | `Ros2TopicTransport` | Implemented |
| `http` | `url: http://…`, optional `json_path:`, `method:`, or `binary:` | `HttpTransport` | Implemented |
| `service` | `service: /application/request/task_operation` | `GrpcServiceTransport` | Placeholder with no fabricated values |
| `service_family` | `service_prefix: /bag_recorder`, `services: {act: recorder_act, …}`, optional `status_topic:` | Caller builds a client from resolved names | Names live in profiles |
| `tool` | `tool: robot_log` | Placeholder | M3 |
| `internal` | `owner: internal`, optional `adapter: mock` | `CallableTransport` | Implemented |

`resolve_channels()` rejects misspelled keys such as `topc:` and `ur:`. Input channels accept `topic`, `http`, or `internal`. A request-response service cannot support 200 Hz state streams, and the error lists alternatives.

Switch machines by updating binding form and address while preserving channel names and capability contracts. Run `python3 bindings/tools/profile_drill.py` from the Cerebellum backend. Its AST gate checks `motion/`, `platform/`, `plugins/`, and `robot/` for machine-ID branches and direct `XR_HARNESS_MACHINE` reads. `if machine_id == "desktop"` matches. Unrelated `if choice == "mock"`, comments, and docstrings are excluded.

## Frame contract

Motion proto, platform observations, watcher snapshots, and robot views use one normalized frame shape.

```
frames[stream] = {data: bytes, format: str, frame_id: str,
                  timestamp_unix_ms: int, timestamp_source: "header"|"fallback"|""}
stream ∈ camera_front / camera_left / camera_right / depth
```

- `normalize_frame()` returns exactly `FRAME_FIELDS`, filling defaults for missing values. Legacy fields `base64`, `media_type`, and `stamp_ms` are accepted at input. Outputs use canonical keys.
- `normalize_frames()` handles `{stream: bytes}`, `{"rgb": {...}, "depth": ...}`, `{"images": [{stream_id, ...}]}`, and `{"views": {...}}`. Top-level keys must be canonical or legacy stream names, so `observation_id` and `error` are excluded. Unknown names inside explicit stream containers are preserved.
- `rgb_views()` returns three RGB byte values, ordered front, left, right. A missing camera raises an error.
- `CallableFrameSource(fn)` wraps existing frame retrieval and is the production default. `ChannelFrameSource(bus)` uses the channel layer under `CEREBELLUM_BUS_CAMERA`.

Motion's `camera_hub` owns the ROS 2 subscription. Platform, watcher, and robot toolset consume motion GetObs and normalize frames through `CallableFrameSource` and `normalize_frames()`. Direct ROS 2 access through `Ros2CameraProvider` requires explicit injection.

## Stream-name compatibility

| Location | Rule |
|---|---|
| `LEGACY_STREAM_ALIASES` | Own the legacy-to-canonical map |
| Persisted manifests, payloads, prompts, WebUI, and L4 labels | Emit canonical names |
| Historical reader | Normalize with `canonical_stream()` and forward unknown names unchanged |
| `platform/tests/test_stream_naming.py` | Own legacy spellings for compatibility tests |

## State channel groups

`vendor_state.py` has two groups for distinct consumers. See `docs/BINDINGS_MIGRATION.md` §9.11.

| API | Count | Contents | Consumer |
|---|---|---|---|
| `reader_topics()` | 8 | Both arms' poses, joints, forces, and gripper openings (`CONTROL_STATE_CHANNELS`) | `Ros2StateReader` control loop |
| `state_topics()` | 12 | Control topics plus mirrored master-arm and master-gripper input (`MASTER_STATE_CHANNELS`) | Channel inventory, hardware audit, and bus |

`Ros2StateReader` requires exactly eight keys and rejects extras during construction. Waiting for an unpublished master topic would time out after 15 seconds and prevent motion startup.

## Bus usage

```python
from bindings import open_bus

with open_bus() as bus:                       # XR_HARNESS_MACHINE 选档案
    pose = bus.read("arm.left.pose").value    # 规范形状：{"x":..,"qw":..}
    bus.write("arm.right.pose_cmd", value)    # out 通道；只读通道会明确报错
    bus.compare("arm.left.pose", legacy)      # shadow 双跑记账（D4）
    ok, problems = bus.shadow_ok()            # 能不能切 on（零比对不算达标）
```

Use `CEREBELLUM_BUS_<FAMILY>=off|shadow|on` for a family listed in `bus.FAMILIES`. The default is `off`.

- Each reading carries the transport header timestamp as `ChannelReading.timestamp_unix_ms`. Keep it separate from schema-defined values.
- `compare()` marks unequal timestamps `skew` and excludes them from value matches and deviations.
- Equal timestamps trigger a value comparison. The measured jitter tolerances in `_TOLERANCE_BY_KIND` are pose 5e-4, joints 0.1, wrench 0.5, and gripper 5e-3. At 350 Hz different messages can share a millisecond timestamp.
- `shadow_ok(min_matched=N)` counts comparisons on the same tick. It reports `skew` separately.

## Declarations and ownership

1. `../system0_registry.yaml` defines channel direction, kind, schema, rate, writer, and consumers.
2. `../machine_profiles/capabilities.yaml` defines channels, roles, fields, units, ranges, and semantics for capabilities. Its structure draws on W3C WoT affordances, Matter and Zigbee clusters, SmartThings capabilities, AsyncAPI, and ROS 2 types.
3. `../machine_profiles/<id>/profile.yaml` declares machine capabilities. `bindings.yaml` maps channels to vendor topics or services or an internal adapter with `owner: internal`.

## Device graph audit

Run `tools/graph_audit.py` when adding a machine. Compare each declared topic or service with the actual ROS 2 graph.

```bash
python3 bindings/tools/graph_audit.py            # 全部族（缺声明即退出码非 0）
python3 bindings/tools/graph_audit.py --family camera
```

DDS allows subscriptions to nonexistent topics, so typos can otherwise appear as missing data. The first hardware run found two missing declarations. A declaration can be present, `planned`, or `absent`. Record absent channels and their reasons in `absent_channels`, which takes precedence over bindings.

## Tests

Historical results from the retired migration gate are recorded in `../docs/BINDINGS_MIGRATION.md`. Run the current equivalent checks.

```bash
cd xr-cerebellum/cerebellum
python -m pytest bindings/tests plugins/tests platform/tests/test_system0_profiles.py \
  motion/tests/test_adapter_conformance.py
python3 bindings/tools/profile_drill.py   # 换机器演练（mock/desktop/gateway-http 轮换）
```

## Add a machine

Follow the six steps in `../docs/BINDINGS_MIGRATION.md`. Declare capabilities, fill bindings, run tests, start the container and inspect per-capability pass or warn in `/system0`, compare in shadow mode, then switch to `on`.
