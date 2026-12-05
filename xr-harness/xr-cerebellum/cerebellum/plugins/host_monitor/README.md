# Host monitor plugin

English | [中文](README.zh.md)

XR Harness uses this built-in monitor for local host metrics. Enable the vendor monitor only when comparing measurements.

## Why this monitor is the default

The local monitor provides pressure, memory, load, and recording metrics alongside host telemetry. Enable the optional vendor plugin when comparing fields provided by the deployed node.

## Metric coverage

| Metric | This plugin | Vendor monitor on the tested device |
|---|---|---|
| CPU utilization and load average | `cpu_busy`, `load1,5,15` | `cpu_load_percent` only |
| CPU temperature and frequency | `thermal_throttle`, `cpu_freq_mhz` | `core_temp_celsius`, empty frequency |
| Used and available memory, swap, commit | All four | `memory_usage_mb` |
| CPU, I/O, and memory PSI | `psi.*_full10` | Unavailable |
| Disk I/O rates and utilization | `disk_io[]` | Empty |
| Disk size and free space | `disk_free_pct` and persisted capacity | `StorageCapacity` published no frames |
| Network rate, drops, errors | `network_io[]` | Empty |
| TCP and UDP connection counts | Available | Zero |
| NVMe temperature | `nvme[]` from sysfs | Logged by NvmeDiskHealthMonitor |
| Top process CPU and memory | `top` from /proc | ProcessLoad Python type support unavailable |
| Concurrent finalization | `finalize{count,rss_mb,orphans}` | Unavailable |
| Platform observation and RPC | `obs / platform_rpc_top` | Unavailable |
| Timeline and playback | Six hours in memory and daily JSONL for three days | Unavailable |
| Per-model thresholds | `plugin.yaml runtime.thresholds` | `config/{default,cx002,desktop}` |

## Vendor ideas used locally

The plugin implements these probes without vendor runtime dependencies.

1. Disk busy percentage uses the `ms_doing_io` delta from `/proc/diskstats`, corresponding to `DiskIoInfo.io_util_percent`.
2. Network drop and error deltas come from `/proc/net/dev`.
3. TCP and UDP counters count rows in `/proc/net/{tcp,tcp6,udp,udp6}`.
4. CPU frequency uses sysfs cpufreq with `/proc/cpuinfo` fallback.
5. Thermal throttling uses sysfs `thermal_throttle` counters as event inputs.
6. NVMe temperature comes from `/sys/class/nvme` without the nvme CLI.
7. Per-model thresholds live at `plugin.yaml runtime.thresholds`.

The probe runs without ROS 2. The host watchdog owns host-level checks and persistence.

## Installation and activation

1. XR Harness discovers the plugin in `plugins/host_monitor/` in the checkout.
2. With `enabled: true`, the platform injects the observation and RPC `probe` and starts the plugin. See `main()` in `platform/server.py`.
3. `/system/monitor/*` reuses the plugin's monitor and sample stream.
4. Adjust thresholds in `plugin.yaml runtime.thresholds`.

## Tests

```bash
cd xr-cerebellum/cerebellum && python -m pytest plugins/host_monitor/tests -q
```
