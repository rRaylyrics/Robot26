# `/run` 任务接口使用说明

本文说明如何通过 Cerebellum Platform 的 HTTP API 启动、观察和停止机器人任务。示例使用文档专用地址 `192.0.2.10`，请填写实际部署的地址。

> 运动接口会直接控制机器人。调用前确认工作区无人、急停可触达，并先用较小的 `cycles` 验证任务。

## 1. 快速开始

设置服务地址：

```bash
export CEREBELLUM_URL=http://192.0.2.10:5006
```

### 1.1 只运行 VLA

```bash
curl -sS -X POST "$CEREBELLUM_URL/run" \
  -H 'Content-Type: application/json' \
  -d '{
    "instruction": "pick up the blue cup",
    "run_mode": "vla",
    "cycles": 10,
    "vla_backend": "default-vla"
  }'
```

### 1.2 使用 `task + detail`

```bash
curl -sS -X POST "$CEREBELLUM_URL/run" \
  -H 'Content-Type: application/json' \
  -d '{
    "task": "clear the table",
    "detail": "pick up the blue cup and put it in the tray",
    "run_mode": "vla",
    "cycles": 10,
    "vla_backend": "default-vla"
  }'
```

这里：

- `task` 是整体目标；
- `detail` 是当前要执行的具体子任务；
- VLA 请求会保留 `task`，并把 `detail` 作为本轮具体指令发送。

任务文本至少提供 `instruction`、`task`、`detail` 中的一个。三者同时存在时，当前执行指令的优先级是：

```text
detail > instruction > task
```

日常建议二选一：只传 `instruction`，或者传 `task + detail`，不要为同一件事重复填写三遍。

### 1.3 VLA 与 Watcher 联合运行

```bash
curl -sS -X POST "$CEREBELLUM_URL/run" \
  -H 'Content-Type: application/json' \
  -d '{
    "task": "clear the table",
    "detail": "put the banana to the right",
    "run_mode": "joint",
    "watcher_scheme": "link",
    "watcher_backend": "kimi",
    "cycles": 30,
    "vla_backend": "default-vla"
  }'
```

`POST /cerebellum/run` 是 `POST /run` 的兼容别名。

## 2. 运行模式

| `run_mode` | VLA | Watcher | 用途 |
|---|---:|---:|---|
| `joint` | 是 | 是 | 默认模式；执行动作并由 Watcher 判断完成、异常或停止 |
| `vla` | 是 | 否 | 仅执行 VLA；达到周期数或手动停止后结束 |
| `watcher` | 否 | 是 | 只观察，不启动 VLA 动作循环 |

未传 `run_mode` 时默认为 `joint`。

### 2.1 运动执行方案（execution_scheme）

| `execution_scheme` | 机械臂驱动者 | 搭配 | 说明 |
|---|---|---|---|
| `model`（缺省） | 动作模型（VLA） | 任意 run_mode | 沿用既有链路，行为不变 |
| `manual` | 人（主臂/摇操器） | **必须** `run_mode=watcher` | 人工遥操：小脑不起运动环；run 启动时同步 START 厂商遥操任务（task_type=TELEOPERATION，纯遥操，默认主臂关节控制，`CEREBELLUM_MOTION_TELEOP_MODE`/`CEREBELLUM_MOTION_TELEOPERATOR` 可配），操作员即可直接驱动机械臂；run 的任何收尾（自然 / 终止 / 判定终局 / 发射失败）自动 STOP 遥操任务。平台只负责观测 / 录制 / 判定 |

`manual + joint/vla` 会被 400 拒绝（模型驱动与人工遥操互斥）；遥操任务启动失败返回 503。
响应与 run.json 携带 `execution_scheme` 字段，`/state`（snapshot）额外暴露 `teleop.active`。

### 2.1.1 终止连带操作（home_on_stop，缺省 true）

自动回位沿用本次 Run 保存的设备、端口与能力快照。下一任务的选择变化或注册表重绑定不会
改变本次回位目标；原端口的 `runtime_id` 或已有 `binding_digest` 变化时返回失败，保留已完成的
部分并跳过剩余动作。没有声明 Home 的设备不会以关节全零、默认夹爪值或环境 reset 代替回位。

`/run` 携带 `home_on_stop: false` 可关闭（同时是持久默认键，WebUI「运动执行方案」面板
有开关）。开启时（缺省）：run 在**遥操会话**下结束——被 /takeover 接管（active）的模型
run 或 manual 人工遥操 run——的任何收尾路径（自然 / 终止 / 判定终局）在退出厂商遥操
任务后**自动 START 厂商关节回零**（双臂归零，与顶栏手动「关节回零」同一厂商 HOMING
任务），并挂 `_zeroing` 锁：回零完成前 `/run` 返回 409。纯模型 run（无遥操会话）不受影响；
关闭时只退出遥操，机械臂停在收尾位。

### 2.2 System 0 执行层（system0）

分层模型：System 2（大脑）产生目标/计划/授权并保留否决权；本平台 = System 1，是 System 0 唯一的任务级动作意图写入者；System 0 是唯一实时执行器写入者（动作校验/轨迹/平衡/接触/驱动通信/硬件安全）。System 0 是可插拔的执行层 profile（注册表见 `platform/system0.py`），当前已接入 `dual-arm-master-slave`（主从双臂，无身体）；`humanoid-full-body`、`armless-mobile` 等为 `planned`（登记未接入）占位。

| 端点 | 说明 |
|---|---|
| `POST /system0/configure` `{motion_addr}` | 连接 RAP，例如 `127.0.0.1:50055`。自动生成连接 ID，调用 Describe 读取设备、动作、状态和相机能力；同一地址复用已有连接。返回 `/system0` 快照及 `connected` ID。配置不启动运动。网页收到注册清单的身份、地址、在线或可选状态变化后重取主从选项，保留未保存的选择；相同清单不重复拉全量配置。 |
| `GET /system0` | `{selected, selected_profile, options, master, slave, …}`。`options` 来自已登记的 RAP 连接，未配置的机型模板不列出；只读输入端保留在列表中，但不能设为主执行端。主、从段各含 `system0`（连接 ID 或 null）、`options` 和 `selected_profile`；能力来自各自 RAP 的 Describe。 |
| `POST /system0` `{system0, gripper_reverse?, scene?}` | 选择主执行 RAP，刷新描述并检查 Health，通过后自动配置平台的动作、观测、相机及兼容 VLA。运行或遥操作期间禁止切换。 |
| `POST /system0` `{system0, master?: {system0}, slave?: {system0}}` | 分别保存遥操作输入端和输出端的连接 ID；null 取消选择。只允许已连接且具备对应能力的端，不再接受 `device`/`endpoint`。此接口不启动遥操作，也不转发动作。 |
| `GET /system0/inputs` | 所有 RAP 连接的可读能力、订阅目标、频率和最新流状态；主执行端也可订阅，不需要重复注册。 |
| `POST /system0/probe` `{address, register_new: true}` | 为添加设备测试连接。已登记的候选地址返回 409 和 `duplicate_device`。 |
| `POST /system0/configure` `{motion_addr, register_new: true}` | 只注册新地址。支持任务执行的设备会成为当前执行端，原有主端绑定保留。重复地址返回 409。 |
| `POST /system0/configure` `{system0, motion_addr, input_targets, input_rate_hz}` | 更新已有连接的订阅；每个目标为 `{instance_id, capability}`，空数组停止订阅。 |
| `POST /system0/inputs/remove` `{system0}` | 移除连接；当前主执行端和已选主从端需先解除选择。 |
| `POST /system0/selftest` `{system0?}` | 只读连通自检，返回逐项结果及 `overall`。 |

WebUI 顶部统一输入 RAP 地址；连接后以 Describe 结果填充三个选择器。第一条可执行连接自动配置平台；已有主执行端时，新增连接不改变当前路由。相机地址自动读取，无需另填 WHEP 地址。`127.0.0.1` 指平台后端所在机器。

当前 `dual-arm-master-slave` 使用 G 夹爪：软接管按厂商 cx002 分段曲线
`0..80% → 0..50%`、`80..100% → 50..100%` 映射，有效控制目标范围为
`0..1.53`。URDF 的 `1.89` 是机械模型关节上限；实时左右夹爪控制器的
`joint_position_limit_upper=1.53` 才是运行时可接受上限。

新增底层 = 注册表加一条 profile + 检查函数，HTTP/UI 自动跟上。

## 3. 完整请求参数

未使用的参数可以省略。部署的实时默认值和可用后端应以 `GET /config` 为准。

