# Cerebellum test console

English | [中文](README.zh.md)

This web console operates and observes the XR Cerebellum service under `cerebellum/`. Use it to test VLA action execution and Watcher judgments together or separately. Browser submissions and XR Brain's `robot_run_task` both call `POST /run`.

```text
WebUI → platform/server → motion_loop → cerebellum_robot → VLA / motion 服务 / 厂商 SDK
                           └─ watcher
```

In a managed XR Harness stack, Link and Monitor use Brain's default vision model when their own model URL and name are blank. Link P12a tests scoring and falls back to JSON on the same model when needed. Wall Brain requires a dedicated scoring endpoint.

Robot26 operators use the [native Windows console](../../DESKTOP.zh.md) for competition tasks, monitoring and RTC selection. This Web console documents the general Cerebellum test and workspace interface.

## Run modes

Select the `run_mode` in the form.

- **Combined (VLA and Watcher)** runs the full task. A Watcher judgment can stop model-driven VLA early.
- **Action only** starts VLA without a Watcher and ends at the cycle budget or manual stop.
- **Watcher only** observes a live scene for judgment, memory, and notifications. The operator moves the robot through manual teleoperation. Model execution does not start a stationary observation run.

## Features

Task history hides columns at narrower widths. The action selector displays **Action plan** and accepts legacy card fields. The safety button uses an emergency-stop label. Camera controls and captions are compact. Floating windows can be resized from edges and corners, and dragged from the header. Replay provides a time-alignment panel, per-frame timestamps, measured and inferred execution counts, frame/sample offsets, and a system events track. Replay FPS shows one decimal. Replay reads recorded variable-frame-rate video, and the live wall uses WHEP.

- The left panel provides task submission, run controls, and robot state. The right panel holds the video wall and monitor tabs.
- Submit an `instruction`, a `task` with current `detail`, or a Plan queue. A Plan supports adding, editing, removing, and reordering steps. Select a run mode, configured VLA backend, chunk limit, and Watcher settings. Existing task groups still render in history.
- For instruction lists, the local Watcher advances confirmed complete steps and the current task card shows progress and correction state. Link can request a short K3 correction after mistake, recover to the original goal, and escalate excess attempts to error. Configure `vlm_base_url` and `vlm_model` to enable Link. On a successful start the browser saves them in localStorage.
- The manual verdict threshold counts repeated failure inputs before confirmation. A confirmed click or the matching hardware input suspends motion, cancels the in-flight chunk, holds pose, and opens a required reason prompt. Hardware confirmation uses `active_human_interaction.pending_reason`. Canceling the prompt or reversing the decision resumes motion. Submitting it records time, verdict, and reason in events, VLA logs, and final notification records. Success needs no reason. Confirmed terminal verdicts write the internal stop sentinel within 50 ms to cancel in-flight chunks and hold pose. Intermediate success advances the step. Shadow mode records only.
- The manual desk tails the current or pinned human run's `watcher.log`. Human and Link use the same event vocabulary for click counts, reasons, step transitions, correction and terminal outcomes. The desk remains on the finished task, and it can reopen pinned historical runs. Human runs have no VLM judgment frames.
- To correct manually, select **Correct**, wait for motion to pause, submit a brief correction, then **Resume** after verifying recovery. Judgment reasons and corrections use the same voice-input controls. In the integrated deployment, prepare [XR Brain's built-in Voice Input](../../xr-brain/DEPLOY.md#voice-input). Cerebellum sends the completed WAV to the local SenseVoice recognizer through the same-origin connection. The result can be edited before submission. Browsers require HTTPS or localhost for microphone access.
- Run mode hides or disables unrelated settings. Action-only mode disables Watcher fields. Watcher-only mode disables cycle and VLA settings.
- Pause, resume, terminate, or SafeStop the run. View robot state, Watcher events, mail, VLA logs, and task history, including instruction, source, mode, and verdict.
- The live wall can show three MediaMTX WebRTC/WHEP streams. Freeze three original JPEGs from the same moment to annotate a point or box. A task stores pixel and 0–1000 coordinates with the frame ID.
- The product shell has Agent, Debug, Execute, History, and Settings workspaces. Debug and Execute share the task/setup layout; Execute displays the loaded card as read-only. Card save/import defers platform-default and device changes until an explicit apply or run action.
- Agent embeds the local Brain through same-origin `/xxrh/`, with a draggable device drawer. The device picker previews a registered device without changing the execution binding. Reset and SafeStop remain in the device controls; connection details are available at the bottom of the navigation rail.
- Settings has a single category sidebar. Brain-owned model, preset, speech/plugin, and conversation settings stay in their native editor. New built-in Voice Input, the searchable MCP tool catalogue, runtime monitoring, and replay/full archive downloads remain available. Product feedback/account entries for DSH are excluded from the XR profile; robot feedback is unchanged.
- Use the same-origin `/xxrh/` endpoint for embedded Brain. Browsers block HTTP iframes on HTTPS pages and may isolate cross-origin session cookies. The integrated installer handles first login. A direct visit to Brain on port 5008 uses a separate window.

## Annotation coordinates

Use original dimensions from the frozen JPEG decoded by the server. Point coordinates index pixels in `[0,W-1] × [0,H-1]`. Boxes use boundaries in `[0,W] × [0,H]`. Normalize with `round(pixel / original dimension × 1000)` and a top-left origin. Applied annotations are immutable. Re-annotation creates a new frozen frame.

## Persisted data

Runs are stored in `<CEREBELLUM_RUNS_ROOT>/<task_id>/`, defaulting to `<dataRoot>/platform/cerebellum_runs/` under the XR Harness site data directory. A run contains `run.json`, `vla.log`, `watcher.log`, and `exit.json`. The shared mail outbox also persists. The `/logs` and `/tasks` interfaces support a read-only fallback for older `/tmp` logs. **Save as default** persists platform defaults for API and console calls. Nonempty explicit fields take precedence. Null and empty strings use defaults.

The form sends an allowlisted `vla_backend`. The registry ships empty. Configure the endpoint and protocol in **Action model → Add a custom VLA**, or preload settings through a deployment variable such as `VLA_BACKEND_URI`. The official WallX base64 WebSocket path uses the bundled observation, 32-step passthrough, and shared arm execution. Execution backends, interpolation, and RTC are outside the form.

## Video

The live wall uses MediaMTX streams from `http://<robot-host>/robot/home`, without rosbridge polling.

- Left wrist uses `http://<robot-host>:25938/live/0/` at 4:3.
- Face uses `http://<robot-host>:25938/live/1/` at 16:9.
- Right wrist uses `http://<robot-host>:25938/live/2/` at 4:3.

The columns have a 3:4:3 ratio for a common height. Override the root with `VITE_MEDIA_STREAM_BASE`.

## Development and deployment

From `xr-cerebellum/`, run:

```bash
cd web
pnpm install
pnpm typecheck
pnpm test
pnpm build
```

The [XR Harness installer](../DEPLOY.md) builds the frontend. Cerebellum serves `web/dist` and the `/cerebellum` API from the same origin. For frontend development, rebuild with `pnpm build` and refresh the page.

`cerebellum/platform/server.py` owns the interface. Keep the operator at the physical emergency stop during live motion.
