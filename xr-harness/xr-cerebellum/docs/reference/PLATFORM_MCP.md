# 具身联调平台统一 MCP（三块设计）

具身联调平台有 **两个等价入口**，工具面完全相同：

| 入口 | 说明 |
| --- | --- |
| `POST :5006/mcp`（默认） | **平台自己提供**的 MCP（同进程、同端口、同 TLS）。协议与安全边界见 [历史说明已归档；当前开发规范](../development.md) |
| `platform_mcp.py`（可选） | 独立适配器（stdio 或 8010 HTTP），用于跨机/隔离部署 |

两者共用同一份工具声明（`CORE_TOOL_SPECS`）与执行语义：`/agent-surface`（聚合读）、
`/agent-surface/write`（事务写）、`/control-plane`（控制面）、
`/api/v1/action/run`（预算式运动）。适配器不 import XR-Harness、`motion`、厂商 SDK
或任何硬件服务，因此其他团队可以保留自己的 Harness。

下文描述的是**工具契约**（两个入口一致）；部署与接入步骤见
[历史说明已归档；当前开发规范](../development.md)。

## 设计目标

| 问题 | 旧面（61 工具） | 新面 |
| --- | --- | --- |
| 工具数就是上下文预算 | 12 个重复/失效工具，Agent 反复做无效选择 | **10 个核心工具**（共 10 个；旧 36 个 `xr.*` 与 `rap_<capability>` 动态工具默认都不投递，见 §5.7/§5.8） |
| 「页面上看到的全部状态」 | 连打 10+ 个读口 | `platform_read(sections=...)` **一次** |
| 「改任意配置」 | 申请租约 → 逐域写 → 读回核对 | `platform_write(changes=[...])` **一次**（自动租约、参数级回滚） |
| 「跑一次动作模型拿完整入参出参」 | infer + record 两次 | `motion_run(mode="infer")` **一次**（默认带三路图 + prompt + 状态） |
| 「改了 chunks 再执行」 | 预览 + 确认两次 | `dry_run` 参数吸收在**同一次**调用里 |
| 「VLA 到底想要哪条轨迹？」 | 只能抽一次看运气 | `motion_run(mode="infer", preview_runs=N)`：同一份输入采样 N 次，全返回 + 抖动统计 |
| 「看现在 / 看刚才那 10 秒」 | 逐帧取 or 先录视频 | `look(what="current" / "recent", last_s=10, fps=1)` **一次**（3 路 × 10 帧 = 30 张） |
| RAP 能力 | Agent 完全不可见 | `rap` 通用通道 + 设备能力派生工具 |

三块与工具一一对应：**平台参数设置类** = `platform_read`/`platform_write`/
`platform_control`；**运动执行** = `motion_run`/`motion_action`；**RAP 注册机** =
`rap` + `rap_<capability>`；**看画面** = `look`（当前/回看/抽帧）；
`attachment` 只负责按引用取**单个资产**（某次动作记录、录制包、日志、判定帧）。

## 当前默认 compact 工具：System0、RAP 注册机、运行监控

默认 `/mcp` 实际投递的是聚合工具，不要直接调用未注册的 `platform_read` 名称。
以下示例中的参数对应 `tools/call` 的 `arguments`。

### 注册、选择和切换 Action/VLA

- 新地址用 `platform(op="write", params={"changes":[{"path":"vla.register","value":{"uri":"wss://model.example/action"}}]})`。已注册的匹配连接可以直接复用。新连接在省略 `transport` 时自动探测，探测成功后才保存。已知协议时可指定 `transport`。成功时取 `committed[0].result.backend.id`。
- 已有模型 ID 时用 `motion(op="run", params={"mode":"queue","instruction":"Pick up the cup.","vla_backend":"registered-model","confirm":true})`。回执的 `effective.vla_backend` 是此次任务实际选中的模型。按名称找 ID 时用 `platform(op="read", params={"sections":"vla"})`。
- 当前运行中明确需要切换时，写 `runtime.override`，在同一条 change 中传 `task_id` 和 `value={"vla_backend":"registered-model"}`。已有修订号时同时传对应的 `expected_revision`。平台按该任务绑定的设备验证，新模型在下个控制周期应用。

### 常用调用

| 目的 | 调用 |
| --- | --- |
| 当前运行/选择/健康摘要 | `platform(op="snapshot")` |
| 当前状态和所有相机的当前图像 | `platform(op="snapshot", params={"include_frames":"inline"})` |
| 同时获取现场状态、活动或最近任务、当前图像 | `platform(op="read", params={"sections":"snapshot,run_context,frames","include_frames":"inline"})` |
| 查看某台 RAP 的能力契约、可用状态与调用模板 | `rap(op="describe", params={"runtime":"<runtime-id>","view":"agent"})` |
| RAP 注册机、能力和当前 System0 | `platform(op="read", params={"sections":"registries"})` |
| 切换主 System0 | `platform(op="write", params={"changes":[{"path":"system0.select","value":"x2real-artixon-g-native"}]})` |
| 主从 slave 分配 | `platform(op="control", params={"domain":"system0","operation":"assign","payload":{"slave":{"system0":"x2real-artixon-g-native"}}})` |
| 当前目标只读自测 | `platform(op="control", params={"domain":"system0","operation":"selftest","payload":{"system0":"x2real-artixon-g-native"}})` |
| 统一系统/Action 事件流 | `platform(op="read", params={"sections":"events","task_id":"<run-id>","limit":50})` |
| 原始 VLA/Watcher 日志 | `platform(op="read", params={"sections":"logs","task_id":"<run-id>"})` |
| 运行队列 | `motion(op="run", params={"mode":"queue","instruction":"<明确任务>","cycles":1,"confirm":true})` |
| 只读观察测试 | `motion(op="run", params={"mode":"queue","execution_scheme":"observe","watcher_scheme":"none","instruction":"只读验证","overrides":{"recording":false},"confirm":true})` |
| 停止 | `platform(op="control", params={"domain":"run","operation":"stop"})` |
| 当前 execution 控制预留/停止状态 | `motion(op="action", params={"action":"action_status"})` |
| 实际执行端原生采集/WHEP 诊断 | `platform(op="snapshot")` 的 `cameras.native_media` |
| 现场画面 | `look(what="current")` |

合读的图像是调用时的现场画面。指定 `task_id` 只选择任务上下文。查看任务发生时的画面可用 `look(what="window", since_ms=..., until_ms=...)`。只需要帧标识时使用默认 `refs`，跳过采集用 `none`。预算触发降级时，响应会保留原帧引用或说明裁剪情况。某个分区读取失败时，`partial=true` 和 `failed_sections` 指出受影响的分区，其他分区的结果仍可使用。

`snapshot.system0` 的 `selected` 是主选择，`execution` 才是模型执行从端；两者可不同。
`motion.ownership` 直接给出实际 execution 地址、owner/reservation/holder、停止交接和未确认原因。
平台 `busy=false` 不等于可下发：仍有 reservation、停止交接或 gateway 读取失败时，`motion.ready`
不是 true。`action_status.accepting_actions` 也按这些事实判断；嵌入式无 gateway 的旧读口以
`ownership_known=false` 明确标注，不能拿它替代生产诊断。