### 3.1 任务和运行参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `instruction` | string | — | 单一任务指令 |
| `task` | string | — | 整体任务目标 |
| `detail` | string | — | 当前子任务；作为有效执行指令时优先级最高 |
| `run_mode` | string | `joint` | `joint`、`vla` 或 `watcher` |
| `cycles` | integer | `50` | VLA 最大循环数，允许范围 `1..2000` |
| `vla_backend` | string | 部署配置 | VLA 后端名称；通过 `GET /config` 查询可选值 |
| `vla_timeout_s` | number | settings 默认 → env `CEREBELLUM_VLA_TIMEOUT_S`（compose 注入 3）→ `120` | VLA 单拍推理硬超时（秒），允许 `1..600`；自建慢推理主机（每拍超过缺省 3s）需调大。超时调大时「首回包探测窗」（半死会话熔断 env `CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S`，内建 10s）自动放宽到同值；实际生效值见 run.json `vla_timeout_s` 字段 |
| `recording` | boolean | `false` | 是否在回放包中保存视频媒体；任务回放包本身仍会建立 |
| `grounding_prompt` | string | —（关） | SAM3 目标框定位：非空即开，每次调用 VLA 前对主相机检测该物体（见 §3.5） |
| `grounding_threshold` | number | `0.5` | SAM3 置信度阈值，允许 `0.05..0.95`；仅随 `grounding_prompt` 生效 |
| `rtc` | boolean | settings 默认（无则 `false`） | 允许 RTC 自动适配。启动时根据模型握手检测支持情况，并检查 System0 RAP 能力和实测延迟。不满足条件时使用同步推理。`run.json` 的 `rtc` 记录启动偏好，实际握手和连续执行结果见 `vla.log` |
| `source` | string | API | 来源标签；`webui`、`cerebellum-web`、`小脑测试平台` 会标记为 UI 来源 |

### 3.2 Watcher 参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `watcher_scheme` | string | 部署配置 | 推荐的新式选择器：`link`、`human`、`rules`，也可使用已注册方案 |
| `watcher_backend` | string | 部署配置 | `kimi`（当前唯一判定进程） |
| `watcher_params` | object | `{}` | Watcher 专属参数，见下文 |
| `watcher_states` | string[] | 能力全量 | 判定状态圈选：`complete`/`mistake`/`error` 的非空子集。能力上限 = 方案注册表 `supported_states`（2026-10 起三方案全三态；规则的失败票由「无运动判失败」规则产出）；出上限 400。未启用状态：自动判定头降为 `ongoing` 继续观察，人工点击 409，纠错等衍生能力联动关闭；`run_mode=vla` 或显式 `correction=true` 且未启用 `mistake` 时 400（保存的冲突默认静默丢弃）。**规则方案（rules）能力上限同为全三态**——各状态由对应规则/通道产出：`complete` 由归位规则（`home_judge`）、`error` 由无运动判失败规则（`motion_judge`）、`mistake` 由人工辅助点击使用；圈选了状态却未启用对应来源的 run 只是投不出该状态的票 |
| `watcher_type` | string | — | 兼容旧字段：`vlm`、`human` 或 `rules` |
| `judge_hz` | number | 部署配置 | Link/Kimi 判断频率，允许 `0.1..10` Hz；rules 复用为逐拍核对节奏（缺省 1s） |
| `enforce_stop` | boolean | `true` | Watcher 判定停止时是否实际停止运动 |
| `judge_initial_frame` | string | `instruction` | 判定参考首帧的来源（Link 专属，页面「判定首帧」三选一）：`instruction` = 每个子步（或纠偏）开始时重锁的帧；`task` = 整条 run 的第一帧，全程不变；`off` = 不带参考帧。旧布尔 `true`/`false` 仍接受（→ `instruction`/`off`）；非法值显式请求 400、来自平台默认则静默丢弃。判定消息帧序固定：CURRENT 三路（绿标签）→ 上一判定帧 PREVIOUS 前摄（琥珀标签，首判缺席，2026-09-19 起、无开关）→ INITIAL 参考帧（红标签，本条决定带不带） |
| `takeover_judge_equivalent` | boolean | `false` | 接管等效判定（系统设置 · 接管，可保存为平台默认）：实体键接管成功时按 `takeover_judge_equivalent_state` 同记一笔人工判定（等效网页按下该判定键——回放/日志的判定事件带 `triggered_by: "takeover"` 底稿，与真人按键可分辨，回看标注「接管触发」）。关（缺省）= 接管只是接管，回看标识保持「接管」，不挂任何判定标记 |
| `takeover_judge_equivalent_state` | string | `mistake` | 等效目标判定状态（仅主开关开时生效）：`complete`（完成）/`mistake`（纠错）/`error`（错误）。目标必须已在本次 `watcher_states` 圈选（方案能力上限 ∩ 圈选）内启用——显式请求冲突 400 教学报错；保存的默认冲突则静默关等效、不挡发车（与 `correction`×`mistake` 同款合并哲学）。仅对判定头有覆盖面的 run 记账（human watcher / 人工辅助判定开着的 VLM run） |
| `takeover_on_error` | boolean | `false` | 失败转接管：自动判定头（Link）确认 `error` 后**不自动停机**，转而按本 run 的接管设定发起人工接管（等价操作员按下「接管」—— `takeover_replay` 开着就先进 replay 相位、等回放调整并再次确认才交权；理由必填开着先扣门等理由）。判定与 run 继续，`complete` 照常终局；仅模型驱动 + 停机权有效的 run 生效。仅自动判定头支持，人工 Watcher 与规则 Watcher 显式赠送 400（人工的失败点击直接终局、规则无模型失败判定可转；保存的平台默认在两方案下静默丢弃） |
| `home_judge` | boolean | `false` | 归位判断（「完成票」规则槽位）：Link 勾选 = **规则兜底**（双臂「离位再收回」并连续带内停留达到判定时长触发时替换该轮判定为 complete）；规则方案（rules）= 判定来源之一（`home_judge` / `motion_judge` 至少启用一项，否则没有判定来源，恒 400 教学；无/关/默认均同）——规则方案下另依赖「完成」`complete` 判定状态圈选：未圈 `complete` 且未启用 `motion_judge` 时显式 `home_judge=true` → 400（归位弃权、run 无终局来源的活锁门禁；`motion_judge` 开着只圈 `error` 放行——超时 error 票可终结 run）；人工判定**不提供**规则兜底——显式 human+home_judge → 400（settings 幽灵值静默剥离） |
| `home_judge_settle_s` | number | `1.0` | 停留判定时长（秒，`[0.2, 10]`）：连续停留在归位带/球内本时长即判 complete——归位判断自己的判断逻辑（2026-09 v2），不再跟随别的判定方案的参数；慢节奏判定按 ≥2 判持续带内折算 |
| `home_judge_tolerance_deg` | number | `5.0` | 每关节零位容差（度，关节零位模式——未标定球心时）；底座旋转电机豁免。**wire 兼容键**：2026-09 v3 建制后球模式是唯一主用判定，容差只在「未标定缓冲档」生效，面板已收回不再呈现；球模式下服务端判定侧不参与 |
| `home_judge_pos_tol_m` | number | `0.0666` | 归位球半径（米，位姿球模式——已标定球心时） |
| `home_judge_ref_pos` | number[] \| null | settings | home 球心（米扁平表 左+右臂末端 xyz 恒 6 元）；省略落 settings 仓标定值。标定见 POST `/home-judge/calibrate` |
| `motion_judge` | boolean | `false` | 无运动判失败（2026-10，规则判定方案的**失败判定规则**）：双臂持续无运动（任一关节累计位移超 1° 记一次运动）达到 `motion_judge_timeout_s` 的判定轮替换该轮判定为 error——与归位触发同一滑窗确认通道。**仅规则方案**（Link 失败由模型判、人工头人判终局；非规则方案显式带 `true` → 400，settings 幽灵值静默剥离）；依赖「失败」`error` 判定状态圈选——未圈 `error` 显式 `true` → 400（保存的冲突默认静默丢弃） |
| `motion_judge_timeout_s` | number | `10.0` | 无运动判定时长（秒，`[1, 300]`）：持续无运动本时长即判 error——无运动判失败规则自己的判断逻辑，不跟随别的判定方案的参数；按判定节奏折算看数（规则头内部固定 0.2s/拍）且 ≥2 判 |
| `thinking` | boolean | 部署配置 | 判定思考总开关（2026-10 车道退役后思考轴只剩 judge：`thinking_judge` 缺省继承本键）；不再控制 Monitor——观察思考见 §3.4.1 `monitor_params.thinking` |
| `thinking_judge` | boolean | 部署配置 | 判定（judge）阶段是否启用 thinking；旧 `thinking_mid` / `thinking_long` 键（2026-10 随死车道退役）已改由 Monitor 侧 `monitor_params.thinking` / `thinking_long` + 部署 env `VLM_MONITOR_THINKING` / `VLM_MONITOR_THINKING_LONG` 接管 |
| `vlm_source` | string | 按已有配置解析 | `brain` 使用 Brain 默认视觉模型。 `independent` 使用独立模型。Link 支持两种来源 |
| `vlm_base_url` | string | Brain 默认视觉模型 | 独立判定模型的 API 地址，与模型名成对配置 |
| `vlm_model` | string | Brain 默认视觉模型 | 独立判定模型名，与 API 地址成对配置 |
| `vlm_api_key` | string | — | 单次任务密钥，不持久化到 `/settings` |

推荐使用 `watcher_scheme + watcher_backend`；`watcher_type` 仅用于兼容旧调用。字段组合互相矛盾时接口返回 `400`。

