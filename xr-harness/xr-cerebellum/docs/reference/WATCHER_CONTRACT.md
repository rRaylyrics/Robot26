# Watcher 进程契约（WATCHER_CONTRACT）

平台把"判定器（watcher）"定义为：**观察一次 run，产出终局判定，并通过既有停止哨兵
软停 VLA 的独立进程**。它永远不直接控制机器人。任何新形态的 watcher（新的 VLM、
人工判定、未来的进度式判定器……）只要遵守本契约，就能接入
server 的启动/停止/回邮/回放全生命周期，而不需要改动平台其他部分。

注册表见 `platform/watcher_registry.py`（server 单一事实源）。本文档是契约本身；
注册表条目只是契约的机器可读投影。

## 1. 进程与生命周期

```
server 拉起 watcher 子进程 ──► watcher_start 事件 ──► 判定循环（私有事件）
        ▲                                                  │
        │  /pause → pause sentinel ──► 暂停判定并报告 watcher_paused/resumed
        │  /stop|/terminate → stop sentinel ──► 收尾
        ▼                                                  ▼
   有终局判定：watcher 写 stop sentinel（软停 VLA）   发唯一一封 task_result 邮件
        │                                                  │
        └──── watcher_stop 事件 ──► watcher_exit 事件，进程退出 ◄──┘
```

不变量：

- **每个 run 恰好一封终局 `task_result` 邮件**。发送成功（平台 Mailer 返回
  `status == "sent"`）后才写 `--result-marker`；marker 不存在时 server 会发兜底
  `task_result`，所以"先发邮后写 marker"是 exactly-once 语义的关键，顺序不可交换。
- watcher **只通过 stop sentinel 停止 VLA**，从不直接调用运动接口。sentinel 内容
  可写一行原因（会作为 `stopped_by=terminate` 的来源被读取）。
- 进程退出码只用于可观测性（写入 run.json 的 `watcher_rc`），不影响终局语义——
  终局语义全部来自邮件和 marker。
- 未配置 `brain_url` 时邮件也必须落本地 outbox（`--mail-outbox`），这是无大脑
  环境下的可观测性通道。
- `run_mode=vla` 时 server 不拉起 watcher；`run_mode=watcher` 时没有 VLA 日志可传，
  watcher 不应因缺少 VLA 输入而失败。

## 2. 命令行接口

server 按**契约公共参数 + 注册表私有参数**生成 argv。

### 2.1 公共参数（每个 watcher 必须接受）

| 参数 | 语义 |
|---|---|
| `instruction`（位置参数） | 判题文本（display：detail 优先，其次 instruction/task） |
| `--task` | 结构化任务的总体目标（brain 分解任务时与 detail 分开传） |
| `--task-id` | 本次 run 的 id，进邮件与 run.json |
| `--stop-file` | 停止哨兵路径；watcher 判定成立时写它 = 软停 VLA；server 写它 = 外部终止，watcher 轮询到后应收尾退出 |
| `--brain-url` / `--brain-id` | 终局邮件的回邮地址与收件人署名；空 = 只落 outbox |
| `--mail-outbox` | 本地邮件 outbox（JSONL 追加）路径 |
| `--instance-id` | 小脑实例 id，邮件 `from` 用 `cerebellum:<instance-id>` |
| `--result-marker` | 终局邮件送达后才写的 marker 文件（见 §1） |
| `--vla-exit-file` | VLA 循环退出 JSON（rc/耗时）；仅 joint 模式传入，用于归因 stopped_by |

### 2.2 建议接受（有条件时下发的公共参数）

| 参数 | 何时下发 |
|---|---|
| `--pause-file` | watcher 支持暂停判定时；不需要暂停能力的 watcher 可声明不接受 |
| `--takeover-on-error` / `--takeover-request-file` | 失败转接管：确认 error 时不停机、改 touch 该哨兵通知 server 按接管设定转人工接管（见「停机权」节的展开）；仅停机权有效的自动判定头会收到 |
| ~~`--judge-during-takeover`~~（已移除） | 接管期间 AI 判定已整链移除：接管就是接管——接管系相位中判定头恒不派发新模型判定、在飞结果只留判定行不进滑窗/纠偏/子步推进，接管期只认人工判断；接管进入/交回沿记 `watcher_takeover{state:"enter",judge_suppressed:true}` 与 `watcher_votes_reset`。仅 Link（kimi）判定头实现；`/run` 显式带 `judge_during_takeover` 键 → 400（REMOVED_RUN_FIELDS），settings 静默忽略 |
| `--plan-file` | 指令清单 step-sequencer（§4.2）：server 创建 plan.json 后把路径传进支持清单的判定进程（Link / 人工）；判定进程为唯一写者——确认 non-final complete 只推进 active 步（不停机），末步确认才终局；`motion_loop` 每 cycle 纯读热切换当前步指令 |
| `--human-assist-file` | 人工辅助点击 drop（§4.2.5.2）：server 按网页/手柄点击原子替换写，判定进程按 `at` 去重轮询消费。Link 与规则判定头都消费（规则头同款受理人工辅助——`/run` 的 `human_assist` 在 vlm/rules 两档同语义）；仅 human_assist 开的 run 才收到 drop |
| `--vla-log` | joint 模式下；watcher 用 VLA 日志做判题上下文时声明 |
| `--watcher-scheme` / `--group-id` | 判定方案 id / 长程任务组 id，需原样进入终局邮件 envelope |
| `--watcher-states` | 逗号分隔的本次启用判定状态（`/run` 的 `watcher_states`，词表 `complete,mistake,error` 的子集；不下发 = 全量）。判定头产出未启用状态必须按 ongoing 继续观察（不终局、不推进、不纠偏），并在事件流留痕；圈选范围在 server /run 已校验 ⊆ 能力上限（注册表 `supported_states`） |
| `--judge-initial-frame` | 判定参考首帧的来源档位：`off` / `instruction`（每个子步开始时重锁，默认）/ `task`（整条 run 的第一帧，全程不变）。带值下发（`off` 也显式发，否则会被判定头 env 链的默认顶回来）；裸写该 flag = `instruction`。旧 server 的 `--no-judge-initial-frame` 形态仍被接受（= `off`）。不下发 = 判定头自己的 `VLM_WATCHER_JUDGE_INITIAL_FRAME` 链 |
| ~~`--memory-vlm-base-url` / `--memory-vlm-model`~~（已退役） | 进程内记忆车道下线（2026-10）后 watcher 不再消费记忆端点——`/run` 的 `memory_vlm_*` 成为 vestigial 键（注册表仍受理，不再下发 argv）。监视进程的端点走 `monitor_vlm_*` 三件套（§4.3） |

### 2.3 硬性规则：容忍未知参数

watcher **必须容忍未识别的命令行参数**（`parse_known_args()` 或等价机制），
不得因此退出。这保证旧 server 能驱动新 watcher（忽略新增公共参数），新 server
也能驱动旧 watcher。注册表里声明了某个私有参数，server 才会下发它。

## 3. 事件流（stdout JSONL）

watcher stdout 是逐行 JSON。server 落盘为 `<run>/watcher.log`，WebUI 实时渲染。

**最小必备事件**（这些 event 名不可改，WebUI 与日志协议依赖它们）：

| event | 时机 | 关键字段 |
|---|---|---|
| `watcher_start` | 启动成功 | `instruction` |
| `watcher_stop` | 到达终局判定 | `verdict`(complete/error)、`enforced`(是否真的停了 VLA) |
| `watcher_mail` | 终局邮件发送结果 | `verdict`、`status` |
| `watcher_exit` | 进程退出前 | `verdict` |

**判定进度事件**：新 watcher 推荐用统一信封 `watcher_verdict_progress`，字段
`seq`(判定序号)、`state`(on-going/complete/error)、`streak`、`need`、
`takeover`(是否需要接管)、`reason`。历史事件名（`watcher_judge`）
继续受 WebUI 支持；私有事件请使用实现前缀，
未识别事件前端走通用渲染，不会报错。

