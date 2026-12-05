# Robot MCP tools

English | [中文](README.zh.md)

Cerebellum integrates the upstream Robot MCP gateway into its `/mcp` endpoint. The Tools sidebar shows purpose, availability, and parameters. Use the current RAP deployment documented in [Cerebellum Deployment](../../DEPLOY.md). The upstream gateway and compatibility notes describe its original RAP v2 integration.

## Usage

1. Start Cerebellum according to the Quick Start. Python requirements are in `requirements-platform.txt` under `xr-cerebellum/`.
2. Register and select the RAP executor in System0.
3. Open Tools, refresh the catalog, and choose a named System1 baseline or check tools to draft a custom selection. Copy the same `/mcp` URL and `X-Tool-Profile` header into the external client. Local checkboxes do not change global settings. The default keeps the existing ten core tools.
4. Read capabilities and coordinate conventions with `robot_describe`, observe with `robot_get_obs`, issue authorized actions with `execute_action`, and inspect progress with `robot_env_state`. If the action terminal is ambiguous, call `robot_safe_stop` and wait for the gateway's confirmation.

The 13-tool profile includes `toolset_health`, `robot_describe`, `robot_status`, `robot_get_state`, `robot_get_obs`, `execute_action`, `robot_get_action_status`, `robot_env_describe`, `robot_env_state`, `robot_env_score`, `robot_get_recording`, `execute_policy`, and `robot_safe_stop`. Environment tools require RAP Env. The recording tool requires a read-only recording directory. If absent, the catalog explains why it omitted that tool. The control plane or gateway owns safe stop, cancellation, and reset.

A System1 profile selects tools by header on the same `/mcp` service. It needs no adapter, derived preset, extra process, or separate execution and archiving flow. See [Tool profiles](docs/TOOL_PROFILES.md).

## Access and execution rules

- `/mcp` exposes the robot toolset only with a valid frozen System1 manifest in `X-Tool-Profile`. With no profile, sessions retain the ten platform tools and RAP dynamic tools.
- `tools/list` and `tools/call` enforce the same frozen list. Calls are rejected for unselected tools, caller-supplied `actor`, `owner`, `lock_token`, or `runtime`, and attempts to change System0, RAP, policies, or leases through `platform_control` aliases.
- Writes bind the active RAP runtime, action schema hash, revocable command-gateway owner, and persistent request ID. If the gateway is unavailable, write-only tools such as reset and recording report `unavailable`. Reads and previews remain available. Confirmed writes fail closed.
- Missing or ambiguous action terminals latch `stop_unconfirmed`. All robot MCP and UI motion is rejected before RAP until the platform stop or `robot_safe_stop` confirms a stop.
- `robot_safe_stop` does not acquire the run lock. It addresses the current action's device and clears the barrier only after the gateway confirms idle and the old stream exits.

Standalone stdio requires `--robot-tools` and `CEREBELLUM_TOOL_PROFILE=system1-tools-<hash>`. Prepare named profiles explicitly. MCP accepts only the frozen hash and does not write or create named pointers. The public URL uses the origin reported by the browser or deployment, defaulting to relative `/mcp`.

See [inventory.json](inventory.json) and the [upstream README](UPSTREAM_README.md). Existing platform `rap` and `motion_action` entry points remain available.

## Enable extensions

Copy [platform.example.yaml](platform.example.yaml), fill in the services, and set the config path.

```bash
export CEREBELLUM_ROBOT_MCP_CONFIG=/absolute/path/robot-mcp.yaml
```

List extensions under `mcp.rap_extra_tools`, then restart or refresh the catalog when no action is executing. Segmentation, pose, grasp, collision checks, Plan, VLM, and VLA each need the corresponding external service. Deploy model services and drivers separately.

The active System0 RAP address overrides the configuration's RAP address. Refresh the MCP catalog after selecting another executor. Standalone stdio needs a reconnect or restart to refresh startup schemas. Units, action arguments, preview confirmation, and image content use the upstream implementations.

Robot actions share the execution gate with tasks, teleoperation, and replay. The command gateway assigns revocable write owners bound to the runtime and stop epoch. Stop and cancel target only the current action's device without waiting for the run lock. Pause and resume check caller access, leases, and restoration confirmation. Upstream clients reject writes that bypass the platform gateway.

Leave a service address empty to leave it unconfigured. The gateway waits for existing calls to finish before replacing a shared client's address. It retains `policy_dir`.

Platform `rap_<capability>` tools use `targets`. Optional upstream aliases use `batches` and appear as `robot_mcp_rap_<capability>` in the platform to avoid collisions. Use the upstream names in deployment configuration.

## Data and tests

Call logs, images, full receipts, and trajectories are stored under `${CEREBELLUM_DATA_ROOT}/robot_mcp/<endpoint-hash>/`. The platform's default data root applies if unset.

```bash
PYTHONPATH=cerebellum/robot_mcp/src python -m pytest \
  cerebellum/platform/tests/test_robot_tools.py \
  cerebellum/robot_mcp/tests/test_rap_mcp.py
cd web && pnpm test test/robotToolsPanel.test.ts && pnpm build
```

See [UPSTREAM.md](UPSTREAM.md) for source revisions and integration changes.

## Compact model receipts

Set `CEREBELLUM_ROBOT_MODEL_RECEIPTS=compact` to store the full Robot MCP receipt with `mcp_result_view.ReceiptStore` and shorten the first JSON text block returned to the model. The existing attachment endpoint reads `full_receipt`. Structured receipts, images, and trajectories remain available. An archive failure returns the original receipt so an already executed action is reported correctly.

Compact mode shortens recording lists, archive paths, hashes, and planning-search diagnostics. It preserves action status, errors, measured feedback, recovery request IDs, full calibration, and image scaling transforms. `robot_describe`, `robot_env_describe`, and explicit recording queries stay complete. The default is full.

The llm-pi-ai plugin's `imageHandleMode: compact` separately shortens attachment hash, path, and copy/edit instructions. It does not require `maxRequestImages` and preserves saved history and image counts. Use full attachment guidance for agents that operate on files. Responses incremental continuation stays with the original plugin.

See [rollout optimizations](docs/ROLLOUT_OPTIMIZATIONS.md) and [RAP compatibility](docs/RAP_COMPAT.md) for the recorded migration and settings.