> **规则判定（rules，2026-09；2026-10 增列失败规则与三态圈选）**：`watcher_scheme=rules`（运行时 wire `watcher_type=rules`）。不调模型：**无需 vlm_\* 配置**（vlm 必填门仅 vlm wire 类型）；`home_judge` / `motion_judge` 至少启用一项（判定来源）；模型概念（mid/long 记忆车道、thinking、初始帧、纠错）一律不参与——保存的 Link 默认在规则方案下静默剥离，显式带矛盾键（`takeover_on_error` / `correction` / 显式长期键 `long_memory_bridge`·`long_memory_builtin`·`long_memory_mode`）→ 400 教学。**`human_assist` 与 Link 同语义受理**（规则是自动判定头的一档，人工辅助 = 叠加的人侧覆盖通道：人可确认完成推进子步/终局，判定来源仍是启用规则）。**判定状态能力上限 = 全三态**（2026-10：完成票由归位规则产出、失败票由无运动判失败规则产出且依赖 `error` 圈选、纠错态由人工辅助点击使用；人侧未圈选状态的点击按 `watcher_states` 圈选口径 409）。判定轮每拍合成 ongoing 票（内部固定 0.2s/拍采样，节奏是实现细节非面板参数——「进入归位区 + 连续停留达到 `home_judge_settle_s`」「持续无运动达到 `motion_judge_timeout_s`」是用户语义），规则触发即投 complete / error，走 Link 同款滑窗确认（`link_confirm_n` / `link_confirm_window`）与 `enforce_stop`。规则槽位建制见 WATCHER_CONTRACT §6.1；未来更多辅助规则同位建制。

> Link 在整栈部署下按请求字段、保存的平台默认、部署环境变量、Brain 的默认视觉模型依次解析。Link P12a 支持 Brain 默认模型和独立模型。首次判定会检查首 token 的 A/B/C/D 分数，模型不支持时使用同一个模型做 JSON 判定。认证、限流和服务故障进入既有错误处理。Wall Brain 需要专用打分端点。独立配置只有一项时返回 `400`。使用 Brain 时会在运行受理前检查默认模型的图像能力，服务不可用或模型只支持文本时返回 `503`（`brain_vision_unavailable`）。请求同时传空字符串可清除本次运行继承的已保存地址和模型，部署环境变量仍有效。

`watcher_params` 支持：

- Link/Kimi：`judge_hz`、`mid_term_s`、`long_term_midterms`、`thinking_judge`、`enforce_stop`、`vlm_base_url`、`vlm_model`、`vlm_api_key`、`long_memory_bridge`、`long_memory_builtin`（旧键 `long_memory_mode` / `long_lane` / `memory_vlm_*` / `thinking_mid` / `thinking_long` 已退役——2026-10，服务端仍按遗留映射/静默受理）。
- 规则（rules）：`link_confirm_n`、`link_confirm_window`、`enforce_stop`、`confirm_n`、`watcher_states`、`home_judge`（连同旋钮 `home_judge_settle_s` / `home_judge_pos_tol_m` / `home_judge_ref_pos`；`home_judge_tolerance_deg` 未标定缓冲档兜底，球模式不参与）、`motion_judge`（连同判定时长 `motion_judge_timeout_s`）。采样节奏不是面板参数（内部固定 0.2s/拍）；`judge_interval_s` 显式请求仍 wire 兼容保留（保存的 Link 节奏默认在规则方案下静默剥离）。

同一参数同时出现在顶层和 `watcher_params` 时，顶层显式值优先。未知的 `watcher_params` 会作为元数据保留，但不会自动成为可执行配置。

### 3.3 记忆与长程任务参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `memory` | boolean | — | 旧兼容字段，相当于外部中期记忆开关 |
| `mid_lane` | boolean | 见方案 | 启用中期记忆通道 |
| `long_lane` | boolean | — | **已退役（2026-10）**：进程内长期压缩车道下线——单独携带按遗留映射 = 旧默认桥的无操作语义；与显式 `long_memory_bridge`/`long_memory_builtin` 同存 = 400 教学 |
| `mid_term_s` | number | 部署配置 | 中期窗口秒数，允许 `1..300` |
| `long_term_midterms` | integer | 部署配置 | 每次长期总结包含的中期段数，允许 `1..60`（2026-10 起由 Monitor 消费：内置长期开启时 Monitor 每几段叙述压一封 tier=long 汇报） |
| `long_memory_bridge` | boolean | `true` | **长期记忆·通讯路（2026-10 重设计，两路独立可多选）**：读大脑权威副本（`<RUNS_ROOT>/long_memory/<scope>.txt`，大脑经 `long_memory_update` 邮件维护；小脑只读不判断）。与 Monitor 无关。仅 Link 自动判定头支持（`watcher_type=vlm`）；规则/人工头显式带 = 400，保存默认静默剥离 |
| `long_memory_builtin` | boolean | 模型判定且 Monitor 开启时为 `true` | **长期记忆·内置路**：选择 Monitor 输出的内容——Monitor 每几段叙述压一封 tier=long 汇报，watcher 判定时从 run 自留信箱读进上下文。需要开启 Monitor（`monitor=mid_term`；显式 builtin + 显式 monitor=none = 400 教学，非显式监视静默点亮）。两路都开 = 都加进判定上下文；都关 = judge 只看当前信息 |
| `long_memory_mode` | string | 未显式 = 旧语义 | **旧三档键（2026-10 重设计退役，遗留受理）**：`bridge`→`long_memory_bridge=true`；`builtin`→`long_memory_builtin=true`（bridge 路关）；`off`→两路全关。与显式新键同存 = 400 教学；仲裁序：显式新键 > 显式旧键 > 保存的新键 > 保存的旧键 > 默认（模型判定开启 Brain；Monitor 开启时也开启长期摘要） |
| `memory_vlm_base_url` | string | — | **vestigial（2026-10 静默受理不消费）**：原 watcher 进程内记忆车道（builtin 长期压缩）的专用端点——车道整链退役后无消费者，`/run` 收到不报错也不生效。内置路长期压缩的模型通道走 Monitor（`monitor_vlm_*` 三件套） |
| `memory_vlm_model` | string | — | **vestigial（2026-10 静默受理不消费）**：同上，无消费者 |
| `monitor_vlm_source` | string | 按已有配置解析 | `brain` 使用 Brain 默认视觉模型。 `independent` 使用独立模型 |
| `monitor_vlm_base_url` | string | Brain 默认视觉模型 | 独立监视模型地址。与 `monitor_vlm_model` 成对填写，两项都留空时使用 Brain，支持保存为平台默认 |
| `monitor_vlm_model` | string | — | 监视模型名；单填其一 `400` |
| `monitor_vlm_api_key` | string | — | 监视模型密钥：**不落盘不记默认**（settings 不收、run.json 不回显），只随 `/run` 传输——选 VLM 方案时可随任务卡交付（卡片是显式交付通道）；缺省走监视进程 env 兜底 `VLM_MONITOR_API_KEY → VLM_WATCHER_API_KEY（兼容）→ CEREBELLUM_VLM_API_KEY` |

中期记忆唯一棚是 Monitor（§3.4.1）；长期记忆两路独立开关默认「通讯开、内置关」（见上表）。Human 默认不启用外部记忆；需要时显式传 `memory: true` 或 `mid_lane: true`（遗留映射）。

### 3.4.1 Monitor 监视参数（2026-09，中期记忆的唯一棚；与判定方式正交）

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `monitor` | string | 见方案 | 监视方案：`mid_term` = 独立监视进程的中期观察；`none` = 本 run 无监视。缺省承接现行行为——Link 开中期（Monitor 承接，watcher 进程内 lane 随之上关）、规则/人工关。旧 `mid_lane`/`memory` 布尔键按映射兼容（true→`mid_term`、false→`none`；显式两给矛盾 = 400 教学） |
| `monitor_params` | object | `{}` | 监视参数信封（仅 `monitor=mid_term` 消费）：`mid_term_s`（中期窗口秒，1..300，缺省沿用 `mid_term_s` 请求键/部署值）、`mid_frames`（每帧批窗口帧数 1..30）、`watch_rules`（监视规则，一行一条，≤20 条每条 ≤200 字）、`report_level`（阶段汇报邮件等级 1..3，缺省 3）、`alert_level`（规则命中邮件等级 1..3，缺省 1）、`alert_cooldown_s`（同规则命中冷却秒，缺省 60）、`thinking`（**观察思考，2026-10 自成一体，缺省关**：监视开即恒显式布尔——服务端不回看判定侧顶层 `thinking` 键或部署 env）、`thinking_long`（**压缩思考，仅内置长期档**：`long_memory_builtin` 开启时 Monitor 压 tier=long 汇报的思考开关，缺省继承监视总开关；旧 `thinking_mid` 键已退役）、`vlm_base_url` + `vlm_model`（请求级覆盖，缺省链 = `monitor_vlm_*`，不回退判定），未知键原样透传（`vlm_api_key` 除外——密钥走顶层 `monitor_vlm_api_key`，塞信封 `400`：run.json 整包回显信封会落盘泄密） |

建制语义（详见 WATCHER_CONTRACT §4.3）：

- 监视开的 run，**中期证据唯一来源 = Monitor 邮件**——watcher 进程内记忆
  车道（中期总结器 + 进程内长期压缩）已整链退役（2026-10）；长期记忆两路
  独立开关与 Monitor 各自正交：`bridge`（大脑权威副本）与监视无关；
  `builtin`（Monitor tier=long 汇报）**需要**监视——显式 builtin + 显式
  `monitor=none` = 400 教学，非显式监视时静默点亮 `monitor=mid_term`
  （排在监视模型三件套门之前，缺端点的 400 因此带着可执行的修正动作）。
