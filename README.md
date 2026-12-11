# 用 Codex 遥控 Robot26

Codex 通过 MCP 查看三路相机和双臂状态，再指定一只机械臂的数值增量。控制桥以该轮实测姿态为起点，在本机生成 32 帧轨迹，通过同步 WebSocket 交给官方 Robot Client 执行。控制范围是左右机械臂和夹爪。

一次 `robot_step` 只走 32 帧、约 1.1 秒（39.2 mm / 11.2°）。要连续走一段路，用 `robot_execute` 交出一串分块：桥在机器人每送来一帧新观测时立刻用实测姿态生成下一块，不再回到大模型，因此机械臂中途不停，也不用每 39 mm 读一次图。一串走完才返回新的观测和图像，从哪里结束由你决定。

## 笔记本接入

在 Codex 中以 `Robot26` 为工作目录打开项目。仓库里的 [MCP 配置](.codex/config.toml) 指向本机工作区的 Windows 虚拟环境。移动项目时，更新其中的 `command` 和 `cwd`。首次安装需要 Python 3.11 或更新版本。已有能运行依赖的 `.venv` 时，可以直接复用。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

在 `Robot26/.env` 设置实际地址和型号。环境变量优先于文件。

```dotenv
ROBOT26_HOST=192.168.1.20
ROBOT26_PORT=8001
ROBOT26_ROBOT_IP=192.168.1.30
ROBOT26_EMBODIMENT=quanta_x1_pro/gripper-g
ROBOT26_ENABLE_MOTION=false
ROBOT26_DECISION_SECONDS=45
ROBOT26_PREVIEW_PX=640
ROBOT26_PREVIEW_QUALITY=80
```

- `ROBOT26_HOST` 是笔记本上机器人可访问的 IPv4，`ROBOT26_ROBOT_IP` 是笔记本收到连接时看到的机器人的 IPv4。默认只监听本机，局域网接入只接受指定来源和一条活动连接。
- `ROBOT26_EMBODIMENT` 要与官方 Client 的 `--embodiment` 一致。量子一号 Pro 和 TeleTwin Desktop 支持各自的 G/H 夹爪型号。
- 默认只观察。准备好执行动作后，将 `ROBOT26_ENABLE_MOTION` 改为 `true` 并重启 MCP。观测和动作都走本地 WebSocket。
- `ROBOT26_PREVIEW_PX` 是回传图像的像素上限（256–1024），`ROBOT26_PREVIEW_QUALITY` 是 JPEG 质量（40–95）。两者只影响给模型看的预览，不影响机器人端原始画面。640/80 下三路一幅约 90 KB；512/75 约 55 KB，面积减半。

