# Robot26 · EX001 家居织物操作机器人

本仓库是工成狮队参加 ENGI-X 2026 具身智能黑客松挑战赛产品创新赛道的小组项目。作品聚焦家居场景中的织物与柔性材料操作，覆盖毛巾搬运与折叠、裤腰抽绳打结、外套拉链闭合，并以窄口容器定量倾倒作为家居操作备选。评测要求 EX001 在标准工作台上自主执行任务，由 Agent 根据执行后的观测决定下一步。[赛事介绍](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)

## 12 月 8 日修订版 Demo

主办方将叠毛巾统一评为 K = 3.6。每个 Demo 的 K 取必需物理动作的最高难度，增加衣物数量或加入分类识别不会提高 K。小组因此加入抽绳打结和开尾拉链插销对接等动作。下表为修订版 A 榜评测集的核定值，最终以评测集锁定结果为准。[主办方回复（本地）](docs/赛事资料/回复：【工成狮队】关于黑客松产品赛道确定难度系数的一些问题.pdf) · [工成狮队 A 榜评测集（本地）](docs/赛事资料/工成狮队%20评测集（A%20榜）.pdf)

| Demo | 任务 | K | 决定 K 的物理动作 |
| --- | --- | ---: | --- |
| D1 | 毛巾自主搬运 | 2.8 | `C1` 双臂提起搬运毛巾 |
| D2 | 毛巾自主折叠与搬运 | 3.6 | `D3` 毛巾对折，专家统一锁定 |
| D3 | 裤腰抽绳自主打结 | 4.5 | `D4` 系成可解开的单耳活结 |
| D4 | 外套自主拉链闭合 | 4.8 | `F4` 将开尾拉链插销对准并插到底 |
| D5 | 窄口瓶精确液体倾倒 | 4.3 | `L2` 向窄口离心管定量倾倒，使用液体须先获赛事安全审批 |

A 榜用于调试，每队可参加 3 次官方评测，自测不限次数。B 榜现场盲测只提交 1 个 Demo，只有 1 次提测机会。每个 Demo 有 6 个 Case，每个 Case 10 分、限时 8 分钟。B 榜 Case 分数之和乘以 K，作为占总成绩 70% 的客观评审依据，路演占 30%。[选手手册（本地）](docs/赛事资料/ENGI-X_2026_选手手册.pdf)

## XR Harness 小组 Agent

在 Windows 笔记本上双击 `Robot26.exe`，配置连接和模型、查看三路相机与机械臂状态，并输入整项任务后启动。操作台显示 System 2 发布的步骤与证据摘要，以及每步实际交给官方 Client 的 `instruction` 和推理模式启动参数。在 `xr-harness-windows` 分支，首次运行需在同一台笔记本准备 Windows 版 Python、Node、Corepack、Git 和 OpenSSH。[桌面操作台说明](xr-harness/DESKTOP.zh.md)

本分支的运行入口在 [xr-harness/](xr-harness/)。笔记本上的 XR Brain 根据整项任务和三路相机画面生成当前动作，并根据执行反馈验收结果。每条动作指令经 SSH 交给机器人 Linux 主机内的官方 EX001 Client，笔记本的只读监视页显示相机与机械臂实测状态。当前操作台的任务预设仍为「叠衣预设」，五个 Demo 的真机完成情况以调试记录为准。

从[部署与联调指南](docs/架构设计/EX001-XR-Harness小组Agent.md)查看笔记本 XR Harness、SSH 执行接入和监视的启动顺序。独立源码基于上游提交 `d7d2ccfc`。[XR Harness 官方仓库](https://github.com/X-Square-Robot/xr-harness)

### RTC 与验收

勾选 RTC 后，官方 Client 以 `--infer-type async` 和 `algorithm=training_time_rtc` 启动。Windows 界面显示本次启动参数。官方 Client 可能因高延迟回退同步，当前桥接未回传实际生效模式或回退事件。同步与 RTC 共用基于停止确认、最新图像和机械臂状态的验收流程。模拟测试覆盖 RTC 参数传递与回执，真机端到端 RTC 仍待验证。 [官方 Client 文档](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)

### 官方三路相机与推理录制

赛方录制文档对应官方 Client 镜像 `v00.13.16_bright`。浏览器访问 `http://<机器IP>/xr/config/ex001-cam3.html`，可查看主视角、左右腕画面、推理和录制状态，以及三路录制回放。使用官方脚本录制时，在推理命令加 `--record`，可用 `--bag-name` 指定短名称。结束后从机器人宿主机的 `/home/xr/bagfiles/bags_local/` 取回录制包，在笔记本上查看视频或解析 CSV。[产品组推理录制与三路相机（本地）](docs/赛事资料/产品组%20量子一号Pro%20推理录制与三路相机.pdf)

## 项目资料

- 小组讨论记录见[会议纪要](docs/会议纪要/)。
- 培训摘要、录音稿、现场照片和原子动作表由小组保存在本地 `docs/赛事资料/`。公开赛事说明见[公众号原文](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)。
- [AGENTS.md](AGENTS.md)记录项目工作约定和官方资料入口。
