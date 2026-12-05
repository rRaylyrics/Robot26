# 原平台功能与原子能力清单

本清单依据当前未改动的 Vue 页面、`param_registry.py`、RAP 适配器和后端消费入口整理。它是开发规范的功能索引，不是新的 UI 方案，也不是逐功能实机验收报告。末尾列出全部 147 个注册参数；嵌套模型配置及设备操作单独列明。动态 RAP 能力浏览器的操作集合由设备 Describe 决定，不能用固定表穷尽所有未来设备。

## 怎样计数

能力按 `(connection, instance_id, capability)` 计数，不按字段数、业务模块数或 RPC 次数计数。三个相机的 RGB 是三个原子来源；一份状态能力中的关节、位姿和夹爪字段不是三个能力。若设备左右臂分别声明状态，则三视图加双臂状态是 **5 个来源**；若设备声明一个聚合姿态能力才是你举例的 **4 个来源**。Describe/Read 是访问方法，不等于某一个业务能力。

同一来源给 VLA、判定、录制同时消费，只计一个上游来源。模型服务、浏览器麦克风、平台数据库和配置文件都不是 RAP 机器人能力。

## 表中缩写

| 代号 | 原子能力或数据 |
|---|---|
| C | 按角色绑定的 RGB 来源；前视、左腕、右腕分别计数 |
| S | 执行臂状态：位姿、关节、夹爪等；按设备实际实例计数 |
| I | 主端输入：手柄轴/按键、输入臂状态，按输入方式声明 |
| H | RAP 健康、动作进度与占用状态 |
| A | 已声明的末端/关节轨迹、夹爪或跟随动作 |
| K | 暂停、恢复、取消、停止和控制权管理 |
| N | 设备原生归零、校准、手引导等动作；没有声明则不可执行 |
| E | 仿真环境状态、计分、场景及重置 |
| P | 平台配置、运行状态、文件、事件、用户输入；不是 RAP 能力 |
| X | 外部模型、语音识别、上传或消息服务；不是 RAP 能力 |

C/S/I 经共享观测服务；A/K/N/E 写操作经控制网关。H 的停机确认可直接向 Runtime 查询实际状态，不能只相信缓存。旧 Adapter-only 输入仍有兼容入口；同时声明 RAP 输入时优先 RAP。

## 功能逐项映射

