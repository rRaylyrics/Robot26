# AGENTS.md

本文件是给 Codex 的项目工作指令，适用于项目根目录及其所有子目录。

## 工作目标

协助小组使用自变量机器人科技有限公司提供的 EX001，完成 ENGI-X 2026 具身智能黑客松挑战赛产品创新赛道的真机作品。培训中称该赛道为“产品创意组”。小组初步选题是家用衣物分类与折叠机器人；后续需求和实现选择以用户确认为准。

## 小组已确认的部署分工

- **组员自己的笔记本运行小组 Agent 和 XR Harness。** XR Brain 在笔记本上理解任务、处理三路图像和机械臂状态、规划当前动作、维护衣物台账和证据，并根据执行反馈完成验收。Cerebellum 工作区和只读监视页也在笔记本上。若用 WSL2，运行位置仍是组员自己的笔记本。
- **机器人 Linux 主机负责 SSH 接入。** 每步规划完成后，笔记本通过 SSH 登录该主机，经 `docker exec` 将动作参数交给官方 EX001 Client 容器。容器通过 SDK 提供观测，通过官方 `start_ex001.sh` 发起 Wall-X 推理与执行，并将状态回传笔记本。
- 在小组文档中用“笔记本上的 Harness 核心服务”和“机器人 Linux 主机”区分两个位置。项目部署、排查和交接以本节和[小组部署指南](docs/架构设计/EX001-XR-Harness小组Agent.md)为准。部署位置见[北大比赛答疑，第 4 页第 11 题第 3 小问](docs/赛事资料/北大-比赛答疑.pdf)，Client 执行入口见[官方文档](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)。

## Windows 操作台和 RTC 的当前状态

- 比赛操作入口是笔记本上的 Windows 原生 `Robot26.exe`。通过界面配置连接、输入整项任务、编辑叠衣预设和选择 RTC，启动后由 System 2 自主拆解。操作台显示三路图像、双臂状态、已发布的规划事件和 Client 启动参数。在 xr-harness-windows 分支，Harness 服务使用同一台笔记本的 Windows Python 和 Node 运行，SSH 使用 Windows OpenSSH。[桌面部署与使用](xr-harness/DESKTOP.zh.md)
- 勾选 RTC 后，官方 Client 以 `--infer-type async` 和 `algorithm=training_time_rtc` 启动。Windows 界面显示本次启动参数。官方 Client 可能因高延迟回退同步，当前桥接未回传实际生效模式或回退事件。同步与 RTC 共用基于停止确认、最新图像和机械臂状态的验收流程。模拟测试覆盖 RTC 参数传递与回执，真机端到端 RTC 仍待验证。 [官方 Client 文档](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)

## 设计和评审方案时

- 围绕标准工作台上的自主任务展开设计。写方案时说明用户需求、道具、初始摆放和可观察的完成条件。对于衣物整理，分别说明怎样判定一件衣物分对了、怎样判定它叠好了。
- 按产品组规则设计执行流程：由小组的 Agent 分解任务，调用赛方推理 API，并依据执行后的观测选择下一步。现场禁止遥操作，限时 8 分钟，只有 1 次提测机会。调试阶段可不限次数自测，另有 3 次官方评测机会。
- 拆解申报任务时，至少列出 5 个原子动作，将核心步骤与参考表中的标识代码及物理判定标准逐项对照。D3 `Cloth_Fold_Unfold` 同时涵盖抓取两角后对折和铺平，表列参考难度为 3–5。引用表项时保留其原意；具体调用方式查接口文档，真机表现按实际测试记录。[原子动作参考表，D3 见第 25 行](docs/赛事资料/自变量-原子动作参考.xlsx)
- 准备申报材料时，按赛前 48 小时提交 JSON 方案的要求整理步骤、自备道具的照片与规格，可附执行视频。整项任务的难度系数 K 由主办方审核确定。双方签字锁定后，按确认的流程与动作参赛。[方案申报投影片](docs/赛事资料/培训资料/培训会照片/微信图片_20261123224732_164_87.jpg)

## 接入 Wall-X 推理服务时

