# Cerebellum 后端

[English](README.md) | 中文

当前运行与部署入口见根目录 [README](../README.zh.md)、[DEPLOY](../DEPLOY.md) 和 [SKILL](../SKILL.md)。此目录是平台应用代码，不是机器人厂商运行环境。

| 位置 | 职责 |
|---|---|
| `client/`、`platform/` | 单进程 HTTP/WebUI、MCP、任务、判定、观测、数据与录制回放 |
| `robot/` | 应用侧 RAP 传输/协议和 VLA transport |
| `robot_mcp/` | 独立 MCP 交付与兼容入口 |
| `plugins/` | 声明式扩展、注册表及可独立选择的功能；清单不等于真实设备实现 |
| `motion/`、`adapter/`、`bindings/`、`machine_profiles/` | 现有任务/轨迹、输入与兼容层；新增硬件实现放在总仓的 `rap-runtime/` 组件 |
| `scripts/` | 当前启动/停止、任务卡和平台 CLI |
| `tools/` | [配置校验、离线评测与验收工具](tools/README.zh.md) |
| `configs/` | 无凭据的启动模板；真实站点设置在私密数据根 |
| `deploy/`、Dockerfile/compose 文件 | 平台镜像和部署配置；根目录简短脚本转发到其真实实现，不是第二份业务代码 |
| 各模块 `tests/` | 测试、合成数据和兼容夹具；[fixture 说明](platform/tests/fixtures/README.zh.md) |

平台连接 XR Harness 总仓中 `rap-runtime/` 组件启动的 RAP v3 服务。主从选择、模型协商与任务由本平台负责。

协议契约在 [接口参考](../docs/reference/)。
