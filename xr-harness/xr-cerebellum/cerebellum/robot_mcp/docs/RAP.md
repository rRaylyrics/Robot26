# RAP MCP：统一工具与轨迹（0.3）

此版本使用 RAP v2，不兼容旧的动作工具参数。
所有设备启动同一份 MCP；设备选择只需配置 RAP 地址。

## 启动

```sh
python -m pip install -e .
robot-toolset-mcp --config mcp.yaml
# 共享 HTTP 服务：
robot-toolset-mcp --config mcp.yaml --transport streamable-http --host 127.0.0.1 --port 8000
```

配置 `services.rap.endpoint: 127.0.0.1:50055/describe`。
`/describe` 是 gRPC 配置简写，不是 HTTP 路由。启动读取 State.Describe 和可选
Env.Describe。独立 MCP 进程的声明固定于启动时，能力变更后重启；DSH 部署隔离插件在每轮请求前重新发现，自动更新工具、参数和设备提示，关闭过期连接。发现失败时撤下旧工具，不回退旧设备缓存。不会自动连接其他机器人。

DSH 使用 [标准插件配置](../examples/dsh.patch.yml)，固定 `serverName: rap`。
插件通过 `tools/list` 发现工具，并将 `tools/call` 转发给 MCP。其他 MCP 客户端
直接启动同一命令或连接 `/mcp`，不需要重新定义工具。

Descriptors must be RAP protocol version `2`, have unique `(instance_id,
capability)` pairs and valid self-contained JSON Schema 2020-12 inputs. External
schema references are rejected. `grpcs` uses system certificate roots. Current
RAP does not define an application authentication handshake.

## 工具集

不再按机型或工具白名单配置原生 RAP 工具。Describe 自动决定：

- State/observation → `robot_get_state` / `robot_get_obs`，targets 枚举来自设备声明。
- action → `execute_action`、查询、取消、停止；只有声明 pausable 才有暂停。
- channels/rgb_stream → 视频流查询。
- Env → 环境描述、状态、评分、reset；声明录像支持才提供 start/stop。
- `execute_policy` → 组合当前实际可用的查询和动作，不要求额外启用。

`execute_action` 的动作 JSON Schema（含字段说明）直接来自 Describe。MCP instructions 自动附上当前 runtime、设备树、动作语义和契约指纹；完整状态/标定语义通过 `robot_describe` 按页读取。没有声明的坐标系、TCP、归位姿态或评分条件保持未知，不补机型默认值。`robot_describe(section="devices")` 返回设备树。

SAM3、VLA、独立规划等外部服务不属于 RAP 自动发现：只有明确配置模型/绑定或 `mcp.rap_extra_tools` 才启用。仅配置 RAP 地址时不暴露 VLA。`robot_profile` 仅用于显式 VLA proposal 扩展，不选择设备或原生工具集合。

`robot_get_obs` 不设置采样年龄上限，向 RAP 发送 `max_age_ms=0`，保留源时间戳和
`max_skew_ms` 检查。RAP Runtime 必须支持 `max_age_ms=0` 表示“不限年龄”；旧服务的
0 表示默认 500ms，需要同步升级。返回的是最新可用帧，不保证它刚刚被采集。

查看历史录像：后端声明录像支持后，设置
`mcp.rap_recording_dir: /rap-recordings`，将该 worker 的 `output/recordings`
只读挂载到 MCP 容器的 `/rap-recordings`。无需修改仿真或复制视频。

- `robot_get_recording()`：按保存时间倒序列出录像，支持 `offset/limit`。
- `robot_get_recording(recording_id="…")`：默认返回每路视频首、中、尾实际图像。
- 可选 `camera`、`start_s/end_s`（视频内秒数）、`frame_count`（每路 1–4 帧，总计最多 12 帧）。
- 返回 `historical=true`、原回合 ID、帧编号/时间与 MCP 图像块；支持旧回合，不能作为当前机器人状态。
  缺失/损坏的视频报告 `visual_feedback.status=unavailable`，不替换成实时画面。
`toolset_health` 分别报告服务可用性和工具是否启用；健康检查不会推理或开启工具。
未知工具名、后端不支持的工具在启动时报错。