**判定者标签**：所有判定/事件行带 `judge` 字段区分判定者——模型产出
`model`（Link 头缺省值）、人工辅助覆盖 `human_assist`、人工判定头
`human`、归位判断触发 `home_judge`（Link 规则兜底触发轮与规则判定头
触发票共用此标签——票数出处一眼可辨）。前端对人工行渲染统一菱形标记
（◆人工，与全站圆形元素区分）：
live 泳道是「◆人工」前标；回放时间轴的判定轨道直接把人工点渲染为菱形
（模型点默认圆形，`watchers[].judge` 加性透传，老录制包无键按模型），
详情面板有「判定者」行（归位票标「规则（归位判断）」）。
`watcher_takeover{state:"enter"}` / `watcher_votes_reset` 标出接管 episode
边界（接管期间 AI 判定恒抑制，见上表「已移除」行）。

## 4. 终局邮件 envelope

`task_result` 邮件的必备字段（大脑与任务历史都依赖）：

```
event: "task_result"      task_id            verdict: complete|error
in_reply_to: <task_id>    instruction        success: verdict == complete
from: cerebellum:<id>     report / reason
to: <brain_id>            elapsed_s          stopped_by: watcher|terminate|vla_exit|budget|human
```

元数据字段（约定）：

| 字段 | 取值 |
|---|---|
| `watcher_type` | `vlm`（模型判定）/ `human`（人工判定）/ `rules`（规则判定） |
| `watcher_scheme` | 注册表 id（如 `link` / `human` / `rules`） |
| `group_id` | 长程任务组 id；无归属为 `null` |

§1/§4 的收尾样板（终局归因级联、envelope 骨架、exactly-once marker 顺序）由
`platform/watcher_contract.py` 唯一实现：各判定头的终局邮件与 server 的兜底
邮件都走该模块，各头专有字段（steps 台账 / vla 快照）与文案差异经
`extra` 字典承载。

## 4.1 分层模型：主判定层 + 中期层 + 长期层

watcher 内部按三层组织，三层可独立替换为不同模块/模型：

| 层 | 职责 | WebUI 栏 | 邮件 |
|---|---|---|---|
| 主判定层（必有） | 看现场 → 产出终局判定 → 终局邮件 | 主监控栏 | `task_result`（唯一，exactly-once） |
| 中期层（可选） | 周期性事实性中段总结（本子步过程账，小脑→大脑单向汇报）——**Monitor 监视进程（§4.3）** | 监视 Monitor 栏 | `progress`（tier=mid，每段一封） |
| 长期层（可选，两路独立开关） | 通讯 = 大脑权威副本（小脑只读）；内置 = Monitor 压缩叙述出的 tier=long 汇报 | 长期栏/接口 | 大脑→小脑 `long_memory_update` 邮件；Monitor `progress`（tier=long） |

判定器的实现形态就是层的不同组合：Link = 主层 + 长期层两路开关；人工判定 =
只有主层（自然只有终局邮件、只有主栏刷新，不需要任何"不发邮件"的特殊逻辑——
层不存在而已）。watcher 进程内记忆车道（中期总结器 + 进程内长期压缩）已整链
退役（2026-10）：中期记忆唯一棚是 Monitor，内置长期也改吃 Monitor 的
tier=long 邮件（都不再是"判定头自带的线程"）。三层邮件触发点因此是统一的：
**终局邮件只有主层能发，中期/长期邮件由对应层自己发**。

**停机权是统一底层开关（影子模式）**：`enforce_stop=false` 对**所有判定层**（含
人工）语义一致——判定照常产生、日志邮件照常，但判定成立不写 stop sentinel，
VLA 跑满预算（或被手动终止）。人工层的"判定成立"就是点击那一下：停机权开 =
点击软停任务；关（影子）= 点击只记录判定，终局邮件携带该判定 + 物理
stopped_by。"Shadow"不是独立的判定器形态，一律用统一开关表达。

**失败转接管（`takeover_on_error`，默认 OFF）**：在停机权有效的自动判定头上，
模型**确认的 error**（Link 滑窗直判 / 纠偏超限升级）
不再是"自动结束"——判定头不写 stop sentinel，改写 `takeover_request` 哨兵，
server run 线程消费后即等价于操作员按下「接管」：完整走本 run 的接管设定
（`takeover_replay` 开着就先进 replay 相位，等操作员回放调整并再次确认才正式
交权；理由必填开着先扣门等理由）。判定与 run 都继续：`complete` 照常终局
（人工接管把任务做对了，判定同样可以收尾成功），事件流仍落 `watcher_stop`
行但 `enforced=false` 且带 `takeover: true` 标记。影子模式（`enforce_stop=false`）
下判定头本就无权停机，本开关为空操作；人工判定头不适用（点击者自己决定接管）。
判定头侧以穿越/升级锁存保证同一次失败只发一次请求，server 侧 `enter_only`
幂等——已在接管/回放相位的 run 忽略重复请求。锁存的两条重新武装路：窗口
内 error 票数跌回阈值以下（人修好了场景、判据改变），或**接管交回沿**——
Link 头 judge_loop 检测接管哨兵「在 → 撤」的下降沿（server 的
resumed_model / 取消接管出口都会 unlink 哨兵）即清投票道与锁存（滑窗 /
穿越锁存 voted_state / mistake 升级锁存），记 `watcher_votes_reset` 行；
失败原因持续存在时交回模型后 ~confirm_n 票内会再次发出接管请求，而不是
被接管前那次确认永久吞掉（穿越锁存的「同一次失败」以接管 episode 为界）。

人工辅助的确认 error 在自动判定头上并入同一逻辑（各方案走各方案的失败处理）：
Link 头把 `divert_error` 回调注入 human_assist 骨架——确认 error 时先问
回调，命中（停机权开 + 本开关开 + 接管请求哨兵可用 + 不在接管系相位）即落接管
请求哨兵、不停机不终局（事件 `watcher_stop` 带 `takeover: true`、
`judge: human_assist`），与模型确认的 error 完全同等待遇；分流成功时骨架必解
hold（run 继续——pending_reason「先停再输理由」的悬停留着会在接管结束回模型
后永久冻结）。**接管系相位中（`vla_takeover_<task>` 哨兵在）回调拒绝分流**：
server `enter_only` 幂等会吞掉这次终局点击——照常停机，给操作员一个确定的
出口。单独的人工判定头不注入回调：确认失败照旧终局停机，行为不变。

**层开关的 wire 字段**（2026-10 起长期记忆为两路独立布尔；旧键遗留受理）：

| 字段 | 语义 |
|---|---|
| `mid_lane` | legacy 中期层开关：true→`monitor=mid_term`、false→`none`（`memory=true` 是别名）——中期由 Monitor 承接（§4.3） |
| `long_lane` | legacy 进程内长期压缩开关：已退役（2026-10）——单独携带 = 旧默认桥的无操作语义 |
| `long_memory_bridge` | 长期·通讯路：读大脑权威副本（§4.1.1），与 Monitor 无关；缺省开。仅 Link 自动判定头支持 |
| `long_memory_builtin` | 长期·内置路：读 Monitor 的 tier=long 汇报，模型判定开启 Monitor 时默认使用（§4.3）；可与 Brain 长期记忆同时使用 |

监视进程（`memory_lane.py` 独立运行模式，与判定头不共内存）的
附加规则：

- 纯观察者：**永不写 stop sentinel、永不发 task_result、永不碰 result-marker**；
- 复用本次 run 的 sentinel/mail plumbing，stdout 事件流与 judge 共用
  `watcher.log`（server 以 O_APPEND 双句柄拉起两个进程，JSONL 行互不覆盖）；
