# Cerebellum plugins

English | [中文](README.zh.md)

Each directory packages a capability that operators can install, start, stop, or replace independently.

```
plugins/
  <name>/
    plugin.yaml      # 清单：discovery 只读它，不 import 代码
    plugin.py        # 入口：create(manifest) -> 实例（start / stop / snapshot / health）
    README.md        # 这个插件干什么、覆盖什么、**不覆盖什么**
    DEPENDENCIES.md  # 依赖说明（外部服务 / 镜像 / 话题 / 系统包 / 不变量）
    vendor/          # 可选：厂商源码快照（只读参考，不参与构建）
    tests/           # 可选
```

## Manifest fields

| Field | Required | Meaning |
|---|---|---|
| `name` | Yes | Plugin and directory name, also the key in `snapshots()` |
| `version` | No | Plugin version |
| `kind` | No | Category such as `telemetry-source`, `sink`, or `bridge` |
| `enabled` | Yes | Start with the platform. Use `false` to install without starting. |
| `entry` | No | Module and factory in `module:factory` form, default `plugin:create` |
| `description` | No | One-line purpose |
| `channels` | No | Produced or consumed standard channels from `system0_registry.yaml` |
| `vendor` | No | Upstream repository, machine pin, container, or topic |
| `requires` | No | Prerequisites such as Python modules, ROS, and external services |
| `runtime` | No | Options such as `stale_after_s` |

## Loader API

```python
import plugins

plugins.discover()               # [PluginManifest] —— 只读清单，不 import 代码
plugins.load(manifest)           # import 入口 + create() -> 实例
plugins.start_enabled()          # 启动 enabled=true（每条 daemon 线程，非阻塞）
plugins.snapshots()              # {name: snapshot} —— 供 HTTP 暴露
plugins.stop_all()
```

## Plugin rules

1. The loader records load, start, and snapshot failures as `status=error` and logs them. The control plane, including `/run` and `/stop`, continues.
2. `start_enabled()` runs plugins in background threads so startup can proceed.
3. Preserve the single writer. Plugins read data or write through `platform/bindings/`. Review vendor topic usage and extra collection or publishing logic against the bindings migration record in `docs/BINDINGS_MIGRATION.md`.
4. Set `enabled: false` in the manifest to disable a plugin.

## Unified extension profile

`plugins/extensions.py` accepts one JSON selection in `CEREBELLUM_EXTENSION_PROFILE`. With the variable unset, legacy behavior applies. With it set, telemetry, shadow-watcher, panel, watcher, and monitor resolve through one boot registry. The data-only watcher and monitor packages in [launch_providers](launch_providers/README.md) default to disabled and require explicit selection. The remaining kinds reserve vocabulary. See [EXTENSIONS.md](EXTENSIONS.md) for types, format, and HTTP behavior.

## Installed plugins

| Plugin | Default | Purpose | Source |
|---|---|---|---|
| `host_monitor` | Enabled | XR Harness host monitoring with 1 Hz metrics, incident evidence, and local probes | This project |
| `host_watchdog` | Enabled | Read-only view of host systemd watchdog samples, incidents, gaps, and crashes | `plugins/host_watchdog/host/` |
| `system_monitor` | Disabled | Optional comparison with vendor ROS 2 telemetry | `xr/system/system_monitor` |
| `shadow_watchers/` | Disabled | Shadow evaluators selected by the unified profile or `CEREBELLUM_SHADOW_WATCHER_PROFILE` | This project |
| `launch_providers/` | Disabled | Data-only watcher and monitor delegation, with argv rendered by the built-in catalog | This project |

The telemetry loader skips `shadow_watchers/` because it has no top-level `plugin.yaml`. The unified registry reads its manifest for ID validation. See [Shadow Watchers](shadow_watchers/README.md).
