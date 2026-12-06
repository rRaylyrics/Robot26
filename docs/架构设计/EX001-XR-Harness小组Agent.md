# EX001 衣物整理 Agent

`xr-harness` 分支从 XR Harness 上游提交 `d7d2ccfc1be7b7cbbd6f3236e647fdecbcbb93f6` 复制开发。运行需要本分支的 [XR Harness 源码](../../xr-harness/)、[EX001 Client 传输适配器](../../xr-harness/ex001/client.py)、[SDK 采集器](../../xr-harness/ex001/sdk.py)和[笔记本监视程序](../../xr-harness/team_monitor/)。可以直接在新的 Git 检出中部署。

## 运行分工

比赛答疑第 11 题第 3 小问明确要求 Agent 在选手自己的笔记本运行，并说明可通过机器 IP 查看实时画面。第 2 小问说明 Wall-X 没有动作完成信号，由 Agent 判断是否结束。官方文档的 Quanta_X1_Pro 小节给出 SSH 进入机器、在官方 Client 容器中用 `start_ex001.sh` 启动推理的路径。[北大比赛答疑，第 4 页](../赛事资料/北大-比赛答疑.pdf) · [官方 Client 启动推理](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)

| 位置 | 职责 |
| --- | --- |
| 小组笔记本 | 运行 XR Harness 的 Brain、Cerebellum Web 工作区和只读监视。处理自然语言和三路图像，生成英文单步指令，保存衣物台账、判据和验收证据 |
| 机器人 Linux 主机 | 接受笔记本的 SSH 登录，通过 `docker exec -i` 把每个请求交给官方 Client 容器 |
| 官方 Client 容器 | SDK 提供带时间戳的三路图像和双臂实测状态。执行桥接校验请求和限时，调用官方 Client 脚本启动或停止。官方 Client 自行取得 Wall-X 所需观测并执行动作块 |

```mermaid
flowchart LR
    subgraph Laptop["小组笔记本"]
        Brain["XR Brain · 规划、衣物台账、验收"]
        Monitor["只读监视"]
        Proxy["本地 SSH 转发进程"]
        Brain <--> Proxy
        Monitor <--> Proxy
    end
    Proxy <-->|"SSH · JSON 参数与观测回执"| Host["机器人 Linux 主机"]
    Host <-->|"docker exec -i"| Bridge["官方 Client 容器 · 执行桥接与 SDK"]
    Bridge -->|"start_ex001.sh"| Client["官方 EX001 Client"]
    Client <-->|"推理与动作块"| Wall["赛方 Wall-X"]
```

每一步先在笔记本完成目标识别、动作规划和验收条件设定。随后发送 `instruction`、`observation_id`、`request_id` 和 `timeout_s`。通过 SSH 标准输入传送 JSON，指令和凭据无需拼进 SSH 命令。模型地址、夹爪型号和 Wall-X 密钥在容器配置，推理脚本使用官方双臂同步参数。逐步折叠期间省略示例中的 `--home-on-stop`，以保留当前动作终态供复验，实际停机与夹持需真机确认。停止后，笔记本根据新观测判断折形或归位，再决定下一步。

## 启动顺序

在 `xr-harness-windows` 分支使用 Windows 操作台时，按桌面部署文档启动本机 XR Brain、Cerebellum 和 Windows OpenSSH。下面的终端步骤用于手动部署和联调。[原生 Windows 操作台说明](../../xr-harness/DESKTOP.zh.md)

1. **机器人侧**。确认 SSH 主机和官方 EX001 Client 容器名。将 `xr-harness/ex001_bridge.py`、`xr-harness/ex001_ssh.py` 与 `xr-harness/ex001/` 放在同一个容器目录，例如 `/opt/robot26`。在装有厂商 `x2robot` SDK 和 Pillow 的容器内配置 `XR_EX001_SDK_SERVER`、`XR_EX001_CLIENT_TOKEN` 和独立的 `XR_EX001_MONITOR_TOKEN`，然后从笔记本开一个终端启动桥接。下列主机名为 SSH 配置别名，容器名按现场替换。端口留在容器回环接口。