- 事件名与内置层一致（`mid_summary` / `*_error`）；平台 bridge 模式不产生
  `long_summary`，长期栏内容来自大脑副本；
- stop sentinel 出现即退出；pause 期间节奏顺延（与内置层一致）。

Watcher、Monitor 与 VLA 共用平台的缓存优先观测接口。平台从同一批新鲜样本中配对画面和状态，并复用已经编码的画面。只有设备缺少独立相机源时才使用 RAP 的原生相机组。配对超时时，Watcher 和 Monitor 可用同一接口在剩余时间内只取新鲜画面，并标记状态不可用。要求配对状态的调用继续校验数据和 RAP 回执。

### 4.1.1 长期记忆接口（大脑权威、小脑只读副本）

**中期记忆是每个 L2/L3 长程任务执行过程的连续叙述**，由小脑单方面维护并以
`progress/tier=mid` 邮给大脑。**长期记忆由大脑（System2）唯一维护**：大脑理解
多封中期邮件并确认阶段性进展后，形成权威共识，再以邮件更新小脑只读副本。

- **载体**：平台侧文件 `<RUNS_ROOT>/long_memory/<scope>.txt`（全文）+
  `<scope>.meta.json`（`{"seq","updated_by","updated_at"}`）+
  `<scope>.lock`（fcntl flock 串行化；读后写、写后读都过锁，临时文件 +
  `os.replace` 原子落盘）。随数据卷持久，跨 run 存活。
- **唯一写方 · 大脑**：向 `POST /mail` 发送 `event=long_memory_update` 邮件，携带
  `message_id/from/to/memory_scope/text`，可附 L2/L3 `task` 与 L1/L2
  `instructions`。text 为全量替换，长度 1..16384；应答 `seq` 是小脑副本接收版本。
- **小脑只读**：判定头不生成、不合并、不覆盖长期文本，也不回写大脑。judge/
  纠偏每次读取最新副本，且只把它当上下文。内置路（`long_memory_builtin`）是
  小脑侧唯一的长期压缩：**Monitor** 压缩自己的叙述发 `progress/tier=long`
  汇报（每 `long_term_midterms` 段一封），watcher 从 run 自留信箱读进判定
  上下文——也不回写、不覆盖大脑权威副本。
- **读取/诊断**：`GET /memory/long?scope=...` 返回副本；旧的
  `POST /memory/long` 已废弃并返回 410，防止绕过邮件接口形成第二写入口。
- **/run wire**：`memory_scope` 可选（同 scope 校验；缺省 = 本 run 的
  `task_id`），run.json 记录；拉起时 server 确保桥文件存在。跨多个 run 的
  长程任务显式复用同一 scope 即共享长期上下文。
- **跨子步/跨 run 持久**：同一 L2/L3 任务的 plan 与后续 replan/run 复用同一
  `memory_scope`。中期邮件连续编号并携带当前 instruction；长期副本不清空。
- **证据定级**：两路长期文本各自投影后再拼接进上下文（parse_json 的贪婪
  匹配吃不下两份 JSON 直接拼——分段是硬约束）。通讯路的 Brain 文本只作历史上下文。JSON 判定将 Monitor 的 events JSON 投影为历史事件；
  P12a 将两路作为历史上下文。两种方式都以当前画面核实状态。
- **进度回邮**：Monitor 发送 `progress/tier=mid`（携带 `memory_scope`、
  `mid_seq`、当前 `instruction` 与事实叙述）；大脑决定何时形成阶段性长期记忆
  更新。Brain Agent 在收到本会话任务的反馈并核实可复用的新事实后，通过
  `run_context` 获取 `memory_scope` 和开关，读同 scope 的旧文再用
  `platform.write(memory.long)` 提交全文。内置长期开启时 Monitor 另发
  `progress/tier=long` 并抄送 Watcher。
- **中期叙述的规范结构**：`summary` 为任务无关的自然语言事实叙述，按「主旨
  （本段最关键可见变化，点名左右夹爪与物体）→ 过程（抓取/搬运/放置/掉落，何物
  从哪到哪）→ 重点（掉落/夹爪接近但未夹取/长时间无操作变化/遮挡/身份存疑等，
  `注意：` 显式点名或写无异常）→ 状态（段末物体与夹爪最新可见位置与在飞状态）→
  不确定（身份存疑/遮挡/时间不明或观察充分）」五段组织，供大脑判断与主判定复核；
  不做成败/目标错配判断（那些由主判定层结合指令负责）。机器结构化
  `transitions` 台账仍由 judge/长期层消费，两者同一 VLM 调用产出。

## 4.2 指令清单（step sequencer）与第四态 mistake / 纠错

**背景**：大脑把任务分解成 L1 子步后，旧链路要求每步一次 /run、等邮件回报再发
下一步。指令清单把 sequencer 下沉到小脑：一次 /run 下发整段子步序列，watcher
确认当前步 complete 后**本地自动推进下一条**（热切换、不停 VLA、不通知大脑）；
只有终局（最后一步 complete / 任意步 error / 纠偏超限升级）才产生邮件。

### 4.2.1 Wire 与启动

- `POST /run` 新增 `instructions: ["子步1", "子步2", ...]`（1~20 条，每条 ≤200 字符，
  非空字符串）；`task` 仍可带（总目标上下文）。与 `instruction`/`detail` **互斥**（400）；
  单指令旧调用零变化（不创建 sequencer 状态）。
- 多步序列**必须有 watcher**（`run_mode=vla` + 清单 → 400；VLA 盲跑无「子步完成」
  信号，无法推进）。当前 sequencer 在 Link（Kimi VLM）与人工判定上实现——判定侧
  确认 non-final
  complete 只推进 active 步（payload 的 `instruction` 随步切到下一步文本、服务端
  会话 `reset` 重新记证据），末步确认 complete 才终局。
- server 在 `<RUNS_ROOT>/<task_id>/plan.json` 创建计划（**server 是唯一创建者**），
  同时把 `--plan-file` 传进受支持的判定进程与 `motion_loop`。
- 纠偏打开（显式 `correction=true`，或 `VLM_WATCHER_CORRECTION` env 默认开）的
  Link 单指令 run 同样创建一个**单步计划**——plan.json 是纠偏指令唯一的注入通道；
  单步计划的推进/终局语义与无计划旧行为完全等价，纠偏关闭时旧调用不创建任何文件。

### 4.2.2 计划文件（单写者通道）

```
server 创建 plan.json ──► JUDGE 进程单写者：确认 complete → 推进 active 步；
│                       确认 mistake → （纠错开）注入/清除 correction overlay
▼
motion_loop 每 cycle 边界纯读：correction > active 步 > 启动指令兜底
```

不变量：

- 至多一个 `active` 步；之前 complete、之后 pending；`correction` 至多一个且属于
  active 步；所有写入**原子**（tmp + os.replace），读者 lock-free 永远见完整版本。
  纠偏中的再次纠偏会原地替换该 overlay（`depth` 仅用于诊断，不保存父栈），
  因而清除任意深度的纠偏都直接恢复最初 active 步；
- 读者（loop）对缺失/损坏一律回退启动指令——计划文件是优化通道，不是硬依赖；
- 普通执行判定对着 active 子步的 `judged_instruction`；纠偏 overlay 激活期间，
  判定目标切换为当前临时指令（`effective_judged_instruction`），并在
  `$correction_status` 提示中携带原始子步上下文。临时指令同样遵守
  `complete/ongoing/error/mistake` 四态：complete 只结束纠偏，mistake 可递归替换
  下一条纠偏，error 才结束整个任务；
- **影子模式（停机权关）= 纯观察者**：不推进子步、不注入纠偏，只记录判定。

### 4.2.3 判定词汇第四态 mistake