| 页面/分组 | 功能或设置 | 执行时的数据/能力 | 行为与边界 |
|---|---|---|---|
| 任务提交 | 单指令、任务细节 | P | 生成任务上下文，不采集设备 |
| 任务提交 | 总目标、Plan 子步、完成条件 | P；运行后由对应执行/判定功能消费 | 队列、子步推进、复核邮件 |
| 任务控制 | 启动、并发门禁 | H、K；所选功能的 C/S/I/A | 预留设备，阻止重叠执行 |
| 任务控制 | 暂停、恢复 | K、H | 运动暂停；录制是否剪除暂停段是独立设置 |
| 任务控制 | 终止、急停 | K、H | 撤销执行权并确认停止；物理急停仍属设备 |
| 系统设置 | 录制开关 | C、S、P | 开始持续落盘，不等结束后捞缓存 |
| 系统设置 | 归档质量、分辨率上限、JPEG 质量 | 已选 C、P | 派生编码参数，不增加上游来源 |
| 系统设置 | 跳过回放调整/理由输入/暂停/VLA 等待 | P 的阶段时间线 | 录像剪窗策略，不是停止采集或控制动作 |
| 系统设置 | 自动上传、目标目录 | P、X | 上传已保存产物，不再读取相机 |
| 系统设置 | 完成/失败/终止后归零、归零速度 | N、K、H；必要 S | 依机型能力执行；不能与未释放执行者重叠 |
| 系统设置 | ASR 开关、识别为文字、服务地址 | 浏览器音频、X、P | 不调用机器人麦克风能力 |
| 系统设置 | realtime/offline、partial、VAD、静音与分段阈值 | 音频、X、P | 语音处理与交付策略 |
| 系统设置 | Grounding 开关、目标描述、阈值 | 固定 C、X、P | 模型识别绑定具体源帧 |
| 遥操 | 主端/从端选择、输入臂角色 | Describe、I、S | 根据声明匹配，不假定某厂商通道名 |
| 遥操 | 手引导/手柄、姿态源、关节源 | I、S、A；手引导可能 N | 输入转换为动作，必须具备控制权 |
| 遥操 | 主从跟随 | S 或已执行动作、A、K | 显式设备范围内跟随，不能跨设备越权 |
| 遥操 | 夹爪方向反转 | I、A 的夹爪字段 | 数值方向映射，不新增采集能力 |
| 遥操 | 以遥操启动 | I、S、A、K | 初始执行者选择 |
| 接管 | 接管/释放、失败转接管 | K、H、I、S、A | 确认前一执行者退出再交权 |
| 接管 | 接管前轨迹回放、速度倍率 | 保存轨迹、S、A、K | 实体回放需要控制权；不是播放器拖动 |
| 接管 | 理由必填、并行补录、弹窗/吐司 | P；语音时 X | 交权前后的交互策略 |
| 接管 | 自动录音、自动发送 | 浏览器音频、X、P | 不增加机器人视频来源 |
| 接管 | 等效判定、等效状态 | P；允许控制时 K | 接管事件转换为业务判定 |
| Action | 模型/人工执行方案 | 模型：C/S/X/A/K；人工：I/S/A/K | 共享设备与控制入口 |
| Action | cycles、推理超时 | P；影响 X 调用与 K 收尾 | 调度与超时策略，不是设备能力 |
| Action | 模型后端选择、新增/编辑/保存 | P、X | 管理服务端点及输入输出协议 |
| Action | 选择相机路、机器人状态 | C、S | 按选择绑定共享源，不自行连接相机 |
| Action | 固定任务首帧、首帧相机及键名 | 固定 C 引用、P | 后续请求复用，不重复采集“首帧” |
| Action | 指令/任务/左右状态字段名 | 已选快照、P | 模型协议映射，不改变能力数量 |
| Action | 响应容器、左右动作键、horizon | 模型结果、P；执行时 A | 响应解释与动作校验 |
| Action | 跳过首帧动作、prompt_variant | P | 协议/动作序列处理 |
| Action | RTC 声明与重叠推理 | 新鲜 C/S、动作进度 H、X、A/K | 不另开观测来源 |
| Watcher | Link 判定 | C/S、任务记忆、X、P | 图片与机械状态配对，结果是建议 |
| Watcher | INITIAL 首帧 / PREVIOUS 上次判定前摄 | 已采集 C 历史、P | 锁存共享快照，无新增上游；日志保存源身份/时钟/时间戳，下载包验证参考帧 |
| Watcher | 判定间隔、思考、N 窗口/M 次确认 | 已采集观测、P、X | 判定调度与投票 |
| Watcher | 指令首帧/任务首帧/不带首帧 | 固定 C 引用、P | 初始参考与当前帧分开标识 |
| Watcher | Link / Monitor 模型配置 | P、X | 普通 Link 与 Monitor 可复用 Brain 的默认视觉模型，也可各自配置端点 |
| Watcher | 人工完成/失败/纠错、连续点击确认 | P；当前画面由独立预览提供 | 人工事实与控制操作分离 |
| Watcher | 理由/纠偏必填、吐司、语音 | P、X | 交互及审计内容 |
| Watcher | 完成/失败/纠错状态圈选 | P | 决定哪些业务状态允许触发后续策略 |
| Watcher | 判定控制权、人工辅助、规则兜底 | P；结束/接管时 K/H | 判定器不直接抢执行权 |
| Watcher | 自动纠错、确认次数、保底 cycles、次数上限 | C/S/X、P；后续 A/K | 指令纠正、限次及任务推进 |
| Watcher | 归位判完成、球心/半径/停留时长 | S、P | 多次状态样本形成事实；自动标定可能使用 N |
| Watcher | 无运动判失败、持续时长 | S、P | 机械状态时间序列，读失败不能当成静止 |
| Watcher | 长期记忆通讯/内置 | P、X | 已有报告/消息，不另开相机采集 |
| Monitor | 观察节奏/窗口/思考 | C 历史、配对 S、X、P | 时间窗口消费，可与判定独立运行 |
| Monitor | 长期压缩周期/思考 | 已有报告、X、P | 文本压缩，不是新的原子观测 |
| Monitor | 模型 URL/名/密钥、监视规则 | P、X；规则消费所需 C/S | 配置与检测策略 |
| System0 | 注册、编辑连接、设备列表、主从选择 | Describe、P | 建立连接和角色绑定 |
| System0 | 刷新接口、详情、能力/schema/单位限制 | Describe、P | 平台能力目录，不额外定义设备动作 |
| System0 | 状态订阅、读取一次、诊断 | 指定能力、H、S/I/C/E | 通过共享 Reader 读取，按目标实例区分 |
| System0 | 场景选择、重试、重置、计分 | E、K、P | 重置隔离旧观测，结果更新状态 |
| 能力浏览器 | 任意已声明观测、动作、控制 | Describe 指定的能力 | 读走共享入口，写走网关；集合由设备决定 |
| 相机墙 | 实时预览、FPS、重连 | C、平台媒体出口 | 默认单连接三视图；不让页面直连设备 |
| 相机墙 | 冻结标注、保存标注、识别叠加 | 固定 C、P | 结果附源帧身份 |
| 机器人状态 | 末端位置、夹爪、占用、停止原因 | S、H、P | 字段展示不等于每字段一个能力 |
| 平台设置 | 回看窗口、采样率、容量 | C 的共享历史、P | 缓存策略，不是新的源 |
| 平台设置 | 设置实时联动、MCP 通知、通知样式 | P | 不读取设备 |
| 平台设置 | 基座模型 URL/名称/密钥 | X、P | 卡片标题、指令优化等文本功能 |
| 平台设置 | 清除模型密钥、重置、关闭服务 | P；关闭时 K/H | 生命周期与配置管理 |
| 任务卡片 | 生成、加载、导入、导出、标题/标签/摘要/注意事项 | P；AI 辅助时 X | 配置交付，不直接启动设备动作 |
| 执行员模式 | 身份、选卡、加载、执行 | P；执行后采用卡片所选能力 | 依赖与参数核对 |
| 任务历史 | 检索、详情、判定日志、录像、下载 | P | 只读保存产物，实体轨迹回放另算动作 |
| 回放 | 播放、时间线、判定输入、源引用、轨迹叠加 | P | 标定缺失时不能伪造轨迹投影 |
| 系统监视 | 宿主机/进程/设备状态、日志和诊断 | P、H | 宿主资源统计不是机器人能力 |
| 消息/邮件/Agent | 消息收发、公告、任务复核、结果通知 | P、X；接受任务后按功能分派 | 消息本身不需要图像或动作能力 |
| 嵌入网页 | URL、加载、浮窗 | 浏览器、P | 不读取嵌入网页内容或注册机器人能力 |
| MCP | 查询、look、运行、控制、结果 | 与对应 HTTP 应用服务相同 | 不维持第二套设备数据源 |

