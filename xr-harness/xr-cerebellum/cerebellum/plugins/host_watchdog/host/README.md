# Host watchdog and incident evidence

English | [中文](README.zh.md)

The watchdog keeps host evidence available for diagnosing freezes and crashes after a platform container exits.

## Host-side collection

The container-local `sysmon.py` and `host_psi.py` see only their PID namespace. A recorded incident had 9 container processes and 458 host processes. The container stopped first and lost its logs. Journald received SIGABRT at 12:38 and 13:12. Chrome SIGTRAP evidence and a 66 MB core were in host `/var/crash`. The independent host service samples read-only at low scheduling priority.

## Platform observation

The [platform plugin](../README.md) reads samples, incident bundles, gaps, and crash summaries from `state_dir` and exposes them under `plugins` in `/system/monitor/now`. Mount `/var/log/xr-harness` read-only in the container. Compose and provision scripts use `-v /var/log/xr-harness:/var/log/xr-harness:ro`.

## Components

| File | Purpose |
|---|---|
| `xr-harness-watchdog.py` and `.service` | Record host samples at 1 Hz under `/var/log/xr-harness/watchdog/watchdog-YYYYMMDD.jsonl`. Rotate at 256 MB. Write an incident on entry and every five minutes while active, with seven-day retention. On boot compare the last heartbeat and record gaps in `freeze-*.json`. A clean SIGTERM marker excludes scheduled shutdowns. |
| `xr-crash-collector.py` and `.service`/`.timer` | Collect Apport metadata, kernel OOM, hung-task, and GPU lines, and journald health once a minute. |
| `journald-xr-harness.conf` | Persist journald with a 2 GB ceiling. |
| `logrotate-xr-harness` | Provide additional rotation for platform logs, crash events, samples, and incidents. |
| `install.sh` | Idempotent root installation and upgrade. |

## Installation

```bash
sudo bash xr-cerebellum/cerebellum/plugins/host_watchdog/host/install.sh
# 或由 xr-harness 元仓的 deploy/xr-harness-deploy.sh（1b 步）自动调用
```

## Inspect data

```bash
# 最近 5 分钟谁在吃内存/CPU（人读）
tail -n 300 /var/log/xr-harness/watchdog/watchdog-$(date +%Y%m%d).jsonl |
  python3 -c 'import sys,json
rows=[json.loads(l) for l in sys.stdin if l.strip()]
for r in rows[-5:]:
    print(r["iso"], "load1", r["load1"],
          "availMB", r["mem"]["MemAvailable_mb"],
          "swap%", r["mem"]["swap_used_pct"],
          "finalize", r["finalize"]["count"],
          "top", [(p["comm"], p["cpu_pct"], p["rss_kb"]) for p in r["top_cpu"][:3]])'

# 机器失联区间（整机假死最直接的证据）
ls -la /var/log/xr-harness/incident/

# 崩溃
cat /var/log/xr-harness/crash/*.meta.json | head -40
```

## Thresholds

| Signal | Threshold | Observed evidence |
|---|---|---|
| MemAvailable | < 1500 MB | 218 MB at 12:40 |
| Swap usage | > 85% | 100% with 28 KB free at 12:40 |
| PSI mem full | > 25% | 72.9% at 12:38 |
| load1 | > 4 × cores | 595 on 12 cores at 12:38 |
| Finalization workers | > 3 | 19 at 15:00 |
| Free disk | < 10% | Root filesystem was 86% used |

## Operational limits

- Read metrics from `/proc`, `/sys`, `statvfs`, and `dmesg`. Do not signal processes or mutate system state.
- A failed read drops that field while sampling continues.
- Run at nice 10 and idle I/O priority. `Restart=always` recovers from an OOM kill.
- Rotate by date and at 256 MB, retain seven days by default, and sweep hourly. Incident files keep a five-minute window and are rate-limited to one on entry and one every five minutes during an incident.