显式启用 VLA 时，`mcp.robot_profile: true` 选择 proposal 编辑流程；SAM3 仍需通过 rap_extra_tools 显式启用。此选项不改变原生工具集合或 Shell 权限。
VLA 返回 `proposal_id`，通过 `robot_get_proposal` 查看原始批次；完整执行不改写原始
chunk。可以用 `proposal_edits` 修改关节、夹爪、时序或分段；`correction_reason` 为可选审计说明，不要求视觉确认 token。
不再提供 `rap_<capability>` 动作别名；统一使用 execute_action。

## 动作入口

`execute_action(batches, confirm_motion=false, request_id="", expected_episode_id="")`

- `batches`：顺序执行的批次列表。同一批次内多个 target 按 Describe 声明的同步语义执行，不保证跨驱动原子性。
- 每个 target：`instance_id`、`capability`、`action`；Schema 来自 RAP Describe。
- 单次动作也传一个批次。多个批次使用同一个 RAP ExecuteAction 流和 request_id。
- 整个 chunk 先校验，再发送；target 的实例、能力和顺序在流内保持一致。
- 默认仅预览；`confirm_motion=true` 执行。后端支持 PlanAction 时返回只读规划结果；planning.ok=null 表示不可用，不能声称可达或无碰撞。
- `expected_episode_id`：有 Env 时用于拒绝过期回合的 chunk；使用 VLA 返回的值。
  检查和执行之间不具备跨进程原子性，外部客户端也应避免并发 reset。
- 不自动重试动作。传输结果不确定时，用 request_id 查询状态。

示例仅展示参数结构，目标需根据实测状态选择：

```json
{
  "batches": [[{
    "instance_id": "left",
    "capability": "move_eef",
    "action": {"target_pose": [0.3, 0.15, 0.25, 0, 0, 0, 1]}
  }]],
  "confirm_motion": false,
  "request_id": "example-1"
}
```

`run_vla` 仍是显式扩展，需有效模型绑定。原生动作只使用 `execute_action`。
旧 `execute_action(targets=...)` 已删除。State/Obs 的查询参数仍是 `targets`。
执行结果含终态和逐批 progress 反馈；`commands_sent` 不表示实际到位或任务成功。

RoboDojo 动作 profile v3 不接受单次 `steps`：RAP 按路径、夹爪行程及有限稳定窗口自动计时，
保留回合总预算。preview 的 `required_steps` 是规划上界，`remaining_steps` 是剩余回合预算；
不足时先换目标或报告，不能自动解除预算。结果中的 `planned_steps` 是上界，`executed_steps` 是实际消耗。
`move_eef(mode="track")` 每个目标仍执行一个控制周期。其他后端以各自 Describe 为准。

## VLA：先推理，后编辑，再执行

配置独立 VLA 服务且启用后，`vla_infer(instruction, views, state)` 使用调用方显式提供的 Wall-X 输入，不执行动作。
配置 `services.vla.websocket_uri` 和带 `format` 的显式 `rap_binding` 后，改为
`vla_infer(instruction)`，读取同一次 RAP Read 中的状态和图像。普通模式返回：

- `format`、`action_profile`：本次模型契约。
- `batches`：已转换为 RAP 参数的完整动作序列，可直接编辑。
- `expected_episode_id`：观测所属回合；没有 Env 时为空字符串。
- `validation_errors`：逐批 Schema 错误；例如越界夹爪不会被悄悄裁剪。
- `observation`：原始观测元数据及图像文件路径。

调用顺序：`vla_infer` → 检查/修改 `batches` → `execute_action`。
推理永不执行，VLA 原始输出的 RAP 批次和修改后的执行输入分别保存在轨迹中。
形状错误或非有限数值直接报错。Schema 通过不代表满足 RAP 实际关节限位。

### RoboDojo OpenPI / π₀.₅

完整配置见 [mcp.openpi.yaml](../examples/mcp.openpi.yaml)。关键字段：