## 字段来源与覆盖边界

主要依据：`web/src/components/RunForm.vue`、`SettingsView.vue`、`System0Panel.vue`、`RapConsole.vue`、`CameraWall.vue`、`CollectorConsole.vue`、`TaskHistory.vue`、`ReplayView.vue`；参数键来自 `cerebellum/platform/param_registry.py`。模型子字段根据 RunForm 模型编辑器列出。条件隐藏、旧 wire 参数和兼容设备的实际可用性不可仅凭字段存在判断。

下表的“影响链路”不是说修改该字段立即调用设备，而是说明它配置的功能运行后可能消费什么。密钥只列字段名，不读取或输出实际值。平台设置页分组由后端动态下发，不能只检索 Vue 的静态 label。

<!-- REGISTERED_PARAMETERS -->

## 注册参数逐项索引（147 项）

### 指令与任务

影响链路：P；任务执行时采用选定功能。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `instruction` | 单指令 | `str` |
| `task` | 任务名 | `str` |
| `detail` | 任务细节 | `str` |
| `instructions` | 指令清单（Plan） | `json` |
| `step_meta` | 逐步完成条件 | `json` |
| `step_mail` | 逐步复核邮件 | `bool` |
| `task_id` | 任务/采集包 ID | `str` |
| `memory_scope` | 长期记忆 scope | `str` |
| `card_id` | 任务卡片 ID | `str` |
| `operator_id` | 执行人 ID | `str` |

### 运动执行方案

影响链路：C/S/I/H/A/K/N、X；依执行方式。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `execution_scheme` | 运动执行方案 | `enum` |
| `cycles` | 控制周期数 | `int` |
| `vla_backend` | VLA 后端 | `str` |
| `vla_timeout_s` | VLA 推理超时（秒） | `float` |
| `vla_backend_config` | VLA 完整配置快照 | `json` |
| `home_on_stop` | 结束自动回零 | `bool` |
| `home_on_stop_triggers` | 自动回零触发条件 | `json` |
| `home_duration_s` | 归零速度 | `float` |
| `rtc` | RTC 重叠推理 | `bool` |
| `master_follow` | 主从跟随 | `bool` |
| `start_teleop` | 以遥操启动 | `bool` |

### Watcher 判定方案

