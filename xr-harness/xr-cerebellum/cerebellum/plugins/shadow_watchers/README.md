# Shadow Watcher examples

English | [中文](README.zh.md)

This namespace has no top-level `plugin.yaml`, so `plugins.discover()` neither scans nor executes it. Shadow Watchers are disabled by default.

Select an explicit deployment profile. The two entry points are listed in precedence order.

```bash
# 统一扩展 profile：设置后是唯一选择入口，旧变量被忽略
CEREBELLUM_EXTENSION_PROFILE='{"schema":1,"extensions":[{"kind":"shadow-watcher","id":"demo_system0_observer"}]}'

# 旧入口：仅在统一 profile 未设置时生效
CEREBELLUM_SHADOW_WATCHER_PROFILE=plugins/shadow_watchers/profiles/demo.json
```

Relative paths resolve from the Cerebellum installation root, `cerebellum/` for host installations and `/opt/xr-cerebellum/` in the image. Deployments can use trusted absolute paths. With no profile the package is not imported, no thread starts, and the endpoint returns `{ok:true,plugins:[]}`. The unified registry reads `manifest.json` for ID validation independently of the telemetry loader.

## Contract

`GET /api/v1/shadow-watchers` returns HTTP 200.

```json
{"ok": true, "plugins": [{
  "id": "demo_system0_observer", "label": "System0 只读观测样板",
  "version": "0.1.0", "status": "running",
  "latest_evidence": {"observed_at_ms": 0, "run_id": null,
                      "source": "system0:state", "summary": "..."}
}], "profile_error": "optional"}
```

- `status` is `idle`, `running`, `unavailable`, or `error`.
- Missing or stale System0 state returns `unavailable` with `latest_evidence:null`.
- GET returns the running service's latest sample. Before startup it returns an empty list, even if a profile is set. GET creates no service, sample, or action.
- `start_background_services` starts sampling. `stop` clears snapshots and cancels in-flight children. A new start samples afresh and rejects late writes from the previous generation.

## Profiles and additional plugins

Example `profiles/demo.json`:

```json
{"schema": 1, "sample_interval_s": 10,
 "plugins": [{"id": "demo_system0_observer", "label": "System0 只读观测样板"}]}
```

Add a reviewed package in `shadow_watchers/<id>/` and select it in the profile. Its ID must equal its directory name. The evaluator runs as the service user with the same filesystem permissions. Process isolation limits crashes, timeouts, and output. Use only trusted reviewed local packages.

On macOS, the platform owns the fixed spawn bootstrap. The profile selects the trusted package and its entry. Spawn passes a minimal environment and the bootstrap closes inherited application, socket, and log file descriptors. The evaluator can still open files readable by its user, signal processes, and access the network. Use an outer container or sandbox for stronger isolation.

`<id>/manifest.json`:

```json
{"schema": 1, "id": "demo_system0_observer", "version": "0.1.0",
 "kind": "shadow-watcher-evaluator", "protocol": "stdin-json-v1",
 "entry": "evaluator.py", "timeout_ms": 800}
```

A `profile_error` reports incompatible schemas, kind or protocol mismatches, duplicate IDs, telemetry name collisions, invalid IDs, parent traversal or absolute paths, escaped package or entry paths, entries other than one in-package Python file, and invalid timeouts. One invalid entry is dropped. Other plugins and platform startup continue.

## Execution limits

- The platform uses read-only `_system0_deps(selected)["get_state"]` (`GetState`) for fresh data. It sends joint count, end-effector dimensions, busy state, backend, state and observation timestamps, and run ID as JSON on stdin. It includes no device handle, address, secret, or action channel.
- The child runs `python -I -B <in-package evaluator.py>` with minimal environment, plugin package as working directory, a `timeout_ms` between 100 and 5000, and at most 16 KiB of JSON stdin.
- On macOS, fork-before-exec with gRPC threads caused a pre-exec child crash and recursive libdispatch lock. The platform uses `os.posix_spawn(..., setsid=True)`. A fixed platform bootstrap changes into the package, closes all inherited descriptors except standard streams, then calls `execve` for `python -I -B <entry>`. It uses no shell or global `GRPC_*` fork options. Linux and other platforms use `Popen(start_new_session=True)`.
- Read stdout and stderr concurrently with 64 KiB and 4 KiB limits, respectively. On overflow, timeout, or pipe failure, kill and reap the group. Stdout must be a single strict UTF-8 JSON object. Invalid output marks that plugin as `error`.
- Stderr is bounded and omitted from the API. Only the exit code is reported for nonzero exits.
- The platform sets time, run ID, and source. The child supplies `summary` only.
- Evaluator failures, timeouts, invalid output, launch errors, and I/O errors affect only that plugin and report sanitized errors.

## Verification without a device

```bash
# 1) 只验证 profile/端点接线（不接触实机）
curl -s http://127.0.0.1:5006/api/v1/shadow-watchers

# 2) 有真机时看证据来源与新鲜度
CEREBELLUM_SHADOW_WATCHER_PROFILE=plugins/shadow_watchers/profiles/demo.json \
  python -m client serve --host 127.0.0.1 --port 5006
# latest_evidence.source 必须是 system0:state；observed_at_ms 是本次采样时间，
# 不是缓存时间。设备不可达时保持 unavailable/null。
```

The check observes read-only shadow state. It starts no motion run, writes no stop sentinel, and changes no authoritative state.