```yaml
services:
  rap:
    endpoint: 127.0.0.1:53057/describe
  vla:
    websocket_uri: ws://model-host:1146
    rap_binding:
      format: openpi_joint14
      action_profile: rap://robodojo/move-joints/v2
      control_dt_s: 0.04
      arms: {left: left, right: right}
      cameras:
        camera_front: camera.front
        camera_left: camera.left_wrist
        camera_right: camera.right_wrist
```

模型契约为 50×14：左六关节、左夹爪、右六关节、右夹爪；关节弧度，夹爪 [0,1]。
关节顺序必须与 RAP `state.joints_pos` 一致。启动验证 Describe 的 profile、单位、
顺序和控制周期；WebSocket 握手验证 14/14/50 维度。每行映射到一个双臂同步批次，
`steps=1, completion=commands_sent`。三路 RGB 对应 cam_high/cam_left_wrist/cam_right_wrist。

RAP 必须实际提供 `move_joints`；仅支持 EEF 的后端会在启动时拒绝此绑定。
MCP 不安装或修改 RoboDojo/RAP 驱动，也不把关节角冒充 EEF。

### Wall-X EEF14

`format: wallx_eef14`；显式设置模型匹配的 `reference_frame`、`gripper_unit`、
`action_profile`、左右臂和三路相机。支持：

- `rap://motion/arm-ee-trajectory/v1`：一个同步批次携带完整轨迹，设置 `control_dt_s`。
- `rap://robodojo/move-eef/v2`：逐行 RPY 转 XYZW，`steps=1, completion=commands_sent`。

不推断坐标变换或单位缩放。模型格式通过配置选择，工具名称和返回结构不变。

## 完整轨迹

每个 MCP 进程创建 `artifact_dir/trajectories/<session-id>/`：

- `calls.jsonl`：manifest、每次调用 start/end。固定 `server=rap`，`tool` 是 MCP 原名。
- `payloads/<sha256>.json`：完整参数、完整返回值及 Describe/tools/list 快照。
  数组和字符串不截断；显式凭据字段脱敏。JSON 文件名也是内容 SHA-256。
- `call_id` 将 start/end 关联。end 含 `is_error` 和 `status`（returned/error/cancelled）。
  returned 只表示工具正常返回，业务状态仍以结果为准。

动作输入落盘后才执行；输入保存失败则不执行。Stop/Cancel 不受日志磁盘故障阻断。执行后若磁盘故障，stderr 报告缺失的
end，不把已执行的动作变成可重试错误。只有 start 的记录表示结果未知，不能当成成功。
取消不代表动作或重置未发生。观测图像仍在 artifact_dir，打包轨迹时一并保留。
原 `mcp_calls.jsonl` 是摘要审计日志，不能替代这些完整轨迹。

DSH 原生日志显示 `mcp__rap__execute_action`，标准轨迹记录 `execute_action`。
无需修改 DSH 的命名空间。其他客户端的本地 UI 名称可能不同；跨客户端的数据集使用
此 MCP 轨迹。服务端不知道模型侧别名，因此不会伪造 `client_tool`。

比较实验时固定 MCP Git 提交、配置和 RAP capability profile；manifest 记录包版本、
完整工具 Schema、VLA 绑定和后端 Describe。不同机器人可提供不同能力，但共同工具名称与结构一致。

## 其他工具

MCP 保留状态、观测、执行、执行结果和 Env 状态/评分。
暂停/恢复、取消、停止、reset 和手动录像由平台与运维直接调用底层 RAP；
MCP 不再注册这些工具，execute_policy 也不能调用。ExecuteAction 自动录像不变。

## 测试

```sh
python -m pytest -q
RAP_RUNTIME_ROOT=/path/to/rap-runtime python -m pytest -q tests/test_rap_runtime_integration.py
```

回归覆盖动态 Schema、旧入口拒绝、批次流、过期回合、OpenPI WebSocket、
推理→编辑→执行、完整轨迹和日志故障语义。上游 Mock 集成不代表真机或任务成功率验收。

### 回合管理

平台或评测启动器通过 RAP Env.Reset 创建回合并设置总预算；MCP 读取当前回合并执行任务。
reset 参数以 Env.Describe 为准，MCP 不提供 reset 入口。