`cameras.native_media` 按 execution profile 的真实 `connection.motion_addr` 读取
`environment.description`（Read/Describe，不是写入），每路包含 API/path、encoder、generation、
发布/丢弃计数、`last_error`、`last_stop_reason`、`last_stop_unix_ns`、`stop_count`、ffmpeg stderr。
部分机型不提供 environment.description，此时只报告该媒体诊断不可用，不能因此推断控制不健康。
有 RPC RGB 帧不等于 WHEP path/浏览器可播放；三路实际解码仍需浏览器独立验收。

主 System0 选择和应用主从 slave 不是同一配置：`system0.select` 复用现有 activate 路径；
`system0.assign` 仅转发给同一个 `_system0_save_payload` 主从配置与能力门，忙碌或目标变化时拒绝。
不能用只读输入机冒充执行 slave。
先读回 `snapshot` 的 `selected/execution/health` 再运行；受理后目标冻结，切换后续选择
不得改变正在运行的 run。自测是只读连接/能力检查，不是动作成功证明。

监控用游标增量：`events.since` 是上次事件的墙钟时间戳，不是 0 或条数；
`mail.cursor` 配合 `wait_s` 可长轮询新邮件；`logs` 返回 `offset/size/data`，
下一次用返回 offset 继续读，不能反复把旧日志当新事件。动作回执、任务终态和物理停止
分别核对；MCP 接受 run 不代表运动或任务语义完成。

运行选项放 `overrides`；不要把 `task_id`、`recording`、`home_on_stop` 等直接放在 motion
参数顶层，否则 schema 会拒绝。`observe` 不启动 VLA/遥操/回零，故没有 VLA log 文件是正常
情况，系统与 Action 事件仍由 `events` 提供。实测 `rap-unified-20261114-mcp-observe-r55-r1`
已完成“选择 G → 只读 run → run_context/events/logs → Stop terminal=true（72.79ms）”；
System0 从 G→Desktop→G 的读回和 selftest 也已验证。证据 `mcp-system0-switch-r55.json`、
`mcp-system0-selftest-r55.json`、`rap-unified-20261114-mcp-observe-r55-r1-result.json`。

## 安装与启动

平台服务本身不需要 MCP 依赖；给 Agent 暴露 MCP 时在 MCP 运行环境安装可选依赖：

```bash
python3 -m pip install "mcp>=1.27,<2"
```

stdio（Codex、Claude Desktop 等本机 MCP host）：

```bash
python3 cerebellum/platform/platform_mcp.py \
  --url https://127.0.0.1:5006 --insecure --transport stdio --actor agent
```

共享 HTTP MCP：

```bash
python3 cerebellum/platform/platform_mcp.py \
  --url https://127.0.0.1:5006 --insecure \
  --transport streamable-http --host 127.0.0.1 --port 8010 --actor agent
```

FastMCP 端点是 `http://127.0.0.1:8010/mcp`。新增开关：

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `--compat` | 关 | 额外注册旧 60 个工具名（调用即返回迁移提示） |
| `--no-rap-tools` | 关 | 不注册设备派生的 `rap_<capability>` 工具（通用 `rap` 仍可用） |

## 工具契约

公共信封：

* 读：`{ok, as_of_unix_ms, sections, revisions, warnings, refs, truncated, hint}`
* 写：`{ok, changed:[{path,before,after,applies}], revision, committed, warnings, lease}`
* 错误：`{ok:false, code, error, details, retryable}`（code 是稳定机器码）
* `applies` ∈ `now | next_cycle | next_judge | next_run` —— 写成功了不等于立刻生效，
  Agent 必须看这个字段决定下一步（例如 VLA 切换在下一执行周期生效）。

### 1. `platform_read`（一次读全页面可见的一切）

```python
platform_read(sections="overview", detail="summary", include_frames="refs",
              keys="", task_id="", since="", limit=50, offset=0,
              budget_bytes=0, scope="", rap_full=False)
```

| section | 内容（与 WebUI 同源） |
| --- | --- |
| `overview` | 运行状态（`_snapshot` 的 80+ 个 active_*）、当前 Plan/runtime、Action/Watcher/System0 注册摘要、队列与监视告警计数、帧 refs、策略与租约 |
| `frames` | **轻量看现场**：只有帧 + 状态摘要（busy/paused/task_id/当前指令），JSON ~2KB；配 `include_frames="inline"` 即「一次调用看当前现场」（每路相机一块原生图片，不拼图） |
| `actions` | **直驱动作台账**：最近 N 条 `motion_run(action/infer/execute)`（action_id / 指令 / 是否执行 / executed_steps / control_dt_s / 首末命令墙钟）。直驱没有 run 生命周期，这是它唯一的对账面 |
| `settings` | 140 个平台参数：当前生效值 + 类型/取值域/标签/面板/默认值；密钥只回 `set` 与尾号 |
| `params` / `layout` | `/params` 参数注册表、`/page-layout` 分区↔键 |
| `ui` | 页面当前表单值、任务草稿、浏览器偏好影子 |
| `registries` | Action 模型方案（VLA）、Watcher 方案、Monitor 方案、System0、XR-Harness |
| `cards` | 任务卡片摘要（`keys="cards.tc-xxx"` 取单卡全文） |
| `plan` / `runtime` | 指定任务的 Plan 与运行时覆盖（含 reviews）；缺省=活动任务 |
| `events` | `/events` 统一事件流（10 源，`since` 增量） |
| `logs` | 当前 run 的 `vla`/`watch` 原始日志增量 |
| `mail` | 收发两箱（`scope="all"` 取本机全部）；**带 `since=<cursor>` 即订阅**：只回新邮件，`wait_s>0` 时长轮询（有新件立即返回） |
| `tasks` | 任务历史（`offset`/`limit` 分页） |
| `ops` | 运维台：健康、系统监视、上传队列、收尾队列、录制包、遥操状态 |
| `rap` | 已注册 RAP runtime + 能力目录 + 动态工具投递状态 |
| `robot` | 机械臂实时位姿（会打一次 motion RPC，默认不读） |
| `policy` / `lock` | 写策略与当前租约 |

`sections="all"` 返回全部（20 个分区）。`include_frames` 三种口径（**对带帧的分区生效：`overview` / `frames`**），
**先按用途选，别逐帧取**：

| 取值 | 返回 | 什么时候用 |
| --- | --- | --- |
| `refs`（默认） | 帧 id / 时间戳 / `attachment://frame/<stream>/<frame_id>` 句柄 | 只要知道「有没有新帧」，或稍后按需取某一张 |
| `inline` | **每路相机一块 MCP 原生图片**（3 路就 3 张，不拼图）+ 逐帧来源/时间戳 | **看实时现场**：`platform_read(sections="frames", include_frames="inline")`，1 次调用拿到现场 |
| `none` | 不取帧 | 纯配置/状态查询 |

**实测对比**（同一次「看三路画面」）：

