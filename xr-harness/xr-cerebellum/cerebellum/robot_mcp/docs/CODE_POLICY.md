# Code as Policy

`execute_policy` is available automatically when RAP advertises capabilities. No RAP
protocol or device changes are needed. Each child call is logged separately.
If the optional DSH reasoning gate is enabled, it applies to the outer policy call.

`execute_policy(code, inputs={}, confirm_motion=false, timeout_s=120)` runs a small Python program in a separate process. Assign the JSON return value to `result`. Use existing tool names and keyword arguments through `rap`, for example:

```python
episode = rap.robot_env_state()
state = rap.robot_get_state(targets=[{"instance_id": "left", "capability": "state"}])
result = {"episode": episode, "arm": state}
```

For a joint target constructed from measured state (discover the device's fields first):

```python
episode = rap.robot_env_state()
feedback = []
for batch in inputs["batches"]:
    action = rap.execute_action(
        batches=[batch], expected_episode_id=episode["episode_id"],
        confirm_motion=True,
    )
    feedback.append(action)
    if not action["ok"]:
        break
result = feedback
```

The outer tool must also receive `confirm_motion=true`. Without it, reads and explicit previews work, but an attempted confirmed child action fails without dispatch. RAP schemas, episode checks, motion handling and automatic recording are unchanged. Child `execute_action` accepts multiple batches in one stream for continuous trajectories; separate calls have separate clips and planning boundaries.

Available methods, only when supported by the connected backend:

- `robot_describe`, `robot_status`, `robot_get_state`, `robot_get_obs`
- `robot_env_state`, `robot_env_score`
- `vla_infer`, `robot_get_proposal`
- `execute_action`, `robot_get_action_status`

Reset, shell and recursive policy execution are not exposed. The code supports functions, loops, comprehensions, conditions, JSON containers, numeric builtins, `print`, and container methods `get/items/keys/values/append/extend/copy/pop`. Imports, arbitrary attributes, filesystem/network access and third-party packages are not part of this language. The child receives no model environment credentials. This restricted language and Linux process limits are not a general-purpose or multi-tenant Python sandbox.

Programs receive structured tool results. They can branch on measured numeric feedback, but reading RGB **does not invoke the LLM**. Return to DSH for visual interpretation; the latest observation/action keyframes accompany the policy result as MCP images. Child action metadata is at `response["result"]["recording"]`; observation availability is `visual_feedback.status`. The outer tool independently returns `action_receipts` and `visual_feedback` so an incorrect program summary cannot hide a saved recording. `ok` on the policy means code completed, not that every action succeeded. All preceding images and action recordings remain referenced in the trace. This is not a new image-perception implementation.

Only one policy/motion owner runs per MCP process. Pause/cancel/stop, reset and manual recording are available only through RAP to platform operators, not through MCP or policy code. Timeout or MCP cancellation kills the child and cancels the active action RPC; completed steps are not undone. An action request ID is persisted before dispatch and exposed as `last_action_request_id` for reconciliation. Read receipts before retrying; do not replay a policy blindly. Separate MCP processes still rely on the RAP backend's own motion arbitration.

Artifacts: `code_policies/<policy_id>/{policy.py,inputs.json,result.json}` plus the existing `trajectories/.../calls.jsonl` and content-addressed payloads. Child records include `policy_id`, inputs and complete outputs (including images). The final result includes the artifact and trajectory directories. Model keys and process environment are not copied.

For a single planned EEF batch, the caller can combine a read-only preview and a conditional execution in one policy. Set the **outer** confirm_motion flag only when execution is authorized. Submit only fields declared by Describe. RoboDojo v3 actions have no `steps` input: RAP computes duration and checks the remaining episode budget.

```python
batch = inputs["batch"]
episode = inputs["episode_id"]
preview = rap.execute_action(batches=[batch], expected_episode_id=episode, confirm_motion=False)
plan = preview["planning"]
result = plan
if plan.get("ok") == True:
    result = rap.execute_action(batches=[batch], expected_episode_id=episode, confirm_motion=True)
```

Use a new visual observation for the next decision if placement or grasp depends on an image. A stream preview has a plan only for the first batch; later batches start from future measured states. On RoboDojo v3, `required_steps` includes the bounded settling window. If it exceeds `remaining_steps`, choose a different target or report insufficient episode budget; do not invent a `steps` input or silently disable the limit. Execution returns `planned_steps` and the actual `executed_steps`. A tracking sample still advances exactly one declared control interval. No preview consumes control steps.

## Triangulation (no depth)

The policy language includes a pure numeric `triangulate` helper. It does not call
RAP, consume control steps or read images/scene ground truth. Use it after selecting
the **same physical point** in two or more views. A small reprojection error alone
cannot prove that two pixels belong to the same object.

```python
result = triangulate(inputs["views"])
```

Each view contains `pixel: [u, v]`, `K` (3×3), and `T_world_camera` (4×4). Pixels
must be undistorted and K must match their actual image resolution/crop. Optical axes
are +X right, +Y down, +Z forward. Transforms map camera coordinates to one shared
world frame, with translations in metres. Use State transforms matching the images,
not only a wrist camera's fixed mount from Describe. Views must capture the same
stationary point; do not combine images across object motion or episode changes.
`distortion_model` may be `none` (default) or `rectified`; nonzero distortion
coefficients are rejected. Undistort externally before calling if necessary.
Include `image_size: [width, height]` when known to reject out-of-image pixels.
K must have positive focal lengths and last row `[0, 0, 1]`; T must be a proper
rigid transform (rotation determinant +1, not a reflection).

The helper fits the point nearest all viewing rays. Defaults are a minimum useful
ray angle of 1 degree and maximum per-view reprojection error of 3 pixels; optional
arguments are `min_ray_angle_deg` and `max_reprojection_error_px`. These are quality
filters, not a confidence probability. It returns:

- `ok`, `point_world_m` (XYZ or null), `reason`.
- `ray_angle_deg`: largest acute angle between any pair of viewing rays.
- When computable: `reprojection_errors_px`, `depths_m`, `ray_distances_m`, in view order.

Parallel/near-parallel rays, points behind a camera and excessive reprojection
error return `ok=false` and no point. Invalid calibration inputs raise ValueError.
The policy's outer `ok` only means the program ran: always check `result.ok` too.
A reusable program is [policies/triangulate.py](../policies/triangulate.py).

### Head/wrist use on real hardware

1. Read the actual RGB resolution, distortion model, K, optical frame and current
   wrist pose. Obtain camera-to-world transforms in one shared frame from the
   device's calibrated chain. A fixed camera mount alone is not a moving wrist's
   world pose. If any calibration/link is missing or invalid, report it and stop;
   never borrow RoboDojo values or assume identity transforms.
2. Keep the scene stationary and use transforms matched to each image's capture
   time. Select a named physical corner or textured mark visible in both images.
   A box center, silhouette extreme or a point moved along an epipolar line merely
   to lower error is not a verified match. Save original images, chosen pixels,
   calibration and timestamps. Undistort using the reported distortion model;
   do not just discard distortion coefficients.
3. Call the built-in `triangulate` directly, without imports or a replacement solver.
   Check its inner `ok`, errors and ray angle. A low residual does not establish
   metric accuracy: verify against an independently measured stationary target
   at several locations before using the result for real motion. Recheck at most
   one alternate match; unresolved correspondence is a failed measurement.
4. Only after motion is authorized, use the device's action schema, reference frame,
   TCP geometry and gripper units. A measured feature point is not automatically a
   grasp center. Preview is not a collision guarantee if planning is unavailable.
   Explicitly preserve the intended gripper command while lifting; do not reopen
   through a helper's default. Verify a short lift in fresh images before proceeding.

For a multi-step `execute_action` stream, target identities/order remain fixed.
Use separate `rap.execute_action` calls in `execute_policy` when switching from an
arm-only action to a gripper-only action, checking each result. Do not replay the
whole sequence after a partial failure.

## 部署等待上限与子动作结果
`mcp.policy_timeout_s` 配置 `execute_policy` 的默认总等待时间（1–600秒，通用默认120）；慢速仿真实例使用600。它是墙钟时限，不是控制步数。`policy_status` 单独表示程序执行；`actions_ok` / `action_summary` 表示子动作结果。超时的 `pending_action_request_id` 必须先查询，不自动重放。
`mcp.state_max_age_ms` 默认500；暂停/锁步仿真实例可用0读取最新缓存且保留原始时间戳和跨目标时差约束。