| 状态 | 语义 | 默认动作 |
|---|---|---|
| `ongoing` | 在正轨上（含抓空等可恢复动作失败） | 继续判 |
| `mistake` | 目标仍可达、但正在做错的事（抓错对象/放错容器，**一次短纠偏可拉回**） | 触发纠错（开）/ 记录（关或不可纠错时） |
| `complete` | 当前子步物理达成 | 推进子步（非末步）/ 终局（末步） |
| `error` | 目标不可达/需外力/安全 | 软停 + 大脑邮件（**唯一打扰大脑的失败路径**） |

投票：mistake 与终局**共用滑窗**但走**独立阈值** `mistake_confirm_n`（默认 2，
比终局更快响应）；票达阈值后穿越锁存记 `watcher_mistake` 或进入纠错。mistake
**绝不直接进入终局路径**——唯一例外是步内纠偏集数超限（见下），此时升级为
确认 error（`watcher_stop{state:error, escalated_from:"mistake"}`）并走统一终局邮件。

### 4.2.4 纠错 episode（Link 私有参数）

注册参数：`correction`（开关，默认 OFF；影子模式下运行时强制无效）、
`mistake_confirm_n` [1,5]、`correction_cycles` [1,30]（兜底 VLA cycle 预算）、
`max_corrections_per_step` [1,10]（步内纠偏集数上限，默认 3）。

watcher 侧还有 `correction_rearm_n`（`VLM_WATCHER_CORRECTION_REARM_N`，默认 3，
0/1 = 不抑制）：**纠偏轮回抑制**——episode 收口后须连判 N 次非 mistake 才允许
开新 episode；抑制期内确认的 mistake 只记 `watcher_mistake`（note 标 re-arm），
不注入、不计纠偏集数。单帧判定噪声不会在上次纠偏刚清除时就再开一轮，真实的
持续错误攒满清醒的连判后依旧照常纠偏/升级。子步推进时重新武装。

一次 episode：确认 mistake → `watcher_correction_start` → K3 纠偏 lane 用当前
三路图生成**一条短物理纠偏指令**（thinking 关、小预算，独立于判定循环）→ 注入
plan `correction` 字段（`watcher_correction_apply`）→ 下一个 VLA cycle 自动执行。
纠偏判定复用主 Watcher 的滑窗和四态：确认 ongoing 继续执行；确认 complete 由
`watcher_correction_done{resolved:true}` 清除 overlay 并直接恢复原始子步；确认
mistake 生成并原地替换下一条纠偏（不逐层恢复）；确认 error 进入统一终局邮件。
`correction_cycles` 仅是防死等的 cycle/时间兜底，耗尽时以 `resolved:false` 清除并
恢复原步。步内纠偏集数用尽 → 升级 error 邮件大脑。K3 纠偏生成失败 →
`watcher_correction_failed`（不注入，继续判定当前指令）。

### 4.2.5 事件与邮件

新事件（WebUI 通用渲染兼容旧前端）：`watcher_step_advance{completed_step,step,total,instruction}`、
`watcher_mistake{step,reason}`、`watcher_correction_start/_apply/_done/_failed`；纠偏
事件携带 `episode`，并可携带递归诊断字段 `depth`；`watcher_judge` 增加 `step`
与当前 `correction_episode` 字段；`watcher_stop` 增加 `escalated_from`。
终局 `task_result` 邮件增加 `steps` 台账（逐步 verdict/耗时/纠偏次数），report 含
【子步台账】段。`/state`、`/snapshot` 增加 `active_plan`（子步进度直播）；run.json
增加 `instructions` 与纠错配置快照。

#### 4.2.5.2 人工交互控制器

人工 Watcher 与 AI Watcher 的人工辅助共用同一套语义动作和连击记账。完成、失败、
纠偏按钮均使用任务 `confirm_n`，相邻点击必须在固定 1 秒窗口内；超时、换向、换步
或纠偏 episode 切换都会清零。接口返回 `streak`、`need`、`confirmed` 与
`streak_expires_at_unix_ms`，前端显示为 `n/N`。

无弹窗时手柄映射为 `SW2=complete`、`SW1=error`、`SW3=mistake`；弹窗打开后切换
到独立映射表，只有 `SW2=confirm`、`SW1=cancel`，并立即返回，不执行普通判定或
接管逻辑。纠偏弹窗和失败原因弹窗均显示“手柄：SW2 确认发送，SW1 取消”。

人工交互任务（包括单指令任务）使用运行时单步目标承载 correction overlay。纠偏
中的再次 mistake 原地替换 overlay，complete 直接恢复最初目标，不建立父子恢复栈。
弹窗占用独立 pause owner；中期摘要在取帧、推理和发布前均检查暂停，弹窗期间不
产生摘要事件。

**纠偏目标陈票门**：判定对着的是「正在执行的
那条指令」——纠偏 overlay 激活期间它就是目标。但「人在界面上看到纠偏并点击 →
服务端处理 → 判定头消费」是 TOCTOU 窗口，窗口内模型判定回轨/预算兜底可能已
先行收口 overlay；若把这次 complete 错位记到恢复后的原步上，确认那次会把原步
（甚至末步终局）一并带走。三层护栏，语义完全一致：
- 前端随点击盖章 `correction_episode`（点击那一刻界面显示的纠偏 episode）；
- 服务端（/human-assist、/verdict）拿它与 **plan 文件权威读数**比对（不看
  快照轮询视图）：对不上 = 目标已消失，409 `stale_correction` 幂等丢弃——
  不记账、不落 drop；前端提示「该临时纠偏已先行收口，请对恢复的原始步骤重新
  判定」，计数清零；
- 判定头消费侧同样按 drop 的 `correction_episode` 走陈票门：episode 已消失
  或与当前 overlay 不同号 → 只打 `watcher_stale_target` 审计事件（不推进、
  不终局，连击/投票道清零）；同号才照常收口纠偏。

#### 4.2.5.1 逐步复核通道（task_step 邮件，opt-in）

`/run step_mail: true`（默认 false）后，每次确认完成一步并推进，判定进程**额外**
寄一封 `event=task_step` 的非终局邮件给大脑（见 MAIL_PROTOCOL §task_step）：
fire-and-forget（daemon 线程投递，失败只留 log），只发生在推进点（N 步清单
至多 N-1 封；末步完成仍只走终局 task_result）。用途只有一个：大脑并行复核
（cerebellum 本地推进了，大脑离线验这一步），握否决权——它是**复核触发器**，
不是终局信号，不释放任何派发占用，也不参与 exactly-once 终局语义（终局仍只有
watcher task_result + fallback 这一对）。单指令 run 无视该开关。
Link（watcher.py）与人工判定（human_watcher.py）均已实现。run.json 同时记录
`step_mail`（仅清单 run 为 true）。

### 4.2.6 判定理由（reason）必填

每个判定轮都必须留下一条**非空**的理由——它是事后唯一能回答「Link 当时凭什么
这么判」的字段（画面只存判定用的三路帧，模型的原话不落别处）。

模型侧（Link 内置判据的硬契约，`watcher/link_task.py`）：`reason` 是必填字段，
每一条回答（含 ongoing）都要写一句短语，内容固定两件事——(a) 在哪看到的：
CURRENT FRONT / LEFT WRIST / RIGHT WRIST / PREVIOUS / INITIAL / process memory / 机械测量块；
(b) 定了这个状态的那**一条**事实。禁止空理由、光写状态名、`ok`/`无`/`问题`
之类的填充词、照抄上一轮理由。

平台侧（`watcher/judge_reason.py`，单一出口）：`watcher_judge` 行的 `reason`
**永非空**。模型漏字段、只回占位符、或整轮调用失败时，平台按模型确实回过的
结构化字段补一条确定性兜底（「模型未给判定理由；模型只回了：持物=uncertain；
平台按 ongoing 记录，请核对原始判定输出」）或写明失败（「VLM error: TimeoutError；
本轮判定调用失败，不计票」）；超长理由裁到 240 字符并补省略号（旧行为是静默
腰斩在句中）。

