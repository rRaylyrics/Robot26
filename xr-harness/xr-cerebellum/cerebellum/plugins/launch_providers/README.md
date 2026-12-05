# Watcher and monitor launch providers

English | [中文](README.zh.md)

This directory ships trusted watcher and monitor delegation as data. The `cerebellum/platform/launch/providers/BUILTIN_PROVIDER_CATALOG` builds argv. The host owns admission, sentinels, files, environment, locks, process lifecycle, and cleanup.

```text
plugins/launch_providers/
  manifests/
    quiet_link.json       # watcher, base=link
    strict_rules.json     # watcher, base=rules
    wide_monitor.json     # monitor, base=mid_term
  profiles/example.json   # 统一 profile 示例（选中上面两个固定例子）
  catalog.py              # 只读 discovery + 闭合清单校验
```

## Manifest schema

Use `manifests/<id>.json` or `<id>/manifest.json`. Unknown keys are rejected.

| Key | Required | Meaning |
|---|---|---|
| `schema` | Yes | Integer `1` |
| `kind` | Yes | `watcher` or `monitor` |
| `id` | Yes | Stable file ID matching `[a-z][a-z0-9_.-]{0,63}` |
| `version` | No | Defaults to `1`. Compared with the profile version. |
| `protocol` | No | `launch-provider-v1` |
| `base` | Yes | Built-in runner other than `agent` or `none` |
| `overrides` | No | Watcher judgment timing or monitor timing and display parameters |
| `label` / `description` | No | Inventory and documentation only, at most 200 and 500 characters |
| `enabled` | No | Metadata with default false. Explicit selection comes from the unified profile. |

The schema has no `entry`, `module`, `target`, `argv`, `command`, path, file, environment, credential, or permission fields. Manifests execute no code and receive neither `WatcherLaunchContext` nor `MonitorLaunchContext`, which include sentinel paths, run directories, device addresses, and per-run VLM keys. `launch.providers.variants` applies the trusted in-process override allowlist. Invalid fields invalidate the package and produce a diagnostic.

The run admission context supplies `enforce_stop`, `motion_judge_*`, `home_judge_*`, `watcher_states`, confirmation thresholds, `watcher_scheme`, `watcher_type`, `execution_scheme`, and device addresses such as `motion_addr`. A manifest that names them is rejected with a diagnostic containing fixed key names only. Selecting the invalid manifest fails closed. Watcher allows only `judge_interval_s`. Monitor allows `mid_term_s`, `long_term_midterms`, and `monitor_params`.

## Defaults and profile selection

- With `CEREBELLUM_EXTENSION_PROFILE` unset, examples appear in read-only inventory as `enabled=false`. Watcher and monitor use the built-in catalog.
- Select a package ID through the unified profile to activate it.

```bash
CEREBELLUM_EXTENSION_PROFILE=plugins/launch_providers/profiles/example.json \
  python -m client serve ...
```

`profiles/example.json` selects `watcher/quiet_link` and `monitor/wide_monitor`. The `/run` wire still uses `watcher_scheme=link` and `monitor=mid_term`. The host resolves a single delegate for the base through the registry, then uses the built-in builder. Multiple active variants, built-in and delegated conflicts, explicit `enabled:false`, invalid manifests, and duplicates fail closed.

Add a trusted package by adding a JSON manifest and, when needed, a profile entry. Existing platform wire and loader code support this path.
