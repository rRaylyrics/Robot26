# EX001 MCP

官方 Client 负责连续推理和插值。Phase 2 已验证 SYNC 空载原位切换，持物保持及 RTC 尚未验证。

## Phase 5 比赛策略（待双端验收）

Codex 和 DeepSeek Harness 任选一个作为控制端。开赛前读取 [操作指南](docs/Agent操作指南.md)。新增工具只读本地文件，更新后由下次启动的笔记本 MCP 加载，无需部署 Bridge。

- `ex001_strategy_guide()` 返回同一份指南，适合不能直接访问项目目录的 Harness。
- `ex001_case_policy(demo, case, elapsed_s, signal="review", wrap_s=30)` 根据调用端提供的比赛时间返回 [分项与前提](docs/A榜分项验收.md)、[原子动作证据](docs/VLA能力表.md)、预算阶段和处理建议。历史提示词包含失败案例。调用端负责计时、现场判断、动作与进度保存。

三个 Markdown 文件需随 server 一起保留。修改分项或能力表后，运行 `.venv/Scripts/python.exe -B -c "from server.strategy import catalog; catalog()"` 校验数据结构与分值，无设备访问。

## D 盘工作区

stdio MCP 配置使用以下路径。SSH 配置通过进程环境提供。Wall-X 密钥在每次启动推理时重新读取。不要同时打开两套控制端。

```json
{
  "mcpServers": {
    "ex001": {
      "command": "D:/Robot26-ex001-mcp/.venv/Scripts/python.exe",
      "args": ["D:/Robot26-ex001-mcp/server/ex001_mcp.py"]
    }
  }
}
```

| 环境变量 | 要求 |
|---|---|
| EX001_SSH_HOST、EX001_SSH_PASSWORD | 必填。先核对设备指纹，确保主机已在当前用户的 ~/.ssh/known_hosts 中。SDK 和 VLA 均拒绝未知主机 |
| EX001_SSH_USER | 默认 xr |
| EX001_CONTAINER | 默认 ex001_client-robot_client-1，按现场容器名或 ID 调整 |
| EX001_BRIDGE_HOST、EX001_BRIDGE_PORT | 默认机器人侧 127.0.0.1 和 5810 |
| WALLX_API_KEY | 优先读取项目根目录 .env 的 WALLX_API_KEY，缺失或为空时读取进程环境。其他 .env 变量不会导入 |
| WALLX_ENDPOINT | 默认 wss://maas-api.x2robot.com/v1/vla/wallx，使用赛方授权地址 |

若 MCP 由缺少 `HOME`、`USERPROFILE` 的进程启动，`~/.ssh/known_hosts` 无法解析，连接会以 `Server ... not found in known_hosts` 失败；此时必须显式提供用户目录相关环境变量。

启动前需已有运行中的 Bridge、官方容器、Python 3 和官方脚本。登录账号需能使用 docker exec。server/client_supervisor.py 由 SSH 临时运行，无需安装常驻服务。deploy/install_robot.sh 只用于机器人宿主机重建 Bridge，会重启服务。Phase 2 需要新版 Bridge 和 handoff.py 配套部署。

**密钥边界** 直连方式会将密钥通过 SSH 标准输入送到机器人。官方脚本要求把 api_key 放在 --infer-params 中，容器内有权限查看进程参数的用户或官方脚本日志可能看到它。MCP 不转发脚本输出，也不把密钥写入状态。只在获授权、可信的机器上使用。

## 本地运行日志

MCP 每个进程将调用记录写入部署根目录的 `data/runs/mcp-<UTC时间>-<ID>/events.jsonl`，有图的响应会把帧保存到同目录的 `frames/`。日志目录由 Git 忽略。在 VS Code 打开已注册的 MCP 部署目录即可查看。

- 用 `call_id` 对照 `tool_request` 和 `tool_result` / `tool_error`。动作目标在请求，SDK 的位姿、夹爪、完成步数和错误在返回。图像按工具返回顺序保存，文件名在对应内容块的 `file` 字段。
- 用 `session_id` 查 `vla_state` 和 `vla_error`。记录实际传给官方 Client 的 `embodiment`、状态迁移、退出原因及退出码。Bridge 的 `model=quanta_x1` 来自 SDK 的硬件型号。
- 这里记录 MCP 可见的反馈。官方 Client 内部的逐帧请求、动作块和控制循环没有经 MCP 转发。日志从更新后启动的 MCP 进程开始生成。

## 审核决策与 Wall-X 每轮推理

在 VS Code 打开此分支的工作树。MCP 调用、SDK 实测和决策摘要在 `data/runs/mcp-*/events.jsonl`。调用方在有意义的决策点使用 `ex001_log_decision`，填写目标、可观察的证据、选择的动作、简短依据和验证结果。开始 SDK 动作前可先分配 `motion_id`，结束后用同一个 ID 写结果。VLA 开始后则用 MCP 返回的 `session_id` 关联状态、后续动作和推理录制。Wall-X 的模型循环只产生观测和动作块，Agent 摘要由调用方记录。

