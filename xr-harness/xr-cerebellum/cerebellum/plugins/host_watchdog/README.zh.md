# 插件：host_watchdog —— 宿主看门狗观察面

[English](README.md) | 中文

> 真正的采样与取证在 **`plugins/host_watchdog/host/`**（本插件目录下的 `host/`，
> systemd 常驻，**容器外**）。
> 本插件是它的**只读观察面**，把宿主证据接进平台 `/system/monitor/now` 的
> `plugins` 段。与 `plugins/system_monitor` 消费厂商话题是同一种角色。

## 为什么拆成两半

宿主看门狗的价值恰恰在于**它在容器外**：

- 2026-09-15 事故时小脑容器最先被压死，容器内日志跟着一起丢；
- 容器内 PID 命名空间只看得到 9 个进程，宿主有 458 个——厂商控制环、浏览器、
  宿主压力全在盲区；
- 浏览器闪退证据（Chrome SIGTRAP + core）在宿主 `/var/crash`。

把看门狗搬进容器 = 自废武功。所以：

| 一半 | 位置 | 职责 |
|---|---|---|
| `plugins/host_watchdog/host/` | 宿主，systemd | 1Hz 采样、阈值事故包、失联记录、崩溃收集 |
| `plugins/host_watchdog/`（本插件） | 小脑容器，平台进程 | 只读 `state_dir`，暴露健康与最近事故 |

本插件 **不 start / 不 stop** 宿主看门狗（`start()` 是显式 no-op），也
绝不写 `/var/log/xr-harness`。

## 它给出什么

| 快照字段 | 含义 |
|---|---|
| `status / age_s` | 宿主采样是否还在（≤6s = running，超期 = stale，目录不可见 = unavailable） |
| `sample` | 最新一拍瘦身样本：load / MemAvailable / swap / PSI / 磁盘 / 降频 / procs / finalize / top5 |
| `last_incident` | 最近事故包摘要（命中项、窗口秒数、dmesg 尾、D 状态 pid） |
| `freezes` | 最近若干次「整机失联区间」（`gap_s` + 最后心跳） |
| `crash` | apport 崩溃条数/摘要 + crash-events 尾 + journald 状态 |

完整证据仍在宿主 `/var/log/xr-harness/`：平台只做导航，不做搬运。

## 数据来源（只读）

```
/var/log/xr-harness/watchdog/watchdog-YYYYMMDD.jsonl
/var/log/xr-harness/incident/incident-YYYYMMDDTHHMMSS.json
/var/log/xr-harness/incident/freeze-YYYYMMDDTHHMMSS.json
/var/log/xr-harness/crash/*.meta.json
/var/log/xr-harness/crash/crash-events.jsonl
/var/log/xr-harness/crash/journald-state.json
```

## 安装

1. **宿主**：`sudo bash xr-cerebellum/cerebellum/plugins/host_watchdog/host/install.sh`
   。
   产出目录 `/var/log/xr-harness/{watchdog,incident,crash}/`。
2. **权限**：XR Harness 服务账号需能读取 `/var/log/xr-harness`。日志不可用时插件报告
   `status=unavailable`，控制面继续运行。

## 自测

```bash
cd xr-cerebellum/cerebellum && python -m pytest plugins/host_watchdog/tests -q
```
