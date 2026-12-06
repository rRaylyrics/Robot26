# EX001 衣物整理 Agent

`xr-harness` 分支从 XR Harness 上游提交 `d7d2ccfc1be7b7cbbd6f3236e647fdecbcbb93f6` 复制开发。运行需要本分支的 [XR Harness 源码](../../xr-harness/)、[EX001 Client 传输适配器](../../xr-harness/ex001/client.py)、[SDK 采集器](../../xr-harness/ex001/sdk.py)和[笔记本监视程序](../../xr-harness/team_monitor/)。可以直接在新的 Git 检出中部署。

## 运行分工

| 位置 | 运行内容 | 输入与输出 |
| --- | --- | --- |
| Linux 核心主机 | XR Brain、XR 插件和 Cerebellum Web 工作区 | Brain 从自然语言目标和带时间戳的图像规划当前动作，保存每件衣物的目标与证据 |
| EX001 官方 Linux Client 容器 | 机载桥接、厂商 SDK、官方 Client | SDK 采集正面与左右腕部图像、两臂位姿及夹爪位置。Client 将动作指令送至赛方 Wall-X 并驱动双臂 |
| 本地笔记本 | 只读监视程序及浏览器 | 通过 SSH 隧道读取机器人状态、实测图像与采样时间 |

上游 Brain 的 XR preset 加载衣物规划技能。小组 profile 选择官方 Client 工具，Cerebellum 提供 Web 工作区。上游原生 RAP/VLA 执行链可在单独的配置中用于模拟设备。小组比赛的执行链由官方 Client 持有。

```mermaid
flowchart LR
    Task["自然语言目标"] --> Brain["XR Brain · 衣物任务规划与验收"]
    Brain <-->|"观测、起停、动作回执"| Bridge["EX001 桥接"]
    Bridge -->|"单步指令"| Client["官方 Client"]
    Client <-->|"推理与动作块"| Wall["赛方 Wall-X"]
    Client --> Robot["EX001 双臂"]
    Robot --> SDK["厂商 SDK · 三路图像与本体状态"]
    SDK --> Bridge
    Bridge -->|"只读凭据与 SSH 隧道"| Monitor["笔记本监视页"]
```

## 启动顺序

1. **机器人侧**。在装有厂商 `x2robot` SDK、Pillow 和官方 Client 脚本的 Linux 容器中检出本分支。从仓库根目录执行 `python xr-harness/ex001_bridge.py`。在进程环境设置 `XR_EX001_SDK_SERVER`、`XR_EX001_CLIENT_TOKEN`、`XR_EX001_MONITOR_TOKEN`。控制凭据与只读凭据分别配置。先在只读模式确认机型、相机、时间戳和夹爪状态。启用实际动作时，按[机载桥接用法](../../xr-harness/ex001_bridge.py)配置机型与运动开关，并将赛方地址与密钥提供给官方 Client。头部与腕部图像需为可解码的 RGB JPEG/PNG，纯 H.265 配置需要配套的同步解码器。
2. **打通连接**。核心主机和笔记本需要各自能访问机器人桥接。在连接方执行 `ssh -N -L 8765:127.0.0.1:8765 USER@ROBOT_SSH_HOST`。远端 SSH 服务要能访问桥接监听地址。使用隔离网络的容器时，先按实机网络拓扑将该端口接入 SSH 服务所在网络空间。若核心与笔记本共用同一台主机，同一条隧道即可使用。
3. **Linux 核心**。准备 Python 3.12+、Node 24.9+、pnpm 和上游要求的原生编译工具。设置 `XR_API_KEY` 为已开通图像输入的模型密钥，`XR_EX001_CLIENT_TOKEN` 与机器人桥接匹配。执行下面的命令。实际模型接口和型号由小组账号提供。[上游安装说明](../../xr-harness/DEPLOY.md)

```sh
cd xr-harness
./xr-harness verify
./xr-harness configure-ex001 --config var/folding.json \
  --model-url "$QWEN_BASE_URL" --model-id "$QWEN_VISION_MODEL"
./xr-harness install --config var/folding.json
./xr-harness doctor --config var/folding.json
```

