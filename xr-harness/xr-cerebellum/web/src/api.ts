import { ControlStream, type ControlStreamMessage } from "./controlStream";
import { currentLocale, type Locale } from './i18n';
import { addTraffic, recordHttpUpload } from './netStats';
export interface System0ResetReply {
  ok: boolean;
  system0: string;
  scene: string | null;
  detail: string;
}

export interface System0CameraStream {
  id: string;
  stream_id: string;
  label: string;
  display_label?: string;
  role: string;
  whep_url: string;
  mjpeg_url?: string;
}

export interface System0Scene {
  id: string;
  label: string;
  summary: string;
  config_ref?: string;
  robot?: string;
  gripper?: string;
  available?: boolean;
  unavailable_reason?: string;
}

/**
 * Typed client for the cerebellum HTTP service.
 *
 * Wire contract (cerebellum/platform/server.py):
 *   POST /run /stop /pause /resume /terminate, GET /healthz /status /state /obs
 *   GET /logs?task_id&stream=vla|watch&offset, /mail?offset                 — byte-cursor tails
 *   GET /events?task_id&limit&sources, POST /events                         — 统一系统事件流
 *   GET /tasks, /config                                                     — listings + defaults
 * Every response carries `Access-Control-Allow-Origin: *`, so the client may talk to the
 * cerebellum either through the dev proxy (base '/cerebellum') or cross-origin directly.
 */

import type { GroundingCapture, GroundingDocument, GroundingViewSubmission } from './grounding';
// 回放时间线的 wire 类型集中在 replayTimeline.ts（与纯函数同处），api.ts 只引用
// 给 recordingTimeline() 标类型——避免两处各维护一份字段清单。
import type { ReplayMailNode, ReplayTimeline } from './replayTimeline';
// 任务卡片的领域类型（TaskCard/TaskCardDraft/TaskCardSummary）与粘贴解析的
// 纯函数集中在 taskCard.ts——api.ts 引用类型 + importText 的本地预检复用它；
// CerebellumClient 由此结构性满足 taskCard.ts 的 TaskCardsApi 接口。
import { parseCardText } from './taskCard';
// XR-Harness 保存回执的 reload 块类型(与三态文案纯函数同处,api.ts 只引用
// 给 saveXrHarnessConfig 标返回——与 replayTimeline/taskCard 同款纪律)。
import type { XrHarnessReloadResult } from './xrHarnessStatus';
// 系统监视的 wire 类型集中在 sysmon.ts（与展示纯函数同处），api.ts 只引用。
import type { SysmonNow, SysmonSeries, SysmonRpcWire } from './sysmon';
export type { SysmonNow, SysmonSeries, SysmonRpcWire, RpcRenderRow, RpcRow, LinkCard } from './sysmon';
import type {
  SuggestTitleRequest, SuggestTitleResult, TaskAssistRequest, TaskAssistSuggestion,
  TaskCard, TaskCardDraft, TaskCardSummary, TaskCardSearchOptions,
} from './taskCard';

// 两套 grounding 的 view 类型不能都叫 GroundingView：冻结标注流（/groundings/*）用
// 下方的 GroundingViewSubmission；SAM3 每拍叠加层（GET /grounding/<task_id>）用
// GroundingView interface（见 GroundingLatest）。
export type { GroundingCapture, GroundingDocument, GroundingViewSubmission } from './grounding';

// ── Response types (wire shapes one-to-one with the service) ──────────────────

/** Which half of the cerebellum this run launched. joint = VLA loop + watcher judge
 *  (the full cerebellum task); vla = motion only (no judging — VLA-effect testing);
 *  watcher = judging only (no motion — the VLM judges the live scene). */
export type RunMode = 'joint' | 'vla' | 'watcher';
/** 判定进程：Guard V4 / Guard Shadow 判定头已整链移除（后端注册表项与桥接进程
 *  删除，guard_uri / guard_confirm_n / input_interval_s / input_hz 成为
 *  REMOVED_RUN_FIELDS——显式发送 → 400），只剩 'kimi'（Link 现有 VLM watcher）。 */
export type WatcherBackend = 'kimi';
/** 历史 wire 并集：旧 run 的 run.json / 任务列表 / 事件流仍可能携带已退役的
 *  guard_v4 / guard_shadow 字面值——展示侧（TaskHistory 标签等）按本类型读取
 *  历史任务；新发车 / settings 只见 'kimi'（WatcherBackend）。 */
export type AnyWatcherBackend = WatcherBackend | 'guard_v4' | 'guard_shadow';

/** Backward-compatible wire values understood by the current server. The UI presents
 *  `vlm` as the built-in `Link` watcher scheme. New schemes should use the descriptor
 *  contract below and keep their own scheme id separate from this legacy field.
 *  'rules' = 规则判定（2026-09）：watcher.py 的无模型判定模式——启用规则
 * 逐拍核对（当前 = 归位判断），触发即投 complete 票。 */
export type WatcherType = 'vlm' | 'human' | 'rules';

/** 判定首帧来源（Link 专属，三档）：'instruction' = 每个子步开始时重锁的参考帧
 *  （默认）；'task' = 整条 run 的第一帧，全程不变；'off' = 不带参考帧。
 *  旧布尔 wire（true/false）仍被服务端接受并归一为 instruction/off。 */
export type InitialFrameMode = 'off' | 'instruction' | 'task';

export type WatcherSurface =
  | 'link-lanes'
  | 'human-judge'
  | 'progress-judge'
  | 'status-card'
  | 'progress' // compatibility with early third-party descriptors
  | 'custom';

export interface WatcherSchemeParam {
  key: string;
  label: string;
  type: 'text' | 'number' | 'boolean' | 'select';
  default?: string | number | boolean;
  options?: Array<{ value: string; label: string }>;
  help?: string;
}

/** A watcher plugin's self-description. The scheme owns both its parameter panel and
 *  its runtime surface; the shell only chooses the surface and passes task snapshots. */
export interface WatcherScheme {
  id: string;
  label: string;
  description: string;
  wire: { watcher_type: WatcherType };
  surface: WatcherSurface;
  defaults?: Record<string, unknown>;
  configuration_error?: string | null;
  /** New registry shape. Older registries may expose only `parameters`. */
  params?: WatcherSchemeParam[];
  parameters?: string[];
  /** 判定状态能力上限（complete/mistake/error 子集）；缺省 = 全三态。 */
  supported_states?: string[];
  verdicts?: string[];
  capabilities?: {
    progress?: boolean;
    human_verdict?: boolean;
    memory?: boolean;
    early_stop?: boolean;
  };
  available?: boolean;
}

export interface WatcherSchemesPayload {
  schemes: WatcherScheme[];
}

/** 平台固定的 Watcher 原子观测能力（取当前/首帧/过程记忆）；任务卡片只需
 * 携带 prompt 与 capability id，导入机由本机实现自动映射。 */
export interface WatcherCapabilitiesPayload {
  capabilities: Record<string, {
    id: string;
    placeholder: string;
    streams: string[];
    description: string;
  }>;
}

/* ── 影子判定只读面板（GET /api/v1/shadow-watchers）───────────────────────────
 * 控制面 /api/v1 资源读（同源 base /cerebellum 由服务端前缀别名剥掉）。后端契约
 * 固定：HTTP 200 JSON；默认未启用 = {ok:true, plugins:[]}。页面只读——没有
 * 启用/等待/停用等写操作入口。 */
export interface ShadowWatcherEvidence {
  /** 观测墙钟（epoch 毫秒）。 */
  observed_at_ms: number;
  /** 关联 run 的任务 id；null = 脱离 run 的独立观测。 */
  run_id: string | null;
  /** 证据来源标识（插件自报的采集通道）。 */
  source: string;
  /** 一行人类可读摘要。 */
  summary: string;
}

export interface ShadowWatcherPlugin {
  id: string;
  label: string;
  status: 'idle' | 'running' | 'unavailable' | 'error';
  /** 最近一条有效证据；null = 尚无。 */
  latest_evidence: ShadowWatcherEvidence | null;
  /** 插件自身错误原因（status=error 或 unavailable）——单插件的账，不覆盖其它插件。 */
  error?: string;
}

export interface ShadowWatchersPayload {
  ok: boolean;
  plugins: ShadowWatcherPlugin[];
  /** 影子 profile 自身的加载/装配错误（全局层，与单插件 error 分账呈现）。 */
  profile_error?: string;
}

/* ── 统一扩展盘点（GET /api/v1/extensions）───────────────────────────────────
 * 只读契约：kind/protocol/wired 是后端词汇表，extensions[] 只含公开字段
 * （没有安装路径、入口或秘密）。面板开关只读其中 kind="panel" 的条目，
 * 其它 kind 由各自消费者使用。 */
export interface ExtensionKind {
  kind: string;
  protocol: string | null;
  wired: boolean;
}

export interface ExtensionEntry {
  kind: string;
  id: string;
  version: string;
  protocol: string;
  enabled: boolean;
  source: string;
  status?: string;
  detail?: string;
  /** runtime = 运行态观测（仅 telemetry / shadow-watcher）；selection = 选择态
   *  （selected = 已选择·可供任务选择，不是运行中）。缺省按 selection 展示。 */
  status_scope?: 'runtime' | 'selection';
}

export interface ExtensionsPayload {
  ok: boolean;
  schema: number;
  /** default | legacy | unified | unavailable（旧后端可能没有该字段）。 */
  source: string;
  /** 影子采样间隔（秒；盘点当前生效值，见 extensions.py inventory）。 */
  sample_interval_s?: number;
  /** 旧后端可能不返回 kinds；没有 panel wired 时前端保持默认面板。 */
  kinds?: ExtensionKind[];
  extensions?: ExtensionEntry[];
  diagnostics?: string[];
}

/* ── 宿主扩展管理（GET / POST /api/v1/extensions/manage，2026-11 插件管理页）──
 * 契约：GET = 现有 inventory（schema/ok/source/kinds/extensions/diagnostics）
 * + candidates（全部已安装可信候选）+ management（宿主管理面）。POST body =
 * 完整 Profile；保存只落盘、需重启生效，不改变当前 boot 状态——页面必须区分
 * 「草稿」（本地编辑）、「待重启」（saved ≠ active）与「当前有效」（active +
 * extensions 运行观测）三层。 */
export interface ExtensionCandidate {
  kind: string;
  id: string;
  version: string;
  protocol: string;
  source: string;
  detail?: string;
  /** watcher/monitor：内置 id 或变体 base——同 base 变体只启一个。 */
  base?: string;
}

export interface ExtensionProfileEntry {
  kind: string;
  id: string;
  /** 缺省 = true（与后端 entry.get("enabled", True) 同语义）。 */
  enabled?: boolean;
  protocol?: string;
  version?: string;
  /** human-input 专属：宿主授权的输入通道；后端校验，页面只沿用不发明。 */
  channel?: string;
}

export interface ExtensionProfile {
  schema: 1;
  extensions: ExtensionProfileEntry[];
  /** 影子采样间隔（秒，5–300）；缺省 = 未配置。 */
  sample_interval_s?: number;
}

export interface ExtensionManagement {
  authority: 'legacy' | 'managed' | 'env';
  writable: boolean;
  boot_id?: string;
  restart_available?: boolean;
  missing_extensions?: Array<Pick<ExtensionProfileEntry, 'kind' | 'id'>>;
  /** 已保存配置与当前 boot 不一致——重启后生效。 */
  pending_restart: boolean;
  /** 本次启动实际生效的 profile；legacy 时为 null。 */
  active_profile: ExtensionProfile | null;
  saved_profile: ExtensionProfile | null;
  /** 服务端从当前已注册条目生成的初始草稿（不钉版本；不代表正在运行）。 */
  draft_profile: ExtensionProfile | null;
  /** 统一 profile 生效（authority=managed/env）且检测到旧版影子 env 时为真——
   *  旧 env 已被忽略、不参与运行（纯 legacy 模式恒为 false；只读提示）。 */
  legacy_shadow_override: boolean;
  error?: string;
}

export interface ExtensionsManagePayload extends ExtensionsPayload {
  candidates?: ExtensionCandidate[];
  management?: ExtensionManagement;
}

export interface ExtensionsManageSaveReply {
  ok: boolean;
  /** restart-required = 与当前 boot 有效选择不同；unchanged = 与 boot 选择等价。
   *  文件仍会落盘；是否提示重启只以 management.pending_restart 为准。 */
  application: 'restart-required' | 'unchanged';
  management: ExtensionManagement;
}

export const FALLBACK_WATCHER_SCHEMES: WatcherScheme[] = [
  {
    id: 'link',
    label: '模型判定',
    description: 'VLM 结合画面、任务记忆和 VLA 状态判断任务终态。',
    wire: { watcher_type: 'vlm' },
    surface: 'link-lanes',
    params: [
      { key: 'judge_interval_s', label: '判定间隔（秒）', type: 'number', help: '每隔多少秒触发一次 Link 判定（0.1 = 0.1s/次 高频；10 = 慢节奏）。' },
      { key: 'mid_term_s', label: '中期间隔', type: 'number' },
      { key: 'long_term_midterms', label: '长期周期', type: 'number' },
      { key: 'enforce_stop', label: '判定控制权', type: 'boolean', help: '开（默认）：AI 的确认判定真实生效——complete 完成收尾 / 子步推进、error 停机或失败转接管、mistake 纠偏等联动；关：影子模式，只记录判定，不触发任何联动。人工接管期间 AI 恒不判定，只认人工判断。' },
      { key: 'correction', label: '纠错自动纠偏', type: 'boolean', help: '判定 mistake（做错但可纠偏）确认后用 K3 生成一条短纠偏指令临时接管，回轨后恢复原步。需要判定控制权开启。' },
      { key: 'mistake_confirm_n', label: 'mistake 确认次数', type: 'number', help: '滑窗内几次同向 mistake 判定才触发纠偏（默认 2）。' },
      { key: 'correction_cycles', label: '纠偏 cycle 保底', type: 'number', help: '纠偏指令注入后最多评估的 VLA cycle 数（默认 5；提前回轨会提前恢复）。' },
      { key: 'max_corrections_per_step', label: '每步最大纠偏次数', type: 'number', help: '同一子步用尽后再次 mistake 升级为 error 并回报大脑（默认 3）。' },
      { key: 'link_confirm_n', label: '滑窗·触发次数', type: 'number', help: '最近 N 判内同向终局满本次数才算真实判定（默认 2）。' },
      { key: 'link_confirm_window', label: '滑窗·窗口判数', type: 'number', help: '滑窗长度，自动不小于触发次数（默认 5）。' },
      { key: 'thinking_judge', label: 'Judge thinking', type: 'boolean' },
    ],
  },
  {
    id: 'human',
    label: '人工判定',
    description: '人看画面并点击成功/失败；判定控制权开 = 点击软停任务，影子模式 = 只记录判定。',
    wire: { watcher_type: 'human' },
    surface: 'human-judge',
    params: [
      { key: 'human_confirm_n', label: '人工确认次数', type: 'number', help: '连击 N 次同向点击才确认（防误触）；人工辅助覆盖点击共用同一门（默认 1）。' },
    ],
  },
  {
    id: 'rules',
    label: '规则判定',
    description: '不调模型：启用规则（归位判完成 / 无运动判失败）逐拍核对，触发即投 complete / error 票，走本道滑窗确认。',
    wire: { watcher_type: 'rules' },
    surface: 'link-lanes',
    // fallback 镜像的是「老服务端」形状：2026-10 前的服务端规则方案能力上限
    // 只有 complete。新服务端经 /watcher-schemes 下发全三态（完成/失败/纠错）。
    supported_states: ['complete'],
    params: [
      { key: 'home_judge', label: '归位判完成', type: 'boolean', help: '双臂「离位再收回」并连续停留达到判定时长触发即投完成票——规则方案的判定来源。' },
      { key: 'home_judge_settle_s', label: '停留判定时长（秒）', type: 'number', help: '连续停留在归位带内本时长（默认 1s）即判 complete——归位判断自己的判断逻辑；内部 0.2s/拍采样（节奏为实现细节，非参数）。' },
      { key: 'motion_judge', label: '无运动判失败', type: 'boolean', help: '双臂持续无运动达到判定时长即投失败票——规则方案的失败判定规则；需先在「判定状态」勾选「失败」。' },
      { key: 'motion_judge_timeout_s', label: '无运动判定时长（秒）', type: 'number', help: '持续无运动本时长（默认 10s）即判 error——无运动判失败规则自己的判断逻辑；任一关节累计位移超 1° 记一次运动。' },
      { key: 'link_confirm_n', label: '滑窗·触发次数', type: 'number', help: '最近 N 判内同向终局满本次数才算真实判定（默认 2，与 Link 同一门）。' },
      { key: 'link_confirm_window', label: '滑窗·窗口判数', type: 'number', help: '滑窗长度（默认 5）。' },
      { key: 'enforce_stop', label: '判定控制权', type: 'boolean', help: '开（默认）：规则触发的 complete/error 真实生效——完成收尾 / 子步推进 / 失败停机；关：影子模式，只记录判定。' },
    ],
  },
];

/** §4.2 指令清单：active run 的 step-sequencer 直播状态（server 从 plan.json 读；
 *  单指令 run 与旧服务器为 null）。 */
export interface PlanSnapshot {
  task?: string | null;
  /** An explicit goal, independent of the task text used for execution. */
  overall_goal?: string | null;
  total: number;
  active: number | null;
  /** Monotonic compare-and-swap token for runtime queue edits. */
  revision?: number;
  active_instruction: string | null;
  /** 当前实际下发给 VLA 的指令（纠偏 overlay 时为纠偏文本）。 */
  current_instruction?: string | null;
  correction?: {
    instruction?: string;
    reason?: string;
    episode?: number;
    step?: number;
    budget_cycles?: number | null;
    /** 人工纠偏：true = 悬停待指令（操作员还没发送纠偏指令）。 */
    pending?: boolean;
    applied_at?: number;
  } | null;
  steps: { id: number; goal_id?: string; original_order?: number | null; completion?: { kind: string; confirmed_at: number; observed_at: number; reason: string }; instruction: string; status: string; corrections: number }[];
}

/** Full task-id addressed Plan control response (GET/POST/PATCH /plan).
 *  The same shape is intentionally usable by WebUI, CLI and an MCP adapter. */
export interface RuntimePlanDocument {
  schema_version?: number;
  revision?: number;
  task?: string;
  has_motion?: boolean;
  steps: { id: number; goal_id?: string; original_order?: number | null; completion?: { kind: string; confirmed_at: number; observed_at: number; reason: string }; instruction: string; status: string; corrections?: number }[];
  active: number | null;
  correction?: Record<string, unknown> | null;
  updated_at?: number;
  [key: string]: unknown;
}

export interface RuntimePlanReply {
  ok: boolean;
  task_id?: string;
  running?: boolean;
  revision?: number;
  active?: number | null;
  total?: number;
  active_instruction?: string | null;
  current_instruction?: string | null;
  current_mode?: string;
  plan?: RuntimePlanDocument | null;
  changed?: Record<string, unknown>;
  source?: string;
  expected_revision?: number;
  current_revision?: number;
  error?: string;
}

export interface RuntimePlanEdit {
  operation?: 'update' | 'switch' | 'append' | 'replace_pending' | 'clear_pending' | 'replace' | 'remove' | string;
  instruction?: string;
  instructions?: string[];
  /** Friendly alias accepted by the server for replace_pending/append. */
  steps?: string[];
  step_id?: number;
  task?: string;
  expected_revision?: number;
}

