# 用 Codex 遥控 Robot26

Codex 通过 MCP 查看实机三路相机和状态、决定下一步、检查执行效果。官方机器人 Client 通过同步 WebSocket 发送观测并执行轨迹。控制桥只在收到 Codex 的单步指令后调用一次 Wall‑X，使用该轮的原始观测生成一段双臂轨迹。每次调用最多下发 32 帧，头部、升降和底盘不参与控制。

## 笔记本接入

在 Codex 中以 `Robot26` 为工作目录打开项目。仓库里的 [MCP 配置](.codex/config.toml) 指向本机工作区的 Windows 虚拟环境。移动项目时，更新其中的 `command` 和 `cwd`。首次安装需要 Python 3.11 或更新版本。已有能运行依赖的 `.venv` 时，可以直接复用。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

在 `Robot26/.env` 设置实际地址和型号。旧版可继续使用已有的 `WALLX_API_KEY` 和 `WALLX_ENDPOINT`。环境变量优先于文件。

```dotenv
ROBOT26_HOST=192.168.1.20
ROBOT26_PORT=8001
ROBOT26_ROBOT_IP=192.168.1.30
ROBOT26_EMBODIMENT=quanta_x1_pro/gripper-g
ROBOT26_ENABLE_MOTION=false
ROBOT26_DECISION_SECONDS=45
WALLX_API_KEY=<Wall-X key>
```

- `ROBOT26_HOST` 是笔记本上机器人可访问的 IPv4，`ROBOT26_ROBOT_IP` 是笔记本收到连接时看到的机器人的 IPv4。默认只监听本机，局域网接入只接受指定来源和一条活动连接。
- `ROBOT26_EMBODIMENT` 要与官方 Client 的 `--embodiment` 一致。量子一号 Pro 和 TeleTwin Desktop 支持各自的 G/H 夹爪型号。
- 默认只观察。准备好执行动作后，将 `ROBOT26_ENABLE_MOTION` 改为 `true` 并重启 MCP。握手会使用 Wall‑X Key，调用 `robot_step` 时才会把当前原始相机观测发给 Wall‑X。

在受信任的 `Robot26` 项目里开一个新的本地 Codex 对话，检查 `/mcp` 中的 `robot26`，先让 Codex 调用 `robot_listen`。如果从上一级打开项目，Codex 可能不会加载子目录的配置。也可以在桌面端 MCP 设置选择 STDIO，填写虚拟环境 Python 的绝对路径，参数填 `robot26_mcp.py` 的绝对路径，然后重启。 [Codex MCP 配置说明](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

## 机器人端接入

在机器人容器里启动官方 Client。下例为量子一号 Pro G 夹爪，替换笔记本 IP，并保持 32 帧、同步推理和 `public_v2`。TeleTwin Desktop 使用教程里的 `start_desktop.sh`。

```bash
bash /opt/xr/bot/x2robot_client/share/x2robot_client/scripts/start_ex001.sh \
  --attach \
  --model-address ws://10.198.20.82:8001 \
  --infer-type sync \
  --instruction "observe the workspace" \
  --embodiment quanta_x1_pro/gripper-g \
  --return-body '{"car_pose":false,"head_pose":false,"lift":false}' \
  --infer-params '{"action_horizon":32,"control_dt":0.005,"interpolate_multiplier":7,"async_params":{"api_schema":"public_v2","normalization":"provided","algorithm":"sync"}}'
```

## 在 Codex 中操作

首次可输入「连接 Robot26，展示正面、左腕和右腕画面，以及双臂当前状态」。需要实机动作时，给 Codex 一个现场看得见的目标，例如「把勺子抬离桌面，执行一段后拍照检查」。

| 工具 | 行为 |
| --- | --- |
| `robot_listen` | 启动监听，等待官方 Client 连接。 |
| `robot_status` | 查看监听、连接阶段、动作开关和上次发送结果。 |
| `robot_observe` | 返回当前或下一轮的三路相机 JPEG、实测状态和 `observation_id`。 |
| `robot_step` | 用同一轮 `observation_id` 和一条小步指令生成并发送一段轨迹。观测只能使用一次。 |
| `robot_stop` | 取消待发动作并关闭监听和连接。已下发的轨迹应在机器人端检查，现场停机使用官方 Client 或机器人急停。 |

同步 Client 在等待回复时不会刷新观测。决策窗口默认 45 秒，窗口结束后控制桥断开该会话。如果 Client 自己更早超时，实际窗口会更短。要继续，用 `robot_status` 检查状态，在机器人端重新启动推理后获取新的观测。

`delivery=sent` 表示轨迹已交给 WebSocket。动作执行情况要用下一轮图像和实测状态确认。推理失败、轨迹格式有误或夹爪目标越界时，控制桥关闭会话。双臂的末端位置单位为米，RPY 单位为弧度。

## 本地联调

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_robot26
```

测试启动模拟机器人和模拟 Wall‑X，走真实 MCP stdio 和 WebSocket。覆盖三路相机、单步下发、下一轮观测、重复指令拦截、停止后取消待发动作和轨迹拒绝。

接口依据 [Wallx API + 推理教程](<docs/赛事资料/Wallx API + 推理教程.pdf>) 的同步协议、Client 启动参数及第五节接入示例。
