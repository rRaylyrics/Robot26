# System1 直连 MCP：五个 wire 工具与冻结 profile

Cerebellum System1 的 MCP 面只有一层稳定词汇。客户端直接 `POST http://<platform>:5006/mcp`，
不需要 Harness adapter、派生 preset、插件、sidecar 或额外进程。同一 URL 可选带
`X-Tool-Profile: system1-tools-<hash>` 使用冻结名单；不带 header 就是五个默认 wire 工具。

Robot MCP 的可选 TCP／自动时长兼容增强见 [RAP_COMPAT.md](RAP_COMPAT.md)，仍沿用本文的平台调用链。

```text
外部 MCP 客户端（DSH 或任意 Streamable HTTP 客户端）
→ POST /mcp，可选 X-Tool-Profile
→ 五个 wire 工具 / 冻结点名的 Robot MCP 工具 / 动态 rap_<capability>
→ 旧细粒度实现（鉴权、确认、租约、receipt、图片转换）→ RAP → System 0
```

不新增 `execution_scheme=agent`、任务监督、评分或录像收尾；`/run` 的 model/manual
流程不变。默认 MCP 不再暴露十个平铺平台工具，而是下面五个入口。

## 五个 wire 工具

| 工具 | 用途 | 可用的 `op` |
| --- | --- | --- |
| `platform` | 平台运行现场、配置、控制、卡片与附件 | `snapshot` `run_context` `read` `write` `control` `cards` `attachment` |
| `motion` | 动作模型/队列执行，RAP 原子动作 | `run` `action` |
| `look` | 相机环形缓存的当前/近期画面 | 旧 `look` 参数 |
| `rap` | RAP 能力、状态、观测与通用能力调用 | `profiles` `describe` `status` `state` `obs` `action_status` `call` |
| `pipeline` | 多步平台/机器人操作编排 | 旧 `steps`，子操作保持旧名 |

`platform` 和 `motion` 是唯一的多路复用入口，参数形状固定为 `{"op": "...", "params": {...}}`；
其他三个保持原有参数。工具名、操作名和参数最终都映射回原实现，**compact 名称不是新的权限体系**。

### 常用调用

```json
{"name":"platform","arguments":{"op":"snapshot","params":{"include_frames":"refs"}}}
{"name":"platform","arguments":{"op":"run_context","params":{"task_id":"mock-e2e-1","include_frames":"none"}}}
{"name":"platform","arguments":{"op":"read","params":{"sections":"settings,registries"}}}
{"name":"platform","arguments":{"op":"write","params":{"changes":[{"path":"settings.cycles","value":5}]}}}
{"name":"platform","arguments":{"op":"control","params":{"domain":"run","operation":"stop"}}}
{"name":"platform","arguments":{"op":"attachment","params":{"ref":"rec:mock-e2e-1/manifest"}}}
{"name":"motion","arguments":{"op":"run","params":{"mode":"queue","confirm":true,"overrides":{"task_id":"next","cycles":2}}}}
{"name":"motion","arguments":{"op":"action","params":{"action":"stop"}}}
{"name":"look","arguments":{"what":"current","streams":"front"}}
{"name":"rap","arguments":{"op":"describe","params":{}}}
{"name":"pipeline","arguments":{"steps":[{"op":"platform_read","sections":"runtime"}],"confirm":true}}
```

`snapshot` 是一次调用的运行现场：默认回帧引用（`include_frames="refs"`），
`budget_bytes` 默认 512 KiB；`run_context` 是单次运行上下文，默认不回帧
（`include_frames="none"`），默认 256 KiB。两者都拒绝 `sections` 覆盖；需要自选
`sections` 时用 `op="read"`。非正 `budget_bytes` 回到默认值，不会变成“无限”。

`motion(op="run")` 的 `params` 就是旧 `motion_run` 参数：`mode`、`confirm`、
`overrides`（任务字段，如 `task_id`、`instruction`、`cycles`、`vla_backend`、
`recording`）等。`motion(op="action")` 的 `params` 就是旧 `motion_action` 参数
（如 `action`、`params`、`dry_run`、`confirm`）。确认、运行锁、租约和权限语义
完全沿用旧路径，compact 名称不能绕过。

### attachment / look / RAP 的分工

| 需求 | 使用 | 说明 |
| --- | --- | --- |
| 读已归档的录像包、日志、manifest 或引用 | `platform(op="attachment")` | 只按引用取已有附件；不驱动相机 |
| 看相机环形缓存里的当前帧或最近一段 | `look` | 平台观测缓存，不动机械臂 |
| 查设备能力、健康、关节状态或调用 RAP 能力 | `rap` | `describe/status/state/obs/action_status` 只读；`call` 默认 `dry_run`，`confirm=true` 才执行 |
| 看机器人当前 RGB/状态 | 冻结 profile 中的 `robot_get_obs` / `robot_get_state` | Robot MCP 原生图片块；仍在同一 `/mcp` |

`attachment` 不是 `look` 的别名：前者读历史附件，后者读实时环形缓存。`rap`
是设备能力入口，不是旧的 `platform_read`。三者都不替代冻结 profile 里的
Robot MCP 工具。

## 冻结 profile 与 op 范围

命名 profile 仍把旧工具 ID 作为内部 grant，但对外只发布投影后的 wire 工具：

