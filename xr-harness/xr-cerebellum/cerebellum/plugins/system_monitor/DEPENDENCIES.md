# 依赖说明：system_monitor 插件

## 运行时依赖（平台侧 = 本插件）

| 依赖 | 形态 | 缺失时行为 |
|---|---|---|
| `rclpy`（ROS2 Jazzy） | 在启用插件的核心服务环境中提供 ROS2 | `status=unavailable`，只写日志 |
| `protocol.msg`（厂商 ROS2 typesupport） | 在同一环境中提供厂商 SDK 的 Python typesupport | `status=unavailable` |
| CycloneDDS 配置 | 配置 `CYCLONEDDS_URI` 指向可读的设备 DDS 配置 | DDS 发现失败 -> `starting` / `stale` |
| `PyYAML` | 平台 Python 环境（`PyYAML>=6,<7`） | 清单读不出 -> discovery 跳过该插件 |

> 注意：当前 desktop runtime 的 **python** typesupport 未必导出 `ProcessLoad`
> （C++ 侧有、话题在跑）。插件对此的处置是少订阅一条并标记 `degraded`，
> 不视为失败；Top 进程此时退回平台自采。

## 厂商侧依赖（真机已有，本插件不自带）

| 依赖 | 说明 |
|---|---|
| 厂商运行时 | 厂商 desktop 容器组的一员，常驻 |
| 厂商节点 binary | `/opt/xr/bot/system_monitor/lib/system_monitor/system_monitor`（colcon 构建产物） |
| `framework` / `protocol` / `xr_common` | 厂商 ament 私有包，**不在本仓** |
| 3rd party | protobuf / cpr / nlohmann_json / OpenSSL / CURL；legacy 构建走 `/opt/xr/3rd_party/cmake/env_setting.cmake` |
| 发布参数 | `config/system_monitor_config.conf`（磁盘/网卡白名单 + 阈值），源码快照见 `vendor/` |

## 为什么不在本仓构建厂商 C++

1. 该包 `package.xml` 依赖 `framework` / `protocol`（厂商私有 ament 包），
   本仓既没有也不应复制；
2. 已部署的厂商节点运行时，再启动同类节点会变成
   **第二个 `SystemReport` 发布者**，直接违反「同类数据单一写者」不变量；
3. 我们的镜像 部署者提供的 Desktop SDK 镜像 与厂商构建镜像
   `vendor runtime images` 的 3rd_party 布局不同，
   强行编会把厂商构建链拖进平台镜像。

所以 `vendor/system_monitor/` 里的源码是**只读参考 + 对照契约**，
**不参与任何构建**（不要对它执行 colcon）。

## 站点配置

在站点配置中指定日志目录、设备标识、磁盘和网卡。使用供应商运行时自带的配置加载方式。

## 不变量

- 本插件**只读**厂商话题，**从不发布**任何 ROS2 消息；
- 厂商 topic 字面量只允许出现在本插件（`plugin.py` / `plugin.yaml`）与
  `platform/bindings/`，其余代码一律面对 `telemetry.*` 规范通道。