推理录制可选。测试时在本分支的笔记本工作树安装依赖，并用同一份工作树运行 MCP 和录制器。录制器通过根目录 `.env` 或环境变量读取真实 `WALLX_API_KEY`。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-trace.txt
.\.venv\Scripts\python.exe -m server.wallx_trace --port 8710
```

在另一个终端建立 SSH 反向转发，使机器人侧的回环端口连接到本机录制器：

```powershell
ssh -N -o ExitOnForwardFailure=yes -R 127.0.0.1:8710:127.0.0.1:8710 xr@10.198.10.21
```

将本分支的 `server/ex001_mcp.py` 注册到 Codex 后，在该 MCP 的启动环境设置 `EX001_WALLX_TRACE_PORT=8710`，沿用原有 SSH 设置。确保官方 Client 容器能够访问机器人宿主机的回环端口。启动推理前先验证转发可达。录制模式每个会话都使用独立路径；正式运行应使用赛方允许的网络方式。

- `data/runs/wallx/<session_id>/<连接ID>/rounds.jsonl` 按 `round` 关联请求与返回，并记录服务端往返时间。可直接在 VS Code 打开对应的 JSON 预览。
- `request-*.msgpack` 和 `response-*.msgpack` 保留原始 WebSocket 消息。JSON 预览替换图像二进制数据为长度与摘要，双臂目标与夹爪数组可以直接读。HTTP 握手和密钥不写入记录。
- 用户侧工具反馈对应机器人实测。模型动作块对应目标，两者可按会话 ID 和时间戳比对。录制器按公开协议转发握手元数据和动作块，遇到录制失败则结束转发。历史未录制的帧无法补录。
- 模拟两轮测试使用 `.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_wallx_trace.py`。先完成 SYNC 真机验证，再评估 RTC 延迟。

## 会话操作

1. 用 ex001_vla_status() 查看本 MCP 实例的会话。IDLE 不能排除其他终端已有 Client。确认没有外部控制者。需要原位接管时，先按下文准备 SDK 任务。
2. ex001_vla_start(instruction, mode="sync", max_duration_s=15) 立即返回 STARTING 和 session_id。模式可选 sync 或 rtc，运行预算大于 0 且不超过 480 秒，从启动脚本算起。固定 EX001 G 夹爪，只返回双臂动作，省略 --home-on-stop。启动前检查超过 15 秒不会再提交启动请求。
3. 查询状态。RUNNING 仅表示脚本已创建，pid 为容器内进程组首进程。elapsed_s 从 MCP 接受请求算起。模型是否已连接、机器人是否在运动、任务是否成功均需另行验证。
4. ex001_vla_stop(session_id) 只接受当前 ID，异步请求 SIGINT，重复请求不重复发信号。轮询至 EXITED 或 CANCELLED。EXITED 记录 reason 和 exit_code。unexpected_exit 表示没有请求停止时进程自行退出，即便退出码为零也不能据此判定任务完成。

| 状态 | 处理 |
|---|---|
| CANCELLED / FAILED | 启动前取消或失败，检查 reason、SSH 主机指纹、容器配置和 Bridge 控制状态 |
| STOPPING | 等待本次进程组退出，不能接管 |
| UNCONFIRMED | 连接丢失、容器锁占用或未确认退出。禁止继续发动作，现场核实进程与机器人状态。确认无人控制且已停稳后再重新初始化 MCP |
| EXITED | 进程组退出。motion_stopped 保持 null，不能据此确认夹持、位姿或底层缓存 |

MCP 每 0.5 秒发送心跳。容器监督器遇到运行超时、输入断开或 4 秒无心跳，会对本次独立进程组发一次 SIGINT。5 秒后进程组仍存在则上报 UNCONFIRMED，继续等待退出，不按名称杀进程。软件停止不替代硬件急停。

## Phase 2 原位切换

笔记本和机器人侧代码需配套升级。容器中常驻的 Bridge 和临时启动的监督器都需要 /opt/xr/runtime/ex001-sdk/bridge/handoff.py。升级时先确认没有正在运行的推理和 SDK 动作。硬件急停优先，禁止以软件停止代替急停。

1. **准备**。若已有 type=5、status=3 的 SDK 任务且末端模式就绪，直接沿用。冷启动时只在确认空载、双臂在零位且周围无障碍时调用 `ex001_prepare_handoff(empty_at_neutral=true)`。只准备一次，不在每次切换时调用。单独跑 Phase 1 仍允许空闲任务启动 VLA，但没有准备好的 SDK 任务时接管会拒绝执行。
2. **运行**。调用 `ex001_vla_start` 并保存 session_id。等待 RUNNING 并确认已进入目标动作。控制器初始化期间仍可能没有动作。官方脚本重新执行 IDLE、INIT、末端推理模式和 START，模型开始出动作后可以改变夹爪开度。
3. **接管**。同一个 MCP 实例调用 `ex001_takeover(session_id)`。运行中会请求 SIGINT，已主动停止也可以调用。要求本次进程组清空、退出码为 0、原因为主动停止或运行预算耗尽。Bridge 检查 SDK 任务、末端模式及双臂反馈，期间不重发目标或重启任务。
4. **确认**。仅在返回 owner=SDK、motion_stopped=true 后使用 SDK 位移和夹爪工具。该字段表示接管时刻通过采样判据，不代表持续静止或抓取成功。检查返回的实测 state 和 peak。7 次采样，间隔至少 70 ms，每臂位姿时间戳须递增且距当前时间小于 250 ms。相对首帧最大容差为 2 mm、0.02 rad、夹爪读数 0.015，观察窗口不超过 2 s。夹爪没有独立的时间戳。阈值是本项目初值。
5. **再次切换**。精细动作结束并确认新的动作条件后重新调用 `ex001_vla_start`。不要手动 release 或 enter。切换期间新的 SDK 写入会被拒绝。持物时重新启动模型可能松爪，须另做验证。

### 控制范围与故障

- 同一容器内的新版 Bridge 和监督器共同持有 /tmp/ex001-vla.lock 的排他锁。SDK 写入覆盖单次命令全程，VLA 覆盖启动到进程组退出。旁路读取图像、位姿和任务状态可用。其他直连 SDK 程序与手动启动的客户端不遵守此互锁，禁止并行操作。
- 监督器在 .owner 文件中记录 VLA、STOPPED 或 FAULT 及会话 ID。STOPPED 先接管再写入。SDK 成功接管后，写入会核对最近会话 ID。保持同一 MCP 进程进行后续精细操作。进程重启后原实例的授权不会自动转移。
- SDK 任务丢失、状态不明或反馈异常时停止操作，先核实实际任务与现场，不能自动回零、释放、复位急停或重放运动。单独重启 MCP 不会清除容器内 FAULT 标记。部署维护只在确认空载和安全停机后进行。
- 现场数据见 [Phase 2 真机记录](docs/Phase2.md)。

## Phase 3 三路观测

在同一 MCP 会话调用 `ex001_observe()`。无需传参。首个文本块和 structured_content 提供同一份 JSON，后面按 head、left_wrist、right_wrist 排列，每张图前有名称。图像为 JPEG，不把 Base64 复制进状态文本。

| 返回字段 | 含义 |
|---|---|
| stream / seq | 缓存实例和组序号。同一实例内可判断是否更新，连续快读可能读到相同组 |
| state.arms / state.grippers | SDK 实测的两臂位置、四元数、RPY、坐标系及夹爪开度。夹爪没有独立时间戳 |
| cameras / camera_order | 设备帧名、图像时间戳、字节数和顺序。两个腕部设备可能都报告 camera_frame，视角由 SDK 接口区分 |
| skew_ms | 三张图和两臂时间戳最大差值。分次读取，不保证硬件同步 |
| age_at_send_ms / request_ms | 最早传感器时间戳至机器人发送前的年龄，以及笔记本发出请求至收完响应的耗时。两者可能重叠，尚未包含 Agent 后续处理 |
| age_upper_bound_ms | 上述两值之和，作为到达笔记本时的保守估计。传输变慢时应重新观察 |
| owner / vla | 采样时机器人侧控制权标记，以及返回时本 MCP 实例的 VLA 状态。不能据此判断机械臂已经停稳 |

首次调用通过独立 SSH 通道在容器临时运行 server/sampler.py，复用已部署的 Phase 2 SDK 读取代码。采集线程目标 5 Hz，只在内存保留最近一个完整组，按需传图，不落盘。连续 30 秒无人读取会退出，下次自动拉起。控制权在采样中变化、组内偏差超过 150 ms、图像不完整或传感器数据在发送前超过 500 ms 时不会作为正常组发出。等待约 2 秒仍没有可用组则报错。连接异常只重试观测，不操作运动会话。

2026-12-12 SYNC 真机短测使用 fold the towel，VLA 运行约 12 秒。21 组观测属于同一缓存实例，三路各 21 个不同 JPEG，五路时间戳分别严格递增。最大组内时间差 59.99 ms，最早数据在发送前最大年龄 241.63 ms。相对第一组，左、右臂最大实测位移分别为 206.9 和 207.9 mm。抽取运动中的一组完整解码，正面 1280×720，左右腕各 640×480。一次请求耗时达到 1156 ms。测试末尾定时停止，退出码 0，未执行接管或松爪。

## 离线验证

在项目根目录使用 Python 3.12 和 PowerShell。最后两项使用 WSL 模拟 Linux 进程。均不访问真机。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_vla.py -v
.\.venv\Scripts\python.exe tests\smoke_stdio.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_observation.py -v
wsl.exe -d Ubuntu-24.04 -- python3 tests/test_supervisor.py -v
wsl.exe -d Ubuntu-24.04 -- python3 tests/test_handoff.py -v
```

## Phase 4 精细控制（已完成空载真机验收）

双臂运动、批量动作与自动观测、按 ID 查询或取消、断线处理及配套版本要求见 [Phase 4 文档](docs/Phase4.md)。无人值守断线恢复已部署至现场 EX001 并通过空载测试。超过恢复窗口时，Agent 须根据 REPLAN 及新观测继续剩余任务。切换前核对实时控制权。