影响链路：C/S、P/X；控制策略可触发 K。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `watcher_scheme` | 判定方案 | `enum` |
| `watcher_type` | 判定者（旧 wire） | `enum` |
| `watcher_backend` | 判定进程（旧 wire） | `enum` |
| `watcher_params` | 判定方案参数信封 | `json` |
| `watcher_states` | 判定状态圈选 | `json` |
| `long_memory_bridge` | 长期记忆·通讯 | `bool` |
| `long_memory_builtin` | 长期记忆·内置 | `bool` |
| `long_memory_mode` | 长期记忆模式（旧键） | `enum` |
| `enforce_stop` | 停机权 | `bool` |
| `human_assist` | 人工辅助判定 | `bool` |
| `takeover_on_error` | 失败转接管 | `bool` |
| `confirm_n` | 连判确认次数（兜底键） | `int` |
| `human_confirm_n` | 人工确认次数 | `int` |
| `link_confirm_n` | Link 触发确认次数 | `int` |
| `link_confirm_window` | Link 判定滑窗 | `int` |
| `judge_interval_s` | 判定间隔（秒） | `float` |
| `judge_hz` | 判定频率（旧） | `float` |
| `correction` | 纠错（mistake 纠偏） | `bool` |
| `mistake_confirm_n` | 误判确认次数 | `int` |
| `correction_cycles` | 纠偏执行周期 | `int` |
| `max_corrections_per_step` | 每步纠偏上限 | `int` |
| `judge_initial_frame` | 判定首帧来源 | `enum` |
| `home_judge` | 归位判断 | `bool` |
| `home_judge_tolerance_deg` | 归位容差（度） | `float` |
| `home_judge_ref_pos` | 归位球心（标定，米） | `json` |
| `home_judge_pos_tol_m` | 归位球半径（米） | `float` |
| `home_judge_settle_s` | 归位停留判定时长（秒） | `float` |
| `motion_judge` | 无运动判失败 | `bool` |
| `motion_judge_timeout_s` | 无运动判定时长（秒） | `float` |
| `home_judge_auto_calibrate` | 关节归零自动标定 | `bool` |
| `reward_url` | Reward 服务地址 | `url` |
| `monitor_url` | Execution Monitor 服务地址 | `url` |
| `agent_url` | Agent Monitor 服务地址 | `url` |
| `agent_model` | Agent Monitor 模型 | `str` |
| `reward_hz` | Reward 采样频率 | `float` |
| `monitor_hz` | Execution Monitor 频率 | `float` |
| `agent_interval_s` | Agent Monitor 周期 | `float` |
| `agent_reasoning_effort` | Agent Monitor 推理档位 | `str` |
| `agent_max_tokens` | Agent Monitor 输出预算 | `int` |
| `agent_success_confirmations` | Agent Monitor 成功连续确认次数 | `int` |
| `reward_num_frames` | Reward 观测组数 | `int` |
| `reward_success_threshold` | Reward 成功阈值 | `float` |
| `reward_success_confirmations` | Reward 连续确认次数 | `int` |
| `reward_timeout_s` | Reward 超时 | `float` |
| `monitor_timeout_s` | Execution Monitor 超时 | `float` |
| `agent_timeout_s` | Agent Monitor 超时 | `float` |
| `judge_dialog_toast` | 判定弹窗吐司展示 | `bool` |
| `judge_voice_auto_begin` | 判定弹窗自动开始识别 | `bool` |
| `judge_voice_auto_send` | 判定识别后自动发送 | `bool` |

### Watcher VLM 接入（K3）

影响链路：P/X；模型所需观测由对应功能提供。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `vlm_base_url` | 判定模型地址 | `url` |
| `vlm_model` | 判定模型名 | `str` |
| `vlm_api_key` | 判定模型密钥 | `secret` |
| `thinking` | thinking 总开关 | `bool` |
| `thinking_judge` | 判定 lane thinking | `bool` |
| `monitor_vlm_base_url` | 监视模型地址 | `url` |
| `monitor_vlm_model` | 监视模型名 | `str` |
| `monitor_vlm_api_key` | 监视模型密钥 | `secret` |
| `clear_secrets` | 清除已保存的模型密钥 | `bool` |

卡片标题和 AI 优化使用 XR Brain 的当前默认模型，配置入口是「设置 → 模型」。

### 回看缓存（look / MCP 帧缓存）

影响链路：共享 C 历史、P。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `frame_ring_window_s` | 回看窗口（秒） | `float` |
| `frame_ring_hz` | 回看采样率（Hz） | `float` |
| `frame_ring_max_mb` | 回看缓存上限（MB） | `float` |

### 控制台行为

影响链路：P。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `settings_follow_live` | 设置实时联动（草稿跟随平台） | `bool` |
| `notify_mcp` | MCP 通知 | `bool` |
| `notify_style` | 通知样式 | `enum` |