- 查云端调用协议，先读自变量官方 API 文档。公开端点为 `wss://maas-api.x2robot.com/v1/vla/wallx`。官方示例从环境变量 `WALLX_API_KEY` 读取密钥，通过 WebSocket 握手头 `Authorization: Bearer <key>` 鉴权。比赛接入时使用赛方下发的地址和凭据；后端模型版本以赛方说明为准。公开服务的密钥申请邮箱为 `wallxapi@x2robot.com`。[官方 API 使用说明](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/api-usage-instruction)
- 为 EX001 构造请求时，按培训中的机型对应关系查阅文档的 **Quanta_X1_Pro（量子一号 Pro）** 小节。先核对实机的 G/H 夹爪型号，再选择对应的 `embodiment` 和夹爪数值范围。文档中带有 `folding clothes` 指令的示例使用 TeleTwin Desktop，可用来理解消息流程；EX001 的状态字段按量子一号 Pro 小节填写。
- 客户端先读取握手元数据，再用 MessagePack 发送任务指令、同一时刻的正面与左右腕部图像，以及机器人状态。响应包含后续动作块。查同步推理、RTC 异步推理及动作帧含义时，以官方协议示例为准。
- 编写或修改 Wall-X API 请求代码时，同时查阅上面的官方 API 文档和[Wall-X 官方 GitHub 仓库](https://github.com/X-Square-Robot/wall-x)。核对握手顺序和 MessagePack 收发时，读 `websocket_policy_server.py` 的 `_handler`。核对观测预处理、推理和动作块封装时，读 `wall_x_policy.py`。若开源实现与托管 API 有差异，在实现说明中指出具体差异，按赛方指定的接口版本与官方云端协议编写请求。

## 使用和维护项目资料时

- 架构方案和架构图分别放在 [`docs/架构设计/`](docs/架构设计/) 和 [`docs/架构设计/架构图/`](docs/架构设计/架构图/)，会议纪要放在 [`docs/会议纪要/`](docs/会议纪要/)。本地赛事材料、培训记录和申报资料归入 [`docs/赛事资料/`](docs/赛事资料/)，组员提供的参考材料放在 [`docs/组员文件/`](docs/组员文件/)。
- 查阅自变量 XR Harness 的 Agent 分工、执行反馈和设备接入方式时，参考 [XR Harness 官方 GitHub 仓库](https://github.com/X-Square-Robot/xr-harness)。小组 Agent 的实现按小组确认的方案设计。
- 在 `xr-harness` 分支上，独立开发和运行目录为 [xr-harness/](xr-harness/)。把 `references/` 留作只读资料。开发修改、启动入口、导入和部署均使用独立副本。
- 比赛时间为 2026 年 12 月 10–13 日，地点为中关村软件园国际软件大厦 2 区。查赛道、赛期及任务完成度、创新性、设计合理性、任务难度和展示效果等评审维度，参考[赛事公众号原文](https://mp.weixin.qq.com/s/Y8lYVp51eSaLL3oOfdKksA)。
- 查培训内容，先用[摘要](docs/赛事资料/培训资料/培训会摘要.md)定位时间段，再回到[完整录音稿](docs/赛事资料/培训资料/培训会录音稿.md)或小组的飞书妙记核对。转写中的术语可与[现场照片](docs/赛事资料/培训资料/培训会照片/)交叉核实。整理录音稿时保留各段原文、发言人和时间戳，术语说明写入摘要。
- 查设备外观和主臂支架，参考 [EX001 设备图](docs/赛事资料/培训资料/培训会照片/微信图片_20261123224714_155_87.jpg)。使用培训材料时注意组别：模型后训练和“小球入试管”属于技术组任务。
- 给出候选方案时标明哪些是建议。下方空白项等用户提供信息后再补入；只记录已确认的小组决定。

## 衣物类别与分类规则

## 折叠完成条件

## 小组申报动作与顺序

## 技术栈

小组在 `xr-harness` 分支使用 XR Brain、Cerebellum、EX001 SDK、官方 Client 和 Wall-X。面向机器人的 SSH 入口为 `xr-harness/ex001_ssh.py`，容器内的执行桥接为 `xr-harness/ex001_bridge.py`。
