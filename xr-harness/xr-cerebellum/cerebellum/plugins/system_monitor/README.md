# Vendor system monitor comparison plugin

English | [中文](README.zh.md)

XR Harness defaults to its own `plugins/host_monitor`. This optional comparison plugin defaults to `enabled: false`. Enable it while the vendor node is present to compare equivalent fields, then disable it to avoid duplicate sampling. See `DEPENDENCIES.md`.

## Purpose

The vendor `system_monitor` ROS 2 node publishes host metrics:

- `/system_monitor/system_report` (`protocol/msg/SystemReport`)
- `/system_monitor/process_load` (`protocol/msg/ProcessLoad`)
- `/system_monitor/storage_capacity` (`protocol/msg/StorageCapacity`)

This read-only consumer subscribes, normalizes, and publishes platform views at `telemetry.host`, `telemetry.host.process`, and `telemetry.host.storage`. The vendor node remains the sole producer of the vendor samples. See `DEPENDENCIES.md` for the C++ build decision.

## Metric sources

| Metric | Vendor source at the tested pin | Platform source | Handling |
|---|---|---|---|
| CPU utilization | `cpu_load_percent` | `cpu_busy` from /proc/stat | Vendor |
| CPU temperature and frequency | `core_temp_celsius`, `cpu_freq_mhz[]` | None | Vendor |
| GPU | `gpu_load_percent`, currently zero | None | Vendor placeholder |
| Memory used | `memory_usage_mb` | `mem_used_pct` | Vendor with local total conversion |
| Disk I/O utilization | `disk_io[].io_util_percent` | None | Vendor |
| Network rate and drops | `network_io[]` | None | Vendor |
| TCP/UDP counts | `tcp/udp_connection_count` | None | Vendor |
| Disk capacity | Per-mount `StorageCapacity` | `disk_free_pct` | Vendor |
| Top processes | `ProcessLoad` | `top` from /proc | Vendor if Python type support is available |
| NVMe SMART | `nvme_disk_health_monitor` log | None | Vendor |
| Swap and available memory | None | `swap_used_pct`, `mem_available_mb` | Platform |
| CPU, I/O, and memory PSI | None | `psi.*_full10` | Platform incident evidence |
| Load average | None | `load1/5/15` | Platform |
| Concurrent finalization | None | `finalize{count,rss_mb,orphans}` | Platform incident evidence |
| Platform measurements | None | `obs`, `motion`, `platform_rpc_top` | Platform |
| Timeline and panel | None | sysmon events and `/system/monitor/*` | Platform |
| Host watchdog and crash collection | Container-local node | `plugins/host_watchdog/host/` | Host watchdog |
| Structured logs and heartbeat | Development log manager removes old logs | `logging_setup.py` | Platform |


## Installation and activation

1. XR Harness discovers the plugin in `plugins/system_monitor/` in the checkout. Provide its optional vendor dependencies in the core environment to collect vendor metrics.
2. Set `enabled: true` in `plugins/system_monitor/plugin.yaml` to start it, or leave `false` to install without starting.
3. Startup subscribes in a background thread. Missing rclpy, `protocol.msg`, or topics gives `unavailable|degraded|stale`; the control plane continues.
4. Read `vendor_plugins.system_monitor` in `GET /system/monitor/now`.

## Tests

```bash
cd xr-cerebellum/cerebellum && python -m pytest plugins/tests -q
```