排查口诀：读理由本身即可——兜底句自带「模型未给判定理由」，闸门改写句自带
闸门口径（如「本次未启用该判定状态」）。兜底变多 = 端点换了模型或模型开始漏
字段；失败句变多 = 看 `watcher_judge_failed` / `watcher_judge_unhealthy`。

`reason` 仍然永不被解析回任务语义（§4.2.3 的分级只认 `state`/`action_match`），
本节的整形只服务于人。

### 4.2.7 判据 = Link 内置的那一套（watcher_tasks 预设层已取消）

2026-09 用户定调：**取消 watcher_tasks 预设层**——「直接 Link 方案，选的是啥就是
啥」。此前的 `--task-type` 从 `watcher_tasks/<name>.json` 选一套判据（标准版 /
稳健版），现在 Link 只有内置的一份判据（`watcher/link_task.py`）：

* 判定进程接受 `--task-type` / `--task-dir` / `--judge-prompt` /
  `--judge-prompt-file` / `--list-tasks` 的日子结束了：这些参数与文件层一起
  退场，运行期也没有「热替换整段 prompt」的后门（`runtime` 文档不再认
  `judge_prompt`）；
* 运行表单只剩两个选择：**判定方案**（`watcher_scheme` = link/human/rules）与
  **判定状态圈选**（`watcher_states`）。`task_type` 字段、`/watcher-tasks`
  读写接口、卡片随卡携带的 `watcher_task`、前端「Link 版本」下拉与预设编辑器
  全部删除；
* 平台不再改写模型给出的状态：原先随稳健版预设存在的两处降级
  （`strict_mistake_contract` 证据不足的 mistake → ongoing、
  `recover_missing_target` 缺席 error → ongoing）删除。**模型判什么状态就是
  什么状态**；唯一保留的硬约束是状态圈选本身——未圈选的状态不进滑窗（那是
  "选择"，不是对模型的改写）；
* 原稳健版的两条有保留价值的部分并进内置判据：过程记忆纵深取 12 段（≈2 分钟，
  跨子步的目标身份连续性靠它）与纠偏指令的严格措辞（`strict_correction`）；
  原稳健版多出来的输出字段 `previously_touched_named_objects` 随之删除——
  判据输出只有一套字段。

代价与理由：判据不再是一份可安装、可热改的数据（改判据要走代码评审）。换来的是
「部署里某台机器的 watcher_tasks/ 多一个文件，判定标准就变了」这类不可见分叉
彻底消失，判定行为只由代码版本决定。

**同一轮补回的第三个选择：判定首帧三档**（`judge_initial_frame`）。预设层退场时
「Link 版本」下拉一并消失，而首帧开关原本挂在那上面，于是页面上一度没有它的
入口——用户随即要求补回，并且要能选参考帧的来源：

| 档位 | 参考帧 | 语义 |
|---|---|---|
| `instruction`（默认） | 每个子步（或纠偏）开始时重锁 | 判定对比"这条指令开始时"的画面；多步清单下最贴合当下子步 |
| `task` | 整条 run 的第一帧，全程不变 | 判定对比"开工时"的画面；单指令 / 整场状态对比 |
| `off` | 不带 | 只给当前三路画面（上一判定帧照常携带） |

wire 兼容：旧布尔（`true`/`false`）在 /run 与判定进程两侧都继续被接受并归一为
`instruction`/`off`；判定帧上的红色标签随档位写成 `TASK START` /
`INSTRUCTION START`，复盘时从图就能看出它代表哪一档。

**上一判定帧（PREVIOUS，2026-09-19 起，Link 专属、无开关）**：上表三档只管
INITIAL 参考帧；判定消息另固定携带**上一次判定派发时刻的前摄帧**——琥珀色标签
`PREVIOUS / FRONT / ONE JUDGE PERIOD AGO`，图上同时烧录它与 NOW 帧的真实间隔
（`T-x.x s`，pause/shed 之后可能远大于一个判定周期，模型按标签读时间）；帧序
插在 CURRENT 三路（绿）与 INITIAL（红）之间，首判缺席。用途：单帧 CURRENT
分不出「正往目的地放」与「已放好」（真机实测：目标还在夹爪/下移途中就误票
complete），PREVIOUS→CURRENT 的配对读出位移方向与落定——判据相应新增时序角色
与完成预检的落定条款（`watcher/link_task.py`）。持物时序的另一半仍是夹爪机械
测量块（文本），腕路历史不额外带图。

**机械量绑定硬门**：随后同一台
机器上香蕉全程被夹在指间、归位照判推进的事故说明{光有时序帧不够——模型
会把「腕图看不清 + 机械块一直闭合」读成「已释放」}。判据再加一条硬门：
标量机械块是本体感受真值，其「左臂/右臂」条目与 LEFT/RIGHT WRIST 视图
一一成对互查；宣告某夹爪已空（`current_held_object=none`）必须有正向证据
（腕图看清指间空 / 机械块报告该子步内张开过），「看不见、模糊、一直闭合」
一律不算已释放；预检的即刻 complete 同步要求携带目标的夹爪 PROVEN
RELEASED。判据复核原文存 `docs/Link判定复核 260911.md` 同宗（随本轮回
放 A/B 实测集）。

## 4.3 Monitor 监视方案（2026-09，中期记忆的唯一棚；与判定方式正交）

**谁是 Monitor**：中期记忆的行为方式本身就是一个**监视者**——定期观察场景、
把阶段性观察写成邮件发出去。它不再作为判定方案里的内置 lane 存在，而是
**独立进程**（每 run 一个，由 server 在 run 主循环里拉起、随 stop sentinel
自退——没有启动握手，监视缺席不挡发车；日志落 `<run>/monitor.log`，与
`watcher.log` 同位）。它与判定方式**正交**：Link、规则、人工任意判定头都能
同时开监视，监视不参与判定的投票/结论链。进程形态复用
`memory_lane.py` 独立运行模式：同一 MemoryLane 中期总结器、同样的窗口帧抓
取与提示词——差别只在归属（独立进程 vs watcher 线程）与导线（邮件 vs
内存）；同样吃 `--stop-file`/`--pause-file` 哨兵（与判定头同门）。

**中期记忆唯一棚**（用户定调 2026-09-17）：监视开的 run，中期证据唯一来源 =
Monitor。

- watcher 进程内记忆车道（中期总结器 + 进程内长期压缩）已整链退役（2026-10）：
  `mid_lane_on` 恒 False，`long_lane_on` 只是台账展示（= 两路开关的或）。长期
  记忆两路独立开关（`long_memory_bridge` / `long_memory_builtin`，可多选）与
  Monitor 的关系：
  - **通讯路**（bridge，大脑权威副本 §4.1.1）与监视无关——照进判定长期
    证据区，不与 Monitor 强制绑定；
  - **内置路**（builtin）= 选择 Monitor 输出的内容：Monitor 每几段叙述压一封
    tier=long 汇报（`long_term_midterms` 控节奏），watcher 从 run 自留信箱读进
    判定上下文。需要监视开着：显式 builtin + 显式 `monitor=none` = 400 教学；
    非显式监视时静默点亮 `monitor=mid_term`（该门排在监视模型三件套门之前，
    缺端点的 400 因此带着可执行的修正动作）；
  - 两路都开 = 都加进判定上下文；都关 = judge 只看当前信息（中期邮件仍照发
    给大脑，只是不进判定头上下文）。
- **监视模型与判定解耦**（用户定调 2026-10）：`monitor_vlm_base_url` /
  `monitor_vlm_model` / `monitor_vlm_api_key` 三件套自成一体——解析链
  `monitor_params.vlm_* → monitor_vlm_*` 到头即止，**不沿用**判定 `vlm_*`、
  **不回退** `memory_vlm_*`（后者已随进程内记忆车道退役成 vestigial 键）、
  **不借**部署 env 起跑；没填就不能用（`monitor=mid_term` → 400 教学）。
  密钥同判定纪律：不落盘不记默认（settings 不收、run.json 不回显），只随
  `/run` 传输——选 VLM 方案时可随任务卡交付；缺省走监视进程 env 兜底
  `VLM_MONITOR_API_KEY → VLM_WATCHER_API_KEY（兼容）→ CEREBELLUM_VLM_API_KEY`。