export interface Snapshot {
  teleop?: { active: boolean; paused?: boolean; error?: string; action_id?: string };
  ok: boolean;
  busy: boolean;
  /** /pause sentinel state for the active run (false when idle). */
  paused: boolean;
  /** 人工判 error 点击的临时悬停（/hold 或 error 连击记账落哨兵；弹窗「取消」
   *  删除——armed pending 期间换向点击被服务端 409 护栏拦截）：机械臂已取消
   *  在飞 chunk、原地保持，等判定确认或放弃。老服务器无此字段按 false 处理。 */
  human_hold?: boolean;
  active_instruction: string | null;
  /** §4.2 指令清单的子步进度（null = 单指令 run / 旧服务器）。 */
  active_plan?: PlanSnapshot | null;
  /** Structured task fields for distinguishing a brain-dispatched run from WebUI input. */
  active_task?: string | null;
  active_detail?: string | null;
  active_task_id: string | null;
  active_source?: string | null;
  /** 数采卡片任务标识；存在时 SW1/SW2 在服务端保留给运行控制。 */
  active_card_id?: string | null;
  active_run_mode?: RunMode | null;
  /** 运行方案（model = 模型驱动 / manual = 人工遥操 / observe = 仅观察；老服务器缺省）。
   *  接管不改本字段——模型 run 全程保持 model，驱动权切换只看 takeover 相位。 */
  active_execution_scheme?: 'model' | 'manual' | 'observe' | null;
  /** 本模型任务启动时解析并下发的主从跟随实值。 */
  active_master_follow?: boolean | null;
  active_takeover_replay?: boolean | null;
  /** 当前模型 run 的接管回放最高速度倍率（默认 3x，范围 0.2x～8x）。 */
  active_takeover_replay_speed_ratio?: number | null;
  /** 当前模型 run 的接管理由输入方式：true（缺省）= 并行补录（点接管立即交权，
   *  理由边做边补录）；false = modal（mistake 弹窗同构「先停再输入」：机械臂原地
   *  悬停弹窗，提交理由才正式交权）。 */
  active_takeover_parallel_reason?: boolean | null;
  /** 「接管等效判定」本 run 值（老服务器无键 → null）：true = 人工接管确认
   *  时同记一笔等效判定（目标见下键），watcher 判定事件带
   *  triggered_by='takeover' 底稿；false = 接管只是接管，不挂判定记录。 */
  active_takeover_judge_equivalent?: boolean | null;
  /** 接管等效判定的目标判定本 run 值（老服务器无键 → null）：
   *  complete 完成 / mistake 纠错 / error 失败（仅上键为 true 时有意义）。 */
  active_takeover_judge_equivalent_state?: 'complete' | 'mistake' | 'error' | null;
  /** 「覆盖理由必填」矩阵本 run 值（老服务器无键按旧行为：接管/失败必填、
   *  完成不问理由）：true = 对应弹窗出现且理由非空必填；false/缺省 =
   *  弹窗不出现、理由按空直接生效。 */
  active_takeover_reason_required?: boolean | null;
  active_error_reason_required?: boolean | null;
  active_complete_reason_required?: boolean | null;
  /** AI watcher 是否开启人工覆盖按钮。人工 watcher 本身无需此开关。 */
  active_human_assist?: boolean;
  /** Monitor 监视方案本 run 落地值（Monitor 方案 2026-09）：mid_term =
   *  独立监视进程中期观察进行中（null = 本 run 无监视 / 老服务器无键）。
   *  watch_rules = 本 run 是否携带监视规则；window_s/interval_s/overlap =
   *  观察窗口、观察节奏与重叠倍数；report/alert_level = 邮件等级
   *  （阶段汇报默认 L3、规则命中默认 L1）。 */
  active_monitor?: {
    scheme: string;
    watch_rules: boolean;
    /** 本 run 的观察窗口/节奏（秒）与重叠倍数（窗口/节奏）；layout 是画面布局，
     *  details 是三视角细节图张数（老服务器无这组键）。 */
    window_s?: number;
    interval_s?: number;
    overlap?: number | null;
    layout?: string;
    details?: number;
    report_level: number;
    alert_level: number;
  } | null;
  /** 归位判断本 run 落地值（双臂零位归位周期自动记 complete 票；老服务器无键）。 */
  active_home_judge?: boolean;
  /** 本 run 生效的 home 球心（米扁平表 双臂末端 xyz 恒 6 元；null = 关节
   *  零位模式）。由 /home-judge/calibrate 标定，随 run 发车快照生效。 */
  active_home_judge_ref_pos?: number[] | null;
  /** 本 run 生效的 home 球半径（米；null = 关节零位模式）。 */
  active_home_judge_pos_tol_m?: number | null;
  /** 归位判断本 run 落地的停留判定时长（秒；老服务器无键）。 */
  active_home_judge_settle_s?: number | null;
  /** 无运动判失败本 run 落地值（规则方案的失败判定规则，2026-10；老服务器无键）。 */
  active_motion_judge?: boolean;
  /** 本 run 生效的无运动判定时长（秒）。 */
  active_motion_judge_timeout_s?: number | null;
  /** 归位带展示/判定口径（true = 位姿球模式；false = 关节零位模式；
   *  null = 无归位带状态）。 */
  active_home_ref?: boolean | null;
  /** 实时归位带状态（仅本 run 归位判断开启时呈现；老服务器无键）：
   *  zone = 分带（at_home=带内 / tween=中间带 / far=远带；null=读数失败）。 */
  active_home_zone?: 'at_home' | 'tween' | 'far' | null;
  /** 臂身电机最大偏差（度；关节零位模式才有）。 */
  active_home_max_deg?: number | null;
  /** 末端最大位置偏差（cm；位姿球模式才有）。 */
  active_home_pos_err_cm?: number | null;
  /** 归位带展示口径生效球半径（m；位姿球模式才有；老服务器无键）。 */
  active_home_pos_tol_m?: number | null;
  /** 根因（最大偏差者：关节模式 = 哪一臂第几电机、偏差几度；位姿模式 =
   *  哪一臂、偏差几厘米）。 */
  active_home_worst?: {
    side: string;
    joint?: number;
    deg?: number;
    pos_err_cm?: number;
  } | null;
  /** 底座电机角度（度，独立展示——它不进判定）。 */
  active_home_base_deg?: { left: number | null; right: number | null } | null;
  /** 按臂分行的实时归位状态（2026-10 用户定调：当前任务卡分别显示双臂
   *  归位状态与距离；老服务器无键 → 回退聚合 worst 行）。判定口径与
   *  触发语义同源：trigger 须双臂同时在带内，任一臂失联不能让聚合
   *  at_home 虚报（那种轮 agg 的 active_home_zone = null）。 */
  active_home_arms?: {
    side: 'left' | 'right';
    /** 本臂读取有效性（位姿球：xyz 3 分量；关节：臂身分量）——false = 失联。 */
    valid: boolean;
    /** 本臂是否在归位带内（valid=false → null）。 */
    in_band: boolean | null;
    /** 本臂分带（null = 读数失败）。 */
    zone: 'at_home' | 'tween' | 'far' | null;
    /** 位姿球模式：末端到球心距离（cm）。 */
    distance_cm?: number | null;
    /** 位姿球模式：球半径（cm）。 */
    tolerance_cm?: number | null;
    /** 关节零位模式：臂身最偏 |角度|（°）。 */
    max_dev_deg?: number | null;
    /** 关节零位模式：偏差最重的电机号（1 基）。 */
    worst_joint?: number | null;
    /** 关节零位模式：容差（°）。 */
    tolerance_deg?: number | null;
  }[] | null;
  /** 失败转接管本 run 落地值：模型确认失败自动转入接管流程（老服务器无键）。 */
  active_takeover_on_error?: boolean | null;
  /** 当前浏览器人工输入弹窗及最近一次手柄确认/取消边沿。 */
  active_human_dialog?: {
    open?: boolean;
    kind?: 'correction' | 'error' | 'takeover' | null;
    task_id?: string | null;
    button_seq?: number;
    button_action?: 'confirm' | 'cancel' | null;
    button_at?: number | null;
  } | null;
  /** Latest rising edge from the left-gripper SW1/SW2 mailbox.  The execution
   * mode consumes this monotonic sequence to implement a debounced double-click
   * without stealing dialog events. */
  physical_button_event?: {
    seq?: number;
    button?: string | null;
    source?: 'left' | 'right' | string | null;
    at?: number | null;
  } | null;
  physical_button_events?: Array<{
    seq?: number;
    button?: string | null;
    source?: 'left' | 'right' | string | null;
    at?: number | null;
  }>;
  /** Canonical human interaction state (shared by browser and joystick). */
  active_human_interaction?: {
    task_id?: string | null;
    target?: 'base' | 'correction' | string;
    step?: number | null;
    correction_episode?: number | null;
    action?: 'complete' | 'error' | 'mistake' | null;
    streak?: number;
    need?: number;
    streak_expires_at?: number | null;
    /** error 判定（网页/手柄）连击已确认、正在等失败理由——被动开原因框信号。 */
    pending_reason?: boolean;
  } | null;
  /** 人工接管相位（老服务器缺省）：requested = 机械臂交接中（模型原地悬停），
   *  active = 已接管（人工遥操驱动机械臂，观测/判定继续，可取消接管无缝回模型），
   *  failed = 遥操拉起失败、模型已自动恢复驱动（可重试接管）。 */
  takeover?: {
    phase: 'replay' | 'requested' | 'active' | 'failed';
    error?: string | null;
    replay_cursor_ms?: number | null;
    source?: string | null;
    session_id?: string | null;
    requested_at_unix_ms?: number | null;
    active_at_unix_ms?: number | null;
    active_duration_ms?: number | null;
    replay_earliest_ms?: number | null;
    replay_latest_ms?: number | null;
    replay_control_active?: boolean | null;
    cursor_index?: number | null;
    cursor_total?: number | null;
    cursor_fraction?: number | null;
    direction?: 'forward' | 'backward' | 'hold' | string | null;
    speed?: number | null;
    at_earliest?: boolean | null;
    at_latest?: boolean | null;
    trajectory_point_count?: number | null;
    /** 接管理由模式（modal = 先输理由再交权；parallel = 立即交权并行补录）。 */
    reason_mode?: 'modal' | 'parallel' | string | null;
    /** modal 门的当前状态：true = 机械臂已原地悬停、正等在弹窗里提交理由。 */
    awaiting_reason?: boolean;
  } | null;
  /** Which watcher head judges the active run (null on manual-teleop / older servers). */
  active_watcher_type?: WatcherType | null;
  /** Scheme id, e.g. link/human; older servers omit it. */
  active_watcher_scheme?: string | null;
  watcher_state?: string | null;
  watcher_progress?: {
    percent?: number | null;
    state?: string | null;
    stage?: string | null;
    confidence?: number | null;
  } | null;
  /** Which judge process runs the automatic head: always kimi（Guard 判定头已移除）。 */
  active_watcher_backend?: WatcherBackend | null;
  /** 判定状态圈选（本次启用的判定状态；null/缺省 = 能力全量）。人工判定页按键
   *  按它置灰；服务端同口径 409 拒绝。 */
  active_watcher_states?: string[] | null;
  /** Unified 停机权 of the ACTIVE run (tri-state; null = chain default ON). */
  active_enforce_stop?: boolean | null;
  /** 判定确认次数（连击 N 次同向点击才确认）of the ACTIVE run。人工面板据此
   *  决定 error 原因框只在「最终确认那次」点击时弹出。 */
  active_confirm_n?: number | null;
  /** 分方案确认次数（ACTIVE run 生效值呈现；null = 判定头自带默认）：
   *  人工/人工辅助连击、Link AI 滑窗（窗内触发次数 + 窗口长度判数）。 */
  active_human_confirm_n?: number | null;
  active_link_confirm_n?: number | null;
  active_confirm_window?: number | null;
  active_vla_backend?: string | null;
  active_vla_uri?: string | null;
  active_cycles?: number | null;
  active_vla_prompt_variant?: string | null;
  active_vla_prompt?: string | null;
  /** RAP homing state and the last terminal result. */
  zeroing?: {
    active: boolean;
    started_at?: number | null;
    elapsed_ms?: number | null;
    task_type?: number | null;
    task_status?: number | null;
    error?: string | null;
  };
  /** System 0 执行层选择（/system0 注册表 id；老服务器缺省）。 */
  system0?: string;
  /** Effective executor, including the active run's pinned target. */
  execution_system0?: string;
  started_at: number | null;
  /** run 进行中 = 数据包录制进行中（回放包 per-run 默认开；老服务器无此键
   *  → undefined，显示侧按 busy 推导）。相机头「当前录制时间」计时器的开关。 */
  active_recording?: boolean;
  /** Actual native world progress; never extrapolate it from wall time. */
  recording_clock?: {
    kind: 'simulation'; status: 'ready' | 'unavailable';
    elapsed_s: number; error?: string; frozen?: boolean; holding_last_sample?: boolean;
  } | null;
  /** 本 run 是否勾选「录制视频」（null/undefined = 无活动 run 或老服务器）。 */
  active_record_video?: boolean | null;
  /** 本 run 是否勾了「跳过任务暂停」（null/undefined = 无活动 run 或老服务器）。
   *  勾了 → 暂停期间不计入录制时长，操作台计时器随之冻结。 */
  active_record_skip_pause?: boolean | null;
  /** 模型/判定服务拉起状态：starting → ready | failed | unconfirmed（老服务器
   *  无此键 → undefined；流程状态 chip 的「启动中」档）。 */
  run_slot_busy?: boolean;
  scene_change?: System0SceneRuntime | null;
  startup_state?: 'starting' | 'ready' | 'failed' | 'unconfirmed' | string | null;
  startup_error?: string | null;
  startup_ready_at?: number | null;
}

/* ------------------------------------------------------------------ *
 * System 0 执行层（分层模型：System 2 目标/授权 → System 1 本平台任务级意图 →
 * System 0 唯一实时执行器写入者）。执行层是可插拔 profile，注册表由服务端
 * system0.py 提供；planned = 已登记未接入的底层（带躯干人形、无臂底盘…）。
 * ------------------------------------------------------------------ */

export interface ObservationImage {
  stream_id: 'front_rgb' | 'left_wrist_rgb' | 'right_wrist_rgb' | string;
  media_type: string;
  base64: string;
  frame_id: string;
  timestamp_unix_ms: number;
}

/** Live three-camera observation.  The UI uses this as a JPEG fallback when
 * MediaMTX/WHEP is unavailable (for example ManaEnv simulations). */
export interface ObservationPayload {
  state?: 'loading';
  code?: string;
  detail?: string;
  cache?: { source_key?: [string, string, number | null]; stale?: boolean; sequence?: number };
  observation_id: string | null;
  captured_at_unix_ms: number;
  images: ObservationImage[];
  error: string;
}


export interface System0Profile {
  rtc_available?: boolean;
  descriptor_source?: 'adapter' | 'legacy-explicit' | 'legacy-static' | 'unavailable' | 'unconfigured';
  discovery_error?: string | null;
  /** Connection values supplied by the System 0 registry. Empty values mean
   * that a preset is shown in the catalog but has not been configured yet. */
  connection?: System0Connection;
  interfaces?: string[];
  robot_description?: Record<string, unknown>;
  /** Client-composed features; independent of the remote RPC manifest. */
  platform_features?: { recording: boolean; takeover_replay: boolean };
  master_follow_available?: boolean;
  id: string;
  label: string;
  kind: string;
  /** deployed = 已接入可用；planned = 登记占位，自检会明确报「尚未接入」。 */
  status: 'deployed' | 'planned';
  summary: string;
  actuators: string[];
  teleop_available: boolean;
  recording_available: boolean;
  vendor_recording_available: boolean;
  joint_zero_available: boolean;
  hand_eye_available: boolean;
  takeover_replay_available: boolean;
  reset_before_run: boolean;
  reset_available?: boolean;
  /** fixed = 当前后端进程只加载注册场景；none = 真机/无场景概念。 */
  scene_switch_mode: 'fixed' | 'restart' | 'hot' | 'none';
  scene_seed_available?: boolean;
  scenes: System0Scene[];
  max_action_interpolation: number;
  action_chunk_alignment: boolean;
  check_count: number;
}

export interface System0Connection {
  motion_addr: string;
  media_stream_base?: string;
  configured?: boolean;
}

export interface RapSnapshot {
  simulation?: Record<string, Record<string, unknown>>;
  ok: boolean;
  system0: string;
  description: { runtime_id?: string; devices?: Array<{instance_id: string; type: string}>; capabilities?: Array<{ instance_id: string; capability: string;
    definition: { kind: string; access?: string; profile?: string; input?: Record<string, unknown> } }> };
  status: Record<string, unknown>;
  env?: { description: Record<string, unknown>; state: Record<string, unknown>; score: Record<string, unknown> };
}

export interface SimulationPacingPolicy {
  settings: {enabled: boolean; maximum: number | 'unlimited'};
  rtc: boolean;
  report: {requested: number | 'unlimited'; effective: number | 'unlimited'; rtc_limit: number | null;
    state: string; samples: number; latency_p95_ms: number | null; prefix_window_ms?: number | null;
    speed_limit?: number | null};
  hardware?: {state: string; limit: number; quality?: string; reason?: string;
    measured_maximum?: number; fingerprint?: string; task?: string; sdk_revision?: string;
    measured_at_unix_ns?: number; margin?: string};
  last_run?: {effective_scale?: number | 'unlimited'; reanchors?: number; replacement_handoffs?: number; rtc?: boolean};
  negotiation_error?: string | null;
}

export interface RapTarget { instance_id: string; capability: string }

export interface System0Input {
  system0_id: string;
  runtime_id?: string;
  label: string;
  address: string;
  targets: RapTarget[];
  rate_hz: number;
  capabilities: Array<{ instance_id: string; capability: string; definition: {
    kind: 'state' | 'observation'; summary?: string; profile: string;
    semantics?: { max_rate_hz?: number }; output?: Record<string, unknown>;
  } }>;
  error?: string | null;
  streams: Record<string, { status: string; error?: string | null; age_ms?: number;
    stream_id?: string; received_at_unix_ms?: number; frame?: Record<string, unknown> }>;
}

export interface System0InputsPayload { ok: boolean; inputs: System0Input[] }

export interface System0SceneRuntime {
  scene_state: 'loading' | 'ready' | 'failed' | 'unavailable';
  selected_scene?: string;
  current_scene?: string | null;
  operation_id?: string;
  episode_id?: string;
  started_at?: number;
  detail?: string;
  error?: string;
  seed?: number;
  phase?: string;
  elapsed_s?: number;
}

export interface System0Capability {
  id: string; version: number; label: string; rpc_service: string;
  provides: string[]; actions: string[]; events: string[];
  channels: string[]; contract: Record<string, unknown>;
}

export interface System0DeviceSelection {
  system0: string | null;
}

export interface System0DeviceOption {
  id: string;
  label: string;
  address: string;
  available: boolean;
  capabilities: string[];
  /** 该机器对此侧需求的 plan() 同口径匹配报告（后端 system0_requirements.match）。 */
  match?: System0MatchReport;
}

export interface System0DeviceSide extends System0DeviceSelection {
  options: System0DeviceOption[];
  selected_profile: System0DeviceOption | null;
}

/** 一条能力需求：满足与否与原因（测试报告/注册弹窗共用）。 */
export interface System0Requirement {
  key: string;
  label: string;
  satisfied: boolean;
  detail: string;
}

export interface System0MatchReport {
  ok: boolean;
  side: string;
  follow: boolean;
  rate_hz: number | null;
  requirements: System0Requirement[];
  missing: string[];
}

/** 注册弹窗握手探针返回的单条能力声明投影。 */
export interface System0ProbeCapability {
  instance_id: string;
  capability: string;
  kind: string;
  profile: string;
  summary: string;
  max_rate_hz?: number | null;
}

export interface System0DuplicateDevice {
  id: string;
  label: string;
  address: string;
}

export interface System0ProbeResult {
  ok: boolean;
  address?: string;
  runtime_id?: string;
  capabilities?: System0ProbeCapability[];
  master_match?: System0MatchReport;
  slave_match?: System0MatchReport;
  master_follow_match?: System0MatchReport;
  gripper_supported?: boolean;
  error?: string;
}

/** 已注册 RAP 机清单的一行（system0.machines）。 */
/** Media identity can describe a read-only inspector without an execution profile. */
export type System0MediaSource = Partial<Pick<System0StatePayload,
  'execution' | 'slave' | 'selected' | 'motion_addr' | 'camera_streams' | 'updated_at'>>;

export interface System0Machine {
  /** Device-scoped camera URLs, supplied by the single-device detail endpoint. */
  camera_streams?: System0CameraStream[];
  protocol_version?: string;
  id: string;
  label: string;
  address: string;
  runtime_id: string;
  online: boolean;
  error?: string | null;
  master_ok: boolean;
  slave_ok: boolean;
  master_follow_ok: boolean;
  gripper: boolean;
  capabilities_count: number;
  declaration_revision?: string | null;
  debug_url?: string;
  /** 真实 V3 RawDescription/native_view 的 capabilities 数；旧服务端无 raw 来源时为 null。 */
  native_capabilities_count?: number | null;
  /** 旧 projection 的能力数，仅用于与原生全量树区分，不代表完整树。 */
  legacy_capabilities_count?: number | null;
  native_capabilities_source?: 'raw' | 'legacy';
  /** 高层 return_home 可用性；设备详情用它门控原生 Home。 */
  joint_zero_available?: boolean;
  platform_home?: string | null;
  /** 这台机自己的功能画像（主端/从端各自可用什么），独立于当前选择。 */
  features?: System0Feature[];
  /** Adapter Describe 的完整能力清单（action/state/observation 全量）。 */
  rap_capabilities?: RapDoCapability[];
  /** Describe 声明的原生设备树（原样，不投影成桌面结构）。 */
  rap_devices?: Array<Record<string, unknown>>;
  /** 仅 state/observation 的已声明可读目标；不从臂名/关节名推断。 */
  readable_targets?: RapTarget[];
  /** 没有 Desktop 主/从能力、只暴露原生 Describe 的注册机。 */
  native_only?: boolean;
}

/** Describe 声明的一条能力：某个 instance 上的某个 capability。 */
export interface RapDoCapability {
  instance_id: string;
  capability: string;
  definition?: {
    kind?: string;
    profile?: string;
    summary?: string;
    [key: string]: unknown;
  };
  max_rate_hz?: number | null;
}

