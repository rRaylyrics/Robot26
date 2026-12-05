# Single-worker container

English | [中文](README.zh.md)

This configuration defaults to Isaac 5.1. For the verified Isaac 6.1 native-process setup, see [Isaac 6.1](../docs/isaac61.md). Use the base image for the matching Isaac version.

One container runs the RAP parent and three children for Isaac control and capture, state/RGBD, and recording encoding. Prepare the simulator dependencies in the base image. When WHEP is enabled, a separate media manager runs MediaMTX and a CPU publisher and FFmpeg encoder for each camera. It reads the existing shared RGB frames directly and needs no JPEG conversion or additional simulator or GPU instance.

The base image must already have Isaac Sim 5.1, IsaacLab, cuRobo, NumPy, and OpenCV. Set `BASE_IMAGE` and `ISAAC_PYTHON` explicitly. The IsaacLab, cuRobo, and experience paths must match the image layout. Keep the Isaac environment's protobuf and install RAP in its own virtual environment.

## Prerequisites

- Mount at least 256 MiB of tmpfs at `/tmp` for the anonymous mmap frame ring. The Compose example uses 2 GiB. Capture uses memory. Recordings persist in `output/recordings/`. Inspect `state.log`, `record.log`, and `worker.log` for state, recording, and simulator logs.
- Use a Linux NVIDIA GPU host with Docker Compose and NVIDIA Container Toolkit. Verify free GPU memory and port availability. Manual device and driver-library mounts on older hosts are unsupported.
- Set `ROBODOJO_ROOT` to an unmodified official RoboDojo checkout at `f57e1633ffed59761bc8e568cfe7530c4b33381c`, with the submodules pinned by that commit. Compose mounts it read-only at `/opt/RoboDojo`. Use the official checkout without local integration patches.
- Set `ROBODOJO_ASSETS` to the full Assets directory containing `Eval_Layout/RoboDojo/arx_x5/0`. Symlinks must resolve inside the container. Recreate links that reference host-only absolute paths.
- The base image provides IsaacLab and cuRobo under `/workspace/RoboDojo/third_party`. The environment source loads from `/opt/RoboDojo`.

## Prepare the official source

Create a new directory. Leave the checkout used by any active worker in place.

```bash
git clone --no-checkout https://github.com/RoboDojo-Benchmark/RoboDojo.git /srv/RoboDojo-official-f57e163
git -C /srv/RoboDojo-official-f57e163 checkout --detach f57e1633ffed59761bc8e568cfe7530c4b33381c
git -C /srv/RoboDojo-official-f57e163 submodule update --init --recursive
git -C /srv/RoboDojo-official-f57e163 diff --exit-code HEAD
```

RAP's `extensions/` covers action execution, joint-column mapping for official planner trajectories, saved-layout object IDs, and initial joint state and velocity reset fixes. `engine.py` restores PhysX gravity for active bodies according to USD declarations. The pinned official source provides the API, and the RAP image supplies the extensions.

For an upgrade, build the new RAP image and point the worker at the new official directory. To roll back, restore the previous image and source mount together. Keep the running worker's checkout intact. Logs and recordings go to a separate output volume and caches go to a separate cache volume.

## Build from the public RoboDojo release

