# XR Cerebellum

[English](README.md) | 中文

XR Cerebellum 是 [XR Harness](../README.zh.md) 的 System 1，负责将任务指令组织为可管理的执行过程，协调动作模型与设备操作，并向 XR Brain 返回执行依据。它也提供网页工作区，用于配置连接、观察任务和查看执行结果。

Cerebellum 通过 RAP 访问机器人和仿真环境的能力。模型适配器准备推理输入、解析动作模型输出，再依据所选 RAP 实例声明的能力执行操作。厂商 SDK 与硬件实现保留在 RAP Runtime 中。

## 架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/xr-cerebellum-architecture.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/xr-cerebellum-architecture-light.png">
  <img alt="XR Cerebellum 架构" src="docs/assets/xr-cerebellum-architecture.svg">
</picture>

XR Brain 通过 MCP 提交任务、读取反馈；操作工作区通过 HTTP API 访问平台，两者使用同一份运行状态。任务执行时，Cerebellum 协调动作执行、现场观测、步骤判定和场景报告，将结果提供给界面和发起任务的 Brain 会话。

## 核心职责

- **任务运行管理。** 管理指令队列、执行状态、计划修订、暂停与停止，以及人工接管。修改计划时，检查当前任务和控制状态是否允许操作。
- **动作执行。** 将指令、图像和机器人状态交给 WALL-OSS-1.0 等兼容动作模型服务，把模型输出转换为设备支持的 RAP 操作，也提供原生设备工具调用。
- **Watcher 与 Monitor。** Watcher 判断当前步骤是否完成、是否出现执行问题；Monitor 汇总一段时间内的场景变化，发送报告或告警。这些结果用于推进步骤和调整后续计划。
- **可观察的工作区。** 用可配置卡片组织 Agent 对话、相机画面、任务状态、判定和日志。保存运行记录，并在启用录像后保留媒体，供复核和回放。

## 随 XR Harness 运行

使用 XR Harness 安装器构建 Web 应用、配置服务并连接 RAP Runtime 实例。平台默认监听 5006 端口。

平台配置见[部署指南](DEPLOY.md)。参与开发请先阅读 [AGENTS.md](AGENTS.md)。

## 接口

- [平台 MCP](docs/reference/PLATFORM_MCP.md)
- [Run API](docs/reference/RUN_API.md)
- [Agent Run API](docs/reference/AGENT_RUN_API.md)
- [RAP 集成](docs/reference/RAP.md)
- [Watcher 契约](docs/reference/WATCHER_CONTRACT.md)