### ExecuteAction 自动录像（RoboDojo）

当 Env.Describe 声明 `recording.automatic_execute_action=true` 时，
`execute_action(confirm_motion=true)` 由 RAP 自动录制三路相机。
同一次调用的所有 batches 共用一组 MP4，返回终态前完成保存，无需手动 start/stop。
`result.recording` 包含 `status`、`error`、`recording_id`、`action_id`、
`fps`、每路 `frames` 及 `files`（`camera`、`path`、`frames`、`duration_s`）。这些字段用于回放时钟和控制步对齐，不能省略。其余原始元数据保存在 `full_result_artifact`。

路径在指定 RAP worker 的持久卷中，不是 MCP 本地文件或下载链接，不内嵌视频字节。
预览不会录像；重复 request_id 返回原结果。失败/取消也收尾并保留已录部分；
动作失败保留 `ok=false/status=failed` 与可用图片。MCP 调用正常返回不代表运动成功；只有调用/传输异常使用 MCP error，避免 DSH 丢弃失败动作的图像。RPC 中断后用
`robot_get_action_status(request_id=...)` 查询最终结果与录像。
录像失败不会把已执行的运动变成未执行，请分别检查动作状态与录像状态。

底层 RAP 的手动长录像由平台管理，与 ExecuteAction 自动录像独立。

## 视觉反馈

MCP 不暴露或读取 RAP 的 `depth` 能力：能力发现和默认观测均排除深度，显式请求深度也会在发送 RPC 前拒绝。保留 RGB、相机标定及机器人状态；RAP 底层深度能力不变。

Agent 先用 `robot_describe(section="summary")` 发现实际的 instance/capability，再查询详情。`camera_geometry` 是标定，不是逐像素深度；只有 RGB 像素和标定不能唯一确定三维目标，还需要已知平面或其他几何约束。未暴露的能力与选择不唯一会分别报错；MCP 的流说明使用 RGB，不再暗示可读取 RGBD。

`robot_get_obs` 直接返回 MCP 图片内容块；`execute_action` 返回后端动作录像的关键帧。
JSON 的 `visual_feedback` 包含 `id`、`status`、来源、相机/帧时间和错误；图片像素放在 MCP `ImageContent` 中，路径仍保留用于归档。
`status=unavailable` 时不能据此声称看到了场景。动作执行状态与视觉状态独立；失败动作仍能返回图片，录像失败也不应触发动作重试。
图像是否可用不参与动作准入。直接动作传 `batches`；修改 VLA 传 `proposal_id` 和 `proposal_edits`。DSH 每次业务调用前的 reasoning 规则见 `examples/robodojo_harness/README.md`。

相机提供 `camera_geometry` 时，RGB 和标定在同一次 Read 获取；显式仅取 RGB 也会带回标定。
原始 samples（含静态标定）保存在 `full_result_artifact`，返回值只在 `visual_feedback.frames[].camera_geometry` 携带每张图片的标定；显式只查 camera_geometry 时保留在 samples.values。该标定对应返回图片的实际尺寸，
包含缩放后的 K。详见 [相机标定](../docs-camera-calibration.md)。


### 2026-11-03 标定与深度变更验证

基于 main f9e1d42。MCP 相关回归 55 passed、20 subtests passed；另有 1 项对接新版 RoboDojo RAP 的无物理 Runtime/适配器联测通过。覆盖深度发现/默认读取排除、显式深度请求在 RPC 前拒绝、三路静态标定、同帧相机到 TCP 变换、图像缩放内参与错帧拒绝。RAP 对应分支为 dev_alan_robodojo_rap，其全量回归 254 passed。未运行模型、GPU 实验或部署。

联测：`RAP_ROBODOJO_ROOT=/path/to/updated/rap-runtime python -m pytest -q tests/test_rap_calibration_integration.py`。
### RoboDojo v2 升级