- Monitor 依次读取 `monitor_params.vlm_*`、`monitor_vlm_*` 和 Brain 默认视觉模型。单填地址或模型名返回 `400`。独立监视配置只作用于 Monitor。
- `run_mode=vla`（无判定进程）显式开监视 → 400；非显式时静默 none。
- 阶段汇报走 `level=3` 常态；`watch_rules` 命中发 `monitor_alert` 重要件
  （`level=1`，同规则按冷却去重）；所有邮件**抄送自己**落 run 自留信箱
  `<run>/monitor_inbox.jsonl`——Link 判定头的中期上下文即读此信箱
  （规则/人工头不消费中期上下文）。邮件身份：`mail_identity_name`（缺省
  「小脑监视」）+ `mail_identity_addr`（缺省空 = 自留哨兵）——平台
  settings 键，随 `/run` 铺底。

### 3.4 Brain、任务 ID 和分组

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `brain_url` | string | — | 由上层 Brain 代码随本次 `/run` 自动附带的回调地址；平台不保存/不使用环境变量默认，缺省仅落本地 outbox |
| `brain_id` | string | — | 由上层 Brain 代码附带的可选署名；缺省为空 |
| `task_id` | string | 自动生成 | 自定义任务 ID |
| `group_id` | string | — | 已存在的长程任务组 ID |
| `group_name` | string | — | 新建任务组名称，最多 80 字符 |
| `card_id` | string | — | 数采溯源：本轮按哪张任务卡片执行（`^tc-[0-9a-f]{16}$`，来自 `/cards` 导入/生成）；进 run.json、录制 manifest 与 `/tasks` 列表 |
| `operator_id` | string | — | 数采溯源：谁执行本轮（`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`）；空 = 未署名 |

`task_id` 和 `group_id` 最多 64 字符，必须以字母或数字开头，只允许字母、数字、点、下划线和连字符，且不能包含 `..`。

首次调用可传 `group_name`，从响应中取得 `group_id`；后续子任务传回同一 `group_id`：

```bash
curl -sS -X POST "$CEREBELLUM_URL/run" \
  -H 'Content-Type: application/json' \
  -d '{
    "task": "clear the table",
    "detail": "move the banana to the tray",
    "group_name": "table-clear-01",
    "run_mode": "joint",
    "cycles": 30
  }'
```

任务组查询和关闭：

```bash
curl -sS "$CEREBELLUM_URL/groups"

curl -sS -X POST "$CEREBELLUM_URL/groups/GROUP_ID/close" \
  -H 'Content-Type: application/json' \
  -d '{}'
```

已关闭的任务组不能继续提交任务。

## 2.3 运行中 Plan/任务队列热编辑

每次 `/run`（包括只传 `instruction` 的单指令模式）都会在任务目录建立一个
`plan.json`。单指令就是只有一个 active step 的特殊 Plan，因此其他 Agent 可以用同一
套接口在运行过程中读取或切换指令，不必先终止再启动。

```bash
# 读取当前运行任务的完整 Plan（也可显式 ?task_id=RUN_ID）
curl -sS "$CEREBELLUM_URL/plan"

# 按唯一 task_id 读取/编辑
curl -sS "$CEREBELLUM_URL/tasks/RUN_ID/plan"

# 修改当前 active step；省略 step_id 时默认当前 active 步
curl -sS -X PATCH "$CEREBELLUM_URL/plan" \
  -H 'Content-Type: application/json' \
  -d '{"operation":"switch","instruction":"把红色方块放进黄色区域","expected_revision":3}'

# 在队尾追加尚未执行的步骤
curl -sS -X POST "$CEREBELLUM_URL/tasks/RUN_ID/plan" \
  -H 'Content-Type: application/json' \
  -d '{"operation":"append","instructions":["收回右臂","等待人工确认"]}'
```

支持的 `operation`：

- `update` / `switch`：修改 active 或 pending step 的文本；active 修改会在下一运动
  cycle 边界热切换，当前在飞 chunk 会按既有抢占规则取消。
- `append`：追加 pending steps（总数上限 20）。
- `replace_pending` / `clear_pending`：只替换或清空未执行的后缀。
- `replace`：一次替换 active 文本及其 pending 后缀，已完成历史保留。
- `remove`：删除一个 pending step。

响应包含完整 `plan`、`task_id`、`revision`、`active_instruction` 和
`current_instruction`。建议客户端把上次响应的 `revision` 作为
`expected_revision` 回传；版本不一致时服务端返回 `409` 和最新 Plan，避免两个
Agent 覆盖彼此的修改。已完成步骤、纠偏 overlay、非当前任务以及不存在的 Plan 均会
被拒绝修改。需要人工收尾时，原有 `POST /stop`、`POST /terminate`、`POST /pause`、
`POST /resume` 仍然有效。

### 3.5 grounding（SAM3 目标框定位，可选）

非空 `grounding_prompt` 即开启：motion loop **每次调用 VLA 之前**用 SAM3 对
**三路相机**（`camera_front` / `camera_left` / `camera_right`）并发做指定物体的
检测框定位（3 路并发，开销约等于一次推理 ~0.1–0.3s；整体有界等待 5s）。

- **纯观测，不影响控制流**：每路检出与否都会照常调用 VLA；未检出只在 `vla.log`
  留下 `cycle_grounding` 事件（该路 `found=false`）。SAM3 服务不可达或超时（>5s）
  同样只记录，不会中断任务。
- **prompt 是短语级物体描述**（≤200 字符），如 `"red cup"`、`"zip-tie head"`；
  `grounding_threshold` 默认 `0.5`，`0.3` 宽松（实例多但含误检）、`0.7` 严格。
- SAM3 服务地址走 motion 的部署配置（`robot.yaml` 的 `services.sam3` 或环境变量
  `SAM3_GRPC_ADDR`），不是 `/run` 的请求字段。

每拍产物（落在 `<run_dir>/grounding/`）：

- `latest.json`：最新一拍的 `{cycle, prompt, updated_unix_ms, stage_ms, views}`——
  `views` 按相机名（`camera_front` 等）给出 `{found, box, score, count, image_size,
  wall_ms, inference_ms, overhead_ms, annotated, error}`；`box` 为该路 Top-1 框
  `[x0, y0, x1, y1]`（原图像素坐标），`image_size` 为该路原图 `[W, H]`；
  `wall_ms` 是客户端整次调用（jpg 编码 + LAN RPC + 解码 + 排队），
  `overhead_ms = wall_ms − inference_ms` 即模型之外的链路开销；
- `grounding-<front|left|right>-<cycle>-<ms>.jpg`：各路画框标注图（合计保留最近
  60 张，自动淘汰更早的）。

实时查询（测试平台三个预览画面的叠加层用的就是这个接口）：

```bash
curl -sS "$CEREBELLUM_URL/grounding/<task_id>"
# 200 {"ok": true, "task_id": ..., "cycle": 3, "views": {"camera_front": {"found": true, "box": [...]}, ...}}
# 404 {"error": "no grounding data"} — 本次未开 grounding，或第一拍尚未落地
```

`run.json` 会记录本次的 grounding 启动快照（`grounding: {prompt, threshold}`），
未开启时为 `null`。两个字段也支持 `/settings` 持久化默认。

## 4. Watcher 示例

### 4.1 Link/Kimi

```json
{
  "instruction": "pick up the blue cup",
  "run_mode": "joint",
  "watcher_scheme": "link",
  "watcher_backend": "kimi",
  "judge_hz": 0.4,
  "cycles": 30
}
```

### 4.2 Link 只观察、不执行自动停止

```json
{
  "instruction": "pick up the blue cup",
  "run_mode": "joint",
  "watcher_scheme": "link",
  "watcher_backend": "kimi",
  "enforce_stop": false,
  "cycles": 30
}
```

### 4.3 Human Watcher

启动：

```bash
curl -sS -X POST "$CEREBELLUM_URL/run" \
  -H 'Content-Type: application/json' \
  -d '{
    "instruction": "pick up the blue cup",
    "run_mode": "joint",
    "watcher_scheme": "human",
    "cycles": 30
  }'
```

人工提交判断：

```bash
curl -sS -X POST "$CEREBELLUM_URL/verdict" \
  -H 'Content-Type: application/json' \
  -d '{"verdict":"complete","note":"task completed"}'
```

`verdict` 可取 `complete` 或 `error`。`POST /human-assist`（人工辅助覆盖通道）同口径。

**双击即判（2026-10）**：`confirm: true` 随请求 = 显式确认手势，服务端一击
直接达成 `active_confirm_n`（不再攒 1/N→N/N 连击窗口）——判定页按钮与实体
判定键（SW 系列）500ms 内同向两击自动携带，双击即触发/终结判定。触发底稿
随 drop 落 `trigger: "double_click"`（回放/审计可分辨双击直判与攒满确认）；
模型（vlm）/规则（rules）/人工（human）三种判定方式按 `watcher_type` 完全
解耦，本手势仅属人工侧确认语义，与 AI/规则判定头无涉。换向拦截、陈旧步戳
（`stale_step`/`stale_correction`）、已武装 pending 的护栏在双击路径上
照旧生效。

## 5. 运行状态与控制

### 5.1 查询状态和日志

```bash
curl -sS "$CEREBELLUM_URL/status"
curl -sS "$CEREBELLUM_URL/config"
curl -sS "$CEREBELLUM_URL/logs?task_id=TASK_ID&stream=vla"
curl -sS "$CEREBELLUM_URL/logs?task_id=TASK_ID&stream=watch"
```

