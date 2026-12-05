# Host watchdog observation plugin

English | [中文](README.zh.md)

The systemd [host watchdog](host/README.md) collects evidence outside the container. This plugin exposes that evidence read-only through the `plugins` section of `/system/monitor/now`, analogous to the vendor telemetry consumer.

## Host and container responsibilities

During the September 15, 2026 incident the Cerebellum container stopped first and its logs were lost. Its PID namespace showed 9 processes while the host had 458, including the control loop and browser. Chrome SIGTRAP evidence and a core dump were in the host's `/var/crash`.

| Part | Location | Responsibility |
|---|---|---|
| `plugins/host_watchdog/host/` | Host systemd | 1 Hz samples, threshold-triggered bundles, missing heartbeat records, and crash collection |
| `plugins/host_watchdog/` | Cerebellum platform process | Read `state_dir` and expose health and recent incidents |

The plugin's `start()` is a no-op. It leaves the service lifecycle to systemd and never writes `/var/log/xr-harness`.

## Snapshot

| Field | Meaning |
|---|---|
| `status / age_s` | Up to six seconds old means running, older means stale, and an inaccessible directory means unavailable |
| `sample` | Latest reduced sample of load, available memory, swap, PSI, disk, throttling, processes, finalization, and top five processes |
| `last_incident` | Matched thresholds, window length, dmesg tail, and PIDs in D state |
| `freezes` | Recent heartbeat gaps and their previous successful samples |
| `crash` | Apport count and summaries, crash event tail, and journald status |

Read full evidence on the host under `/var/log/xr-harness/`.

## Read-only data sources

```
/var/log/xr-harness/watchdog/watchdog-YYYYMMDD.jsonl
/var/log/xr-harness/incident/incident-YYYYMMDDTHHMMSS.json
/var/log/xr-harness/incident/freeze-YYYYMMDDTHHMMSS.json
/var/log/xr-harness/crash/*.meta.json
/var/log/xr-harness/crash/crash-events.jsonl
/var/log/xr-harness/crash/journald-state.json
```

## Installation

1. On the host, run `sudo bash xr-cerebellum/cerebellum/plugins/host_watchdog/host/install.sh` from the XR Harness checkout. It uses `/var/log/xr-harness/{watchdog,incident,crash}/`.
2. Give the XR Harness service account read access to `/var/log/xr-harness`. When logs are unavailable, the plugin reports `status=unavailable` and the control plane continues.

## Tests

```bash
cd xr-cerebellum/cerebellum && python -m pytest plugins/host_watchdog/tests -q
```