/** 主从跟随 / 夹爪方向反转两个开关的能力门控（所选主/从机决定）。 */
/** 统一缓存池的瘦快照（GET /cache/snapshot，带 ETag/If-None-Match）。 */
export interface CacheSnapshot {
  ok: boolean;
  revision: number;
  t_wall_ms: number;
  etag: string;
  status: Record<string, unknown> | null;
  machines: System0Machine[];
  inputs: { inputs: unknown[] };
  robot: Record<string, unknown> | null;
  obs: Record<string, unknown> | null;
  video: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface System0TeleopFeatures {
  master_follow: boolean;
  gripper_reverse: boolean;
  /** 主从跟随实际走的路径（2026-11）：native / platform_pose / platform_joint。
   *  老服务端没有该字段时按 null 处理。 */
  master_follow_mode?: string | null;
  /** 所有可用的路径（按优先级），用于调试/提示。 */
  master_follow_modes?: string[];
  /** 需要如实提示的假设（例如关节级镜像按同构透传）。 */
  master_follow_warnings?: string[];
  /** 不可用或缺项清单。 */
  master_follow_missing?: string[];
  /** 主端输入能力矩阵（handles / pose_source / joint_source）。 */
  master_input_modes?: {
    handles: boolean; pose_source: boolean; joint_source: boolean;
    source_roles: string[]; default: string | null;
  } | null;
  master_input_mode?: string | null;
  /** 从端能力驱动的执行适配器（EEF 轨迹 / 绝对位姿 / 关节位置）。 */
  slave_adapter?: { id: string; label: string; capability: string; action: string } | null;
}

export interface System0Feature {
  id: string
  label: string
  side: 'master' | 'slave' | 'both'
  requires: [string, string, string][]
  available: boolean
  reason: string
}

export interface System0StatePayload {
  execution_target?: { task_id: string; machine_id: string; runtime_id?: string | null } | null;
  preview_target?: { machine_id: string; runtime_id?: string | null } | null;
  execution_scope?: 'run' | 'native_selection' | 'legacy_bimanual';
  selection_error?: string | null;
  legacy_selection_error?: string | null;
  /** Actual selected slave; selected_profile remains the legacy settings anchor. */
  execution_profile?: System0Profile | null;
  connected?: string;
  registration_selection_error?: string;
  error?: string;
  master?: System0DeviceSide;
  slave?: System0DeviceSide;
  machine?: { ok: boolean; id?: string; source: string; schema_version?: number;
    motion_contract?: string; capabilities: System0Capability[]; error?: string };
  scene_runtime?: System0SceneRuntime | null;
  ok: boolean;
  selected: string;
  selected_profile: System0Profile;
  options: System0Profile[];
  /** 仿真执行层当前选择；真机执行层为 null。 */
  selected_scene: string | null;
  scene_options: System0Scene[];
  /** 当前选择实际使用的 motion gRPC 地址。 */
  motion_addr?: string;
  /** 当前执行层的可选 WebRTC/WHEP 根地址；空值表示统一使用 /obs。 */
  media_stream_base?: string;
  camera_streams?: System0CameraStream[];
  execution?: string;
  feature_report?: { features: System0Feature[]; execution_side: string };
  /** Device-owned return_home or platform-planned joint Home for the executor. */
  home_mode?: 'rap' | 'platform' | null;
  home_duration_available?: boolean;
  /** System0 切换时服务端同步选中的兼容 VLA。 */
  vla_backend?: string;
  vla_compatible_ids?: string[];
  vla_compatibility?: VlaCompatibility[];
  /** 遥操夹爪方向由 System0 统一所有：false（默认）跟随厂商人工遥操，
   *  使主臂扣压方向与人工方案/接管一致；true 显式反转。 */
  gripper_reverse: boolean;
  /** 已注册 RAP 机清单（新注册流第一个区块的数据源）。 */
  machines?: System0Machine[];
  /** 主从跟随 / 夹爪方向反转是否被所选机器能力支持。 */
  teleop_features?: System0TeleopFeatures;
  teleop_settings?: { input_mode: string; input_role: string };
  updated_at: number | null;
}

export interface VlaCompatibility {
  backend_id: string;
  label: string;
  compatible: boolean;
  status: 'direct' | 'converted' | 'unsupported' | 'unavailable';
  summary: string;
  verification: 'declaration_only';
  reasons: Array<{code: string; message: string; detail?: string}>;
  conversions: Array<{code: string; description: string}>;
  model: { input?: {views?: string[]; pose_reference?: string}; output?: {layout?: string; arms?: number; dimensions?: number; space?: string} };
  machine: { drive_modes: Array<{instance_id: string; capability: string; reference_frame?: string}> };
}

export interface System0Check {
  id: string;
  label: string;
  status: 'pass' | 'warn' | 'fail' | 'skip';
  detail?: string;
  ms?: number;
}

export interface System0SelftestResult {
  ok: boolean;
  overall: 'pass' | 'warn' | 'fail';
  profile: System0Profile;
  checks: System0Check[];
  error?: string;
  started_at: number;
  duration_ms: number;
}

export interface MasterFollowReply {
  ok: boolean;
  enabled: boolean;
  /** 当前执行段已应用；切换通常在下一段动作生效。 */
  applied: boolean;
  /** 已保存，下一段模型动作或下一次任务生效。 */
  pending: boolean;
  detail?: string;
  error?: string;
}

export interface HomeJudgeCalibrateReply {
  ok: boolean;
  /** 标定后的 home 球心（米扁平表 双臂末端 xyz 恒 6 元）；null = 已清除，
   *  回到按关节编码器零位判定。 */
  home_judge_ref_pos: number[] | null;
  /** 左/右臂末端球心（米 xyz，= ref_pos 前/后 3 元）。 */
  left?: number[];
  right?: number[];
  /** 归位球半径（米；仓内默认值的回声）。 */
  pos_tol_m?: number;
  detail?: string;
  error?: string;
}

/** 抓夹零点校准的单侧读数（厂商 auto-zero 闭合验证）：停点位置（rad，0=闭合）
 *  与电机电流（A；个体差异大，只展示不判据）。 */
export interface GripperZeroSide {
  stop_position: number;
  stop_effort: number;
}

/** POST /gripper-zero/calibrate 回包（独立维护操作；厂商 auto-zero 全程
 *  ~20-30s 同步等结果）。ok=false 时 error 为 motion 侧原因（例程被拒/归稳
 *  超时/闭合出带），双侧读数仍可能带回。 */
export interface GripperZeroCalibrateReply {
  ok: boolean;
  error?: string;
  detail?: string;
  request_id?: string;
  elapsed_ms?: number;
  left?: GripperZeroSide;
  right?: GripperZeroSide;
}

export interface ArmState {
  /** [x, y, z, rx, ry, rz] — positional part in meters. */
  end_pose: number[];
  gripper: number;
  gripper_range?: [number, number];
  gripper_unit?: string;
  joints_pos: number[];
  joints_vel: number[];
  wrench_local: number[];
}

export interface RobotState {
  /** Actual execution device that produced this sample. */
  system0?: string;
  timestamp_unix_ms: number;
  backend: string;
  busy: boolean;
  left: ArmState;
  right: ArmState;
  last_stop_reason: string;
  error: string;
}

export interface StatePayload extends Snapshot {
  robot: RobotState | null;
  robot_error?: string;
  robot_loading?: string | null;
}

export interface TaskLogInfo {
  size: number;
  mtime: number;
}

export interface TaskEntry {
  task_id: string;
  active: boolean;
  vla: TaskLogInfo | null;
  watch: TaskLogInfo | null;
  /** Last watcher_stop state, when the watcher reached a terminal verdict. */
  verdict: string | null;
  grounding_id?: string | null;
  /** Metadata from the persisted run.json (present for runs launched by this server). */
  instruction?: string | null;
  /** §4.2 指令清单：逐步原始文本（单指令 run / 旧服务器为 null）。 */
  instructions?: string[] | null;
  task?: string | null;
  run_mode?: RunMode | string | null;
  /** Which watcher head judged this run (recorded in run.json; absent on old runs). */
  watcher_type?: WatcherType | null;
  watcher_scheme?: string | null;
  watcher_state?: string | null;
  watcher_progress?: {
    percent?: number | null;
    state?: string | null;
    stage?: string | null;
    confidence?: number | null;
  } | null;
  /** 该 run 的判定进程（run.json 记录；旧 run 可能仍带已退役的 guard_v4 /
   *  guard_shadow——见 AnyWatcherBackend）。 */
  watcher_backend?: AnyWatcherBackend | null;
  source?: string | null;
  /** Long-horizon group membership (长程任务 二级关联); both null/absent = 零散任务. */
  group_id?: string | null;
  group_name?: string | null;
  /** 数采溯源对（run.json；服务端一直在发，类型补齐）：按哪张卡/谁执行。 */
  card_id?: string | null;
  operator_id?: string | null;
  started_at?: number | null;
  duration_s?: number | null;
  loop_rc?: number | null;
  updated_at: number | null;
  recording: TaskRecording | null;
}

export interface TaskRecording {
  status: string;
  duration_s: number | null;
  /** True only when the run's 录制视频 flag was on: bag + frames + mp4s inside the package. */
  record_video: boolean;
  samples: number;
  videos: string[];
  /** 编码失败（videos 只含 error）但源帧还在盘上：可调 recordingVideoEncode 补编。
   *  老服务端无此键 → 当成不可补编。 */
  video_retryable?: boolean;
  /** 录制包目录总字节（含 zip；任务历史「包大小」列）。老服务端无此键。 */
  package_bytes?: number | null;
  manifest_url: string;
  download_url: string;
}

export interface TasksPayload {
  tasks: TaskEntry[];
  /** 磁盘上的任务历史总数（截断前）。老服务端无此键——显示侧回落 tasks.length。 */
  total?: number;
}

/** /tasks?offset=&limit= 行级分页：组行算 1 行且成员尽收，接续回放 playlist 完整。 */
export interface TaskPageGroupRow {
  kind: 'group';
  group_id: string;
  /** 注册表 canonical 名（run.json 的 group_name 快照不再参与显示）。 */
  name: string;
  closed: boolean;
  created_at: number | null;
  updated_at: number;
  /** 成员按时间正序（故事线）。 */
  tasks: TaskEntry[];
}

export interface TaskPageSoloRow {
  kind: 'task';
  task: TaskEntry;
}

export type TaskPageRow = TaskPageGroupRow | TaskPageSoloRow;

/** 新服务端形状；rows 缺键 = 服务端过旧（忽略查询参数回了旧契约），调用方回落本地拼组。 */
export interface TasksPagePayload {
  rows?: TaskPageRow[];
  /** 顶层行总数（组行算 1）。 */
  total_rows?: number;
  /** 磁盘上的任务历史总数（全部组员拍平）。 */
  total_tasks?: number;
  /** 旧契约回落形状。 */
  tasks?: TaskEntry[];
  total?: number;
  /** 筛选激活时随行（2026-09-16）：执行人下拉的可选值（筛选才暖全库缓存）。 */
  filter_options?: { operators: string[] };
  /** all_ids=1 短路形状：全部命中任务 id（排除 active，服务端封顶 5000）。 */
  ids?: string[];
  matched?: number;
  truncated?: boolean;
}

/** 任务历史筛选（服务端同名词表）。upload: done=已上传 / none=从未上传 /
 *  pending / uploading / failed / held=已取消扣住；watcher/card/operator
 *  空串 = 不筛，'none' = 该字段为空的任务。 */
export interface TaskFilters {
  upload?: '' | 'done' | 'none' | 'pending' | 'uploading' | 'failed' | 'held';
  watcher?: string;
  card_id?: string;
  operator?: string;
  query?: string;
}

export interface DeleteTasksPayload {
  ok: boolean;
  deleted: string[];
  /** Tasks that were deliberately kept (for example the currently running task). */
  skipped: Array<{ task_id: string; reason: string }>;
}

/** /params：全量 /run 参数注册表（param_registry.registry_payload 的镜像）。
 *  表单元数据与卡片分组标签的单一声明源——前端不再自带参数清单副本。 */
export interface ParamSpecPayload {
  key: string;
  kind: string;
  label: string;
  panel: string;
  panel_label: string;
  settings: boolean;
  export: boolean;
  secret: boolean;
  band: unknown[] | null;
  default: unknown;
  note: string;
}

export interface ParamsPayload {
  panels: { id: string; label: string }[];
  params: ParamSpecPayload[];
}

/**
 * Byte-cursor tail over a growing log/outbox file.
 * - `missing: true` — the file doesn't exist yet (task not started / no mail ever).
 * - `truncated: true` — bytes between your previous cursor and the served window were
 *   skipped (stale cursor or >128KB backlog): drop buffered partial state, then apply
 *   `data` and continue from `offset`.
 */
export interface LogTailPayload {
  missing: boolean;
  size: number;
  /** Next poll cursor. */
  offset: number;
  truncated: boolean;
  data: string;
  task_id?: string;
  /** WebUI marks manual launches so the live task card can show their source. */
  source?: 'webui' | string;
  stream?: 'vla' | 'watch';
  path?: string;
  /** Launch stamp of the files being read (null when the server process never launched the
   *  task itself, e.g. logs from an earlier server lifetime). A CHANGE means the log files
   *  were recreated by a newer run of the same task_id — see applyTail's `restarted`. */
  generation?: number | null;
}

/** 一栏邮件账目的来源分账（GET /mails 的 sources）：件数如实，不做静默截断。 */
export interface MailBoxSource {
  /** 发件箱 = outbox spool 路径；收件箱无 path（多源），改用 node_root/self_inboxes。 */
  path?: string;
  node_root?: string;
  self_inboxes?: string[];
  /** 已解析行数（outbox 全账规模）与按内存护栏丢掉的旧行数。 */
  rows?: number;
  rows_dropped?: number;
  /** 作用域内命中的件数 / 实际下发件数 / 因 wire 上限未下发的件数。 */
  matched: number;
  listed: number;
  omitted: number;
}

/**
 * GET /mails —— 直播收发件箱（主窗口三栏里的邮件两栏）。
 *
 * 节点形状与回放 F12 Mails 轨道**同源**（一封邮件一个 ReplayMailNode），
 * 所以卡片组件、等级/类别词表、详情面板直播与回放两侧复用。
 * - out：outbox spool（Mailer 每次 send 必写的主通道底账）；
 * - in：节点持久信箱（外部 POST /mail 落盘）+ run 自留信箱（cc=self 就地落盘）。
 * scope='run' 只收关联键命中 task_id 的件，'all' 收全机。
 */
export interface MailBoxesPayload {
  ok: boolean;
  task_id: string | null;
  scope: 'run' | 'all';
  out: ReplayMailNode[];
  in: ReplayMailNode[];
  sources?: { out?: MailBoxSource; in?: MailBoxSource };
}

/* ── 统一系统事件流（GET /events · POST /events）──────────────────────────────
 * 一次 run 期间所有子系统的事件（人工输入 / 权威运行时 / 接管 / 指令切换 /
 * Action 动作 / 判定 / Monitor 监视 / 邮件收发）按**统一墙钟**归并成一条时间轴。
 * 服务端返回的是**最后 limit 条**（时间升序，limit 缺省 600、上限 4000），
 * truncated=true 表示更早的事件没返回；at=null 表示该源的老日志没有时间戳
 * （按文件内顺序排在有时间戳的事件之后）。 */

/** 事件来源（页面按它打中文徽章）。 */
export type SystemEventSource =
  | 'input' | 'runtime' | 'takeover' | 'plan' | 'action'
  | 'watcher' | 'monitor' | 'mail' | 'system';

/** 事件操作者：这条事件是谁干的。 */
export type SystemEventActor =
  | 'operator' | 'model' | 'monitor' | 'brain' | 'cerebellum' | 'system';

export type SystemEventLevel = 'info' | 'warn' | 'error';

export interface SystemEvent {
  /** 全流内单调序号（同一 run 内稳定）——列表 key / 去重靠它。 */
  seq: number;
  /** 墙钟毫秒（wire 上是 epoch 秒，events() 边界已折算）；null = 该源的老日志行
   *  没有时间戳（服务端按文件内顺序排在最后）。 */
  at: number | null;
  source: SystemEventSource;
  kind: string;
  actor: SystemEventActor;
  level: SystemEventLevel;
  /** 一行人类可读文本（页面正文）。 */
  text: string;
  /** 该源的**原始行**：watcher 源 = watcher.log 行（phase/state/reason/judge/
   *  count/need/step…）；action 源 = vla.log 行（cycle/detail/actions/motion_ms…）。
   *  页面展开可见，不改写、不丢字段。 */
  data: Record<string, unknown>;
}

export interface SystemEventsPayload {
  ok: boolean;
  /** 本次读取的任务（缺省 = 当前活动 run 时服务端回填）。 */
  task_id: string | null;
  /** 本次实际归并的来源清单（缺省 = 全部）。 */
  sources: string[];
  /** 每个来源的事件条数分账（source → n）。 */
  counts: Record<string, number>;
  /** 无法解析的日志行数（>0 时页面如实提示，不静默吞掉）。 */
  bad_lines: number;
  /** true = 更早的事件没有返回（本次只给了最后 limit 条）。 */
  truncated: boolean;
  events: SystemEvent[];
}

/** POST /events 的车身：控制台自己的交互（键盘 / 按钮 / 语音）落进当前 run 的
 *  事件流。kind 必须以 `ui.` / `voice.` / `operator.` 开头（服务端校验）。 */
export interface SystemEventPost {
  kind: string;
  text?: string;
  actor?: SystemEventActor;
  level?: SystemEventLevel;
  data?: Record<string, unknown>;
}

export type LinkPromptProfile = 'evidence_review' | 'goal_check' | 'p12a_choice';

export interface RunRequest {
  /** Reject admission if the resolved executor differs from the operator's confirmation. */
  expected_execution_system0?: string;
  vlm_source?: 'brain' | 'independent';
  monitor_vlm_source?: 'brain' | 'independent';
  /** Language of human-readable Link and Monitor output for this run. */
  output_locale?: Locale;
  link_prompt_profile?: LinkPromptProfile;
  /** Single instruction mode (mutually exclusive with task/detail AND instructions). */
  instruction?: string;
  /** §4.2 指令清单：一次下发整段 L1 子步序列（1~20 条），watcher 确认子步 complete
   *  后小脑本地自动推进下一条（热切换、不停 VLA）。与 instruction/detail 互斥；
   *  多步序列必须启用 watcher（自动 Link 或人工判定）——run_mode=vla 已下线,
   *  现在任何 run 都有判定链。 */
  instructions?: string[];
  /** VLA Task. With no detail this is task-only and may contain the current L1 caption. */
  task?: string;
  /** Optional VLA Instruction/current L1. Omit to use task-only. */
  detail?: string;
  /** 运动执行方案（执行者是模型还是人）。缺省 'model'（VLA 链路照旧）；
   *  'manual' = 人工遥操：小脑不起运动环（run_mode 字段已下线——链路档位由
   *  本键在服务端派生：model=联合、manual=仅 Watcher）。
   *  启动时同步拉起厂商遥操任务，操作员经主臂/摇操器直接驱动机械臂，run 收尾
   *  自动退出遥操。'observe' 仅读取观测，不启动模型、遥操或自动回位。 */
  execution_scheme?: 'model' | 'manual' | 'observe';
  /** 在自动判定头（Link/规则）上显示人工覆盖判定入口。 */
  human_assist?: boolean;
  /** 失败转接管（缺省 false，仅自动 AI watcher）：模型滑窗确认 error 后不再
   *  自动停机——按本 run 接管设定（回放/理由门）转入人工接管，等价操作员此刻
   *  按下「接管」；takeover_replay 开着就先进回放调整相位等回放操作再交权。
   *  complete 照常终局；enforce_stop=false（影子）时无意义。 */
  takeover_on_error?: boolean;
  /** 终止连带操作（缺省 true）：run 在遥操接管（/takeover active）或 manual
   *  遥操会话下结束时，退出遥操后自动 START 厂商关节回零（机械臂归零，期间
   *  /run 锁定）。false = 只退出遥操，机械臂停在当前位；纯模型 run 无副作用。 */
  home_on_stop?: boolean;
  /** 自动关节回零触发的终局类型（可多选）。 */
  home_on_stop_triggers?: Array<'complete' | 'error' | 'terminate'>;
  /** Requested Home trajectory duration in seconds (1–4). */
  home_duration_s?: number;
  /** 模型接管前先进入历史轨迹回放，用手柄左右调整，再按一次正式接管。 */
  takeover_replay?: boolean;
  /** 接管回放游标最高速度倍率，默认 3x，范围 0.2x～8x。 */
  takeover_replay_speed_ratio?: number;
  /** 接管回放调整期并行补录理由面板入口（缺省 true）：仅当 takeover_replay
   *  开启且理由非必填时，回放调整期间允许边调边补录理由；与交权门控无关。
   *  false = 彻底不要并行补录面板。 */
  takeover_parallel_reason?: boolean;
  /** 「覆盖理由必填」矩阵四行（缺省 false/false/false/true——只有纠偏必填）：
   *  takeover = 交权扣门的唯一驱动——true 时按接管即弹理由弹窗（mistake 弹窗同构
   *  「先停再输入」——与「接管等效判定」开关无关，那是另一键），提交非空理由才交权；false 时不弹窗、点接管立即交权；
   *  error/complete = 确认击后弹窗必填说明才形成终局；correction = mistake
   *  确认后悬停等纠偏指令，false = 不弹窗、确认即记空指令纠偏（不绕行，
   *  继续判定原步）。 */
  takeover_reason_required?: boolean;
  error_reason_required?: boolean;
  complete_reason_required?: boolean;
  correction_reason_required?: boolean;
  /** 「接管等效判定」（缺省 false）：true = 人工接管确认时同记一笔等效判定
   * （complete 完成 / mistake 纠错 / error 失败，见下键），watcher 判定事件带
   * triggered_by='takeover' 底稿，回看里可溯源「这笔判定来自接管」；
   * false（缺省）= 接管只是接管，不挂判定记录。 */
  takeover_judge_equivalent?: boolean;
  /** 接管等效判定的目标判定（缺省 'mistake'）；仅当没勾选 Watcher 判定状态
   * （= 全量启用）或目标状态已圈选时可配可用。 */
  takeover_judge_equivalent_state?: 'complete' | 'mistake' | 'error';
  /** Who judges (default 'vlm'). 'human' = operator clicks 完成/失败 on the console;
   *  'rules' = 规则判定（启用规则逐拍核对：归位判完成 / 无运动判失败；不调模型，
   *  无需 vlm_* 配置，至少启用一项规则，判定状态能力上限 = 全三态（2026-10））。
   *  Omitted by API callers = the VLM judge as before. */
  watcher_type?: WatcherType;
  watcher_scheme?: string;
  watcher_params?: Record<string, unknown>;
  /** Which judge process runs the automatic head (default 'kimi'; server env
   *  CEREBELLUM_WATCHER_BACKEND overrides). Guard 后端已移除——本键只剩 'kimi'。 */
  watcher_backend?: WatcherBackend;
  /** Attach the shared K3 mid/long-term memory lanes for judges without built-in
   *  memory (human); a no-op for Link+kimi which carries them in-process.
   *  Legacy alias of mid_lane=true.
   *  【遗留兼容键】Monitor 方案 2026-09 后中期唯一棚是 monitor——新调用方
   *  请勿与 monitor 显式混发（矛盾由服务端 400 教学）。 */
  memory?: boolean;
  /** Mid-term summary lane switch (contract §4.1): Link+kimi built-in ON unless
   *  false; external judges attach the shared K3 memory process when true.
   *  【遗留兼容键】同 memory——Monitor 2026-09 后请发 monitor。 */
  mid_lane?: boolean;
  /** Monitor 监视方案（Monitor 方案 2026-09，与判定方式正交的独立监视通道；
   *  中期记忆唯一棚）：'none' = 关（方案缺省 Link 开、规则/人工关）；
   *  'mid_term' = 独立监视进程做中期观察，产出只走邮件——阶段汇报 = 常态
   *  L3 低等级、监视规则命中 = 重要 L1（重复命中按冷却合并）、抄送自己 =
   *  watcher 判定上下文。与 builtin 内置长期记忆互斥（显式双带 400）。 */
  monitor?: 'none' | 'mid_term';
  /** Monitor 参数信封（仅 monitor='mid_term' 有意义）：mid_term_s 观察节奏
   *  [1,300] 秒（历史名；interval_s 是同义新名）、window_s 观察窗口秒数
   *  [1,300]（> 节奏即相邻观察重叠）、layout grid/panels、details 细节图张数
   *  [0,10]、watch_rules 监视规则原文（一行一条）、thinking 观察思考总开关
   *  （2026-10 自成一体：不回看判定侧）、thinking_long 压缩思考（仅内置档；
   *  缺省继承总开关）、report_level/alert_level 邮件等级 [1,3]、
   *  alert_cooldown_s 规则命中冷却 [0,3600]、vlm_* 监视专属端点（请求级
   *  覆盖，缺省链 = monitor_vlm_*，不回退判定；vlm_api_key 不可入信封——
   *  run.json 整包回显会落盘泄密）。 */
  monitor_params?: {
    mid_term_s?: number;
    interval_s?: number;
    window_s?: number;
    layout?: 'grid' | 'panels';
    details?: number;
    watch_rules?: string;
    thinking?: boolean;
    thinking_long?: boolean;
    report_level?: number;
    alert_level?: number;
    alert_cooldown_s?: number;
    vlm_base_url?: string;
    vlm_model?: string;
    [k: string]: unknown;
  };
  /** @deprecated 进程内长期压缩车道已退役（2026-10）：服务器按遗留映射受理，
   *  单独携带 = 旧默认桥的无操作语义。新调用改发 long_memory_bridge /
   *  long_memory_builtin；新旧键同存会被服务端 400 教学。 */
  long_lane?: boolean;
  /** @deprecated 长期记忆旧三档键（2026-10 重设计退役）：服务端仍按遗留映射
   *  受理（bridge→通讯、builtin→内置、off→全关），新调用改发两路布尔。 */
  long_memory_mode?: 'bridge' | 'builtin' | 'off';
  /** 长期记忆·通讯路（2026-10 重设计，两路独立可多选）：大脑权威副本通讯
   *  （小脑只读不判断，默认开）。与 Monitor 无关。 */
  long_memory_bridge?: boolean;
  /** 长期记忆·内置路：Monitor 每几段叙述压一封 tier=long 汇报进判定上下文
   *  ——需要开启 Monitor（显式 builtin + monitor=none 服务端 400 教学）。
   *  两路都开 = 都进上下文；都关 = judge 只看当前信息。 */
  long_memory_builtin?: boolean;
  /** 监视模型端点（2026-10 与判定解耦）：与 monitor_vlm_model 成对给；
   *  解析链 monitor_params.vlm_* → monitor_vlm_* 到头即止——不回退判定
   *  vlm_* / 部署 env，缺它 monitor=mid_term 即 400。 */
  monitor_vlm_base_url?: string;
  /** 监视模型名；单填其一 400。 */
  monitor_vlm_model?: string;
  /** 监视模型密钥：不落盘不记默认（settings 不收、run.json 不回显），只随
   *  /run 传输——选 VLM 方案时可随任务卡交付；缺省走 env 兜底。 */
  monitor_vlm_api_key?: string;
  cycles?: number;
  /** Capture a synchronized camera replay and task output package. */
  recording?: boolean;
  recording_mode?: RecordingMode;
  brain_session_id?: string;
  /** 录制空窗口四类开关（默认关 = 全录）：勾选哪类，收尾包剪集就把该类
   *  时间段从录制视频里剪掉（样本/状态/标准 bag 的数据面照常全录）。 */
  record_skip_replay_adjust?: boolean;
  record_skip_reason_input?: boolean;
  record_skip_pause?: boolean;
  record_skip_vla_wait?: boolean;
  /** 自动上传（默认关）：收尾自动把标准 bag 上云；关 = 只人工点上传。 */
  auto_upload?: boolean;
  /** 以遥操启动（仅模型方案；manual 本义即遥操）：发车即自动受理接管——
   *  启动瞬间就相当于按了一下「接管」，人工遥操驱动机械臂，模型原地悬停、
   *  观测/判定/录制照常；随时「取消接管」无缝回模型执行。 */
  start_teleop?: boolean;
  /** Interval between watcher mid-term memory summaries, in seconds. */
  mid_term_s?: number;
  /** Number of mid-term summaries retained before a long-term compression. */
  long_term_midterms?: number;
  /** Allowlisted VLA service selected by the test console; motion still uses xr_robot_mcp. */
  vla_backend?: string;
  brain_url?: string;
  brain_id?: string;
  task_id?: string;
  /** 数采溯源对（任务卡片批次 3b，additive）：card_id = 按哪张任务卡片跑
   *  （^tc-[0-9a-f]{16}$），operator_id = 执行人（字母数字开头 + . _ -，≤64）。
   *  空/省略 = 非数采 run（老服务器忽略未知键，逐字节兼容）。 */
  card_id?: string;
  operator_id?: string;
  /** Frozen 3-view point/bbox annotation created through /groundings/capture. */
  grounding_id?: string;
  /** Per-run VLM overrides; empty → the watcher's env chain (see GET /config). */
  vlm_base_url?: string;
  vlm_model?: string;
  vlm_api_key?: string;
  /** VLM thinking MASTER (server default off): the judge lane follows this when
   *  thinking_judge is omitted. */
  thinking?: boolean;
  /** Judge-lane thinking override (2026-10 车道退役：思考轴只剩 judge)。true/false
   *  fix the lane; omit (or send null) and it inherits the master + the watcher's
   *  env chain (see GET /config's *_default values). A watcher task preset with
   *  judge_thinking=true still forces the judge lane on. */
  thinking_judge?: boolean;
  /** Judge 判定间隔（秒，每 N 秒判一次；[0.1, 10]。0.5 = 每 0.5 秒一次，2 = 每 2 秒
   *  一次）。省略 → watcher 自己 env chain（GET /config 的 judge_interval_s_default）。 */
  judge_interval_s?: number;
  /** judge_interval_s 的旧 Hz 形态（= 1/judge_interval_s）：升级前服务器唯一认的
   *  判定节奏字段。WebUI 发 judge_interval_s 时同时附上倒数照顾老服务器；新服务器
   *  在 judge_interval_s 存在时忽略 judge_hz（不会双重解释）。 */
  judge_hz?: number;
  /** 主判定连判防抖（[1, 10]）：连续 N 次同向终局判定（成功/失败）才算真的判定。
   *  Link 支持；人工判定无此概念（忽略）。省略 → 判定头自身默认（Link≈2 次）。
   *  【兼容兜底键】确认次数已分方案建制（human/link 三键）；本键仅在
   *  方案键缺省时作回落值，新界面不再发送。/run 显式送该键仍可控。 */
  confirm_n?: number;
  /** 人工确认次数（[1, 10]）：人工判定头点击 + 人工辅助连击共用——连续 N 次
   *  同向点击才确认（防误触）。省略 → confirm_n 兜底 → 服务端默认 1（单击即确认）。 */
  human_confirm_n?: number;
  /** Link AI 投票滑窗·触发次数（[1, 10]）：滑窗内最近 link_confirm_window 判内
   *  同向终局判定满本次数才算真实判定。省略 → confirm_n 兜底 → 判定头默认 ≈2。 */
  link_confirm_n?: number;
  /** Link AI 投票滑窗·窗口长度（判数，[1, 20]）。窗口自动不小于触发次数。
   *  省略 → 判定头自带默认 5。 */
  link_confirm_window?: number;
  /** 归位判断（规则槽位）：Link 勾选 = 规则兜底（触发轮把该轮判定替换为
   *  complete）；规则方案（watcher_type=rules）必须开启（= 判定来源）；
   *  人工方案显式带 true → 400（人工不需要规则兜底）。 */
  home_judge?: boolean;
  /** 归位停留判定时长（秒，默认 1）：连续停留在归位带/球内本时长即判
   *  complete——归位判断自己的判断逻辑（2026-09 v2），不跟随宿主方案；
   *  慢节奏判定按 ≥2 判持续带内折算。 */
  home_judge_settle_s?: number;
  /** 每关节零位容差（度，默认 5；关节零位模式——未标定球心时）。 */
  home_judge_tolerance_deg?: number;
  /** 归位球半径（米，默认 0.02；位姿球模式——已标定球心时）。 */
  home_judge_pos_tol_m?: number;
  /** home 球心（米扁平表 双臂末端 xyz 恒 6 元；省略落 settings 仓标定值）。 */
  home_judge_ref_pos?: number[] | null;
  /** 无运动判失败（规则判定方案的失败判定规则，2026-10）：双臂持续无运动
   * （任一关节累计位移超 1° 记一次运动）达到判定时长的判定轮投 error 票——
   * 与归位触发同一滑窗确认通道。仅规则方案（Link 失败由模型判、人工头人判
   * 终局；非规则方案显式带 true → 400）；依赖「失败」（error）判定状态圈选
   * （未圈 error 显式 true → 400；保存的默认两处都静默丢弃）。 */
  motion_judge?: boolean;
  /** 无运动判定时长（秒，默认 10，带 [1, 300]）：持续无运动本时长即判
   *  error；按判定节奏折算看数（规则头 0.2s/拍）且 ≥2 判。 */
  motion_judge_timeout_s?: number;
  /** Whether a CONFIRMED watcher verdict (confirm_n identical terminal judgments in a row)
   *  really stops the VLA loop for real — the WebUI checkbox always sends the choice.
   *  false = judge-only run: the watcher still judges / logs / mails its verdict, but never
   *  touches the stop sentinel; the VLA ends only when the cycle budget is exhausted (or on
   *  /terminate). Omitted → the watcher's VLM_WATCHER_ENFORCE_STOP chain (see GET /config's
   *  enforce_stop_default, default on). */
  enforce_stop?: boolean;
  /** 判定首帧来源（Link 专属）：'instruction' = 每个子步开始时重锁的参考帧（默认）；
   *  'task' = 整条 run 的第一帧，全程不变；'off' = 不带参考帧。每次判定据此额外携带
   *  一张 initial front 帧做「参考 vs 当前」对比。省略 → watcher 的
   *  VLM_WATCHER_JUDGE_INITIAL_FRAME 链（见 GET /config 的 judge_initial_frame_default）。
   *  旧布尔值仍被服务端接受（true → instruction，false → off）。 */
  judge_initial_frame?: InitialFrameMode;
  /** 接管期间 AI 判定已整链移除：接管就是接管——watcher 接管系相位恒抑制
   *  模型判定（不派发新判定、在飞票只留痕不表决），接管期只认人工判断。
   *  /run 显式送 judge_during_takeover 键 → 400。 */
  /** §4.2 纠错开关（Link 专属）：确认 mistake（做错但可纠偏）后用 K3 生成一条短
   *  纠偏指令注入执行，判定回轨或纠偏 cycle 保底预算用尽后恢复原步——答错就地
   *  自己改，不打扰大脑。需要停机权开启；影子模式（enforce_stop=false）下只记录
   *  不注入。省略 → watcher 的 VLM_WATCHER_CORRECTION 链（默认 OFF）。 */
  correction?: boolean;
  /** mistake 的独立防抖阈值（[1,5]，默认 2）：滑窗内几次同向 mistake 判定才触
   *  发纠偏——比终局 confirm_n 响应更快。仅 Link 支持。 */
  mistake_confirm_n?: number;
  /** 纠偏指令的评估保底预算（[1,30] VLA cycles，默认 5）：注入后最多让 VLA 纠偏
   *  这些 cycle 后恢复原步；判定回轨更早则提前恢复。 */
  correction_cycles?: number;
  /** 同一子步最大纠偏集数（[1,10]，默认 3）：用尽后再次确认 mistake 升级为
   *  error 并邮件大脑——反复纠不回来的小错误不能让机械臂死循环。 */
  max_corrections_per_step?: number;
  /** judge_frames（判定帧落盘开关）已整链移除：判定 prompt 逐判落盘 + judge 行
   *  snap_ts/snap_md5 帧绑定恒开，回看/回放对齐即可溯源；原图取证仅保留服务端
   *  CEREBELLUM_JUDGE_FRAME_DUMP env 后门。/run 显式送该键 → 400。 */
  /** SAM3 box grounding（可选项）：非空 prompt 即开——每次调用 VLA 前先对主相机
   *  （camera_front）做指定物体的检测框定位。纯观测：检出与否都不影响 VLA 调用，
   *  not_found 仅写入 cycle_grounding 日志。省略/空串 = 关（零开销）。 */
  grounding_prompt?: string;
  /** SAM3 置信度阈值（[0.05, 0.95]，默认 0.5；0.3 宽松、0.7 严格）。仅随
   *  grounding_prompt 生效。 */
  grounding_threshold?: number;
  /** 允许根据模型握手、RAP 能力及实测延迟自动启用 RTC。省略时使用 settings 默认。 */
  rtc?: boolean;
  /** Long-horizon grouping: group_id alone = continue that group (the registry owns the
   *  canonical name); group_name alone = CREATE a new group (server mints grp-<hex> and
   *  echoes it in the reply); both = continue while recovering a wiped registry.
   *  Neither = 零散任务. Reusing an explicitly closed group_id 409s. */
  group_id?: string;
  group_name?: string;
  source?: string;
}

/** 202: the vendor motion loop is ready. `started` true once cycle_validated landed,
 *  null = ambiguous.
 *  A third outcome throws instead of resolving: 503 robot-state preflight failure (the
 *  arm state stream is stale — launch refused, nothing spawned). HttpError's message
 *  carries the server's reason + hint. */
export interface RunAccepted {
  ok: true;
  accepted: true;
  started: boolean | null;
  task_id: string;
  watcher_backend?: WatcherBackend | null;
  run_mode?: RunMode;
  watcher_scheme?: string | null;
  /** Echoed group membership — the UI adopts group_id so the next submission continues
   *  the same long-horizon task without re-picking from the dropdown. */
  group_id?: string | null;
  group_name?: string | null;
  note?: string;
}

/** 200 but the VLA loop failed to start (e.g. exited before the first action chunk). */
export interface RunStartFailed {
  ok: false;
  accepted: true;
  started: false;
  task_id: string;
  run_mode?: RunMode;
  error: string;
}

/** GET /groups entry — the long-horizon registry record. closed_at set = operator ended
 *  it: hidden from the RunForm continue-dropdown, still visible/expandable in history. */
export interface TaskGroup {
  group_id: string;
  name: string;
  created_at: number | null;
  updated_at: number | null;
  closed_at: number | null;
  member_count: number;
  members: string[];
}

export interface GroupsPayload {
  groups: TaskGroup[];
}

/** 409 while another run holds the single-motion lock — or (group_closed) when the
 *  caller tried to continue a long-horizon group the operator already ended. */
export interface RunBusy extends Snapshot {
  error: string;
  code?: string;
  group_closed?: boolean;
}

export type RunReply = RunAccepted | RunStartFailed;

/** 软停（SafeStop）加固的结果。平台默认把它放后台（服务端等它实测最坏 7.6–9.5s），
 *  所以 /stop、/terminate 立即返回时是 { ok: null, pending: true }：哨兵已落地、
 *  加固仍在途中，落地后由 run.stop.safe_stop 事件补真实结果。只有 /shutdown
 *  同步等它。 */
export interface StopPayload {
  ok: boolean | null;
  pending?: boolean;
  request_id?: string;
  elapsed_ms?: number;
  error?: string;
}

/** /verdict reply (人工判定): ok + the recorded click, or ok:false with why (idle,
 *  not a human-watcher run). clicks = 本次运行累计点击数（每次点击 +1）；确认需连续
 *  confirm_n 次同向点击（默认 1 = 点击即确认，换向清零重计）。 */
export interface VerdictReply {
  ok: boolean;
  verdict?: 'complete' | 'error';
  already?: boolean;
  clicks?: number;
  /** 当前同向连击数 / 确认所需次数 / 是否已确认（连击防抖，确认前可继续点击） */
  streak?: number;
  need?: number;
  confirmed?: boolean;
  task_id?: string;
  /** error 记账触发了临时悬停（机械臂已取消在飞 chunk、原地保持）。 */
  held?: boolean;
  /** 快速切步（中间步 complete 同步推进）：确认完成的是第几步 / 推进到第
   *  几步 / 新子步指令文本。前端拿它乐观翻页，快照轮询只作追认。 */
  advanced_step?: number | null;
  advanced_to?: number | null;
  instruction?: string | null;
  /** 快速连击防复计：本击对应的页面子步与服务端已不一致，幂等丢弃。 */
  stale_step?: boolean;
  /** 纠偏目标陈旧（点击到处理的窗口内纠偏已被先行收口）：本击幂等丢弃，
   *  操作员对恢复的原始步骤重新判定。 */
  stale_correction?: boolean;
  active_step?: number | null;
  note?: string;
  /** error 判定是否仍在等待人工输入原因。 */
  pending_reason?: boolean;
  streak_expires_at_unix_ms?: number;
  /** 纠偏目标已确认 complete；父步骤仍保持 active。 */
  correction_resolved?: boolean;
  error?: string;
}

/** /hold reply (人工判 error 的临时悬停): held = 悬停哨兵现状；409（idle/非人工/
 *  影子模式）随 ok:false 返回，不 throw。 */
export interface HoldReply {
  ok: boolean;
  action?: 'hold' | 'resume';
  held?: boolean;
  error?: string;
}

/** /shutdown reply: SafeStop result + shutdown confirmation. */
export interface ShutdownReply {
  ok: boolean;
  shutting_down?: boolean;
  safe_stop?: StopPayload;
  error?: string;
}

/** /joint_zero reply: vendor homing task state after the operation. */
export interface JointZeroReply {
  ok: boolean;
  active?: boolean;
  operation_id?: string;
  result?: { ok?: boolean; error?: string; mode?: string } | null;
  operation?: 'start' | 'stop' | 'query';
  zeroing?: boolean;
  task_type?: number;
  task_status?: number;
  error?: string;
}

/** Shared reply shape for /pause /resume /terminate — also what a 409 (no active task)
 *  returns, so these endpoints never throw for the idle case. */
export interface RunControlReply {
  ok: boolean;
  paused?: boolean;
  terminating?: boolean;
  task_id?: string;
  /** /terminate 回执里的软停加固状态：默认 pending（哨兵即时落地，加固后台做）。 */
  safe_stop?: StopPayload;
  /** /takeover 回执：modal 模式下原因为先——true = 本次接管仍在等理由提交。 */
  awaiting_reason?: boolean;
  /** /takeover 切换回执：'requested'（接管受理）/ 'cancelled'（交接中取消）/
   *  'resumed_model'（已接管后取消，模型无缝恢复驱动）。 */
  takeover?: 'requested' | 'cancelled' | 'resumed_model' | string;
  /** 409: no active task. */
  error?: string;
}

/** POST /takeover/replay-axis: latest browser keyboard axis for ReplayControl. */
export interface ReplayAxisReply {
  ok: boolean;
  task_id?: string;
  takeover?: string;
  axis?: number;
  error?: string;
}

/** GET /config: the VLM picture-judge defaults a /run would resolve to (per-run fields win).
 *  The api key is reported as a boolean — the value never leaves the cerebellum host.
 *  The judge-lane thinking default is RESOLVED (lane env flag ?? master), so the run
 *  form can prefill its checkbox directly; absent on older servers. 2026-10 车道退役：
 *  只剩 judge lane（mid/long 的 *_default 已随死车道删除）。 */
export interface ConfigPayload {
  vlm_base_url: string;
  vlm_model: string;
  vlm_api_key_set: boolean;
  monitor_vlm_api_key_set?: boolean;
  thinking_default: boolean;
  thinking_judge_default?: boolean;
  /** Resolved judge 判定间隔（秒） a /run without judge_interval_s inherits。升级前
   *  服务器没有这个键——UI 用 judge_hz_default 的倒数（judgeIntervalDefaultS）兜底
   *  显示出同一默认。 */
  judge_interval_s_default?: number;
  /** 同一默认的旧 Hz 形态：升级前服务器只给这个键（新服务器 = 1/judge_interval_s_default）。
   *  仅供 judge_interval_s_default 缺席时的显示兜底，UI 不再单独发送它。 */
  judge_hz_default?: number;
  /** Resolved judge-stop enforcement ('watcher 控制 VLA 真实退出') a /run without
   *  enforce_stop inherits (VLM_WATCHER_ENFORCE_STOP, default true; absent on older
   *  servers). */
  enforce_stop_default?: boolean;
  /** §4.2 纠错默认（Link）：watcher 的 --correction 链（VLM_WATCHER_CORRECTION，
   *  默认 false；老服务器缺省）。 */
  correction_default?: boolean;
  /** FunASRNano 实例根部署默认；卡片/浏览器请求头可覆盖。 */
  asr_url?: string;
  /** 并行 HTTPS 监听端口（浏览器麦克风权限要求安全上下文）：>0 时 IP 直连控制台
   *  应改用 https://<host>:<该端口> 才能录音；0/缺省 = 未启用（仅 localhost 可录音）。 */
  https_port?: number;
  mistake_confirm_n_default?: number;
  correction_cycles_default?: number;
  max_corrections_per_step_default?: number;
  /** Resolved 判定首帧来源默认（off | instruction | task），a /run without
   *  judge_initial_frame inherits it (VLM_WATCHER_JUDGE_INITIAL_FRAME; older
   *  servers report a boolean instead — normalize before use). */
  judge_initial_frame_default?: InitialFrameMode | boolean;
  /** 接管期间 AI 判定已整链移除（无 judge_during_takeover_default 链）：
   *  watcher 接管系相位恒抑制模型判定，接管期只认人工判断。 */
  /** 分方案确认次数的判定头自带默认链（显式请求/保存键缺省时生效；前端只用作
   *  占位 hint，不代入表单值——'' 即走这条链）。 */
  human_confirm_n_default?: number;
  link_confirm_n_default?: number;
  link_confirm_window_default?: number;
  /** SAM3 grounding 默认（来自 saved_settings）：空 prompt = 关。老服务器无此字段。 */
  grounding_prompt_default?: string;
  grounding_threshold_default?: number;
  /** RTC 重叠推理默认（saved_settings；注册表后端未声明 rtc:true 时被忽略。
   *  老服务器无此字段。 */
  rtc_default?: boolean;
  /** VLA 单拍推理硬超时（秒）的服务端解析链默认：保存的平台默认 >
   *  CEREBELLUM_VLA_TIMEOUT_S（compose 注入 3）→ 内建 120，与 motion_loop 的
   *  --vla-timeout-s argparse 同链。老服务器无此字段（回落本地缺省）。 */
  vla_timeout_s_default?: number;
  /** Watcher memory cadence defaults. Long-term cadence is counted in mid-term summaries. */
  mid_term_s_default?: number;
  long_term_midterms_default?: number;
  watcher_backend_default?: WatcherBackend;
  watcher_backend_options?: WatcherBackend[];
  motion_backend?: 'xr_robot_mcp' | string;
  motion_control_hz?: number;
  motion_command_hz?: number;
  motion_action_steps?: number;
  system0?: string;
  vla_default?: string;
  vla_compatible_ids?: string[];
  vla_compatibility?: VlaCompatibility[];
  recording_default?: boolean;
  vla_options?: VlaBackendOption[];
  saved_settings?: Partial<RunSettings>;
}

/**
 * VLA profile —— 「这个推理服务需要什么数据」的声明式描述（registry v2）。
 * 平台不再需要为每个后端写死协议：URL + 这份勾选清单即可通讯；保存进
 * vla_backends.json 后按 id 复用。缺省（preset=wallx-dual-arm）与历史 Wall-X
 * 硬编码行为完全一致。
 */
export interface VlaProfileSpec {
  pose_reference?: 'native' | 'init_ee_pose';
  gripper_convention?: 'native' | 'normalized_01' | null;
  gripper_calibration?: {
    encoding: 'linear_opening';
    direction: 'positive_opens';
    arms: Array<{ closed: number; open: number }>;
  } | null;
  /** Forward-compatible connector-specific profile sections are preserved in
   * registry responses and task cards even when this WebUI does not render them. */
  [key: string]: unknown;
  /** 机器人状态：当前仅 dual_arm_dict（双臂字典，键名可改）。 */
  state?: {
    [key: string]: unknown;
    format?: 'dual_arm_dict';
    /** 左/右臂状态向量的键名（发给模型的字段名）。 */
    left_key?: string;
    right_key?: string;
    /** euler_xyz = xyz + rpy + 夹爪（每臂 7 维，Wall-X 默认）；
     *  quat_xyzw = xyz + 四元数 + 夹爪（每臂 8 维）。 */
    pose?: 'euler_xyz' | 'quat_xyzw';
  };
  /** 相机清单：勾哪几路就发哪几路；key = 发给模型的键名，source = 平台相机。 */
  views?: Array<{ key: string; source: string; [key: string]: unknown }>;
  /** 任务首帧：开跑前冻结一帧作为固定输入（键名/源相机可配）。 */
  task_first_frame?: {
    [key: string]: unknown;
    enabled?: boolean;
    key?: string;
    source?: string;
  };
  /** 指令字段命名；prompt_variant=false 时不发该字段。 */
  instruction?: {
    [key: string]: unknown;
    key?: string;
    task_key?: string;
    prompt_variant?: boolean;
  };
  /** 响应动作 chunk 的布局（当前仅 dual_7：左右臂各 [T,7]）。 */
  response?: {
    [key: string]: unknown;
    /** 'pred'（默认，缺失时退回顶层）| ''（顶层）| 自定义容器键。 */
    container?: string;
    left_key?: string;
    right_key?: string;
    layout?: 'dual_7';
  };
}

/** vla_backends.json 里的一条后端条目（/config 的 vla_options 元素）。 */
export interface VlaBackendOption {
  rap?: { service: string; adapted: boolean; instance_id: string; write_capability: string; read_capability: string };
  /** Registry entries are extensible. Keep custom transport/auth/tuning fields
   * when snapshotting a backend into a portable task card. */
  [key: string]: unknown;
  id: string;
  label: string;
  uri: string;
  /** Operator note: capability/version distinction for this endpoint. */
  notes?: string;
  description?: string;
  capabilities?: string[] | Record<string, unknown>;
  version?: string;
  /** 环境变量名（设置后覆盖 uri，仅服务端部署用）。 */
  env_override?: string;
  transport?: string;
  /** 注册表条目声明是否支持 RTC（real-time chunking）；缺省/老服务器 = 不支持。 */
  rtc?: boolean;
  image_passing_mode?: string;
  action_horizon?: number;
  skip_first_step?: boolean;
  /** 空/缺省 = 通用；非空时仅允许这些 System0 profile。 */
  system0_ids?: string[];
  /** 内置预设名（当前只有 wallx-dual-arm）；与 profile 并存时 profile 为覆写。 */
  preset?: string;
  /** 数据协议覆写（未带 preset 时即完整自定义 profile）。 */
  profile?: VlaProfileSpec;
}

/** POST /vla/backends 的请求体：upsert；同 id 为合并更新（省略字段保留旧值）。 */
export interface VlaBackendUpsert {
  create_only?: boolean;
  model_family?: string;
  embodiment?: string;
  id?: string;
  label: string;
  uri: string;
  notes?: string;
  description?: string;
  capabilities?: string[] | Record<string, unknown>;
  version?: string;
  transport?: string;
  image_passing_mode?: string;
  action_horizon?: number;
  skip_first_step?: boolean;
  /** 注册表条目的 RTC 能力声明（服务端 sanitize 认这个键）；「另存为新配置」
   *  整份拷贝时原样携带，避免拷贝丢能力导致 RTC 勾选失效。 */
  rtc?: boolean;
  /** 环境变量名（设置后运行时覆盖 uri，仅服务端部署用）；拷贝时原样携带。 */
  env_override?: string;
  preset?: string;
  profile?: VlaProfileSpec;
  /** 鉴权密钥（统一模型服务用 Bearer）。**只随请求上行**：服务端落机密侧文件
   *  （0600）并只回 api_key_set / api_key_tail，绝不写进注册表。空串 = 清除。 */
  api_key?: string;
  /** 读面字段：该后端是否已存密钥 + 尾号（服务端填，客户端只读）。 */
  api_key_set?: boolean;
  api_key_tail?: string | null;
}

export interface VlaBackendSavePayload {
  ok: boolean;
  error?: string;
  backend?: VlaBackendOption;
  deleted?: string;
  default?: string;
  vla_options?: VlaBackendOption[];
  vla_default?: string;
}

/** POST /vla/test 连通性探测结果：TCP + harrix-msgpack 握手元数据
 *  + 推理探针（inference：把客户端往返拆成 服务端推理 + 网络开销）。 */
export interface RtcSelfCheck {
  status: 'serial' | 'eligible' | 'runtime_check_required';
  reason: string;
  eligible: boolean | null;
  model_supported: boolean;
  system0_supported: boolean;
  measured_total_ms: number;
  sample_count: number;
  budget_ms?: number;
  margin_ms?: number;
  effective_limit_ms?: number;
}

export interface VlaProbeResult {
  ok: boolean;
  uri: string;
  transport: string;
  tcp?: { ok: boolean; latency_ms?: number; error?: string };
  handshake?: {
    ok: boolean;
    latency_ms?: number;
    metadata?: Record<string, unknown>;
    error?: string;
  };
  /** 推理探针（第三层）：ok=false 不影响连通结论；服务端不上报分段时
   *  server_infer_ms/network_ms 为 null（不发明数据）。ok=false 且带
   *  server_missing_key = 服务端因缺键拒绝（键名在引号里抛 KeyError），
   *  UI 据此给出「把哪个键改成什么」的自动修正。 */
  inference?: {
    ok: boolean;
    roundtrip_ms?: number;
    server_infer_ms?: number | null;
    queue_ms?: number | null;
    network_ms?: number | null;
    upstream_unattributed_ms?: number | null;
    payload_kb?: number;
    action_count?: number | null;
    server_timing?: Record<string, unknown>;
    skipped?: boolean;
    note?: string;
    error?: string;
    /** 服务端缺键错误里的键名（2026-09-18）：harrix 的报错形态是
     *  error="'instruction'"——键名原样带出供 UI 自动修正。 */
    server_missing_key?: string;
  };
  model?: string | null;
  action_horizon?: number | null;
  action_dim?: number | null;
  /** 服务端握手声明的图像传输编码（base64_jpeg / jpeg_bytes / base64_png /
   *  png_bytes）；老服务不声明时缺省，平台按 base64 JPEG 兼容。 */
  view_encoding?: string;
  /** RTC 能力（2026-09-18）：只有握手元数据显式声明（rtc:true 或
   *  capabilities 含 rtc）才为 true；Wall-X 实机不声明（use_rtc 被静默
   *  忽略，探测不出来）——此时保持注册表条目的人工声明。 */
  rtc_supported?: boolean;
  rtc_check?: RtcSelfCheck;
  source_embodiment?: string;
  embodiment_mapping?: { device: string; wire: string };
  note?: string;
  error?: string;
}

/** Persistent defaults for the WEB console only — the server merges them into WebUI
 *  submissions but never into brain-issued /run calls. */
export type RecordingMode = 'collection' | 'log';

export interface RunSettings {
  vlm_source?: 'brain' | 'independent';
  monitor_vlm_source?: 'brain' | 'independent';
  /** Platform output default for calls without an explicit run locale. */
  output_locale?: Locale;
  link_prompt_profile?: LinkPromptProfile;
  agent_tools?: AgentToolSelection;
  /** 判定状态圈选持久默认（complete/mistake/error 非空子集）：与当前判定方案能力
   *  冲突时 /run 合并层静默丢弃（与 correction 同款哲学）；老服务器 SETTINGS_KEYS
   *  无此键，静默忽略（软降级为能力全量）。 */
  watcher_states?: string[];
  cycles?: number;
  /** VLA 单拍推理硬超时（秒，[1, 600]）持久默认：自建慢推理主机（每拍超过 compose
   *  默认 3s）需调大，否则单拍被平台判超时。超时调大时运动环的首回包探测窗同步
   *  放宽到同值；老服务器 SETTINGS_KEYS 无此键，静默忽略（回落 env 链照旧）。 */
  vla_timeout_s?: number;
  /** 运动执行方案持久默认：'manual' = 人工遥操——此后未显式指定的 /run（大脑/接口
   *  也不例外）整体按遥操执行：小脑不起运动环，厂商遥操任务随 run 启停（run_mode
   *  字段已下线——档位由本键在服务端派生，不需也不可另发 run_mode 相伴声明）。
   *  老服务器 SETTINGS_KEYS 无此键，静默忽略（软降级为 model）。 */
  execution_scheme?: 'model' | 'manual';
  /** 终止连带操作持久默认（true = 遥操会话随 run 结束自动关节回零）；老服务器
   *  SETTINGS_KEYS 无此键，静默忽略（软降级为该服务器默认 ON）。 */
  home_on_stop?: boolean;
  home_on_stop_triggers?: Array<'complete' | 'error' | 'terminate'>;
  /** Requested Home trajectory duration in seconds (1–4). */
  home_duration_s?: number;
  /** 接管前轨迹回放调整开关（仅模型运动 run 有效）。 */
  takeover_replay?: boolean;
  /** 接管回放游标最高速度倍率，默认 3x，范围 0.2x～8x。 */
  takeover_replay_speed_ratio?: number;
  /** 以遥操启动持久默认（仅模型档生效；manual 本义即遥操启动）：发车即自动
   *  受理接管——一启动就是人工遥操，随时「取消接管」回模型执行。老服务器
   *  SETTINGS_KEYS 无此键，静默忽略（软降级为照常模型启动）。 */
  start_teleop?: boolean;
  /** 接管理由输入方式持久默认（true = 立即交权并行补录；false = 悬停弹窗先输理由）。 */
  takeover_parallel_reason?: boolean;
  /** 接管理由是否必填持久默认（仅悬停弹窗先行模式生效；缺省 false = 可留空提交）。 */
  takeover_reason_required?: boolean;
  /** 「接管等效判定」持久默认（缺省 false）：true = 接管确认时同记一笔等效
   *  判定（watcher 事件带 triggered_by='takeover' 底稿）。 */
  takeover_judge_equivalent?: boolean;
  /** 接管等效判定的目标判定持久默认（缺省 'mistake'）。 */
  takeover_judge_equivalent_state?: 'complete' | 'mistake' | 'error';
  /** 「覆盖理由必填」矩阵持久默认（缺省 false/false/false/true——只有纠偏必填）：
   *  error/complete = 确认击后是否弹窗等说明；correction = mistake 确认后是否
   *  悬停等纠偏指令（false = 确认即记空指令纠偏）。与 /run 载荷同名键同语义，
   *  服务端显式值覆盖快照合并。 */
  error_reason_required?: boolean;
  complete_reason_required?: boolean;
  correction_reason_required?: boolean;
  /** 「人工判定」展示偏好（纠偏黄 / 完成绿 / 失败红三弹窗，只影响人工
   *  Watcher 操作）：静默吐司浮窗（true 缺省，不占整页）还是整页暗化弹窗
   *  （false）的持久默认。WebUI 偏好键——服务端只托管不消费。 */
  judge_dialog_toast?: boolean;
  /** 人工判定弹窗/浮窗打开自动开始语音识别（true 缺省；仅 ASR 开启时生效）
   *  持久默认。 */
  judge_voice_auto_begin?: boolean;
  /** 人工判定语音识别完成后自动发送（false 缺省 = 识别填入后人工确认）持久
   *  默认。非空识别文本才发；空识别绝不自动终局。 */
  judge_voice_auto_send?: boolean;
  /** 接管理由弹窗/浮窗展示偏好（青，接管专属——与 judge_dialog_toast 解耦）：
   *  整页暗化弹窗（false 缺省 = 弹窗模式，与判定弹窗整页壳同款）还是右上角
   *  静默浮窗（true）的持久默认。WebUI 偏好键——服务端只托管不消费。 */
  takeover_dialog_toast?: boolean;
  /** 接管理由弹窗/浮窗打开自动开始语音识别（true 缺省；仅 ASR 开启时生效）
   *  持久默认。 */
  takeover_voice_auto_begin?: boolean;
  /** 接管理由识别完成后自动补录（false 缺省 = 识别填入后人工点「补录」）
   *  持久默认。非空识别文本才发；空识别不自动发。 */
  takeover_voice_auto_send?: boolean;
  /** Legacy names retained for mixed-version settings/card handoff. */
  takeover_reason_toast?: boolean;
  takeover_reason_auto_send?: boolean;
  /** ASR 语音识别平台默认地址（系统设置「保存为默认」写入；服务端保存时按
   *  normalizeAsrUrl 同一规则归一化清洗，空串 = 清除默认）：POST /asr* 转发
   *  回落链「X-Cerebellum-ASR-URL 头 > 此默认 > CEREBELLUM_ASR_URL env」的
   *  中间档。老服务器 SETTINGS_KEYS 无此键，静默忽略（回落 env 链照旧）。 */
  asr_url?: string;
  /** 人工辅助判定平台默认（settings 键）：保存后对「大脑派发 / 执行台不带键卡片」
   *  这类不显式发 human_assist 的发车入口三态合并铺底；老服务器 SETTINGS_KEYS
   *  无此键，静默忽略（此类入口的 run 回落 false——本键修复前的旧行为）。 */
  human_assist?: boolean;
  /** 归位判断平台默认（与 human_assist 同款铺底）：双臂「离位再收回」并连续
   *  带内停留达到停留判定时长（home_judge_settle_s）触发时把该轮判定替换为
   *  complete（数采/调试快线）。归位判断有自己的判断逻辑（2026-09 v2），
   *  不再跟随别的判定方案的参数；旋钮 = 停留判定时长 / 容差 / 球半径。 */
  home_judge?: boolean;
  /** 归位停留判定时长（秒，默认 1）：归位判断自己的判断逻辑（2026-09 v2）。 */
  home_judge_settle_s?: number;
  /** 每关节零位容差（度，默认 5；关节零位模式）。 */
  home_judge_tolerance_deg?: number;
  /** 标定的 home 球心（米扁平表 双臂末端 xyz 恒 6 元）：存在即 v7 位姿球
   *  模式——判定按 两臂末端落「球心 ± 半径」（只看位置不看朝向/夹爪）；
   *  null/缺省 = 按关节编码器零位判定（老行为）。由 POST
   *  /home-judge/calibrate 写入；老服务器 SETTINGS_KEYS 无此键，静默忽略。 */
  home_judge_ref_pos?: number[] | null;
  /** 归位球半径（米，默认 0.02；仅位姿球模式生效）。 */
  home_judge_pos_tol_m?: number;
  /** 关节归零自动标定平台默认（2026-09）：开 = 每次自研关节归零（顶栏手动
   *  /joint_zero、任务结束自动归零）到位后立刻把当前双臂末端位置重标为
   *  home 球心（后台线程完成，不阻塞主链路）；关（缺省）= 球心只随手动
   *  「标定球心」（以当前位姿）变化。平台行为开关，不是 run 发车快照参数。 */
  home_judge_auto_calibrate?: boolean;
  /** 无运动判失败平台默认（与 home_judge 同款铺底）：规则判定方案的失败判定
   *  规则——双臂持续无运动达到判定时长即投 error 票；需「失败」判定状态圈选，
   *  仅规则判定方案（非规则方案的真值在 /run 合并层静默丢弃）。 */
  motion_judge?: boolean;
  /** 无运动判定时长（秒，默认 10）：持续无运动本时长即判 error。 */
  motion_judge_timeout_s?: number;
  /** 失败转接管平台默认（与 human_assist 同款铺底）：自动判定头确认 error
   *  不自动结束，转而按接管设定发起人工接管。 */
  takeover_on_error?: boolean;
  /** ASR 语音纠偏开关平台默认（WebUI 偏好键）：浏览器加载时只补齐本机 localStorage
   *  空缺——本机已填的 per-browser 值（含用户显式关掉）永远优先。 */
  asr_enabled?: boolean;
  /** 「识别为文字」子开关平台默认（同上：WebUI 偏好键只填本机空缺；缺省
   *  true——出字）。关 = 录音只留存入任务档案，不调 ASR、不出字。 */
  asr_recognize?: boolean;
  /** ASR 流式识别开关平台默认（同上：WebUI 偏好键，只填本机空缺）。 */
  asr_streaming?: boolean;
  asr_delivery_mode?: 'realtime' | 'offline';
  asr_partial_mode?: 'ed' | 'ctc' | 'off';
  asr_vad_backend?: 'fsmn' | 'tenvad' | 'none';
  asr_vad_max_end_silence_time?: number;
  asr_vad_max_start_silence_time?: number;
  asr_vad_max_single_segment_time?: number;
  asr_vad_speech_noise_thres?: number;
  asr_vad_sil_to_speech_time_thres?: number;
  asr_vad_speech_to_sil_time_thres?: number;
  /** 语音「说完自动收尾」三参数平台默认（同上：WebUI 偏好键——服务端不消费，
   *  浏览器 localStorage 里操作员调过的值优先，这里只是新浏览器的水合默认）。 */
  asr_auto_stop_silence_ms?: number;
  asr_auto_stop_min_ms?: number;
  asr_auto_stop_rms_threshold?: number;
  watcher_type?: WatcherType;
  watcher_scheme?: string;
  watcher_backend?: WatcherBackend;
  /** 方案自有参数信封；任务卡跨机交付时与 scheme 一起保留。 */
  watcher_params?: Record<string, unknown>;
  memory?: boolean;
  mid_lane?: boolean;
  /** Monitor 监视方案平台默认（Monitor 方案 2026-09；中期记忆唯一棚，
   *  旧 mid_lane/memory 键由服务端按映射兼容——settings 两并存时
   *  monitor 恒赢不冲突）。 */
  monitor?: 'none' | 'mid_term';
  /** Monitor 参数信封平台默认：表单保存链带 mid_term_s（观察节奏秒）、
   *  window_s（观察窗口秒，可大于节奏=重叠）与 watch_rules（监视规则原文；
   *  空则不带键）；完整信封形状见 RunRequest.monitor_params。 */
  monitor_params?: {
    mid_term_s?: number;
    window_s?: number;
    watch_rules?: string;
    thinking?: boolean;
    thinking_long?: boolean;
    report_level?: number;
    alert_level?: number;
    alert_cooldown_s?: number;
    vlm_base_url?: string;
    vlm_model?: string;
    [k: string]: unknown;
  };
  /** 平台邮件身份（Monitor 2026-09，四件套里的「我」）：发件人昵称随每封
   *  Monitor 邮件下发（信封 from_name）。 */
  mail_identity_name?: string;
  /** 平台邮件通讯地址（信封 from_addr，本机收件口 URL；留空 = 抄送自留
   *  走 self 哨兵）。 */
  mail_identity_addr?: string;
  /** @deprecated 旧三档键（2026-10 重设计退役）：与两路新布尔同存一具请求体
   *  会被服务端 400 拒绝；单独携带仍按遗留映射受理。 */
  long_lane?: boolean;
  long_memory_mode?: 'bridge' | 'builtin' | 'off';
  /** 长期记忆两路独立开关（2026-10 重设计，可多选；与 /run 同名键同语义）。 */
  long_memory_bridge?: boolean;
  long_memory_builtin?: boolean;
  /** 监视模型端点/模型名（2026-10 与判定解耦）：可保存平台默认；密钥
   *  monitor_vlm_api_key 可存为平台默认（独立机密文件），只回是否已设置/尾号。 */
  monitor_vlm_base_url?: string;
  monitor_vlm_model?: string;
  vla_backend?: string;
  recording?: boolean;
  recording_mode?: RecordingMode;
  /** 自动上传持久默认（与录制同链；老服务器无此键静默忽略）。 */
  auto_upload?: boolean;
  /** 录制空窗口四类开关持久默认（与录制同链；老服务器无此键静默忽略）。
   *  层级约束：只在「录制视频」打开时有意义（UI 上录制开才显示子选项）。 */
  record_skip_replay_adjust?: boolean;
  record_skip_reason_input?: boolean;
  record_skip_pause?: boolean;
  record_skip_vla_wait?: boolean;
  /** 上传目标目录持久默认：OSS 对象 key 前缀（只改桶内目录，桶/凭证在
   *  站点上传配置）；空串 = 清除、回落配置文件 prefix。 */
  upload_prefix?: string;
  mid_term_s?: number;
  long_term_midterms?: number;
  thinking?: boolean;
  thinking_judge?: boolean;
  judge_interval_s?: number;
  /** 主判定连判防抖（[1, 10]，Link）；升级前服务器不认识此键会静默忽略——
   *  软降级为判定头默认次数，不会 400。兼容兜底键：新 UI 不再写入。 */
  confirm_n?: number;
  /** 人工确认次数持久默认（[1, 10]，人工头 + 人工辅助共用）。 */
  human_confirm_n?: number;
  /** Link 滑窗·触发次数持久默认（[1, 10]）。 */
  link_confirm_n?: number;
  /** Link 滑窗·窗口长度持久默认（判数，[1, 20]）。 */
  link_confirm_window?: number;
  /** 保存时随统一键附带的旧 Hz 伴生值（= 1/间隔）：升级前服务器的 SETTINGS_KEYS
   *  只认 judge_hz，没有伴生值它会静默丢弃节奏默认；新服务器优先统一键
   *  并忽略伴生 Hz。saved_settings 回读时同理（升级前服务器只存得出旧键）。
   *  （Guard 的 input_interval_s / input_hz 节奏键已随 Guard 判定头移除。） */
  judge_hz?: number;
  enforce_stop?: boolean;
  judge_initial_frame?: InitialFrameMode;
  /** 接管期间 AI 判定已整链移除（接管期恒只认人工判断）：不再写入/读取，
   *  旧 settings.json 的残留由服务端启动加载链清扫。 */
  /** §4.2 纠错默认（Link 专属；server SETTINGS_KEYS 认这四键，老服务器静默忽略）。 */
  correction?: boolean;
  mistake_confirm_n?: number;
  correction_cycles?: number;
  max_corrections_per_step?: number;
  /** SAM3 grounding 持久默认（升级前服务器静默忽略未知键，软降级为关）。 */
  grounding_prompt?: string;
  grounding_threshold?: number;
  /** RTC 重叠推理持久默认（升级前服务器静默忽略未知键，软降级为关）。 */
  rtc?: boolean;
  /** 主从跟随持久默认：模型驱动运动 run 时主臂实时镜像从臂（厂商 SDK
   *  master_arm_mode=FOLLOW；人工遥操方案不受影响）。 */
  master_follow?: boolean;
  brain_url?: string;
  brain_id?: string;
  vlm_base_url?: string;
  vlm_model?: string;
  /** 平台基座模型持久默认：空 = 未配置（服务端 resolve_llm 不回退 vlm_*）。
   *  2026-10-27 起 api_key 可存平台默认（同密钥纪律：机密侧文件、只回尾号）。 */
  llm_base_url?: string;
  llm_model?: string;
  llm_api_key?: string;
  /** 判定模型密钥的平台默认（2026-10-27）：只进服务端机密侧文件（0600），
   *  GET /settings 只回 vlm_api_key_set/_tail；请求/卡片里的密钥永远优先。 */
  vlm_api_key?: string;
  /** 控制台行为：开 = Agent/MCP 改了平台设置，本机草稿立刻跟随（默认）；
   *  关 = 本机草稿优先，平台只发提示不动表单。 */
  settings_follow_live?: boolean;
  /** 消息通知按类型可关（2026-10-27）：关 = 不弹吐司/不记未读，历史仍记录。 */
  notify_mcp?: boolean;
  /** 吐司皮肤：follow = 跟随平台主题（当前平台只有亮色）；light / dark 固定。 */
  notify_style?: 'follow' | 'light' | 'dark';
  /** 回看缓存（look 的数据源）：窗口秒数 / 字节上限 MB / JPEG 回退池采样 Hz。
   *  改完立刻生效——服务端每次取帧按当前设置热配，不用重启。 */
  frame_ring_window_s?: number;
  frame_ring_max_mb?: number;
  frame_ring_hz?: number;
}

/** 画面轨迹标定（显示偏好，回放「轨迹」开关的数据源）：手眼 4×4（行主序，
 *  基座系末端点 → face 相机系）+ face 相机内参。null/缺省 = 未标定（开关禁用）。 */
export interface TrajectoryOverlayCalib {
  camera_from_neutral?: number[];
  left_camera_from_neutral?: number[];
  right_camera_from_neutral?: number[];
  tcp_offset?: number[];
  dist_coeffs?: number[];
  system0_id?: string;
  fx: number;
  fy: number;
  cx: number;
  cy: number;
  width: number;
  height: number;
  calibrated_at?: string | null;
  note?: string | null;
}

export interface SettingsPayload {
  ok: boolean;
  /** settings 运行参数快照 + 展示层显示偏好（trajectory_overlay 只出现在
   *  GET /settings，绝不随 /run 合并）。 */
  settings: RunSettings & { trajectory_overlay?: TrajectoryOverlayCalib | null };
}

/** 「平台设置」页块声明（GET /platform-settings）：平台级设置（回看缓存容量、
 *  判定/基座模型端点与密钥）不进 /run 表单，页面按本声明渲染控件与取值带。 */
export interface PlatformSettingsField {
  key: string;
  label: string;
  kind: string;
  /** number = 数字输入（带 min/max/step）；text = 文本框；password = 密钥；
   *  toggle = 开关（点一下立刻保存，不需要「保存这一组」）。 */
  control: 'number' | 'text' | 'password' | 'toggle' | 'choice';
  secret?: boolean;
  unit?: string | null;
  min?: number | null;
  max?: number | null;
  step?: number | null;
  note?: string | null;
  /** choice 控件的候选集（如 notify_style 的 follow/light/dark）。 */
  options?: string[] | null;
  /** 注册表默认值：键还没被显式保存过时，页面显示它（而不是当成「关/空」）。 */
  default?: unknown;
}

export interface PlatformSettingsGroup {
  id: string;
  label: string;
  fields: PlatformSettingsField[];
}

export interface PlatformSettingsLayout {
  ok: boolean;
  groups: PlatformSettingsGroup[];
}

/** 手眼自动标定（F9）状态 wire 形状。 */
export interface HandEyeStatusPayload {
  ok: boolean;
  error?: string;
  busy: boolean;
  arm?: string;
  marker_color?: string;
  applied_speed_mps?: number;
  done: number;
  sampled: number;
  points: Array<{
    index: number;
    target: number[];
    phase: 'pending' | 'moving' | 'sampling' | 'ok' | 'sample_failed' | 'skipped_unreachable';
    neutral_xyz: number[];
    camera_xyz: number[];
    residual_px: number | null;
  }>;
  active_waypoint: number;
  solved: boolean;
  result?: {
    camera_from_neutral: number[];
    rms_px: number;
    pairs: number;
    rejected: number;
  } | null;
}

/** 遥操诊断摘要（motion teleop_diag.py 在录制结束时写入 jsonl 末行）。 */
export interface TeleopDiagSummary {
  type: 'summary';
  stopped_unix_ms: number;
  reason: string;
  duration_ms: number;
  file_bytes: number;
  /** 通道 → 样本数与平均频率（mpose_* 主臂位姿 / scmd_* 从臂指令 /
   *  sjoint_* 从臂关节(含电流) / mtrig_* 主臂扳机 / sgcmd_* 夹爪指令 …）。 */
  by_channel: Record<string, { n: number; hz: number }>;
}

/** /teleop-test/status 载荷（start/stop 的应答同构）。
 *  active = 遥操测试会话进行中（_teleop_state owner = "teleop-test"）；
 *  superseded = 遥操会话被正式 run 抢走（owner 已换，测试名存实亡）。 */
export interface TeleopTestStatus {
  diagnostics_available?: boolean;
  diagnostics_error?: string | null;
  ok: boolean;
  active: boolean;
  superseded: boolean;
  teleop_owner: string | null;
  started_at: number | null;
  duration_ms: number;
  recording: boolean;
  file: { file: string; path: string; bytes: number } | null;
  /** active 时：诊断文件里最新样本的墙钟 ms（数据是否还在流入）。 */
  latest_t_ms?: number | null;
  /** 非 active 时：刚结束会话的完整摘要。 */
  summary?: TeleopDiagSummary | null;
  /** stop 应答：是否真的停掉了会话。 */
  stopped?: boolean;
  error?: string;
}

export interface RecordingHealth {
  schema?: string | null;
  schema_version?: number | null;
  written_at_unix_ms?: number | null;
  /** 平台下发的标称采样率（CEREBELLUM_REPLAY_SAMPLE_HZ）。 */
  sample_hz?: number | null;
  window_s?: number | null;
  sample_count?: number | null;
  buffered_s?: number | null;
  attempt_count?: number | null;
  capture_count?: number | null;
  error_count?: number | null;
  /** 主相机没出新帧而跳过的拍数（同帧去重，正常态占多数）。 */
  duplicate_skipped?: number | null;
  pending_count?: number | null;
  /** 写队列真被写满而丢掉的样本数（正常态恒 0）。 */
  write_dropped?: number | null;
  write_cleared?: number | null;
  write_errors?: number | null;
  last_error?: string | null;
  /** 节拍台账分位；effective_hz = 录制真正达到的帧率（与标称 sample_hz 一比
   *  即知丢了多少）。 */
  cadence?: {
    frames?: number;
    body_ms_p50?: number;
    body_ms_p90?: number;
    body_ms_max?: number;
    wake_latency_ms_p50?: number;
    wake_latency_ms_p90?: number;
    sample_interval_ms_p50?: number;
    sample_interval_ms_p90?: number;
    sample_interval_ms_max?: number;
    effective_hz?: number | null;
  } | null;
  /** 相机线累计台账：streams[*].pushed ÷ run 时长 = 该路真实入流帧率（分辨
   *  「源慢」还是「采样慢」）；waits = 在同步三元组上等待的次数。 */
  camera_hub?: {
    source?: string;
    available?: boolean;
    reason?: string;
    streams?: Record<string, { pushed?: number; latest_timestamp_unix_ms?: number }>;
    selects?: number;
    memo_hits?: number;
    waits?: number;
    callback_count?: number;
    callback_ms?: number;
    callback_bytes?: number;
    error?: string;
    config?: Record<string, number>;
  } | null;
  /** motion 侧生效配置（obs_cache_ttl_ms / replay_sample_hz / replay_window_s）。 */
  effective_config?: Record<string, number> | null;
}

export interface RecordingManifest {
  recording_mode?: RecordingMode;
  recording_clock?: Snapshot['recording_clock'];
  wall_duration_s?: number;
  time_basis?: 'simulation';
  recording_health?: RecordingHealth;
  schema_version: number;
  task_id: string;
  /** 包状态机：recording（任务中）→ finalizing（任务终局已定、收尾/视频编码中，
   *  分钟级）→ ready / error（终态；error 的 errors 带失败/中断明细）。分档
   *  文案与轮询判据在 recordingStatus.ts。 */
  status: string;
  recording: boolean;
  record_video?: boolean;
  instruction?: string;
  task?: string;
  detail?: string;
  started_at_unix_ms?: number;
  ended_at_unix_ms?: number;
  duration_s?: number | null;
  loop_rc?: number | null;
  grounding_id?: string | null;
  replay?: { samples?: number; start?: Record<string, unknown>; stop?: Record<string, unknown> };
  videos?: Record<string, { url_name: string; frames: number; width: number; height: number; fps: number }>;
  /** 收尾窗口内**先落地**的那几路相机（平台把 worker 的进度并进 videos 时标记，
   *  2026-09-12 回看提速）：有它就能「先播已就绪的、其余继续等」，而不是整个
   *  包 ready 之前什么都不给看。终态包不会有这个键。 */
  videos_partial?: string[];
  files?: Record<string, string>;
  errors?: string[];
  bag_export?: { mode: 'on_demand' };
  /** 厂商录制回执（勾选录制时）：record_backend="mock" 表示假后端假成功。 */
  vendor_record?: {
    ok?: boolean;
    bag_name?: string;
    record_backend?: string;
    bag_process_mode?: number;
    recorder_error?: string;
  };
  vendor_stop?: { ok?: boolean; bag_name?: string; compression_observed?: boolean; status?: string };
  /** 自研标准 bag 导出回执（勾选录制且导出成功时落；上传走 /upload_queue）。 */
  standard_bag?: {
    ok?: boolean;
    bag_name?: string;
    file?: string;
    size_bytes?: number;
    schema?: string;
    parser_tag?: string;
  };
  /** 收割时的厂商 bag 完整性对账（勾选录制且收割正常走完时落）。 */
  vendor_bag?: {
    bag_name?: string;
    checked?: boolean;
    in_queue?: boolean;
    complete?: boolean | null;
    missing_topics?: string[];
    check_error?: string;
  };
}

/** 帧级回放（F6）：包内 frames/sample-<ts>-<seq>/sample.json（motion/replay.py
 *  _persist 的版本化样本清单）——与帧同拍落盘的底层真实状态。 */
export interface RecordingFrameArmState {
  end_pose: number[];
  gripper: number;
  joints_pos: number[];
  joints_vel: number[];
  wrench_local: number[];
}

export interface RecordingFrameSample {
  version: number;
  /** 采样完成墙钟（样本目录名同源；帧表 frame_samples[].at_ms 同值）。 */
  timestamp_unix_ms: number;
  observation_timestamp_unix_ms: number;
  images: Record<string, {
    format: string;
    frame_id: string;
    /** ROS header.stamp（C4 钟，与墙钟的差 = 采集链路延迟）。 */
    timestamp_unix_ms: number;
    encoded_size: number;
  }>;
  state: {
    timestamp_unix_ms: number;
    backend: string;
    left: RecordingFrameArmState;
    right: RecordingFrameArmState;
  };
}

/** GET /upload_queue：自研标准 bag 上传队列快照（持久化；pending/uploading/
 *  done/failed 四态 + 每项进度字节——上传中的项由 oss 分片回调回写
 *  progress_bytes，前端以 progress_bytes/size_bytes 画进度%）。 */
export interface UploadQueueItem {
  id: string;
  task_id: string | null;
  bag_name: string;
  file: string;
  size_bytes: number | null;
  attempts: number;
  next_attempt_ms: number;
  state: 'pending' | 'uploading' | 'done' | 'failed';
  /** 人工扣住（取消语义）：worker 永不自动捞起，人工续传/上传所选才解扣。 */
  held?: boolean;
  last_error: string;
  created_ms: number;
  updated_ms: number;
  remote: string;
  /** 可直接访问的对象 URL（虚拟主机式 https://bucket.host/key，done 时落）。 */
  remote_url?: string;
  progress_bytes?: number;
  progress_at_ms?: number;
  /** 断点续传账本（取消/失败中断时留存）：有账本 = 已传部分分片，续传只补缺片。 */
  resume?: { upload_id: string; parts: [number, string][]; consumed_bytes?: number } | null;
}

export interface UploadQueueStatus {
  ok: boolean;
  paused?: boolean;
  total: number;
  counts: Record<string, number>;
  pending: number;
  uploading: number;
  done: number;
  failed: number;
  items: UploadQueueItem[];
}

/** POST /recordings/<task_id>/standard_bag/enqueue：入持久化上传队列（幂等；
 *  done 原样返回，failed 视为显式 requeue 清零重试预算）。 */
export interface StandardBagEnqueueResult {
  ok: boolean;
  queued?: UploadQueueItem[];
  error?: string;
}

/** GET /recordings/independent：平台级独立录制状态（无 run / VLA 依赖）。 */
export interface IndependentRecordingTarget {
  machine_id?: string | null;
  runtime_id?: string | null;
  rap_addr?: string | null;
  kind?: string | null;
  media_declared?: boolean;
  capabilities_count?: number;
  home_declared?: boolean;
  source?: string;
}

export interface IndependentRecordingPin {
  machine_id?: string | null;
  runtime_id?: string | null;
  rap_addr?: string | null;
  source_epoch?: string | null;
  provider_fingerprint?: string;
  source?: string;
}

export interface IndependentRecordingSession {
  recording_mode?: RecordingMode | null;
  active: boolean;
  session_id: string | null;
  name: string | null;
  endpoint: string | null;
  machine_id?: string | null;
  target?: IndependentRecordingTarget | null;
  pin?: IndependentRecordingPin | null;
  target_source?: string | null;
  started_at_unix_ms: number | null;
  ended_at_unix_ms: number | null;
  skip_action_wait: boolean;
  samples: number;
  finalizing: boolean;
  degraded: boolean;
  error: string;
  artifact_url: string | null;
  state: string;
  task_id?: string;
  manifest_url?: string;
  /** action_execution_command = 只记动作窗；continuous = 连续录制。 */
  evidence_scope?: 'action_execution_command' | 'continuous' | string;
  physical_motion_detected?: boolean | null;
  evidence_kind?: string | null;
  action_windows?: number;
  uncertain_attempts?: number;
  action_truncated?: boolean;
}

export interface IndependentRecordingStatus extends IndependentRecordingSession {
  ok: boolean;
  session: IndependentRecordingSession;
}

export interface IndependentRecordingReply {
  ok: boolean;
  stopped?: boolean;
  session: IndependentRecordingSession;
}

/** 单路相机的 grounding 结果。 */
export interface GroundingView {
  found: boolean;
  count?: number;
  /** Top-1 box [x0, y0, x1, y1]（该路原图像素坐标；found=false 时缺省）。 */
  box?: [number, number, number, number];
  score?: number;
  /** SAM3 返回的该路原图 [W, H]——叠加层按它换算百分比坐标。 */
  image_size?: [number, number];
  inference_ms?: number;
  annotated?: string;
  error?: string;
}

export type GroundingCamera = 'camera_front' | 'camera_left' | 'camera_right';

/** GET /grounding/<task_id> 的返回：motion loop 每拍三路 grounding 后写
 *  <run>/grounding/latest.json，404 = 本次未开 grounding 或第一拍尚未落地。 */
export interface GroundingLatest {
  ok: true;
  task_id: string;
  cycle: number;
  prompt: string;
  views: Partial<Record<GroundingCamera, GroundingView>>;
  updated_unix_ms?: number;
  error?: string;
}

// ── Client ────────────────────────────────────────────────────────────────────

export class HttpError extends Error {
  constructor(
    public readonly status: number,
    public readonly body: string,
  ) {
    // Surface the server's own error text in message: a bare 'HTTP 503' hides the one
    // thing the operator needs (e.g. the /run robot-state preflight's reason + hint).
    // Prefer a JSON `error` field; fall back to a trimmed body snippet.
    let detail = '';
    try {
      const j: unknown = JSON.parse(body);
      if (j && typeof j === 'object' && typeof (j as { error?: unknown }).error === 'string') {
        detail = (j as { error: string }).error;
        const hint = (j as { hint?: unknown }).hint;
        if (typeof hint === 'string' && hint) detail += `（${hint}）`;
      }
    } catch {
      /* not JSON — use the raw snippet below */
    }
    // 非 JSON 回退：SPA 静态服务在「接口路径没登记」时回的是 index.html，
    // 直接把 200 字符的 <!DOCTYPE html>… 灌进面板（系统监视实测整段标签外
    // 露）——既没信息又难看。认出 HTML/空体时给一句可读的原因。
    if (!detail) {
      const snippet = body.trim();
      if (!snippet) detail = '服务器没有返回内容';
      else if (/^(<!doctype|<html|<\?xml)/i.test(snippet)) {
        detail = '接口未命中（服务器返回了 HTML 页面，多为该端点未登记或路径前缀不对）';
      } else detail = snippet.slice(0, 200);
    }
    super(`HTTP ${status}${detail ? `: ${detail}` : ''}`);
  }
}

function platformFetch(url: string, init?: RequestInit): Promise<Response> {
  const request = fetch(url, init);
  if (init?.body != null) recordHttpUpload(url, init.body);
  return request;
}

async function fetchJsonResponse<T>(url: string, init?: RequestInit, timeoutMs?: number): Promise<{data: T; response: Response}> {
  const controller = timeoutMs === undefined ? undefined : new AbortController();
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : undefined;
  try {
    let resp: Response;
    try {
      resp = await platformFetch(url, controller ? { ...init, signal: controller.signal } : init);
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (!resp.ok) {
      throw new HttpError(resp.status, text);
    }
    try {
      return {data: JSON.parse(text) as T, response: resp};
    } catch {
      throw new Error('invalid json response');
    }
  } catch (err) {
    if (controller?.signal.aborted) throw new TimeoutError(timeoutMs!);
    throw err;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

async function fetchJson<T>(url: string, init?: RequestInit, timeoutMs?: number): Promise<T> {
  return (await fetchJsonResponse<T>(url, init, timeoutMs)).data;
}

/** 控制类请求（按钮）默认超时。2026-09-15 生产站点：后端被收尾风暴压住时
 *  按钮 fetch 永久挂起，操作员看到的是「点了没反应」，既没有错误也没有超时；
 *  现场 http-timing 里那些控制端点一条都没有——请求根本没发出去或没回来。
 *  现在给按钮请求一个明确上限，把「没反应」变成可读的 timeout 错误。 */
export const CONTROL_TIMEOUT_MS = 10000;
// A stalled status poll must clear the last "connected" snapshot promptly.
export const STATUS_TIMEOUT_MS = 3000;

export class TimeoutError extends Error {
  constructor(public readonly timeoutMs: number) {
    super(`timeout after ${timeoutMs}ms`);
    this.name = 'TimeoutError';
  }
}

let _uiRequestSeq = 0;

/** 每请求唯一 id（X-Request-Id）：服务端 http-timing/访问日志与页面本地账
 *  （uiJournal）可两端对账，直接回答「按钮到底有没有到后台」。 */
export function newRequestId(): string {
  _uiRequestSeq += 1;
  return `ui-${Date.now().toString(36)}-${_uiRequestSeq.toString(36)}`;
}

/** fetch + 超时 + 请求 id。超时抛 TimeoutError（不是 network 错误），让调用方
 *  能区分「根本没发出去」与「发出去了但后端没回」。 */
export async function fetchWithTimeout(
  url: string,
  init: RequestInit = {},
  timeoutMs: number = CONTROL_TIMEOUT_MS,
): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const headers = {
    ...((init.headers as Record<string, string> | undefined) ?? {}),
    'X-Request-Id': newRequestId(),
    'X-Client-Sent-Ms': String(Date.now()),
  };
  try {
    return await platformFetch(url, { ...init, headers, signal: controller.signal });
  } catch (err) {
    if (controller.signal.aborted) throw new TimeoutError(timeoutMs);
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

/** 任务提交表单草稿(WebUI 防抖同步到平台托管):大脑/Agent 经 GET /plan-draft
 *  读同一账本回答「页面上现在填了什么」;平台只托管不消费(run 用当次提交车身)。 */
export interface PlanDraftMessage {
  mode: 'single' | 'instruction-list';
  task: string;
  instruction: string;
  detail: string;
  steps: string[];
}

/** GET /ui-config 集结应答:大脑/Agent 写回(settings / plan-draft)后,
 *  页面轮询同一账本做实时回显。plan_draft.updated_at_unix_ms 是版本游标:
 *  晚于本机最近一次写入即视为外部改写,采纳到表单。 */
export interface UiConfigReply {
  ok: boolean;
  settings: Record<string, unknown>;
  plan_draft: (PlanDraftMessage & { updated_at_unix_ms?: number }) | null;
  /** 浏览器偏好影子(本机写的现行值;页面自己不消费,留给 Agent 读)。 */
  ui_prefs?: UiPrefsLedger;
}

/** 浏览器偏好影子账本(/ui-prefs):纯 WebUI 偏好键的页面真值——这些键
 *  「localStorage 优先、settings 只水合空缺」,平台默认答复不了页面现行值,
 *  页面把现行值防抖 POST 进来托管(平台只托管不消费)。 */
export interface UiPrefsLedger {
  ok?: boolean;
  prefs: Record<string, boolean | number | string>;
  updated_at_unix_ms: number;
}

/** XR-Harness(大脑)接入配置:API Key 永不回明文,只有存在位 + 尾号。
 *  auto_launch =「启用大脑」总开关:开 = 页面侧自动拉起 + 前置联通性自检。 */
export interface XrHarnessConfig {
  auto_launch: boolean;
  model_base_url: string;
  model_name: string;
  api_key_set: boolean;
  api_key_tail: string;
  /** 同步目标:拉起器 env 文件路径(保存时三个 XR_MODEL_* 键同步进去)。 */
  env_path: string;
}

/** 启用前置联通性自检应答:探不通也是 200(ok=false + 可读原因);
 *  能拿到 /models 列表时附 model_listed(配置名在不在端点列表)。 */
export interface XrHarnessProbeReply {
  ok: boolean;
  error?: string;
  models?: string[];
  model_listed?: boolean | null;
}

export interface AgentToolSelection { profile: string; tools?: string[] }
export interface AgentToolEntry {
  id: string; name: string; source: 'robot' | 'platform'; group: string;
  /** The advertised MCP wire tool when several fine-grained permissions are grouped. */
  wire_name?: string;
  label: string; route: string; status: string; reason: string; description: string;
  inputSchema: Record<string, unknown> | null; selected: boolean;
  optional?: boolean; optional_always?: boolean; optional_profile?: boolean;
  write?: boolean; write_available?: boolean;
}
export interface AgentToolProfile {
  id: string; label: string; tools: string[];
  /** Advertised MCP wire tools for this profile (compact catalog API). */
  wire_tools?: string[];
}
export interface AgentToolConnectionInfo {
  ok: boolean;
  selection: AgentToolSelection | null;
  mcp_path: string;
  mcp_url: string;
  header_name: string;
  header_value: string;
  connection: {url: string; headers: Record<string, string>};
  /** Caller-side timeout advice; not an MCP header or an automatic client setting. */
  tool_call_timeout_ms?: number | null;
  tools: string[];
  unprofiled_tools?: string[];
  unprofiled_tool_ids?: string[];
  manifest_sha256: string;
  manifest_id: string;
  error?: string;
}
export interface AgentToolProfilesPayload {
  /** null = 未保存选择：普通 /mcp 不带 header，使用平台默认 wire 工具。 */
  selection: AgentToolSelection | null;
  profiles: AgentToolProfile[];
  aliases?: Array<{id: string; profile: string; status: string}>;
  tools: AgentToolEntry[]; selected_count: number; available_count?: number;
  missing: string[]; omitted?: Array<{id: string; name: string; reason: string}>;
  mcp_path: string; header_name?: string;
  /** Advertised unprofiled MCP wire names; older servers send flat permission names. */
  unprofiled_tools?: string[];
  /** Exact fine-grained permission IDs checked by the unprofiled default. */
  unprofiled_tool_ids?: string[];
  /** Advertised wire tools for the unprofiled surface when the server sends them. */
  wire_tools?: string[];
  runtime: string | null; endpoint: string | null; error: string;
}

export interface RobotToolEntry {
  name: string;
  label: string;
  group: string;
  default: boolean;
  description: string;
  status: 'ready' | 'needs_config' | 'disabled' | 'unsupported' | 'disconnected' | 'unavailable';
  reason: string;
  exposed: boolean;
  inputSchema: Record<string, unknown> | null;
  optional?: boolean; write?: boolean; write_available?: boolean;
}

export interface RobotToolsPayload {
  ok: boolean;
  runtime: string | null;
  endpoint: string | null;
  error: string;
  upstream_sha: string;
  mcp_path: string;
  config_path: string;
  write_available?: boolean;
  tools: RobotToolEntry[];
  exposed_count: number;
  ready_count: number;
}

export class CerebellumClient {
  private stream: ControlStream | null = null;
  connectControl(onMessage: (message: ControlStreamMessage) => void,
                 onConnection?: (connected: boolean) => void): ControlStream {
    this.stream?.stop();
    this.stream = new ControlStream(this.base, onMessage, onConnection, (direction, size) => {
      if (direction === 'up') addTraffic('control', 0, size);
      else addTraffic('control', size);
    });
    this.stream.start();
    return this.stream;
  }

  constructor(private base: string = '/cerebellum') {}

  xrHarnessConfig(): Promise<{ ok: boolean; config: XrHarnessConfig }> {
    return fetchJson(this.url('/xr-harness'));
  }

  /** 保存 XR-Harness 配置:缺省键服务端保持;Key 只在显式传入时改/清(空串=清)。
   *  服务端同时把模型配置同步到在线 v2 settings；auto_launch=开时结果沿用
   *  reply.reload 字段供三态文案展示，runtime 则始终报告同步结果。 */
  saveXrHarnessConfig(body: {
    auto_launch?: boolean;
    model_base_url?: string;
    model_name?: string;
    model_api_key?: string;
  }): Promise<{
    ok: boolean;
    error?: string;
    config?: XrHarnessConfig;
    runtime?: XrHarnessReloadResult;
    reload?: XrHarnessReloadResult;
  }> {
    return fetchJson(this.url('/xr-harness'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  }

  probeXrHarness(): Promise<XrHarnessProbeReply> {
    return fetchJson(this.url('/xr-harness/probe'), { method: 'POST' });
  }

  savePlanDraft(draft: PlanDraftMessage): Promise<{
    ok: boolean;
    error?: string;
    /** 服务端落盘后回执(含 updated_at_unix_ms 版本游标;页内版本接力用)。 */
    draft?: PlanDraftMessage & { updated_at_unix_ms?: number };
  }> {
    return fetchJson<{
      ok: boolean;
      error?: string;
      draft?: PlanDraftMessage & { updated_at_unix_ms?: number };
    }>(this.url('/plan-draft'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(draft),
    });
  }

  uiConfig(): Promise<UiConfigReply> {
    return fetchJson<UiConfigReply>(this.url('/ui-config'));
  }

  /** 系统监视（2026-09-14 排障面板）：now=整机当前快照+瓶颈判定；
   *  series=时间窗降采样序列+事件带（曲线/归因点击的数据源）。 */
  systemMonitorNow(): Promise<SysmonNow> {
    return fetchJson<SysmonNow>(this.url('/system/monitor/now'));
  }

  systemMonitorSeries(minutes: number, maxPoints = 240): Promise<SysmonSeries> {
    return fetchJson<SysmonSeries>(this.url('/system/monitor/series', {
      minutes, max_points: maxPoints,
    }));
  }

  /** RPC 频率/延迟双端明细（motion 服务端拦截器账 + 平台客户端打点账；
   *  现取不落盘——高频全量走曲线不划算，排障时点开细看）。 */
  systemMonitorRpc(): Promise<SysmonRpcWire> {
    return fetchJson<SysmonRpcWire>(this.url('/system/monitor/rpc'));
  }

  /** 浏览器偏好影子:现行值防抖同步(uiPrefsSync 的写口,网页自己从不读)。
   *  失败由调用方静默——本机 localStorage 偏好照旧,平台只是读到旧影子。 */
  saveUiPrefs(
    prefs: Record<string, boolean | number | string>,
  ): Promise<UiPrefsLedger> {
    return fetchJson<UiPrefsLedger>(this.url('/ui-prefs'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ prefs }),
    });
  }

  private url(path: string, params?: Record<string, string | number>): string {
    let u = `${this.base}${path}`;
    if (params) {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) qs.set(k, String(v));
      u += `?${qs.toString()}`;
    }
    return u;
  }

  async statusWithTiming(): Promise<{snapshot: Snapshot; serverMs: number | null}> {
    const {data, response} = await fetchJsonResponse<Snapshot>(this.url('/status'), undefined, STATUS_TIMEOUT_MS);
    const match = (response.headers.get('Server-Timing') ?? '').match(/(?:^|,)\s*xr\s*;\s*dur=([0-9.]+)/);
    return {snapshot: data, serverMs: match ? Number(match[1]) : null};
  }

  healthz(): Promise<Snapshot> {
    return fetchJson<Snapshot>(this.url('/healthz'), undefined, STATUS_TIMEOUT_MS);
  }

  state(): Promise<StatePayload> {
    return fetchJson<StatePayload>(this.url('/state'));
  }

  /** Read the task-id addressed hot Plan.  Omitting taskId follows the active run. */
  runtimePlan(taskId?: string): Promise<RuntimePlanReply> {
    return fetchJson<RuntimePlanReply>(this.url('/plan', taskId ? { task_id: taskId } : undefined));
  }

  /** Atomically edit the active Plan.  expected_revision is recommended for all
   * remote/UI edits; a 409 means the caller should refresh and re-apply. */
  editRuntimePlan(taskId: string, edit: RuntimePlanEdit): Promise<RuntimePlanReply> {
    return fetchJson<RuntimePlanReply>(this.url('/plan', { task_id: taskId }), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(edit),
    });
  }

  /** Re-describe registered RAP endpoints without changing the active System0. */
  refreshRap(): Promise<Record<string, unknown>> {
    return fetchJson(this.url('/control-plane'), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({domain: 'rap', operation: 'refresh'}),
    });
  }

  /** Unified control-plane snapshot (settings, registries, System 0, cards and run). */
  controlPlane(domains?: string[]): Promise<Record<string, unknown>> {
    return fetchJson<Record<string, unknown>>(this.url(
      '/control-plane', domains?.length ? { domains: domains.join(',') } : undefined,
    ));
  }

  captureGrounding(): Promise<GroundingCapture> {
    return fetchJson<GroundingCapture>(this.url('/groundings/capture'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
  }

  saveGrounding(groundingId: string, views: GroundingViewSubmission[]): Promise<GroundingDocument> {
    return fetchJson<GroundingDocument>(this.url(`/groundings/${encodeURIComponent(groundingId)}`), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ views }),
    });
  }

  tasks(): Promise<TasksPayload> {
    return fetchJson<TasksPayload>(this.url('/tasks'));
  }

  /** 行级分页的任务历史（任务历史页翻页用）：组行不拆、offset 越过末尾回空页。
   *  rows 缺键 = 服务端过旧，调用方回落本地拼组（旧契约 cap 50 行）。
   *  filters（2026-09-16 历史筛选）：任一非空即服务端全库过滤后再分页。 */
  tasksPage(offset: number, limit: number, sort?: string, order?: 'asc' | 'desc',
            filters?: TaskFilters): Promise<TasksPagePayload> {
    const params = new URLSearchParams({
      offset: String(Math.max(0, offset)),
      limit: String(Math.max(1, limit)),
    });
    if (sort) params.set('sort', sort);
    if (order) params.set('order', order);
    if (filters?.upload) params.set('upload', filters.upload);
    if (filters?.watcher) params.set('watcher', filters.watcher);
    if (filters?.card_id) params.set('card_id', filters.card_id);
    if (filters?.operator) params.set('operator', filters.operator);
    if (filters?.query) params.set('q', filters.query);
    return fetchJson<TasksPagePayload>(this.url(`/tasks?${params.toString()}`));
  }

  /** 「全选当前筛选」的 id 抓取（2026-09-16）：服务端回全部命中任务 id
   *  （排除 active，封顶 5000——truncated=true 时 matched 才是全量数）。 */
  async tasksFilteredIds(filters: TaskFilters): Promise<{ ids: string[]; matched: number; truncated: boolean }> {
    const params = new URLSearchParams({ all_ids: '1' });
    if (filters.upload) params.set('upload', filters.upload);
    if (filters.watcher) params.set('watcher', filters.watcher);
    if (filters.card_id) params.set('card_id', filters.card_id);
    if (filters.operator) params.set('operator', filters.operator);
    if (filters.query) params.set('q', filters.query);
    const payload = await fetchJson<TasksPagePayload>(this.url(`/tasks?${params.toString()}`));
    return { ids: payload.ids ?? [], matched: payload.matched ?? 0,
             truncated: !!payload.truncated };
  }

  /** Delete one or more finished task histories and their replay packages.
   *  404 = 小脑镜像过旧（/tasks/delete 路由尚不存在），转成中文提示让
   *  调用方直接展示（同 remove 对旧卡片的处理）。 */
  deleteTasks(taskIds: string[]): Promise<DeleteTasksPayload> {
    return fetchJson<DeleteTasksPayload>(this.url('/tasks/delete'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_ids: taskIds }),
    }).catch((err: unknown) => {
      if (err instanceof HttpError && err.status === 404) {
        throw new Error('本机小脑版本过旧，尚不支持删除任务历史——重建镜像升级后可用。');
      }
      throw err;
    });
  }

  groups(): Promise<GroupsPayload> {
    return fetchJson<GroupsPayload>(this.url('/groups'));
  }

  /** Operator ends a long-horizon group (idempotent). */
  closeGroup(groupId: string): Promise<{ ok: boolean; group?: TaskGroup }> {
    return fetchJson(this.url(`/groups/${encodeURIComponent(groupId)}/close`), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
  }

  recordingManifest(taskId: string): Promise<RecordingManifest> {
    return fetchJson<RecordingManifest>(this.url(`/recordings/${encodeURIComponent(taskId)}/manifest`));
  }

  /** 平台级独立录制：不产生 run，也不触发 VLA/机器人动作。 */
  independentRecordingStatus(machine_id?: string): Promise<IndependentRecordingStatus> {
    const query = machine_id === undefined ? undefined : { machine_id };
    return fetchJson<IndependentRecordingStatus>(
      this.url('/recordings/independent', query), undefined, CONTROL_TIMEOUT_MS);
  }

  independentRecordingStart(body: {
    skip_action_wait: boolean;
    recording_mode?: RecordingMode;
    brain_session_id?: string;
    name?: string;
    /** Optional assertion of the current System0 slave; cannot select another device. */
    machine_id?: string;
  }): Promise<IndependentRecordingReply> {
    return fetchJson<IndependentRecordingReply>(
      this.url('/recordings/independent/start'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }, CONTROL_TIMEOUT_MS);
  }

  independentRecordingStop(body: { session_id?: string; machine_id?: string } = {}): Promise<IndependentRecordingReply> {
    return fetchJson<IndependentRecordingReply>(
      this.url('/recordings/independent/stop'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }, CONTROL_TIMEOUT_MS);
  }

  recordingVideoUrl(taskId: string, camera: 'front' | 'left' | 'right'): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/video/${camera}.mp4`);
  }

  /** 留存语音的回看口：name = 语音轨条目 audio_file 的 basename
   *  （audio/asr_<ms>.wav / takeover_reason_<ms>.wav 等）。 */
  recordingAudioUrl(taskId: string, name: string): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/audio/${encodeURIComponent(name)}`);
  }

  /** 帧级回放（F6）：包内样本的 sample.json——三路图 ROS 时间戳 + 双臂底层
   *  真实状态（关节/夹爪/末端位姿/力觉，与帧同拍落盘）。404 = 包内无该样本。 */
  recordingFrameSample(taskId: string, sampleName: string): Promise<RecordingFrameSample> {
    return fetchJson<RecordingFrameSample>(
      this.url(`/recordings/${encodeURIComponent(taskId)}/frame/${encodeURIComponent(sampleName)}/sample.json`));
  }

  recordingWatcherInputUrl(taskId: string, name: string): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/watcher_input/${encodeURIComponent(name)}`);
  }

  recordingDownloadUrl(taskId: string): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/download`);
  }

  recordingReplayDownloadUrl(taskId: string): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/download_replay`);
  }

  standardBagExport(taskId: string, request = false): Promise<{
    mode: 'on_demand' | 'legacy';
    state: 'not_requested' | 'pending' | 'exporting' | 'ready' | 'failed';
    recording_status?: string;
    error?: string;
  }> {
    return fetchJson(this.url(`/recordings/${encodeURIComponent(taskId)}/standard_bag/export`),
      request ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }
        : undefined);
  }

  standardBagDownloadUrl(taskId: string): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/standard_bag/download`);
  }

  /** 完整回放包（/download 已是完整包；此别名保留给旧链接/脚本）。 */
  recordingFullDownloadUrl(taskId: string): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/download_full`);
  }

  /** 帧级回放（F6）：包内样本资产——三路 JPEG / sample.json。
   *  sampleName 是包内样本目录名（timeline.frame_samples[].name，
   *  sample-<ts>-<seq>，服务端白名单校验）。 */
  recordingFrameUrl(taskId: string, sampleName: string, file: 'camera_front.jpg' | 'camera_left.jpg' | 'camera_right.jpg' | 'sample.json'): string {
    return this.url(`/recordings/${encodeURIComponent(taskId)}/frame/${encodeURIComponent(sampleName)}/${file}`);
  }

  /** 自研标准 bag 上传：入持久化队列（后台重试/断点续传，进度看
   *  uploadQueueStatus）。force=true 是「重传」语义——done 项清零重走全程
   *  （缺省幂等不动 done）。厂商上传通道已下线（只认它自己录的 bag）。 */
  standardBagEnqueue(taskId: string, force = false): Promise<StandardBagEnqueueResult> {
    return fetchJson<StandardBagEnqueueResult>(
      this.url(`/recordings/${encodeURIComponent(taskId)}/standard_bag/enqueue`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(force ? { force: true } : {}),
      });
  }

  /** 视频补编（defer 档从未编过 / eager 编码失败但源帧还在）：同步跑一次编码
   *  子进程，返回即出片。不重导标准 bag；幂等——已出片返回 already。 */
  recordingVideoEncode(taskId: string): Promise<{
    ok: boolean; state: string; detail?: string; videos?: unknown;
  }> {
    return fetchJson(
      this.url(`/recordings/${encodeURIComponent(taskId)}/video/encode`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
  }

  /** 上传队列状态：哪些包已传过（done）、正在传（uploading + progress_bytes）。 */
  uploadQueueStatus(): Promise<UploadQueueStatus> {
    return fetchJson<UploadQueueStatus>(this.url('/upload_queue'));
  }

  /** 催一轮上传队列（后台线程立即开工，返回队列快照）。 */
  uploadQueueDrain(): Promise<{ ok: boolean }> {
    return fetchJson<{ ok: boolean }>(this.url('/upload_queue/drain'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
  }

  /** 全局暂停上传（在传项到分片边界停下并留续传账本）。 */
  uploadQueuePause(): Promise<{ ok: boolean; paused: boolean }> {
    return fetchJson<{ ok: boolean; paused: boolean }>(this.url('/upload_queue/pause'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
  }

  /** 恢复上传队列（清暂停位 + 立即催一轮，带账本的项续传）。 */
  uploadQueueResume(): Promise<{ ok: boolean; paused: boolean }> {
    return fetchJson<{ ok: boolean; paused: boolean }>(this.url('/upload_queue/resume'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
  }

  /** 取消当前在传项（可选按 task_id）：分片边界停下，账本保留待续传。 */
  uploadQueueCancel(taskId?: string): Promise<{ ok: boolean; detail?: string; error?: string }> {
    return fetchJson<{ ok: boolean; detail?: string; error?: string }>(this.url('/upload_queue/cancel'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(taskId ? { task_id: taskId } : {}),
    });
  }

  /** 取消排队/扣住一条项（task_id 必填）：pending 项直接 held（worker 不再
   *  自动捞起，人工续传才解）；在传项转取消语义（分片边界停、账本留）。
   *  返回 404 = 队列里没有该任务（老服务端无此端点也走这里）。 */
  uploadQueueHold(taskId: string): Promise<{ ok: boolean; detail?: string; error?: string }> {
    return fetchJson<{ ok: boolean; detail?: string; error?: string }>(this.url('/upload_queue/hold'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_id: taskId }),
    });
  }

  /** 彻底取消一条上传（「取消上传任务」）：从队列删除记录（连同续传账本）；
   *  在传项分片边界停下后删。与 hold（=暂停，保留进度可继续）相对。 */
  uploadQueueDiscard(taskId: string): Promise<{ ok: boolean; detail?: string; error?: string }> {
    return fetchJson<{ ok: boolean; detail?: string; error?: string }>(this.url('/upload_queue/discard'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_id: taskId }),
    });
  }

  /** 判定帧落盘（judge_frames run）的回看 URL：seqNNNN_{front,left,right}.jpg 或
   *  initial_front[_stepN].jpg。落盘未开启时 404——消费方按显隐处理。 */
  judgeFrameUrl(taskId: string, name: string): string {
    return this.url(`/runs/${encodeURIComponent(taskId)}/judge_frames/${encodeURIComponent(name)}`);
  }

  /** /params：全量 /run 参数注册表（面板 + 声明）。表单元数据与导出分组的
   *  权威——前端参数清单不再自带副本。 */
  params(): Promise<ParamsPayload> {
    return fetchJson<ParamsPayload>(this.url('/params'));
  }

  // ── 任务卡片（taskCard.ts 的 TaskCardsApi 在本 client 的落地实现；
  //    CollectorConsole/TaskCardDialog 经 props 直接收 client）────────────

  /** 卡片摘要列表（updated_at 倒序）。 */
  list(options: TaskCardSearchOptions = {}): Promise<TaskCardSummary[]> {
    const params = new URLSearchParams();
    if (options.query) params.set('query', options.query);
    for (const tag of options.tags ?? []) params.append('tag', tag);
    if (options.card_type) params.set('card_type', options.card_type);
    if (options.purpose) params.set('purpose', options.purpose);
    if (options.match) params.set('match', options.match);
    if (options.limit != null) params.set('limit', String(options.limit));
    const suffix = params.toString() ? `?${params.toString()}` : '';
    return fetchJson<{ ok: boolean; cards: TaskCardSummary[] }>(this.url(`/cards${suffix}`))
      .then((payload) => payload.cards);
  }

  /** Resolve one experience card for Harness planning; read-only/no hardware side effects. */
  resolveCard(criteria: Record<string, unknown>): Promise<Record<string, unknown>> {
    return fetchJson<Record<string, unknown>>(this.url('/cards/resolve'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(criteria),
    });
  }

  /** 单卡全文（含服务端 runtime 安装段）；不存在（404）返回 null。 */
  get(cardId: string): Promise<TaskCard | null> {
    return fetchJson<{ ok: boolean; card: TaskCard }>(
      this.url(`/cards/${encodeURIComponent(cardId)}`),
    ).then((payload) => payload.card).catch((err: unknown) => {
      if (err instanceof HttpError && err.status === 404) return null;
      throw err;
    });
  }

  /** 粘贴导入：本地预检（parseCardText，明显不是卡当场报中文错）→ 整卡校验 +
   *  判定任务/VLA 后端一键安装；幂等（同 ID 同内容 imported=false）。 */
  importText(text: string): Promise<{ card: TaskCard; imported: boolean }> {
    const parsed = parseCardText(text);
    if ('error' in parsed) return Promise.reject(new Error(parsed.error));
    return fetchJson<{ ok: boolean; card: TaskCard; imported: boolean }>(
      this.url('/cards/import'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...parsed.card, apply_platform_defaults: false }),
      });
  }

  /** 新建（服务端补 card_id/created_by/时间戳）。 */
  create(draft: TaskCardDraft): Promise<TaskCard> {
    return fetchJson<{ ok: boolean; card: TaskCard }>(this.url('/cards'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...draft, apply_platform_defaults: false }),
    }).then((payload) => payload.card);
  }

  /** 编辑已保存卡片：保留 card_id，服务端完整重校验并重装随卡依赖。 */
  update(card: TaskCard): Promise<TaskCard> {
    const { runtime: _runtime, created_at_unix_ms: _created, updated_at_unix_ms: _updated,
      ...publicCard } = card;
    return fetchJson<{ ok: boolean; card: TaskCard }>(
      this.url(`/cards/${encodeURIComponent(card.card_id)}`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...publicCard, apply_platform_defaults: false }),
      }).then((payload) => payload.card);
  }

  /** 删除库内卡片：404 = 已不存在（视为删成）；405 = 小脑镜像过旧（无
   *  DELETE /cards/<id> 路由），转成中文提示让调用方直接展示。 */
  remove(cardId: string): Promise<void> {
    return fetchJson<{ ok: boolean }>(
      this.url(`/cards/${encodeURIComponent(cardId)}`),
      { method: 'DELETE' },
    ).then(() => undefined).catch((err: unknown) => {
      if (err instanceof HttpError && err.status === 404) return;
      if (err instanceof HttpError && err.status === 405) {
        throw new Error('本机小脑版本过旧，尚不支持删除卡片——重建镜像升级后可用。');
      }
      throw err;
    });
  }

  /** LLM 生成/优化卡片文案（标题/摘要/注意事项/用途；未配置 400 / 调用失败 502
   *  ——文案见服务端）。 */
  suggestTitle(req: SuggestTitleRequest): Promise<SuggestTitleResult> {
    return fetchJson<{ ok: boolean } & SuggestTitleResult>(
      this.url('/cards/suggest-title'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(req),
      });
  }

  /** AI 辅助填报：只生成文字/Plan 建议，服务端不会修改运行或安全开关。 */
  assistTask(req: TaskAssistRequest): Promise<TaskAssistSuggestion> {
    return fetchJson<{ ok: boolean; suggestion: TaskAssistSuggestion }>(
      this.url('/cards/assist'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(req),
      },
    ).then((payload) => payload.suggestion);
  }

  /** Newer servers expose plugin-owned watcher scheme descriptors. Older servers
   *  return 404; callers should fall back to FALLBACK_WATCHER_SCHEMES. */
  watcherSchemes(): Promise<WatcherSchemesPayload> {
    return fetchJson<WatcherSchemesPayload>(this.url('/watcher-schemes'));
  }

  watcherCapabilities(): Promise<WatcherCapabilitiesPayload> {
    return fetchJson<WatcherCapabilitiesPayload>(this.url('/watcher-capabilities'));
  }

  /** 影子判定只读快照（GET /api/v1/shadow-watchers）。旧镜像无此路由 → 404
   *  HttpError，调用方按「接口未提供」降级，不当错误渲染。 */
  shadowWatchers(): Promise<ShadowWatchersPayload> {
    return fetchJson<ShadowWatchersPayload>(this.url('/api/v1/shadow-watchers'));
  }

  /** 统一扩展只读盘点（GET /api/v1/extensions）。旧镜像无此路由 → 404
   *  HttpError；调用方按「接口未提供」保持默认面板，不当作全关。 */
  extensions(): Promise<ExtensionsPayload> {
    return fetchJson<ExtensionsPayload>(this.url('/api/v1/extensions'));
  }

  /** 宿主扩展管理盘点（GET /api/v1/extensions/manage）：inventory + candidates
   *  + management。旧镜像无此路由 → 404 HttpError；管理页按读取失败处理
   *  （错误态 + 可重试），绝不把一次失败显示成「全部关闭」。 */
  extensionsManage(): Promise<ExtensionsManagePayload> {
    return fetchJson<ExtensionsManagePayload>(this.url('/api/v1/extensions/manage'));
  }

  /** 保存宿主管理 profile（POST /api/v1/extensions/manage，body = 完整 Profile，
   *  原样上送不做客户端改写）。400 = 校验诊断（未写文件）、409 = 外部 env
   *  管理、500 = 写盘失败；成功不改当前 boot 状态，生效需重启。 */
  saveExtensionProfile(profile: ExtensionProfile): Promise<ExtensionsManageSaveReply> {
    return fetchJson<ExtensionsManageSaveReply>(this.url('/api/v1/extensions/manage'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(profile),
    });
  }

  restartExtensionPlatform(): Promise<{ ok: boolean; boot_id: string }> {
    return fetchJson(this.url('/api/v1/extensions/restart'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    });
  }

  /** System 0 执行层：当前选择 + 注册表选项。 */
  observation(): Promise<ObservationPayload> {
    return fetchJson<ObservationPayload>(this.url('/obs'));
  }

  observationStreamUrl(): string {
    return this.url('/obs/stream');
  }

  prepareAgentTools(selection: AgentToolSelection | null = null,
                     publicOrigin = ''): Promise<AgentToolConnectionInfo> {
    const body: Record<string, unknown> = selection
      ? {...selection} : {selection: null};
    // The browser origin is the exact public origin behind HTTPS/reverse
    // proxies; the server must never substitute its bind address.
    if (publicOrigin) body.public_origin = publicOrigin;
    return fetchJson(this.url('/agent-tool-presets/prepare'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  }
  agentToolProfiles(refresh = false): Promise<AgentToolProfilesPayload> {
    return fetchJson(this.url(`/agent-tool-profiles${refresh ? '?refresh=1' : ''}`));
  }
  robotTools(refresh = false): Promise<RobotToolsPayload> {
    return fetchJson(this.url(`/robot-tools${refresh ? '?refresh=1' : ''}`));
  }

  system0(): Promise<System0StatePayload> {
    return fetchJson<System0StatePayload>(this.url('/system0'));
  }

  rapSnapshot(system0: string): Promise<RapSnapshot> {
    return fetchJson(this.url(`/system0/rap?system0=${encodeURIComponent(system0)}`));
  }

  simulationPacing(system0: string, rtc: boolean, backend: string): Promise<{ok: boolean; policy: SimulationPacingPolicy | null}> {
    return fetchJson(this.url(`/system0/simulation-policy?${new URLSearchParams({system0, rtc: String(rtc), backend})}`));
  }

  saveSimulationPacing(system0: string, rtc: boolean, backend: string, enabled: boolean,
    maximum: number | 'unlimited'): Promise<SimulationPacingPolicy & {ok: boolean}> {
    return fetchJson(this.url('/system0/simulation-policy'), {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({system0, rtc, backend, enabled, maximum})});
  }

  rapExecute(system0: string, targets: unknown): Promise<Record<string, unknown>> {
    return fetchJson(this.url('/system0/rap/action'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ system0, targets }),
    });
  }

  /** 单台注册机的原生 action：一次显式 control-plane rap.call。
   *  payload 与 domains.rap.control_rap_operation 的已验证字段一致：machine_id /
   *  instance_id / capability / 原样 input / request_id / confirm。不映射 14D、
   *  不补关节默认值、不发 gRPC。 */
  rapCallNative(machineId: string, instanceId: string, capability: string,
                input: Record<string, unknown>, requestId: string): Promise<Record<string, unknown>> {
    return fetchJson(this.url('/control-plane'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        domain: 'rap',
        operation: 'call',
        payload: {
          machine_id: machineId,
          instance_id: instanceId,
          capability,
          input,
          request_id: requestId,
          confirm: true,
        },
      }),
    });
  }

  system0Inputs(): Promise<System0InputsPayload> {
    return fetchJson<System0InputsPayload>(this.url('/system0/inputs'));
  }

  /** 统一缓存池瘦快照：UI 的单一读面。etag 命中服务端 304 时零字节返回。 */
  async cacheSnapshot(etag?: string): Promise<{ notModified: boolean; snapshot?: CacheSnapshot }> {
    const headers: Record<string, string> = {};
    if (etag) headers['If-None-Match'] = etag;
    const response = await fetch(this.url('/cache/snapshot'), { headers });
    if (response.status === 304) return { notModified: true };
    if (!response.ok) throw new Error(`cache snapshot HTTP ${response.status}`);
    return { notModified: false, snapshot: await response.json() as CacheSnapshot };
  }

  /** 缓存变更信号（SSE，只推 revision）。 */
  cacheStreamUrl(): string {
    return this.url('/cache/stream');
  }

  /** 轻量清单读面：只回已注册 RAP 机（不含能力声明原样清单），供清单轮询。 */
  system0Machines(): Promise<{ ok: boolean; machines: System0Machine[] }> {
    return fetchJson<{ ok: boolean; machines: System0Machine[] }>(this.url('/system0/machines'));
  }

  /** 单台机器的完整详情（含 Adapter Describe 的能力声明）：详情弹窗打开时取一次。 */
  system0Machine(id: string): Promise<{ ok: boolean; machine: System0Machine | null }> {
    return fetchJson<{ ok: boolean; machine: System0Machine | null }>(
      this.url(`/system0/machines/${encodeURIComponent(id)}`));
  }

  connectSystem0(address: string, registerNew = false): Promise<System0StatePayload> {
    return fetchJson<System0StatePayload>(this.url('/system0/configure'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ motion_addr: address, ...(registerNew ? { register_new: true } : {}) }),
    });
  }

  /** 注册弹窗的握手探针：无端口时后端自动尝试 50055/50054，不落盘。 */
  probeSystem0(address: string, registerNew = false): Promise<System0ProbeResult> {
    return fetchJson<System0ProbeResult>(this.url('/system0/probe'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ address, ...(registerNew ? { register_new: true } : {}) }),
    });
  }

  configureSystem0Input(system0: string | undefined, address: string, targets: RapTarget[] = [], rateHz = 5, registerNew = false): Promise<System0StatePayload> {
    return fetchJson<System0StatePayload>(this.url('/system0/configure'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...(system0 ? { system0 } : {}),
        motion_addr: address,
        role: 'input',
        input_targets: targets,
        input_rate_hz: rateHz,
        ...(registerNew ? { register_new: true } : {}),
      }),
    });
  }

  readSystem0Input(system0: string, targets: RapTarget[], inspection = false): Promise<{ ok: boolean; frames: Record<string, unknown> }> {
    return fetchJson(this.url('/system0/inputs/read'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ system0, targets,
        ...(inspection ? {inspection:true} : {}) }),
    });
  }

  removeSystem0Input(system0: string): Promise<System0InputsPayload> {
    return fetchJson(this.url('/system0/inputs/remove'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ system0 }),
    });
  }

  /** Re-describe the selected execution RAP without changing device selection. */
  refreshSystem0(system0?: string): Promise<System0StatePayload> {
    return fetchJson(this.url('/system0/refresh'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(system0 ? { system0 } : {}),
    });
  }

  /** 声明/切换对接的 System 0（持久化到服务端数据卷）。 */
  saveSystem0(system0: string, gripperReverse?: boolean, scene?: string,
    devices?: { master?: Partial<System0DeviceSelection>; slave?: Partial<System0DeviceSelection> },
    seed?: number,
  ): Promise<System0StatePayload> {
    return fetchJson<System0StatePayload>(this.url('/system0'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        system0,
        ...(gripperReverse == null ? {} : { gripper_reverse: gripperReverse }),
        ...(scene == null ? {} : { scene }),
        ...(seed == null ? {} : { seed }),
        ...devices,
      }),
    });
  }

  /** System 0 连通自检（只读探测，任意时刻安全）；system0 缺省 = 测当前选择。 */
  system0Selftest(system0?: string): Promise<System0SelftestResult> {
    return fetchJson<System0SelftestResult>(this.url('/system0/selftest'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(system0 ? { system0 } : {}),
    });
  }

  /** 重置当前仿真；携带页面选择防止旧页面误重置其他执行层。 */
  resetSystem0(system0: string, scene: string | null, options?: Record<string, unknown>, expectedEpisodeId?: string): Promise<System0ResetReply> {
    return fetchJson<System0ResetReply>(this.url('/system0/reset'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ system0, scene, ...(options ? {options} : {}),
        ...(expectedEpisodeId ? {expected_episode_id: expectedEpisodeId} : {}) }),
    });
  }

  /** 遥操输入方式/输入臂：按所选主端能力矩阵保存。 */
  saveTeleopSettings(inputMode: string, inputRole: string): Promise<System0StatePayload> {
    return fetchJson<System0StatePayload>(this.url('/teleop-settings'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input_mode: inputMode, input_role: inputRole }),
    });
  }

  /** 主从跟随开关：持久化平台默认 + 尽力立即向厂商 SDK 会话热切换。
   *  applied=已读回目标模式；pending=已存默认，下一次模型运动启动时生效。 */
  masterFollow(enabled: boolean): Promise<MasterFollowReply> {
    return fetchJson<MasterFollowReply>(this.url('/master_follow'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
  }

  /** 归位判断 home 球心标定（位姿球 v7）：把「当前」双臂末端位置存为
   *  settings 仓的 home 球心（下一条 run 起按 两臂末端落球 判定）；
   *  clear=true 清除 → 回按关节编码器零位判定。只读 GetState，不动机械臂。 */
  calibrateHomeJudgeRef(clear = false): Promise<HomeJudgeCalibrateReply> {
    return fetchJson<HomeJudgeCalibrateReply>(this.url('/home-judge/calibrate'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(clear ? { clear: true } : {}),
    });
  }

  /** 抓夹零点校准（独立维护操作，2026-09-19 夹爪零点漂移事故的修复入口）：
   *  厂商 auto-zero 双侧压硬止点重设编码器零点。平台侧同步阻塞 ~20-30s
   *  （最坏 ~60s+）才返回——特意走无超时的 plain fetchJson（按钮控制类那条
   *  10s 限对这条反而是伤害），页面按钮全程转圈等它；失败回 ok=false +
   *  error/detail，双侧读数如实带回。 */
  /** 抓夹零点校准——**按机器**执行（2026-10-27）：夹爪零点漂移是那台 RAP 机的
   *  硬件事实，不是平台能力，所以入口在「System 0 执行层 → 每台机详情」里。
   *  省略 system0 = 当前选中的执行端（老行为兼容）。 */
  calibrateGripperZero(system0?: string): Promise<GripperZeroCalibrateReply> {
    return fetchJson<GripperZeroCalibrateReply>(this.url('/gripper-zero/calibrate'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(system0 ? { system0 } : {}),
    });
  }

  config(): Promise<ConfigPayload> {
    return fetchJson<ConfigPayload>(this.url('/config'));
  }

  /** 保存/更新一个 VLA 后端（注册表 v2 upsert）：URL + 数据协议 profile 一并
   *  落盘到 vla_backends.json；返回最新 vla_options，表单可直接选中。 */
  saveVlaBackend(entry: VlaBackendUpsert): Promise<VlaBackendSavePayload> {
    return fetchJson<VlaBackendSavePayload>(this.url('/vla/backends'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(entry),
    });
  }

  /** 删除一个 VLA 后端（运行中占用或最后一个会被服务端拒绝）。 */
  deleteVlaBackend(id: string): Promise<VlaBackendSavePayload> {
    return fetchJson<VlaBackendSavePayload>(this.url('/vla/backends/delete'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
  }

  /** 「测试连接」：TCP 可达性 + harrix 握手（拿 model/action_horizon 元数据）
   *  + 真实推理探针（服务端拒绝/回包不符会在 inference.error 带出原始报错）。
   *  opts.profile：把当前草稿的协议配置传上去——探针按这套配置构造观测、
   *  按生产解析器校验回包，「测连接」变成「测配置」。⚠️ 502 也是合法应答
   *  （探测失败）——fetchJson 会抛 HttpError，这里捕获并解析回
   *  VlaProbeResult，调用方按 .ok 判定即可。 */
  async testVlaBackend(
    uri: string,
    transport: string = 'harrix-msgpack',
    opts: { profile?: VlaProfileSpec; skip_first_step?: boolean; api_key?: string; backend_id?: string; embodiment?: string; model_family?: string } = {},
  ): Promise<VlaProbeResult> {
    const body: Record<string, unknown> = { uri, transport };
    if (opts.profile) body.profile = opts.profile;
    if (opts.skip_first_step !== undefined) {
      body.skip_first_step = opts.skip_first_step;
    }
    // 统一模型服务的鉴权密钥（请求级；不落盘）。
    if (opts.api_key) body.api_key = opts.api_key;
    if (opts.backend_id) body.backend_id = opts.backend_id;
    if (opts.embodiment) body.embodiment = opts.embodiment;
    if (opts.model_family) body.model_family = opts.model_family;
    try {
      return await fetchJson<VlaProbeResult>(this.url('/vla/test'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } catch (err) {
      if (err instanceof HttpError) {
        try {
          const parsed = JSON.parse(err.body) as VlaProbeResult;
          if (parsed && typeof parsed === 'object' && 'ok' in parsed) return parsed;
        } catch { /* fall through to rethrow */ }
      }
      throw err;
    }
  }

  async testActionModelObservation(backend: VlaBackendOption): Promise<VlaProbeResult> {
    const { result } = await fetchJson<{result: {
      ok: boolean; action_count: number; model?: string; rtc_check: RtcSelfCheck;
      source_embodiment?: string; embodiment_mapping?: VlaProbeResult['embodiment_mapping'];
      p50_ms: { upstream_roundtrip_ms: number; server_infer_ms: number | null; upstream_unattributed_ms: number | null };
    }}>(this.url('/control'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ domain: 'vla', operation: 'rtc-check', payload: { backend: backend.id } }),
    });
    const metrics = result.p50_ms;
    return { ok: result.ok, uri: backend.uri, transport: backend.transport || 'harrix-msgpack',
      rtc_supported: result.rtc_check.model_supported, rtc_check: result.rtc_check,
      model: result.model ?? '', action_horizon: result.action_count,
      source_embodiment: result.source_embodiment, embodiment_mapping: result.embodiment_mapping,
      inference: { ok: result.ok, action_count: result.action_count,
        roundtrip_ms: metrics.upstream_roundtrip_ms, server_infer_ms: metrics.server_infer_ms,
        upstream_unattributed_ms: metrics.upstream_unattributed_ms } };
  }

  settings(): Promise<SettingsPayload> {
    return fetchJson<SettingsPayload>(this.url('/settings'));
  }

  /** 「平台设置」页的键面声明（分组/控件类型/取值带）——服务端
   *  param_registry.PLATFORM_SETTINGS_PANELS 是单一声明源，页面不硬编码第二份。
   *  老服务器无此端点时静默回落 null（页面只少了平台级那几块）。 */
  async platformSettingsLayout(): Promise<PlatformSettingsLayout | null> {
    try {
      return await fetchJson<PlatformSettingsLayout>(this.url('/platform-settings'));
    } catch {
      return null;
    }
  }

  saveSettings(settings: RunSettings): Promise<SettingsPayload> {
    return fetchJson<SettingsPayload>(this.url('/settings'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(settings),
    });
  }

  resetSettings(): Promise<SettingsPayload> {
    return fetchJson<SettingsPayload>(this.url('/settings'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reset: true }),
    });
  }

  /** 画面轨迹标定的独立保存通道（显示偏好，与运行参数默认分开提交；
   *  null = 清除标定回到未标定态）。 */
  saveTrajectoryOverlay(calib: TrajectoryOverlayCalib | null): Promise<SettingsPayload> {
    return fetchJson<SettingsPayload>(this.url('/settings'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trajectory_overlay: calib }),
    });
  }

  /** 手眼自动标定（F9）：motion 走网格解手眼外参；三个端点。
   *  注意 busy/invalid 等平台也返回非 2xx + {ok:false, reason}，UI 按
   *  reason 分支展示。 */
  handEyeStart(req: {
    arm: 'left' | 'right';
    marker_color: 'red' | 'orange' | 'yellow' | 'green' | 'blue';
    speed_mps?: number;
    request_id?: string;
  }): Promise<{ ok: boolean; accepted?: boolean; reason?: string; error?: string; message?: string }> {
    return fetchJson(this.url('/calibrate/hand-eye/start'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(req),
    });
  }

  handEyeStatus(): Promise<HandEyeStatusPayload> {
    return fetchJson<HandEyeStatusPayload>(this.url('/calibrate/hand-eye/status'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
  }

  handEyeCancel(request_id: string): Promise<{ ok: boolean; error?: string }> {
    return fetchJson(this.url('/calibrate/hand-eye/cancel'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id }),
    });
  }

  /** 遥操测试（2026-09-16）：不开 run 直接起停厂商遥操；motion 侧
   *  teleop_diag.py 同步旁听主臂/从臂/指令话题逐拍落 JSONL，供卡顿
   *  复盘（快速转抓夹不跟手 / 快速前后移不跟手）。409 = 有 run 或
   *  会话已在进行（payload.error 有说明）。 */
  teleopTestStart(): Promise<TeleopTestStatus> {
    return fetchJson<TeleopTestStatus>(this.url('/teleop-test/start'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
  }

  teleopTestStop(reason = 'teleop test stopped from web'): Promise<TeleopTestStatus> {
    return fetchJson<TeleopTestStatus>(this.url('/teleop-test/stop'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason }),
    });
  }

  teleopTestStatus(): Promise<TeleopTestStatus> {
    return fetchJson<TeleopTestStatus>(this.url('/teleop-test/status'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
  }

  logs(taskId: string, stream: 'vla' | 'watch', offset: number): Promise<LogTailPayload> {
    return fetchJson<LogTailPayload>(this.url('/logs', { task_id: taskId, stream, offset }));
  }

  mail(offset: number): Promise<LogTailPayload> {
    return fetchJson<LogTailPayload>(this.url('/mail', { offset }));
  }

  /** 统一系统事件流（GET /events）：一次 run 期间所有子系统的事件按统一墙钟
   *  归并成一条时间轴。taskId 缺省/空 = 当前活动 run；服务端只回**最后 limit
   *  条**（时间升序，limit 缺省 600、上限 4000）；sources 缺省 = 全部来源；
   *  since = 增量游标（闭区间，边界重发由调用方按事件键去重）。
   *  单位约定：wire 上 at/since 一律 epoch **秒**（后端契约，见 SYSTEM_EVENTS.md），
   *  前端契约一律**毫秒**（喂 Date / Date.now()）——两个方向的折算都收在这一个
   *  边界里，组件不接触秒。 */
  async events(
    taskId: string | null | undefined,
    opts: { limit?: number; sources?: SystemEventSource[]; since?: number } = {},
  ): Promise<SystemEventsPayload> {
    const params: Record<string, string | number> = {};
    if (taskId) params.task_id = taskId;
    if (opts.limit != null) params.limit = opts.limit;
    if (opts.sources?.length) params.sources = opts.sources.join(',');
    if (opts.since != null) params.since = opts.since / 1000;
    const payload = await fetchJson<SystemEventsPayload>(
      this.url('/events', Object.keys(params).length ? params : undefined),
    );
    return {
      ...payload,
      events: (payload.events ?? []).map((event) => ({
        ...event,
        at: event.at == null ? null : event.at * 1000,
      })),
    };
  }

  /** 控制台自身交互（键盘 / 按钮 / 语音）写进当前 run 的统一事件流。
   *  best-effort 通道：调用方一律经 uiEvents.ts 的 reportUiEvent 静默上报，
   *  失败不弹错、不阻塞原动作（后端没有 /events 时只是少一条记录）。 */
  postEvent(body: SystemEventPost): Promise<{ ok: boolean; error?: string }> {
    return fetchJson<{ ok: boolean; error?: string }>(this.url('/events'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  }

  /** 直播收发件箱（GET /mails，见 MailBoxesPayload）。旧后端无此路由 →
   *  HttpError(404)，调用方按「后端不支持」降级提示而不是当成空信箱。 */
  mails(taskId: string, scope: 'run' | 'all' = 'run'): Promise<MailBoxesPayload> {
    return fetchJson<MailBoxesPayload>(this.url('/mails', { task_id: taskId, scope }));
  }

  stop(reason?: string): Promise<StopPayload> {
    return fetchJson<StopPayload>(this.url('/stop'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(reason ? { reason } : {}),
    });
  }

  /** /pause /resume /terminate: 409 (idle → no active task) resolves to the payload like
   *  run()'s busy case — the UI shows it inline instead of as an exception. */
  private async runControl(path: string, reason?: string, taskId?: string): Promise<RunControlReply> {
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url(path), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason, task_id: taskId }),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 409 || resp.ok) {
      return JSON.parse(text) as RunControlReply;
    }
    throw new HttpError(resp.status, text);
  }

  pause(): Promise<RunControlReply> {
    return this.runControl('/pause');
  }

  resume(): Promise<RunControlReply> {
    return this.runControl('/resume');
  }

  terminate(reason?: string, taskId?: string): Promise<RunControlReply> {
    return this.runControl('/terminate', reason, taskId);
  }

  /** 模型 run 立即切人工遥操（运动执行方案 model → 接管）：模型停止驱动，
   *  厂商遥操任务把机械臂交给主臂/摇操器，观测与判定继续。仅此场景有效；
   *  空闲 / 已是人工 / 已受理都经 409 回执返回（不抛错）。 */
  takeover(): Promise<RunControlReply> {
    return this.runControl('/takeover');
  }

  /** 显式取消接管（modal 理由弹窗「取消接管」专用）：与按相位 toggle 不同，
   *  replay 预览阶段也能可靠撤销——回放确认在 toggle 语义里是「确认」，
   *  弹窗的取消意图必须能在任何阶段退出。active 阶段行为同 toggle 取消。 */
  async takeoverCancel(): Promise<RunControlReply> {
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/takeover'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'cancel' }),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 400 || resp.status === 409 || resp.ok) {
      return JSON.parse(text) as RunControlReply;
    }
    throw new HttpError(resp.status, text);
  }

  /** 并行接管的「理由必填」二次确认：识别为空 / 未录理由想收窗时，把接管
   *  扣回 modal 门——服务端中断人工遥操（机械臂原地悬停）、弹强制弹窗等
   *  非空理由；本 run 未开「接管理由必填」或不在 active 并行接管时 409。
   *  【保留兼容：当前 WebUI 已不调用——「必填」接管一开始就扣门，并行补录
   *  只在非必填 run 存在，二次确认升级不再可达。】 */
  async takeoverHold(): Promise<RunControlReply> {
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/takeover/hold'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 400 || resp.status === 409 || resp.ok) {
      return JSON.parse(text) as RunControlReply;
    }
    throw new HttpError(resp.status, text);
  }

  /** Update the continuous replay cursor from a browser keyboard axis.
   * The motion service remains the sole owner of replay timing and commands;
   * this request only coalesces the latest axis value on the platform side. */
  replayAxis(axis: number): Promise<ReplayAxisReply> {
    return fetchJson<ReplayAxisReply>(this.url('/takeover/replay-axis'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ axis }),
    });
  }

  /** 接管理由（modal 解锁扣门 + parallel 并行补录共用）：录音与文本至少给一样
   *  （例外：modal 门扣住且服务端 takeover_reason_required=false 时，空提交也
   *  放行——理由记空）；放行即回显 gate_released=true。 */
  async takeoverReason(
    taskId: string,
    opts: { audio?: Blob | null; text?: string } = {},
  ): Promise<{ ok: boolean; audio?: string | null; text?: string | null; gate_released?: boolean; error?: string }> {
    const headers: Record<string, string> = {
      'Content-Type': opts.audio?.type || 'text/plain',
      'X-Task-Id': taskId,
      'X-Timestamp-Ms': String(Date.now()),
    };
    // 头只能是 ISO-8859-1：中文理由必须 percent-encode（服务端 unquote 还原），
    // 否则 fetch 在构造请求时就抛 "non ISO-8859-1 code point"，请求根本没发出。
    if (opts.text) headers['X-Asr-Text'] = encodeURIComponent(opts.text);
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/takeover/reason'), {
        method: 'POST',
        headers,
        body: opts.audio ?? new Blob([]),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const body = await resp.text();
    if (resp.ok || resp.status === 400 || resp.status === 409) return JSON.parse(body);
    throw new HttpError(resp.status, body);
  }

  /** 回放时间线 v2：三轨道（指令/运动/Watcher）按时间比例布局的全部数据。
   *  无录制包的任务也可用（videos={}, 时间轴走虚拟时钟做日志级回放）。 */
  recordingTimeline(taskId: string): Promise<ReplayTimeline> {
    return fetchJson<ReplayTimeline>(this.url(`/recordings/${encodeURIComponent(taskId)}/timeline`));
  }

  /** AI watcher / 人工 watcher 共用的人工覆盖动作。
   *  opts.finalizeReason：失败原因弹窗的「留空确认」——服务端
   *  takeover_reason_required 关（理由不强制）时按空理由终局 error；
   *  不传 = 旧语义（error 无说明 = pending 候选继续等理由）。
   *  opts.correctionEpisode：操作员点击时界面上显示的纠偏目标 episode——服务端
   *  拿它与 plan 文件的权威读数比对（TOCTOU 护栏）：窗口期内纠偏已被先行
   *  收口的点击回 409 {ok:false, stale_correction:true} 幂等丢弃，绝不把这次
   *  判定错位记到恢复后的原步上（事故 run-212953592991：纠偏判完成把末步
   *  一起确认终局）。 */
  async humanAssist(
    action: 'complete' | 'mistake' | 'error' | 'correction' | 'cancel',
    note?: string,
    opts?: { finalizeReason?: boolean; correctionEpisode?: number | null; step?: number | null; confirm?: boolean },
  ): Promise<{
    ok: boolean;
    action?: string;
    task_id?: string;
    streak?: number;
    need?: number;
    confirmed?: boolean;
    streak_expires_at_unix_ms?: number;
    pending_reason?: boolean;
    correction_resolved?: boolean;
    stale_correction?: boolean;
    stale_step?: boolean;
    active_step?: number;
    note?: string;
    error?: string;
  }> {
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/human-assist'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action,
          ...(note ? { note } : {}),
          ...(opts?.finalizeReason ? { finalize_reason: true } : {}),
          ...(opts?.correctionEpisode != null ? { correction_episode: opts.correctionEpisode } : {}),
          ...(opts?.step != null ? { step: opts.step } : {}),
        }),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 400 || resp.status === 409 || resp.ok) {
      return JSON.parse(text) as {
        ok: boolean;
        action?: string;
        task_id?: string;
        streak?: number;
        need?: number;
        confirmed?: boolean;
        pending_reason?: boolean;
        correction_resolved?: boolean;
        stale_correction?: boolean;
        note?: string;
        error?: string;
      };
    }
    throw new HttpError(resp.status, text);
  }

  /** Synchronize the browser's active input modal so physical SW2/SW1 can
   * confirm/cancel it while retaining the same submit handlers as mouse clicks.
   * kind='takeover' 是 modal 接管理由弹窗——同一张弹窗映射表，但服务端仍会
   * 放行接管键与轨迹回放遥杆轴（回放调整靠它们）。 */
  async humanDialog(open: boolean, kind?: 'correction' | 'error' | 'complete_reason' | 'takeover' | null, taskId?: string | null): Promise<{ ok: boolean; error?: string }> {
    let resp: Response;
    try {
      resp = await platformFetch(this.url('/human-dialog'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ open, kind: kind ?? null, task_id: taskId ?? undefined }),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 400 || resp.status === 409 || resp.ok) {
      return JSON.parse(text) as { ok: boolean; error?: string };
    }
    throw new HttpError(resp.status, text);
  }

  /** The HUMAN judge's click (watcher_type=human runs): 'complete' = 完成, 'error' = 失败.
   *  The verdict is recorded and STOPS the run — that 联动终止 is the whole flow.
   *  409 (idle / not a human-watcher run) resolves like runControl; the first verdict
   *  wins — repeat clicks answer already=true.
   *  step = 点击时页面显示的活动子步序号（快速连击防复计）：与服务端不一致
   *  的连击回 stale_step=409 幂等丢弃，不重复记账。 */
  async verdict(verdict: 'complete' | 'error', note?: string, step?: number | null,
                correctionEpisode?: number | null, confirm?: boolean): Promise<VerdictReply> {
    const payload: Record<string, unknown> = { verdict };
    if (note) payload.note = note;
    if (step != null) payload.step = step;
    // 纠偏目标点击随带 episode（TOCTOU 陈旧门，与 stale_step 同族）：服务端
    // 对不上权威读数回 stale_correction=409 幂等丢弃，不错位判回原步。
    if (correctionEpisode != null) payload.correction_episode = correctionEpisode;
    if (confirm) payload.confirm = true;
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/verdict'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 409 || resp.ok) {
      return JSON.parse(text) as VerdictReply;
    }
    throw new HttpError(resp.status, text);
  }

  /** 人工判 error 点击瞬间的临时悬停（与纠偏「先停再输入」同语义）：hold = 取消
   *  在飞 chunk、原地保持（面板在弹失败原因框/记第一击前先发本请求，不必等
   *  /verdict 确认）；resume = 放弃判定、恢复运动（原因框「取消」）。影子模式
   *  服务端 409 拒绝，前端本就不该在停机权关闭时调用。400/409 随响应体返回。 */
  async hold(action: 'hold' | 'resume'): Promise<HoldReply> {
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/hold'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 400 || resp.status === 409 || resp.ok) {
      return JSON.parse(text) as HoldReply;
    }
    throw new HttpError(resp.status, text);
  }

  /** 卡片/浏览器的 FunASRNano URL 与会话配置覆盖；地址和紧凑 JSON 分别放
   *  X-Cerebellum-ASR-URL / X-Cerebellum-ASR-Config。 */
  private asrUrlOverride = '';
  private asrConfigOverride: Record<string, string | number> = {};

  setAsrUrlOverride(url: string): void {
    this.asrUrlOverride = url.trim();
  }

  setAsrConfigOverride(config: object): void {
    this.asrConfigOverride = {
      ...(config as Record<string, string | number>),
    };
  }

  private asrHeaders(extra?: Record<string, string>): Record<string, string> {
    return {
      ...extra,
      ...(this.asrUrlOverride
        ? { 'X-Cerebellum-ASR-URL': this.asrUrlOverride }
        : {}),
      ...(Object.keys(this.asrConfigOverride).length
        ? { 'X-Cerebellum-ASR-Config': JSON.stringify(this.asrConfigOverride) }
        : {}),
    };
  }

  /** 人工纠偏弹窗的语音输入（§4.2 ASR 选项）：把录好的音频原样（audio/wav）
   *  POST /asr。**原始录音无条件留存**进 <run>/audio/（与识别解耦，时间轴
   *  按平台墙钟对齐，回放语音轨可播）；retainOnly = 「识别为文字」关着/
   *  地址未配——平台只落盘不调上游，回 {ok:true, retained, audio_file}。
   *  正常模式由平台通过 FunASRNano SDK/typed WebSocket 返回识别文本。业务性失败
   *  （400/413/502/503，如未配置/识别为空）随响应体返回，其余非 2xx 抛 HttpError。 */
  async asrAudio(
    audio: Blob,
    opts?: { retainOnly?: boolean; taskId?: string | null },
  ): Promise<{
    ok: boolean; text?: string; language?: string; error?: string;
    retained?: boolean; audio_file?: string | null;
  }> {
    let resp: Response;
    try {
      resp = await platformFetch(this.url('/asr'), {
        method: 'POST',
        headers: this.asrHeaders({
          'Content-Type': audio.type || 'audio/wav',
          // 录音归属任务显式上送（缺省服务端落活动 run——弹窗只对有活动
          // run 时开，但快照切换竞态下显式戳更稳）。
          ...(opts?.taskId ? { 'X-Task-Id': opts.taskId } : {}),
          ...(opts?.retainOnly ? { 'X-Cerebellum-ASR-Mode': 'retain' } : {}),
        }),
        body: audio,
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.ok || resp.status === 400 || resp.status === 413
        || resp.status === 502 || resp.status === 503) {
      return JSON.parse(text) as {
        ok: boolean; text?: string; language?: string; error?: string;
        retained?: boolean; audio_file?: string | null;
      };
    }
    throw new HttpError(resp.status, text);
  }

  /** Browser SDK 的同源 capabilities 读口。公网实例允许跨域 WSS，但其
   *  /v1/capabilities 无 CORS 头，因此只把这一个小 JSON 经平台代理。 */
  async asrCapabilities(urlOverride?: string): Promise<Record<string, unknown>> {
    const resp = await fetch(this.url('/asr/capabilities'), {
      headers: { ...this.asrHeaders({ Accept: 'application/json' }), ...(urlOverride === undefined ? {} : { 'X-Cerebellum-ASR-URL': urlOverride }) },
    });
    const text = await resp.text();
    if (resp.ok) return JSON.parse(text) as Record<string, unknown>;
    throw new HttpError(resp.status, text);
  }

  /** 旧版平台代理流式接口，保留供兼容调用与后端契约测试。新 WebUI 的实时
   *  PCM 已通过官方浏览器 SDK 直连 FunASR WSS。 */
  async asrStreamStart(): Promise<{ ok: boolean; session?: string; error?: string }> {
    return this.asrPost('/asr/stream/start', null);
  }

  /** 录音窗口边界上送（F5.3）：useVoiceInput 开录/收录各发一次，平台落
   *  asr_markers.jsonl（server 墙钟为主，client_unix_ms 仅参考）。fire-and-
   *  forget：打点失败绝不影响录音/识别主链路。 */
  async asrMarker(
    phase: 'begin' | 'end',
    taskId?: string | null,
  ): Promise<void> {
    try {
      await platformFetch(this.url('/asr/marker'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          phase,
          task_id: taskId ?? undefined,
          client_unix_ms: Date.now(),
        }),
      });
    } catch {
      /* best effort — 标记丢失只影响回放语音轨精度，不影响识别 */
    }
  }

  async asrStreamChunk(
    session: string,
    pcm: ArrayBuffer,
  ): Promise<{ ok: boolean; text?: string; language?: string; final?: boolean; error?: string }> {
    return this.asrPost(`/asr/stream/${encodeURIComponent(session)}`, pcm);
  }

  async asrStreamFinish(
    session: string,
  ): Promise<{ ok: boolean; text?: string; language?: string; final?: boolean; error?: string }> {
    return this.asrPost(`/asr/stream/${encodeURIComponent(session)}/finish`, null);
  }

  async asrStreamCancel(session: string): Promise<void> {
    await this.asrPost(`/asr/stream/${encodeURIComponent(session)}/cancel`, null);
  }

  private async asrPost(path: string, body: ArrayBuffer | null) {
    let resp: Response;
    try {
      resp = await platformFetch(this.url(path), {
        method: 'POST',
        headers: this.asrHeaders({ 'Content-Type': 'application/octet-stream' }),
        ...(body ? { body } : {}),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.ok || [400, 404, 409, 413, 502, 503].includes(resp.status)) {
      return JSON.parse(text) as { ok: boolean; text?: string; language?: string;
        session?: string; final?: boolean; error?: string };
    }
    throw new HttpError(resp.status, text);
  }

  /** Graceful service shutdown (关闭服务): SafeStop first, then the platform and
   *  motion services exit. The container stays down (restart on-failure) until the
   *  host starts it again. */
  shutdown(reason?: string): Promise<ShutdownReply> {
    return fetchJson<ShutdownReply>(this.url('/shutdown'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(reason ? { reason } : {}),
    });
  }

  /** Vendor homing task (关节回零): operation = start | stop | query. Mirrors the
   *  vendor console's 「关节回零」 button (TASK_TYPE_HOMING on the vendor SDK).
   *  Sends {operation} in the JSON body — NOT via runControl, whose {reason} body
   *  would make the platform fall back to the default "query" operation. */
  async jointZero(operation: 'start' | 'stop' | 'query',
                  opts?: { machineId?: string; durationS?: number }): Promise<JointZeroReply> {
    const body: Record<string, unknown> = { operation };
    if (opts?.machineId) body.machine_id = opts.machineId;
    if (opts?.durationS !== undefined) body.duration_s = opts.durationS;
    let resp: Response;
    try {
      resp = await fetchWithTimeout(this.url('/joint_zero'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 409 || resp.ok) {
      return JSON.parse(text) as JointZeroReply;
    }
    throw new HttpError(resp.status, text);
  }

  /** POST /run. 409 (busy) resolves to RunBusy instead of throwing — showing the active task
   *  is part of normal operation. Other non-2xx still throw HttpError. */
  async run(req: RunRequest): Promise<RunReply | RunBusy> {
    let resp: Response;
    try {
      // /run 的机器人预检在满载时可能数秒；给 30s（其余按钮 10s）。
      resp = await fetchWithTimeout(this.url('/run'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...req, output_locale: req.output_locale ?? currentLocale.value }),
      }, 30000);
    } catch (err) {
      throw new Error(`network: ${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await resp.text();
    if (resp.status === 409 || resp.ok) {
      return JSON.parse(text) as RunReply | RunBusy;
    }
    throw new HttpError(resp.status, text);
  }

  /** Latest SAM3 grounding box for the live camera overlay. Resolves null on
   *  404 (grounding off / first cycle not landed yet); other errors throw. */
  async groundingLatest(taskId: string): Promise<GroundingLatest | null> {
    const resp = await fetch(this.url(`/grounding/${encodeURIComponent(taskId)}`));
    if (resp.status === 404) return null;
    const text = await resp.text();
    if (!resp.ok) throw new HttpError(resp.status, text);
    return JSON.parse(text) as GroundingLatest;
  }
}

