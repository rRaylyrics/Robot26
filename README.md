# Robot26 · EX001 衣物分类与折叠机器人

本仓库是 ENGI-X 2026 具身智能黑客松挑战赛产品创新赛道的小组项目。目标是在标准工作台上，让 EX001 双臂机器人自主完成衣物分类与折叠，并根据执行后的观测决定下一步。[赛事介绍](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)

## XR Harness 小组 Agent

在 Windows 笔记本上双击 `Robot26.exe`，配置连接和模型、查看三路相机与机械臂状态、编辑叠衣预设，并输入整项任务后启动。操作台显示 System 2 发布的步骤与证据摘要，以及每步实际交给官方 Client 的 `instruction` 和推理模式启动参数。在 xr-harness-windows 分支，首次运行需在同一台笔记本准备 Windows 版 Python、Node、Corepack、Git 和 OpenSSH。[桌面操作台说明](xr-harness/DESKTOP.zh.md)

本分支的运行入口在 [xr-harness/](xr-harness/)。笔记本上的 XR Brain 根据用户的自然语言目标和三路相机画面，选择当前衣物、生成一个动作并验收执行结果。每条动作指令经 SSH 交给机器人 Linux 主机内的官方 EX001 Client，笔记本的只读监视页显示相机与机械臂实测状态。

从[部署与联调指南](docs/架构设计/EX001-XR-Harness小组Agent.md)开始。它给出了笔记本 XR Harness、SSH 执行接入和监视的启动顺序，以及用新衣物、不同分组规则和遮挡场景验证泛化的方法。独立源码基于上游提交 `d7d2ccfc`。[XR Harness 官方仓库](https://github.com/X-Square-Robot/xr-harness)

### RTC 与验收

勾选 RTC 后，官方 Client 以 `--infer-type async` 和 `algorithm=training_time_rtc` 启动。Windows 界面显示本次启动参数。官方 Client 可能因高延迟回退同步，当前桥接未回传实际生效模式或回退事件。同步与 RTC 共用基于停止确认、最新图像和机械臂状态的验收流程。模拟测试覆盖 RTC 参数传递与回执，真机端到端 RTC 仍待验证。 [官方 Client 文档](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)

## 项目资料

- 小组讨论记录见[会议纪要](docs/会议纪要/)。
- 培训摘要、录音稿、现场照片和原子动作表由小组保存在本地 `docs/赛事资料/`。公开赛事说明见[公众号原文](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)。
- [AGENTS.md](AGENTS.md)记录项目工作约定和官方资料入口。
