# Robot26 · EX001 衣物分类与折叠机器人

本仓库是 ENGI-X 2026 具身智能黑客松挑战赛产品创新赛道的小组项目。目标是在标准工作台上，让 EX001 双臂机器人自主完成衣物分类与折叠，并根据执行后的观测决定下一步。[赛事介绍](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)

## XR Harness 小组 Agent

Windows 笔记本可使用原生桌面操作台管理连接、监视画面、编辑叠衣预设并启动自主任务。[桌面操作台说明](xr-harness/DESKTOP.zh.md)

本分支的运行入口在 [xr-harness/](xr-harness/)。笔记本上的 XR Brain 根据用户的自然语言目标和三路相机画面，选择当前衣物、生成一个动作并验收执行结果。每条动作指令经 SSH 交给机器人 Linux 主机内的官方 EX001 Client，笔记本的只读监视页显示相机与机械臂实测状态。

从[部署与联调指南](docs/架构设计/EX001-XR-Harness小组Agent.md)开始。它给出了笔记本 XR Harness、SSH 执行接入和监视的启动顺序，以及用新衣物、不同分组规则和遮挡场景验证泛化的方法。独立源码基于上游提交 `d7d2ccfc`。[XR Harness 官方仓库](https://github.com/X-Square-Robot/xr-harness)

## 项目资料

- 小组讨论记录见[会议纪要](docs/会议纪要/)。
- 培训摘要、录音稿、现场照片和原子动作表由小组保存在本地 `docs/赛事资料/`。公开赛事说明见[公众号原文](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)。
- [AGENTS.md](AGENTS.md)记录项目工作约定和官方资料入口。
