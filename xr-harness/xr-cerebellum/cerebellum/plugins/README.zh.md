# cerebellum 插件包（plugins/）

[English](README.md) | 中文

这里放**可独立安装 / 启停 / 替换**的能力，每个插件一个目录：

```
plugins/
  <name>/
    plugin.yaml      # 清单：discovery 只读它，不 import 代码
    plugin.py        # 入口：create(manifest) -> 实例（start / stop / snapshot / health）
    README.md        # 这个插件干什么、覆盖什么、**不覆盖什么**
    DEPENDENCIES.md  # 依赖说明（外部服务 / 镜像 / 话题 / 系统包 / 不变量）
    vendor/          # 可选：厂商源码快照（只读参考，不参与构建）
    tests/           # 可选
```

## 清单字段（plugin.yaml）

| 字段 | 必填 | 含义 |
|---|---|---|
| `name` | 是 | 插件名（须等于目录名），也是 `snapshots()` 的 key |
| `version` | 否 | 插件版本 |
| `kind` | 否 | 类别，如 `telemetry-source` / `sink` / `bridge` |
| `enabled` | 是 | 是否随平台启动（`false` = 只装不启） |
| `entry` | 否 | `模块:工厂函数`，默认 `plugin:create` |
| `description` | 否 | 一句话定位 |
| `channels` | 否 | 对外提供/消费的规范通道（对齐 `system0_registry.yaml`） |
| `vendor` | 否 | 上游仓库 / machine_pin / 容器 / 话题 |
| `requires` | 否 | 运行前提（python 模块、ROS、外部服务） |
| `runtime` | 否 | 运行参数（如 `stale_after_s`） |

## 装载器 API（`plugins` 包）

```python
import plugins

plugins.discover()               # [PluginManifest] —— 只读清单，不 import 代码
plugins.load(manifest)           # import 入口 + create() -> 实例
plugins.start_enabled()          # 启动 enabled=true（每条 daemon 线程，非阻塞）
plugins.snapshots()              # {name: snapshot} —— 供 HTTP 暴露
plugins.stop_all()
```

## 纪律

1. **插件失败绝不外溢**：`load/start/snapshot` 的异常由装载器兜成 `status=error`，
   只写日志；控制面（`/run`、`/stop`…）不受任何影响。
2. **启动不阻塞**：`start_enabled()` 默认后台线程，平台启动路径不等插件。
3. **单一写者不变**：插件要么是**只读消费者**，要么通过 `platform/bindings/` 写。
   插件里不得出现厂商 topic 字面量以外的自行采集/发布逻辑（评测棘轮已随 2026-10-08 门禁拆除，此后靠 review，台账见 docs/BINDINGS_MIGRATION.md）。
4. **清单驱动**：要停用一个插件，把 `enabled: false` 即可，不改代码。

## 统一扩展 profile

`plugins/extensions.py` 在现有装载器与影子命名空间之上提供唯一选择入口
`CEREBELLUM_EXTENSION_PROFILE`（JSON）。未设置时保持旧行为；设置后
`telemetry` / `shadow-watcher` / `panel` / `watcher` / `monitor` 都从同一个
boot registry 解析。watcher/monitor 的生产包在
[`launch_providers/`](launch_providers/README.zh.md)（只数据清单，默认不启用，
由 profile 选择）；其余 kind 仅保留词汇。类型/格式/HTTP 契约见
[EXTENSIONS.md](EXTENSIONS.md)。

## 已装插件

| 插件 | 启用 | 定位 | 上游 |
|---|---|---|---|
| `host_monitor` | ✅ | XR Harness 自带系统监视（1Hz 整机 + 事故取证 + 借厂商思路的自采探针） | 本项目 |
| `host_watchdog` | ✅ | 宿主看门狗（容器外 systemd）的只读观察面：样本/事故包/失联/崩溃 | 本项目 `plugins/host_watchdog/host/` |
| `system_monitor` | ⛔ | 可选对账：消费厂商 system_monitor ROS2 节点 | `xr/system/system_monitor` |
| `shadow_watchers/` | ⛔ | 独立命名空间的影子判定样板；由统一 `CEREBELLUM_EXTENSION_PROFILE` 或旧的 `CEREBELLUM_SHADOW_WATCHER_PROFILE` 显式启用，不参与遥测装载器扫描 | 本项目 |
| `launch_providers/` | ⛔ | watcher/monitor 的只数据委派声明（示例默认不启用）；由统一 profile 选择，argv 仍由平台内置 catalog 渲染 | 本项目 |

`shadow_watchers/` 不是遥测装载器的插件：它没有顶层 `plugin.yaml`，不进入
`plugins.discover()`；统一 registry 只读读取其 manifest 做 id 校验。见
`shadow_watchers/README.md`。