邮件有两个读口，别混用：

- `GET /mail?offset=<n>` —— outbox 的**字节游标 tail**（跟着看新行）；
- `GET /mails?task_id=TASK_ID&scope=run|all` —— **一封封邮件分别是什么**：
  返回 `{out: [...], in: [...]}` 两栏邮件节点（等级/类别/收发/投递/摘要 + 完整
  信封），形状与回放 F12 Mails 轨道同源。`scope=run` 只收本 run 关联键命中的件，
  `all` 收本机全账；单栏上限 120 封，`sources.{out,in}` 带
  `matched/listed/omitted` 如实分账。语义见 `MAIL_PROTOCOL.md`「直播收发两箱」。

```bash
curl -sS "$CEREBELLUM_URL/mails?task_id=TASK_ID&scope=run"
```

WebUI 的实时日志和视频是展示通道，不是额外的动作控制链。VLA 推理使用平台向后端建立的长连接；WebRTC 视频服务通常使用独立端口，不通过 `/run` 请求上传图像。


大脑确认动作使用 `decision/correction/correction-complete`，提供 `expected_revision`
（runtime 版本）、`expected_plan_revision`、`step`、`authority_epoch` 和 `correction_episode`。
队列修改使用已有 `edit` 路由，`expected_revision` 指 Plan 版本；两类版本不可混用。

### 5.2 暂停、继续、终止

```bash
curl -sS -X POST "$CEREBELLUM_URL/pause" \
  -H 'Content-Type: application/json' -d '{"reason":"inspection"}'

curl -sS -X POST "$CEREBELLUM_URL/resume" \
  -H 'Content-Type: application/json' -d '{}'

curl -sS -X POST "$CEREBELLUM_URL/terminate" \
  -H 'Content-Type: application/json' -d '{"reason":"operator requested"}'
```

### 5.2.1 接管 ⇄ 取消接管：模型 run 运行中人工遥操切换（可逆）

```bash
curl -sS -X POST "$CEREBELLUM_URL/takeover"
```

只对 `execution_scheme=model` 的活动 run 有效（人工遥操 run / 空闲 409）。同一个
端点是**切换语义**，回执 `takeover` 字段区分方向：

- 未接管 → `requested`（受理接管）；交接中再点 → `cancelled`（取消交接）；已接管
  再点 → `resumed_model`（取消接管，模型恢复驱动）。

**接管**（WebUI 运行控制条下方「🕹 接管」按钮）后：

1. 平台落接管哨兵（`/tmp/vla_takeover_<task_id>`），运动环在抢占门立刻取消在飞 chunk
   并**原地悬停**——不推理、不烧 cycle，落悬停应答哨兵
   （`/tmp/vla_takeover_hold_<task_id>`）。进程、指令清单、cycle 预算**全程不变**；
2. run 线程轮询到悬停应答（确认机械臂已收手）后切换控制源。
   motion RPC 先查厂商当前 task 类型：如果真是厂商 `TASK_TYPE_INFERENCE`，
   直接复用原生 `INFERENCE_TAKEOVER + REALTIME_START`；小脑 VLA 实际是
   `TASK_TYPE_SDK`（该固件会拒绝对 SDK 任务发 inference takeover），则
   **保留同一 SDK task 和心跳**，只热切厂商 `ENDPOSE_TELEOP`
   控制器矩阵（从臂笛卡尔 + 主臂重力补偿），随后调用
   `/databridge/enable_control(true)` 把**双臂与夹爪整条交给厂商 databridge**
   ——与厂商 webUI「遥操模式」同一条通路（同进程内 C++ 直通、无小脑中继）。
   这是默认通路（`CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=databridge`，2026-09-17
   用户决策「全套与厂商一致」）：小脑桥此时只订阅（轨迹录制 / teleop_diag /
   「主臂在动但从臂没动」存活观察），不发布任何指令，也**不再做夹爪软离合**，
   System0 抓夹反转开关在该通路下不生效；`enable_control` 不可达时同一次接管
   内自动回落小脑桥。要保留软离合与反转开关，置
   `CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge`（下一步生效，可写站点
   `deploy.env`）。不创建
   PURE task：实机厂商日志证实此固件的 PURE START
   会无条件插入 `ALL_HOMING`，即使 `need_homing=false` 也会将主臂、
   从臂、夹爪全部归零。衔接平滑：
   主从跟随开着时主臂本就在实时镜像从臂、可直接上手；跟随未开时 motion 先做
   「主臂映射对齐」——借 INFERENCE_FOLLOW 控制器矩阵把从臂当前位姿持续喂给
   主臂 QPIK，`CEREBELLUM_MOTION_TELEOP_ALIGN_S` 收敛窗（默认 **1.0 s**，置 0
   关闭）后主臂已就位，投送线程**持续到接管通路投入才收手**——对齐与接管
   之间没有悬空帧。**交权确认就是按钮/实体键本身**（2026-09-16 起不再等待
   双扳机达到 95%，本条旧文案已更正）：对齐完成即切 mode 13，双臂立即接管、
   机械臂可直接运动。`bridge` 通路下交权本身不写夹爪目标：桥先锁住两侧从
   夹爪的实际位置，进入接管后，各侧扳机实际移到本侧当时开度对应值 ±5% 内才
   独立接通连续控制（命中判定已前移到扳机回调内即时完成，不再等 160Hz 线程
   下一拍），避免例如 65% 开度因快速扫到 100% 而跳变；`databridge` 通路下夹爪
   为厂商扳机原始直通，交接瞬间可能跳变（厂商自己的接管同样如此）。
   随后 `takeover.phase` 翻 `active`；
3. run 本体**不结束**：观测 / 录制 / watcher 判定继续；遗留的暂停哨兵自动解除；
   任务队列 / 当前执行步骤直播**不变**——唯一变化是机械臂驱动从 VLA 换成人工。

> **与厂商原生遥操的逐项对照**（同控制器模式/同控制域的证据、差异清单 D0–D6、
> 「databridge 只有全局 enable、没有 per-gripper enable，所以『臂走厂商直通 + 夹爪
> 软离合』目前不能同时成立」这一硬约束，以及上机实测的决策树）见
> [历史说明已归档；当前开发规范](../development.md)；
> 在机探针与 A/B 度量工具见 [`cerebellum/motion/README.md`](../../cerebellum/motion/README.md) 的「跟手度工具链」。

**取消接管**（active 时按钮翻为「↩ 取消接管」）：

1. 平台按实际接管类型收尾（owner 校验）：原生快速接管用带
   `REALTIME_START` 的 `INFERENCE_TAKEOVER` STOP；SDK/VLA 先关小脑接管桥
   （并确保 databridge 控制关闭），再原地恢复从臂推理矩阵（主从跟随开着则恢复 FOLLOW
   矩阵）。收尾成功后才撤哨兵；失败则模型继续悬停，
   避免模型/遥操双驱动权冲突，操作员可再点重试；
2. 悬停中的运动环在 0.2 s 内感知，同一进程、同一 cycle 预算**无缝恢复模型驱动**
   （SDK 会话未退出，无重建窗口；主从跟随开着时主臂继续镜像从臂）；
3. 遥操拉起失败时相位记 `failed`（`takeover.error` 携带原因）且**模型自动恢复
   驱动**，操作员可再次点击接管重试。

之后的任何收尾（`/terminate`、判定终局）走既有路径并**自动 STOP 厂商遥操任务**，
操作员松手后机械臂不滞留在遥操模式；`home_on_stop`（缺省开）时退出遥操后**连带
自动关节回零**（见 §2.1.1）；终止 `active` 接管的 run 不做 SafeStop（驱动
权已不在平台）。`manual`（运动执行方案=人工）的 run 启动的主臂遥操与接管是
**同一条入口、同一个执行通路**（`ENDPOSE_TELEOP` + 默认交权厂商
`databridge`，不发厂商 PURE 任务——厂商 PURE START 会无条件插入
`ALL_HOMING`），启动不回零；`databridge` 通路下夹爪为厂商原始直通、System0
抓夹反转开关不生效，需要反转时置 `CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge`
（该通路保留 soft-pickup 与反转，桥每次建立时读取开关，退出再进遥操即翻转）。
STOP 时收桥、realtime 回 IDLE 并释放
SDK 会话。非主臂遥操设备（手套/摇杆）或 `CEREBELLUM_MOTION_PURE_DIRECT=0`
时回落厂商 PURE 路径。快照 `takeover` 字段只在存在接管态时出现。

### 5.3 安全停止

```bash
curl -sS -X POST "$CEREBELLUM_URL/stop" \
  -H 'Content-Type: application/json' \
  -d '{"reason":"operator stop"}'
```

`/stop` 和 `/terminate` 是软件层停止，不能代替机器人实体急停。

按任务控制可使用 `POST /api/v1/runs/{id}/stop` 或 `/terminate`，请求须带当前
`expected_revision`，仍受运行态 authority epoch 校验。任务已结束或已切换时返回
409 `stop_scope_expired`，不会把旧任务的停止转发到当前设备。全局 `/stop` 保留原有停止入口。