| 做法 | 工具调用 | 进上下文的 JSON |
| --- | --- | --- |
| 逐帧：`platform_read(sections="overview")` + `attachment`×3 + 看图×3 | 7 次 | ~0.5MB（overview） |
| 轻量：`platform_read(sections="frames", include_frames="inline")` | **1 次** | **~2KB** + 3 张图 |

> 注意：`budget_bytes` 是给**配置/事件类 JSON** 的体积预算；`inline` 图片按帧体积单独计，
> 不要把两者混用（混用会被判超预算并降级成 `refs`）。

`budget_bytes>0` 时超预算自动降级（图片→refs、历史→更少行）并把降级写进
`warnings`，**从不静默截断**。单个 section 失败只记 warning，不影响其它 section。

### 2. `platform_write`（一次改任意配置）

```python
platform_write(changes=[{"path": "settings.judge_interval_s", "value": 0.5},
                        {"path": "plan.append", "value": "把杯子放回托盘"}],
              task_id="", validate_only=False, expected_revision=None)
```

| path | 语义 |
| --- | --- |
| `settings.<key>` | 平台默认；`settings.<a>.<b>` 点号嵌套；`merge=对象` 浅合并 |
| `ui.prefs.<key>` / `ui.draft` | 浏览器偏好影子 / 任务提交草稿 |
| `vla.upsert` / `vla.delete` / `vla.probe` | Action 模型注册表增删与连通探测 |
| `watcher.select` | 切换判定方案（= 写 `settings.watcher_scheme`） |
| `system0.select` / `activate` / `gripper_reverse` / `reset` | 执行层选择、夹爪方向、仿真重置 |
| `xr.set` / `xr.probe` | XR-Harness 接入 |
| `cards.save` / `import` / `delete` / `validate` | 任务卡片（导入按卡片依赖装机） |
| `runtime.override` | 运行中热切 VLA/Watcher（`applies=next_cycle/next_judge`） |
| `plan.append` / `replace` / `replace_pending` | 运行中热改步骤 |
| `rap.register` / `unregister` / `dynamic_tools` / `refresh` | RAP 投递策略 |
| `grounding.save` | 目标 grounding 标注 |
| `mail.subscribe` / `mail.unsubscribe` / `mail.subscriber_enable` | webhook 推送订阅（URL + 事件过滤 + HMAC 密钥） |

一次调用 = **一个自动租约 + 一次事务**：先做形状/取值预校验（`_sanitize_settings`
等平台原生校验），任一失败**不落盘**；执行中失败则逆序回滚已写的参数级变更，
返回 `rolled_back` 与 `rollback.residual`。`validate_only=true` 只校验。
Agent **不需要**自己 `platform_lock`；真有手工租约需求才用
`platform_control(domain="lock", ...)`。

### 3. `platform_control`（执行/生命周期类操作）

```python
platform_control(domain, operation, payload=None, confirm=False)
```

| domain | operations |
| --- | --- |
| `run` | `stop`（安全通道，免确认）、`pause`、`resume`、`hold`、`terminate`、`takeover`、`cancel-takeover`、`plan`、`runtime` |
| `human` | `verdict`、`assist`、`correction`、`dialog` |
| `ops` | `teleop_start/stop/status`、`hand_eye_*`、`joint_zero`、`gripper_zero`、`shutdown`、`tasks_delete`、`master_follow`、`home_judge_calibrate`、`replay_axis`、`health`、`monitor_*`、`upload_queue`、`finalize_queue`、`recordings` |
| `rap` | 与 `rap` 工具等价（`profiles`/`call`/`state`/`action`…） |
| `policy` / `lock` | Agent 写策略、手工租约 |

运动类操作需要 `confirm=true`；`stop` 永远免确认且不被租约阻塞。

### 4. `motion_run`（两种运动模式，唯一入口）

**A. `mode="queue"` —— 全自主队列执行（Agent 与平台解耦）**

```python
motion_run(mode="queue", plan=["拿起杯子", "放进托盘"], card_id="tc-...",
           cycles=2, overrides={}, wait_s=0, confirm=True)
```

平台按卡片（省略=平台运行默认配置）自动搭配 Action 方案、Watcher 判定、邮件通知。
`cycles` 是**本次 run** 的控制周期预算（1–2000）；旧版显式 `rounds=N` 会安全归一为
同一个 `cycles`，与 `overrides.cycles` 同时出现时必须一致，非整数/越界/冲突直接拒绝
且不发车。省略则沿用平台默认，不要为一次预算去改全局 settings。回执
`effective.cycles` 就是实际交给 worker 的预算；Human Watcher 的
`effective.watcher_backend` 为 `null`（没有模型后端）。

**发车即返回，不等跑完**（2026-10-26 起）：队列是平台自主执行，MCP 只负责「受理 +
确认执行链起来了」，收到 `accepted:true` / `started:true`（或 `startup_state:"starting"`）
就返回，回执里带：

```json
{
  "ok": true, "accepted": true, "started": true, "startup_state": null,
  "task_id": "run-…",
  "effective": {"execution_scheme": "model", "watcher_scheme": "human",
                "watcher_backend": null, "cycles": 2, "run_mode": "joint",
                "instruction": "…"},
  "subscription": {"mode": "cursor", "cursor": 124,
                   "next": "platform_read(sections=\"mail\", task_id=\"run-…\", since=\"124\", wait_s=25)"},
  "observe": {
    "mail":   "platform_read(sections=\"mail\", task_id=\"run-…\")",
    "events": "platform_read(sections=\"events\", task_id=\"run-…\")",
    "status": "platform_read(sections=\"runtime\", task_id=\"run-…\")",
    "stop":   "platform_control(domain=\"run\", operation=\"stop\")"
  },
  "note": "队列已交给平台自主执行：Watcher 判定 + 邮件通知在后端进行，本调用不再等待终局。"
}
```

回执里的 `subscription` 就是「结果怎么收」：有 webhook 订阅则 `mode:"webhook"`（附订阅者与
兜底 cursor），否则 `mode:"cursor"` 并直接给出 `since=\<cursor>\` 的订阅调用——发车那一刻的
outbox 位置，从这里读只会拿到本次 run 的事件。

为什么不等：平台自主运行 + 邮件是结果主通道，阻塞等待只会占住 Agent 的调用、还拿不到
中间状态。要追踪过程用 `observe.events`，要结果用 `observe.mail`；确实需要同步等终局
的脚本才传 `wait_s>0`（返回里会带 `waited:true` 与 `terminal`）。

`started:false` 表示受理了但执行链没起来（回执带 `error`），这时 `ok:false`，不要当成功。

运行中想热改：`platform_write([{"path":"plan.append",...}])`；换判定：
`platform_write([{"path":"runtime.override","value":{"watcher":{...}}}])`；停：
`platform_control("run","stop")`。未带 `confirm=true` 时只回预览、**不发车**。

**B. `mode="action"` / `"infer"` / `"execute"` —— Agent 直接指挥动作模型**

```python
# 1) 只推理：拿完整入参 + 模型输出（绝不动机械臂）
motion_run(mode="infer", instruction="拿起红色杯子", execute=False)

