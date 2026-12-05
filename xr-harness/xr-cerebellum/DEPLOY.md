# Deploy XR Cerebellum

Install and run Cerebellum through [XR Harness](../DEPLOY.md). The installer prepares the Python environment, builds the Web UI, registers any RAP in the site configuration, and connects Brain through `/xxrh/`.

## Configuration

| Area | Where to configure |
| --- | --- |
| Listener and persistent data | Use `platform.host`, `platform.port`, `platform.python`, and `dataRoot` in the [site settings](../DEPLOY.md#site-configuration). |
| RAP devices | Use `rap.address` and `rap.id` in the managed site file, or register the reachable gRPC endpoint with Cerebellum's [System0 configuration](docs/reference/SYSTEM0.md). Check the instance identity and capabilities before selecting it for execution. |
| Brain embedding | The XR Harness installer sets the Brain URL. Configure remote browser access through the [shared deployment guide](../DEPLOY.md#first-installation). |
| Watcher and VLA | Use `platform.watcher`, `platform.vlaRegistry`, and `platform.vlaBackend` in the managed site file. For backend capabilities and configuration, consult the [Watcher contract](docs/reference/WATCHER_CONTRACT.md) or [VLA registry](docs/reference/VLA_BACKENDS.md) as needed. |
| Voice input | Prepare [Brain's local SenseVoice model](../xr-brain/DEPLOY.md#voice-input). Cerebellum sends the completed WAV to Brain through its same-origin connection and stores task audio separately. |

## Recording upload

Cerebellum saves recordings locally by default. To enable uploads, copy the [blank upload template](cerebellum/configs/standard_bag.json.example) to a private file outside Git and set `CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG` to its absolute path. Add the variable to the `environment` object in the site file. Restart Cerebellum after changing its environment.

Choose one mode and complete its fields using your own storage.

| Mode | Required fields |
| --- | --- |
| `oss` | `endpoint`, `bucket`, `access_key_id`, and `access_key_secret` for your Alibaba Cloud OSS bucket. Install `oss2` in the Cerebellum Python environment if needed. |
| `sts` | `endpoint`, `bucket`, `sts_service_url`, `role_access_key_id`, and `role_access_key_secret`. The service exchanges the role credentials for short-lived OSS credentials. Requires `oss2`. |
| `presigned_url_template` | `url_template` for your storage's authorized PUT endpoint. The uploader replaces `{bag_name}` with the name without `.tar` and sends the tar via HTTP PUT. |

Enable **Automatic upload** in the recording settings when you want completed standard bags to be sent to this destination. For OSS or STS, **Upload directory** is an optional bucket-relative object prefix such as `project/session-1`. A blank field uses the JSON file's `prefix`. If both are blank, the object goes to the bucket root. For presigned PUT, the URL determines the object location.

For presigned PUT, upload records include the destination origin and omit the signed URL and upstream response body.

Previously provisioned files are only used if explicitly selected through the environment. Check the destination and replace any credentials from old deployments before enabling uploads. Upload-success notifications are also opt-in. Set `CEREBELLUM_EPISODE_STATS_CONFIG` to a private JSON file with your notification endpoint in `url` and an optional bearer `token` to enable them.

## Verify

Check `/healthz` and open the Web UI. For RAP, validate Describe and Read, including fresh state and the capabilities needed by the application. For embedded Brain, open `/xxrh/` and check authentication, session creation, and realtime connection. `./xr-harness doctor` runs the core checks from the XR Harness repository root.

For source changes and test commands, see [Development](docs/development.md).
