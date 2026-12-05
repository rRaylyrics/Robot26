# Client and WebUI

English | [中文](README.zh.md)

This branch separates the resident client runtime from the browser console and
its HTTP transport. It preserves the existing API and System0 gRPC protocols.
The early split used the `robocontrol_rpc/` submodule. Current deployments run RAP from `rap-runtime/` in the same XR Harness checkout. One client process owns one runtime; WebUI, CLI and MCP are callers of that
runtime. Refreshing or rebuilding the WebUI does not restart a task.

The 2026-09-17 integration of main `7299fa07` retains the split runtime and
adds persistent finalize/upload queues, collection statistics, teleop entry
points, host plugins, HTTP improvements and the updated console. Both the
Python API and HTTP `/run` use `platform/domains/run_admission.py`.
See the [development guide](../../docs/development.md).

```text
web/                         independent Vue UI and reverse proxy
        HTTP commands, status, logs and artifacts
client/http_api.py           compose platform/routes/, static hosting, API server
client/service.py            Python ClientRuntime interface
client/runtime.py            shared state and main's domain composition
platform/domains/            admission, lifecycle, control, System0 and other domains
platform/routes/             main's existing HTTP route mixins
platform/                    Monitor, Watcher, motion loop and recording modules
robot/                       model/robot protocol clients
        gRPC
adapter/ + motion/           hardware/simulation, cameras, input events and execution
```

`platform/server.py` remains a compatibility launcher/import alias. It shares
the exact runtime module with the new entry point: there is no copied state,
second action queue or alternate takeover state machine.

## Local development

For deployment use [XR Harness](../../../DEPLOY.md). To exercise the API locally,
install the robot dependencies and start the API from `xr-cerebellum/`:

```sh
python -m pip install ./cerebellum/robot
PYTHONPATH="$PWD/cerebellum" python -m client serve --host 127.0.0.1 --port 5016
```

Build the console from the same checkout (no dev server — one port per process):

```sh
cd web
pnpm install --frozen-lockfile
pnpm build
```

Restart the resident API with `--web-dist "$PWD/web/dist"` (run from `xr-cerebellum/`) to serve the build same-origin, then open http://127.0.0.1:5016.
Choose/register the intended System0 in Settings before starting a task.
Rebuilding the WebUI does not restart a task; the client remains the task owner.
The API-only entry point deliberately ignores legacy web-dist fallback
directories; `--web-dist /absolute/path` explicitly opts into combined hosting.

Use the existing `cerebellum/scripts/xrctl.py` with the client API URL to inspect/control
the runtime without opening a browser. Run its `--help` for the existing command
syntax and operator confirmation fields.

## Python integrations without HTTP

```python
from client import ClientRuntime

client = ClientRuntime()
state = client.status()
description = client.describe(['run', 'system0'])
# Explicitly submit a valid RunRequest when execution is intended:
# payload, status = client.run(request, headers=control_headers)
# payload, status = client.control(control_envelope, headers=control_headers)
```

`run()` uses the same actor policy, control lock, validation, selected-adapter
binding, recording setup and startup acknowledgement as POST /run. Return values
are `(payload, status)`; control policy/lock failures raise the existing
`ControlPlaneError`. The embedding application must keep the process alive for
the task's lifetime. A handle does not start HTTP or background input/observation
readers. Use the resident `serve` entry point when adapter input subscriptions,
discovery retry and observation streaming are required.

## First-version boundary

This is a structural extraction, not a replacement motion implementation.
Domain modules remain under `platform/` and resolve their shared host through
the `server` alias registered by `client.runtime`. This alias loads no HTTP
listener or `client.http_api`; legacy `server.Handler` is resolved lazily.
SDK and HTTP callers share one process-wide runtime. Multiple independent
runtime instances in a single process are not supported.

The platform currently uses its own `cerebellum_robot` + motion execution chain;
this branch does not add a dependency on the separate `x2robot_client` SDK.
Reusing that SDK through an Adapter is a later backend integration, and must
preserve a single owner for inference, action dispatch and takeover epochs.

## Regression checks

### Multiple System0 inputs

The selected System0 remains the default executor. Additional connections can
subscribe to RAP State without selecting another executor. A State-only device
(for example a controller) needs no Motion service or cameras. A complete robot
can also be an input and remains eligible for primary selection.

- `POST /system0/configure`: `{ "system0": "controller", "motion_addr": "host:50055", "role": "input", "input_targets": [{"instance_id": "input", "capability": "state"}], "input_rate_hz": 5 }`.
- `GET /system0/inputs`: discovered readable capabilities, subscriptions, latest
  frames and connection status. Binary samples show their byte length.
- `POST /system0/inputs/read`: `{ "system0": "controller", "targets": [{"instance_id": "input", "capability": "state"}] }`
  reads once; image data is base64 encoded.
- `GET /system0/inputs/stream?system0=controller`: NDJSON snapshots containing
  complete samples, including base64 image data. This relays latest frames;
  it is not a lossless recording or replay log.
- Configure `input_targets: []` to stop a subscription; `POST /system0/inputs/remove`
  with `{ "system0": "controller" }` removes the connection. Select another primary
  before removing the currently selected robot.

Connections and subscriptions persist in `system0-connections.json` and resume
when the resident Client starts. Disconnected streams discard their old frames
and reconnect; stalled streams are marked stale. Source identity includes the
System0 ID and source ID. Source timestamps and clock IDs are preserved, without
assuming clocks from different machines are synchronized.

Receiving an input does not send Motion commands. Input-to-action mapping for
remote teleoperation is not implemented here; it belongs to teleoperation
activation. Existing local teleoperation behavior is unchanged.

### Test commands

```sh
python -m unittest discover -s cerebellum/client/tests -v
CEREBELLUM_SYSTEM0_LEGACY=1 python -m unittest discover -s cerebellum/platform/tests -v
cd web
pnpm test
pnpm typecheck
pnpm build
```

Client integration tests replace device/worker operations with test doubles and
use isolated temporary data. They exercise the real HTTP server and Python API
without robot hardware. The legacy platform suite uses explicit legacy System0
fixtures; its default-discovery test overrides this flag and exercises Describe
against a local gRPC fixture.

After installing the managed core, verify the deployment from the XR Harness
repository root. Use the site configuration you installed with.

```sh
./xr-harness doctor --config var/site.json
```

See the [deployment guide](../../../DEPLOY.md#first-installation) for the expected
checks.