4. **提交任务**。核心运行后，在核心主机打开 `http://127.0.0.1:5006` 的 Brain 工作区，选择 XR-Agent，为每批衣物新建会话，使用图像模型。首轮可以输入“只观察桌面，描述每件可见衣物及两臂状态”。需要动作时，按赛前锁定的目标、摆放、约束与允许动作提交任务。已安装服务可用 `./xr-harness start --config var/folding.json` 和 `./xr-harness stop --config var/folding.json` 管理。停止服务前先在当前会话停止机载动作并确认回执。
5. **本地监视**。在笔记本的 `xr-harness/` 目录设置 `XR_EX001_MONITOR_TOKEN` 后执行 `python -m team_monitor`，打开 `http://127.0.0.1:18765`。笔记本通过只读凭据查看最新图像、双臂和当前动作。当前 SDK 样本过期或连接中断时，以监视页显示的采集状态为准。[监视程序说明](../../xr-harness/team_monitor/README.md)

## 从目标到验收

例如，给出“一条蓝色方巾和一件条纹背心，按图案分区。方巾沿对角折，背心收窄后折半”。Brain 应从画面找到可区分的衣物和区域，为同一件衣物保留稳定身份，分别记录折形与归位目标。方巾要从松手后的图像看见三角轮廓与目标角重合。背心要核对指定折向和外露部分。分类要能确认该件衣物完全落在按图案指定的区域内。遇到遮挡时保留已有身份，补查能回答当前问题的视角；发生偏折时依据新画面决定如何修正。

上述是开发验证示例。衣型、类别、折形和目的区来自本次任务及现场事实。台账将用户给出的目标保留为文本，用同一套记录结构支持不同衣物、不同折法、只分类或只折叠的任务。模型对图像作出判断，台账校验记录能否关联到本会话的实际观测。判定准确率需要真机样本验证。

| 建议验证场景 | 摆放与任务 | 可观察的通过条件 |
| --- | --- | --- |
| 未见过的折法 | 用带角标的方巾，要求沿对角折；转动初始朝向后再运行 | 两个指定角重合，松手后仍呈三角形，两次朝向均满足 |
| 同衣型换分类轴 | 两件同款上衣按图案分区，再交换目的区标签 | 衣物完全位于本轮标签指定的区域，台账分别记录两件身份 |
| 遮挡与重复计数 | 一件围巾部分覆盖另一件衣物，要求整理输入区 | 初始保留未确认身份；揭露后补登记，逐件验收，最后复查输入区 |
| 局部失败 | 一件已折到位，另一件袖口外露或落在区域边缘 | 保留第一件的进展；第二件按折形、归位分别复核，依据现有证据决定修正 |

## 执行授权与计时

机载桥接默认只读。运动需要在官方 Client Linux 容器内设置 `XR_EX001_ENABLE_MOTION=1`、`XR_EX001_EMBODIMENT`（`quanta_x1_pro/gripper-g` 或 `quanta_x1_pro/gripper-h`，按实物选取）、`WALLX_MODEL_ADDRESS` 和 `WALLX_API_KEY`。Brain 会话同时检查 XR 的写权限。只读会话适合检查图像；逐次批准模式适合调试。现场自主运行需要赛前在专用核心主机配置并确认具备自主写权限的比赛会话。每批使用新会话，台账当前状态在该会话运行期间维护，判据和证据也随工具调用进入会话记录。

单条 Client 动作限时 30 秒。默认批次窗口从首次接受动作起算，适合调试。比赛应在正式开始时用 `python xr-harness/ex001_bridge.py --remaining-seconds 480` 启动桥接；若现场计时已经开始，传入实际剩余秒数。桥接按窗口约束后续动作时长。整项成绩还包括观察、推理和最终验收，须用现场墙钟复核。

比赛现场按签字锁定的流程执行。泛化用例用于研发与自测。现场提测前应实测从任务提交到最终验收的整段耗时、停机响应、夹持稳定性、折叠成功率与归类正确率。

## 离线复验

在项目的 `xr-harness/` 目录运行。前两项使用模拟 SDK 与模拟 Client，串联实际 JavaScript 工具、Python HTTP 桥接、衣物台账和监视页数据接口。测试期间不需要模型密钥或 EX001。

```sh
python -m unittest discover -s deploy -p test_ex001_bridge.py -v
python -m unittest discover -s deploy -p test_folding_workflow.py -v
python -m unittest team_monitor.test_monitor -v
node --test xr-brain/contrib/xr-agent-plugin/tests/garments.test.mjs
python deploy/stack.py verify
```
