# RAP v3 device plugins

English | [中文](README.zh.md)

Use `kind=rap` and `rap-connection-v1` in the unified extension registry. The manifest declares the connection only. Desktop, RoboDojo, and X2Real have distinct manifests and IDs. Capabilities, units, frames, bindings, and the task catalog come from v3 Describe. The shared client handles Describe, Write, and Read. Motion goes through the platform gateway. Keep SDK, ROS, Isaac, and device drivers in the remote RAP process.

Set `CEREBELLUM_DEVICE_PROVIDERS_DIR` to a trusted host directory for deployment manifests. Store it outside the release tree and retain it across releases. When unset, the registry uses the repository directory in the example.

Start the remote RAP v3 instance before creating its manifest.

```sh
python cerebellum/tools/install_rap_provider.py --backend desktop --id desktop2 \
  --address 192.0.2.132:50055 \
  --output cerebellum/plugins/device_providers/desktop2.json
python cerebellum/tools/install_rap_provider.py --backend robodojo --id robodojo \
  --address ROBODOJO_HOST:PORT \
  --output cerebellum/plugins/device_providers/robodojo.json
python cerebellum/tools/install_rap_provider.py --backend x2real --id x2real \
  --address X2REAL_HOST:PORT \
  --output cerebellum/plugins/device_providers/x2real.json
```

Add the corresponding `{"kind":"rap","id":"desktop2"}` entry to the existing extension profile, retaining other entries. Restart and select the device explicitly in System0. A persisted user connection takes priority over a manifest with the same ID. To migrate a device, back up and remove only that persisted row, install the manifest with the same ID, and select it again. The repository ships no running endpoints. The command prepares a manifest without provisioning a simulator, GPU, or task.

Deselect the device as master or slave before removing it from registered RAP devices. Removal is blocked during a task. A normal user row is deleted. For a manifest-provided connection, the user connection file records the ID in `removed_provider_ids`. The manifest and profile stay intact, and refreshes or restarts keep the ID removed. To register it again via Add, enter the endpoint explicitly. The new user connection has no inherited provider trust or selection. To restore manifest management, stop the platform, back up and remove the user row and its ID from `removed_provider_ids`, restart, and select it explicitly. Do not repoint a selected device by silently changing its address.

Production sets `CEREBELLUM_RAP_PROTOCOL=3`, which rejects v2 fallback. Development or migration without this setting can negotiate legacy versions. Inspect raw `rap_capabilities` for debugging. Dense RTC replacement has no v3 contract and is rejected. Ordered Write remains available.

## Multiple endpoint candidates and diagnostics

Validate batches from another session or a central manifest using `cerebellum/tools/check_rap_registry.py`. It reads input and produces sanitized diagnostics without installing, selecting, probing, or writing platform data.

```json
{"schema": 1, "endpoints": [
  "198.51.100.64:50120",
  {"id": "desktop2", "address": "192.0.2.132:50055",
   "label": "Desktop 2", "media_stream_base": "http://192.0.2.132:25938"},
  {"id": "x2real-lab", "address": "198.51.100.64:50120",
   "label": "X2Real lab", "role": "executor"}
]}
```

```sh
python cerebellum/tools/check_rap_registry.py --input endpoints.json
# 显式写出已接受项的 provider 清单（仍然需要 profile + System0 显式激活）：
python cerebellum/tools/check_rap_registry.py --input endpoints.json --output-dir /tmp/rap-manifests
```

A bare endpoint gets a stable `rap-<sha12>` ID. Object entries require an `id`, which may reuse an existing binding. Duplicate IDs, non-`host:port` addresses, and TLS or token fields are rejected with reasons. Exit code `0` means accepted, `1` means some entries were rejected, and `2` indicates unreadable or invalid input. Output uses `schema=1/kind=rap/protocol=rap-connection-v1`. Discover device capabilities separately through Describe.

## Device identity and homing

- Require `protocol_version=3`, a `runtime_id`, and unique device and capability trees.
- For trajectory or action support, check the advertised arm `follow_trajectory` or native `move_eef`/`move_joints` capabilities and state. Verify units, frames, and action layout.
- Check at least the `camera.front` observation. Show WHEP only when the runtime advertises a real WHEP channel.
- Determine homing from advertised `return_home` or a verified joint control projection. The observed X2Real G instance advertises home. Run Describe for each deployment. SDK home, environment reset, and all-zero joints have different meanings.
- Registration or activation failure preserves the prior valid selection, live endpoint, and provider marker. Report the Describe failure without echoing tokens or credentialed URLs.

## Task cards and System0 binding

Cards carry references in `panel: "System0执行层"` through `system0`, `gripper_reverse`, and `master_follow`. They do not carry endpoint snapshots.

- A card that references the active validated provider with the same execution settings reuses the live binding and provider fingerprint. It does not rebuild the observation or command paths or repeat Describe.
- A different device or execution setting follows normal activation with Describe, health and capability checks, and atomic persistence under the run, teleoperation, and replay locks. Failure leaves the prior selection and reports the cause. A gripper-only change for the same ID retains the current scene when the card omits it.
- Imported `motion_addr`, `snapshot`, and similar fields cannot override the live registry. Manage System0 addresses through `/system0/configure` or device manifests.