```sh
ssh -t ex001-team 'docker exec -it OFFICIAL_CLIENT python3 /opt/robot26/ex001_bridge.py'
```

2. **笔记本 SSH 接入**。使用赛方允许的非交互 SSH 认证方式并核对主机指纹。在笔记本的 `xr-harness/` 目录执行。每次请求由 OpenSSH 进入实际 Linux 主机，再由 Docker 在 Client 容器内转给执行桥接。

```sh
python3 ex001_ssh.py laptop --host ex001-team --container OFFICIAL_CLIENT --remote-dir /opt/robot26
```

3. **笔记本运行 XR Harness**。在笔记本的 Linux 环境运行以下命令。Windows 笔记本可将 XR Harness、SSH 接入和监视程序放在同一个 WSL2 环境。准备 Python 3.12+、Node 24.9+、pnpm 和上游原生编译工具。设置 `XR_API_KEY` 为已开通图像输入的模型密钥，`XR_EX001_CLIENT_TOKEN` 与容器匹配。[上游安装说明](../../xr-harness/DEPLOY.md)

```sh
cd xr-harness
./xr-harness verify
./xr-harness configure-ex001 --config var/folding.json \
  --model-url "$QWEN_BASE_URL" --model-id "$QWEN_VISION_MODEL"
./xr-harness install --config var/folding.json
./xr-harness doctor --config var/folding.json
```

4. **笔记本提交与监视**。在本机打开 `http://127.0.0.1:5006` 的 Brain 工作区，选择 XR-Agent。初次联调先发只观察任务。每批衣物新建会话，按锁定流程提交任务。另开终端设置 `XR_EX001_MONITOR_TOKEN` 并在 `xr-harness/` 运行 `python3 -m team_monitor`，页面地址为 `http://127.0.0.1:18765`。使用 WSL2 时可先验证 Windows 浏览器能访问这两个本地端口。[监视程序说明](../../xr-harness/team_monitor/README.md)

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

机载桥接默认只读。运动需要在官方 Client Linux 容器内设置 `XR_EX001_ENABLE_MOTION=1`、`XR_EX001_EMBODIMENT`（`quanta_x1_pro/gripper-g` 或 `quanta_x1_pro/gripper-h`，按实物选取）、`WALLX_MODEL_ADDRESS` 和 `WALLX_API_KEY`。Brain 会话同时检查 XR 的写权限。只读会话适合检查图像；逐次批准模式适合调试。现场自主运行需要赛前在笔记本配置并确认具备自主写权限的比赛会话。每批使用新会话，台账当前状态在该会话运行期间维护，判据和证据也随工具调用进入会话记录。

单条 Client 动作限时 30 秒。默认批次窗口从首次接受动作起算，适合调试。比赛应在正式开始时用 `python3 /opt/robot26/ex001_bridge.py --remaining-seconds 480` 启动桥接；若现场计时已经开始，传入实际剩余秒数。桥接按窗口约束后续动作时长。整项成绩还包括观察、推理和最终验收，须用现场墙钟复核。

比赛现场按签字锁定的流程执行。泛化用例用于研发与自测。现场提测前应实测从任务提交到最终验收的整段耗时、停机响应、夹持稳定性、折叠成功率与归类正确率。

## 离线复验

在项目的 `xr-harness/` 目录运行。前两项使用模拟 SDK 与模拟 Client，串联实际 JavaScript 工具、SSH 标准输入输出转发程序、容器内桥接、衣物台账和监视页数据接口。测试期间不需要模型密钥或 EX001。

```sh
python -m unittest discover -s deploy -p test_ex001_bridge.py -v
python -m unittest discover -s deploy -p test_folding_workflow.py -v
python -m unittest team_monitor.test_monitor -v
node --test xr-brain/contrib/xr-agent-plugin/tests/garments.test.mjs
python deploy/stack.py verify
```