按任务停止响应中的 `runtime.phase=stopped` 表示逻辑运行态已停止；物理回执在 `legacy` 中。
`legacy.pending=true` 或 `terminal=false` 都不证明设备停稳；物理未确认或范围已过期时，
响应保留原回执并返回 `ok=false`。需要有界等待物理确认时，使用 `/stop` 的 `wait_s` 参数，
检查停止回执的 `terminal`、`stop_unconfirmed` 和 gateway 状态。

## 6. 持久化默认设置

`/run` 未显式传入的安全配置项可以从 `/settings` 继承；请求中的显式值（包括 `false`）优先。

```bash
# 查看
curl -sS "$CEREBELLUM_URL/settings"

# 更新部分默认值
curl -sS -X POST "$CEREBELLUM_URL/settings" \
  -H 'Content-Type: application/json' \
  -d '{
    "vla_backend": "default-vla",
    "cycles": 20,
    "judge_hz": 0.4
  }'

# 恢复默认
curl -sS -X POST "$CEREBELLUM_URL/settings" \
  -H 'Content-Type: application/json' \
  -d '{"reset":true}'
```

任务文本、任务 ID、分组 ID 和 `vlm_api_key` 等不会作为普通运行默认值持久化。

## 7. 录制与回放

要保存视频媒体，在 `/run` 中传：

```json
{
  "instruction": "pick up the blue cup",
  "run_mode": "vla",
  "cycles": 10,
  "recording": true
}
```

任务会生成对应回放记录；媒体和清单可通过服务的 `/recordings/...` 资源路径读取。生产环境应按任务响应中的 `task_id` 关联回放文件。

### 7.1 录制包与兼容 bag 管理（勾选录制后可用）

生产默认使用平台自研录制：ReplayStore 在同一时间轴保存三路相机 JPEG、完整双臂
状态、命令轨迹和模型/Watcher 日志，收割时编码 MP4，并在包内生成
`native_episode.json`。该索引显式声明与 `infra/rosbag-parse` 对齐的话题映射，
保留源时间戳和新增字段；不依赖 `/bag_recorder/recorder_act`。