在受信任的 `Robot26` 项目里开一个新的本地 Codex 对话，检查 `/mcp` 中的 `robot26`，先让 Codex 调用 `robot_listen`。如果从上一级打开项目，Codex 可能不会加载子目录的配置。也可以在桌面端 MCP 设置选择 STDIO，填写虚拟环境 Python 的绝对路径，参数填 `robot26_mcp.py` 的绝对路径，然后重启。 [Codex MCP 配置说明](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

## 机器人端接入

在机器人容器里启动官方 Client。下例为量子一号 Pro G 夹爪，替换笔记本 IP，并保持 32 帧、同步推理和 `public_v2`。TeleTwin Desktop 使用教程里的 `start_desktop.sh`。

```bash
bash /opt/xr/bot/x2robot_client/share/x2robot_client/scripts/start_ex001.sh \
  --attach \
  --model-address ws://10.198.20.82:8001 \
  --infer-type sync \
  --instruction "local arm teleoperation" \
  --embodiment quanta_x1_pro/gripper-g \
  --return-body '{"car_pose":false,"head_pose":false,"lift":false}' \
  --infer-params '{"action_horizon":32,"control_dt":0.005,"interpolate_multiplier":7,"async_params":{"api_schema":"public_v2","normalization":"provided","algorithm":"sync"}}'
```

## 在 Codex 中操作

先调用 `robot_listen` 并启动机器人端 Client，再调用 `robot_observe`。确认机器人坐标轴后，可以对 Codex 说「左臂沿自身坐标的 X 正向移动 5 毫米，然后查看新画面」。

| 工具 | 行为 |
| --- | --- |
| `robot_listen` | 启动监听，等待官方 Client 连接。 |
| `robot_status` | 查看监听、连接阶段、动作开关和上次发送结果。 |
| `robot_observe` | 返回当前或下一轮的三路相机 JPEG、实测状态和 `observation_id`。 |
| `robot_execute` | 交出一串分块，桥自动应答后续每一帧观测，整串走完返回新的观测和图像。 |
| `robot_step` | 只走一块：用最新的 `observation_id`、`arm` 和数值增量发送一段轨迹。观测只能用于一次动作。 |
| `robot_stop` | 取消待发动作并关闭监听和连接。已下发的轨迹应在机器人端检查，现场停机使用官方 Client 或机器人急停。 |

### 成串动作

`robot_execute` 的每个 step 都是「一块」增量，`chunks` 表示同一增量重复几块。每一块都以它自己那一帧的实测姿态为起点重新起算，所以重复 4 次 `translation_mm=[30,0,0]` 就是沿 X 连续走约 120 mm，中途不回到模型。

```json
{
  "observation_id": "<robot_observe 返回的 ID>",
  "steps": [
    {"arm": "left_ee", "translation_mm": [30, 0, 0], "chunks": 4},
    {"arm": "left_ee", "gripper_delta": 0.5},
    {"arm": "left_ee", "translation_mm": [0, 0, 30], "chunks": 2}
  ],
  "settle_chunks": 1
}
```

- 单次调用上限：16 块、累计 240 mm、累计 60°；`settle_chunks` 最多 4 块（每块 1.1 秒），让最后一帧图像拍摄时机械臂已经停稳。整串最长约 22 秒，仍在 60 秒的工具超时内。
- 每一块的增量仍受 39.2 mm / 11.2° / 0.616 限制；超出会在下发前报错，已下发的块不回滚。中途某块失败（例如夹爪已到限位）会停下整串，并在返回的 `plan.error` 里说明，同时照常返回新的观测供重新规划。
- 返回的 JSON 里 `plan` 记录 `motion_chunks`、`settle_chunks`、`dispatched`、`elapsed_seconds` 和每块的实际下发内容，可直接对照现场。
- `robot_step` 保留给单块动作；`robot_execute` 期间调用 `robot_step` 会被拒绝。

### 图像与速度

回传预览默认 640 px / JPEG 80（`ROBOT26_PREVIEW_PX`、`ROBOT26_PREVIEW_QUALITY`）。前视 768×432 会缩到 640×360，腕部 640×480 保持原尺寸；三路合计约 90 KB，而 768/85 时约 145 KB。图像按面积折算 token，因此 512 px 能把每幅的 token 数再砍一半左右，代价是远处小物体和细缝更难看清。真正贵的是每一轮「看图—思考—下发」，所以先把成串动作做掉，图像压缩只作为次要档位。

`robot_step` 的调用参数示例：

```json
{
  "observation_id": "<robot_observe 返回的 ID>",
  "arm": "left_ee",
  "translation_mm": [5, 0, 0]
}
```

- `arm` 选 `left_ee` 或 `right_ee`。`translation_mm` 为 XYZ 毫米增量，合成长度每次最多 39.2 mm。`rotation_deg` 为 RPY 角度增量，合成长度每次最多 11.2°。
- `gripper_delta` 使用当前夹爪读数的单位，单次变化量最多 0.616。目标截在所选 G/H 型号的夹爪范围内，回复会给出实际采用的增量和目标。三个增量参数均可省略，省略时为零。
- 第 1 帧采用实测姿态，随后用与键盘程序相同的平滑曲线过渡，第 25 到 32 帧保持目标。另一只臂保持该轮的实测姿态和夹爪目标。坐标轴使用 Robot Client 回报的坐标系。
- `delivery=sent` 代表轨迹已交给 WebSocket。用下一轮图像和实测状态确认执行结果。观测中的位置单位是米，RPY 单位是弧度。

同步 Client 在等待回复时不会刷新观测。决策窗口默认 45 秒，窗口结束后控制桥断开该会话。如果 Client 自己更早超时，实际窗口会更短。要继续，在机器人端重新启动推理后获取新的观测。

## 本地联调

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_robot26
```

测试启动模拟机器人，走真实 MCP stdio 和本地 WebSocket。覆盖三路相机、32 帧平滑轨迹、另一臂保持、下一轮观测、重复动作拦截、增量限位，以及成串动作：多块连续应答、每块按新观测重新起算、hold 块、整串限位、机器人中途断开时保留已下发结果。

接口依据 [Wallx API + 推理教程](<docs/赛事资料/Wallx API + 推理教程.pdf>) 的同步协议、Client 启动参数及第五节接入示例。
