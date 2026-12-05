# XR Brain

[English](README.md) | 中文

XR Brain 是 [XR Harness](../README.md) 的 System 2，通过视觉语言模型（VLM）理解用户目标、观察现场、规划机器人操作。任务执行时，它接收新的观测和执行反馈，复核原有计划，并决定下一步如何推进。

Brain 基于 DeepSeek Harness，将模型接入、会话、工具和对话界面，与 XR 的任务规划及机器人接入插件组合起来。任务推进过程中，Agent 可以持续利用用户目标、工具返回结果和新的现场观测进行判断。

## 架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/xr-brain-architecture.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/xr-brain-architecture-light.png">
  <img alt="XR Brain 架构" src="docs/assets/xr-brain-architecture.svg">
</picture>

Agent 循环为 VLM 组织上下文，执行模型请求的工具调用，再将结果带入下一步。机器人相关工具通过 MCP 连接 Cerebellum。任务受理后，执行反馈会送回发起任务的会话，让 Agent 在执行过程中继续观察和调整。

## 核心职责

- **任务规划。** XR 规划技能指导 Agent 将目标转化为可执行指令，保留对象指代、操作顺序，以及执行过程中必须满足的约束。
- **上下文与会话。** 对话历史、工具结果和现场观测共同参与后续推理；XR 接入层管理视觉上下文，并将反馈与对应任务关联。
- **机器人工具调用。** Agent 使用 Cerebellum 提供的工具观察现场、查询设备能力、提交任务和修订指令。写入操作遵循当前会话权限和平台控制规则。
- **执行复核。** 任务进度、完成报告、场景告警和定时观测可以唤醒原会话。Agent 据此决定继续执行、补充观察，或调整当前和待执行步骤；任务受理回执本身不代表实际操作已经完成。

<a id="run"></a>

## 安装与配置

Brain、Cerebellum 和 RAP Runtime 都在同一个 XR Harness 总仓里。单独运行 Brain 时，也使用总仓中的 `xr-brain/` 目录。

- 首次安装整个平台，请阅读 [XR Harness 部署指南](../DEPLOY.md#first-installation)。
- 单独运行 Brain，或配置模型提供商、配置档（profile）、Cerebellum 连接及本地 SenseVoice 语音输入，请阅读 [XR Brain 部署指南](DEPLOY.md)。

整套部署后，从 Cerebellum 打开 Brain。单独运行时，打开启动时打印的地址。启用工具或连接设备前，请阅读[运行时安全说明](SAFETY.zh.md)。

<a id="run-from-source"></a>

### 从源码运行

要使用 XR 配置档和插件，请按[独立安装](DEPLOY.md#standalone-installation)操作。插件开发教程使用的基础运行时，请在 `xr-brain/` 目录按[搭建教程](docs/development.zh.md#setup-tutorial)和[从源码构建并启动](apps/cli/reference/README.zh.md#source-execution)操作。

## 开发 XR Brain

开发 XR 扩展时，从 [XR 插件套件](contrib/xr-agent-plugin/README.zh.md) 开始。底层运行时见[架构指南](docs/architecture.zh.md)。贡献者和 Agent 请阅读 [AGENTS.md](AGENTS.md)。部署和排障请参阅 [SKILL.md](SKILL.md)。

## 上游与第三方许可

XR Brain 基于 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)。上游代码保留 [MIT 许可和 DeepSeek 版权声明](LICENSE)。依赖许可见[第三方声明](THIRD_PARTY_NOTICES.md)，XR 插件贡献见[来源说明](contrib/xr-agent-plugin/ORIGINS.md)。
