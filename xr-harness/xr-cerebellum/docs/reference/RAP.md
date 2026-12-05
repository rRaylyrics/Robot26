# RAP 接入

> RAP runtime 源码已 vendoring 在 [cerebellum/rap_runtime/](../../cerebellum/rap_runtime/)；
> 启动、compose 与注册新机器见 [Runtime 部署说明](../../cerebellum/rap_runtime/README.md)。

在「System 0 执行层」填写 `host:port` 并连接。地址由平台服务访问；`127.0.0.1` 指平台所在机器。连接只调用 Describe，不执行动作。

- **Desktop**：根据 Describe 启用已有 VLA、主臂跟随与遥操作流程。
- **RoboDojo**：读取 `left/right.state` 和三路 RGB；「RAP Motion / State / Env」中可查看动作 schema、发送原生 targets、查询回合与官方计分。无 WHEP 时，相机墙通过 `/obs/stream` 持续接收共享 RAP 观测缓存中的三路 RGB（默认最高 10 Hz），显示实际接收帧率；隐藏页面暂停接收，切换 System0 关闭旧流。不推进仿真物理步数。
- **Env**：仿真场景列表来自 Env.Describe，场景切换和重置调用 Env.Reset，携带 request_id 和当前 expected_episode_id。完成后清理旧观测缓存。
- **VLA 匹配**：Describe 声明双臂 `move_joints`（各 6 关节、rad、40 ms）及 `gripper_native` 策略状态时，启用 `openpi-joint14` 模型。输入为左右关节各 6 维加原生夹爪目标；实测 `gripper` 单独用于显示。每个预测行作为同步左右臂 targets，在同一次 ExecuteAction 流中按顺序发送，`steps=1`、`completion=commands_sent`，不经 EEF/IK。有限夹爪预测裁剪到 [0,1]；动作结果保留 RAP 自动录像信息。缺少原生策略状态的旧 Worker 不启用 VLA。Desktop 轨迹模型不用于 RoboDojo。

## 连续读取

平台对同一设备的同一观测源复用一个 RAP v3 连续订阅。订阅频率遵循能力声明，读取容量由设备端管理。设备明确返回配额错误时，平台记录原因并退避重试。监控界面显示实际连续订阅数。旧版 RAP v2 的八路兼容预算仍为六个连续读和两个单次读。

## 原生动作

展开 Motion，按 Describe 给出的 input schema 填写 targets JSON，再点击「执行动作」。例如 RoboDojo 左臂末端目标（位置需要自行选择）：

```json
[
  {
    "instance_id": "left",
    "capability": "move_eef",
    "action": {
      "target_pose": [0.3, 0.1, 0.3, 0, 0, 0, 1],
      "gripper": 0.5,
      "steps": 10,
      "completion": "target_reached"
    }
  }
]
```

多个目标放进同一个 targets 数组，平台通过 RAP ExecuteAction 流发送一次输入并读到终态。参数由 Runtime 按能力 schema 校验；平台不做隐式单位转换。动作与任务、遥操作和切换互斥。

平台 HTTP 入口（同样支持 `/cerebellum` 前缀）：

| 接口 | 输入 | 输出 |
| --- | --- | --- |
| GET `/system0/rap?system0=<id>` | 当前连接 ID | State Describe/GetStatus；支持 Env 时附 Describe 和一次 GetState(include_score=true) 的状态/评分快照 |
| POST `/system0/rap/action` | `{ "system0": "<id>", "targets": [...] }` | RAP action 终态、执行耗时 |
| POST `/system0/reset` | `{ "system0": "<id>", "scene": "<task>" }` | Env.Reset 完成结果 |

State 查询和订阅继续使用 RAP targets。新增仿真路径不调用旧 Adapter 或 CerebellumMotion RPC。


## RAP v2 升级

平台与 runtime 必须一起升级到 `rap.v2`，发现只接受 `protocol_version="2"`。
能力 profile 中的 `/v1` 是能力 schema 版本，保持不变。

- Motion 取消、暂停、恢复和全局停止统一使用 `Control`，动作控制携带 action_id/request_id。
- `State.Read` 同时承担结构化状态、图像和连续订阅；平台分别选择所需 targets。
- `GetStatus` 单次读取从服务端流取一份 runtime/action 快照并关闭调用。
- Env 状态和评分通过一次 `GetState(include_score=true)` 读取，避免跨回合拼接。
  HTTP 仍返回 `env.state`（含 episode_id）和 `env.score`；重置返回的扁平环境字段也保持不变。
- 停止失败会向调用方报错；健康检查保留 runtime 的 control_error。

内部 `GetState/GetObs/SafeStop/SetActionPaused` 名称用于平台模型与功能目录，不是额外的线上 RAP RPC。
RGB 支持 JPEG 和 PNG，策略输入直接解码原始图像字节，不增加 JPEG 转码。

proto 与绑定位于 `robot/src/cerebellum_robot/rap_protocol`；从 v2 runtime 重新同步：

```bash
python cerebellum/robot/scripts/sync_rap_proto.py /path/to/rap-v2-checkout
RAP_RUNTIME_ROOT=/path/to/rap-v2-desktop RAP_ROBODOJO_ROOT=/path/to/rap-v2-robodojo \
  PYTHONPATH=cerebellum/robot/src python -m pytest cerebellum/robot/tests/test_rap_runtime_integration.py
```

集成测试启动真实 runtime 和适配器；Desktop 使用 Mock，RoboDojo 使用上游测试 FakeWorker，不包含真实机器人或 Isaac 物理验证。


## rap-native 功能整合（2026-10-27）

`dev_alan_test_rap` 整合 `rap-native` 的 `8e5b5084`，保留 RAP v2 通信与 RoboDojo Env。

- 平台同端口 `/mcp`：10 个核心工具（读写配置、运动推理/执行、RAP、卡片、pipeline、look、附件）；动态能力工具默认关闭，可显式开启。
- 动作推理与执行拆分、并行预演、内联观测图像、执行台账和抓夹接触判定。
- 近期画面回看使用 H.264 环形缓存；录像优先 WHEP，否则使用 `State.Read(CONTINUOUS)`，订阅频率不超过 Describe 声明上限。
- VFR 录像、执行窗口时间戳、系统事件轨、时间对齐自检与失败视频补编。
- System0 注册/详情/能力匹配、Monitor 独立配置、Agent 消息中心与表单同步。

当前执行端（主 System0，UI 标签「当前执行端（RAP 机器）」）可选已连接仿真；Master/Slave 遥操能力匹配单独显示，不限制原生 Motion/State/Env 控制台。单机双臂主从时三者同指一台：执行端不再出下拉（只有多台可选时才出），主从两侧已同为执行端时收成一行摘要，点「跨机主从」才展开。
MCP 的 `state`/`obs` 都通过 v2 `State.Read`，动作查询通过 `State.GetStatus`；不添加 v1 网络回退。
