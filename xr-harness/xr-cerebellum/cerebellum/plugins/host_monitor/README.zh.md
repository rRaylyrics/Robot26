# 插件：host_monitor —— XR Harness 自带系统监视

[English](README.md) | 中文

**这是我们自己的监视器，包成插件；厂商方案是可选对照，不是依赖。**

## 为什么以我们自己为主

本地插件提供资源压力、内存、负载和录制指标。需要比较厂商节点提供的字段时，可启用可选插件。

## 覆盖对照

| 指标 | 本插件 | 厂商 system_monitor（真机实测） |
|---|---|---|
| CPU 使用率 / load average | ✅ `cpu_busy / load1,5,15` | cpu_load_percent（无 load） |
| CPU 温度 / 频率 | ✅ `thermal_throttle / cpu_freq_mhz` | core_temp_celsius / cpu_freq_mhz（后者空） |
| 内存已用 / 可用 / swap / commit | ✅ 四项齐全 | 只有 `memory_usage_mb` |
| PSI（cpu/io/mem 的 some/full） | ✅ `psi.*_full10` | ❌ |
| 磁盘 IO 速率 + 繁忙占比 | ✅ `disk_io[]` | disk_io[]（真机为空） |
| 磁盘容量 / 剩余 | ✅ `disk_free_pct` + 落盘容量 | StorageCapacity（未发帧） |
| 网络速率 / 丢包 / 错误 | ✅ `network_io[]` | network_io[]（真机为空） |
| TCP / UDP 连接数 | ✅ | 0（真机） |
| NVMe 控制器温度 | ✅ `nvme[]`（sysfs） | NvmeDiskHealthMonitor（写日志，非话题） |
| Top 进程 CPU/内存 | ✅ `top`（自采 /proc） | ProcessLoad（typesupport 缺失） |
| 收尾编码风暴（finalize） | ✅ `finalize{count,rss_mb,orphans}` | ❌ |
| 平台链路读数（obs / RPC） | ✅ `obs / platform_rpc_top` | ❌ |
| 事件时间轴 / 落盘回看 | ✅ 6h 内存 + 按天 jsonl（3 天） | ❌ |
| 阈值可配（per-model） | ✅ `plugin.yaml runtime.thresholds` | ✅ `config/{default,cx002,desktop}` |

## 从厂商方案借鉴了什么

只借「思路」，实现全部自己写（零依赖）：

1. **磁盘 IO 的设备繁忙占比**：`/proc/diskstats` 的 `ms_doing_io` 差分，
   对齐厂商 `DiskIoInfo.io_util_percent`。
2. **网络丢包/错误增量**：`/proc/net/dev` 差分，对齐 `NetworkIoInfo`。
3. **TCP/UDP 连接数**：`/proc/net/{tcp,tcp6,udp,udp6}` 行数。
4. **CPU 各核频率**：`sysfs cpufreq`，回退 `/proc/cpuinfo`。
5. **热降频计数**：`sysfs thermal_throttle`，并入事件沿。
6. **NVMe 温度**：`/sys/class/nvme`（不用 `nvme` CLI，保持零依赖）。
7. **per-model 阈值配置**：借鉴其 `config/<机型>/` 分层，落到
   `plugin.yaml runtime.thresholds`。

**刻意不借**：把采集做成 ROS2 节点（那会引入厂商运行时依赖，与「只部署
XR Harness」冲突）；把阈值/落盘放在容器外（我们的看门狗已覆盖宿主层）。

## 安装 / 启用

1. XR Harness 从 checkout 的 `plugins/host_monitor/` 发现该插件。
2. `enabled: true` 随平台启动；平台先注入 `probe`（平台侧观测/RPC 读数）
   再装载，启动顺序见 `platform/server.py` 的 `main()`。
3. `/system/monitor/*` 端点直接复用本插件的监视器实例（同一份采样，不重复起）。
4. 阈值改 `plugin.yaml` 的 `runtime.thresholds` 即可，不用改代码。

## 自测

```bash
cd xr-cerebellum/cerebellum && python -m pytest plugins/host_monitor/tests -q
```