若必须给旧系统生成厂商 bag，可显式设置
`CEREBELLUM_MOTION_RECORD_BACKEND=ros2`，再使用下方兼容管理面：

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/recordings/<task_id>/vendor_bag` | 实时完整性校验 + 厂商队列视图；404=无包或未录制，502=motion/厂商侧不可达 |
| `POST` | `/recordings/<task_id>/vendor_bag/upload` | 一键上传（body 可带 `bag_names`，缺省只传本 run 的 bag）；无凭证时厂商返回 `failed_bags` |
| `POST` | `/recordings/<task_id>/vendor_bag/delete` | 点名删除厂商队列 bag（缺省本 run 的）；平台面不支持全清 |

manifest 的 `vendor_record.record_backend` 透出后端实现名：`native` 表示平台自研
包，`ros2` 表示厂商兼容路径，`mock` 仅用于离线测试。自研包以
`native_recording.episode` 指向 `native_episode.json`，下游解析器可据此选择原生
适配器，而不再把它误判为缺失的厂商 bag。

**云端 rosbag-parse 标准 bag（`manifest.standard_bag`）**：勾选录制后，收割会额
外导出 `cerebellum_<task_id>.tar`（rosbag2 sqlite3），与 `infra/rosbag-parse`
的 `data_parse_ros2.py` 契约对齐（对 v260908.01 实测可解析）：三路相机
CompressedImage 原始 JPEG + header 时间戳、双臂 `/{left,right}_arm/state/end_pose`
（PoseStamped）、`/state/joint`（JointState，`effort` 携带**关节电流**
`joints_cur`——上游 JointState.effort 全程贯通，输出侧 `follow_*_joint_cur`
实测非空；上游缺省则如实为空）、`/gripper/state/{left,right}`、
`/{left,right}_arm/wrench_ext_local`、一次性 `/instruction_data` +
开头一条 `/instruction_runtime_event`（`init_default`，parser 会优先用它构建
指令区间）；平台日志（vla/watcher/robot_rpc/takeover/asr/mail 等）以
`/cerebellum/logs/*` 话题随车（当前 parser 忽略未知话题，未来升级可直接消费）。
记账块含 `ok`/`file`/`topics`/`log_topics`/`optional_topics`/`error`
——「导了但失败」与「没导」可分辨；失败不影响收割落包。
`CEREBELLUM_STANDARD_BAG=0` 可整体关闭。

**接管段语义（@TAKE_OVER_MODE@）**：run 内存在**已闭环**接管会话（激活过且
模型已恢复）时，包名自动带 `@TAKE_OVER_MODE@` 标记并附 `/take_over_data`
消息流——`infer` 与 `takeOver`（`triggerSource` 取接管发起来源，平台接管
均为人工触发）严格成对交替、边界时间戳即事件时刻，配合一条
`human_take_over/entered_takeover` 事件；parser 据此选择 take_over 分支并输出
`take_over_frame_count`/`take_over_percentage`。会话起止取
`takeover.jsonl` 的 `active_at_unix_ms` / `teleop_stopped_at_unix_ms`
（遥操物理退出时刻，缺失回落事件落盘时刻）；发起失败或激活前取消的会话
**不产区间**（模型驱动权未曾让出），此时包包名回到普通形态。

**业务标签（/diversity_data）**：一条自由 JSON 落 `diversity.json.diversity`
——`source: "cerebellum"` + manifest 同名同源的 `task`/`detail`/`run_mode`/
`vla_backend`/`card_id`/`operator_id`/`grounding_id`（空值键不落）+
`instruction`。make_report 不消费该键，属随包档案性质。`/calibration_data`
刻意**不发**：平台录制包上下文不存在持久化的标定文件，伪造会污染数据集；
parser 容忍其缺省。

**标准 bag 上传（`POST /recordings/<task_id>/standard_bag/upload`）** 接收 `{"bag_name"?: str, "timeout_s"?: number}`。默认上传任务 manifest 指向的 tar。

云端上传须显式设置 `CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG`，指向部署者填写的私有 OSS、STS 或预签名 PUT 配置。完整步骤见 [录制上传配置](../../DEPLOY.md#recording-upload)。未配置时录制保留在本地，自动上传不入队，直接上传已有 tar 时返回 501。每次上传尝试在包内追加 `standard_bag_upload.jsonl`，结果写入 `manifest.standard_bag.upload`，可独立于导出结果查询。

**标准 bag 缺失自愈（`standard_bag_repair.py`）**：收尾进程中途被杀的崩窗包
（孤儿 `_finalize_job.json`、manifest status=error、`ended_at_unix_ms` 有空）
会出现「盘上有数据、账上没标准 bag」——上传/入队报 404「该任务没有标准 bag」。
`upload`/`enqueue` 两条通道在取不到 bag 名时**先自动修再继续**（修得成直接走
原上传路径，修不成维持 404 并在响应里附 `repair` 诊断）；另有显式端点
`POST /recordings/<task_id>/standard_bag/repair`（body `{"enqueue"?: true,
"force"?: bool}`）把修复报告+可选入队一步做完。修复两种形态：盘上已有
`cerebellum_<task_id>*.tar` 现物 → 只补 manifest 记账（attach，毫秒级）；否则从
`state.json` samples（缺失时按 `frames/sample-<ms>-<seq>` 目录名重建）走
`build_standard_bag` 正常重导（rebuild，分钟级，源 JPEG 已去重的包自动回落
MP4 解码）。rebuild 成功后顺带补崩窗缺的 `ended_at_unix_ms`/`duration_s` 账。
安全守则：record_video 未勾选/无任何帧数据的包如实跳过；新鲜（10 分钟内）收尾
标记的包让位给活的收尾；rebuild 失败一个键都不落 manifest（不制造「账上有
bag、盘上没 tar」的更差局面）；修复全程进程内串行闸，HTTP 并发点「上传全部」
不造 IO 风暴。运维整树批跑（修完务必经平台 API 入队，**绝不外进程直写队列
文件**——upload_queue 是构造时载入一次的进程内存态）：

    cd /opt/xr-cerebellum/platform && /opt/xr/py_env/bin/python \
        -m standard_bag_repair /data/cerebellum/task_packages [--dry-run] [--json]

**人效账本（episode_stats）**：上传成功时（对齐 upstream recorder 在删除可能
发生之前上报 duration 的模式）把 `operator_id`/`duration_s`/起止时间戳随
`task_id` 一起落 append-only 账本
`<RECORDINGS_ROOT>/episode_stats.jsonl`（每包一行、KB 级、水位回收永不删
——账本在 root 顶层，水位只动包目录内部的可再生物）。这样整包删除/换机
后人效统计（按操作员求和时长）仍有完整依据。可选云端上报通过
`CEREBELLUM_EPISODE_STATS_CONFIG` 显式指定私有 JSON 文件。

    {"url": "https://pd.example.com/api/device/episode/uploaded",
     "device_sn": "robot-001",   # 可选；缺省 hostname
     "token": "..."}              # 可选；Authorization: Bearer

上传成功即 POST 一条 `EPISODE_UPLOADED` 语义事件（body 含 event/
source_type/device_sn/task_id/bag_name/operator_id/card_id/duration_s/
collected_start|end_unix_ms/size_bytes/remote/uploaded_at_unix_ms）；上报
失败不丢账——成功标记独立落 `episode_stats.reported.jsonl`，未报的行在平台
启动与记账失败后（≥5 min 节流）自动补发。未配置 = 纯本地模式（正常形态）。

**回放时间线（`/recordings/<task_id>/timeline`）** 的顶层键恒在、只加不改：除
指令/运动/Watcher/语音/帧样本/运动波形外，F12 起多一条 `mails`（Monitor 邮件
轨道）——一封邮件一个节点，位置 = 信封 `ts_unix_ms`，含等级 `level`、类别
`category`、收发 `direction`、投递事实 `deliveries`（`primary` 主通道 spool /
`cc_self` 抄送自留 / `node_in` 外部投递到节点信箱）、`digest` 一行摘要与完整
信封原件 `mail`。旧包/无监视 run 为空数组（一等退路）。呈现规则见
`WATCHER_CONTRACT.md` §4.3。**直播侧**的同一份节点投影由 `GET /mails` 提供
（下方 §5.1）。

**Action 段（`actions[]`）2026-09 加性两键**（旧前端忽略即退，键本身恒在）：

- `handoff_kind`：`"reason"` = 这一段是**人工处理**（接管受理后原地悬停等接管
  理由，理由必填扣门中，机械臂未被人操控，连贯动作可以剪）；`null` = 非交接段。
  **理由必填关（缺省）且未开接管回放时，点接管就是直接接管**——受理→交权之间
  只剩运动环收手 + 厂商遥操拉起的机械空档，**不出「人工处理」段**，整段按一次
  人工接管呈现（受理即接管；交权耗时仍在 `detail` 的「交权 Xs」里）。会话是否
  等过理由取 `takeover.jsonl` 接管受理事件自报的 `awaiting_reason`（直接接管恒
  false），事件没带该键的旧档退「有没有理由提交记录」。
- `obs_frame_ms`：模型 cycle 段 = 本拍 VLA 推理所用观测的 **front 相机头戳**
  （`vla.log` 的 `obs_front_ts_unix_ms`）。录制样本的枢轴就是 front 头戳
  （ReplayStore 按 front 帧沿建样本），拿它去 `state.json` 的
  `samples[].timestamp_unix_ms` 里找即得「这一拍模型看的是哪一帧」——与 watcher
  判定帧的 `snap_ts`/`snap_md5` 绑定同口径，两条链在底层对齐。人工段/旧包恒 null。

**`state.json` 的 `samples[]` 2026-09 加性补 `{front,left,right}_seq`**：三路各自
的 hub 帧序号（按流单调自增的帧身份，ReplayStore 判「这一拍抓到的是不是新帧」就
靠它）。此前只有 `front_md5` 出包，左右腕有没有换帧在包里无从判断——「左右臂看着
不到 30fps」只能靠肉眼；序号落档后逐样本比对相邻 `<cam>_seq` 即得该路真实新帧率
与最长重复段（`manifest.validation.camera_duplicate_frames` 就是这么算的）。

**`manifest.recording_health`（2026-09 加性）**：motion 侧 `ReplayStore` 已经算好
却**没有 RPC 出口**的数字，在冻结点随 `recording_status.json` 一起进包（与
`trajectory.jsonl` 同一落点、同一新鲜度门）。这是「这个 run 到底录得怎么样」的
包内唯一答案：

- `sample_hz` = 平台下发的**标称采样率**（轮询节拍，部署 60）；`cadence.effective_hz`
  = **实测入库帧率**（≈ 相机帧率 30，受「主相机帧沿去重」限制）。**两者不该直接
  比**——实测低于标称是正常形态。
- `write_dropped` = 写队列真被写满而丢掉的样本数（正常态恒 0）；`duplicate_skipped`
  = 主相机未出新帧而跳过的拍数。
- `camera_hub.streams[*].pushed ÷ buffered_s` = 该路**真实入流帧率**（分辨「源慢」
  还是「采样慢」）；`camera_hub.waits` = 在同步三元组上等待的次数（收紧三视角容差
  时要盯的数字）；`camera_hub.config` = 生效的三视角容差/历史窗/QoS/线程数。
- `effective_config` = motion 侧生效配置（`obs_cache_ttl_ms` / `replay_sample_hz` /
  `replay_window_s`）——代码默认与部署值长期不一致，包内自述一份免去复盘时猜。

缺档（旧 motion 服务/异常收尾）→ 不出该键，前端按「无健康档」呈现，不发明数字。

**`manifest.validation` 2026-09 加两个自研校验器**（均**恒 warning 级**，绝不让
已录好的包回滚）：

- `camera_duplicate_frames`：逐路重复帧比例 + 最长连续重复段
  （`CEREBELLUM_VALIDATE_DUPLICATE_PCT` 默认 5%）——「左右腕看着不到 30fps」。
- `camera_sync_skew`：三视角配对偏差 p50/p95/max（逐样本 `|腕−前视|` 头戳差，
  `CEREBELLUM_VALIDATE_SYNC_SKEW_MS` 默认 40ms ≈ 1.2 帧）——「三视角时间帧没对齐」。

## 8. 完整请求模板

以下模板用于查字段，不建议把所有参数原样发送；只保留本次任务需要覆盖的项：

```json
{
  "task": "overall goal",
  "detail": "current concrete step",
  "instruction": "optional fallback instruction",
  "run_mode": "joint",
  "cycles": 30,
  "vla_backend": "default-vla",
  "recording": true,

  "watcher_scheme": "link",
  "watcher_backend": "kimi",
  "watcher_type": "vlm",
  "watcher_params": {},
  "judge_hz": 0.4,
  "enforce_stop": true,

  "memory": true,
  "mid_lane": true,
  "long_memory_bridge": true,
  "long_memory_builtin": false,
  "mid_term_s": 10,
  "long_term_midterms": 3,

  "thinking": true,
  "thinking_judge": true,
  "vlm_base_url": "https://example.invalid/v1",
  "vlm_model": "model-name",
  "vlm_api_key": "single-run-secret",

  "task_id": "task-001",
  "group_id": "group-001",
  "group_name": "table-clear-01",
  "source": "api"
}
```

## 9. 响应与错误码

成功受理的典型响应包含：

```json
{
  "ok": true,
  "accepted": true,
  "started": true,
  "task_id": "generated-task-id",
  "instruction": "pick up the blue cup",
  "run_mode": "vla",
  "watcher_scheme": null,
  "group_id": null,
  "group_name": null,
  "watcher_backend": null,
  "note": "..."
}
```

| HTTP 状态 | 含义 |
|---:|---|
| `202` | 请求已受理并启动 |
| `200` | 请求已接受，但响应中的 `started` 可能为 `false`；应检查 `note` |
| `400` | 参数缺失、取值非法或配置互相矛盾 |
| `409` | 已有任务运行、任务组已关闭，或当前状态不允许该控制操作 |
| `503` | 机器人状态预检失败或状态数据过期 |
| `500` | 服务内部启动失败 |

平台同一时间只允许一个活动任务。遇到 `409` 时先查询 `/status`，不要并发重复提交。

## 10. 已移除的旧参数

以下旧运动调参字段不再由 `/run` 接受，传入会返回 `400`：

```text
control_dt_s
exec_backend
interpolation
lin_prefix_steps
pose_cmd_multiplier
rtc_pipeline
rtc_trigger_rows
vla_uri
```

VLA 地址应通过后端注册配置管理，调用时只选择 `vla_backend`。可用后端、当前默认参数和运行能力始终以以下接口为准：

```bash
curl -sS "$CEREBELLUM_URL/config"
```

## 11. 常见问题

### 返回 `503 robot state stale`

平台启动动作前会检查机器人状态新鲜度。先检查 ROS2/SDK 状态源、相机源和 RPC 健康状态，不要通过反复提交任务绕过预检。

### 提交后没有动作

依次检查：

1. 响应是否为 `202` 且 `started: true`；
2. `/status` 中任务是否正在运行或暂停；
3. `run_mode` 是否为 `vla` 或 `joint`；
4. `/logs` 中是否存在 VLA 连接、观测采集或动作执行错误；
5. 机器人是否处于允许 SDK 控制的状态。

### 为什么 `run_mode=vla` 不会自动判断完成

该模式没有 Watcher，只按 VLA 周期预算运行，并可由操作者调用 `/stop` 或 `/terminate`。需要自动完成/异常判断时使用 `joint`。

### 为什么不要在客户端固定后端列表和默认值

后端注册表和默认参数可由部署配置或持久化设置覆盖。客户端应先读 `GET /config`，再生成可选项。

## 12. 任务卡片与数采端点（/cards /params）

数采模式的端点组：技术员在专业模式生成卡片（复制发飞书），数采机粘贴导入即
复现整套配置。溯源字段 `card_id`/`operator_id` 见 §3.4——随 `/run` 提交后写入
run.json、录制 manifest、`/tasks` 列表，并向三个判定头进程下发
`--card-id/--operator-id` argv（envelope 事件亦携带）。

### 12.1 GET /params —— 参数注册表倾倒

```bash
curl -sS "$CEREBELLUM_URL/params"
```

返回 `{"params": {<key>: {"type","label","panel","default","band","note",…}}}`：
全量 /run 参数的单一声明源（`param_registry.py`）。`settings=True` 键可进
`/settings`；`secret=True` 键（如 `vlm_api_key`/`llm_api_key`）不会出现在
注册表倾倒或平台默认里。`vlm_api_key` 只有在技术员明确选择随卡交付时才进入
任务卡，`llm_api_key` 仍只允许本次文案请求使用。

### 12.2 GET /cards、GET /cards/{card_id} —— 卡片列表与全文

```bash
curl -sS "$CEREBELLUM_URL/cards"          # 摘要列表（updated_at 倒序）
curl -sS "$CEREBELLUM_URL/cards/tc-0123456789abcdef"   # 200 全文 / 404
```

### 12.3 POST /cards —— 新建（服务端铸造 card_id/时间戳）

```bash
curl -sS -X POST "$CEREBELLUM_URL/cards" \
  -H 'Content-Type: application/json' \
  -d '{"title":"叠毛巾单臂采集","purpose":"collection",
       "created_by":"zhang.san",
       "instruction":{"mode":"single","instruction":"把毛巾叠成三等份"},
       "groups":[{"panel":"motion","params":{"cycles":50,"recording":true}}]}'
```

缺 `card_id` 时服务端铸造；身份字段（kind/schema_version）非法 → 400（中文报错）。
`created_by` 可选，须过操作员白名单（同 `operator_id`）。

### 12.4 POST /cards/import —— 粘贴导入（幂等 + 一键安装 + 默认配置复现）

```bash
curl -sS -X POST "$CEREBELLUM_URL/cards/import" \
  -H 'Content-Type: application/json' \
  --data-binary @card.json
```

请求体就是「生成卡片」复制出的**卡片对象本身**（不是再包一层
`{"text": ...}`）。导出的公开文本会剥离服务端 `runtime`，但保留完整的
`groups` 和 `vla_backend_def`；其中 VLA 定义包含选中的模型
显示名/id、`ws://` URL、transport、图像传递方式、动作步长/跳步开关以及完整
的 state/views/首帧/instruction/response 数据协议。

运动执行方案组还会带 `vla_backend_config` 审阅快照（同一份完整 VLA 定义），
让执行员在六大主分组内即可核对模型名、URL、协议、参数和 profile。它是只读审阅
元数据，不会作为 `/run` 参数或平台默认写入；真正的跨机器安装来源仍是顶层
`vla_backend_def`。指令/Plan 只保留在顶层 `instruction`，不再在 groups 中重复。

- 整卡校验后落库；**同 card_id 同内容 = 幂等 no-op**，响应 `imported: false`
  区分「库里已有」与「新导入」；
- 卡片携带 `vla_backend_def`（VLA 后端条目）时随导入一键安装（落后端注册表）；
  判定判据恒为 Link 内置那一套，不再随卡携带（预设层 2026-09 取消）；
- `groups` 中显式携带的 `settings=True` 参数会在同一次导入中写入目标机平台默认，
  所以导入后不需要再手动逐项抄运动执行、Watcher、VLM/记忆、ASR 或平台基座
  模型配置；卡片未携带的键保持目标机原值。`system0` 组则按 `/system0` 的
  校验与落盘规则安装。
- 同 `card_id` 不同内容 → 按技术员最新卡片覆盖并返回 `imported: true`（覆盖前请
  审阅全文；不会把旧卡的 `runtime` 当作输入）。

安全边界：卡片不包含大脑对话框的 XR-Harness 会话/密钥配置；VLM 密钥只有在
技术员明确把它放进 VLM 方案组时才随卡携带，平台默认账本永不保存密钥。导入
前应把卡片当作可执行配置审阅，尤其核对 URL、协议和安全开关。

### 12.5 POST /cards/suggest-title —— LLM 生成标题/摘要

```bash
curl -sS -X POST "$CEREBELLUM_URL/cards/suggest-title" \
  -H 'Content-Type: application/json' \
  -d '{"instruction":"把毛巾叠成三等份","purpose":"collection"}'
```

响应 `{"ok":true,"title":…,"summary":…}`。错误契约：**400** 平台未配置 LLM
（`llm_*` 未设置且无 `vlm_*`/env 回退）或 instruction 为空；**502** LLM 调用
失败。`llm_api_key` 可随请求一次性传入（不落盘、不导出）。

### 12.6 经验卡片 Tags 与 Harness 解析

卡片采用 **tag-first** 约定：标题、摘要、`collector_notes`（注意事项）、标签和
指令队列共同参与检索。标签最多 24 个，大小写不敏感去重；建议把用途、能力、场景、
适用机器人和安全限制都写成标签。历史 `purpose`/`card_type` 字段仍会保留并接受，
但仅作兼容元数据，不再作为新的填写或筛选维度。列表摘要只返回有限的指令预览，
不泄漏随卡密钥。

```bash
curl -skG "$CEREBELLUM_URL/api/v1/cards" \
  --data-urlencode 'query=整理衣物' --data-urlencode 'tag=双臂' \
  --data-urlencode 'limit=20'

# 解析唯一卡片；只返回 card + run_template，不启动硬件
curl -sk -X POST "$CEREBELLUM_URL/api/v1/cards/resolve" \
  -H 'Content-Type: application/json' \
  -d '{"tags":["整理衣物","双臂"],"query":"折叠"}'
```

没有唯一匹配时返回 **404** 和 `matches` 候选列表。相同的检索/解析可通过
`/control-plane`、`xrctl card search/resolve` 以及 MCP 的卡片工具调用；所有入口
使用同一套规范化和校验逻辑。

### 12.7 判定任务预设层（已取消）

2026-09 用户定调「取消 watcher_tasks 的设计，直接 Link 方案」：**判据恒为 Link
内置的那一套**（`watcher/link_task.py`）。随之删除的有 `task_type` 请求字段与
平台默认、`/watcher-tasks` 读写接口、卡片随卡携带的 `watcher_task`、前端
「Link 版本」下拉与预设编辑器，以及判定进程的 `--task-type`/`--task-dir`/
`--judge-prompt`/`--judge-prompt-file`/`--list-tasks` 参数。

链路影响：`POST /run` 收到旧的 `task_type` 静默忽略（不 400——旧客户端的运行
表单还在发它）；`xrctl watcher schemes` 只列判定方案；卡片里残留的
`watcher_task` 块在落库时被剥离（旧卡照常导入）。判定方案与状态圈选是仅存的
两个判定侧选择，契约见 WATCHER_CONTRACT §4.2.7。

### 12.8 统一控制面（CLI / HTTP / MCP 共用）

为避免不同入口各自拼装设置，平台提供一个只依赖 JSON 的聚合协议：

```bash
# 全量配置与运行快照（默认不触碰 motion RPC）
curl -sS "$CEREBELLUM_URL/control-plane"
# 只读协议/域发现
curl -sS "$CEREBELLUM_URL/control-plane/schema"

# 取得配置锁；返回的 token 只在 acquire/renew 回包中出现
curl -sS -X POST "$CEREBELLUM_URL/control-plane/lock" \
  -H 'Content-Type: application/json' \
  -d '{"operation":"acquire","owner":"collector-01","domains":"settings,vla","ttl_s":120}'

# 用同一 envelope 更新设置（也可直接使用旧的 POST /settings）
curl -sS -X POST "$CEREBELLUM_URL/control-plane" \
  -H 'Content-Type: application/json' \
  -d '{"domain":"settings","operation":"set","owner":"collector-01",
       "lock_token":"TOKEN","payload":{"cycles":50}}'
```

`GET /control-plane` 回传 `control_plane_version: 1`、`settings`、`watcher`、
`vla`（含非机密 `note`）、`system0`、`xr`、`cards`、`run` 与 `config` 分区；
可用 `?domains=settings,watcher` 缩小响应，`?include_robot=1` 才额外读取
机器人只读状态。`POST /control-plane` 的 `domain`/`operation` 支持上述各域的
get/list/set/install/upsert/delete，以及 pause/resume/hold/terminate/takeover 等
运行控制。运行写操作必须显式 `payload.confirm=true`；`stop` 始终保留安全通道。

配置锁是进程级租约（`scope=process`），TTL 范围 5–3600 秒，旧客户端在没有租约
时仍可写；一旦有租约，旧端点需携带 `X-Control-Owner` 与 `X-Control-Lock`，否则
返回 423。卡片导入会同时写 settings/Watcher/VLA/System 0，因此需要覆盖全部域的
租约。CLI 对应命令为 `task_card_cli.py control snapshot|schema|lock|policy|call`。

模型/Agent 写策略是独立的持久开关（默认关闭，不影响旧客户端）：

```bash
# 查看（不需要 actor）
curl -sS "$CEREBELLUM_URL/control-plane/policy"
# 操作员锁住所有模型/Agent 配置写入
curl -sS -X POST "$CEREBELLUM_URL/control-plane/policy" \
  -H 'Content-Type: application/json' \
  -H 'X-Control-Actor: operator' \
  -d '{"operation":"lock","owner":"operator-1"}'
# 解除
task_card_cli.py control policy unlock --yes --actor operator
```

模型入口应在请求头（或统一 envelope 的 `actor` 字段）声明
`X-Control-Actor: agent|model|llm|brain|autonomous`；策略锁定时任何非安全写返回
HTTP 423、`code=agent_mutation_locked`，并带当前 `policy`。未声明 actor 的旧请求按
operator 兼容处理；`/stop` 始终绕过策略。策略账本路径由
`CEREBELLUM_CONTROL_POLICY_PATH` 指定，默认 `/data/cerebellum/control_plane_policy.json`，
采用原子替换与 sidecar 文件锁，重启后仍保留。