- **Monitor 思考自成一体**（用户定调 2026-10）：`monitor_params.thinking`（观察
  思考）+ `monitor_params.thinking_long`（压缩思考，仅内置长期档）与判定侧
  `thinking` / `thinking_judge` 完全分轴——监视开即恒发显式双极
  `--thinking/--no-thinking`（缺省关），**不回看**判定顶层 `thinking` 键；旧
  `thinking_mid` 键已随死车道退役（服务端静默受理）。部署默认走监视进程自己的
  env 链 `VLM_MONITOR_THINKING` / `VLM_MONITOR_THINKING_LONG`（`thinking_long`
  缺省继承监视总开关，同 MemoryLane `thinking(lane)` 解析序）。
- 老 wire 键兼容：`mid_lane`/`memory` 布尔键按映射落地（true→`mid_term`、
  false→`none`；显式两给矛盾 = 400 教学）；方案缺省承接现行行为——Link
  开中期、规则/人工关监视。

**两种能力、两次调用**（2026-09 复核后定型）：观察曾经是"一次调用同时产出
叙述 + 规则命中表"，实测两头都做不好——叙述被写成 `T01>T02` 逐帧表格，而台账
里"已抓起/已掉落"的结论被像素反证（同一段里香蕉报掉落又报重新抓起，实际一直
没离开夹爪）。现在拆成两个独立调用，各自可调、可换模型：

- **经历叙述（narration）**：把窗口里发生的事写成一份能被重演的完整叙述——
  时间顺序、点名哪只夹爪对什么物体做了什么、物体从哪到哪、物体身份与遮挡；
  只对画面事实负责，不含成败判断、不含逐帧槽位表。叙述是阶段汇报的正文。
- **监控触发（trigger）**：拿操作员写的规则去核对**同一段画面**（叙述只当线索
  进 prompt、不当依据）。命中即发告警；核对调用失败只记日志，绝不打扰已发出的
  叙述。

规则文本：`monitor_params.watch_rules` 一行一条的自然语言特殊关注规则
（≤20 条、每条 ≤200 字）；多条命中合并一封、按规则序；同条规则按
`alert_cooldown_s`（缺省 60s）冷却去重。模型宁缺毋滥，无证据不报。

**观察窗口与触发节奏解耦**：`window_s`（一次观察看多长的录像）与观察节奏
（`interval_s`，历史名 `mid_term_s`）各自独立成带，`window_s > interval_s`
即相邻观察重叠——跨窗口边界的动作至少被完整看到一次，而不是被切在两次观察
中间。缺省 15s 窗口 / 10s 节奏（1.5 倍重叠）。窗口秒数按 1 fps 采集折算取样
帧数（上限 120 帧）。

**画面布局**：`layout=grid`（缺省）= 一张前视时间网格（4×4、320×180/格、每格
带真实时刻）负责时序 + 若干 `details` 张三视角细节拼图（前视/左腕/右腕，
800×450 + 400×300）负责夹爪与物体；`layout=panels` = 历史的全三视角拼图。
负载有预算（约 0.9 MB JPEG）：请求过大网关直接 413，超预算先丢细节图、网格恒在。
**曝光门**：窗口平均亮度低于阈值（录到的暗场真实存在）直接作废本段并记
`mid_window_void`，不烧调用——全黑画面编不出事实，却会编出很确定的叙述。

**本体感受事实**（`state_facts`，缺省开）：采集时顺带读 `GetState`，把窗口里的
夹爪开合范围、关节运动时刻、腕部高度、以及**夹爪开合时间线**（谁在什么时候张开/
闭合）作为"已测事实"附在叙述 prompt 里。实测（`Monitor视频理解实验（第二轮）
260911.md`）：不给这些事实时，模型会写"左臂夹起积木放到左边"——而那一段左臂夹爪
开合全程 0.00–0.06、一次都没动过；给了之后这类机械反证的句子归零。没有状态遥测
的部署（`--no-state-facts`）自动退化成纯画面 prompt，逐字与旧口径相同。
运行期同时算一个自检数 `mech_false_grips`（夹爪没动却有抓取断言的句数）写进
`mid_summary` 事件——不需要第二个模型就能长期盯这条质量线。它只判"夹爪没动过"
这一侧；"夹爪动了是不是真夹住"仍要人来核（见文档里的诚实缺口）。

**叙述接续**（`history_continuity`，缺省**关**）：开了以后每次观察把上一段的叙述
带进 prompt，省字且状态能对上；但实测模型会把"更早的时间"与"本段画面"混在一起
（复述上一段的动作），所以缺省关、按 run 显式开。

**邮件是 Monitor 唯一的交互出口**（地址四件套见 MAIL_PROTOCOL）：

- **阶段汇报**（每次观察一封，`event=progress tier=mid`，`summary=<叙述全文>`，
  附 `window_s`/`layout`/`mid_seq`）：**低等级 `level=3`**——常态上下文件，
  没有出错就不打扰大脑（发件人显式声明；大脑侧缺省推导是 2 档，这里是
  Monitor 的刻意降档）。
- **监视规则命中**：**`monitor_alert` 重要邮件 `level=1`** 给大脑，命中条数与
  画面依据随信（`alerts=[{rule,note}]`）。
- **抄送自己 = watcher 的判定上下文**：每封 Monitor 邮件抄送地址指向自己
  （平台通讯地址 / `self` 哨兵），落 run 自留信箱 `<run>/monitor_inbox.jsonl`；
  Link 判定头的中期证据区从此信箱读最新 N 封（argv `--monitor-inbox`，读口径
  = `event=progress&tier=mid`，prefer `ledger`、缺 `ledger` 用 `summary`）——
  **watcher 通过识别最新邮件信息管理自己的上下文**，与大脑读同一批原件。叙述
  现在直接走 `summary`（这条路一直存在：判定投影函数对散文返回空证据集，也就是
  散文只作上下文、不冒充 decision-grade 事件）。规则/人工头不消费中期上下
  文（无模型通道），Monitor 对它们只承担对外邮件。
- **发件身份**：`from_name` / `from_addr`（平台 settings
  `mail_identity_name` 缺省「小脑监视」+ `mail_identity_addr` 缺省空 = 抄送
  自留用 `self` 哨兵）、`to_name` = 大脑 id、抄送条目名「<身份>·自留」。

**run.json echo**：`monitor`（落地方案）+ `monitor_params`（本 run 信封）+
`monitor_vlm_base_url`/`monitor_vlm_model`（监视模型接入快照；无监视 run 恒
`none` + `{}` + null）；**密钥不回显**（`monitor_vlm_api_key` 不落 run.json，
run.json 整包 echo 信封故 `monitor_params.vlm_api_key` 请求即 400）。状态快照带
`active_monitor`（scheme/是否带规则/邮件等级），操作台可直播。

**回放投影（F12 Mails 轨道）**：任务回看的时间轴在 Watcher 轨下方多一条 Mails
轨——一封邮件一个节点，位置 = 信封 `ts_unix_ms`，点开按真实邮件形态展示完整
信封（信头/抄送/正文/子步台账/线程引用/原始信封）。节点两维编码：**类别**
（`event`：阶段汇报/监视规则命中/逐步复核/终局结果/长期记忆/其他）定色相与
形状，**等级**（`level`：1 重要/2 留意/3 常态）定深浅与描边——「深环 = L1 重
要」「虚线描边 = 等级靠推导（发送方未声明）」，被抄送方（`↓` 角标）一眼可辨。
数据两源合一同节点：outbox 切片（本机发出）+ `<run>/monitor_inbox.jsonl`
（抄送自留 = 本机收到），按 `message_id` 归并投递事实。轨道是回放定位面：旧
包/无监视 run 为空轨（一等退路），不阻塞任何既有轨道。

