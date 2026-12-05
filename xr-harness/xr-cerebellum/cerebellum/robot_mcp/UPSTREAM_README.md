# Robot MCP — RAP gateway

This gateway connects MCP to a running RAP v2 backend. At startup it calls
`rap.v2.State/Describe`, validates the descriptor and builds the robot tool schemas
from the advertised capabilities. Desktop, RoboDojo and other RAP implementations
use the same gateway; no SDK, ROS, Isaac, device drivers or RAP runtime installation
is required on the MCP host.

The wire contract is the coordinated RAP v2 migration of `agent/rap-runtime`.
Only the proto and generated bindings are vendored; the exact snapshot hash is in
[`SOURCE.md`](src/robot_toolset_mcp/rap_protocol/SOURCE.md). Upgrade the runtime
and this gateway together; RAP v1 endpoints are not compatible.

## Optional DSH reasoning plugin

The [Harness example](examples/robodojo_harness/README.md) adds an optional
observation → decision explanation → action policy to official DSH and this RAP
MCP gateway. `auto` enables it for `gpt-*` model IDs; `on` and `off` override that
choice. It uses the configured model and MCP tools, without a legacy simulator
bridge or changes to the gateway, RAP, or upstream DSH source.

## Start

Python 3.10+ and the dependencies in `pyproject.toml` are required.
Start RAP on the robot/simulator separately, then configure MCP:

```yaml
services:
  rap:
    endpoint: 127.0.0.1:50055/describe
```

```bash
bash start_mcp.sh                    # stdio; reads mcp.yaml
bash start_mcp.sh streamable-http    # HTTP MCP at 127.0.0.1:8000/mcp

# Change the RAP backend without editing code or selecting a robot implementation.
RAP_ENDPOINT=127.0.0.1:50056/describe bash start_mcp.sh streamable-http
# Or use the RoboDojo example:
ROBOT_TOOLSET_CONFIG="$PWD/mcp.robodojo.yaml" bash start_mcp.sh
```

`/describe` is a convenience suffix for the **gRPC** `State.Describe` method.
It is not an HTTP route. `host:port`, `grpc://host:port/describe` and
`grpcs://host:port/describe` are accepted; `grpcs` uses system TLS trust.
`http://…/describe` is rejected. `RAP_ENDPOINT` overrides YAML. RAP and the
separately configured MoveIt collision service must have distinct listeners.

Discovery failure, an unsupported protocol version or invalid descriptors fail
startup. There is no fallback to a different robot. An unimplemented optional
`Env.Describe` hides Env tools; other Env discovery errors also fail startup.
Capabilities are a startup snapshot: restart MCP after changing the backend's
capability set. This gateway connects to an already-running RAP implementation;
it does not launch a robot driver or simulator.

## Tools

RoboDojo exposes **9 tools by default**. Unsupported backend capabilities are
omitted (for example, a runtime without Env exposes no reset or environment tool).

| Default tools | Behavior |
| --- | --- |
| `robot_describe` | Bounded capability summary and paginated contract sections |
| `robot_get_obs` | State and RGB together; explicit `targets` select samples; synchronized camera calibration is included when advertised |
| `execute_action` | Sequential `batches` of synchronized targets; preview by default |
| `robot_get_action_status`, `robot_safe_stop` | Query action outcome or stop control |
| `robot_env_state`, `robot_reset` | Environment progress/score and reset; only with RAP Env |
| `vla_infer` | Inference only; explicit images/state, or live reads with a configured `rap_binding.format` |
| `toolset_health` | Service availability and enabled extensions, without model inference |

Optional tools require `mcp.rap_extra_tools: [object_segment, plan]` and a restart.
Available extensions include segmentation/pose/grasp/VLM, file policies, explicit
state/status/video reads, cancellation, backend-supported pause and manual recording,
`collision_check`, and per-capability `rap_<capability>` wrappers. The wrappers use
`batches` too. `run_vla` additionally requires an explicit validated VLA binding.
Unknown or unsupported extension names fail startup.

`mcp.robot_profile: true` selects the dedicated DSH robot tool set: bounded discovery,
SAM3 `object_segment`, VLA proposals, `robot_get_proposal`, and audited corrections.
It keeps automatic VLA execution and per-capability wrappers unavailable. See
[contracts, DSH setup and complete trajectories](docs/RAP.md).

Single actions and chunks use `execute_action(batches=...)`; the old action
`targets` argument is rejected. State/Obs still use `targets`.

```json
{
  "batches": [[
    {
      "instance_id": "left",
      "capability": "move_eef",
      "action": {
        "target_pose": [0.30, 0.15, 0.25, 0, 0, 0, 1],
        "gripper": 0.5,
        "steps": 10
      }
    }
  ]],
  "confirm_motion": false
}
```

This is a RoboDojo schema example, not a reachable target recommendation. Read the
actual descriptor and current state before choosing targets. The MCP keeps RAP
units and coordinate frames; it does not silently convert old 14D actions.
Schema/target-group validation runs before execution. Device constraints and
completion checks remain in RAP. Preserve `request_id` when reconciling uncertain
outcomes; interrupted motion is never automatically retried.

Observation bytes become local artifacts. Each sample retains its target,
source timestamp, clock, encoding, frame and semantics. For RGB pixel coordinates, use the [calibration matching the returned image size](docs-camera-calibration.md). Missing depth is not
fabricated. WHEP addresses come from advertised channels, not fixed port rules.

Legacy vendor Record/Replay tools are not registered; optional Env recording uses
`robot_start_recording` and `robot_stop_recording`. The automatic Desktop hand-eye policy is also not registered for
arbitrary RAP robots. File-based calibration remains available for matching data.

## Compatibility and tests

The old CerebellumMotion gateway is retained behind `mcp.legacy.yaml` for existing
clients; the default checked-in configuration uses RAP. Legacy action schemas
and calibration behavior are documented in [the legacy guide](docs/MCP.md).

```bash
# Local regressions, including fake gRPC backends with captured RAP descriptors:
ROBOT_TOOLSET_CLIENT_PYTHON=/path/to/python bash scripts/test.sh

# Also test the unmodified upstream RAP Mock through a real MCP stdio session:
RAP_RUNTIME_ROOT=/path/to/rap-runtime \
ROBOT_TOOLSET_CLIENT_PYTHON=/path/to/python bash scripts/test.sh

# Regenerate protocol bindings (requires grpcio-tools 1.78):
python scripts/sync_rap_proto.py /path/to/rap-runtime

# Official DSH registry/plugin -> MCP stdio -> real RAP runtime/adapter, FakeWorker:
npm install --prefix /tmp/dsh-compat @deepseek-ai/dsh@latest
DSH_INSTALL_ROOT=/tmp/dsh-compat RAP_ROBODOJO_ROOT=/path/to/rap-v2-robodojo \
  PYTHONPATH=src python -m pytest tests/test_dsh_compact_integration.py -v -s
```

The opt-in upstream Mock needs Python 3.11+ and RAP's dependencies. Legacy external
RPC integration cases remain optional and report skips when those checkouts are
absent. These checks do not execute physical robots or the official RoboDojo engine.
The DSH check uses the actual official ToolRuntime, prompt assembly and MCP plugin;
it needs no LLM credentials. It verifies nine default tools, explicit policy opt-in,
mixed reads, action preview/execution/deduplication, reset options and errors.

## Code as Policy (optional)

Enable `execute_policy` to run a bounded Python feedback loop through the existing RAP tools.
Code, child calls, feedback and video references are saved; no RAP protocol changes.
See [usage, supported language and cancellation](docs/CODE_POLICY.md).