/** State kept between tail polls: the file byte cursor + the server launch stamp. */
export interface TailState {
  cursor: number;
  generation?: number;
}

export interface TailResult {
  cursor: number;
  /** Text to append (undefined when nothing new / on a restart — never apply on restart). */
  chunk?: string;
  /** Generation to remember for the next poll. */
  generation?: number;
  /** True when the server-side launch stamp CHANGED: the same task_id was re-run, its log
   *  files were truncated+rewritten, and a byte cursor alone cannot see it (the old cursor
   *  may still be < the new size, silently splicing two different runs together). The served
   *  chunk was read at the stale cursor, so it is NOT applied — the caller must reset its
   *  buffered state, adopt `cursor: 0`, and let the next poll re-read the fresh file. */
  restarted: boolean;
}

/** Growing-file cursor helper: interprets a LogTailPayload against the kept state. */
export function applyTail(prev: TailState, tail: LogTailPayload): TailResult {
  if (
    tail.generation != null &&
    prev.generation != null &&
    tail.generation !== prev.generation
  ) {
    return { cursor: 0, generation: tail.generation, restarted: true };
  }
  // null/absent generations adopt nothing (server restarted and lost its launch stamps —
  // the files themselves are untouched; a future same-id run sets a fresh stamp again).
  const generation = tail.generation ?? prev.generation;
  if (tail.missing) {
    // File not created yet — keep polling from wherever we are (task may reuse the id).
    return { cursor: prev.cursor, generation, restarted: false };
  }
  return { cursor: tail.offset, chunk: tail.data === '' ? undefined : tail.data, generation, restarted: false };
}