**直播投影（「Watcher 监控」三栏）**：控制台的实时面板把「谁在说话」拆成三栏，
标题即方向，不留歧义——**Watcher 判定**（本 run 的判定流：每拍判定/候选/纠错/
终态，来源 watcher.log）/ **发件箱**（从具身平台发出的每一封，来源 outbox
spool）/ **收件箱**（具身平台收到的每一封：节点信箱 + 抄送自留）。中期/长期摘要
不再占栏——Monitor 起中期观察的产出只走邮件（本栏），进程内摘要仍在「事件流」
页签整条可见。邮件两栏的数据来自 `GET /mails`（同一份 F12 节点投影），卡片按
真实邮件形态呈现（折叠 = 邮件列表行，展开 = 完整信封）；范围开关「本 run /
全部」两栏共用一份数据，避免栏与栏各说一个范围。协议细节见
`MAIL_PROTOCOL.md`「直播收发两箱」。

## 5. 能力声明与注册表


新 watcher 接入 = **注册表加一项** + **一个 runner 文件**：

- `runner`：脚本名（相对 `platform/`）。
- `wire.watcher_type` / `wire.watcher_backend`：wire 兼容映射（见下）。
- `parameters`：注册表私有参数名；server 只会把这些 + 公共参数转成 argv。
- `capabilities`：`early_stop`（可否软停 VLA）、`memory`（中期/长期记忆）、
  `human_verdict`（是否人工点击）、`progress`（是否上报进度百分比）。
- `listed`：是否出现在 `/watcher-schemes` 产品列表（自动判定的引擎变体走
  `watcher_backend` 选择，不单独列出）。

### wire 兼容（老调用方零改动）

| 老字段 | 映射 |
|---|---|
| `watcher_type=vlm`（默认） | Link 方案，`watcher_backend` 选判定进程 |
| `watcher_type=human` | 人工判定方案 |
| `watcher_type=rules` | 规则判定方案（运行时为 **`--watcher-scheme rules`**；无模型，vlm 三件套无需配置） |
| `watcher_backend=kimi`（默认） | `watcher.py` |
| `watcher_scheme=<注册表 id>` | 新写法；与显式 `watcher_type`/`watcher_backend` 矛盾时 server 返回 400 |

## 6. 现有实现对照

| 实现 | runner | 层组合 | 备注 |
|---|---|---|---|
| 模型判定（API id `link`） | `watcher.py` | 主判定，可配 Monitor 上下文和长期记忆 | 判定提示词可选证据核验、目标直判或 P12a。模型默认复用 Brain，也可独立配置；§4.2 step-sequencer 与纠错共用。 |
| 人工判定 | `human_watcher.py` | 仅主层（可外挂记忆） | 无模型；额外私有参数 `--verdict-file`（POST /verdict 落点） |
| 规则判定 | `watcher.py`（`--watcher-scheme rules`） | 仅主层，无模型 | 2026-09 建制（2026-10 增列失败规则）：启用规则（**归位判完成** / **无运动判失败**）逐拍本地核对，触发即投 complete / error 合成票，走 Link 同款滑窗确认 |
| K3 观察层（Monitor 外挂） | `memory_lane.py` | 中期 + 长期 | 共享实现；`monitor=mid_term` 时由 server 拉起（`/run memory=true` 走遗留映射同落此处）。2026-10 起思考自成一体：`--thinking/--no-thinking` 恒双极显式，env 链 `VLM_MONITOR_*`（见 §4.3） |

P12a 使用十张图检测模型的 A/B/C/D 首 token 打分能力。独立模型端点可使用
字面标签 logprob 或 Wall Brain/vLLM 的 token ID 协议。两种协议都需要四个
有效分数，归一化只反映四标签内的相对概率。模型不支持时，使用同一个模型
做 JSON 判定。旧 `watcher_scheme=wallbrain_choice` 迁移为 `link` 和
`link_prompt_profile=p12a_choice`，保留已配置的模型接入参数。

### 6.1 规则判定头（规则方案的判定来源 —— 归位判完成 / 无运动判失败）

**适用场景**：任务本身的终局判据是纯几何/动力学（「双臂回到归位区并落
稳」= 完成、「机械臂长时无运动」= 失败）。规则判定头与 Link 同一
runner（`watcher.py --watcher-scheme rules`），
但判定轮不调模型：每拍按内部固定节奏合成 ongoing 投票（reason = 「规则
判定中（归位未触发）」，`infer_s=0`，无 prompt/帧落盘）；合成票的进行中
理由按本 run 生效的规则槽位措辞（2026-09-19 文案归位）——仅无运动判失败
生效时写「规则判定中（无运动超时未触发）」，两规则同开写「规则判定中
（归位未触发且无运动超时未到）」，归位默认句保持 `RULES_VOTE_REASON`
对外兼容锚。**采样节奏不是
面板参数（2026-09 v3 用户定调）**：未显式给 `--judge-interval-s` 时内部
固定 **0.2s/拍**——纯本地读数（观测缓存供帧）无模型往返，用户语义只有
「进入归位区 + 连续停留达到停留判定时长（默认 1s）即触发」，触发时延咬
在判定时长内；显式给定的间隔/Hz 环境链照常生效（wire 兼容保留），保存
的 Link 节奏默认在规则方案下静默剥离（合并哲学同款）。投票走与 Link 完
全同一条收集/滑窗连判管道（`--confirm-n` / `--confirm-window`，同 Link 建
制键）；归位规则在收集侧既有「触发替换」点把触发轮投票替换为 complete
（`source= home_judge` 溯源、VOTE_NOTE 同为兜底口径）；2026-10 增列的
**无运动判失败规则**（`motion_judge`）在同一替换点把触发轮投票替换为
error（`source= motion_judge` 溯源），后续失败收尾、滑
窗确认、子步推进、停机权、接管期间弃权全与 Link 兜底票同义。

参数面（注册表 `parameters`）：`watcher_states`、`link_confirm_n`、
`link_confirm_window`、`enforce_stop`、`confirm_n`、`motion_judge`、
`motion_judge_timeout_s`；模型系 argv（vlm 三件套
/ thinking / 记忆车道 / 初始帧 / prompt·帧落盘）一律不下发。

**人工辅助（用户定调放宽）**：规则头是自动判定头的一档，`human_assist`
与 Link 同语义受理——显式 true / 保存的平台默认照常生效；判定来源仍是
归位规则，人工辅助只是叠加的人侧覆盖通道（人可确认完成推进子步/终局，
连击确认走人工键 `human_confirm_n`，与 Link 的人工辅助同一门）。判定
状态能力上限 = 全三态（2026-10）：完成票由归位规则产出、失败票由无运动
判失败规则产出（依赖 error 圈选）、纠错态由人侧点击使用——人侧未圈选
状态的点击按 `watcher_states` 圈选口径 409。

**规则槽位建制（用户定调 2026-09，归位判断即规则槽的第一项实现）**：

| 方案 | 归位判断勾选语义 |
|---|---|
| Link | **规则兜底**：触发轮替换该轮判定为 complete，辅助 AI 判定 |
| 规则判定（rules） | **判定来源**：勾选即启用规则——未启用任何规则（归位判完成 / 无运动判失败）的规则方案没有判定来源，`/run` 恒 400 教学报错（不管请求带键与否；全空启动 = 静默永判 ongoing，与「未启用状态恒静默不判」根本性区别） |
| 人工判定 | **不提供规则兜底**：显式 human+home_judge → 400 教学（人判的就是终局，自动票不入场）；settings 幽灵值随保存默认静默剥离 |