# 1b) 并行预演：同一份当前信息让 VLA 推理 3 次，3 份 chunks 全部返回（默认 1 次）
motion_run(mode="infer", instruction="拿起红色杯子", execute=False, preview_runs=3)

# 2) 执行预算：每轮「观测→推理→执行」，返回每轮完整输入输出
motion_run(mode="action", instruction="拿起红色杯子", rounds=5, confirm=True,
           collect=["chunks", "frames_input", "frames_after", "pose_end", "timing"])

# 3) 把 Agent 改过的 chunks 发回去执行（同一调用里先看 diff 再执行）
motion_run(mode="execute", action_id="act-...", chunks=[[...]*14],
           dry_run=True)                      # 预览 + diff
motion_run(mode="execute", action_id="act-...", chunks=[[...]*14], confirm=True)
```

`mode="infer"`（或 `execute=False`）返回一次推理的**完整入包**：

```json
{
  "executed": false,
  "rounds": [{
    "index": 0,
    "action_id": "act-…",
    "prompt": {"instruction": "拿起红色杯子", "task": null, "prompt_variant": "…"},
    "inputs": {
      "views": {"camera_front": {"frame_id": "…", "t_frame_unix_ms": 1793…, "sha256": "…"}},
      "state": {"normalized": {...}, "raw": {...}, "t_state_unix_ms": 1793…},
      "observation_id": "obs-…"
    },
    "outputs": {
      "actions": [[0.31, -0.12, 0.25, 0.0, 0.0, 0.02, 0.5, …]],
      "action_count": 32,
      "layout": "left_xyz_rpy_gripper,right_xyz_rpy_gripper",
      "angle_unit": "rad",
      "actions_sha256": "…"
    },
    "timing": {"latency_ms": 86.2}
  }],
  "next": "改 chunks 重执行：motion_run(mode=\"execute\", action_id=..., chunks=..., confirm=true)"
}
```

`executed=true` 时每轮额外带 `execution`（结果/耗时），`pose_end`、`frames_after`
按 `collect` 裁剪。`collect=["chunks","timing"]` 就是「只回结束提示」的形态。

闭环驱动的默认形态（2026-10-26 现场评估后收紧）：**每轮 1 次调用**。

* `mode="action"` 未显式给 `collect` 时默认 `["timing","frames_after","pose_end","state","warnings"]`
  —— 不回收每轮 ~8KB 的 `chunks`（闭环用不上；要看/改模型输出用 `mode="infer"` 或显式
  `collect=["chunks", ...]`）。
* `return_images="inline"`（默认）现在对 `frames_after` 生效：执行后三路画面直接作为
  **MCP 原生图片块**返回，不必再调一次 `platform_read(sections="frames")`（此前 25 轮
  里白花 15 次调用）。
* `execution` 回显**有效** `control_dt_s`/`interpolation`（0 表示用默认，落地 0.01s），
  便于审计轨迹时长/速度。
* `contact`：**抓夹级接触判定**（2026-10-26，只回报不动机械臂）——
  `verdict ∈ grasped | empty | blocked | free | unknown`，逐爪给
  `commanded/actual/effort/residual_rad/effort_ratio/wrench_delta_n/judged/reasons`。
  判据来自真机标定：**开度优先**（合拢到 <0.10 → `empty`；停在半开且有电机负荷 →
  `grasped`；想合拢但残余 >0.08 → `blocked`），effort/wrench 只做旁证
  （实测悬空时 effort 与开度负相关、静止 wrench 有 19–33N 偏置）。
  阈值可用 `CEREBELLUM_CONTACT_*` 覆盖；基线用
  `motion_action(action="gripper_baseline")` 采（只读不动机器人）。

纪律：

* **不自动执行时（`mode="infer"` / `execute=false`）**：不执行——Agent 要拿 chunks
  自己改，就没有「第 2 轮」可言。`preview_runs`（= `rounds`，**默认 1**，上限 8）表示
  **并行预演次数**：同一份当前信息（同一批图 / 同一份状态 / 同一句 prompt，
  `observation_id` 相同）让 VLA 推理 N 次。返回里 `runs[]` 是 N 份完整记录（各带
  `action_id`/chunks/sha256/timing），`inputs`/`prompt`/`observation_id` 只报一次；
  `variants[]` 给每份相对基准样本的 `rows_delta`/首末行最大偏差，跨样本 `summary`
  给 `sha_identical` 与 `per_step_stdev_median/p95`（逐时间步跨样本标准差）——
  这就是「预演」：看清哪段是稳定共识、哪段是采样抖动，再决定直接用 / 改 / 重采。
* **图片默认内联返回**（2026-10-26 定调）：`inputs.views[*].inline_base64` 在 MCP
  层被转成每路一个原生图片块（几路相机几张图，N 份预演共用同一批图只出一份），
  JSON 里保留 `frame_id`/`t_frame_unix_ms`/`sha256`。Agent 显式传
  `return_images="refs"`（只要句柄）或 `"none"`（完全不要图）时才不返回像素；
  三路总量超过 4 MB 会自动降级为 refs 并在 `warnings` 里说明。
* `chunks` 是**绝对末端位姿轨迹**，按 `control_dt_s` 直接下发，**不**先对齐当前
  位姿；响应恒带 `semantics_warning` 提醒。
* 预算执行期间持一次 run 闸，每轮之间检查 stop/pause/hold/takeover 哨兵，提前
  终止并回 `stopped_reason`。
* 推理失败（`inference_failed`）≠ 运动失败（`motion_failed`）：前者保证没有任何
  动作被执行。
* 一个 run 在跑时独立的动作执行会 409（先停/接管，或改用 queue 模式）。

### 5. `motion_action`（RAP 原子机械动作）

```python
motion_action(action, params={}, dry_run=False, confirm=False)
```

`home`（主从四臂回零，默认 `duration_s=4.0`）、`grippers`（双侧夹爪）、
`stop`（安全停，免确认；默认只回 `pending`，传 `params={"wait_s": N}` 则同步等软停
加固落地并回真实 `ok/elapsed_ms`）、`pause`/`cancel`（需 `action_id`）、
`action_status`（**两种形态**：带 `action_id`/`request_id` → 走 RAP
`GetActionStatus` 查那一批轨迹的 status/executed_sequence/executed_steps；
**不带 id → 零参数查「当前动作槽」**（2026-10-27）：回 `busy` / `accepting_actions` /
`active_task_id` / `active_plan_step`，纯读平台内存态、不发 RPC，用来回答
「现在能不能再下发一条」——有任务在飞时独立动作执行会 409）、

`POST /api/v1/runs/<run_id>/stop` 使用同一停止实现：不带 `wait_s` 时只表示停止受理，返回
`pending`；带 `wait_s` 时在冻结的任务/设备/owner 范围内等待设备停止、idle 和旧流终态，
返回 `terminal` 与分阶段实测耗时。过期作用域不重新解析当前选择，不得把请求 200、任务退出或
设备 ACK 单独当成停止完成证明。

`record_start`/`record_stop`/`record_status`（设备侧录像）、
`calibrate_gripper_zero`（压止点，会夹碎爪内物体）、`joint_zero`、
`set_trajectory_targets`（原始 RAP targets）。

语义动作走 `rap` 域 `action`：先按设备 `Describe` 判「有没有这项能力」，有才拼
`targets` 下发（与 `/run` 共用 run 闸）；没有声明（如 `return_home`）就返回
`capability_unavailable` **且不发任何 RPC**，不会盲发。

### 5.5 `look`（看画面）

```python
look(what="current")                                     # 当前三路各 1 帧（默认）
look(what="recent", last_s=10, fps=1)                    # 最近 10 秒、每秒 1 帧 → 3 路 × ~11 帧
look(what="window", since_ms=1793031375315, until_ms=1793031383315, fps=0.5)
look(what="minutes", last_s=300)                         # 最近 5 分钟低帧率缩略（0.2fps）
look(what="recent", last_s=6, fps=2, streams="camera_front,camera_left", max_frames=12)
```

`streams` 接受历史别名（入口统一归一到 `camera_front/left/right`）；`current` /
`recent` / `window` 的元数据、refs 和 inline 图片都只返回所选相机，并使用同一套
规范 `stream_id`，因此可直接用返回的 ref 回取。

| 参数 | 含义 |
|---|---|
| `what` | `current`（默认）| `recent`（最近 N 秒）| `window`（`since_ms`~`until_ms` 绝对区间）| `minutes`（低帧率缩略） |
| `last_s` | recent/minutes 回看秒数（默认 10；minutes 默认 300） |
| `since_ms` / `until_ms` | window 的起止（机器绝对毫秒；until 缺省=现在） |
| `fps` | 目标抽帧率（最近的帧按时间**最近邻**取样；缺省 1，minutes 缺省 0.2） |
| `streams` | 逗号分隔 stream_id（`camera_front` / `camera_left` / `camera_right`）；缺省全部 |
| `max_frames` | 每路历史样本上限（默认 12，最大 120）。采样数超过上限时，选样时刻均匀分布在请求窗口中。 |
| `return_images` | `inline`（默认，每帧一个原生图片块）| `refs` | `none` |

返回 `sections.frames`：`frames[]`（`stream_id` / `t_ms` / `frame_id` / `timestamp_source` /
`observation_id` / `ref`）、`window`（实际区间与目标帧率）、`cached`（帧环状态：
`entries` / `span_s` / `hz` / `window_s` / `bytes` / `errors`），查不到时给
`missing_reason`。像素以 MCP 原生图片块返回，JSON 里不含 base64。

**回看缓存池**（三路 H.264 码流池 + 关键帧索引，2026-10-27 取代 JPEG 帧环）：

| 平台设置 | 默认 | 带 | 说明 |
|---|---|---|---|
| `frame_ring_window_s` | **900**（15 分钟） | 30–3600 | look 能回查多久 |
| `frame_ring_max_mb` | **1024**（1G） | 64–8192 | 内存上限；与时间窗先到先管 |
| `frame_ring_hz` | 30 | 0.2–30 | **只影响没有 H.264 时的 JPEG 回退池**；H.264 池存每一帧 |

后台常驻订阅三路 WHEP（与录制解耦，24×7 开着），收包直接进池、不解码——三路合计
实测 **0.69 MB/s**，1G ≈ 24 分钟，15 分钟窗口约用 540 MB。**改设置立刻生效、不用
重启**（每次取帧按当前设置热配）；甩掉时以关键帧为边界淘汰，池子开头永远可解，
`stats.orphan_packets` 恒为 0。

> **配在哪里**：这三个键只在「平台设置」页的**回看缓存**面板改（页面上有数字框，
> 带取值范围与说明）。卡片标题和 AI 优化使用「设置 → 模型」中 XR Brain 的当前默认模型。
> 平台设置页的键面由 `GET /platform-settings` 下发
> （`param_registry.PLATFORM_SETTINGS_PANELS` 是单一声明源），Agent/CLI 不必猜控件形态。
>
> **Agent 改动会实时推到页面**（2026-10-27）：`platform_write` 成功落盘后记一条
> 公告（`POST /agent-surface/write` → `agent_announce`），页面每 2 s 拉
> `GET /agent-announcements?since=<cursor>`，在右上角弹吐司「Agent 把录制视频
> 从 开 改成了 关」；同时按「控制台行为 → 设置实时联动」开关决定是否把改动
> 同步进本机表单草稿（开 = 同步并提示，关 = 只提示不动草稿）。
> 写回执里带 `announced` / `announcement_cursor`，Agent 能确认页面会收到提示。
> 气泡**悬停即停表**（移开后从剩余时间继续，不会重新数一遍）；顶栏「平台设置」
> 右侧的铃铛是消息中心，点开展示按天分组的历史（进程内环形保留最近 500 条，
> 页面也能往回翻 200 条）。
>
> **按类型的通知开关**（平台设置 → 控制台行为）：`notify_mcp` 管 MCP 这一类，
> 未来新增来源（任务事件、判定、邮箱…）各加一个 `notify_<type>`，**不用动老键**。
> 关掉 = 不弹吐司、不记未读，但**历史照记**（静默不等于抹掉痕迹，铃铛里仍可回溯）。
> `notify_style` 是吐司皮肤：`follow`（跟随平台主题；平台当前只有亮色主题，故
> 解析为亮色）/ `light` / `dark`。
>
> **判定模型（`vlm_*`）不在这里**（2026-10-27 用户定调）：那是每个 Watcher 方案
> 自己决定用不用、要用就自己填的东西，在发车表单「Watcher 方案 → 判定模型接入」
> 或任务卡片里配。平台默认密钥通道仍在（服务端机密侧文件），只是设置页不再开
> 一块重复它的入口。
>
> **「System 0 设备自检」也已下线**（同日）：链路/状态流/观测在「System 0 执行层」
> 面板里有更细的入口（每台机「详情」弹窗给状态订阅逐流 + 读取一次、主从下拉带
> 能力匹配缺项、刷新平台接口重取 Describe）。服务端 `POST /system0/selftest`
> 保留给 Agent 脚本化诊断（`platform_control(domain="system0", operation="selftest")`）。

Agent 侧想先看水位再取帧，读 `platform_read(sections="ops")` 的 `look_ring`：
`running` / `ready_streams` / `mb` / `max_mb` / `window_s` / `span_s` /
`oldest_unix_ms` / `orphan_packets` / `decode_errors`。
平台刚启动时缓存是空的，`look(what="recent")` 会如实回 `missing_reason`。

### 5.6 `cards`（任务卡片一个入口）

```python
cards(op="list", query="纸巾")                  # 列表（query/tags/card_type/purpose/limit）
cards(op="get", card_id="tc-…")                # 读全文
cards(op="validate", card={...})               # 只校验不落盘
cards(op="save", card={...})                   # 新建/更新
cards(op="delete", card_id="tc-…")
cards(op="dispatch", card_id="tc-…")           # 派发（默认等数采员确认）
cards(op="dispatch", card_id="tc-…", auto_execute=True, instructions=["…"])
cards(op="dispatch_list") / cards(op="dispatch_get", dispatch_id="…")
cards(op="dispatch_execute", dispatch_id="…", confirm=True)   # 起任务，需确认
cards(op="dispatch_cancel", dispatch_id="…")
```

以前卡片操作散在 `platform_read(sections="cards")` / `platform_write(cards.*)` /
`platform_control(domain="cards")` 三处，Agent 要自己拼；现在一个入口、10 个 op。
**最快路径**仍是「按某张卡配置直接跑一趟」：`motion_run(mode="queue", card_id="tc-…", plan=[…])`。

### 5.7 旧 `xr.*` 工具面已下线（2026-10-27）

工具面从 **50 → 14**（9 核心 + 5 `rap_*` 动态）。旧的 36 个 `xr.*` 不再出现在
`tools/list` 里；调用会得到带替代方案的报错：

```json
{"ok": false, "code": "unknown_tool",
 "error": "未知工具：xr.robot.state（旧 xr.* 已下线，请用 platform_read/platform_write/
           platform_control/motion_run/look/pipeline；需要临时恢复设 CEREBELLUM_MCP_LEGACY_TOOLS=1）"}
```

**迁移表**（一个都不丢）：

| 旧工具 | 现在怎么做 |
|---|---|
| `xr.robot.state` / `xr.system0.status` / `xr.robot.tasks` | `platform_read(sections="robot")`、`sections="registries"`、`sections="tasks"` |
| `xr.robot.stop/pause/resume/terminate` | `motion_action(action="stop")`；暂停/恢复走 `platform_control(domain="run", operation="pause"/"resume")` |
| `xr.run.*`（create/get/patch/observe/pause/resume/stop/terminate） | `motion_run(mode="queue")` 发车 + `platform_read(sections="runtime"/"plan")` + `platform_control(domain="run")` |
| `xr.task.run` | `motion_run(mode="queue", plan=[...])` |
| `xr.robot.observe` | **`look(what="current")`**（原生图片块，不再是 base64 文本） |
| `xr.mail.list` | `platform_read(sections="mail")`（带 `since`/`wait_s` 即订阅长轮询） |
| `xr.vla.list` / `xr.watcher.list` / `xr.capabilities.list` / `xr.config.get` | `platform_read(sections="registries"/"settings")` |
| `xr.config.patch` | `platform_write(changes=[...])` |
| `xr.memory.write` | **`platform_write(changes=[{"path":"memory.long","value":{"scope":…,"text":…}}])`** |
| `xr.memory.read` | **`platform_read(sections="memory", keys="<scope>")`** |
| `xr.card.*`（list/search/resolve/create/update/validate） | `platform_read(sections="cards")` / `platform_write([{"path":"cards.save"/"cards.delete"/"cards.validate"}])` |
| `xr.card.dispatch*` | `platform_control(domain="cards", operation="dispatch"/…)` 或 `motion_run(mode="queue", card_id=…)` |

临时恢复旧面：`CEREBELLUM_MCP_LEGACY_TOOLS=1`（重启平台后 36 个旧名重新出现）。

### 5.6 `pipeline`（一条命令编排多步）

需要多个不同工具或时间窗时，可将一次直接调用的工具名和参数分别放入 `tool` 和 `arguments`。步骤按顺序执行，每一步都受当前授权约束。可编排的核心工具见 `steps.items.properties.tool.enum`，包括 `platform`、`look`、`motion`、`rap`。设备能力使用其 `rap` 调用模板。下面一次取得最近任务和最近三秒的前视图像。

```json
{
  "steps": [
    {"tool": "platform", "arguments": {"op": "run_context"}},
    {"tool": "look", "arguments": {"what": "recent", "streams": "camera_front", "last_s": 3, "fps": 1}}
  ],
  "collect_images": 3
}
```

| 参数 | 含义 |
|---|---|
| `steps` | 1–20 步，优先用 `{tool,arguments}`。可用 `when` 设置条件，`on_error` 指定失败处理。`$1.path` 引用第一步的结果。旧的 `{op,...}` 形式继续支持。 |
| `confirm` | 脚本里**真会驱动机器人**的步骤（`motion_run` 非 infer/dry_run、`motion_action` 非 stop）必须整条确认，或各自带 `confirm=true` |
| `on_error` | `abort`（默认，遇错停止）/ `continue`（继续跑后续步骤，失败步骤也记进 trace） |
| `collect_images` | 最多返回几张图（默认 6，0 = 不要像素，上限 24） |
| `include_steps` | `trace` 里是否带每步完整 output（默认 true；设 false 只看 ok/latency） |

返回 `{ok, steps_total, steps_completed, steps_failed, steps_skipped, elapsed_ms,
trace[{index,op,ok,skipped,error,latency_ms,output}], images_returned, next}`，
图片块位于响应正文前面。每步的 `image_offset` 和 `image_count` 标记该步的图片范围，帧行的 `image_index` 从 0 起对应本次响应的图片块。`$1.ok` 之类引用不存在时该步直接报错（不会把 None
传下去执行动作）。

**实测**：`look → 预演 2 次 → look` 三步一次调用 **580 ms**，返回 5 张图 + 每步
latency + 2 份预演 chunks，全程未动机械臂（不含动作步骤，无需 confirm）。

### 5.9 读面瘦身与入口校验（2026-10-27）

Agent 读面做过一轮**实测驱动的瘦身**——不是"感觉慢"，而是逐分区量出体积后
砍掉历史垃圾、并把三个一直静默失效的开关修好：

| 项 | 之前 | 现在 |
|---|---|---|
| `sections="overview"` | 52 KB（`ops` 21KB + `tasks` 9KB + `ui_config` 8.6KB） | **21 KB** |
| `sections="mail"`（默认 limit=50） | 218 KB / 120 封 | **13 KB**，并回 `dropped` 计数 |
| `tools/list` | 每次重建，~100 ms | 默认关闭动态工具时仅读取投递配置，跳过设备发现 |
| `GET ?rap_full=true` | 被静默忽略，永远拿 summary | 真的回完整目录（43 能力） |

具体纪律：

* **overview 是摘要**。`ops.finalize_queue` / `ops.upload_queue` 只回计数不回
  `items`；`recordings` 只回总数 + 最近一条；`tasks.recent` 只留 3 条；
  `ui_config` 不再内联整份 `settings`/`config`（那是 `sections="settings"`
  的活）。要看明细请显式取对应分区（`ops`/`tasks`/`ui`），它们有分页。
* **mail 有默认条数上限**。`platform_read(sections="mail", limit=N)` 只回最近
  N 条并给出 `dropped={"out": M}` 与"更早的用 since 增量拉"的提示——不再
  默认拖 120 封历史。`since=` 增量订阅语义完全不变。
* **`rap(op="state"/"obs")` 在本机先校验能力名**。平台自己存着每台机的能力
  清单，拼错的 `capability`（如 `get_state`，正确是 `state`）现在直接
  **400 + 「没在这台 RAP 机上声明」**，不再发 RPC 换回一个 502 + gRPC 堆栈
  （那看起来像平台挂了，实际只是名字错）。清单取不到时放行，不把"查不到"
  当"不存在"。
* **GET query 的布尔是字符串**。`rap_full` / `registries_full` 曾用
  `is True` 判定，在 GET 路径上永远为假——统一走 `_truthy()`。

顺带修掉一类**静默失败**：`platform_write` / `POST /settings` 现在对**未知
配置键**直接 400 并给最接近的合法键建议。之前一个键若没有任何清洗分支，
是安静丢弃、调用方拿到 `ok: true`——Agent 以为改了配置，实际什么都没发生
（`auto_upload` / `monitor_*` / `frame_ring_*` 都踩过）。「本次不覆盖」的
两种既定写法（`None` / `""`）、退役字段、以及有意的按方案丢弃仍在白名单内，
不误伤。同一轮还扫出 6 个 `settings=True` 却**从来没有清洗分支**的键
（`grounding_prompt` / `grounding_threshold` / `mail_identity_addr` /
`mail_identity_name` / `takeover_parallel_reason` / `window_s`）——它们
声明可存平台默认、消费侧也确实在读，但保存永远 no-op，现已补上分支并加测试。

### 5.8 `rap_<capability>` 动态工具默认不投递（2026-10-27）

语义动作（回零/夹爪/暂停/取消/录像/夹爪零点）统一走 `motion_action`，能力逃生通道走
`rap(op="call")`——两者都已是核心工具。再挂 5~8 个 `rap_<capability>` 只会让 Agent 在
「同一个动作两条路」之间犹豫，所以**默认 `enabled=false`**：

```python
# 打开（需要时）：把设备能力重新派生为工具
platform_control(domain="rap", operation="registry",
                 payload={"enabled": True, "dynamic_tool_limit": 8})
```

工具面因此稳定在 **10 个**：
`platform_read` `platform_write` `platform_control` `motion_run` `motion_action`
`rap` `cards` `pipeline` `look` `attachment`。

### 6. `rap`（注册机 + 能力转发）

```python
rap(op="profiles")                       # 已注册 runtime + 能力目录 + 投递状态
rap(op="describe", params={"runtime": "desk"})   # 原始 Describe
rap(op="describe", params={"runtime": "desk", "view": "agent"})   # 每个实例的契约与调用模板
rap(op="status")                         # healthy/busy/逐能力 availability
rap(op="state", params={"targets": [{"instance_id": "slave_left", "capability": "state"}]})
rap(op="obs", params={"targets": [...]})  # 帧默认只回引用
rap(op="call", params={"targets": [{"instance_id": "slave_left",
                                        "capability": "follow_trajectory",
                                        "action": {"steps": [[...]]}}]})   # 默认 dry_run
rap(op="call", params={..., "confirm": True})   # 真执行
rap(op="register", params={"deny_capabilities": ["calibrate_gripper_zero"]})
rap(op="dynamic_tools", params={"dynamic_tool_limit": 4})
rap(op="refresh")                        # 重新 Describe 并 diff
```

Agent 视图按 `instance_id` 和能力列出运行时声明的输入、输出和执行语义。`call_template` 可直接用作 MCP 调用的起点，写操作模板默认 `dry_run=true`。RAP v3 读选项放在 `arguments.params.options`，`template_inputs` 给出对应 schema 与必填字段；一次多目标读取共用一份选项。可用性以返回的状态和原因为准。同名能力分布于多个实例时，按目标实例选择参数。

**动态工具**：启动时（以及 `rap(refresh)` 后重建）按设备 `Describe` 派生
`rap_<capability>` 工具，规则是「kind=action、非 simulated、未被 deny、命中
allow_profiles」，硬上限 `dynamic_tool_limit`（默认 8，稳定排序截断，超出列入
`not_exposed`）。运行时不可用时工具仍在，但调用返回 `rap_unavailable`，不会伪造成功。

**同一台设备注册成多条 runtime 时按工具名去重**：现场常见「手选一条 + 自动发现一条」
（`dual-arm-master-slave` 与 `rap-xxxx` 指向同一 `motion_addr`），能力清单完全相同。
投递只保留 **selected runtime** 的那一份，其余记为
`not_exposed[].reason="duplicate_capability"` —— 否则同名工具会冲突，还会白占
`dynamic_tool_limit` 配额，把真正不同的能力挤成「超出上限」。

平台内置 `/mcp` 在动态工具关闭或投递上限为零时直接列出基础工具。启用投递后，首次列出会等待设备 Describe，并发列举共享能力目录。独立适配器启动时通过 `CEREBELLUM_MCP_RAP_WAIT_S` 设置连接平台的重试预算（默认 15 秒）。默认配置提供五个基础工具，包含通用 `rap` 入口。

投递策略存在 `<data_root>/rap_capabilities.json`：

```json
{"schema_version": 1, "enabled": true, "dynamic_tool_limit": 8,
 "allow_profiles": [], "deny_capabilities": [], "runtimes": {}}
```

### 7. `attachment`（按引用取二进制）

```python
attachment(ref="attachment://frame/camera_front/<frame_id>", format="meta")
attachment(ref="act:<action_id>", format="meta")      # 一次推理的完整记录
attachment(ref="rec:<task_id>/manifest", format="meta")
attachment(ref="log:<task_id>/vla", format="json")
attachment(ref="judge:<task_id>/0007/front", format="meta")
```

图片类 `format`（`jpeg`/`png`）返回 **MCP 原生 `ImageContent`**：host 直接内联渲染，
不需要「解码 base64 → 落盘 → 再读一张图」。其余 `format` 返回 JSON 元数据。

普通 `frame_id` 会精确解析到观测缓存 / 有界回看历史中的同一帧；已过期或从未存在时
返回 `frame_not_found` / `frame_expired`，**不会**回退成该路最新帧。确实要最新帧时
显式用 `attachment://frame/<stream_id>/latest`。

分工（别用 attachment 取实时现场）：

| 要看的是 | 用什么 |
| --- | --- |
| 此刻三路实时画面 | `platform_read(sections="frames", include_frames="inline")` —— 1 次调用（每路一块原生图片） |
| 某一帧的原图/像素 | `attachment(ref="attachment://frame/<stream>/<frame_id>", format="jpeg")` |
| 某次推理用过的输入帧 | `attachment(ref="act:<action_id>")` 拿到记录，再取其中的帧 |
| 录制包里的帧/视频 | `attachment(ref="rec:<task_id>/<asset>")` |
| 判定帧 | `attachment(ref="judge:<task_id>/<seq>/<cam>")` |

## 热观察与安全边界

* 读面永不取租约、永不发车；`stop` 与读工具不被任何租约阻塞。
* 写工具自动申请/释放租约；`agent_mutations_locked` 策略开启时模型 actor 一律 423，
  不要尝试绕过。
* 密钥在平台侧与适配器侧各脱敏一次（`api_key`/`password`/`token`/`secret`），回显只有
  `set` 与尾号；锁 token 默认不出适配器，只有显式 acquire 才返回给调用者。
* `authority_epoch` / `expected_revision` 语义不变：运行中的动作/判定写入仍带
  `expected_revision`；过期结果记录为 `stale_event`。

## 旧面 → 新调用迁移表

旧工具名在 `--compat` 下仍可被调用，但只会返回迁移提示（`code="migrated"`）。

| 旧工具 | 新调用 |
| --- | --- |
| `platform_snapshot` / `ui_snapshot` | `platform_read(sections="all")` |
| `platform_state` / `platform_run_status` | `platform_read(sections="overview")` |
| `platform_config` / `platform_settings_get` | `platform_read(sections="settings")` |
| `platform_params` / `platform_page_layout` | `platform_read(sections="params"/"layout")` |
| `platform_ui_config` / `platform_ui_prefs_get` / `platform_plan_draft_get` | `platform_read(sections="ui")` |
| `platform_tasks` | `platform_read(sections="tasks")` |
| `platform_watcher_list` / `platform_vla_list` / `platform_system0_get` / `platform_xr_harness_get` | `platform_read(sections="registries")` |
| `platform_cards_list` / `platform_card_search` | `platform_read(sections="cards")` |
| `platform_card_get` / `platform_card_resolve` | `platform_read(sections="cards", keys="cards.tc-xxx")` |
| `platform_runtime_plan` | `platform_read(sections="plan")` |
| `platform_runtime_overrides` | `platform_read(sections="runtime")` |
| `platform_logs` / `action_log` | `platform_read(sections="logs")` |
| `xr_run_get` / `xr_run_events` | `platform_read(sections="runtime"/"events", task_id=...)` |
| `platform_settings_set` | `platform_write([{"path":"settings.<k>","value":...}])` |
| `platform_plan_draft_set` | `platform_write([{"path":"ui.draft","value":...}])` |
| `platform_ui_prefs_set` | `platform_write([{"path":"ui.prefs.<k>","value":...}])` |
| `platform_vla_upsert` / `platform_vla_delete` / `platform_vla_probe` | `platform_write([{"path":"vla.upsert"/"vla.delete"/"vla.probe",...}])` |
| `platform_system0_set` | `platform_write([{"path":"system0.select","value":...}])` |
| `platform_xr_harness_set` / `platform_xr_harness_probe` | `platform_write([{"path":"xr.set"/"xr.probe",...}])` |
| `platform_card_save` / `platform_card_delete` / `platform_card_validate` | `platform_write([{"path":"cards.save"/"cards.delete"/"cards.validate",...}])` |
| `platform_runtime_override_edit` | `platform_write([{"path":"runtime.override","value":{...}}])` |
| `platform_runtime_plan_edit` / `platform_runtime_plan_append` | `platform_write([{"path":"plan.replace"/"plan.append",...}])` |
| `platform_watcher_install` | 已退役（判定预设层取消），改 `settings.watcher_scheme` |
| `platform_run` | `motion_run(mode="queue", ...)` |
| `action_infer` | `motion_run(mode="infer", ...)` |
| `action_execute` | `motion_run(mode="execute", ...)` |
| `action_record` | `platform_read(sections="overview")` 或 `attachment(ref="act:<id>")` |
| `platform_run_control` / `xr_run_*` | `platform_control(domain="run"/"human", ...)` |
| `platform_policy_get` / `platform_policy_set` / `platform_lock*` | `platform_control(domain="policy"/"lock", ...)` |
| `platform_gripper_zero_calibrate` | `motion_action(action="calibrate_gripper_zero", confirm=true)` |
| `platform_system0_selftest` | `platform_control(domain="system0", operation="selftest")` |

## 一次典型会话（验收脚本）

```text
1. platform_read(sections="overview")
   → 运行状态 + 当前 Plan + 注册摘要 + 队列告警 + 帧 refs（一次调用）
2. platform_write([{"path":"settings.judge_interval_s","value":0.5}])
   → changed[0] = {before: 0.4, after: 0.5, applies: "now"}
3. motion_run(mode="infer", instruction="拿起红色杯子", execute=False)
   → action_id + inputs.views(三帧 ref) + outputs.actions(32×14) + prompt
4. 改第 3 行 → motion_run(mode="execute", action_id=…, chunks=…, dry_run=True)
   → preview.diff = {changed_rows: 1, max_abs_delta: 0.013}
5. motion_run(mode="execute", action_id=…, chunks=…, confirm=True)
   → executed + pose_end + 结束帧 ref
6. motion_run(mode="queue", plan=["放回托盘"], card_id="tc-…", confirm=True)
   → task_id + effective{watcher_scheme, mail_target, …}
7. platform_read(sections=["events"], task_id=…)     # 看判定流
8. platform_write([{"path":"plan.append","value":"擦桌子"}])   # 热加一步
9. rap(op="profiles") → 看到 rap_follow_trajectory；rap(op="call", params=…) 预览后执行
```

## 与 XR-Harness 的边界

右侧网页嵌入栏只保存用户输入的 Harness URL（可为 XR-Harness、其他团队页面或普通
网页），不假设固定大脑实现。本 MCP 管理的是「具身联调平台」本身：页面配置、运行
队列、任务卡片、运动执行、RAP 能力与安全控制。Harness 的对话协议由嵌入页面自己
负责；Agent 要改平台状态就调用本 MCP。

## 相关代码

| 位置 | 职责 |
| --- | --- |
| `platform/domains/agent_surface.py` | `GET /agent-surface`、`POST /agent-surface/write`（section 汇总 + 写事务） |
| `platform/domains/rap.py` | RAP 注册机、能力转发、动态工具清单、`motion_action` 映射 |
| `platform/domains/action_ops.py` | `_action_infer_direct` / `_action_execute_direct` / `_action_run_direct`（预算循环） |
| `platform/platform_mcp.py` | 9 个核心工具 + RAP 动态工具 + `--compat` 旧面 |
| `platform/tests/test_agent_surface.py` | 读全集/写事务/预算降级契约 |
| `platform/tests/test_rap_domain.py` | 目录/投递策略/预览不派发/能力缺失不发 RPC |
| `platform/tests/test_action_run.py` | 预算循环、通道复用、轮间停止 |
| `platform/tests/test_platform_mcp_surface.py` | 工具面冻结、动态工具 schema、compat 迁移提示 |

## 执行中复核的计划编辑

`platform_write` 的 `plan.append`、`plan.replace`、`plan.edit` 和 `plan.replace_pending` 走与 HTTP Plan API 相同的 `_plan_edit_payload` 实现。新指令数组以 `value.instructions` 传入。`replace_pending` 保留已完成步骤与当前步骤，仅替换后续队列；调用方应读回队列确认修改。

AI 复核修改在 change 中携带 `source="ai"`、`expected_revision`（Plan 版本）、`expected_runtime_revision`（运行时版本）、`authority_epoch`、`step` 和 `correction_episode`。这些字段完整传入原生编辑器；人工接管或目标版本变化返回 409，不覆盖现场的新决定。HTTP 成功与队列修改均不代表物理任务完成。
