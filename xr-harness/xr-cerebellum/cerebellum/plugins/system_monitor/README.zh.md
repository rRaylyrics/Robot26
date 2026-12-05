# 插件：system_monitor（可选对照）

[English](README.md) | 中文

> **默认 `enabled: false`。** XR Harness 的系统监视以 `plugins/host_monitor`
> （我们自己的，零厂商依赖、覆盖更全）为主。本插件保留为**对账通道**：厂商节点
> 在时打开它，可与 host_monitor 的字段逐项比对；比对通过就关掉，避免双份采样。
> 字段同名同义，见 `DEPENDENCIES.md`。

**消费厂商现成的系统监控节点（只读）。**

## 定位

厂商 `system_monitor` ROS 2 节点发布整机指标：

- `/system_monitor/system_report`（`protocol/msg/SystemReport`）
- `/system_monitor/process_load`（`protocol/msg/ProcessLoad`）
- `/system_monitor/storage_capacity`（`protocol/msg/StorageCapacity`）

本插件是它的**只读消费者**：订阅 → 规范化 → 平台通道 `telemetry.host` /
`telemetry.host.process` / `telemetry.host.storage`。采集仍然是厂商节点的，单一写者不变。

> 为什么不把厂商 C++ 源码编成插件？见 `DEPENDENCIES.md`「为什么不在本仓构建」。

## 覆盖对照（决定「哪些不用自己写」）

| 指标 | 厂商 system_monitor（本 pin） | 我们原 `platform/sysmon.py` | 处置 |
|---|---|---|---|
| CPU 使用率 | `cpu_load_percent` | `cpu_busy`（自采 /proc/stat） | **用厂商** |
| CPU 温度 / 频率 | `core_temp_celsius` / `cpu_freq_mhz[]` | 无 | **用厂商**（新增数据） |
| GPU | `gpu_load_percent`（当前恒 0） | 无 | **用厂商**（占位） |
| 内存已用 | `memory_usage_mb` | `mem_used_pct` | **用厂商**（总量本地换算） |
| 磁盘 IO 利用率 | `disk_io[].io_util_percent` | 无 | **用厂商**（新增） |
| 网络速率 / 丢包 | `network_io[]` | 无 | **用厂商**（新增） |
| TCP/UDP 连接数 | `tcp/udp_connection_count` | 无 | **用厂商**（新增） |
| 磁盘容量 | `StorageCapacity`（按挂载点） | `disk_free_pct` | **用厂商** |
| Top 进程 | `ProcessLoad` | `top`（自采 /proc） | **用厂商**（typesupport 缺失时降级自采） |
| NVMe SMART | `nvme_disk_health_monitor`（写日志） | 无 | **用厂商**（新增） |
| swap / available | 无 | `swap_used_pct` / `mem_available_mb` | **保留自采** |
| PSI（cpu/io/mem） | 无 | `psi.*_full10` | **保留自采**（事故主证据） |
| load average | 无 | `load1/5/15` | **保留自采** |
| finalize worker 风暴 | 无 | `finalize{count,rss_mb,orphans}` | **保留自采**（事故主证据） |
| 平台链路读数 | 无 | `obs` / `motion` / `platform_rpc_top` | 保留（平台自身） |
| 事件时间轴 / 面板 | 无 | sysmon events + `/system/monitor/*` | 保留（平台自身） |
| 宿主级 1 Hz 守护 / 崩溃收集 | 无（容器内节点，随容器死） | `plugins/host_watchdog/host/` | **保留**（厂商没有） |
| 结构化日志 / heartbeat | log_manager（dev 分支，仅删旧日志） | `logging_setup.py` | **保留** |

一句话：**厂商负责「硬件指标」，我们只留「事故取证 + 宿主守护 + 面板」。**


## 安装 / 启用

1. XR Harness 从 checkout 的 `plugins/system_monitor/` 发现该插件。采集厂商指标时需在核心服务环境准备厂商依赖。
2. `plugins/system_monitor/plugin.yaml` 里 `enabled: true` 即随平台启动；
   置 `false` 可只装不启。
3. 平台启动时在后台线程订阅；rclpy / `protocol.msg` / 话题缺失时降级为
   `unavailable|degraded|stale`，**不影响控制面**。
4. 状态可从 `GET /system/monitor/now` 响应的 `vendor_plugins.system_monitor` 读到。

## 自测

```bash
cd xr-cerebellum/cerebellum && python -m pytest plugins/tests -q
```