未来更多辅助规则在同一槽位同位增列（勾选即启用），共用本表语义。

**无运动判失败有自己的判断逻辑（2026-10）：仅规则判定方案支持**（Link
的失败判定由模型给出、人工判定人判终局；非规则方案显式带
`motion_judge=true` → 400 教学，保存的默认静默剥离）；且依赖「失败」
（error）判定状态本次圈选——未圈 error 显式 true 同样 → 400（表单侧
「失败」未勾选时开关置灰、取消圈选回落关闭）。判定逻辑：任一关节相对
最近一次运动定格的累计位移超 1° 记一次运动，连续无运动达到**无运动判定
时长**（`motion_judge_timeout_s`，默认 10s，带 [1, 300] 秒）的判定轮换为
error——换算看数按判定头节奏折算（规则头 0.2s/拍 ≈ 50 看）且 ≥2 看；
采样与归位判断同一套墙钟拍（0.2s）——（归位判断在）Link 头上
2026-09-19 起同样与规则头共享墙钟拍采样，本规则仅规则头可达（见下节
「归位判断有自己的判断逻辑」：判定节拍被拉垮时超时会膨胀数倍，已解耦）；
失联拍中立（不累计不清零），暂停/悬停/弹窗/接管期判定派发全面暂停故
不计时。

**归位判断有自己的判断逻辑（2026-09 v2）**：不再跟随别的 watcher 方案
的判断参数——落稳/wall-clock 判定由规则自己的**停留判定时长**
（`home_judge_settle_s`，默认 1s，带 [0.2, 10] 秒）决定：任一臂先实测
实质离开 home 区（武装门——位移相对本归位周期基线过远带：关节
max(15°, 2×容差)；位姿 max(15cm, 3×半径)；例如：步进
复位后 home 区残摆会瞬穿带，「任拍出带即武装」的老口径把从未执行的
子步连带判完成，微挪不算离开），再双臂同时回带内并连续停留达到本时长
即判 complete。**采样节拍与判定节拍解耦**：
规则状态机按墙钟拍（0.2s）采样——判定循环的空转/收集等待点都喂拍；
旧制把采样绑在判定轮上，判定节拍被 shed/跨步陈票/慢推理拉垮（实测
7-10s/票）时整个「离带→回带」窗口漏看：消费锁永不解锁（臂进 home 区
停再久也不触发）、旋钮秒数膨胀数倍。现在「停留判定时长」就是墙钟秒数。
**子步推进/纠偏结束 = 新归位周期**：武装/消费锁/落稳计数全复位，新子步
必须重新实测「离带→归位落稳」才作数（旧制消费锁只有「实测出带」一条
解锁路，窗口漏看即焊死）。落盘/邮件/回放归位票相关 `source`/`judge`
标签不变；`home_judge_trigger` 行改为触发置位沿一发（墙钟拍下每拍必发
是 5 行/秒的噪音），`home_judge_probe` 分带/节流语义不变。

**规则道独立生效（2026-09-19 建制，权限序 人工 > 规则 > 模型）**：触发
锁存置位即按规则自己的结论走完推进/终局——不等下一个模型判定轮（旧制
触发后还要把 2 个判定轮的票替换成 complete 凑滑窗，推理慢时生效尾巴挂
在模型节拍上）。规则的条件评估与确认 = 武装门 + 落稳墙钟时长，滑窗
confirm_n 是模型道的防抖，不叠加到规则道。压制序（规则道不开枪的条
件）：人工在场（接管/辅助期）> 持物先验未清（放置类子步、无释放见证，
落 `home_judge_vetoed` 行，一次锁存期一行）> 触发。生效落
`watcher_judge` 行（`judge=home_judge`、`lane=rule`）供回放/复盘溯源；
触发锁存盖「子步章」，子步一切换旧章即废（人工辅助推进等路径也兜住）。
推进落账瞬态失败不消费锁存，隔一个判定间隔重试。

**持物否决**：归位位置只
证明「臂到了 home」，证明不了「已释放」。Link 头上归位触发欲替换的
那轮判定，若模型在同一票里自报目标仍在夹爪（结构化字段
`current_held_object` 命名词项），**或持物先验未清**（本 run 早前自报
持物、此后没有释放见证——此时当前票哪怕报 none/uncertain 也不足以让
纯位置证据接管结论），保留模型票原
样不做替换，并落 `home_judge_vetoed` 行（带 held/prime_held/帧指纹）；
非放置类子步不受影响。事故链复盘：香蕉全程被夹在指
间归位照判 complete，步 1 误判推进后步 2/3 连环误判——本否决在步 1
即截断该链。

**持物先验闸（同日复盘，与释放门/归位否决同属「同模型近邻证据」闸门族）**：
释放门拦「同一票里自相矛盾」，持物先验拦主流形态——模型若干拍前自报持物
（`current_held_object` 命名词项），后来单帧幻觉把「看不清」翻供成「已释放」
并投 complete。规则只认模型结构化字段：**任何有效票自报持物即记先验**（跨子
步不清——步切换不换物理世界）；**释放见证**才清先验——非 complete 票亲
眼报空（none/无），或 complete 票「报空 + 直接落位证据」
（direct_placement_evidence=true——快释放场景没有中间态 ongoing 空爪票
可等，缺了这条合法完成会死锁）；complete 票里光报 none 不算（被审对象
不能自备见证）；uncertain/不确定/遮挡 不动先验。先验非空且为放置类子步
时，complete 票必丢（`watcher_judge_dropped`
reason=`goal_reported_complete_while_prime_held`，带 prime_held/
prime_seq）——想谈完成，先给一张「亲眼看见空爪 / 完整看见落位」的票。
先验锁存另有**有界释放**兜底（F5，2026-09-19 判据复核补记）：锁存龄随
有效判定票累计（每票 +1，持物续报刷龄），超过 `HELD_PRIME_MAX_TICKS`
（=30 拍，最大确认窗 20 拍的 1.5 倍）仍无释放见证 → 闸口消费点按陈旧
证据自动清先验，落 `watcher_held_prime_expired` 溯源行（带 prime_held/
prime_seq/held_ticks）；过期释放后 complete 票不再被本闸必丢规则拦截，
照常进窗确认——否则「先验持物、此后模型只报不确定」会把 run 永久锁在
丢票循环里。

**关节归零自动标定**（`home_judge_auto_calibrate`，settings 键，
export=False 机器位姿绑定）：开 = 每次自研关节归零（顶栏手动
`/joint_zero`、任务结束自动归零——全平台仅此一条 ReturnHome 通道）
**到位后**，立即把当前双臂末端位置自动重标为 home 球心（读数链与手动
`/home-judge/calibrate` 同一实现）。联动点挂在归零后台线程成功支尾部：
ReturnHome 的 RPC 是同步的（返回即关节已到位），标定并行其后，主链路
（run 线程 / HTTP 受理）从不被等、零延迟增加；标定 best-effort——读位姿
失败 / 读数为空 / 落盘失败只记日志，绝不反伤已完成的归零。球心是 run
发车快照语义：本次写入对下一条 run 起生效，已在场 run 不回推。

**抓夹零点校准不在 ReturnHome 通道上**（2026-09-19 定调，同日右夹爪
零点漂移事故修复链）：厂商 auto-zero 例程全程 ~20s、会把双侧夹爪压上
硬止点——归位不为它变长，它是独立维护操作（motion RPC
`CalibrateGripperZero`；平台 POST `/gripper-zero/calibrate` / 设置页按钮 /
`xrctl gripper-zero calibrate` / MCP `platform_gripper_zero_calibrate`。
端点归 system0 控域：run 持锁期间必被拒；触发前提爪内无物）。状态面板
夹爪开度自此按厂商量程 0~1.53 归一（0=闭合、100=全开），并透出
gripper_effort 电机电流——失能冻结签名是「位置定死 + 电流贴 0」。
