# 依赖说明：host_monitor 插件

## 设计不变量：零厂商依赖

| 维度 | 本插件 | 说明 |
|---|---|---|
| 第三方 Python 包 | **无** | 只用标准库（`json/os/threading/time/glob`） |
| ROS2 / rclpy | **无** | 不订阅任何 topic |
| 厂商容器 | **无** | 不依赖 `desktop-*`，不读 `/opt/xr/bot` |
| 厂商私有包 | **无** | 不需要 `framework / protocol / xr_common` |

→ **只部署一个 XR Harness 就能跑**，这是与 `plugins/system_monitor` 的根本区别。

## 读取的系统接口（全部只读）

| 路径 | 用途 | 缺失时 |
|---|---|---|
| `/proc/stat` | CPU 时间差分 | `cpu_busy=null` |
| `/proc/loadavg` | load1/5/15 | 0 |
| `/proc/meminfo` | 已用/可用/swap/commit | null |
| `/proc/pressure/{cpu,io,memory}` | PSI some/full | `psi={}` |
| `/proc/[pid]/stat,cmdline` | 进程表 / Top-N | `top=[]` |
| `/proc/diskstats` | 磁盘读写/繁忙 | `disk_io=[]` |
| `/proc/net/dev` | 网卡速率/丢包 | `network_io=[]` |
| `/proc/net/{tcp,tcp6,udp,udp6}` | 连接数 | 0 |
| `/proc/cpuinfo` | 频率兜底 | `cpu_freq_mhz=[]` |
| `/sys/devices/system/cpu/*/cpufreq` | 频率 | 回退 cpuinfo |
| `/sys/devices/system/cpu/*/thermal_throttle` | 降频计数 | `thermal_throttle=null` |
| `/sys/class/nvme/nvme*` | NVMe 型号/温度 | `nvme=[]` |
| `/sys/block` | 落盘容量 | `disk_free_pct=null` |

## 平台侧注入（不是依赖）

平台通过装载器 `plugins.set_context("host_monitor", probe=...)` 注入一个
**平台状态探针**（`server._sysmon_probe`：`run_busy / task_id /
takeover_phase / teleop_active / obs / platform_rpc`）。注入缺失时监视器照常
工作，只是少了平台活动面字段——所以它不是依赖，是可选增强。

## 环境变量（沿用原 sysmon 约定，便于回滚）

| 变量 | 默认 | 含义 |
|---|---|---|
| `CEREBELLUM_SYSMON_HZ` | 1.0 | 采样频率 |
| `CEREBELLUM_SYSMON_WINDOW_S` | 21600 | 内存环形窗（6h） |
| `CEREBELLUM_SYSMON_TOP_N` | 5 | Top 进程数 |
| `CEREBELLUM_SYSMON_DIR` | /data/cerebellum/sysmon | jsonl 落盘目录 |

## 落盘

`<CEREBELLUM_SYSMON_DIR>/<YYYY-MM-DD>.jsonl`，保留 3 天，按天轮转 + 超期清理；
跨平台重启可回看历史时刻的 top 进程/瓶颈判定。

## 与 plugins/system_monitor 的关系

两者**字段同名同义**（`cpu_load_pct / mem_used_mb / disk_io[] / network_io[]`…），
厂商节点在时把 `plugins/system_monitor.enabled` 置 `true` 即可并行采集做对账；
对账通过后关掉，避免双份采样。