// ── 旧 Hz ↔ 间隔（秒）换算（跨版本兼容） ──────────────────────────────────────

/** 旧 Hz 值 → 间隔（秒），毫秒位取整（0.5Hz → 2s；0.3Hz → 3.333s）。非正 / 非有限
 *  （坏草稿值，换算即 Infinity/NaN）返回 undefined —— 调用方按「未填写」处理并
 *  丢弃旧键，绝不让它流进数字输入框。 */
export function hzToIntervalS(hz: number | null | undefined): number | undefined {
  if (hz == null || !Number.isFinite(hz) || hz <= 0) return undefined;
  return Math.round(1000 / hz) / 1000;
}

/** /config 解析出的「判定间隔默认」（秒）——预填与清空字段时的提示都必须等于服务
 *  端真正会用的值：/run 会先合并 saved_settings 的平台默认，没有才走 env 链。所以
 *  顺序是 saved 的统一键 → 新服务器 env 默认（judge_interval_s_default）→ saved
 *  的旧 Hz 键（升级前服务器保存过的平台默认，取倒数；升级前服务器的
 *  judge_hz_default 恒存在，故 saved Hz 必须排在它前面）→ 旧 env 默认（倒数）。
 *  都没有 → undefined（表单留空 = 继承服务端 env 链，而不是预填一个硬编码值）。 */
export function judgeIntervalDefaultS(cfg: ConfigPayload | null | undefined): number | undefined {
  const savedInterval = cfg?.saved_settings?.judge_interval_s;
  if (Number.isFinite(savedInterval)) return savedInterval;
  return cfg?.judge_interval_s_default
    ?? hzToIntervalS(cfg?.saved_settings?.judge_hz)
    ?? hzToIntervalS(cfg?.judge_hz_default);
}
