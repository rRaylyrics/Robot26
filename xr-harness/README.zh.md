<p align="center">
  <a href="docs/assets/readme-cover.svg"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-cover.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme-cover-light.png">
    <img src="docs/assets/readme-cover.svg" alt="X Square Robot · XR Harness · A harness for robot agents." width="100%">
  </picture></a>
</p>

<p align="center">
  <a href="README.md">English</a> | <strong>中文</strong>
</p>

**XR Harness 是面向机器人的开源 Agent Harness。** 它为 Agent 提供模型接入、任务上下文、机器人工具和执行反馈，将任务推理、规划与动作执行连接起来。Agent 可以围绕用户目标、结合现场观测规划任务，通过 VLA 或原生设备能力执行操作，再根据实际结果调整后续步骤。

**开发者预览版。** XR Harness 现已提供开源开发者预览版。我们将持续更新，改进其功能、性能和可靠性。欢迎开发者和研究人员试用 XR Harness、分享反馈，并参与项目开发。

## Robot26 参赛配置

在 xr-harness-windows 分支，Windows 原生操作台启动同一台笔记本上的 XR Brain 和 Cerebellum 进程。System 2 在笔记本上分解衣物任务、跟踪证据并验收，通过 Windows OpenSSH 和机器人侧 Docker 将每步指令交给官方 EX001 Client。Client 发起 Wall-X 推理并执行动作。[桌面操作台说明](DESKTOP.zh.md) · [小组部署指南](../docs/架构设计/EX001-XR-Harness小组Agent.md)

勾选 RTC 后，官方 Client 以 `--infer-type async` 和 `algorithm=training_time_rtc` 启动。Windows 界面显示本次启动参数。官方 Client 可能因高延迟回退同步，当前桥接未回传实际生效模式或回退事件。同步与 RTC 共用基于停止确认、最新图像和机械臂状态的验收流程。模拟测试覆盖 RTC 参数传递与回执，真机端到端 RTC 仍待验证。

## 上游 XR Harness

推荐用你常用的 Agent 来熟悉这个项目。让它先读 [AGENTS.md](AGENTS.md)，再告诉它你想做什么——理解架构、配置环境，或是接入机器人、扩展功能。

**接入机器人或仿真的 Agent 提示词**

```plaintext
请将我当前的机器人或仿真环境接入 XR Harness，完成 RAP 部署、平台注册和连接验证，让我可以直接从平台使用该设备。

源码与接入文档：https://github.com/X-Square-Robot/xr-harness

请直接执行已具备条件的步骤，只在缺少关键信息时向我提问。

1. 阅读仓库 AGENTS.md、SKILL.md 和 rap-runtime/docs/onboarding/，检查当前设备、SDK、运行环境、已有服务和网络。优先复用已运行的 RAP 或已有适配器。
2. 如需部署，按对应适配器文档安装依赖并启动 RAP，设置稳定的 runtime_id、独立数据目录和平台可达的服务地址，保留已有服务、配置和标定。
3. 使用 Describe 和 Read 验证设备身份、能力、实际状态与采样新鲜度；有相机时验证图像及平台播放。
4. 通过平台当前版本支持的 API 自动注册 RAP，核对发现结果，并将本次设备设为执行端。有主端输入设备时，根据实际能力完成配置。
5. 保留平台已有模型配置，检查所选模型与设备的动作接口是否兼容。缺少模型、密钥、标定或执行能力时，明确说明阻碍。
6. 打开平台，确认设备可选、状态可读、相机可用、Agent 连接正常。真机动作仅在我明确授权的范围内执行。

最后简要给出平台入口、设备名称与 RAP 地址、已通过的检查、剩余阻碍，以及本次服务的启动和停止方法。
```

## News

- [2026-11-23] XR Harness 已支持 [RoboDojo 仿真环境](rap-runtime/rap/adapters/robodojo/README.zh.md)，并可通过 [MaaS 公共 API 接入 WALL X](xr-cerebellum/docs/reference/VLA_BACKENDS.md)。

<a id="demo"></a>

## XR Harness 任务演示

### 理解现场，把模糊意图变成具体任务

[![XR Harness 找出并执行纸上的信息](docs/assets/message-walkthrough.jpg)](docs/assets/message-walkthrough.mp4)

机器人移开桌上的遮挡，找到纸上的图示，并按提示将苹果放入篮子。XR Harness 从新发现的视觉信息中推断操作对象与目的地，补全模糊指令中未说明的细节，**将现场线索转化为可执行计划**。

### 跨越多个步骤，持续完成同一个目标

[![XR Harness 收拾桌子演示](docs/assets/cleanup-walkthrough.jpg)](docs/assets/cleanup-walkthrough.mp4)

机器人通过水果归篮、杂物整理和餐盘堆叠，完成桌面清理。XR Harness **将一句笼统的要求转化为完整任务**：结合现场推理具体操作、规划先后顺序，再根据执行反馈决定下一步，全程保留用户的目标与约束。

### 根据执行反馈调整计划

[![XR Harness 调整绕过杯塔的搬运路线](docs/assets/tower-walkthrough.jpg)](docs/assets/tower-walkthrough.mp4)

