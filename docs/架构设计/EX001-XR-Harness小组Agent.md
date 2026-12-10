# EX001 现场小组 Agent

`xr-harness-windows` 的比赛数据通路按《Wallx API + 推理教程》第一节、第二节 Quanta_X1_Pro、第四节官方脚本和第五节 Harness 中转实现。录制、现场监视和回放按第二份现场指南操作。[Wallx API + 推理教程](https://x2-robot.feishu.cn/wiki/Ah9Cwso78i063fkmZh9cTNjynen?create_from=create_doc_to_wiki) · [推理录制与三路相机](https://x2-robot.feishu.cn/wiki/R2WAwJrN8iZGMskyyJFchYTFngh)

```mermaid
flowchart LR
    subgraph Laptop[Windows 笔记本]
        UI[Robot26 操作台]
        Brain[XR Brain 与 Cerebellum]
        Relay[赛事 Harness]
        UI --> Brain
        Brain <-->|观测、子目标、动作段状态| Relay
        UI -->|启动 / 停止 Client 进程| SSH[SSH 会话]
    end
    subgraph Robot[机器人 Linux 主机]
        C[官方 EX001 Client]
        S[相机、双臂传感与驱动]
        C <--> S
    end
    SSH --> C
    C -->|主动连接 · 实时观测| Relay
    Relay -->|验证后的原始双臂动作块| C
    Relay <-->|观测、metadata、动作块| Wall[赛方 Wall-X]
```

## 观测、预测和验收

1. Client 使用 `public_v2` 与 `normalization=provided`，通过 `--model-address` 连接 Windows 笔记本的本轮 WebSocket。Harness 先接收云端 metadata，原样转交 Client。上游连接由笔记本用赛方 API Key 鉴权。
2. `observation.images` 供 Harness 与 System 2 读取正面及两腕 JPEG，`observation.state.left_ee` 和 `right_ee` 给出绝对位置、RPY 和夹爪值。工具返回笔记本接收时间和观测 ID。协议示例没有给每路相机的独立采集时钟，界面显示收到的同轮观测。
3. System 2 发布计划，依据同轮画面选择子目标。Harness 将当前英文子目标写入 `instruction`、关闭跨子目标的模型历史，保留观测和其他受支持的请求字段。`return_body` 关闭头、升降和底盘的输出。
4. Harness 校验同一 `embodiment` 的左右臂位置和 RPY `[32,3]`、夹爪 `[32]`、有限数值与 G/H 范围，交还原始二进制回复，保留双臂同下标和非动作响应元数据。EX001 Client 使用官方参数做插值和执行。格式错误断开会话，已被停止的动作段的迟到预测丢弃。
5. 在同步模式中，Client 完成已返回的动作块后发下一轮观测。停止动作段会截住后续块，让 Agent 检查所请求动作段对应的新观测。最终按锁定的 Demo 和 Case 判据验收；握持稳定、遮挡、回弹和相关精度需看证据。

公开 Wall-X 开源服务的 `_handler` 同样先发 metadata，`WallXPolicy.infer` 的开源入口使用顶层 `state`、`views`，可按配置输出原始动作或 `follow1_pos` 等序列化字段。赛方托管接口采用 `observation` 与 `actions.left_ee/right_ee`，此处按现场协议处理。[开源 Wall-X](https://github.com/X-Square-Robot/wall-x) · [公开 API](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/api-usage-instruction)

## 旧路径审计

| 位置 | 比赛入口的处理 |
| --- | --- |
| `ex001/sdk.py`、`ex001_bridge.py` | 移出 Windows 比赛启动路径。图像与状态取自 EX001 Client 的实时观测报文。 |
| `ex001_ssh.py`、`team_monitor/` | 移出 Windows 比赛数据与显示路径。SSH 用于管理官方 Client 的进程生命周期，内置监视读本机 Harness，录制走官方相机页。 |
| `ex001/client.py` | 旧 SDK 桥接的直连 Wall-X 启动方式保留供历史部署。比赛启动参数和进程管理在 `competition/launcher.py`。 |
| XR Brain EX001 工具与衣物台账 | 复用规划、写权限、工具路由和观测证据；比赛配置下 `start/stop` 控制动作块转发，旧 Linux 部署仍有原接口模板。 |
| `desktop.py`、`deploy/desktop_core.py` | 改接比赛 WebSocket 中转，配置笔记本 IPv4，并显示动作段回执、实测 RPY 和官方录制网页入口。 |

## 运行与现场核对

按桌面说明从 Windows 启动。先核对官方 Client 镜像、容器名和物理 G/H 夹爪，确认容器能连接 Windows 网卡地址的指定端口。比赛自主运行使用同步模式。Client 到 Windows 的 WebSocket 走比赛网络，连接路径按任务生成；云端通信走配置的 `wss://`。确认现场操作允许 SSH 登录并管理官方脚本。停发回执只说明 Harness 关闭该段，GUI 另核对官方 Client 进程退出。实机首次联调用现场允许的流程验证当前动作与收尾。[Windows 操作台](../../xr-harness/DESKTOP.zh.md)

RTC 的 x86 与 Orin 报文在第二节有独立示例，包含前一段动作与有效延迟。现场 Harness 样例使用同步模式。RTC 的重叠执行、回退与切换上层子目标后的边界仍需独立实机确认。