| profile | 典型 wire 工具 | 说明 |
| --- | --- | --- |
| `system1-full-v1` | `platform` `motion` `look` `rap` `pipeline` + 13 Robot MCP | 全量；可选 Robot 工具缺失会按原因省略 |
| `system1-robot-v1` | 13 Robot MCP | 不发布平台 wire 工具 |
| `system1-observe-v1` | `platform` `look` + 10 观测 Robot MCP | `platform` 只有 `snapshot` `run_context` `read` `attachment` |
| `system1-operator-v1` | `platform` `look` `pipeline` | 平台操作；没有 `motion` |
| `system1-platform-v1` | `platform` `motion` `look` `rap` `pipeline` | 十个平台旧工具 |
| `custom` | 由勾选的旧工具 ID 投影 | 逐项鉴权，不因合并而扩权 |

冻结 manifest 的 `op` enum 由原始 grant 推导：只读 observe 不会看到
`write/control/cards`，没有 `motion_run` 的 profile 不会看到 `motion(op="run")`，
只有 `motion_action` 时 `motion` 的 enum 只有 `action`。`pipeline` 的子操作
vocabulary 仍是旧名（`platform_read`、`motion_run`、`look` 等），并逐步按原始
groups 鉴权，不会因 wire 改名而失效或扩权。

同一份投影同时生成 `wire_name`/`wire_tools` 与 `op` enum，后端目录、连接信息
和前端分组使用同一结果；细粒度 grant 复选框仍保留，勾选保存的是旧工具 ID，不是
wire 名称。

## 兼容性

- **无 header**：五个 wire 工具 + 动态 `rap_<capability>`；不再发布十个平铺旧名。
- **旧细粒度调用**：冻结 v1 manifest 继续按原 `wire_names` 和原 schema 服务，
  `platform_read`、`motion_run` 等旧名仍可调用；不会静默换成 compact 名。
- **v2 冻结 manifest**：内部仍是旧 `groups`，对外是投影后的 wire 工具；加载时校验
  `wire_names`、spec 名称和 `op` enum 与 grant 一致，篡改或扩权直接失败关闭。
- **旧 profile 别名**：`robot-direct-v1` / `robot-direct-compute-v1` →
  `system1-robot-v1`，`platform-operator-v1` → `system1-operator-v1`，
  `legacy-compatible` → `system1-platform-v1`。只含 DSH 本地工具的旧选择重置为
  普通无 header 默认。
- **pipeline**：子操作名保持旧词汇；旧 child allowlist 和冻结任务继续有效。
- **传输身份**：`X-Tool-Profile` 只决定冻结名单；调用者不能通过 `params` 里的
  `actor`/`owner`/`runtime`/`endpoint` 等字段冒充传输身份。鉴权在 dispatch 前完成。

## 使用

1. System 0 选择执行端，侧栏“工具”刷新目录。
2. 选择命名基线，或勾选细粒度工具形成“自定义”本地草稿，然后点“生成连接信息”。
   草稿不写全局设置；把同一 `/mcp` URL 和可选 `X-Tool-Profile` header 填进客户端。
   不选 profile 时不要发送 header，保持五个默认工具。
3. 每次显式生成都按当前执行端重新解析命名基线并冻结到
   `<data root>/mcp_tool_profiles/`。`system1-tools-<hash>` 是不可变 allowlist；
   运行时变化产生新 hash，旧 hash 不会被改写或扩权。
4. MCP 请求只按 hash 读 manifest，不在加载时写盘、解析命名 profile 或创建命名指针。
   路径样/未知/旧 Harness profile/hash 与文件名不一致都失败关闭。
5. 复制 URL 使用部署明确给出的 public origin；没有明确 origin 时返回相对 `/mcp`。

`POST /agent-tool-presets/prepare {}` 使用已保存选择；也可直接发
`{"profile":"system1-robot-v1"}` 或
`{"profile":"custom","tools":["robot:robot_get_state","platform:platform_read"],
"public_origin":"https://host"}`。它只冻结 manifest 并返回 URL/header，不写 settings、
不创建任务、不生成 Harness preset，也不创建外部插件。

## DSH 通用客户端

DSH 只作为一个普通 MCP Streamable HTTP 客户端接入：

```text
URL:    https://<public-host>/mcp
Header: X-Tool-Profile: system1-tools-<hash>   # 可选；省略即五个默认工具
```

不需要 `:8010` 适配器、stdio 桥、sidecar、DSH 专用 preset 或额外鉴权进程。
DSH 的本地工具（bash/read/subagent/workflow 等）属于 System2，Cerebellum 的
`/mcp` 不发布也不授权它们。需要机器人能力时使用冻结 profile 中的 Robot MCP
工具，需要平台现场时用 `platform`，不要用本机 shell 绕过确认与租约。

## 边界与验证

工具名稳定；instance、单位、TCP、坐标、四元数和 action schema 仍来自 RAP
`Describe`，换后端需要验证语义。工具约束不代替文件/网络沙箱（System2）。
本阶段验证涵盖：无 header 的五工具 `tools/list`/`tools/call`、compact 参数
翻译与旧路径鉴权、`snapshot`/`run_context` 默认与预算、图片与 native receipt、
v1/v2 manifest 校验、旧别名、pipeline 子操作、侧栏目录/分组/计数、前端
typecheck/test/build，以及 isolated `cerebellum/tools/acceptance/mock_task.py --mcp-next`
（仅 mock 端口与临时数据，不调用真实硬件）。

## Robot MCP 请求等待时间

含机器人能力的连接信息额外返回 `tool_call_timeout_ms`，供客户端设置请求等待时间。它不进入冻结权限名单，也不是 MCP header。XR-Harness 对应 `toolCallTimeoutMs`；服务端不能代客户端修改默认 60 秒等待。详见 [RAP_COMPAT.md](RAP_COMPAT.md#请求等待与中断查询)。