Use an NVIDIA Linux host with Docker, NVIDIA Container Toolkit and Git LFS. The [official RoboDojo installation and asset guide](https://robodojo-benchmark.com/doc/usage/install-and-download/) covers the native stack and data. The clone above pins the code and submodules that this RAP adapter expects.

1. Build the official Isaac Sim 5.1 image from the pinned checkout. If the simulator dependencies are already installed on the host, use [the Isaac Sim 6.1 native route](../docs/isaac61.md) for that version.
2. Download the public robot, object, material and layout assets. The upstream script may create an `Assets` symlink. Move that link aside after obtaining its real absolute path, so Docker can mount the assets at `/opt/RoboDojo/Assets`.
3. Reuse the variables below for **Build and run**. The interpreter path in the public image differs from the pre-provisioned image in the examples.

```bash
export ROBODOJO_ROOT=/srv/RoboDojo-official-f57e163
export BASE_IMAGE=robodojo-public:f57e163-isaac51
export ISAAC_PYTHON=/root/miniconda3/envs/RoboDojo/bin/python
docker build -t "$BASE_IMAGE" "$ROBODOJO_ROOT"
bash "$ROBODOJO_ROOT/scripts/init_assets.sh"
export ROBODOJO_ASSETS="$(realpath "$ROBODOJO_ROOT/Assets")"
test -d "$ROBODOJO_ASSETS/Eval_Layout/RoboDojo/arx_x5/0"
if [ -L "$ROBODOJO_ROOT/Assets" ]; then
  mv "$ROBODOJO_ROOT/Assets" "$ROBODOJO_ROOT/Assets.host-link"
  mkdir "$ROBODOJO_ROOT/Assets"
fi
```

Run the Compose build in `XR-Harness/rap-runtime`, then run the read-only startup and `probe` below. On the same host, add `127.0.0.1:53170` in **Debug → Run settings → System 0 → Add**. On a separate XR Harness host, use the reachable published gRPC address. Open device details and check the runtime identity, capability declarations, state and cameras. When ready to run simulation tasks, stop the read-only container before bringing up the writable service on that port.

## Build and run

Action profile v3 omits per-action `steps`. Before upgrading, refresh Describe, remove the single-action step requirement from parameters and prompts, and send only fields listed in the current schema from MCP or policy clients. Keep the episode budget setting. Wait for the worker to go idle, then migrate RAP and its clients together. The probe at `rap/adapters/robodojo/tools/probe.py --exercise` uses automatic duration. Check its actual steps and three recordings in the report.

`move_joints` uses official single-cycle joint interpolation. The RAP quintic curve and its velocity, acceleration, and jerk limits do not apply. Refresh Describe after upgrading. Preview reports one control cycle. Check measured error for the default `target_reached` completion, or request `commands_sent` for continuous native commands.

The RAP image includes the streaming completion fix for successful episodes. No configuration, port, or patch changes are required. When `stream_end_reason=episode_succeeded`, read the final result and leave the unexecuted suffix alone. Wait for an idle instance before updating. This documentation does not establish deployment status.

Run from `rap-runtime/`. Replace example paths with the actual locations and use `ss -ltn` to check ports.

```bash
: "${BASE_IMAGE:?Set the provisioned Isaac base image}"
: "${ISAAC_PYTHON:?Set the interpreter path inside the base image}"
export ROBODOJO_ROOT="${ROBODOJO_ROOT:-/srv/RoboDojo-official-f57e163}"
export ROBODOJO_ASSETS="${ROBODOJO_ASSETS:-/srv/RoboDojo-assets}"
export RAP_PORT=53170
export GPU_ID=0
# 阅读并接受对应许可后配置：
export ACCEPT_EULA=Y
export OMNI_KIT_ACCEPT_EULA=YES

git -C "$ROBODOJO_ROOT" rev-parse HEAD
ss -ltn
mkdir -p "$ROBODOJO_ROOT/Assets"  # nested read-only bind mount target
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml config
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml build
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml up -d
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml logs -f
```

Loopback is the default. On a trusted LAN, explicitly set `export BIND_IP=0.0.0.0` if remote access is needed. The current gRPC listener has no authentication or TLS. Each worker needs a separate Compose project, ports, and output volume. Keep writable caches and outputs separate.

For the initial read-only check, build the image as above and run the following **in place of** `up -d`, in a new Compose project with a free host port. The service binds inside the container, and Compose publishes it on the host loopback.

```sh
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml \
  run --detach --service-ports simulator --adapter robodojo --read-only \
  --bind 0.0.0.0:50056 --runtime-id robodojo-test --output /var/lib/rap/output
```

Use the exact returned container ID for logs and cleanup. Run the probe below without `--exercise`.

For WHEP/WebRTC preview, use free HTTP and UDP ports the client can reach.

```bash
export WHEP_BIND_IP=192.168.1.10
export WHEP_PORT=8889
export WHEP_UDP_PORT=8189
export RAP_WHEP_URL=http://192.168.1.10:8889
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.whep.yaml config
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.whep.yaml up -d
```

`rgb_stream` returns `/camera.front/whep`, `/camera.left_wrist/whep`, and `/camera.right_wrist/whep`. Browsers negotiate WHEP by posting SDP. Use MediaMTX's `/camera.front/` page to preview. Cerebellum discovers the stream from RAP and plays it.

The media process logs to `whep.log`. Each camera defaults to up to 30 fps using the same capture group. Slow encoding leaves control independent. After more than two seconds without capture, publishing stops and the player reconnects when it resumes. WHEP can run by itself. Match internal and external UDP ports, use separate ports per worker, and use HTTPS signaling from HTTPS pages. Public Internet traversal requires other configuration.

For optional HTTP MJPEG preview, check the port and set an address on the trusted LAN.

```bash
export PREVIEW_BIND_IP=192.168.1.10
export PREVIEW_PORT=53158
export RAP_RGB_STREAM_URL=http://192.168.1.10:53158
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.preview.yaml config
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.preview.yaml up -d
```

Describe advertises `rgb_stream` for each camera. RAP.Read ONCE returns its URL. Use `curl --max-time 2 -o /tmp/front.mjpeg http://192.168.1.10:53158/rgb/camera.front.mjpg` to check multipart JPEG. A timeout is expected for a continuous stream. Logs are in `preview.log`. Preview neither saves files nor affects recording. It has no authentication.

Check from a Python environment with RAP installed.

```bash
python -m rap.adapters.robodojo.tools.probe --address 127.0.0.1:53170 --report /tmp/rap-read.json
# 仅对独立验收回合：重置并执行小幅关节动作，生成录像
python -m rap.adapters.robodojo.tools.probe --address 127.0.0.1:53170 --exercise --report /tmp/rap-motion.json
```

Retrieve recordings and logs.

```bash
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml cp simulator:/var/lib/rap/output ./rap-output
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml stop
```

`stop` and `down` retain volumes. Preserve experiment data by avoiding `down -v`. The health check only calls Read for environment.state, without motion or reset.

Verify Describe and Read on each deployed simulator before starting an episode.

The loaded SDK/USD supplies camera calibration. Check `camera_geometry.semantics.calibration` in Describe for each camera and `T_world_camera` / `T_world_tcp` from the same State capture. The recorded calibration change was tested offline. Verify the installation against the [calibration contract](../../../../docs/camera-calibration.md).

### Optional node HTTP service

Choose an unused `NODE_HTTP_PORT` and add `-f rap/adapters/robodojo/deploy/compose.nodes.yaml` to the Compose command. The extra service listens on port 50058 inside the container. `BIND_IP` controls the host binding, which defaults to loopback. Browse `http://<host>:<NODE_HTTP_PORT>/rap` for the tree and node URLs. Use separate gRPC and camera ports. See the [node interface](../../../../docs/nodes.md).

### Grasp TCP upgrade

Describe derives `T_eef_tcp` from official USD finger collision surfaces and closed-joint reference positions. `move_eef.target_pose` and `state.end_pose` refer to the fixed grasp center. The native `link6` appears separately as `eef_frame`, `T_world_eef`, and `eef_pose`. Planning converts internally. Refresh Describe and State after an upgrade and convert any old link6 targets before using them as TCP targets. The OpenPI joint VLA binding keeps its existing meaning. For EEF models, set `rap_binding.tool_reference=grasp_center` only when it matches the training coordinates.

After updating fingertip metadata, check Describe for `tcp_geometry.fingertip_extent`, `contacts[].collision_bounds_tcp_at_reference`, and `opening_axis_tcp`. These fields describe geometry without changing the grasp TCP or EEF targets. This metadata check does not require motion.

To include action state traces, add `--build-arg RAP_REVISION="$(git rev-parse HEAD)"` to the Docker build from a clean committed checkout. Recordings and `states.jsonl.gz` share the persistent output volume. The recording process uses standard Python gzip.

Use matching RAP v3 Describe/Write/Read bindings. Cancel the original Write stream to stop its operation. Migrate clients away from old SDK wrappers including execute_action, get_status, and reset_env.

Read always returns a stream. Consume it with async for or await call.read(). For a one-item Write, send one item and call done_writing(), or pass an iterator with one WriteInput. Migrate callers of write_once, write_stream, stream_read, and describe_devices to the three-method SDK.
