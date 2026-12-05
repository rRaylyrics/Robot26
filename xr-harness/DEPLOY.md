# Deploy XR Harness

The core runs XR Brain and XR Cerebellum together. RAP Runtime runs in the device or simulator environment. A single XR Harness checkout contains all three components.

## Choose an entry point

| Goal | Installation | Configuration |
| --- | --- | --- |
| Run the integrated stack | [First installation](#first-installation) | [Site configuration](#site-configuration) |
| Run XR Brain on its own | [Brain deployment](xr-brain/DEPLOY.md#standalone-installation) | [Profiles, model providers, and XR plugins](xr-brain/DEPLOY.md#configuration) |
| Start a simulated device | [RoboDojo deployment](rap-runtime/rap/adapters/robodojo/deploy/README.md) | [RoboDojo adapter](rap-runtime/rap/adapters/robodojo/README.md) |
| Deploy RAP for a specific device or simulator | [RAP onboarding](rap-runtime/docs/onboarding/README.md) | [Adapter environments and instance configuration](rap-runtime/docs/onboarding/deploy-existing.md) |

## First installation

1. Prepare the core host with Python 3.12 or newer, Node 24.9 or newer, pnpm, and Brain's native build tools. The sample selects Python 3.12 through `platform.python`.
2. Run the commands below from the XR Harness repository root. Enter the Brain model API URL and model ID. Leave the optional RAP address blank to start with an empty device list.
3. Open [Cerebellum](http://127.0.0.1:5006). The operator UI opens Brain through the same browser origin. Use `doctor` to check the component trees, listeners, Brain model route, and embedded connection. If the site file specifies a RAP endpoint, `doctor` also checks it with Describe and Read.
4. Add a device from the System 0 panel or set its address and stable connection ID in the site file and run `link`. For a simulator check, deploy [RoboDojo](rap-runtime/rap/adapters/robodojo/deploy/README.md) and register its read-only instance.

```sh
./xr-harness verify
./xr-harness configure --config var/site.json
./xr-harness install --config var/site.json
./xr-harness doctor --config var/site.json
```

The default core listeners use loopback. Cerebellum uses port 5006, Brain uses port 5008, and the Brain mailbox uses port 5057. For remote browser access, configure an HTTPS reverse proxy that serves the Brain embedding on the same origin.

## Site configuration

Start from [the sample site file](deploy/site.example.json). `configure` creates a new site file. Edit that file to adjust an existing deployment. The installer applies the site file when installing the managed core.

| Site section | What to set |
| --- | --- |
| `dataRoot` | Data, logs, and the managed Brain profiles for this deployment. Choose a separate location for a separate instance. |
| `harness` | Brain listener, profile, mailbox URL, and model endpoint and capabilities. Supply the key at the prompt or through `XR_API_KEY`. |
| `platform` | Cerebellum listener and Python interpreter, watcher, and optional VLA registry and backend. See [Cerebellum settings](xr-cerebellum/DEPLOY.md#configuration). |
| `rap` | Connection fields may be left blank for core-only installations. To register a device, set its reachable gRPC `address` and a stable platform connection `id`. Keep `select` off for a read-only instance. |
| `rap.deployment` | Device-host container settings used by RAP installation. See [Install RAP](#install-rap). |
| `environment` | Pass site-specific environment variables to the services. To enable cloud upload, follow [Cerebellum recording upload](xr-cerebellum/DEPLOY.md#recording-upload). |

Store site files, credentials, and runtime data outside tracked files. `configure` stores a supplied API key in `secrets.json` alongside the site file.

To opt in to managed Brain feedback telemetry, set `DSH_TELEMETRY_MODE=FEEDBACK_ONLY` in the private site environment.

Link judgments and Monitor reuse Brain's current default model when their own model settings are blank. Choose a model with image input in Brain, or configure either channel's model address and name in Cerebellum. Link P12a tests first-token scoring and falls back to JSON on the selected model when scoring is unavailable. Wall Brain requires a dedicated scoring endpoint.

### RAP Web

To start the native [RAP Web console](rap-runtime/docs/debug.md) with the local core, set `platform.rapDebugPort` to an unused port such as `2889` before starting XR Harness. The console listens on loopback. Open a registered RAP v3 device's details and choose **RAP Web** to open its capability tree, live reads, command controls and MAP in a separate tab. Control requests go directly to RAP. Use those controls while platform tasks, teleoperation and homing are idle.


## Install RAP

Use the [RoboDojo deployment guide](rap-runtime/rap/adapters/robodojo/deploy/README.md) to prepare the simulator and start its RAP instance. For Docker-based installation with the XR Harness installer, create a site file on the RAP host. Fill in `rap.deployment` with the verified base image, Python interpreter, bind address, adapter arguments, and any required mounts.

```sh
./xr-harness configure --config var/robot-site.json
# Edit var/robot-site.json for the selected adapter before installing.
./xr-harness install --role rap --config var/robot-site.json
./xr-harness doctor --role rap --config var/robot-site.json
```

For a RAP-only host, leave the Brain API key prompt empty. Keep `rap.deployment.readOnly` enabled for the first check. RAP's `deployment.bind` is the local listen address. The core's `rap.address` is the endpoint reachable from the core host. On a shared host, use `install --role all` with a site file that configures both roles.

For a core on another host, set `rap.deployment.bind` to the RAP host's reachable interface and port, and set the core's `rap.address` to that endpoint. The default loopback listener accepts connections only from the RAP host. Restrict a network-facing RAP port to authorized core hosts with the host firewall. The RAP gRPC listener does not authenticate clients. After installation, run the RAP doctor and use **Test connection** from the consuming platform to verify both paths.

## Operate the core

- Use `start`, `stop`, and `restart` to manage the core and the container manager to manage RAP.
- Use `link` to reapply RAP registration, the selected watcher/VLA settings, and the Brain mailbox connection.
- Use [Brain setup](xr-brain/DEPLOY.md#voice-input) for local SenseVoice. Cerebellum's speech features use the same Brain service.
- Use the [systemd user unit template](deploy/xr-harness.service.example) for a Linux-managed core. Run its starts and stops through that supervisor.
