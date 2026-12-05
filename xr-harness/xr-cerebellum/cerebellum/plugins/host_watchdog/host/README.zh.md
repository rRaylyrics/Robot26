# XR Harness 宿主看门狗与事故取证（host_watchdog）

[English](README.md) | 中文

> 在一次宿主机假死事故后建立。
> 目的只有一个：**下次再卡死/闪退，事后能拿着数据说话，而不是只能重启。**

## 为什么不能只靠平台自己的监控

- 平台 `sysmon.py` / `host_psi.py` 跑在小脑容器里，PID 命名空间隔离后只看得到
  **9 个容器进程**（宿主是 458 个）——厂商控制环、浏览器、宿主持久化压力全看不见。
- 事故时容器最先被压死，日志跟着一起丢；`systemd-journald` 还在 12:38、13:12
  两次 SIGABRT，把内核日志也带走了。
- 浏览器闪退的证据（Chrome SIGTRAP、66MB core）在宿主的 `/var/crash`。

所以宿主侧必须有一套**容器外、独立常驻、只读、低优先级**的采样与取证。

## 平台侧观察面

本目录是**容器外**的采样与取证；同插件目录下的观察面（`plugins/host_watchdog/`，
即本目录的上一层）把 `state_dir`
下的样本 / 事故包 / 失联记录 / 崩溃摘要接进 `/system/monitor/now` 的
`plugins` 段。XR Harness 服务账号需能读取 `/var/log/xr-harness`。

## 组成

| 文件 | 作用 |
|---|---|
| `xr-harness-watchdog.py` + `.service` | 1Hz 整机采样，写 `/var/log/xr-harness/watchdog/watchdog-YYYYMMDD.jsonl`（单段 256MB 自动按时间戳切段）；阈值命中落 `incident/`（进场一份、持续中每 5 分钟补一份，与采样同享 7 天保留）；开机对账上次心跳写 `freeze-*.json`，计划内停机（SIGTERM 落 clean-stop 标记）不算失联 |
| `xr-crash-collector.py` + `.service`/`.timer` | 每分钟收集 apport 崩溃元数据、内核 OOM/hung/GPU 行、journald 健康 |
| `journald-xr-harness.conf` | journald 持久化 + 2G 上限，保证压力期内核日志不断档 |
| `logrotate-xr-harness` | 平台日志 / 崩溃事件 / 采样与事故目录的轮转兜底 |
| `install.sh` | 幂等安装/升级（root） |

## 安装

```bash
sudo bash xr-cerebellum/cerebellum/plugins/host_watchdog/host/install.sh
# 或由 xr-harness 元仓的 deploy/xr-harness-deploy.sh（1b 步）自动调用
```

## 怎么看数据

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

## 关键判据（阈值）

| 信号 | 阈值 | 现场依据 |
|---|---|---|
| MemAvailable | < 1500MB | 12:40 只剩 218MB |
| swap 使用 | > 85% | 12:40 swap 100%（剩 28KB） |
| PSI mem full | > 25% | 12:38 达 72.9% |
| load1 | > 4×核数 | 12:38 load1 595（12 核） |
| 收尾 worker 数 | > 3 | 15:00 达 19 |
| 磁盘剩余 | < 10% | 当时根分区 86% 已用 |

## 纪律

- **只读**：只读 `/proc`、`/sys`、`statvfs`、`dmesg`，绝不写系统状态、绝不发信号。
- **不参与控制流**：任何读取失败只丢一个字段，绝不中断采样、绝不上抛。
- **低优先级**：nice 10 + idle IO；被 OOM 杀掉也能自愈（`Restart=always`）。
- **有界**：按天 + 按容量分段轮转（单段上限 256MB）、默认保留 7 天，循环内每小时 sweep 一次；事故包只留最近 5 分钟窗口且落盘限速（进场一份、持续每 5 分钟一份，阈值边界抖动也刷不爆磁盘）。