RoboDojo 的 VLA `action_profile` 必须与实时 Describe 一致：当前为
`rap://robodojo/move-joints/v2`（OpenPI）或 `rap://robodojo/move-eef/v2`。
升级 MCP 时同步更新部署配置，不保留 v1 绑定。配置不匹配会使 MCP 在启动时退出，
表现为 DSH 缺少整套机器人工具；先核对 MCP 启动日志，不能靠重发任务恢复。
升级后验收 tools/list、Env、状态和三路 RGB，再恢复任务。

抓取 TCP 升级后，RoboDojo 的 EEF 模型绑定需明确 `tool_reference: grasp_center`，并核实训练坐标匹配。当前 OpenPI joint14 配置不变。`end_pose` 与 EEF 目标是抓取中心，`eef_pose` 为原生末端；详见 [坐标契约](../docs-camera-calibration.md#fixed-grasp-tcp)。

## 模型返回精简与完整归档

- 默认 `robot_get_obs` 返回机械臂状态和 RGB，不重复读取夹爪状态或流地址。相机标定、同帧 TCP 变换保留一份；实测位姿、物理夹爪与命令夹爪不混用。静态契约用 Describe 按需读取。
- `execute_action(video_frames="last")` 默认每路返回末帧；`"keyframes"` 返回首、中、尾。完整视频、原始反馈及关键帧不裁剪、不改录制帧率。`robot_get_recording` 可回看历史片段。
- `robot_get_action_status` 默认只返状态；`include_video=true` 添加每路末帧。失败/部分执行、实测误差和录像错误保留，不能因图片不可用而重试动作。
- `robot_get_proposal` 默认每页 3 个 batch，按 next_offset 翻页；原始 VLA 动作不改动。
- `toolset_health` 默认检查 robot/VLA（robot profile 另含 SAM3），其他服务显式指定 services；只返回已查询服务的扩展信息。
- `robot_env_state` 的 episode_id 放在顶层；score 省略与顶层/状态完全一致的字段，差异值仍保留。
- `full_result_artifact` 指向精简前 JSON（一般含 SHA-256）。观测原图、录像、动作全批次、调用参数和反馈依旧保存。打包需保留整个 artifact_dir 与对应 RAP recordings，不能只导出模型消息。
- `execute_policy` 返回最多最近 10 条动作回执、4000 字符 stdout；超过 6000 字符的自定义 result 返回文件引用。完整 result.json、stdout.txt 和每次子调用 trace 保留。

工具列表合并左右臂相同的动作 schema 定义，但保留各 instance_id 和 capability 的独立校验。

### TCP 与指尖间隙

`execute_action` 的 RoboDojo 说明明确区分抓取 TCP 与指尖。通过 `robot_describe(instance_id="left", capability="state", section="semantics")` 分页读取 `tcp_geometry.fingertip_extent` 和 `contacts` 中的碰撞包围盒、开合轴。数值从 RAP 的官方资产几何提供，不在 MCP 写死；轴向偏移不是世界 Z 间隙或额外目标偏移。TCP 定义、命令和模型配置不变。

临时禁用 VLA：设置 `mcp.rap_vla_enabled: false`，重启 MCP。隐藏 `vla_infer`、`run_vla`、`robot_get_proposal`，拒绝旧 proposal 执行，也不能经 `execute_policy` 调用 VLA；直接 EEF/joint/gripper 批次不受影响。默认 true；恢复 true 可复用保留的 VLA 绑定，无需重启 RAP。

### Policy result recordings

`execute_policy.full_result_artifact` includes the SHA256 of the complete saved result, including all action receipts. The model-facing list remains bounded to the last ten; indexers must use the full artifact and audited child calls for replay. Policy-computed negative zero is normalized only in the model response, so DSH accepts it; raw results remain unchanged on disk. A tool-response formatting error does not mean that earlier actions were not executed.

## 自动时长验收（2026-11-06）

RoboDojo v3 候选在独立 Isaac 6.1 worker 上验证：MCP 从 Describe 去掉 steps，execute_policy 先读状态、调用规划预览再执行保持姿态，返回 succeeded 与3个录像图像块。未请求模型，未重启既有 DSH。MCP 回归196项通过、8项外部集成跳过，另35个subtests。大 policy 结果按已有规则从 full_result_artifact 读取，摘要省略不代表动作失败。