### 任务记忆

影响链路：C/S 窗口或已有报告、P/X。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `memory` | 附加 K3 记忆 | `bool` |
| `mid_lane` | 中期记忆 lane | `bool` |
| `long_lane` | 长期记忆 lane | `bool` |
| `mid_term_s` | 观察节奏（秒） | `float` |
| `window_s` | 观察窗口（秒） | `float` |
| `interval_s` | 观察节奏（新名） | `float` |
| `layout` | 观察画面布局 | `enum` |
| `details` | 细节图张数 | `int` |
| `history_continuity` | 叙述接续上一段 | `bool` |
| `long_term_midterms` | 长期压缩条数 | `int` |
| `monitor` | 监视方案 | `enum` |
| `monitor_params` | 监视参数信封 | `json` |

### 大脑通讯与任务标识

影响链路：P/X。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `group_id` | 长程任务组 ID | `str` |
| `group_name` | 长程任务组名 | `str` |
| `mail_identity_name` | 平台邮件昵称 | `str` |
| `mail_identity_addr` | 平台邮件通讯地址 | `url` |
| `brain_url` | 大脑邮箱地址 | `url` |
| `brain_id` | 大脑实例 ID | `str` |
| `source` | 调用来源 | `str` |

### ASR 语音纠偏

影响链路：浏览器音频、P/X。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `asr_url` | ASR 服务地址 | `url` |
| `asr_enabled` | 语音输入开关 | `bool` |
| `asr_recognize` | 识别为文字 | `bool` |
| `asr_streaming` | 流式识别 | `bool` |
| `asr_delivery_mode` | 音频交付模式 | `enum` |
| `asr_partial_mode` | 实时草稿模式 | `enum` |
| `asr_vad_backend` | 服务端 VAD | `enum` |
| `asr_vad_max_end_silence_time` | FSMN 句末静音 | `int` |
| `asr_vad_max_start_silence_time` | FSMN 起始静音 | `int` |
| `asr_vad_max_single_segment_time` | FSMN 单段上限 | `int` |
| `asr_vad_speech_noise_thres` | FSMN 语音噪声阈值 | `float` |
| `asr_vad_sil_to_speech_time_thres` | FSMN 起声确认 | `int` |
| `asr_vad_speech_to_sil_time_thres` | FSMN 收声确认 | `int` |
| `asr_auto_stop_silence_ms` | 语音静音收尾时长 | `int` |
| `asr_auto_stop_min_ms` | 语音最短录音时长 | `int` |
| `asr_auto_stop_rms_threshold` | 语音有声灵敏度阈值 | `float` |

### 人工接管

影响链路：I/S/A/K、P；语音时 X。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `takeover_replay` | 接管前轨迹回放 | `bool` |
| `takeover_replay_speed_ratio` | 回放速度倍率 | `float` |
| `takeover_parallel_reason` | 并行理由输入 | `bool` |
| `takeover_reason_required` | 理由必填 | `bool` |
| `takeover_judge_equivalent` | 接管等效判定 | `bool` |
| `takeover_judge_equivalent_state` | 等效为 | `enum` |
| `error_reason_required` | 失败理由必填 | `bool` |
| `complete_reason_required` | 完成理由必填 | `bool` |
| `correction_reason_required` | 纠偏指令必填 | `bool` |
| `takeover_reason_toast` | 理由吐司展示 | `bool` |
| `takeover_reason_auto_send` | 识别后自动发送 | `bool` |
| `takeover_dialog_toast` | 接管弹窗吐司展示 | `bool` |
| `takeover_voice_auto_begin` | 接管弹窗自动开始识别 | `bool` |
| `takeover_voice_auto_send` | 接管识别后自动补录 | `bool` |

### 目标 grounding

影响链路：固定 C、P/X。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `grounding_id` | grounding 文档 ID | `str` |
| `grounding_prompt` | grounding 提示词 | `str` |
| `grounding_threshold` | grounding 阈值 | `float` |

### 录制

影响链路：C/S/动作事件、P；上传时 X。

| 参数键 | 功能/设置 | 类型 |
|---|---|---|
| `recording` | 录制数据包 | `bool` |
| `auto_upload` | 自动上传 | `bool` |
| `upload_prefix` | 上传目标目录 | `str` |
| `record_skip_replay_adjust` | 跳过回放调整 | `bool` |
| `record_skip_reason_input` | 跳过理由输入 | `bool` |
| `record_skip_pause` | 跳过任务暂停 | `bool` |
| `record_skip_vla_wait` | 跳过Action等待 | `bool` |