机器人将红色记号笔放到盘子上，全程避开杯塔。XR Harness **根据执行反馈**发现远侧交接不可行，改为从近侧绕行，在**调整操作路线**的同时保留放置目标和不扰动杯塔的约束。

<a id="features"></a>

## 用 XR Harness 可以做什么

- **结合现场执行任务** — 理解现场、识别相关对象，并结合机器人的能力进行推理，将自然语言目标转化为实际动作。
- **闭环机器人工作流** — 让 Agent 观察执行结果、从失败中恢复，并随环境变化调整操作。
- **定制机器人应用** — 接入自己的模型、工具和机器人平台，为不同任务和环境构建 Agent。

<a id="quick-start"></a>

## 快速开始

**1. 准备核心服务。** 需要 Python **3.12+**、Node.js **24.9+**、pnpm 和[原生编译工具](xr-brain/docs/development.md)。要让 Agent 使用相机观测，请配置支持图像输入的模型 API。RAP 地址可以留空，从空设备列表启动，之后再按 [RAP 接入指南](rap-runtime/docs/onboarding/README.zh.md)连接机器人或仿真环境。使用 [RoboDojo 仿真](rap-runtime/rap/adapters/robodojo/deploy/README.zh.md)验证连接时，保持 `rap.select` 关闭。

**2. 配置并启动。** 在仓库根目录运行：

```sh
./xr-harness verify
./xr-harness configure --config var/site.json
./xr-harness install --config var/site.json
./xr-harness doctor --config var/site.json
```

**3. 打开工作区。** 使用默认配置时，访问 **[http://127.0.0.1:5006](http://127.0.0.1:5006)**。Cerebellum 通过 `/xxrh/` 嵌入 Brain；Brain 的默认服务端口为 5008。

执行 VLA 任务还需要兼容的动作模型服务与完成判定配置。模型设置、设备要求及真机任务前的验证见[部署指南](DEPLOY.md)。

<details>
<summary>已安装核心服务的启动与停止</summary>

```sh
./xr-harness start
./xr-harness stop
```

站点设置、凭据和运行数据应保存在 `var/` 等被 Git 忽略的位置。

</details>

<a id="how-it-works"></a>

## 工作原理

XR Harness 将大模型的推理与规划、VLA 的动作生成和机器人的控制连接起来，形成完成多步任务所需的闭环。一个完整的机器人 Agent 由三个 System 协同构成：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture.gif">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.gif">
  <img alt="XR Harness 架构：一个 Agent 跨越 System 2、System 1 和 System 0" src="docs/assets/architecture.svg">
</picture>

| 组件 | 职责 | 安装与配置 |
| --- | --- | --- |
| **System 2**<br>**[XR&nbsp;Brain](xr-brain/README.zh.md)** | 结合现场画面理解用户目标，规划任务步骤及各步约束，并根据执行反馈调整计划。 | [Brain 部署](xr-brain/DEPLOY.md) |
| **System 1**<br>**[XR&nbsp;Cerebellum](xr-cerebellum/README.zh.md)** | 调用 WALL-OSS-1.0 等动作模型和原生工具，组织每一步的执行。**Watcher** 检查当前步骤是否完成，**Monitor** 报告场景变化和异常。 | [Cerebellum 部署](xr-cerebellum/DEPLOY.md) |
| **System 0**<br>**[RAP&nbsp;Runtime](rap-runtime/README.zh.md)** | 通过 RAP（Robot Agent Protocol）连接机器人控制器与传感器，提供设备能力发现、操作执行，以及观测和设备状态的读取。 | [RAP 接入指南](rap-runtime/docs/onboarding/README.zh.md) |

执行反馈会回到 System 2，使它能够随现场变化调整当前和后续指令，并在连续操作中保留原始目标与约束。

<a id="extend"></a>

## 基于 XR Harness 扩展

Agent 运行时、应用平台和设备运行时的源码都在本仓库中，可从需要的扩展入口开始：

| 我想要…… | 从这里开始 |
| --- | --- |
| 定制 Agent 的规划方式与指令写法 | [任务规划技能](xr-brain/contrib/xr-agent-plugin/packages/xr-preset/skills/xr-task-instructions/SKILL.md) |
| 添加 Agent 工具或调整 Agent 组成 | [XR 插件套件](xr-brain/contrib/xr-agent-plugin/README.md) |
| 接入动作模型服务 | [动作模型接入](xr-cerebellum/docs/reference/VLA_BACKENDS.md) |
| 添加机器人或仿真环境 | [设备适配器](rap-runtime/docs/onboarding/add-machine.md) |
| 集成其他应用 | [平台 MCP](xr-cerebellum/docs/reference/PLATFORM_MCP.md) · [Run API](xr-cerebellum/docs/reference/RUN_API.md) |

## 参与贡献

欢迎贡献设备适配器、模型接入、任务示例和文档。请遵循[开发说明](AGENTS.md)和对应组件约定，并提供复现结果所需的配置与验证信息。

## 致谢

XR Brain 基于 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 构建，上游代码保留 [MIT 许可证与 DeepSeek 版权声明](xr-brain/LICENSE)。相关来源与依赖信息见[第三方声明](xr-brain/THIRD_PARTY_NOTICES.md)和 [XR 插件来源说明](xr-brain/contrib/xr-agent-plugin/ORIGINS.md)。
