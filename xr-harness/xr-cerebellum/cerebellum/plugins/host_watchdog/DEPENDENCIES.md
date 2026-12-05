# 依赖说明：host_watchdog 插件

## 不变量

| 维度 | 本插件 | 说明 |
|---|---|---|
| 第三方 Python 包 | **无** | 只用 `json/glob/os/time` |
| ROS2 / 厂商 | **无** | 不碰厂商任何接口 |
| 写入 | **无** | 只读；宿主看门狗才是写者（单一写者） |
| 进程 / 线程 | **无** | `start()/stop()` 是 no-op，不开线程 |

## 平台读取依赖

| 路径 | 由谁产出 |
|---|---|
| `/var/log/xr-harness/watchdog/*.jsonl` | xr-harness-watchdog.service |
| `/var/log/xr-harness/incident/*.json` | xr-harness-watchdog.service（阈值命中 / 开机对账） |
| `/var/log/xr-harness/crash/*` | xr-crash-collector.timer |

XR Harness 服务账号需能读取这些日志。日志不可用时，插件报告 `status=unavailable`，
平台其余功能继续运行。

## 宿主侧依赖（在本插件目录 `host/`，但不由本插件安装）

| 依赖 | 说明 |
|---|---|
| `plugins/host_watchdog/host/install.sh` | 幂等安装三个 systemd 单元 + journald drop-in + logrotate（root） |
| `xr-harness-watchdog.service` | 1Hz 常驻采样（nice 10 + idle IO，`Restart=always`） |
| `xr-crash-collector.service/.timer` | 每分钟收集 apport / OOM / hung / GPU hang / journald 状态 |
| `python3` | 宿主系统 Python（只用标准库） |

## 两半解耦说明

宿主侧（`host/`，systemd 常驻容器外）与观察面（本插件，平台进程）同在
`xr-cerebellum` 仓，但通过**约定的只读目录**解耦：平台不 import 宿主
代码，宿主也不依赖平台；任何一边单独升级都不会让另一边起不来。
（2026-10-08 前 host/ 在 xr-harness 元仓 `deploy/host_watchdog/`，已收编回本仓。）
