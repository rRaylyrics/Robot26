<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { renderQualityError } from '../simulationQuality';
import { t as tr } from '../i18n';
import VoiceCapture from './VoiceCapture.vue';
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue';
import {
  FALLBACK_WATCHER_SCHEMES,
  type CerebellumClient,
  type ConfigPayload,
  type RunSettings,
  type LinkPromptProfile,
  type InitialFrameMode,
  type System0StatePayload,
  type VlaBackendOption,
  type VlaBackendUpsert,
  type VlaProbeResult,
  type VlaProfileSpec,
  type WatcherBackend,
  type WatcherScheme,
  type WatcherType,
  type TeleopDiagSummary,
  type TeleopTestStatus,
  hzToIntervalS,
  judgeIntervalDefaultS,
} from '../api';
import { followModeLabel, followModeDescription, followUnavailableHint, followWarningText } from '../followMode';
import { system0ExecutionId, system0ExecutionProfile } from '../system0Execution';
import { applyCardDeviceSelection } from '../executionDeviceSelection';
import type { RunControls } from '../controls';
import {
  applyAsrConfigValues,
  asrAutoStopMinMs,
  asrAutoStopRmsThreshold,
  asrAutoStopSilenceMs,
  asrEnabled,
  asrRecognize,
  asrStreaming,
  asrUrl,
  asrUrlNormalized,
  currentFunAsrConfig,
  hydrateAsrFromSettings,
  hydrateAutoStopFromSettings,
} from '../asr';
import { brainSpeechReady } from '../brainSpeech';
import {
  agentDispatch,
  agentInstruction,
  setXrHarnessEnabled,
  startAgentPolling,
  xrHarnessEnabled,
} from '../agentRun';
import { currentEmbeddedBrainSession, probeXrhHealth, resolveXrhChatBaseNow } from '../brainChat';
import {
  hydrateJudgeDialogFromSettings,
  judgeDialogToast,
  judgeVoiceAutoBegin,
  judgeVoiceAutoSend,
} from '../judgeDialogPrefs';
import {
  hydrateTakeoverPrefsFromSettings,
  takeoverDialogToast,
  takeoverVoiceAutoBegin,
  takeoverVoiceAutoSend,
} from '../takeoverPrefs';
import {
  buildMonitorParams,
  hydrateMonitorFromSettings,
  legacyMappedMonitor,
  monitorDefaultForJudge,
  watchRulesHint,
  type MonitorScheme,
} from '../runMonitor';
import { startUiPrefsSync } from '../uiPrefsSync';
import {
  cardAsrConfig,
  normalizeCardTags,
  flattenCardGroups,
  sanitizeCardGroupParams,
  system0CardConfig,
  type TaskCard,
  type TaskCardInstruction,
  type TaskCardPurpose,
  type TaskCardType,
  type TaskCardSummary,
} from '../taskCard';
import CollapsiblePanel from './CollapsiblePanel.vue';
import ActionModelPicker from './ActionModelPicker.vue';
import ActionModelDialog from './ActionModelDialog.vue';
import { actionConnectionLabel, actionModelSources, adaptedConnectionVariant, actionSourceId, compatibleActionBackend } from '../actionModelCatalog';
import IndependentRecordingPanel from './IndependentRecordingPanel.vue';
import type { RecordingMode } from '../api';
import System0Panel from './System0Panel.vue';
import type { System0SaveState } from './System0Panel.vue';
import XrHarnessPanel from './XrHarnessPanel.vue';
import RobotToolsPanel from './RobotToolsPanel.vue';
import TaskCardDialog from './TaskCardDialog.vue';
import TaskCardPickerDialog from './TaskCardPickerDialog.vue';

// RunForm 的纯逻辑（本机判定接入记录 / 节奏与整数带格式化）：见 src/runFormModel.ts
import {
  MONITOR_GOOD_MODEL_KEY,
  MONITOR_GOOD_URL_KEY,
  VLM_GOOD_MODEL_KEY,
  VLM_GOOD_URL_KEY,
  fmtIntervalS,
  intBandInput,
  loadLastGoodVlm,
  rememberGoodMonitorEndpoint,
  rememberGoodVlmEndpoint,
} from '../runFormModel';

const props = defineProps<{
  client: CerebellumClient;
  /** Shared channel: this form registers its run action + state getters so the
   *  运行控制 card (rendered above) can submit through the unified button row. */
  controls: RunControls;
  groundingId?: string | null;
  /** 系统操作人员 ID（HeaderBar 横幅维护）：生成卡片记 created_by；null = 未署名。 */
  operatorId?: string | null;
  /** App-owned System0 snapshot keeps routing/VLA state coherent across panels. */
  system0?: System0StatePayload | null;
  refreshSystem0?: () => Promise<void>;
  busy?: boolean;
  /** Stable settings-center target; keeps the device editor and its draft mounted. */
  deviceSettingsTarget?: string;
  /** Move the same System0 editor into Settings only while that page is visible. */
  deviceSettingsActive?: boolean;
  voiceActive?: boolean;
  taskPanelTarget?: HTMLElement | string;
  runSettingsTarget?: HTMLElement | string;
}>();

const emit = defineEmits<{
  (e: 'started', payload: { taskId: string; started: boolean | null }): void;
  (e: 'conflict', payload: { error: string; activeTaskId: string | null; activeInstruction: string | null }): void;
  (e: 'watcher-changed', watcherType: WatcherType): void;
  (e: 'watcher-scheme-changed', scheme: WatcherScheme): void;
  /** 生成卡片对话框里填写/确认署名后同步全局操作人员 ID（App 广播 + localStorage）。 */
  (e: 'operator', id: string): void;
  /** 「人工辅助」实值变化（预运行联动布局：App 打开即出现「人工控制台」）。 */
  (e: 'assist-changed', on: boolean): void;
  /** System0 is the routing authority for motion, cameras and the compatible VLA. */
  (e: 'system0-changed', state: System0StatePayload): void;
  (e: 'open-settings'): void;
  (e: 'voice-settings'): void;
  (e: 'card-loaded', card: TaskCard, executor: string | null): void;
}>();

const instructionVoiceOpen = ref(false);
watch(() => props.voiceActive, active => { if (active === false) instructionVoiceOpen.value = false; });
/** 表单模式：'single' = 单指令（旧 Task / 仅指令 两选项合并——服务端
 *  effective_instruction = detail or task or instruction，本表单统一发
 *  {task: 主指令, detail?: 当前子步} 的结构化形态，与旧 Task 模式线上行为一致）；
 *  'instruction-list' = §4.2 Plan 队列;
 *  'agent' = 一段话下发给 XR-Harness,执行交由大脑派发(本平台不再重复指挥,
 *  进度只看 Agent 执行通道回执)。选 Agent 先得在『XR-Harness 配置』打开「Agent 联动」——右侧网页嵌入栏只是独立的可视页面。 */
type Mode = 'single' | 'instruction-list' | 'agent';

/** 运动执行方案：'model' = 动作模型驱动机械臂（原「模型运行参数」一整套参数）;
 *  'manual' = 人工遥操——小脑不起运动环(仅 Watcher 链路)。run_mode 字段下线后
 *  路由就单档决定:模型=联合全家桶,人工=仅 Watcher;表单不再发送 run_mode。 */
type ExecutionScheme = 'model' | 'manual';

/** 判定首帧来源档位（类型 InitialFrameMode 见 ../api）。默认 instruction：多步清单里判定最该对比的是「这条指令开始
 *  时」的画面；task 是整条 run 的第一帧（单指令/整场状态对比用）；off 不带参考帧。 */
const INITIAL_FRAME_OPTIONS: Array<{ id: InitialFrameMode; label: string; hint: string }> = [
  {
    id: 'instruction',
    label: '指令首帧',
    hint: '参考本条指令或纠偏开始时的画面。',
  },
  {
    id: 'task',
    label: '任务首帧',
    hint: '全程参考任务开始时的画面。',
  },
  {
    id: 'off',
    label: '不带首帧',
    hint: '仅使用当前相机画面。',
  },
];

/** 老 wire 是布尔（true=带首帧，等价 instruction）；卡片/平台默认读进来统一归一。
 *  别名表与服务端 watcher_registry.normalize_initial_frame 对齐——两边对同一个
 *  历史值必须得出同一档，否则界面显示的档位与实际下发的档位会不一致。 */
function normalizeInitialFrameMode(value: unknown): InitialFrameMode {
  if (value === true || value === 1) return 'instruction';
  if (value === false || value === 0) return 'off';
  const text = String(value ?? '').trim().toLowerCase();
  if (text === 'task' || text === 'run' || text === 'session') return 'task';
  if (text === 'off' || text === 'none' || text === 'no' || text === 'false' || text === '0') return 'off';
  return 'instruction';   // instruction / step / substep / true / on / yes / 未知值
}

interface FormState {
  mode: Mode;
  /** 运动执行方案（见 ExecutionScheme）。 */
  execution_scheme: ExecutionScheme;
  /** 以遥操启动（仅 model 档）：发车即进入已接管——人工遥操驱动机械臂，
   *  模型原地悬停、观测/判定/录制照常；随时「取消接管」交回模型执行。 */
  start_teleop: boolean;
  /** System 0 主从跟随默认。该字段由 System0Panel 的独立端点维护；在这里
   *  保留一个镜像值，便于任务卡把整套执行层配置一并交付。 */
  master_follow: boolean;
  /** 终止连带操作（默认开）：遥操接管/manual 遥操会话随 run 结束时自动关节回零。 */
  home_on_stop: boolean;
  /** 自动关节回零的终局触发条件（可多选）。 */
  home_on_stop_triggers: Array<'complete' | 'error' | 'terminate'>;
  /** Requested Home trajectory duration, in seconds. */
  home_duration_s: number;
  /** 接管第一按进入历史轨迹回放，摇杆左右调整，第二按才正式遥操。 */
  takeover_replay: boolean;
  /** 接管回放游标最高速度（相对原始轨迹节奏），范围 0.2×～8×。 */
  takeover_replay_speed_ratio: number;
  /** 接管理由并行补录入口（默认 true）：仅接管回放调整期间生效——回放调整
   *  时边调边补录理由；与交权/弹窗门控无关（弹窗只由「接管理由必填」触发）。
   *  false = 回放调整期也不弹补录面板。 */
  takeover_parallel_reason: boolean;
  /** 接管理由是否必填（默认 false）——弹窗的唯一触发源：true = 按接管即
   *  悬停弹窗等非空理由，提交才交权（mistake 弹窗同构「先停再输入」）；false =
   *  弹窗根本不触发，点接管直接交权。 */
  takeover_reason_required: boolean;
  /** 「覆盖理由必填」矩阵 · 失败行（默认 false）：true = error 确认后悬停弹窗
   *  等非空说明；false = 确认击直接终局，不弹窗。 */
  error_reason_required: boolean;
  /** 矩阵 · 完成行（默认 false）：true = complete 确认后弹窗等说明；false =
   *  直接终局。 */
  complete_reason_required: boolean;
  /** 矩阵 · 纠偏行（默认 true——唯一必填行）：true = mistake 确认后悬停弹窗等
   *  纠偏指令；false = 不弹窗，确认即记空指令纠偏（无绕行、继续判定原步）。 */
  correction_reason_required: boolean;
  /** 「接管等效判定」（默认 false）：true = 人工接管确认时同记一笔等效判定
   *  （watcher 事件带 triggered_by='takeover' 底稿）；false = 接管只是接管，
   *  回看标识不挂判定。 */
  takeover_judge_equivalent: boolean;
  /** 接管等效判定的目标判定（默认 'mistake'）：complete 完成 / mistake 纠错 /
   *  error 失败；受「Watcher 判定状态圈选」过滤（未圈选目标时不可用）。 */
  takeover_judge_equivalent_state: 'complete' | 'mistake' | 'error';
  /** 判定方式：'vlm' = VLM watcher 自动看图判定；'human' = 人工判定（运行中在「当前任务」
   *  卡片点击 完成/失败，点击即记录 verdict 并联动终止任务）。未来更多 watcher head
   *  在这里扩展，运行时界面随 watcher_type 切换。 */
  watcher_type: WatcherType;
  /** AI 判定时允许人工覆盖完成/mistake/error；人工 watcher 默认始终可操作。 */
  human_assist: boolean;
  /** 归位判断（规则槽位）：Link 勾选 = 规则兜底（触发轮把该轮判定替换为
   *  complete）；规则方案 = 判定来源（必选）。归位判断有自己的判断逻辑
   *  （停留判定时长，2026-09 v2），不再跟随别的方案的判定参数；状态圈选/
   *  理由必填等既有门照旧。标定球心后归位 = 两臂末端落球（v7）。 */
  home_judge: boolean;
  /** 归位停留判定时长（秒；默认 1）：连续停留在归位带内本时长即判 complete——
   *  归位判断自己的判断逻辑（2026-09 v2），慢节奏判定按 ≥2 判持续带内折算。 */
  home_judge_settle_s: number;
  /** 每关节零位容差（度；默认 5；关节零位模式——未标定球心时）。 */
  home_judge_tolerance_deg: number;
  /** 归位球半径（米；默认 0.02；位姿球模式——已标定球心时）。 */
  home_judge_pos_tol_m: number;
  /** 关节归零自动标定（平台行为开关，不是 run 参数）：开 = 每次自研关节
   *  归零到位后自动把当前位姿重标为 home 球心。随「保存为默认」落 settings
   *  即生效（现行值不随 run 发车快照冻结）。 */
  home_judge_auto_calibrate: boolean;
  /** 无运动判失败（2026-10，规则判定方案私有的失败判定规则）：双臂持续无
   *  运动达到「无运动判定时长」的判定轮投失败票（与归位触发同一滑窗确认
   *  通道）。仅规则方案（Link 失败由模型判、人工头人判终局）；需在「判定
   *  状态」勾选「失败」才可勾选本规则（取消勾选由 watch 回落关闭）。 */
  motion_judge: boolean;
  /** 无运动判定时长（秒；默认 10）：持续无运动本时长即判失败——无运动判
   *  失败规则自己的判断逻辑（任一关节累计位移超 1° 记一次运动），0.2s/拍
   *  采样折算看数且 ≥2 判；暂停/悬停/弹窗/接管期间不计时。 */
  motion_judge_timeout_s: number;
  /** 失败转接管（仅自动判定）：模型确认 error 不自动停机，按接管设定转人工
   *  接管——接管前轨迹回放开着就先进回放调整相位等回放操作。complete 照常。 */
  takeover_on_error: boolean;
  /** UI/plugin scheme id. Current server maps link -> watcher_type=vlm. */
  watcher_scheme_id: string;
  /** 自动判定（Link 方案）用哪个判定进程：Guard V4/Shadow 后端已整链移除，
   *  只剩 kimi = 现有 VLM watcher。「影子模式」不是独立后端——它是统一的
   *  enforce_stop（停机权）开关：enforce_stop=false 即影子。 */
  watcher_backend: WatcherBackend;
  /** 方案注册表的完整参数信封。已知字段由表单控件镜像，未知/自定义字段
   * 仍随卡片与 /run 透传，避免导入后只剩 scheme id。 */
  watcher_params: Record<string, unknown>;
  /** Monitor 监视方案（Monitor 方案 2026-09，与判定方式正交的独立监视
   *  通道；中期记忆的唯一棚——旧「中期层」mid_lane/memory 布尔开关已并
   *  入本键，草稿水合按 true→mid_term、false→none 映射）。'none' = 关
   *  （方案缺省 Link 开、规则/人工关）；'mid_term' = 独立监视进程做中
   *  期观察，产出只走邮件（抄送自己 = watcher 判定上下文）。 */
  monitor: MonitorScheme;
  /** 监视规则（textarea 原文，一行一条；命中即发「重要」级邮件，重复
   *  命中按冷却合并）。空 = 只发阶段性汇报，不发规则告警。 */
  watch_rules: string;
  /** 长期记忆两路独立开关（2026-10 重设计，可多选）：通讯 = 大脑权威副本
   *  （小脑只读不判断，默认开）；内置 = Monitor 每 N 段叙述压一封 tier=long
   *  汇报进判定上下文——选了内置就是选择 Monitor 输出的内容（勾选即点亮
   *  监视）。两路都开 = 都加进上下文；都关 = judge 只看当前信息。旧三档键
   *  long_memory_mode 已退役（服务端仍按遗留映射受理）。 */
  long_memory_bridge: boolean;
  long_memory_builtin: boolean;
  /** 观察思考（2026-10 Monitor 思考自成一体）：监视进程自己的叙述思考开关，
   *  恒随 monitor_params 显式布尔下发——服务端不回看判定侧顶层 thinking 键
   *  或部署 env。 */
  monitor_thinking: boolean;
  /** 压缩思考（内置长期档）：Monitor 压缩 tier=long 汇报时开思考；仅内置
   *  开启时随 monitor_params.thinking_long 下发。 */
  monitor_thinking_long: boolean;
  /** 已保存的监视模型来源。空值时按旧配置推断。 */
  monitor_vlm_source: '' | 'brain' | 'independent';
  monitor_vlm_base_url: string;
  monitor_vlm_model: string;
  /** 监视模型密钥：不落盘不记默认（保存默认不收），只随 /run 传输；选 VLM
   *  方案时可随任务卡交付（卡片是显式交付通道）。空 = 服务端 env 兜底。 */
  monitor_vlm_api_key: string;
  instruction: string;
  /** §4.2 Plan 队列：用户逐条输入并提交进队列的子步序列；运行后 watcher 确认
   *  当前步 complete，小脑本地自动推进下一条，不再逐步往返大脑。队列条目在本地
   *  可增删改/调序，提交时整体随 /run 的 instructions[] 下发。 */
  plan_queue: string[];
  /** @deprecated 旧的多行文本清单草稿字段——仅用于迁移（首次加载时拆行进队列）。 */
  instructions_text: string;
  task: string;
  detail: string;
  cycles: number;
  /** VLA 单拍推理硬超时（秒）：compose 注入缺省 3（连接局域网自建 serving 够用）；
   *  自建慢推理主机（推理一拍超过 3s）需按最大单拍时延调大。/config 到达后按
   *  未存键规则用服务端解析链（saved > CEREBELLUM_VLA_TIMEOUT_S → 120）预填。 */
  vla_timeout_s: number;
  recording: boolean;
  recording_mode: RecordingMode;
  /** 录制空窗口四类开关（默认关 = 全录；2026-09 用户定调）：勾选哪类，
   *  收尾包剪集就把该类时间段从录制视频里剪掉；样本/状态/标准 bag 的数据面
   *  照常全录；已执行·已否定的内容明确不算空窗口。层级：录制视频打开时
   *  才显示的子选项。 */
  record_skip_replay_adjust: boolean;
  record_skip_reason_input: boolean;
  record_skip_pause: boolean;
  record_skip_vla_wait: boolean;
  /** 自动上传（用户 2026-09-16 定调，默认关）：收尾自动把标准 bag 上云；
   *  关 = 只人工点上传。保存默认与录制同链（SETTINGS_KEYS 经注册表放行）。 */
  auto_upload: boolean;
  /** 上传目标目录（平台持久默认，settings-only）：OSS 对象 key 前缀，只改
   *  OSS/STS 桶内目录。空串沿用部署配置的 prefix。 */
  upload_prefix: string;
  mid_term_s: number | '';
  /** 观察窗口（秒）：一次观察看多长的录像；大于观察节奏即相邻观察重叠。 */
  window_s: number | '';
  long_term_midterms: number;
  vla_backend: string;
  /** VLM judge-lane thinking for this run（2026-10 车道退役：思考轴只剩 judge，
   *  checkbox 即选择；MASTER `thinking` 字段仍留给 API 调用方）。 */
  thinking_judge: boolean;
  /** thinking 总开关（兼容旧 Watcher；判定 lane 开关仍是当前 UI 的精确选择）。 */
  thinking: boolean;
  /** Judge 判定间隔（秒，每 N 秒判一次）；'' = the server/env chain
   *  (GET /config's judge_interval_s_default)。server 直接 clamp/400。 */
  judge_interval_s: number | '';
  // （confirm_n 兜底键已下线：界面不设值、不发送——服务端仍兼容老 wire/卡片。）
  /** 人工确认次数 [1, 10]：人工判定头点击与人工辅助连击共用；'' = 链路默认（1）。 */
  human_confirm_n: number | '';
  /** Link 滑窗内触发确认次数 [1, 10]；'' = 链路默认（2，confirm_n 兜底）。 */
  link_confirm_n: number | '';
  /** Link 判定滑窗长度（判数）[1, 20]；'' = 链路默认（5）。 */
  link_confirm_window: number | '';
  link_prompt_profile: LinkPromptProfile;
  /** Whether a confirmed watcher verdict really stops the VLA (「watcher 控制 VLA 真实退出」）。
   *  OFF = 仅判定不停机：watcher 照常判定/记录/上报，但不动停止哨兵，VLA 跑满 cycle 预算
   *  才结束（或被手动终止）。Like the thinking lanes, the checkbox IS the choice — the UI
   *  always sends it; only raw API callers omit it (server/env chain). */
  enforce_stop: boolean;
  /** 判定首帧来源（Link 专属）：'instruction' = 每个子步开始时重锁的参考帧
   *  （默认）；'task' = 整条 run 的第一帧，全程不变；'off' = 不带参考帧。
   *  UI 总是发送该选择（与 thinking lanes / enforce_stop 同一约定）。 */
  judge_initial_frame: InitialFrameMode;
  // 接管期间 AI 判定已整链移除：接管就是接管——watcher 接管系相位恒抑制
  // 模型判定，接管期只认人工判断（服务端 /run 显式带键 → 400）。
  /** 判定状态圈选：本次启用哪些判定状态（complete/mistake/error 的子集，至少留
   *  一个）。能力上限 = 判定方案的注册表声明（supported_states）；未启用状态：
   *  自动判定头按「进行中」继续观察、人工页按键置灰、纠错链联动关闭。UI 总是
   *  发送该圈选。 */
  watcher_states: string[];
  /** SAM3 box grounding（可选观测项）：非空 = 每次调用 VLA 前对主相机检测该物体
   *  并记录/画框；检出与否都不影响 VLA 调用。'' = 关。 */
  grounding_prompt: string;
  /** SAM3 置信度阈值（[0.05, 0.95]；0.3 宽松、0.7 严格，server 端 400 兜底）。 */
  grounding_threshold: number;
  /** 允许运行时根据模型握手、RAP 能力及实测延迟自动启用 RTC。 */
  rtc: boolean;
  /** §4.2 纠错（Link 专属）：mistake（做错但可纠偏）确认后用 K3 生成一条短纠偏
   *  指令就地改错，回轨/保底后恢复原步。需要停机权开启；影子模式下只记录。 */
  correction: boolean;
  /** mistake 独立防抖阈值（'' = 服务端默认 2）。 */
  mistake_confirm_n: number | '';
  /** 纠偏指令 cycle 保底预算（'' = 服务端默认 5）。 */
  correction_cycles: number | '';
  /** 每步最大纠偏集数，用尽升级为 error（'' = 服务端默认 3）。 */
  max_corrections_per_step: number | '';
  /** 已保存的判定模型来源。空值时按旧配置推断。 */
  vlm_source: '' | 'brain' | 'independent';
  vlm_base_url: string;
  vlm_model: string;
  vlm_api_key: string;
  /** Wall Brain 十图单次请求超时（秒；'' = 服务端默认 180）；仅该方案发送。 */
  wallbrain_timeout_s: number | '';
}

const STORAGE_KEY = 'xr-cerebellum-web:run-form';
// Watcher VLM 接入的「本地已验证」记录（键与读写见 src/runFormModel.ts）。
const form = reactive<FormState>({
  mode: 'single',
  execution_scheme: 'model',
  start_teleop: false,
  master_follow: false,
  home_on_stop: true,
  home_on_stop_triggers: ['complete', 'error', 'terminate'],
  home_duration_s: 2.0,
  takeover_replay: false,
  takeover_replay_speed_ratio: 3.0,
  takeover_parallel_reason: true,
  takeover_reason_required: false,
  error_reason_required: false,
  complete_reason_required: false,
  correction_reason_required: true,
  takeover_judge_equivalent: false,
  takeover_judge_equivalent_state: 'mistake',
  watcher_type: 'vlm',
  human_assist: true,
  home_judge: false,
  home_judge_settle_s: 1.0,
  home_judge_tolerance_deg: 5.0,
  home_judge_pos_tol_m: 0.02,
  home_judge_auto_calibrate: false,
  motion_judge: false,
  motion_judge_timeout_s: 10.0,
  takeover_on_error: false,
  watcher_scheme_id: 'link',
  watcher_backend: 'kimi',
  watcher_params: {},
  // Monitor 缺省 = 方案缺省（初始判定方式是 Link → 中期观察开）。
  monitor: 'mid_term',
  watch_rules: '',
  long_memory_bridge: true,
  long_memory_builtin: true,
  // Monitor 思考自成一体（2026-10 解耦）：缺省关——服务端不再从判定侧
  // thinking 键/env 继承（依赖旧行为的部署需在监视面板手动开启）。
  monitor_thinking: false,
  monitor_thinking_long: false,
  monitor_vlm_source: '',
  monitor_vlm_base_url: '',
  monitor_vlm_model: '',
  monitor_vlm_api_key: '',
  instruction: '',
  plan_queue: [],
  instructions_text: '',
  task: '',
  detail: '',
  cycles: 50,
  // 与 compose 注入的 CEREBELLUM_VLA_TIMEOUT_S=3 缺省一致；/config 到达后
  // 按未存键规则用服务端 vla_timeout_s_default 覆盖（用户存过的选择永远赢）。
  vla_timeout_s: 3,
  recording: false,
  recording_mode: 'collection',
  record_skip_replay_adjust: false,
  record_skip_reason_input: false,
  record_skip_pause: false,
  record_skip_vla_wait: false,
  auto_upload: false,
  upload_prefix: '',
  mid_term_s: 10,
  window_s: 15,
  long_term_midterms: 3,
  vla_backend: 'default-vla',
  // Fallback default matching the shipped compose env (judge off); the
  // /config fetch below overwrites it with the server's RESOLVED default — but
  // only when the user never persisted a choice.
  thinking_judge: false,
  thinking: false,
  judge_interval_s: '',
  human_confirm_n: '',
  link_confirm_n: '',
  link_confirm_window: '',
  link_prompt_profile: 'evidence_review',
  // Fallback default matching the shipped compose env (enforcement ON); the /config fetch
  // below overwrites it with the server's RESOLVED default — but only when the user never
  // persisted a choice.
  enforce_stop: true,
  // Fallback default matching the shipped compose env (initial-frame comparison ON);
  // /config 到达后按同一规则覆盖（用户自己存过的选择永远赢）。
  judge_initial_frame: 'instruction',
  // 判定状态圈选缺省 = 全三态；能力收窄（切方案）时由 watcher 剔除。
  watcher_states: ['complete', 'mistake', 'error'],
  grounding_prompt: '',
  grounding_threshold: 0.5,
  // RTC 重叠推理默认 OFF（未声明 RTC 的后端被服务端忽略）；/config 到达后按
  // 未存键规则覆盖。
  rtc: false,
  // §4.2 纠错默认：watcher 链默认 OFF（/config 到达后按未存键规则覆盖）。
  correction: false,
  mistake_confirm_n: '',
  correction_cycles: '',
  max_corrections_per_step: '',
  vlm_source: '',
  vlm_base_url: '',
  vlm_model: '',
  vlm_api_key: '',
  wallbrain_timeout_s: '',
});

// Keys the user persisted a choice for — the /config thinking-default prefill must NOT
// overwrite these (their last pick wins over server defaults).
const storedKeys = new Set<string>();
const LONG_MEMORY_KEYS = ['long_memory_bridge', 'long_memory_builtin'] as const;
type LongMemoryKey = (typeof LONG_MEMORY_KEYS)[number];
const longMemoryDraftChoices = new Set<LongMemoryKey>();

// /config 是异步加载的。用户可能在它返回前就动 Monitor/长期记忆；
// 一旦手动操作过，后到的服务端默认不得覆盖本次选择（Monitor 与两路长期
// 开关共用一个 touched 门，与旧 mid_lane 时代同规）。
const memoryLaneTouched = ref(false);

const monitorLongMemory = computed({
  get: () => form.monitor === 'mid_term' && form.long_memory_builtin,
  set: (enabled: boolean) => {
    form.long_memory_builtin = enabled;
    if (enabled) form.monitor = 'mid_term';
  },
});

onMounted(() => {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) {
      // 升级前的草稿可能还带旧 Hz 键（judge_hz）——载入后统一迁移成间隔（秒）。
      const parsed = JSON.parse(raw) as Partial<FormState> & {
        memory?: boolean;
        mid_lane?: boolean;
        long_lane?: boolean;
        long_memory_mode?: string;
        long_memory_choices?: Partial<Record<LongMemoryKey, boolean>>;
        judge_hz?: number;
      };
      if (parsed.watcher_scheme_id === 'wallbrain_choice') {
        parsed.watcher_scheme_id = 'link';
        parsed.link_prompt_profile = 'p12a_choice';
        if (parsed.vlm_base_url?.trim() || parsed.vlm_model?.trim()) parsed.vlm_source = 'independent';
      }
      // Older drafts stored the entire form, including inherited memory defaults.
      // Only explicit browser choices may override current platform defaults.
      for (const key of LONG_MEMORY_KEYS) {
        delete parsed[key];
        const choice = parsed.long_memory_choices?.[key];
        if (typeof choice === 'boolean') {
          parsed[key] = choice;
          longMemoryDraftChoices.add(key);
        }
      }
      delete parsed.long_memory_choices;
      Object.keys(parsed).forEach((k) => storedKeys.add(k));
      Object.assign(form, parsed);
      // 草稿里存的可能是旧布尔（true=带首帧）——归一成三档之一，否则按钮一个都
      // 不亮（布尔不等于任何档位字符串），而且会被原样写回 /run。
      form.judge_initial_frame = normalizeInitialFrameMode(form.judge_initial_frame);
      // brain_url/brain_id 曾由旧版表单保存；回邮目标现在由大脑调用代码按运行时
      // mailbox 自动注入，清掉浏览器草稿中的退役字段，避免它们被再次写回 localStorage。
      // Guard 判定头（guard_v4/guard_shadow）已整链移除：guard_uri / input_interval_s
      // （含旧 input_hz）/ guard_confirm_n 同属退役字段，一并清掉。
      for (const retiredKey of [
        'brain_url', 'brain_id',
        'guard_uri', 'input_interval_s', 'input_hz', 'guard_confirm_n',
      ]) {
        delete (form as unknown as Record<string, unknown>)[retiredKey];
        storedKeys.delete(retiredKey);
      }
      // 草稿迁移：Guard V4/Shadow 后端已整链移除——旧草稿残留的 guard 后端值
      // 一律回落 kimi（否则原样发送会被服务端 400 拒绝）。
      if (form.watcher_backend !== 'kimi') form.watcher_backend = 'kimi';
      // 草稿迁移：三档 long_memory_mode → 两路独立开关（2026-10 重设计）。
      // bridge→通讯、builtin→内置、off→全关（与服务端遗留映射同序）；坏值
      // 档按旧默认通讯落地。旧布尔 long_lane 单键在旧链上是静默无操作（旧
      // 默认即桥）——不迁移，直接丢弃。两路新键已存过草稿 = 新草稿，三档
      // 键即便残留也不覆盖（迁移只在两路新键都缺席时介入）。
      if (parsed.long_memory_bridge === undefined && parsed.long_memory_builtin === undefined
          && parsed.long_memory_mode !== undefined) {
        const legacyMode = parsed.long_memory_mode;
        form.long_memory_bridge = legacyMode === 'bridge' || !(['builtin', 'off'] as const).includes(legacyMode as 'builtin' | 'off');
        form.long_memory_builtin = legacyMode === 'builtin';
        for (const key of LONG_MEMORY_KEYS) {
          storedKeys.add(key);
          longMemoryDraftChoices.add(key);
        }
      } else {
        // 坏值归一：草稿被手改坏（非布尔）按默认档（通讯开、内置关）落地。
        form.long_memory_bridge = form.long_memory_bridge === true;
        form.long_memory_builtin = form.long_memory_builtin === true;
      }
      delete (form as unknown as Record<string, unknown>).long_lane;
      delete (form as unknown as Record<string, unknown>).long_memory_mode;
      storedKeys.delete('long_lane');
      storedKeys.delete('long_memory_mode');
      // 回放速度的旧内建默认是 2×。把仅存在于浏览器草稿里的旧默认迁移到
      // 新的 3×；同时清掉 storedKeys，让异步加载的服务端显式保存值仍能覆盖它。
      // 用户随后再次手动填写的数值不会走这里，因此不会被反复改写。
      if (Number(parsed.takeover_replay_speed_ratio) === 2) {
        form.takeover_replay_speed_ratio = 3.0;
        storedKeys.delete('takeover_replay_speed_ratio');
      }
      // JSON.stringify 把 Infinity/NaN 落盘成 null：数字间隔字段的 null 按「未填写」
      // 处理，并视同该键从未存过——否则 null 溜进 Number() 变 0、被钳到最小档
      // （10 次/秒），且下面的 '' 守卫认不出它，迁移/预填都不会再介入。
      for (const key of [
        'judge_interval_s',
        'human_confirm_n', 'link_confirm_n', 'link_confirm_window',
      ] as const) {
        if (form[key] == null) {
          form[key] = '';
          storedKeys.delete(key);
        }
      }
      if (!['goal_check', 'evidence_review', 'p12a_choice'].includes(form.link_prompt_profile)) {
        form.link_prompt_profile = 'evidence_review';
        storedKeys.delete('link_prompt_profile');
      }
      // 草稿迁移：旧 Task / 仅指令 两选项合并为一个「单指令」表单——task-detail
      // 草稿的主文本从 task 移入 instruction（detail 原样保留）；instruction 草稿
      // 只剩 mode 名变化。task 字段仍保留（Plan 队列模式用作总目标），不清空。
      const legacyMode = (parsed as { mode?: string }).mode;
      if (legacyMode === 'task-detail' || legacyMode === 'instruction') {
        if (legacyMode === 'task-detail' && !form.instruction.trim() && form.task.trim()) {
          form.instruction = form.task;
        }
        form.mode = 'single';
      }
      // 草稿迁移：Agent 档入口已下架（三档按钮不可见）——历史草稿里存过的
      // agent 档折回单指令，避免落进一个没有任何按钮点亮的档位。
      if (form.mode === 'agent') form.mode = 'single';
      // 草稿迁移（Monitor 方案 2026-09）：中期记忆唯一棚从 mid_lane/memory
      // 布尔键迁为 monitor——true→mid_term、false→none（新 monitor 键严肃
      // 值优先；旧键迁入后从表单清掉，监视为唯一棚，不再随草稿回写）。
      const draftMonitor = legacyMappedMonitor(parsed);
      if (draftMonitor !== undefined) {
        form.monitor = draftMonitor;
        storedKeys.add('monitor');
      }
      for (const legacyLaneKey of ['mid_lane', 'memory'] as const) {
        delete (form as unknown as Record<string, unknown>)[legacyLaneKey];
        storedKeys.delete(legacyLaneKey);
      }
      // monitor 坏值归位（老手工改坏的草稿）：按当前判定方式的方案缺省。
      if (form.monitor !== 'none' && form.monitor !== 'mid_term') {
        form.monitor = monitorDefaultForJudge(judgeChoice.value);
      }
      // 草稿迁移（Monitor 思考自成一体 2026-10）：旧 thinking_mid 键（原为
      // 死车道开关、后经 monitor_params 透传）改落「观察思考」；旧
      // thinking_long 是死键，不迁移。
      const legacyThinkingMid = (parsed as Record<string, unknown>).thinking_mid;
      if (typeof legacyThinkingMid === 'boolean') {
        form.monitor_thinking = legacyThinkingMid;
        storedKeys.add('monitor_thinking');
      }
      // 草稿迁移：旧 Hz 键 → 「每 N 秒判一次」（覆盖仅当新键没有值）。迁移写入的值
      // 必须同步标进 storedKeys——否则 /config 默认预填 / saved_settings 会把它当
      // 空位覆盖，400ms 后的草稿回写就把用户的选择永久冲掉。坏值（0/负/非有限，
      // 换算即 Infinity/NaN）不迁移，旧键直接丢弃、不随草稿回写。
      const legacyJudgeS = hzToIntervalS(parsed.judge_hz);
      if (legacyJudgeS !== undefined && form.judge_interval_s === '') {
        form.judge_interval_s = legacyJudgeS;
        storedKeys.add('judge_interval_s');
      }
      delete (form as unknown as Record<string, unknown>).judge_hz;
      // 草稿规范化(run_mode 字段已下线):旧草稿残留的 watcher/vla 运行档一律遗弃,
      // 只剩「motion/manual」方案一档管全场。
      if ((parsed as { run_mode?: string }).run_mode === 'watcher') {
        form.execution_scheme = 'manual';
      }
    }
  } catch {
    // ignore malformed storage
  }
  // 本机「上次成功运行」的判定模型接入自动带出：草稿里没填的字段从记录补齐——
  // 填一次、跑一次，之后每次打开都能直接用。补齐视同用户存过的选择
  // （storedKeys），/config 与 saved_settings 的默认预填不覆盖。
  if (!storedKeys.has('vlm_base_url')) {
    const good = loadLastGoodVlm(VLM_GOOD_URL_KEY);
    if (good) {
      form.vlm_base_url = good;
      storedKeys.add('vlm_base_url');
    }
  }
  if (!storedKeys.has('vlm_model')) {
    const good = loadLastGoodVlm(VLM_GOOD_MODEL_KEY);
    if (good) {
      form.vlm_model = good;
      storedKeys.add('vlm_model');
    }
  }
  // 监视模型接入同款带出（独立记录键，与判定解耦不共用）；密钥不记（同判定的
  // vlm_api_key 纪律——密钥只随本机草稿走，不进「上次成功」记录之外的通道）。
  if (!storedKeys.has('monitor_vlm_base_url')) {
    const good = loadLastGoodVlm(MONITOR_GOOD_URL_KEY);
    if (good) {
      form.monitor_vlm_base_url = good;
      storedKeys.add('monitor_vlm_base_url');
    }
  }
  if (!storedKeys.has('monitor_vlm_model')) {
    const good = loadLastGoodVlm(MONITOR_GOOD_MODEL_KEY);
    if (good) {
      form.monitor_vlm_model = good;
      storedKeys.add('monitor_vlm_model');
    }
  }
});

/** Persist the current form as THIS browser's last-input draft (per-user local cache,
 *  keyed to the browser's localStorage — each operator keeps their own). The API key is
 *  never persisted; it is sent per-run only. */
function persistLocalDraft() {
  try {
    const { vlm_api_key: _judgeKey, monitor_vlm_api_key: _monitorKey,
      long_memory_bridge: _brainMemory, long_memory_builtin: _monitorMemory, ...draft } = form;
    const long_memory_choices = Object.fromEntries(
      [...longMemoryDraftChoices].map((key) => [key, form[key]]));
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ ...draft, long_memory_choices }));
    Object.keys(draft).forEach((key) => storedKeys.add(key));
  } catch {
    // storage unavailable — ignore
  }
}

function rememberLongMemoryChoice(key: LongMemoryKey): void {
  memoryLaneTouched.value = true;
  longMemoryDraftChoices.add(key);
  storedKeys.add(key);
  persistLocalDraft();
}

/* ── 遥操设置栏的机配开关（2026-10 从 System0 执行层挪来）────────────────────
 * 主从跟随与夹爪方向反转是操作员上手时的选择，和接管那组放在同一栏一起提交；
 * 但它们不是 /settings 字段：主从跟随走独立端点 /master_follow，夹爪方向随
 * saveSystem0 落盘。能支持什么由所选主/从机的 teleop_features 决定（老服务端
 * 回退 selected_profile 的旧旗标），不支持时开关置灰并说明原因。 */
const teleopFeatures = computed(() => props.system0?.teleop_features ?? null);
const masterInputModes = computed(() => teleopFeatures.value?.master_input_modes ?? null);
const teleopModeDraft = ref(props.system0?.teleop_settings?.input_mode ?? 'handles');
const teleopRoleDraft = ref(props.system0?.teleop_settings?.input_role ?? 'master');
const teleopInputSaving = ref(false);
const teleopInputError = ref('');
let teleopInputTimer: number | undefined;
let teleopInputPending = false;
watch(() => props.system0?.teleop_settings, (next) => {
  if (!next) return;
  teleopModeDraft.value = next.input_mode;
  teleopRoleDraft.value = next.input_role;
}, { immediate: true });
/** 下拉一改就自动落盘；允许快速连改时只保存最后一次。 */
function scheduleTeleopInputSave(): void {
  if (teleopInputTimer !== undefined) window.clearTimeout(teleopInputTimer);
  teleopInputTimer = window.setTimeout(() => {
    teleopInputTimer = undefined;
    void saveTeleopInputSettings();
  }, 250);
}
// 所选主端换了能力（例如从手柄主臂切到 Mac 虚拟主臂）时，已落盘的
// input_mode 可能已不被支持；自动落到该机默认的可用输入方式，避免下拉显示
// 一个禁用项、后端继续用旧模式。
watch(masterInputModes, (modes) => {
  if (!modes) return;
  const allowed: Record<string, boolean> = {
    handles: !!modes.handles,
    pose_source: !!modes.pose_source,
    joint_source: !!modes.joint_source,
  };
  if (allowed[teleopModeDraft.value]) return;
  const fallback = (modes.default && allowed[modes.default] ? modes.default
    : Object.entries(allowed).find(([, value]) => value)?.[0]) || 'handles';
  if (fallback !== teleopModeDraft.value) {
    teleopModeDraft.value = fallback;
    scheduleTeleopInputSave();
  }
}, { immediate: true });

async function saveTeleopInputSettings(): Promise<void> {
  const current = props.system0?.teleop_settings;
  if (current && teleopModeDraft.value === current.input_mode
      && teleopRoleDraft.value === current.input_role) return;
  if (teleopInputSaving.value) {
    teleopInputPending = true;
    return;
  }
  teleopInputSaving.value = true;
  teleopInputError.value = '';
  try {
    const next = await props.client.saveTeleopSettings(teleopModeDraft.value, teleopRoleDraft.value);
    emit('system0-changed', next);
  } catch (err) {
    teleopInputError.value = err instanceof Error ? err.message : String(err);
  } finally {
    teleopInputSaving.value = false;
    if (teleopInputPending) {
      teleopInputPending = false;
      scheduleTeleopInputSave();
    }
  }
}
const masterInputNote = computed(() => {
  const modes = masterInputModes.value;
  if (!modes) return '';
  const available = [
    modes.handles ? tr('手引导/手柄') : '',
    modes.pose_source ? tr('臂姿态源') : '',
    modes.joint_source ? tr('臂关节源') : '',
  ].filter(Boolean);
  const defaultLabel = { handles: tr('手引导'), pose_source: tr('臂姿态源'), joint_source: tr('臂关节源') }[modes.default ?? ''] || tr('未选择');
  return available.length ? tr('可用：{0}；默认：{1}', { '0': available.join(' / '), '1': defaultLabel }) : tr('该机没有可用的主端输入能力');
});
const followSupported = computed(() => teleopFeatures.value
  ? teleopFeatures.value.master_follow
  : Boolean(props.system0?.selected_profile.master_follow_available));
const gripperSupported = computed(() => teleopFeatures.value
  ? teleopFeatures.value.gripper_reverse
  : Boolean(props.system0?.selected_profile.teleop_available));
/** 主从跟随实际路径（native / platform_pose / platform_joint）：数据面已给，
 *  这里只做展示；老服务端没有 mode 字段时为空串。 */
const followMode = computed(() => teleopFeatures.value?.master_follow_mode ?? null);
const followModeText = computed(() => followModeLabel(followMode.value));
const followModeNote = computed(() => followModeDescription(followMode.value));
const followMissingText = computed(() => followUnavailableHint(teleopFeatures.value));
const followWarning = computed(() => followWarningText(teleopFeatures.value));

/** 已落盘的主从跟随（null = 老服务端无此键，开关按关显示但不写）。 */
const followSaved = ref<boolean | null>(form.master_follow);
const followDraft = ref<boolean | null>(form.master_follow);
const followSavedLoaded = ref(false);
// 从端不支持主从跟随（例如 RoboDojo 仿真只接受直接动作）时，别让上一次
// 桌面机留下的 true 跟着 /run 发下去——否则平台会去规划一条主臂跟随轨迹，
// 最终在 RAP 端报 unknown capability。切到支持跟随的从端后由操作员重新打开。
watch(() => props.system0, (state) => {
  if (!state) return;
  if (!followSupported.value && followDraft.value !== false) {
    followDraft.value = false;
    form.master_follow = false;
  }
}, { immediate: true });
/** 已落盘的夹爪方向（默认关闭：主臂扣下 = 从臂闭合）。 */
const gripperSaved = ref(false);
const gripperDraft = ref(false);
const teleopSaving = ref(false);
const teleopSavedFlash = ref(false);
const teleopSaveError = ref<string | null>(null);

const teleopDirty = computed(() => {
  const gripperNow = Boolean(props.system0?.gripper_reverse);
  return gripperDraft.value !== gripperNow
    || (followDraft.value !== null && followDraft.value !== followSaved.value)
    || takeoverSignature.value !== takeoverSaved.value;
});

/** 面板首次拿到机配时把夹爪草稿对齐服务端；之后由 props.system0 的变化驱动
 *  （卡片导入、System0 执行层保存都会替换这棵树）。 */
watch(() => props.system0?.gripper_reverse, (next) => {
  gripperSaved.value = Boolean(next);
  gripperDraft.value = Boolean(next);
}, { immediate: true });

/** 跟随默认只在首轮读一次：本表单保存设置/点运行都会重写这枚平台默认，
 *  每轮轮询都回读会让开关的草稿被自己的保存结果反复覆盖。 */
onMounted(() => {
  void (async () => {
    try {
      const saved = await props.client.settings();
      followSaved.value = Boolean(saved.settings.master_follow ?? false);
    } catch {
      followSaved.value = null;  // 读不到默认时开关按关显示但不写
    } finally {
      followDraft.value = followSaved.value;
      followSavedLoaded.value = true;
    }
  })();
});

function scheduleTeleopAutoSave(): void {
  form.master_follow = followDraft.value ?? false;
  persistLocalDraft();
}

/** Device configuration is deliberately separate from the next-run draft. */
async function saveTeleopSettings(): Promise<void> {
  const state = props.system0;
  if (!state || props.busy || sending.value || teleopSaving.value) return;
  teleopSaving.value = true;
  teleopSaveError.value = null;
  try {
    const next = await props.client.saveSystem0(state.selected, gripperDraft.value);
    emit('system0-changed', next);
    teleopSavedFlash.value = true;
  } catch (err) {
    teleopSaveError.value = err instanceof Error ? err.message : String(err);
  } finally {
    teleopSaving.value = false;
  }
}


/** 折叠摘要：一栏说清操作员上手时会走哪条路。 */
const teleopSettingsSummary = computed(() => {
  const parts = [followDraft.value ? tr('主从跟随') : tr('跟随关')];
  if (gripperDraft.value) parts.push(tr('夹爪反转'));
  if (!takeoverCapable.value) parts.push(tr('无接管（人工）'));
  else if (form.takeover_reason_required) {
    parts.push(tr('接管弹窗必填理由{0}{1}', { '0': takeoverDialogToast.value ? tr('·浮窗') : tr('·整页'), '1': takeoverVoiceAutoSend.value ? tr('·自动发') : '' }));
  } else if (form.takeover_replay && form.takeover_parallel_reason) {
    parts.push(tr('接管不弹窗·回放期可补录{0}', { '0': takeoverVoiceAutoSend.value ? tr('·自动发') : '' }));
  } else {
    parts.push(form.takeover_replay ? tr('接管回放 {0}×', { '0': replaySpeedRatioSend.value }) : tr('直接接管'));
  }
  return parts.join(' · ');
});

/** 表单的「指令字段 + Plan 队列步骤」同步到平台托管账本(GET /plan-draft):
 *  大脑/Agent 据此回答「页面上现在填了什么」。托管失败静默——本机 localStorage
 *  草稿照旧可用,平台侧只是读到旧值;不弹错打扰操作。 */
function syncPlanDraft() {
  // Agent 档:文本是下发给大脑的(不属于任务参数草稿),且服务端 mode 白名单
  // 只有 single/instruction-list——跳过不写。
  const draftMode = form.mode;
  if (draftMode === 'agent') return;
  void props.client
    .savePlanDraft({
      mode: draftMode,
      task: form.task,
      instruction: form.instruction,
      detail: form.detail,
      steps: form.plan_queue.slice(),
    })
    .then((r) => {
      // 版本接力:记本机最近一次成功写入的时间戳;轮询时只在服务端更新于它
      // 之后(=大脑/其他端写入了新草稿)才采纳,避免自己的回写又被当成外部改动。
      if (r && typeof r.draft?.updated_at_unix_ms === 'number') {
        draftBaselineMs.value = r.draft.updated_at_unix_ms;
      }
    })
    .catch(() => {
      /* 平台托管不可达/拒绝时静默降级,本机 localStorage 草稿不受影响 */
    });
}

/** ── 大脑/Agent 写回的实时回显(每 3s 轮询 /ui-config)──────────────────────
 *  两类写回边界不同:
 *  - 草稿字段(指令/Plan 队列):updated_at 晚于本机最近写入才整体采纳——大脑对
 *    账本就是权威;操作员随后继续在页面编辑会再次覆盖服务端(防抖即同步)。
 *  - 平台默认开关:只采纳「本机未存过意见(storedKeys 不含)且值真有变化」的
 *    键,与挂载水合同一纪律——操作员显式动过的开关永不被远程覆盖,大脑动它
 *    也动的是平台默认语义而不是用户的选择。 */
const draftBaselineMs = ref(0);
const lastKnownSettings = shallowRef<Record<string, unknown>>({});

function coerceLiveSetting(key: string, value: unknown): boolean | number | string | undefined {
  const current = (form as unknown as Record<string, unknown>)[key];
  if (value === undefined || value === null || Array.isArray(value)) return undefined; // 数组键(如 watcher_states)不接管
  if (typeof current === 'boolean') return typeof value === 'boolean' ? value : undefined;
  if (typeof current === 'number' || (current === '' && typeof value === 'number')) {
    return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
  }
  if (typeof current === 'string' && typeof value === 'string') return value;
  return undefined;
}

async function liveApplyServerWrites() {
  if (document.hidden) return; // 合盖/切页不轮询,省电也避免回到页面时抖一下
  let reply;
  try {
    reply = await props.client.uiConfig();
  } catch {
    return; // 平台不可达:静默,本机表单不受影响
  }
  // 1) 任务提交草稿(指令字段/Plan 队列):大脑写的新版即权威。
  const draft = reply.plan_draft;
  // Agent 档正在下发对话,草稿采纳会顶掉表单模式——agent 期间不采纳外部草稿。
  if (draft && form.mode !== 'agent' && typeof draft.updated_at_unix_ms === 'number' && draft.updated_at_unix_ms > draftBaselineMs.value) {
    const sameContent = form.mode === draft.mode
      && form.task === draft.task
      && form.instruction === draft.instruction
      && form.detail === draft.detail
      && form.plan_queue.length === draft.steps.length
      && form.plan_queue.every((line, i) => line === draft.steps[i]);
    if (!sameContent) {
      form.mode = draft.mode;
      form.task = draft.task;
      form.instruction = draft.instruction;
      form.detail = draft.detail;
      form.plan_queue.splice(0, form.plan_queue.length, ...draft.steps);
    }
    draftBaselineMs.value = draft.updated_at_unix_ms;
  }
  // 2) 平台默认开关:仅未存过意见的键 + 确有变化,类型不一致(草稿语义歧义)跳过。
  const nextSettings = reply.settings ?? {};
  hydrateMonitorSavedSecret(nextSettings);
  const prevSettings = lastKnownSettings.value;
  for (const [savedKey, nextValue] of Object.entries(nextSettings)) {
    const key = savedKey === 'watcher_scheme' ? 'watcher_scheme_id' : savedKey;
    if (!(key in form) || storedKeys.has(key)) continue;
    const prevValue = prevSettings[savedKey];
    if (prevValue !== undefined && JSON.stringify(prevValue) === JSON.stringify(nextValue)) continue;
    const coerced = coerceLiveSetting(key, nextValue);
    if (coerced === undefined) continue;
    (form as unknown as Record<string, unknown>)[key] = coerced;
  }
  lastKnownSettings.value = nextSettings;
  // 外部把默认改了（大脑写回 / 另一台同账号浏览器）：基准跟过去，别把这次
  // 远程改动记成「操作员有未保存改动」。
  if (platformSaveState.value === 'idle') refreshPlatformBaseline();

}

let livePollTimer: number | undefined;
onMounted(() => {
  livePollTimer = window.setInterval(() => void liveApplyServerWrites(), 3000);
  // 纯 WebUI 偏好键（localStorage 你选的值）影子同步进平台托管账本——
  // 「页面上这个开关现在是什么」Agent 从此读得到；平台只托管不回推。
  startUiPrefsSync(props.client);
});
onBeforeUnmount(() => {
  if (livePollTimer !== undefined) window.clearInterval(livePollTimer);
});

// Auto-remember every form edit (debounced) so the next visit — even without
// submitting or saving defaults — starts from this user's last input. 同一份
// 防抖里把指令字段草稿同步到平台托管,大脑随时可读「页面现在填了什么」。
let draftTimer: number | undefined;
// ── Agent 公告回灌（2026-10-27）：MCP 改了平台设置，页面上的草稿要跟着走 ──
// 现场：Agent 用 platform_write 把「录制视频」关掉，后端真生效了，但页面开关还
// 亮着——因为页面显示的是本机草稿。只弹吐司不够，**草稿本身也要同步成新值**，
// 否则操作员仍然会以为没生效（或者更糟：下次点「运行」把旧值又写回去）。
// 只回灌「本表单确实有对应字段」的键，遇到不认识的路径就交给吐司说明。
const AGENT_SETTING_FIELDS: ReadonlySet<string> = new Set([
  'recording', 'recording_mode', 'auto_upload', 'record_skip_replay_adjust', 'record_skip_reason_input',
  'record_skip_pause', 'record_skip_vla_wait', 'upload_prefix', 'cycles', 'vla_backend',
  'vla_timeout_s', 'execution_scheme', 'start_teleop', 'master_follow', 'rtc',
  'home_on_stop', 'home_on_stop_triggers', 'home_duration_s',
  'watcher_type', 'watcher_scheme', 'watcher_backend', 'watcher_states',
  'human_assist', 'enforce_stop', 'judge_initial_frame', 'judge_interval_s',
  'correction', 'mistake_confirm_n', 'correction_cycles', 'max_corrections_per_step',
  'home_judge', 'home_judge_settle_s', 'home_judge_tolerance_deg',
  'home_judge_pos_tol_m', 'home_judge_auto_calibrate', 'motion_judge',
  'motion_judge_timeout_s', 'takeover_on_error', 'takeover_replay',
  'takeover_replay_speed_ratio', 'takeover_reason_required', 'error_reason_required',
  'complete_reason_required', 'correction_reason_required', 'takeover_judge_equivalent',
  'takeover_judge_equivalent_state', 'long_memory_bridge', 'long_memory_builtin',
  'monitor', 'mid_term_s', 'vlm_base_url', 'vlm_model', 'monitor_vlm_base_url',
  'monitor_vlm_model', 'thinking', 'thinking_judge',
]);

/** 草稿是否跟随平台（settings_follow_live）；null/缺省按「跟随」算（新默认）。 */
const followLiveSetting = ref<boolean | null>(null);

watch(followLiveSetting, (value) => {
  // 开关切到「草稿优先」时给个可见的一次性确认；切回「实时联动」立刻对齐一次。
  if (value === true) void alignDraftWithPlatform();
});

/** 拉平台当前 settings 并把本机能映射的键写进草稿（实时联动模式用）。 */
async function alignDraftWithPlatform(): Promise<void> {
  try {
    const payload = await props.client.settings();
    const saved = (payload.settings ?? {}) as Record<string, unknown>;
    hydrateMonitorSavedSecret(saved);
    for (const key of AGENT_SETTING_FIELDS) {
      if (key in saved && saved[key] !== null && saved[key] !== undefined) {
        applyAgentSetting(`settings.${key}`, saved[key]);
      }
    }
  } catch {
    // 拉不到就不对齐，保留本机草稿
  }
}

/** 把一条 `settings.<key>` 公告回灌进本机草稿。返回是否真的应用了。
 *
 *  **只有在「实时联动」开着时才动草稿**（2026-10-27 用户定调）：关掉开关 = 本机
 *  草稿优先，Agent 的改动只弹提示、不覆盖操作员正在填的表单。 */
function applyAgentSetting(path: string, value: unknown): boolean {
  // null = 还没拉到平台设置，按默认「跟随」处理（新装环境就是跟随）
  if (followLiveSetting.value === false) return false;
  if (!path.startsWith('settings.')) return false;
  const key = path.slice('settings.'.length);
  if (!AGENT_SETTING_FIELDS.has(key)) return false;
  const target = form as unknown as Record<string, unknown>;
  if (!(key in target)) return false;
  try {
    target[key] = value as never;
    // 回灌的值就是平台新默认，等价于「用户选过」——标进 storedKeys，避免随后
    // 到达的 /config 旧默认再把它盖回去。
    storedKeys.add(key);
    persistLocalDraft();
    return true;
  } catch {
    return false;
  }
}

defineExpose({
  openActionSetup: async () => {
    actionSettingsPanel.value?.setExpanded(true);
    await nextTick();
    openActionPicker();
  },
  applyAgentSetting,
  setFollowLive: (value: boolean | null) => { followLiveSetting.value = value; },
  taskSettings: () => buildConfigGroups().filter(group => group.title !== 'System0执行层')
    .map(group => ({
      panel: group.panel ?? group.title,
      params: {
        ...group.params,
        ...(group.title === 'Action 方案' && {
          start_teleop: form.execution_scheme === 'model' && form.start_teleop, auto_upload: form.auto_upload,
        }),
      },
    })),
  taskSettingsError: () => runSettingsError.value,
  actionSetupStatus: () => ({
    manual: form.execution_scheme === 'manual',
    vlaId: selectedVlaOption.value?.id,
    compatible: actionCompatibilityError.value === null,
  }),
  workspaceInstruction: () => cardInstructionBlock.value,
  workspaceValidation: () => validationMessage.value,
  loadWorkspaceCard: (card: TaskCard) => applyCardToForm(card, false),
});

watch(form, () => {
  if (draftTimer !== undefined) window.clearTimeout(draftTimer);
  draftTimer = window.setTimeout(() => {
    persistLocalDraft();
    syncPlanDraft();
  }, 400);
});

// The watcher choice changes the operator surface immediately, before a run is
// submitted. Human mode should open the direct judge page rather than leaving the
// operator in the VLM three-lane monitor while waiting for an Agent instruction.
watch(
  () => form.watcher_type,
  (watcherType) => emit('watcher-changed', watcherType),
  { immediate: true },
);

/** 当前 Watcher 方案的「参数信封」。它和 submit() 发给 /run 的 watcher_params
 * 采用同一字段集合；任务卡把它完整保存，换机时不会只剩一个 scheme id 而丢掉
 * Link 的细调。空值用 undefined 表示“沿用该方案默认”。 */
function buildWatcherParamsForCard(): Record<string, unknown> {
  // Keep scheme-specific/custom fields from an imported card, then let the
  // visible controls overwrite their canonical counterparts.  This gives old
  // cards a lossless round trip while still reflecting edits made in the form.
  const inherited = (form.watcher_params && typeof form.watcher_params === 'object')
    ? cloneJsonValue(form.watcher_params) as Record<string, unknown>
    : {};
  if (isLinkJudgeForm()) {
    const clean = { ...inherited };
    // Guard 键、接管期间 AI 判定（已整链移除：接管期恒只认人工判断）与判定任务
    // 预设（task_type，判定标准层已整链移除）都已退役：旧卡信封里的残留不再带出
    // （服务端不再接受这些键，/run 显式发送会 400）。
    for (const key of [
      'guard_uri', 'input_interval_s', 'input_hz', 'judge_during_takeover', 'task_type',
    ]) delete clean[key];
    const result = {
      ...clean,
      judge_initial_frame: form.judge_initial_frame,
      judge_interval_s: judgeIntervalSend.value,
      mid_term_s: midTermSeconds.value,
      long_term_midterms: longTermMidterms.value,
      thinking_judge: form.thinking_judge,
      wallbrain_timeout_s: form.link_prompt_profile === 'p12a_choice'
        ? form.wallbrain_timeout_s || undefined : undefined,
      correction: form.correction && mistakeEnabled.value,
      mistake_confirm_n: mistakeConfirmNSend.value,
      correction_cycles: correctionCyclesSend.value,
      max_corrections_per_step: maxCorrectionsSend.value,
    };
    // VLM connection belongs to the Watcher group itself.  Keeping it out of
    // the nested legacy envelope avoids exporting the same URL/model twice;
    // the runtime still receives the canonical top-level fields below.
    delete (result as Record<string, unknown>).vlm_base_url;
    delete (result as Record<string, unknown>).vlm_model;
    delete (result as Record<string, unknown>).vlm_api_key;
    return result;
  }
  // Human/future schemes keep only custom fields supplied by their descriptor;
  // no stale Link controls are synthesized by this WebUI.
  const clean = { ...inherited };
  for (const key of [
    'guard_uri', 'input_interval_s', 'input_hz',
    'task_type', 'judge_initial_frame', 'judge_during_takeover',
    'judge_interval_s', 'judge_hz', 'vlm_base_url', 'vlm_model', 'vlm_api_key',
  ]) delete clean[key];
  return clean;
}

/** Use the wire facets consistently for card export and run submission. */
function isLinkJudgeForm(): boolean {
  return form.watcher_type === 'vlm' && form.watcher_backend === 'kimi';
}

/** 从当前表单构造整套默认配置（运行时自动保存的平台默认与卡片参数组共用同一个
 *  构造器——保什么、卡什么永远一致）。密钥 vlm_api_key 不在其中：它从来不是持久/
 *  默认字段（settings 侧 secret 纪律）；卡片交付通道的密钥由 buildConfigGroups 的
 *  VLM 接入组单独携带。 */
function buildRunSettings(): RunSettings {
  return {
    cycles: cyclesClamped.value,
    // VLA 单拍推理硬超时持久默认（自建慢推理主机调大后，对大脑派发/卡片发车
    // 等不带键的入口三态合并铺底）。
    vla_timeout_s: vlaTimeoutClamped.value,
    // 运动执行方案持久默认(run_mode 字段已下线:档位由本键在小脑侧据派生)。
    execution_scheme: form.execution_scheme,
    // 以遥操启动持久默认（仅模型档生效；manual 本义即遥操启动）。
    start_teleop: form.start_teleop,
    // System 0 的主从跟随虽在独立面板操作，仍属于运动方案的可复现参数。
    master_follow: followDraft.value ?? form.master_follow,
    // 终止连带操作持久默认（遥操会话随 run 结束自动关节回零）。
    home_on_stop: form.home_on_stop,
    home_on_stop_triggers: [...form.home_on_stop_triggers],
    home_duration_s: form.home_duration_s,
    takeover_replay: form.takeover_replay,
    takeover_replay_speed_ratio: replaySpeedRatioSend.value,
    takeover_parallel_reason: form.takeover_parallel_reason,
    takeover_reason_required: form.takeover_reason_required,
    error_reason_required: form.error_reason_required,
    complete_reason_required: form.complete_reason_required,
    correction_reason_required: form.correction_reason_required,
    // 「接管等效判定」持久默认（接管确认时同记一笔等效判定，事件带接管触发底稿）。
    takeover_judge_equivalent: form.takeover_judge_equivalent,
    takeover_judge_equivalent_state: form.takeover_judge_equivalent_state,
    // 判定弹窗展示 / 语音交互偏好（纯 WebUI 偏好键，与 asr_enabled 同款纪律：
    // 服务端只托管不消费、浏览器 localStorage 存过的值优先；这里写的是平台默认）。
    judge_dialog_toast: judgeDialogToast.value,
    judge_voice_auto_begin: judgeVoiceAutoBegin.value,
    judge_voice_auto_send: judgeVoiceAutoSend.value,
    takeover_dialog_toast: takeoverDialogToast.value,
    takeover_voice_auto_begin: takeoverVoiceAutoBegin.value,
    takeover_voice_auto_send: takeoverVoiceAutoSend.value,
    // Historical WebUI names are still accepted by upgraded settings stores
    // and consumed by older consoles.  Mirror the current split-out prefs so
    // cards/defaults remain reproducible across a mixed-version deployment.
    takeover_reason_toast: takeoverDialogToast.value,
    takeover_reason_auto_send: takeoverVoiceAutoSend.value,
    // ASR 语音识别平台默认（系统设置持久化）：空地址 = 清除默认；地址栏里躺着
    // 归一化不出来的坏值时省略 asr_url 键——不让一个坏地址把整个 settings 保存
    // 打成 400（服务端清洗会对非法地址拒单）。布尔两键是 WebUI 偏好默认，
    // 浏览器加载时只用来补本机 localStorage 空缺。
    ...(asrUrl.value.trim() && !asrUrlNormalized.value ? {} : { asr_url: asrUrl.value.trim() }),
    asr_enabled: asrEnabled.value,
    asr_recognize: asrRecognize.value,
    asr_streaming: asrStreaming.value,
    ...currentFunAsrConfig(),
    // 语音自动收尾三参数（浏览器 localStorage 永远优先；这里写的只是平台默认，
    // 服务端不消费、仅回填新浏览器）。
    asr_auto_stop_silence_ms: asrAutoStopSilenceMs.value,
    asr_auto_stop_min_ms: asrAutoStopMinMs.value,
    asr_auto_stop_rms_threshold: asrAutoStopRmsThreshold.value,
    watcher_type: selectedWatcherType.value,
    // 人工辅助判定平台默认（settings 键）：保存它对「大脑派发 / 执行台不带键卡片」
    // 这类不显式发 human_assist 的发车入口三态合并铺底——勾过一次辅助、跑过一条
    // run，之后任何入口的 run 都默认开辅助（与 /run 载荷同一条 watcher_type 守卫：
    // 人工判定头本身就是人判恒 false；Link 与规则两个自动判定头都支持人工覆盖）。
    human_assist: form.watcher_type !== 'human'
      ? form.human_assist : false,
    // 归位判断平台默认（settings 键；与 human_assist 同款铺底）：规则槽位——
    // Link 勾选 = 规则兜底（触发轮替换该轮判定为 complete）；规则方案 =
    // 判定来源（必选）。人工判定不提供规则兜底（2026-09 建制；服务端对显式
    // human+home_judge 直接 400，表单侧恒存 false），原 0.8s 平台合成票支路
    // 已整链移除。未标定 = 关节零位模式（容差旋钮）；标定后 = 位姿球模式
    // （半径旋钮）。
    home_judge: form.watcher_type === 'human' ? false : form.home_judge,
    // 停留判定时长（秒）：归位判断自己的判断逻辑（2026-09 v2），不跟随宿主方案。
    home_judge_settle_s: form.home_judge_settle_s,
    home_judge_tolerance_deg: form.home_judge_tolerance_deg,
    home_judge_pos_tol_m: form.home_judge_pos_tol_m,
    // 关节归零自动标定平台默认：开 = 每次自研关节归零到位后自动重标 home
    // 球心（后台线程，不阻塞主链路；现行值即生效，不随 run 发车快照）。
    home_judge_auto_calibrate: form.home_judge_auto_calibrate,
    // 无运动判失败平台默认（2026-10，与 home_judge 同款铺底）：规则判定方案
    // 私有的失败判定规则——非规则方案恒存 false（服务端合并层对非规则方案的
    // 真值静默丢弃，表单侧本开关只在「判定方式 = 规则」渲染）。
    motion_judge: form.watcher_type === 'rules' ? form.motion_judge : false,
    motion_judge_timeout_s: form.motion_judge_timeout_s,
    // 失败转接管平台默认（与 human_assist 同款三态合并铺底 + 同一 VLM 守卫）。
    takeover_on_error: form.watcher_type === 'vlm'
      ? form.takeover_on_error : false,
    // Newer servers persist the plugin scheme id; older servers ignore this
    // compatibility field and continue using watcher_type.
    watcher_scheme: selectedScheme.value.id,
    watcher_backend: form.watcher_backend,
    // 兼容旧 Watcher runner 的完整参数信封；新 runner 会把已知键提升
    // 到顶层，未知键则由方案注册表自行忽略。
    watcher_params: buildWatcherParamsForCard(),
    // Monitor 方案平台默认（Monitor 方案 2026-09；中期唯一棚——旧 mid_lane/
    // memory 键由服务端按映射静默兼容，settings 里两键并存时 monitor 恒赢
    // 不冲突）。保存链带 mid_term_s/window_s/watch_rules 与观察思考
    // （压缩思考仅内置档落盘）。独立接入只支持成对配置。
    ...(form.monitor === 'mid_term'
      && monitorModelMissing.value
      ? {}
      : { monitor: form.monitor }),
    monitor_vlm_source: monitorModelSource.value,
    monitor_params: {
      mid_term_s: midTermSeconds.value,
      window_s: windowSeconds.value,
      thinking: form.monitor_thinking,
      ...(form.long_memory_builtin
        ? { thinking_long: form.monitor_thinking_long } : {}),
      ...(form.watch_rules.trim() ? { watch_rules: form.watch_rules } : {}),
      // 旧信封键（lin-v2 期服务器兼容）：与顶层同纪律成对给。
      ...(form.monitor_vlm_base_url.trim() && form.monitor_vlm_model.trim()
        ? {
          vlm_base_url: form.monitor_vlm_base_url.trim(),
          vlm_model: form.monitor_vlm_model.trim(),
        } : {}),
    },
    // 长期记忆两路独立开关（2026-10 重设计）：旧三档键/布尔伴生键不再随表单
    // 保存（服务端对同存双带 400，保存链只发新键；老服务器无新键静默忽略）。
    long_memory_bridge: form.long_memory_bridge,
    long_memory_builtin: monitorLongMemory.value,
    // 监视模型端点/模型名持久默认（2026-10 与判定解耦；老服务器静默忽略）。
    // 成对纪律：配齐才发值；半对/空对发双空串清默认——半对落盘会把后续
    // 每次合并了平台默认的 /run 打成 400「需成对给」。
    // 监视密钥保存在服务端独立机密文件；保存回执只回 set+尾号。
    ...(form.monitor_vlm_api_key.trim()
      ? { monitor_vlm_api_key: form.monitor_vlm_api_key.trim() } : {}),
    ...(form.monitor_vlm_base_url.trim() && form.monitor_vlm_model.trim()
      ? {
        monitor_vlm_base_url: form.monitor_vlm_base_url.trim(),
        monitor_vlm_model: form.monitor_vlm_model.trim(),
      }
      : { monitor_vlm_base_url: '', monitor_vlm_model: '' }),
    recording: form.recording,
    recording_mode: form.recording_mode,
    auto_upload: form.auto_upload,
    // 录制空窗口四类开关持久默认（recording=false 时保存无关紧要——发车时
    // 只有录制视频打开才生效）。
    record_skip_replay_adjust: form.record_skip_replay_adjust,
    record_skip_reason_input: form.record_skip_reason_input,
    record_skip_pause: form.record_skip_pause,
    record_skip_vla_wait: form.record_skip_vla_wait,
    // 上传目标目录持久默认（settings-only，不进 /run）：空串 = 清除默认、
    // 回落部署配置的 prefix；旧服务器 SETTINGS_KEYS 无此键静默忽略。
    upload_prefix: form.upload_prefix.trim(),
    mid_term_s: midTermSeconds.value,
    long_term_midterms: longTermMidterms.value,
    vla_backend: selectedVlaOption.value?.id,
    // SAM3 grounding 持久默认（空 prompt = 关；旧服务器的 SETTINGS_KEYS 没有这两个
    // 键会静默忽略——软降级为无 grounding 默认）。
    grounding_prompt: form.grounding_prompt.trim(),
    grounding_threshold: form.grounding_threshold,
    // RTC 重叠推理持久默认（旧服务器 SETTINGS_KEYS 无此键会静默忽略——软降级为关）。
    rtc: form.rtc,
    // 判定状态圈选持久默认（与当前方案能力冲突时服务端合并层静默丢弃）。
    watcher_states: [...form.watcher_states],
    judge_initial_frame: form.judge_initial_frame,
    thinking_judge: form.thinking_judge,
    thinking: form.thinking,
    judge_interval_s: judgeIntervalSend.value,
    // 连判防抖按方案建制（settings 铺底键）：人工键与 AI 滑窗各自独立；
    // confirm_n 只是服务端兼容兜底键（方案键 > confirm_n > 头默认），UI 不再
    // 写入；不需要像节奏键那样的旧 Hz 伴生值。
    human_confirm_n: humanConfirmNSend.value,
    link_confirm_n: linkConfirmNSend.value,
    link_confirm_window: linkConfirmWindowSend.value,
    link_prompt_profile: isLinkJudgeForm() ? form.link_prompt_profile : undefined,
    // 升级前服务器的 SETTINGS_KEYS 只认 judge_hz——同时附上换算的旧键
    // 伴生值，否则旧服务器会静默丢弃这个默认还回报 ok（新服务器优先统一键，
    // 伴生 Hz 被 elif 忽略）。与 /run 的双发同一套 clamp。
    ...(judgeIntervalSend.value != null
      ? { judge_hz: Math.min(10, Math.max(0.1, 1 / judgeIntervalSend.value)) }
      : {}),
    enforce_stop: form.enforce_stop,
    // §4.2 纠错默认（Link）：作为平台默认进入每个未显式指定的 /run。
    correction: form.correction,
    mistake_confirm_n: mistakeConfirmNSend.value,
    correction_cycles: correctionCyclesSend.value,
    max_corrections_per_step: maxCorrectionsSend.value,
    vlm_source: isLinkJudgeForm() ? judgeModelSource.value : undefined,
    vlm_base_url: form.vlm_base_url.trim(),
    vlm_model: form.vlm_model.trim(),
  };
}

/** 卡片的参数分组类型与标题表（「配置导出」面板已下架，buildConfigGroups 现在
 * 只喂 cardGroups）。panel 缺省 = title；System 0 组必须给字面量 "system0"——
 * 服务端任务卡片域对它免注册表常规校验透传、导入端点按该 panel 触发安装。 */
type ConfigGroup = { title: string; panel?: string; params: Record<string, unknown> };

/** System 0 执行层随卡交付组（执行层选择 + 夹爪方向走 /system0 安装；
 * master_follow 是真 /run 键，随卡发车逐轮生效）。生成/编辑前实时拉取；
 * 老服务端不支持 /system0 时不带该组，避免把猜测的硬件配置写进卡片。 */
const cardSystem0Group = ref<ConfigGroup | null>(null);
/** System0Panel 内部持有下拉框/开关显示状态；卡片加载通过 API 应用后通知它
 * 重新读服务端，不能让用户看到加载前的旧选择。 */
const system0RefreshKey = ref(0);

async function refreshCardSystem0Group(): Promise<void> {
  let params: { system0: string; scene?: string; gripper_reverse: boolean; master_follow?: boolean };
  try {
    const state = await props.client.system0();
    params = {
      system0: system0ExecutionId(state),
      gripper_reverse: Boolean(state.gripper_reverse),
    };
    if (state.selected_scene) params.scene = state.selected_scene;
  } catch {
    cardSystem0Group.value = null;
    return;
  }
  try {
    const saved = await props.client.settings();
    params.master_follow = Boolean(saved.settings.master_follow);
  } catch {
    // Older servers may not expose settings; leave master_follow tri-state absent.
  }
  cardSystem0Group.value = { title: 'System0执行层', panel: 'System0执行层', params };
}

/** 按真实页面分区组装卡片内容（v3 分组沿袭）：每个参数排在自己面板的组里，可读、
 *  可对照页面逐项核。值用与平台默认同一个构造器，保什么、卡什么一致；
 *  留空字段（'' ↔ 服务端链默认）落成 null。*/
function buildConfigGroups(): ConfigGroup[] {
  const s = buildRunSettings();
  const linkJudge = isLinkJudgeForm();
  const modelExecution = form.execution_scheme === 'model';
  const effectiveWatcherStates = [...form.watcher_states];
  const correctionCapableJudge = linkJudge || form.watcher_type === 'human';
  const groups: ConfigGroup[] = [
    {
      title: 'Action 方案',
      params: {
        execution_scheme: form.execution_scheme, // UI 呈现：模型 / 人工遥操
        master_follow: s.master_follow,
        home_on_stop: s.home_on_stop,
        home_on_stop_triggers: Array.isArray(s.home_on_stop_triggers)
          ? s.home_on_stop_triggers.filter((v): v is 'complete' | 'error' | 'terminate' =>
              v === 'complete' || v === 'error' || v === 'terminate')
          : ['complete', 'error', 'terminate'],
        home_duration_s: s.home_duration_s,
        takeover_replay: s.takeover_replay,
        takeover_replay_speed_ratio: s.takeover_replay_speed_ratio,
        cycles: s.cycles,
        // VLA 单拍推理硬超时随卡走（动作模型部署形态的一部分；与 vla_backend_def
        // 描述的 serving 能力配套，导入端可直接复现慢推理适配）。
        vla_timeout_s: s.vla_timeout_s,
        // Manual (tele-operation) runs do not launch a VLA loop.  Omitting the
        // registry id is important for portability: a target machine may not
        // have the source VLA installed, and importing a manual card should not
        // fail while trying to persist an unused backend id.
        vla_backend: modelExecution ? s.vla_backend : undefined,
        // The portable definition is the authoritative install payload at
        // card.vla_backend_def.  Keep the same complete snapshot visible in
        // the motion group too, so a card can be audited from its declared
        // execution scheme without hunting through a top-level envelope.
        // This is metadata only; cardRunPayload strips it before /run.
        vla_backend_config: modelExecution && selectedVlaBackendDef.value
          ? cloneJsonValue(selectedVlaBackendDef.value)
          : undefined,
        recording: s.recording,
        // 录制空窗口四类开关随卡走（录制定制的一部分；卡片复现的录制结果
        // 与原卡一致——与 main 分支同语义恢复）。
        record_skip_replay_adjust: s.record_skip_replay_adjust,
        record_skip_reason_input: s.record_skip_reason_input,
        record_skip_pause: s.record_skip_pause,
        record_skip_vla_wait: s.record_skip_vla_wait,
        rtc: s.rtc,
      },
    },
    {
      title: '系统设置',
      params: {
        // 操作台偏好/安全提示属于系统设置，不再混进运动方案。
        takeover_parallel_reason: s.takeover_parallel_reason,
        takeover_reason_required: s.takeover_reason_required,
        takeover_judge_equivalent: s.takeover_judge_equivalent,
        takeover_judge_equivalent_state: s.takeover_judge_equivalent_state,
        error_reason_required: s.error_reason_required,
        complete_reason_required: s.complete_reason_required,
        correction_reason_required: s.correction_reason_required,
        judge_dialog_toast: s.judge_dialog_toast,
        judge_voice_auto_begin: s.judge_voice_auto_begin,
        judge_voice_auto_send: s.judge_voice_auto_send,
        takeover_dialog_toast: s.takeover_dialog_toast,
        takeover_voice_auto_begin: s.takeover_voice_auto_begin,
        takeover_voice_auto_send: s.takeover_voice_auto_send,
        takeover_reason_toast: s.takeover_reason_toast,
        takeover_reason_auto_send: s.takeover_reason_auto_send,
        asr_url: asrUrl.value,
        asr_enabled: asrEnabled.value,
        asr_recognize: asrRecognize.value,
        asr_streaming: asrStreaming.value,
        ...currentFunAsrConfig(),
        asr_auto_stop_silence_ms: asrAutoStopSilenceMs.value,
        asr_auto_stop_min_ms: asrAutoStopMinMs.value,
        asr_auto_stop_rms_threshold: asrAutoStopRmsThreshold.value,
      },
    },
    {
      title: 'Watcher 方案',
      params: {
        watcher_scheme: s.watcher_scheme,
        watcher_type: s.watcher_type,
        watcher_backend: s.watcher_backend,
        watcher_params: s.watcher_params,
        // Canonical Watcher VLM endpoint.  Do not also put these keys inside
        // watcher_params or a separate "Watcher VLM 接入" group.
        vlm_source: linkJudge ? judgeModelSource.value : undefined,
        vlm_base_url: linkJudge && judgeModelSource.value === 'independent' ? s.vlm_base_url : undefined,
        vlm_model: linkJudge && judgeModelSource.value === 'independent' ? s.vlm_model : undefined,
        vlm_api_key: linkJudge && judgeModelSource.value === 'independent' ? form.vlm_api_key : undefined,
        // 判定状态圈选（complete/mistake/error 非空子集）要随卡走——用户圈选是
        // 显式交付语义；缺了它导入端回落本机平台默认，圈的「纠错」就丢了。
        // 注册表 watcher_states export=True（服务端 _sanitize_groups 放行）。
        watcher_states: effectiveWatcherStates,
        judge_initial_frame: linkJudge ? s.judge_initial_frame : undefined,
        link_prompt_profile: linkJudge ? s.link_prompt_profile : undefined,
        // 判定间隔（节奏）是 Link 的参数；规则头按 2026-09 v3 收回（内部固定
        // 0.2s/拍采样）——规则卡不带此键（人工头无判定节奏，也不带）。
        judge_interval_s: linkJudge ? (s.judge_interval_s ?? null) : undefined,
        confirm_n: s.confirm_n ?? null,
        // 分方案确认次数（建制键）：人工键共用（人工头 + 人工辅助），Link 滑
        // 窗机制（规则判定头同一滑窗管道，随规则卡走）——'' 未填落 null；
        // 导入卡片随行的老键 confirm_n 作兼容兜底。
        human_confirm_n: s.human_confirm_n ?? null,
        link_confirm_n: (linkJudge || rulesWatcher.value) ? (s.link_confirm_n ?? null) : undefined,
        link_confirm_window: (linkJudge || rulesWatcher.value) ? (s.link_confirm_window ?? null) : undefined,
        // 非 /settings 的 human_assist 也在此组补漏——逐 run 开关,导入只回填表单。
        // 用户定调:Link 与规则方案卡都带当前值(「规则会用到人工辅助」——
        // 规则头与 Link 同款受理人工辅助覆盖;cardRunPayload/RunForm.submit 的
        // 发车守卫同语义:人工判定卡不带此键)。人工判定卡不带此键。
        human_assist: form.watcher_type !== 'human' ? form.human_assist : undefined,
        // 归位判断（settings 键）同组：Link 卡 = 规则兜底，规则卡 = 判定来源，
        // 卡片交付到的机子可直接复现数采快线（球心不随卡——机器位姿绑定；
        // 半径是判据宽度，随卡走）。人工卡不带规则兜底（服务端对显式
        // human+home_judge 直接 400）。
        home_judge: form.watcher_type === 'human' ? undefined : form.home_judge,
        // 归位判完成的判据宽度三键只在勾选归位判完成时随卡走(UI 同样是勾选后
        // 才展开配置);未勾兜底的模型卡与人工判定卡不带。
        ...(form.watcher_type !== 'human' && form.home_judge
          ? {
            home_judge_settle_s: form.home_judge_settle_s,
            home_judge_tolerance_deg: form.home_judge_tolerance_deg,
            home_judge_pos_tol_m: form.home_judge_pos_tol_m,
          }
          : {}),
        // 无运动判失败（2026-10，规则方案私有）：规则卡带当前值（时长键只在勾选
        // 后随卡，与宽度三键同纪律）；Link/人工判定卡不带——服务端对非规则方案
        // 显式 true 教学 400。
        motion_judge: form.watcher_type === 'rules' ? form.motion_judge : undefined,
        ...(form.watcher_type === 'rules' && form.motion_judge
          ? { motion_judge_timeout_s: form.motion_judge_timeout_s }
          : {}),
        takeover_on_error: form.watcher_type === 'vlm' ? form.takeover_on_error : undefined,
        enforce_stop: s.enforce_stop,
        // Monitor 方案随卡（Monitor 方案 2026-09）：与判定方式正交——任何
        // 判定方案卡都带这两个键（服务端卡片域 memory 组已收 monitor/
        // monitor_params）；旧 mid_lane/memory 键新卡不再携带（旧卡导入端
        // 按映射水合）。
        monitor: s.monitor,
        monitor_params: s.monitor_params && {
          ...s.monitor_params,
          ...(monitorModelSource.value === 'brain' && { vlm_base_url: undefined, vlm_model: undefined }),
        },
        monitor_vlm_source: form.monitor === 'mid_term' ? monitorModelSource.value : undefined,
        // 监视模型三件套随卡（2026-10 与判定解耦）：密钥的显式交付通道就是
        // 卡片——「选 VLM 方案时可随卡交付」；只带开了监视的卡（none 卡不带，
        // 导入端回落本机 monitor_vlm_* 默认/空）。
        ...(form.monitor === 'mid_term' && monitorModelSource.value === 'independent'
          ? {
            monitor_vlm_base_url: form.monitor_vlm_base_url.trim() || undefined,
            monitor_vlm_model: form.monitor_vlm_model.trim() || undefined,
            monitor_vlm_api_key: form.monitor_vlm_api_key.trim() || undefined,
          }
          : {}),
        // 长期记忆两路开关与节奏键（2026-10 重设计）：仅 Link 内置 K3 记忆层
        // 随卡走；旧三档键/布尔伴生键不再携带。
        ...(linkJudge
          ? {
            long_memory_bridge: s.long_memory_bridge,
            long_memory_builtin: s.long_memory_builtin,
            mid_term_s: s.mid_term_s,
            long_term_midterms: s.long_term_midterms,
          }
          : {}),
        thinking_judge: linkJudge ? s.thinking_judge : false,
        thinking: linkJudge ? s.thinking : false,
        correction: correctionCapableJudge ? s.correction : false,
        mistake_confirm_n: correctionCapableJudge ? (s.mistake_confirm_n ?? null) : undefined,
        correction_cycles: correctionCapableJudge ? (s.correction_cycles ?? null) : undefined,
        max_corrections_per_step: correctionCapableJudge ? (s.max_corrections_per_step ?? null) : undefined,
        grounding_prompt: s.grounding_prompt,
        grounding_threshold: s.grounding_threshold,
      },
    },
  ];
  // System 0 组（实值在打开对话框/保存修改前 refresh 入 ref）：panel 必须给
  // 字面量 "system0"，服务端免注册表常规校验透传并在导入时随卡安装。
  if (cardSystem0Group.value) groups.push({
    ...cardSystem0Group.value,
    title: 'System0执行层',
  });
  return groups;
}

const watcherSchemes = ref<WatcherScheme[]>(FALLBACK_WATCHER_SCHEMES);
const watcherSchemeError = ref(false);

const selectedScheme = computed<WatcherScheme>(
  () => watcherSchemes.value.find((scheme) => scheme.id === form.watcher_scheme_id)
    ?? watcherSchemes.value.find((scheme) => scheme.wire.watcher_type === form.watcher_type)
    ?? FALLBACK_WATCHER_SCHEMES[0]!,
);

// The scheme id is the operator-facing source of truth. Keep the legacy wire
// field aligned after localStorage hydration and after loading the registry.
const selectedWatcherType = computed<WatcherType>(() => selectedScheme.value.wire.watcher_type);
watch(() => [selectedWatcherType.value, form.watcher_type] as const, ([watcherType]) => {
  if (form.watcher_type !== watcherType) form.watcher_type = watcherType;
}, { immediate: true });

onMounted(async () => {
  try {
    const resp = await props.client.watcherSchemes();
    if (resp.schemes.length > 0) watcherSchemes.value = resp.schemes.filter((scheme) => !['retriever_pipeline', 'wallbrain_choice'].includes(scheme.id));
  } catch {
    // Older servers have no registry yet; keep the built-in Link + 人工 descriptors.
    watcherSchemeError.value = true;
  }
  if (!watcherSchemes.value.some((scheme) => scheme.id === form.watcher_scheme_id)) {
    const fallback = watcherSchemes.value.find((scheme) => scheme.wire.watcher_type === form.watcher_type)
      ?? watcherSchemes.value[0];
    if (fallback) form.watcher_scheme_id = fallback.id;
  }
  emit('watcher-scheme-changed', selectedScheme.value);
});

// 长程任务（long-horizon group）的表单入口已下架：Plan 队列（§4.2 指令清单）本身
// 承担长程序列语义，一次 /run 下发整段子步并由 watcher 自动推进。后端的组注册表
// 保留（大脑/接口显式 group_name/group_id 旧调用继续工作），历史页也照常渲染既有组。

// VLM defaults the cerebellum resolves per run (env chain); advertised as placeholders.
const vlmDefaults = ref<ConfigPayload | null>(null);

// Server secrets are never echoed. Keep their masked presence separate from
// a user's per-run override so the input stays visibly filled without sending
// the decorative mask to the model provider.
const monitorVlmSavedApiKey = ref(false);
const MONITOR_MASK = '••••••••••••••••••••••••••••••••';
const displayMonitorVlmApiKey = computed({
  get: () => form.monitor_vlm_api_key || (monitorVlmSavedApiKey.value ? MONITOR_MASK : ''),
  set: (value: string) => {
    form.monitor_vlm_api_key = value === MONITOR_MASK && monitorVlmSavedApiKey.value ? '' : value;
  },
});
function hydrateMonitorSavedSecret(saved: Record<string, unknown>): void {
  monitorVlmSavedApiKey.value = saved.monitor_vlm_api_key_set === true;
}
onMounted(async () => {
  try {
    vlmDefaults.value = await props.client.config();
  } catch {
    // Offline / older server without /config — placeholders fall back to generic text.
    return;
  }
  // Prefill the judge thinking switch from the server's RESOLVED default, but only
  // where localStorage carries no user choice. Older servers omit the lane field —
  // fall back to the master default for those. 2026-10 车道退役：思考轴只剩 judge
  // （Monitor 思考自成一体，其缺省不在判定链上）。
  const cfg = vlmDefaults.value;
  const laneDefaults: Record<'thinking_judge', boolean> = {
    thinking_judge: cfg.thinking_judge_default ?? cfg.thinking_default,
  };
  for (const key of Object.keys(laneDefaults) as (keyof typeof laneDefaults)[]) {
    if (!storedKeys.has(key)) form[key] = laneDefaults[key];
  }
  // Judge cadence default: prefill from the server's resolved value under the same rule
  // (the user's own persisted choice always wins — the draft migration above marks its
  // Hz converts as stored). New servers send judge_interval_s_default; pre-upgrade
  // servers only judge_hz_default — convert (1/Hz) so the same default prefills.
  const judgeDefaultS = judgeIntervalDefaultS(cfg);
  if (!storedKeys.has('judge_interval_s') && judgeDefaultS != null) {
    form.judge_interval_s = judgeDefaultS;
  }
  // Judge-stop enforcement default: same rule (user's persisted choice wins). Older
  // servers omit the field — keep the local default (on).
  enforceDefault.value = cfg.enforce_stop_default ?? enforceDefault.value;
  if (!storedKeys.has('enforce_stop') && cfg.enforce_stop_default != null) {
    form.enforce_stop = cfg.enforce_stop_default;
  }
  // SAM3 grounding 默认：同一规则（用户自己存过的 prompt/阈值优先；升级前服务器
  // 无此字段则保留本地默认——空 prompt = 关）。
  if (!storedKeys.has('grounding_prompt') && cfg.grounding_prompt_default != null) {
    form.grounding_prompt = cfg.grounding_prompt_default;
  }
  if (!storedKeys.has('grounding_threshold') && cfg.grounding_threshold_default != null) {
    form.grounding_threshold = cfg.grounding_threshold_default;
  }
  // RTC 重叠推理默认：同一规则（用户存过的优先；升级前服务器无此字段保留本地默认关）。
  if (!storedKeys.has('rtc') && cfg.rtc_default != null) {
    form.rtc = cfg.rtc_default;
  }
  // VLA 推理超时默认：同一规则（服务端解析链 = 保存的平台默认 > CEREBELLUM_VLA_TIMEOUT_S
  // env → 内建 120，即实际生效值；升级前服务器无此字段，保留本地缺省 3）。
  if (!storedKeys.has('vla_timeout_s') && cfg.vla_timeout_s_default != null) {
    form.vla_timeout_s = cfg.vla_timeout_s_default;
  }
  // 初始帧对比默认：同一规则（用户自己存过的选择优先；升级前服务器无此字段，保留本地默认开）。
  if (!storedKeys.has('judge_initial_frame') && cfg.judge_initial_frame_default != null) {
    form.judge_initial_frame = normalizeInitialFrameMode(cfg.judge_initial_frame_default);
  }
  // 人工遥操(仅 Watcher)不起运动环——勾选只决定确认判定是否收尾观测,
  // 默认 CLOSED。
  adaptEnforceForMode();
  if (!storedKeys.has('mid_term_s') && cfg.mid_term_s_default != null) {
    form.mid_term_s = cfg.mid_term_s_default;
  }
  if (!storedKeys.has('long_term_midterms') && cfg.long_term_midterms_default != null) {
    form.long_term_midterms = cfg.long_term_midterms_default;
  }
  if (!storedKeys.has('watcher_backend') && cfg.watcher_backend_default) {
    form.watcher_backend = cfg.watcher_backend_default;
  }
  // §4.2 纠错默认：用户没存过选择时跟随服务端链（watcher 的 VLM_WATCHER_CORRECTION）。
  if (!storedKeys.has('correction') && cfg.correction_default != null) {
    form.correction = cfg.correction_default;
  }
  if (!storedKeys.has('mistake_confirm_n') && cfg.mistake_confirm_n_default != null) {
    form.mistake_confirm_n = cfg.mistake_confirm_n_default;
  }
  if (!storedKeys.has('correction_cycles') && cfg.correction_cycles_default != null) {
    form.correction_cycles = cfg.correction_cycles_default;
  }
  if (!storedKeys.has('max_corrections_per_step') && cfg.max_corrections_per_step_default != null) {
    form.max_corrections_per_step = cfg.max_corrections_per_step_default;
  }
  const saved = cfg.saved_settings ?? {};
  // ASR 平台默认水合：服务端保存值只补齐本机空缺的 ASR 配置——localStorage
  // 已填的 per-browser 值（含用户显式关掉的开关）优先（判定规则在 asr.ts 内）。
  hydrateAsrFromSettings({
    ...saved,
    // CEREBELLUM_ASR_URL is a usable deployment default, not merely an
    // informational label.  Fill only browsers that have no card/local URL.
    asr_url: saved.asr_url?.trim() || cfg.asr_url,
  });
  // 语音自动收尾三参数的平台默认水合（同一纪律：本机 localStorage 优先）。
  hydrateAutoStopFromSettings(saved);
  // 判定弹窗偏好的平台默认水合（同一纪律：本机 localStorage 优先）。
  hydrateJudgeDialogFromSettings(saved);
  // 接管弹窗偏好的平台默认水合（同一纪律；与人工判定 prefs 解耦）。
  hydrateTakeoverPrefsFromSettings(saved);
  hydrateMonitorSavedSecret(saved);
  for (const [savedKey, value] of Object.entries(saved)) {
    const key = savedKey === 'watcher_scheme' ? 'watcher_scheme_id' : savedKey;
    // Monitor/长期记忆：用户本会话手动动过后，晚到的服务端保存值不覆盖
    // （monitor 与两路新键走本通用回路落；mid_lane/memory/long_lane 旧键不
    // 在 form 内，自然不落——遗留映射见下方 hydrateMonitorFromSettings 与
    // 旧三档 saved 映射）。
    if (memoryLaneTouched.value
        && (key === 'monitor' || key === 'long_memory_bridge' || key === 'long_memory_builtin'
          || key === 'monitor_thinking' || key === 'monitor_thinking_long')) continue;
    if (!storedKeys.has(key) && key in form && value !== undefined) {
      // 判定首帧来源同理：平台默认里存的可能是布尔（本轮改枚举之前保存的），
      // 归一成档位再进表单。
      (form as unknown as Record<string, unknown>)[key] = key === 'judge_initial_frame'
        ? normalizeInitialFrameMode(value)
        : value;
    }
  }
  // 旧平台默认三档 long_memory_mode → 两路开关映射（2026-10 重设计）：仅当
  // saved 未带新键（新键 > 旧键，两键并存时旧档不反扑）、本机未存过新键且
  // 本次未手动动过时落地；新键若在 saved 里，上方通用回路已按同名落过同值。
  if (typeof saved.long_memory_mode === 'string'
      && (['bridge', 'builtin', 'off'] as const).includes(saved.long_memory_mode as 'bridge')
      && saved.long_memory_bridge === undefined
      && saved.long_memory_builtin === undefined
      && !storedKeys.has('long_memory_bridge') && !storedKeys.has('long_memory_builtin')
      && !memoryLaneTouched.value) {
    form.long_memory_bridge = saved.long_memory_mode === 'bridge';
    form.long_memory_builtin = saved.long_memory_mode === 'builtin';
  }
  // Monitor 方案水合（Monitor 方案 2026-09）：settings.monitor_params 信封
  // 落成表单平铺字段（mid_term_s / watch_rules）；旧 settings 只有
  // mid_lane/memory 遗留布尔键时按映射落地（新 monitor 键优先——该键若
  // 在水合，上方通用回路已按同名落过同值）。本机存过的选择（storedKeys）
  // 与 touched 门一致，不被覆盖。
  const hydratedMonitor = hydrateMonitorFromSettings(saved);
  if (hydratedMonitor.monitor !== undefined
      && !storedKeys.has('monitor') && !memoryLaneTouched.value) {
    form.monitor = hydratedMonitor.monitor;
  }
  if (hydratedMonitor.mid_term_s !== undefined && !storedKeys.has('mid_term_s')) {
    form.mid_term_s = hydratedMonitor.mid_term_s;
  }
  if (hydratedMonitor.window_s !== undefined && !storedKeys.has('window_s')) {
    form.window_s = hydratedMonitor.window_s;
  }
  if (hydratedMonitor.watch_rules !== undefined && !storedKeys.has('watch_rules')) {
    form.watch_rules = hydratedMonitor.watch_rules;
  }
  // 观察思考/压缩思考（2026-10 Monitor 自成一体）：信封显式布尔才落表单。
  if (hydratedMonitor.thinking !== undefined
      && !storedKeys.has('monitor_thinking') && !memoryLaneTouched.value) {
    form.monitor_thinking = hydratedMonitor.thinking;
  }
  if (hydratedMonitor.thinking_long !== undefined
      && !storedKeys.has('monitor_thinking_long') && !memoryLaneTouched.value) {
    form.monitor_thinking_long = hydratedMonitor.thinking_long;
  }
  // 旧信封键（lin-v2 期存档兼容）：monitor_params.vlm_* → 表单监视模型两列。
  if (hydratedMonitor.vlm_base_url !== undefined && !storedKeys.has('monitor_vlm_base_url')) {
    form.monitor_vlm_base_url = hydratedMonitor.vlm_base_url;
  }
  if (hydratedMonitor.vlm_model !== undefined && !storedKeys.has('monitor_vlm_model')) {
    form.monitor_vlm_model = hydratedMonitor.vlm_model;
  }
  // Guard 判定头已整链移除：旧服务端 saved_settings 可能还存着 guard_v4 /
  // guard_shadow——一律回落 kimi（原样发送会被服务端 400 拒绝）。
  if (form.watcher_backend !== 'kimi') form.watcher_backend = 'kimi';
  // run_mode 字段下线:任何残留运行档值不再驱动表单;manual = 仅 Watcher 由
  // 方案单键派生(见下方与 selectExecution 的一致闭环)。
  reconcileVlaSelection(cfg, props.system0);
  if (!storedKeys.has('recording') && cfg.recording_default != null && !saved.recording) {
    form.recording = cfg.recording_default;
  }
  if (saved.recording_mode != null) form.recording_mode = saved.recording_mode;
  if (saved.auto_upload != null) form.auto_upload = saved.auto_upload;
  if (saved.record_skip_replay_adjust != null) form.record_skip_replay_adjust = saved.record_skip_replay_adjust;
  if (saved.record_skip_reason_input != null) form.record_skip_reason_input = saved.record_skip_reason_input;
  if (saved.record_skip_pause != null) form.record_skip_pause = saved.record_skip_pause;
  if (saved.record_skip_vla_wait != null) form.record_skip_vla_wait = saved.record_skip_vla_wait;
  if (saved.upload_prefix != null) form.upload_prefix = String(saved.upload_prefix);
});

const sending = ref(false);
const lastSubmit = ref<{ ok: boolean; text: string } | null>(null);

/** 归位判断 home 球心（/home-judge/calibrate 仓键，位姿球 v7）：当前标定值
 *  （米扁平表 双臂末端 xyz 恒 6 元；null = 未标定，按关节编码器零位判定）。
 *  显示用状态，非表单参数——球心不随 run/settings 表单走（机器位姿绑定），
 *  走 calibrate 端点唯一写入。半径（home_judge_pos_tol_m）才是表单参数。 */
const homeJudgeRef = ref<number[] | null>(null);
const homeJudgeRefBusy = ref(false);
const homeJudgeRefNote = ref<string | null>(null);

/** 半径输入用厘米对操作员友好（0.1cm 粒度；滑块拖动 + 数字直输双通道），
 *  form 里落米。 */
const homePosTolCm = computed({
  get: () => Math.round(form.home_judge_pos_tol_m * 1000) / 10,
  set: (v: number | string) => {
    const cm = Number(v);
    form.home_judge_pos_tol_m = Math.round(cm * 10) / 1000;
  },
});
/** 滑块旁的读数（cm，1 位小数）已下线（2026-09 v3 用户定调）：slider 与
 *  数字框同 bind homePosTolCm 联动显示，不再另设重复读数。 */

onMounted(() => { void refreshHomeJudgeRef(); });

async function refreshHomeJudgeRef(): Promise<void> {
  try {
    const saved = await props.client.settings();
    const value = saved.settings.home_judge_ref_pos;
    homeJudgeRef.value = Array.isArray(value) ? [...value] : null;
  } catch {
    homeJudgeRef.value = null;  // 读不到时按未标定显示，不写任何状态
  }
}

/** 标定摘要行：未标定（关节零位模式）/ 已标定（位姿球模式：球心双臂末端
 *  xyz + 半径——判定只看末端位置，朝向/夹爪/各关节读数均不进判定）。 */
const homeJudgeRefSummary = computed(() => {
  const ref = homeJudgeRef.value;
  if (!ref || ref.length !== 6) return tr('未标定 · 按关节零位判定');
  const fmt = (v: number) => `${(v * 1000).toFixed(1)}mm`;
  return tr('已标定 · 左({0}, {1}, {2}) ', { '0': fmt(ref[0]!), '1': fmt(ref[1]!), '2': fmt(ref[2]!) })
    + tr('右({0}, {1}, {2})', { '0': fmt(ref[3]!), '1': fmt(ref[4]!), '2': fmt(ref[5]!) });
});

async function onHomeJudgeCalibrate(): Promise<void> {
  if (homeJudgeRefBusy.value) return;
  homeJudgeRefBusy.value = true;
  homeJudgeRefNote.value = null;
  try {
    const reply = await props.client.calibrateHomeJudgeRef(false);
    if (reply.ok) {
      homeJudgeRef.value = reply.home_judge_ref_pos;
      homeJudgeRefNote.value = reply.detail ?? tr('已标定');
    } else {
      homeJudgeRefNote.value = reply.error ?? tr('标定失败');
    }
  } catch (err) {
    homeJudgeRefNote.value = err instanceof Error ? err.message : String(err);
  } finally {
    homeJudgeRefBusy.value = false;
  }
}

async function onHomeJudgeRefClear(): Promise<void> {
  if (homeJudgeRefBusy.value) return;
  homeJudgeRefBusy.value = true;
  homeJudgeRefNote.value = null;
  try {
    const reply = await props.client.calibrateHomeJudgeRef(true);
    if (reply.ok) {
      homeJudgeRef.value = null;
      homeJudgeRefNote.value = reply.detail ?? tr('已清除');
    } else {
      homeJudgeRefNote.value = reply.error ?? tr('清除失败');
    }
  } catch (err) {
    homeJudgeRefNote.value = err instanceof Error ? err.message : String(err);
  } finally {
    homeJudgeRefBusy.value = false;
  }
}

/** §4.2 Plan 队列（指令清单）：用户逐条提交的子步序列。 */
const instructionList = computed(() =>
  form.plan_queue.map((line) => line.trim()).filter((line) => line.length > 0),
);
const listTooLong = computed(() => planQueueCount.value > 20);
const listItemTooLong = computed(() => form.plan_queue.some((line) => line.trim().length > 200));
const planQueueCount = computed(() => form.plan_queue.length);
const queueFull = computed(() => form.plan_queue.length >= 20);

// 队列编辑态：输入框草稿 + 行内编辑行/草稿。
const planDraft = ref('');
const planEditIdx = ref<number | null>(null);
const planEditText = ref('');
const planDragIdx = ref<number | null>(null);
const planDropIdx = ref<number | null>(null);

/** 迁移：旧草稿是整块多行文本（instructions_text），首次加载拆行进队列。 */
if (!form.plan_queue.length && form.instructions_text.trim()) {
  form.plan_queue = form.instructions_text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  form.instructions_text = '';
}

/** 输入框（或行内编辑框）里的一条子步合法：非空且 ≤200 字符。 */
const planDraftValid = computed(() => {
  const s = planDraft.value.trim();
  return s.length > 0 && s.length <= 200;
});
const planEditValid = computed(() => {
  const s = planEditText.value.trim();
  return s.length > 0 && s.length <= 200;
});

function addPlanStep() {
  const s = planDraft.value.trim();
  if (!planDraftValid.value || form.plan_queue.length >= 20) return;
  form.plan_queue.push(s);
  planDraft.value = '';
}

function removePlanStep(idx: number) {
  form.plan_queue.splice(idx, 1);
  if (planEditIdx.value != null && planEditIdx.value >= idx) {
    cancelPlanEdit();
  }
}

function startPlanEdit(idx: number, text: string) {
  planEditIdx.value = idx;
  planEditText.value = text;
}

function commitPlanEdit() {
  const idx = planEditIdx.value;
  if (idx == null || !planEditValid.value) return;
  form.plan_queue[idx] = planEditText.value.trim();
  cancelPlanEdit();
}

function cancelPlanEdit() {
  planEditIdx.value = null;
  planEditText.value = '';
}

function onPlanDragStart(idx: number, event: DragEvent): void {
  if (planEditIdx.value === idx) return;
  planDragIdx.value = idx;
  planDropIdx.value = idx;
  event.dataTransfer?.setData('text/plain', String(idx));
  if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
}

function onPlanDragOver(idx: number, event: DragEvent): void {
  if (planDragIdx.value == null) return;
  event.preventDefault();
  planDropIdx.value = idx;
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
}

function onPlanDrop(idx: number, event: DragEvent): void {
  event.preventDefault();
  const from = planDragIdx.value;
  if (from == null || from === idx) {
    clearPlanDrag();
    return;
  }
  // 移动到后方时，目标项已因删除前项左移，因此插入 idx = 目标之后；
  // 移动到前方时，插入 idx = 目标之前。两种方向统一传入目标索引即可。
  applyPlanDrop(idx);
  clearPlanDrag();
}

function onPlanDropEnd(event: DragEvent): void {
  event.preventDefault();
  if (planDragIdx.value == null) return;
  applyPlanDrop(form.plan_queue.length);
  clearPlanDrag();
}

function applyPlanDrop(insertAt: number): void {
  const from = planDragIdx.value;
  if (from == null) return;
  const step = form.plan_queue.splice(from, 1)[0];
  if (step !== undefined) {
    form.plan_queue.splice(Math.max(0, Math.min(insertAt, form.plan_queue.length)), 0, step);
  }
  if (planEditIdx.value === from) cancelPlanEdit();
}

function onPlanDragOverEnd(event: DragEvent): void {
  if (planDragIdx.value == null) return;
  event.preventDefault();
  planDropIdx.value = form.plan_queue.length;
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
}

function clearPlanDrag(): void {
  planDragIdx.value = null;
  planDropIdx.value = null;
}

const judgeModelSource = computed(() => {
  if (form.vlm_source) return form.vlm_source;
  return form.vlm_base_url.trim() || form.vlm_model.trim()
    || vlmDefaults.value?.vlm_base_url || vlmDefaults.value?.vlm_model ? 'independent' : 'brain';
});
const monitorModelSource = computed(() => form.monitor_vlm_source ||
  (form.monitor_vlm_base_url.trim() || form.monitor_vlm_model.trim() ? 'independent' : 'brain'));
const vlmEndpointMissing = computed(() => isLinkJudgeForm() && judgeModelSource.value === 'independent'
  && (!(form.vlm_base_url.trim() || vlmDefaults.value?.vlm_base_url)
      || !(form.vlm_model.trim() || vlmDefaults.value?.vlm_model)));
const monitorModelMissing = computed(() =>
  form.monitor === 'mid_term' && monitorModelSource.value === 'independent'
  && (!form.monitor_vlm_base_url.trim() || !form.monitor_vlm_model.trim()));

/** 规则方案的判定来源 = 能投终局票的启用规则——开始按钮与服务端两道 400 同闸：
 *  ① 归位判完成 / 无运动判失败都未启用 → 没有判定来源（服务端 400 教学）；
 *  ② 归位判完成已启用但「完成」未圈选且未启用无运动判失败 → 服务端弃权门禁
 *     对显式 home_judge 400 教学（交互路径由 watch(completeStateOn) 先行回落
 *     关闭，本闸兜底草稿回填/初始化等 watcher 不触发的路径）。 */
const rulesSourceMissing = computed(
  () => judgeChoice.value === 'rules'
    && ((!form.home_judge && !form.motion_judge)
      || (form.home_judge && !completeStateOn.value && !form.motion_judge)),
);

const runSettingsError = computed(() => {
  if (vlmEndpointMissing.value) return tr('请成对填写判定模型地址和模型名称');
  if (monitorModelMissing.value) return tr('请成对填写监视模型地址和模型名称');
  if (rulesSourceMissing.value) return tr('请至少启用一个规则判定来源（归位判定或无运动判失败）');
  return actionCompatibilityError.value || null;
});

const validationMessage = computed(() => {
  if (form.mode === 'agent') {
    if (!xrHarnessEnabled.value) return tr('请先启用 Agent 联动');
    return agentInstruction.value.trim() ? null : tr('请输入任务说明');
  }
  if (form.mode === 'instruction-list') {
    if (!instructionList.value.length) return tr('请至少添加一条指令后再运行');
    if (listTooLong.value) return tr('指令队列过长，请减少到 20 条以内');
    if (listItemTooLong.value) return tr('指令内容过长，请缩短后再运行');
  } else if (!form.instruction.trim()) {
    return tr('请输入指令后再运行');
  }
  return runSettingsError.value;
});

const valid = computed(() => validationMessage.value === null);

/* Register the form's run action on the shared channel: the 运行控制 card above
 * renders the unified 运行 / 暂停·继续 / 终止 row and this form's result note. */
Object.assign(props.controls, {
  canRun: () => valid.value,
  sending: () => sending.value,
  submit: () => submit(),
  note: () => lastSubmit.value,
  validation: () => validationMessage.value,
  clearNote: () => { lastSubmit.value = null; },
});

const cyclesClamped = computed(() => Math.max(1, Math.min(2000, Math.round(form.cycles || 50))));
// VLA 推理超时：服务端同样校验 [1, 600]，这里先做同一钳制（0.1s 粒度），防止
// 键盘输入暂时超界时保存/运行请求被 400；非数字回落链条默认 3（compose 缺省）。
const vlaTimeoutClamped = computed(() => {
  const n = Number(form.vla_timeout_s);
  return Number.isFinite(n) && n > 0 ? Math.round(Math.max(1, Math.min(600, n)) * 10) / 10 : 3;
});

// 接管轨迹回放最高倍率：服务端同样校验 [0.2, 8]，这里先做同一钳制，
// 防止键盘输入暂时超界时保存/运行请求被拒绝。
const replaySpeedRatioSend = computed(() => {
  const n = Number(form.takeover_replay_speed_ratio);
  return Number.isFinite(n)
    ? Math.round(Math.max(0.2, Math.min(8, n)) * 10) / 10
    : 3.0;
});

const midTermSeconds = computed(() => {
  const n = Number(form.mid_term_s);
  return Number.isFinite(n) ? Math.max(1, Math.min(300, n)) : 10;
});
// 观察窗口与观察节奏解耦：窗口 > 节奏即重叠（跨窗口边界的动作至少被完整看到
// 一次）。空/非法回落 15 秒——与 memory_lane 的缺省同值。
const windowSeconds = computed(() => {
  const n = Number(form.window_s);
  return Number.isFinite(n) && n > 0 ? Math.max(1, Math.min(300, n)) : 15;
});
// 监视规则草稿体检（软提示，不拦截提交——Monitor 方案 2026-09；服务端
// watch_rules 总长 4000 字符兜底）。
const watchRulesWarn = computed(() => watchRulesHint(form.watch_rules));
const longTermMidterms = computed(() => {
  const n = Number(form.long_term_midterms);
  return Number.isFinite(n) ? Math.max(1, Math.min(60, Math.round(n))) : 3;
});

// Judge 判定间隔：'' 或非法 = 继承 (省略字段); 限制在 watcher 自己的 [0.1, 10] 秒
// 派发带 (1 = 每秒一次, 2 = 每 2 秒一次)。
const judgeIntervalSend = computed(() => {
  if (form.judge_interval_s === '') return undefined;
  const n = Number(form.judge_interval_s);
  return Number.isFinite(n) ? Math.max(0.1, Math.min(10, n)) : undefined;
});
const judgeIntervalEffective = computed(
  // 生效判定间隔：表单值 → 服务端默认（新键 judge_interval_s_default；升级前服务器
  // 退回 judge_hz_default 的倒数）→ 离线兜底 2.5。
  () => judgeIntervalSend.value ?? judgeIntervalDefaultS(vlmDefaults.value) ?? 2.5,
);

/** 间隔（秒）的统一展示格式（一位小数）：面板摘要与字段提示/占位共用一处，避免
 *  原始浮点（如 1/0.3 = 3.3333333333333335）直接出现在界面上、两处还各说各话。 */
const mistakeConfirmNSend = computed(() => intBandInput(form.mistake_confirm_n, 1, 5));
const correctionCyclesSend = computed(() => intBandInput(form.correction_cycles, 1, 30));
const maxCorrectionsSend = computed(() => intBandInput(form.max_corrections_per_step, 1, 10));
// 分方案确认次数（建制键）：'' = 服务端链默认（落 confirm_n 兜底 → 判定头自带默认；
// 人工≈1 连击即确认 / Link≈2 判内）。人=人工判定头 + 人工辅助连击
// 共用一门；Link = 滑窗内触发次数 + 滑窗长度判数。
const humanConfirmNSend = computed(() => intBandInput(form.human_confirm_n, 1, 10));
const linkConfirmNSend = computed(() => intBandInput(form.link_confirm_n, 1, 10));
const linkConfirmWindowSend = computed(() => intBandInput(form.link_confirm_window, 1, 20));

// ---- run mode: which half of the cerebellum this run launches.
// 'joint' 全链路；'vla' 只跑动作（watcher 参数整组失效）；'watcher' 不动机械臂
// （cycles 与 VLA 选择失效——watcher 没有 cycle 预算，也不挑 VLA 后端）。
const watcherOnly = computed(() => form.execution_scheme === 'manual');

/* ---- 遥操测试（2026-09-16）：不开 run 直接起停厂商遥操 + 诊断录制 ----
 * 背景：快速转抓夹关节卡、快速前后移不跟手，需要逐拍数据定位是 SDK 还是
 * 链路问题。motion 侧 teleop_diag.py 在每次遥操会话被动旁听主臂位姿/扳机、
 * 从臂指令、从臂关节（含电流）等话题逐拍落 JSONL；测试按钮走平台
 * /teleop-test（start/stop/status），会话 = _teleop_state owner="teleop-test"。
 * 刷新页面不丢：mount 拉一次状态，active 期间 1s 轮询（时长 + 文件大小 +
 * 最新样本时刻），结束即停轮询并展示摘要（每通道频率/样本数）。 */
const teleopTest = reactive({
  diagnosticsAvailable: false,
  diagnosticsError: '',
  active: false,
  starting: false,
  stopping: false,
  startedAt: null as number | null,
  file: null as { file: string; path: string; bytes: number } | null,
  latestTMs: null as number | null,
  error: '',
  summary: null as TeleopDiagSummary | null,
});
let teleopTestPollTimer: number | null = null;
const teleopTestNow = ref(Date.now());

function applyTeleopTestStatus(s: TeleopTestStatus): void {
  teleopTest.diagnosticsAvailable = s.diagnostics_available ?? !!s.file;
  teleopTest.diagnosticsError = s.diagnostics_error ?? '';
  teleopTest.error = s.error ?? '';
  teleopTest.active = !!s.active && !s.superseded;
  teleopTest.startedAt = s.active ? (s.started_at ?? null) : null;
  teleopTest.file = s.file ?? null;
  teleopTest.latestTMs = s.latest_t_ms ?? null;
  teleopTest.summary = (s.summary ?? null) as TeleopDiagSummary | null;
  scheduleTeleopTestPoll();
}

async function refreshTeleopTest(): Promise<void> {
  try {
    applyTeleopTestStatus(await props.client.teleopTestStatus());
  } catch {
    // 状态轮询失败静默——按钮操作会显式报错
  }
}

function scheduleTeleopTestPoll(): void {
  if (teleopTest.active && teleopTestPollTimer == null) {
    teleopTestPollTimer = window.setInterval(() => {
      teleopTestNow.value = Date.now();
      void refreshTeleopTest();
    }, 1000);
  } else if (!teleopTest.active && teleopTestPollTimer != null) {
    window.clearInterval(teleopTestPollTimer);
    teleopTestPollTimer = null;
  }
}

/** 数据流入新鲜度：超过 3s 没新样本 = 录制停滞（红字提示，帮助发现
 *  「还在测但没在录」的异常）。 */
const teleopTestStale = computed(() => {
  if (!teleopTest.active || !teleopTest.latestTMs) return false;
  return Date.now() - teleopTest.latestTMs > 3000;
});

const teleopTestDuration = computed(() => {
  if (!teleopTest.active || !teleopTest.startedAt) return '';
  const seconds = Math.max(0, Math.floor((teleopTestNow.value / 1000 - teleopTest.startedAt)));
  const mm = Math.floor(seconds / 60).toString().padStart(2, '0');
  const ss = (seconds % 60).toString().padStart(2, '0');
  return `${mm}:${ss}`;
});

async function startTeleopTest(): Promise<void> {
  if (teleopTest.starting) return;
  if (!window.confirm(
    tr('开始 RAP 遥操？\n\n')
    + tr('按已选择的主端和从端建立映射，以两端当前位置为起点。\n')
    + tr('移动主端会驱动从端；输入断流时停止。点击“结束测试”释放控制权。'),
  )) {
    return;
  }
  teleopTest.starting = true;
  teleopTest.error = '';
  try {
    applyTeleopTestStatus(await props.client.teleopTestStart());
  } catch (err) {
    teleopTest.error = teleopTestErrMsg(err);
    await refreshTeleopTest();
  } finally {
    teleopTest.starting = false;
  }
}

async function stopTeleopTest(): Promise<void> {
  if (teleopTest.stopping) return;
  teleopTest.stopping = true;
  teleopTest.error = '';
  try {
    applyTeleopTestStatus(await props.client.teleopTestStop());
  } catch (err) {
    teleopTest.error = teleopTestErrMsg(err);
  } finally {
    teleopTest.stopping = false;
  }
}

function teleopTestErrMsg(err: unknown): string {
  const msg = err instanceof Error ? err.message : String(err);
  return tr('遥操测试请求失败: {0}', { '0': msg });
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDurationMs(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  const mm = Math.floor(seconds / 60).toString().padStart(2, '0');
  const ss = (seconds % 60).toString().padStart(2, '0');
  return `${mm}:${ss}`;
}

const TELEOP_CHANNEL_LABELS: Record<string, string> = {
  mpose: '主臂位姿', mtrig: '扳机', scmd: '从臂指令', sjoint: '关节',
  sgcmd: '夹爪指令', sgripfb: '夹爪反馈', spose: '从臂末端', swrench: '力矩',
};
function teleopChannelLabel(ch: string): string {
  const idx = ch.lastIndexOf('_');
  const kind = idx > 0 ? ch.slice(0, idx) : ch;
  const side = idx > 0 ? ch.slice(idx + 1) : '';
  return `${tr(TELEOP_CHANNEL_LABELS[kind] ?? kind)}${side ? ` ${side.toUpperCase()}` : ''}`;
}

onMounted(() => { void refreshTeleopTest(); });
onBeforeUnmount(() => {
  if (teleopTestPollTimer != null) {
    window.clearInterval(teleopTestPollTimer);
    teleopTestPollTimer = null;
  }
});

// 停机权（enforce_stop）的模式自适应：run_mode=watcher 不起动运动环，哨兵没有
// 消费者，「停机权」此时只决定判定成立后是否自动结束本次观察——默认关（持续
// 观察直到手动终止）。用户/草稿显式设过的值永远优先，切换模式时自动恢复默认。
const enforceTouched = ref(storedKeys.has('enforce_stop'));
const enforceDefault = ref(true);
function adaptEnforceForMode(): void {
  if (enforceTouched.value || storedKeys.has('enforce_stop')) return;
  form.enforce_stop = form.execution_scheme === 'manual' ? false : enforceDefault.value;
}
watch(() => form.execution_scheme, adaptEnforceForMode);

/* ---- 运动执行方案（模型 / 人工遥操）----
 * run_mode 字段下线:人工遥操 = 仅 Watcher 链路(小脑不起运动环,所选 RAP 主端经
 * 其他通道操作机械臂,平台观测/录制/判定);模型 = 联合全家桶。链路档位就是这个
 * 方案的派生闻——不再有什么 joint/vla 辅助状态需同步。 */

/** 用户点击执行方案（区别于草稿/默认恢复——不在这里动判定方式）：人工遥操默认切到
 *  「人工判定」（人遥操通常也由人看完成度；之后仍可在「Watcher 方案」里换成
 *  Link 自动判定）。 */
function selectExecution(scheme: ExecutionScheme): void {
  if (form.execution_scheme === scheme) return;
  form.execution_scheme = scheme;
  if (scheme === 'manual' && judgeChoice.value !== 'human') {
    judgeChoice.value = 'human';
  }
}

const asrHint = ref<string | null>(null);
const asrOn = computed(() => asrEnabled.value && asrRecognize.value);
watch(asrOn, (on) => { if (!on) form.takeover_parallel_reason = false; }, { immediate: true });

// grounding 目标定位开关：勾选后下方才出现目标描述输入；取消勾选清空 prompt
// （服务端语义不变——空 prompt = 关）。
const groundingEnabled = ref(false);
watch(() => form.grounding_prompt, (p) => {
  if (p.trim()) groundingEnabled.value = true;
}, { immediate: true });
watch(groundingEnabled, (on) => { if (!on) form.grounding_prompt = ''; });

/** 勾选 ASR 的最佳时机弹出麦克风授权：勾选本身是用户手势，getUserMedia 在此刻
 *  直接可用；浏览器按源记住授权，之后纠偏弹窗打开即可静默自动录音。
 *  授权状态不在提示区刷屏——成功只落 micState（显示在测试连接那一行），
 *  授权失败 / 非安全上下文才退回未勾选并提示怎么改成 https 访问。 */
const micState = ref<'unknown' | 'granted' | 'denied'>('unknown');

/** 页面加载时读一次浏览器记住的麦克风权限状态（刷新后 ASR 已开着也能显示
 *  「麦克风已授权 ✓」）；Permissions API 不支持的浏览器保持 unknown（不显示）。 */
/** Agent 档入口已下架(2026-10-25 定调:表单只留 单指令/Plan 队列):XR-Harness 联动
 *  与大脑侧派发链路原样留在后台,只是不再给操作入口;翻回 true 即恢复三档按钮,
 *  门禁/轮询/配置区逻辑一行未动。 */
const agentModeVisible = false;

/** Agent 未启用时:保留可点,点击给理由(2.4s 自动消);钮用样式禁而非
 *  disabled(原生 disabled 吞事件,理由永远弹不出)。 */
const agentGateHint = ref<string | null>(null);
const agentConfigOpen = ref(false);
const agentChecking = ref(false);
let agentGateTimer: ReturnType<typeof setTimeout> | null = null;

async function trySelectAgent(): Promise<void> {
  if (xrHarnessEnabled.value) {
    // A persisted toggle is not proof that the endpoint is reachable after a
    // restart. Recheck both model and Harness health before allowing a task.
    agentChecking.value = true;
    agentConfigOpen.value = true;
    agentGateHint.value = tr('正在确认 XR-Harness 与模型联通…');
    try {
      const probe = await props.client.probeXrHarness();
      if (!probe.ok) throw new Error(probe.error || tr('基座模型不可达'));
      const health = await probeXrhHealth(resolveXrhChatBaseNow());
      if (!health.ok) throw new Error(tr('XR-Harness v2 当前不在线'));
      agentGateHint.value = null;
      form.mode = 'agent';
    } catch (err) {
      agentGateHint.value = tr('联通性检查未通过：{0}。请在下方配置并重试', { '0': err instanceof Error ? err.message : String(err) });
      setXrHarnessEnabled(false);
    } finally {
      agentChecking.value = false;
    }
    return;
  }
  agentConfigOpen.value = true;
  agentGateHint.value = tr('请先填写下方 XR-Harness 配置并打开 Agent 联动；联通性检查通过后才能提交 Agent 任务');
  void nextTick().then(() => {
    document.querySelector('[data-setting-section="xr"]')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });
  if (agentGateTimer) clearTimeout(agentGateTimer);
  agentGateTimer = setTimeout(() => {
    agentGateHint.value = null;
  }, 2400);
}

function onXrhReady(): void {
  agentConfigOpen.value = true;
  agentGateHint.value = null;
  form.mode = 'agent';
}

function onXrhDisabled(): void {
  form.mode = 'single';
  agentConfigOpen.value = false;
  agentGateHint.value = tr('XR-Harness Agent 联动已关闭，已切回普通单指令模式');
}

watch(() => form.mode, (mode) => {
  if (mode !== 'agent' && !agentChecking.value) agentConfigOpen.value = false;
});

// Agent 档门禁与信号灯:挂载即回读「Agent 联动」开关(配置区唯一写方),
// 选中 Agent 档或已派发过就点亮 3s 执行通道轻轮询(agentRun 幂等)。
onMounted(() => {
  void props.client
    .xrHarnessConfig()
    .then((r) => {
      if (r.ok) setXrHarnessEnabled(r.config.auto_launch);
    })
    .catch(() => {
      /* 读不出就当未启用:Agent 档按钮保持禁用 */
    });
});
watch(
  () => form.mode,
  (mode, prev) => {
    if (mode === 'agent') startAgentPolling();
    if (prev === 'agent' && mode !== 'agent') syncPlanDraft();
  },
);

onMounted(() => {
  void navigator.permissions
    ?.query({ name: 'microphone' as PermissionName })
    .then((status) => {
      micState.value = status.state === 'granted' ? 'granted' : status.state === 'denied' ? 'denied' : 'unknown';
      status.onchange = () => {
        micState.value = status.state === 'granted' ? 'granted' : status.state === 'denied' ? 'denied' : 'unknown';
      };
    })
    .catch(() => {});
});

watch(asrEnabled, (on) => {
  if (on) void requestMicPermission();
});
async function requestMicPermission(): Promise<void> {
  asrHint.value = null;
  if (!navigator.mediaDevices?.getUserMedia) {
    asrEnabled.value = false;
    micState.value = 'denied';
    const host = window.location.hostname;
    const httpsPort = vlmDefaults.value?.https_port ?? 0;
    asrHint.value = httpsPort > 0
      ? tr('当前 http://{0}:{1} 不是安全上下文，浏览器禁用了麦克风——请改用 https://{2}:{3} 打开本页面（首次接受一次自签证书警告），再重新勾选。', { '0': host, '1': window.location.port, '2': host, '3': httpsPort })
      : tr('当前页面不是安全上下文，浏览器禁用了麦克风——请用 localhost（或部署 TLS 证书后 https）打开本页面，再重新勾选。');
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.getTracks().forEach((track) => track.stop());
    micState.value = 'granted';
  } catch {
    asrEnabled.value = false;
    micState.value = 'denied';
    asrHint.value = tr('麦克风未授权——在浏览器地址栏的站点设置里允许麦克风后重新勾选。');
  }
}

const asrTestBusy = ref(false);
const asrTestResult = ref<{ ok: boolean; message: string } | null>(null);

async function testAsrConnection(): Promise<void> {
  asrTestBusy.value = true;
  try {
    const ready = await brainSpeechReady();
    asrTestResult.value = {
      ok: ready,
      message: ready ? tr('XR Brain 语音识别已就绪。') : tr('请在 XR Brain 插件中启用语音输入并准备本地模型。'),
    };
  } catch {
    asrTestResult.value = { ok: false, message: tr('请在 XR Brain 插件中启用语音输入并准备本地模型。') };
  } finally {
    asrTestBusy.value = false;
  }
}

// 判定方式：human 时 judge 频率 / 记忆节奏 / thinking / 停机权 / task 预设都是 VLM 概念，
// 整组折叠（人工判定只有「点击 完成/失败」一件事）。规则方案同理整组折叠
// （判定轮本地合成、无模型概念），只留归位规则与判定状态。
const humanWatcher = computed(() => form.watcher_type === 'human');
const rulesWatcher = computed(() => form.watcher_type === 'rules');

// 主判定层（contract §4.1）：模型 / 规则 / 人工 三选一（Guard V4/Shadow 判定
// 头已整链移除，watcher_backend 恒为 'kimi'）。这是 wire 字段 watcher_type +
// watcher_backend 的统一视图——「影子模式」不是单独的判定器，而是统一的
// 停机权开关（enforce_stop）。规则判定（2026-09）：不调模型，启用规则
// （归位判断）即判定来源；人工判定不提供规则兜底。
type JudgeChoice = 'link' | 'human' | 'rules';
type JudgeMode = 'model' | 'rules' | 'human';
const judgeChoice = computed<JudgeChoice>({
  get: () => humanWatcher.value ? 'human' : rulesWatcher.value ? 'rules' : 'link',
  set: (choice) => {
    form.watcher_backend = 'kimi';
    if (choice === 'human') {
      form.watcher_type = 'human';
      form.watcher_scheme_id = 'human';
    } else if (choice === 'rules') {
      form.watcher_type = 'rules';
      form.watcher_scheme_id = 'rules';
      // 规则方案的判定来源 = 启用规则：从别的方案切来且未启用归位判断时
      // 代为启用（再取消勾选也可以——提交时服务端 400 教学：未启用任何规则
      // 的规则方案没有判定来源）。
      if (!form.home_judge) form.home_judge = true;
    } else {
      form.watcher_type = 'vlm';
      form.watcher_scheme_id = 'link';
    }
    // Monitor 缺省按方案跟随（Monitor 方案 2026-09：Link 开中期、规则/人工
    // 默认无监视）——用户手动动过 Monitor 开关后不再跟随（与旧 mid_lane
    // 时代同一个 touched 纪律，见 memoryLaneTouched）。
    if (!memoryLaneTouched.value) {
      form.monitor = monitorDefaultForJudge(choice);
    }
    emit('watcher-scheme-changed', selectedScheme.value);
  },
});
/* 人工辅助实值 → App 布局联动预览（预运行即出现/消失）：开关、判定方案切换
  * （人工方案恒 false——守卫与 submit 同一条 watcher_type !== 'human' 规则）、
  * 卡片回填 / 配置导入翻值，全部经 form 单一事实源观察上抛。 */
watch(
  () => (form.watcher_type !== 'human'
    && form.human_assist) === true,
  (on) => emit('assist-changed', on),
  { immediate: true },
);

// 主判定层 UI 分档（2026-10 用户定调）：顶层只有 模型 | 规则 | 人工 三档。
const judgeMode = computed<JudgeMode>({
  get: () => (judgeChoice.value === 'rules' ? 'rules'
    : judgeChoice.value === 'human' ? 'human' : 'model'),
  set: (mode) => {
    if (mode === 'rules') judgeChoice.value = 'rules';
    else if (mode === 'human') judgeChoice.value = 'human';
    else judgeChoice.value = 'link';
  },
});

const JUDGE_MODES: Array<{ id: JudgeMode; label: string; hint: string }> = [
  { id: 'model', label: '模型', hint: '根据画面判断任务状态。' },
  { id: 'rules', label: '规则', hint: '不调模型：启用规则逐拍核对——归位判完成（双臂「离位再收回」落稳投完成票）/ 无运动判失败（持续无运动超时投失败票，需在「判定状态」勾选「失败」），走本道滑窗确认；判定状态完成/失败/纠错三态可圈选。可在下方「Watcher 共用设置」勾选人工辅助，运行中人工确认。' },
  { id: 'human', label: '人工', hint: '人看画面，在「人工判定」页点击成功 / 失败；连判次数 N>1 时需连续 N 次同向点击才确认（防误触）。判定控制权开 = 确认即结束本次指令，关 = 只记录判定。人工判定不提供规则兜底。' },
];

/* ---- 判定状态圈选（三方案通用，「判定方式」下方面板）：
 *  能力上限 = 所选判定方案的注册表声明（supported_states，缺省 = 该方案全量）；
 *  圈选在此上限内，至少留一个。 */
const BASE_WATCHER_STATE_OPTIONS = [
  { id: 'complete', label: '完成', desc: '判定成功：终局 complete / 子步推进' },
  { id: 'error', label: '失败', desc: '不可恢复：终局 error' },
  { id: 'mistake', label: '纠错', desc: '做错但可纠偏：触发纠错链（mistake）' },
] as const;
const verdictCapability = computed<string[]>(() => {
  // 能力上限 = 所选判定方案的注册表声明；缺省（老服务端没有 supported_states）
  // 回落该方案完整词表——规则判定头只表达「达成了」，只有 complete。
  const schemeId = judgeChoice.value === 'human'
    ? 'human' : judgeChoice.value === 'rules' ? 'rules'
      : 'link';
  const declared = watcherSchemes.value.find((s) => s.id === schemeId)?.supported_states;
  if (declared?.length) return declared;
  return judgeChoice.value === 'rules' ? ['complete'] : ['complete', 'mistake', 'error'];
});
const watcherStateOptions = computed(() => {
  // 渲染顺序钉 BASE：完成、失败、纠错（用户定调；能力数组顺序是注册表声明序
  // complete/mistake/error，不做渲染序真值）。未知自定义状态跟在末尾。
  const cap = verdictCapability.value;
  const ordered = BASE_WATCHER_STATE_OPTIONS.filter((item) => cap.includes(item.id));
  const custom = cap.filter((id) => !BASE_WATCHER_STATE_OPTIONS.some((item) => item.id === id))
    .map((id) => ({ id, label: id, desc: tr('自定义判定状态：{0}', { '0': id }) }));
  return [...ordered, ...custom];
});
// 能力收窄（切判定方式）时剔掉不再支持的勾选；圈选永不为空。
// 被收窄剔掉的勾选不是用户的显式取消（可能只是切去别的方案「看一眼」），暂存
// 起来——能力放宽（切回 Link）时原样还原；用户在能力范围内手动取消的勾选
// 不进暂存，显式选择保持优先。
const stashedWatcherStates = ref<string[]>([]);
watch(verdictCapability, (cap) => {
  const current = form.watcher_states;
  const kept = current.filter((s) => cap.includes(s));
  // 本次收窄剔掉的勾选入暂存（去重）。
  for (const s of current) {
    if (!cap.includes(s) && !stashedWatcherStates.value.includes(s))
      stashedWatcherStates.value = [...stashedWatcherStates.value, s];
  }
  // 能力放宽时还原暂存里重新受支持的勾选（还原即出暂存）。
  const restore = stashedWatcherStates.value.filter(
    (s) => cap.includes(s) && !kept.includes(s),
  );
  if (restore.length)
    stashedWatcherStates.value = stashedWatcherStates.value.filter(
      (s) => !restore.includes(s),
    );
  const next = [...kept, ...restore];
  form.watcher_states = next.length ? next : [...cap];
});
function toggleWatcherState(id: string): void {
  if (!verdictCapability.value.includes(id)) return;
  if (form.watcher_states.includes(id)) {
    if (form.watcher_states.length > 1)
      form.watcher_states = form.watcher_states.filter((s) => s !== id);
  } else {
    form.watcher_states = [...form.watcher_states, id];
  }
  persistLocalDraft();
}
/** 「纠错」（mistake）判定本次启用 = 纠错链可用（Link 自动纠偏与人工纠偏同款门）。 */
const mistakeEnabled = computed(() => form.watcher_states.includes('mistake'));
/** 「理由必填」矩阵各行的 Watcher 能力联动：完成/失败跟随判定状态圈选，
 *  接管跟随执行方案（人工遥操没有可接管对象）。能力消失时把已勾选值回落
 *  关闭，与服务端「未启用能力不弹窗」语义一致。 */
const completeStateOn = computed(() => form.watcher_states.includes('complete'));
const errorStateOn = computed(() => form.watcher_states.includes('error'));
/** 接管那组（回放调整 / 并行补录 / 弹窗偏好 / 等效判定 / 理由必填）也归本栏：
 *  它与机配开关同属「要人上手」的选择，一起提交。等效判定在人工档置灰，
 *  所以摘要里也要体现出「无接管」这层状态。 */
const takeoverCapable = computed(() => form.execution_scheme === 'model');
const takeoverSignature = computed(() => JSON.stringify([
  takeoverCapable.value,
  form.takeover_replay,
  form.takeover_replay_speed_ratio,
  form.takeover_parallel_reason,
  form.takeover_reason_required,
  takeoverDialogToast.value,
  takeoverVoiceAutoBegin.value,
  takeoverVoiceAutoSend.value,
  form.takeover_judge_equivalent,
  form.takeover_judge_equivalent_state,
]));
const takeoverSaved = ref(takeoverSignature.value);
// 任意遥操项变化 → 自动保存；任务结束后再把被 busy 挡下的夹爪/输入项补存。
watch([followDraft, takeoverSignature], scheduleTeleopAutoSave);
watch([() => props.busy, sending], ([busy, sendingNow]) => {
  if (!busy && !sendingNow) {
    if (teleopDirty.value) scheduleTeleopAutoSave();
  }
});
watch(completeStateOn, (on) => {
  if (on) return;
  form.complete_reason_required = false;
  // 「归位判完成」同样依赖「完成」判定状态（fix F4，与 motion_judge×error 同款门：
  //  服务端弃权门禁 rules + 显式 home_judge + 未圈 complete + 未启 motion_judge →
  //  400 教学，表单侧先行回落）。home+motion 的 error-only 组合服务端放行，不打断。
  if (!form.motion_judge) form.home_judge = false;
});
watch(errorStateOn, (on) => {
  if (on) return;
  form.error_reason_required = false;
  // 「无运动判失败」依赖失败判定状态：取消圈选即回落关闭（与服务端「显式
  // true + 未圈 error → 400」同一条门，表单侧先行回落）。
  form.motion_judge = false;
});
watch(mistakeEnabled, (on) => { if (!on) form.correction_reason_required = false; });
watch(takeoverCapable, (on) => {
  if (!on) {
    form.takeover_reason_required = false;
    // 「接管等效判定」同样只有模型运动 run 可用——能力消失时主开关压回关闭。
    form.takeover_judge_equivalent = false;
  }
});

/* 「接管等效判定」的目标判定 ∈「Watcher 判定状态圈选」（与等效语义一致：没启用
 *  的判定状态记出来也没意义）。watcher_states 为 null/undefined（未圈选 = 全量
 *  启用）时全部可选。 */
function equivalentStateDisabled(id: string): boolean {
  const selected = form.watcher_states;
  return Array.isArray(selected) && !selected.includes(id);
}
// 圈选收窄时把已选的等效目标重选到首个仍启用的状态（与圈选「至少留一个」同款
// 哲学——watcher_states 永不为空，首个启用项必存在）。
watch(() => form.watcher_states, (selected) => {
  if (!form.takeover_judge_equivalent) return;
  if (!Array.isArray(selected) || !selected.length) return;
  if (!selected.includes(form.takeover_judge_equivalent_state)) {
    const first = BASE_WATCHER_STATE_OPTIONS.find((o) => selected.includes(o.id));
    if (first) form.takeover_judge_equivalent_state = first.id;
  }
});

/* Panel headers show what's inside at a glance without expanding. */
const vlaShort = computed(() => {
  const hit = vlmDefaults.value?.vla_options?.find((o) => o.id === form.vla_backend);
  // keep the label's first chunk: "Example VLA（WebSocket）" → "Example VLA"
  return hit ? actionConnectionLabel(hit) : form.vla_backend;
});
const vlaRtcReason = computed(() => {
  if (system0ExecutionProfile(props.system0)?.rtc_available === false) return tr('所选 System0 RAP 执行方法不支持连续分块，将使用同步推理。');
  return tr('启动时自动握手检测模型的 RTC 支持，并根据 RAP 执行能力和实测延迟选择执行方式。');
});
const selectedSystem0Profile = computed(() => system0ExecutionProfile(props.system0));
const platformRecordingAvailable = computed(
  () => selectedSystem0Profile.value?.recording_available !== false,
);
const remoteVendorBagAvailable = computed(
  () => selectedSystem0Profile.value?.vendor_recording_available !== false,
);
const homeMode = computed(() => props.system0?.home_mode);
const homeAvailable = computed(() => homeMode.value !== undefined
  ? homeMode.value !== null : selectedSystem0Profile.value?.joint_zero_available !== false);
const homeDurationAvailable = computed(() => props.system0?.home_duration_available === true);
const takeoverReplayAvailable = computed(
  () => selectedSystem0Profile.value?.takeover_replay_available !== false,
);

watch(selectedSystem0Profile, (profile) => {
  if (!profile) return;
  if (!profile.recording_available) form.recording = false;
  // 显式写 false 才算「可用」：能力清单里没声明的老机型同样给不出关节归零。
  if (profile.joint_zero_available !== true) form.home_on_stop = false;
  if (!profile.takeover_replay_available) form.takeover_replay = false;
}, { immediate: true });
/** 折叠摘要：执行方案永远在最前——任何状态下一眼看出本次运行是模型还是人工遥操
 *  （人工无模型/cycles/RTC 概念，只列录制项）。 */
const systemSettingsSummary = computed(() => {
  const skipCount = [form.record_skip_replay_adjust, form.record_skip_reason_input,
    form.record_skip_pause, form.record_skip_vla_wait].filter(Boolean).length;
  const parts = [
    `${form.recording ? tr(form.recording_mode === 'collection' ? '采集录制' : '日志录制') : tr('不录')}${form.recording && form.recording_mode === 'collection' && form.auto_upload ? tr('+上传') : ""}`
      + `${form.recording && skipCount ? tr('+剪窗{0}', { '0': skipCount }) : ""}`,
    form.home_on_stop ? tr('归零') : tr('保位'),
    tr(asrOn.value ? '语音开' : '语音关'),
  ];
  if (form.grounding_prompt.trim()) parts.push(`grounding · ${form.grounding_prompt.trim()}`);
  return parts.join(" · ");
});

const runParamsSummary = computed(() => {
  if (form.execution_scheme === 'manual') return tr('人工遥操');
  const model = selectedVlaOption.value ? vlaShort.value : tr('没有兼容模型');
  const parts = [model, tr('轮次 {0}', { 0: cyclesClamped.value })];
  if (form.start_teleop) parts.push(tr('以遥操启动'));
  if (form.rtc) parts.push(tr('RTC 自动适配（real-time chunking）'));
  return parts.join(' · ');
});

/* ── 自定义 VLA 接入（注册表 v2）────────────────────────────────────────────
 * 别人用自己的推理服务端时，不再改代码：填 URL + 勾「模型需要哪些数据」，
 * 保存进 vla_backends.json 后按 id 复用（下次选中即恢复完整协议）。
 * 编辑器永远展示「生效 profile」= wallx 预设默认 ∧ 条目覆写（客户端镜像合并，
 * 与 cerebellum_robot/vla_profile.py 的 resolve_profile 严格等价）；保存时
 * 写成完整的显式 profile（不带 preset），服务端再深度校验一次。
 */

/** 平台侧可用的相机源（由厂商帧链路固定提供给 motion loop）。 */
const VLA_CAMERAS: Array<{ source: string; label: string }> = [
  { source: 'camera_front', label: '前视 Face' },
  { source: 'camera_left', label: '左腕 Left' },
  { source: 'camera_right', label: '右腕 Right' },
];

/** wallx-dual-arm 预设的镜像副本（增/改预设时须与
 *  cerebellum_robot/vla_profile.WALLX_DUAL_ARM_PROFILE 同步）。 */
const WALLX_PROFILE_DEFAULTS: Required<
  Pick<VlaProfileSpec, 'state' | 'views' | 'task_first_frame' | 'instruction' | 'response' | 'pose_reference' | 'gripper_convention' | 'gripper_calibration'>
> = {
  pose_reference: 'native',
  gripper_convention: null,
  gripper_calibration: null,
  state: { format: 'dual_arm_dict', left_key: 'follow1_pos', right_key: 'follow2_pos', pose: 'euler_xyz' },
  views: [
    { key: 'camera_front', source: 'camera_front' },
    { key: 'camera_left', source: 'camera_left' },
    { key: 'camera_right', source: 'camera_right' },
  ],
  task_first_frame: { enabled: false, key: 'task_first_frame', source: 'camera_front' },
  instruction: { key: 'instruction', task_key: 'task', prompt_variant: true },
  response: { container: 'pred', left_key: 'follow1_pos', right_key: 'follow2_pos', layout: 'dual_7' },
};

interface VlaEditorDraft {
  id: string;
  label: string;
  uri: string;
  notes: string;
  transport: string;
  embodiment: string;
  modelFamily: string;
  /** 统一模型服务（wallx-unified）的鉴权密钥：只随本次探测请求上行，
   *  不写进注册表快照（注册表会导出、随任务卡走、详情整份回显）。 */
  apiKey: string;
  pose: 'euler_xyz' | 'quat_xyzw';
  poseReference: 'native' | 'init_ee_pose';
  gripperConvention: '' | 'native' | 'normalized_01';
  leftKey: string;
  rightKey: string;
  viewEnabled: Record<string, boolean>;
  viewKeys: Record<string, string>;
  firstFrame: boolean;
  firstFrameKey: string;
  firstFrameSource: string;
  sendPromptVariant: boolean;
  instructionKey: string;
  taskKey: string;
  respContainer: string;
  respLeftKey: string;
  respRightKey: string;
  skipFirstStep: boolean;
  actionHorizon: number | '';
  /** 服务端图像编码（base64_jpeg / jpeg_bytes / base64_png / png_bytes）；
   *  「测试连接」/握手能识别时自动写入。 */
  imagePassingMode: string;
}

function vlaDraftFromProfile(
  profile: typeof WALLX_PROFILE_DEFAULTS,
  seed: { id?: string; label?: string; uri?: string; notes?: string; transport?: string; skip_first_step?: boolean; action_horizon?: number; image_passing_mode?: string; embodiment?: string; model_family?: string },
): VlaEditorDraft {
  const viewKeys: Record<string, string> = {};
  const viewEnabled: Record<string, boolean> = {};
  for (const cam of VLA_CAMERAS) {
    const hit = profile.views.find((v) => v.source === cam.source);
    viewEnabled[cam.source] = !!hit;
    viewKeys[cam.source] = hit?.key ?? cam.source;
  }
  return {
    id: seed.id ?? '',
    label: seed.label ?? '',
    uri: seed.uri ?? '',
    notes: seed.notes ?? '',
    transport: seed.transport ?? 'harrix-msgpack',
    embodiment: seed.embodiment ?? 'auto',
    modelFamily: seed.model_family ?? 'WALL',
    apiKey: '',
    pose: profile.state.pose ?? 'euler_xyz',
    poseReference: profile.pose_reference ?? 'native',
    gripperConvention: profile.gripper_convention ?? '',
    leftKey: profile.state.left_key ?? 'follow1_pos',
    rightKey: profile.state.right_key ?? 'follow2_pos',
    viewEnabled,
    viewKeys,
    firstFrame: profile.task_first_frame.enabled ?? false,
    firstFrameKey: profile.task_first_frame.key ?? 'task_first_frame',
    firstFrameSource: profile.task_first_frame.source ?? 'camera_front',
    sendPromptVariant: profile.instruction.prompt_variant ?? true,
    instructionKey: profile.instruction.key ?? 'instruction',
    taskKey: profile.instruction.task_key ?? 'task',
    respContainer: profile.response.container ?? 'pred',
    respLeftKey: profile.response.left_key ?? 'follow1_pos',
    respRightKey: profile.response.right_key ?? 'follow2_pos',
    skipFirstStep: seed.skip_first_step ?? true,
    actionHorizon: seed.action_horizon ?? '',
    imagePassingMode: seed.image_passing_mode ?? 'base64',
  };
}

/**
 * Registry documents are JSON, but their schema is intentionally extensible:
 * deployments may carry connector-specific fields (headers, params, timeout,
 * auth hints, ...).  Clone those values before putting them in a card so the
 * card snapshot cannot share reactive objects with /config and so every
 * unknown field survives the round trip.
 */
function cloneJsonValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map((item) => cloneJsonValue(item));
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .map(([key, item]) => [key, cloneJsonValue(item)]),
    );
  }
  return value;
}

/** 生效 profile = 预设默认 ∧（服务端 resolve 语义）条目覆写：映射按 key 浅并，views 整列替换。 */
function effectiveVlaProfile(option?: VlaBackendOption | null): typeof WALLX_PROFILE_DEFAULTS {
  // Keep the known Wall-X defaults while retaining any deployment-specific
  // profile sections added by a newer registry (for example preprocessing,
  // auth, or response metadata).  The cast keeps existing editor callers
  // strongly typed for the known sections; the runtime object is deliberately
  // wider than that historical type.
  const base = cloneJsonValue({
    pose_reference: WALLX_PROFILE_DEFAULTS.pose_reference,
    gripper_convention: WALLX_PROFILE_DEFAULTS.gripper_convention,
    gripper_calibration: WALLX_PROFILE_DEFAULTS.gripper_calibration,
    state: { ...WALLX_PROFILE_DEFAULTS.state },
    views: WALLX_PROFILE_DEFAULTS.views.map((v) => ({ ...v })),
    task_first_frame: { ...WALLX_PROFILE_DEFAULTS.task_first_frame },
    instruction: { ...WALLX_PROFILE_DEFAULTS.instruction },
    response: { ...WALLX_PROFILE_DEFAULTS.response },
  }) as Record<string, unknown>;
  const profile = option?.profile as (VlaProfileSpec & Record<string, unknown>) | undefined;
  if (!profile || typeof profile !== 'object') return base as typeof WALLX_PROFILE_DEFAULTS;

  const knownSections = new Set(['state', 'views', 'task_first_frame', 'instruction', 'response']);
  for (const [key, value] of Object.entries(profile)) {
    if (!knownSections.has(key)) base[key] = cloneJsonValue(value);
  }
  if (profile.state) {
    base.state = {
      ...(base.state as Record<string, unknown>),
      ...cloneJsonValue(profile.state as unknown as Record<string, unknown>) as Record<string, unknown>,
    };
  }
  if (profile.views) base.views = profile.views.map((v) => cloneJsonValue(v));
  if (profile.task_first_frame) {
    base.task_first_frame = {
      ...(base.task_first_frame as Record<string, unknown>),
      ...cloneJsonValue(profile.task_first_frame as unknown as Record<string, unknown>) as Record<string, unknown>,
    };
  }
  if (profile.instruction) {
    base.instruction = {
      ...(base.instruction as Record<string, unknown>),
      ...cloneJsonValue(profile.instruction as unknown as Record<string, unknown>) as Record<string, unknown>,
    };
  }
  if (profile.response) {
    base.response = {
      ...(base.response as Record<string, unknown>),
      ...cloneJsonValue(profile.response as unknown as Record<string, unknown>) as Record<string, unknown>,
    };
  }
  return base as typeof WALLX_PROFILE_DEFAULTS;
}

const vlaOptionsList = computed<VlaBackendOption[]>(
  // 平台出厂不带任何默认 VLA 端点；/config 尚未返回时同样不臆造地址，
  // 新装环境由「＋自定义 VLA 接入」保存第一个后端。
  () => {
    const all = vlmDefaults.value?.vla_options ?? [];
    const compatible = props.system0?.vla_compatible_ids ?? vlmDefaults.value?.vla_compatible_ids;
    return compatible ? all.filter((option) => compatible.includes(option.id)) : all;
  },
);
const allActionModels = computed(() => vlmDefaults.value?.vla_options ?? []);
const actionPickerOpen = ref(false);
const actionSettingsPanel = ref<InstanceType<typeof CollapsiblePanel>>();
const actionPickerSource = ref('');
const actionPickerInitialSelection = ref<string>();
const actionCompatibilityCheck = ref<'checking' | 'failed'>();
let actionCompatibilityRequest = 0;
async function refreshActionCompatibility(): Promise<void> {
  if (!props.refreshSystem0) return;
  const request = ++actionCompatibilityRequest;
  actionCompatibilityCheck.value = 'checking';
  try {
    await props.refreshSystem0();
    if (request === actionCompatibilityRequest) actionCompatibilityCheck.value = undefined;
  } catch {
    if (request === actionCompatibilityRequest) actionCompatibilityCheck.value = 'failed';
  }
}
function openActionPicker() {
  actionPickerSource.value = '';
  actionPickerInitialSelection.value = undefined;
  actionPickerOpen.value = true;
  void refreshActionCompatibility();
}
const selectedVlaOption = computed(
  () => allActionModels.value.find((o) => o.id === form.vla_backend) ?? null,
);
const selectedActionSource = computed(() => actionModelSources(allActionModels.value).find(model => model.variants.some(option => option.id === form.vla_backend)));
const vlaCompatibility = computed(() => props.system0?.vla_compatibility ?? vlmDefaults.value?.vla_compatibility ?? []);
const actionCompatibilityError = computed(() => {
  if (form.execution_scheme !== 'model') return null;
  if (actionCompatibilityCheck.value === 'checking') return tr('等待设备兼容性检查');
  if (actionCompatibilityCheck.value === 'failed') return tr('无法检查设备兼容性，请在 Action 方案中重试');
  if (!form.vla_backend || (vlmDefaults.value?.vla_options && !selectedVlaOption.value)) {
    return tr('请为当前设备选择兼容的 Action 模型连接');
  }
  const compatible = props.system0?.vla_compatible_ids ?? vlmDefaults.value?.vla_compatible_ids;
  if (compatible === undefined || compatible.includes(form.vla_backend)) return null;
  return vlaCompatibility.value.find(match => match.backend_id === form.vla_backend)?.summary
    || tr('请为当前设备选择兼容的 Action 模型连接');
});
/** 自定义协议徽标：该后端带显式 profile 覆写（纯预设条目如 default-vla 不标）。 */

const vlaEditorOpen = ref(false);
const vlaEditorReturnToPicker = ref(false);
function closeVlaEditor(saved?: VlaBackendOption) {
  vlaSaveChoiceOpen.value = false;
  vlaEditorOpen.value = false;
  if (vlaEditorReturnToPicker.value) {
    if (saved) {
      actionPickerSource.value = actionSourceId(saved);
      actionPickerInitialSelection.value = saved.id;
    }
    actionPickerOpen.value = true;
  }
  vlaEditorReturnToPicker.value = false;
}
/** 编辑中的既有条目 id；null = 新建。 */
const vlaEditingId = ref<string | null>(null);
const vlaDraft = reactive<VlaEditorDraft>(
  vlaDraftFromProfile(WALLX_PROFILE_DEFAULTS, {}),
);
const vlaAdvanced = ref(false);
const vlaProbing = ref(false);
const vlaProbe = ref<VlaProbeResult | null>(null);
/** 探测身份快照（vlaDraftIdentity 的输出，发送瞬间钉下）：探针结果绑定的草稿
 *  身份，与 vlaProbe 同生同灭——结果只对这份身份负责：
 *  F4 = 探后改草稿 → 隐藏旧配置的 RTC 探测结论；
 *  F6 = 请求在飞期间改草稿 → resolve 时跳过自动修正/自动配置/自动注册。 */
const vlaProbeIdentity = ref<string | null>(null);
const vlaSaving = ref(false);
const vlaSaveChoiceOpen = ref(false);
const vlaEditorMsg = ref<{ ok: boolean; text: string } | null>(null);

function onVlaBackendSelected() {
  // 下拉切走即收起编辑器（避免把 A 的草稿误存成 B）。
  vlaEditorOpen.value = false;
  vlaEditingId.value = null;
  vlaEditorMsg.value = null;
  vlaProbe.value = null;
  vlaProbeIdentity.value = null;
}

function openVlaEditorNew() {
  Object.assign(vlaDraft, vlaDraftFromProfile(WALLX_PROFILE_DEFAULTS, {}));
  vlaEditingId.value = null;
  vlaProbe.value = null;
  vlaProbeIdentity.value = null;
  vlaEditorMsg.value = null;
  vlaEditorOpen.value = true;
}

/** 单入口「编辑模型配置」（2026-09-15 收敛，原＋自定义/编辑当前双入口撤并）：
 *  有选中 = 编辑该配置（本机注册表的原地编辑）；无选中 = 新建。
 *  只编辑注册表，卡片信息不经此路径变更（改卡片走「编辑卡片」；加载卡片后
 *  换下拉只是本次 run 的选择）。 */
function openVlaEditor(id?: string) {
  vlaEditorReturnToPicker.value = actionPickerOpen.value;
  const option = id ? allActionModels.value.find(model => model.id === id) : selectedVlaOption.value;
  actionPickerOpen.value = false;
  if (!option) {
    openVlaEditorNew();
    return;
  }
  Object.assign(
    vlaDraft,
    vlaDraftFromProfile(effectiveVlaProfile(option), {
      id: option.id,
      label: actionConnectionLabel(option),
      uri: option.uri,
      notes: option.notes,
      transport: option.transport,
      embodiment: typeof option.embodiment === 'string' ? option.embodiment : undefined,
      model_family: typeof option.model_family === 'string' ? option.model_family : actionModelSources(allActionModels.value).find(source => source.variants.some(variant => variant.id === option.id))?.label,
      skip_first_step: option.skip_first_step,
      action_horizon: option.action_horizon,
      image_passing_mode: option.image_passing_mode,
    }),
  );
  vlaEditingId.value = option.id;
  vlaProbe.value = null;
  vlaProbeIdentity.value = null;
  vlaEditorMsg.value = null;
  vlaEditorOpen.value = true;
}

const vlaPublic = computed(() => vlaDraft.transport === 'wallx-public-v2');
const vlaWallSource = computed(() => actionSourceId({id: vlaDraft.id || 'draft', label: vlaDraft.label, uri: vlaDraft.uri, transport: vlaDraft.transport, model_family: vlaDraft.modelFamily}) === 'wall-x');
const vlaSavedEndpointAuth = computed(() => allActionModels.value.find(option => option.uri.trim() === vlaDraft.uri.trim() && option.api_key_set));
watch(() => vlaDraft.transport, (value) => {
  if (value !== 'wallx-public-v2') return;
  const clean = vlaDraftFromProfile(WALLX_PROFILE_DEFAULTS, {});
  Object.assign(vlaDraft, { pose: clean.pose, poseReference: clean.poseReference,
    leftKey: clean.leftKey, rightKey: clean.rightKey, viewEnabled: clean.viewEnabled,
    viewKeys: clean.viewKeys, firstFrame: false, sendPromptVariant: false,
    instructionKey: 'instruction', skipFirstStep: false,
    actionHorizon: 32, imagePassingMode: 'jpeg_bytes' });
});
function createActionModel(preset: string) {
  vlaEditorReturnToPicker.value = actionPickerOpen.value;
  actionPickerOpen.value = false;
  openVlaEditorNew();
  if (preset === 'wallx-api') Object.assign(vlaDraft, {
    label: 'WALLX API', uri: '',
    transport: 'wallx-public-v2', modelFamily: 'WALL', skipFirstStep: false,
    actionHorizon: 32, imagePassingMode: 'jpeg_bytes',
  });
  else {
    const source = actionModelSources(allActionModels.value).find(model => model.id === preset);
    vlaDraft.label = preset === 'custom' ? '' : source && source.id !== 'wall-x' ? tr('{0} 服务连接', { '0': source.label }) : tr('WALL X 自有服务');
    vlaDraft.modelFamily = preset === 'custom' ? '自定义' : source && source.id !== 'wall-x' ? String(source.variants[0]?.model_family || source.label) : 'WALL';
    if (source && source.id !== 'wall-x' && source.variants[0]?.transport) vlaDraft.transport = source.variants[0].transport;
  }
}
function selectActionModel(id: string) {
  const connection=actionModelSources(allActionModels.value).flatMap(model=>model.connections).find(connection=>connection.variants.some(option=>option.id===id));
  form.vla_backend = connection ? adaptedConnectionVariant(connection,vlaCompatibility.value,id).id : id;
  onVlaBackendSelected();
  actionPickerOpen.value = false;
  if (selectedVlaOption.value?.transport === 'wallx-public-v2') {
    if (form.vla_timeout_s < 60) form.vla_timeout_s = 60;
  }
}

const vlaDraftViews = computed(() =>
  VLA_CAMERAS.filter((cam) => vlaDraft.viewEnabled[cam.source]).map((cam) => ({
    source: cam.source,
    key: (vlaDraft.viewKeys[cam.source] ?? cam.source).trim() || cam.source,
  })),
);

const vlaDraftError = computed(() => {
  if (vlaDraft.poseReference === 'init_ee_pose' && !vlaDraft.gripperConvention) {
    return tr('请选择模型使用的夹爪单位');
  }
  if (!vlaDraft.label.trim()) return tr('显示名不能为空');
  const uri = vlaDraft.uri.trim();
  if (!/^wss?:\/\/.+/.test(uri)) return tr('URL 必须是 ws:// 或 wss:// 端点');
  if (!vlaDraftViews.value.length && !vlaDraft.firstFrame) {
    return tr('至少勾选一路相机，或启用任务首帧');
  }
  const keys = vlaDraftViews.value.map((v) => v.key);
  if (vlaDraft.firstFrame && !vlaDraft.firstFrameKey.trim()) return tr('任务首帧需要键名');
  if (vlaDraft.firstFrame && keys.includes(vlaDraft.firstFrameKey.trim())) {
    return tr('任务首帧键名与相机键名冲突');
  }
  if (new Set(keys).size !== keys.length) return tr('相机键名不能重复');
  if (!vlaDraft.leftKey.trim() || !vlaDraft.rightKey.trim()) return tr('左右臂状态键名不能为空');
  if (vlaDraft.leftKey.trim() === vlaDraft.rightKey.trim()) return tr('左右臂状态键名不能相同');
  if (vlaDraft.actionHorizon !== '' && (!Number.isFinite(vlaDraft.actionHorizon)
      || vlaDraft.actionHorizon < 1 || vlaDraft.actionHorizon > 1024)) {
    return tr('action horizon 必须在 [1, 1024]');
  }
  return '';
});

/** 草稿 → 数据协议 profile：保存（buildVlaUpsert）与「测试连接」
 *  （probeVlaDraft 把同一份 profile 发给 /vla/test 按它构造观测/校验回包）
 *  共用同一构造——探针测的与将来保存执行的是同一套配置，不会出现
 *  「测的是 A、存的是 B」。 */
function buildVlaProfileSpec(): VlaProfileSpec {
  return {
    ...(vlaDraft.poseReference !== 'native' ? { pose_reference: vlaDraft.poseReference } : {}),
    ...(vlaDraft.poseReference === 'init_ee_pose' && vlaDraft.gripperConvention
      ? { gripper_convention: vlaDraft.gripperConvention } : {}),
    state: {
      pose: vlaDraft.pose,
      left_key: vlaDraft.leftKey.trim(),
      right_key: vlaDraft.rightKey.trim(),
    },
    views: vlaDraftViews.value.map((v) => ({ key: v.key, source: v.source })),
    task_first_frame: {
      enabled: vlaDraft.firstFrame,
      key: vlaDraft.firstFrameKey.trim() || 'task_first_frame',
      source: vlaDraft.firstFrameSource,
    },
    instruction: {
      key: vlaDraft.instructionKey.trim() || 'instruction',
      task_key: vlaDraft.taskKey.trim() || 'task',
      prompt_variant: vlaDraft.sendPromptVariant,
    },
    response: {
      container: vlaDraft.respContainer.trim(),
      left_key: vlaDraft.respLeftKey.trim() || 'follow1_pos',
      right_key: vlaDraft.respRightKey.trim() || 'follow2_pos',
    },
  };
}

/** 草稿身份快照（F4/F6 共用，2026-09-19）：探针结果只对「发送那一刻」的草稿
 *  负责——uri/transport/协议 profile/skip_first_step 任一变（在飞编辑、探后改
 *  草稿）→ 旧探测结果不再描述当前草稿：隐藏 RTC 结论、跳过自动配置、
 *  连通不自动注册。显示名/备注/action horizon 不参与：它们不影响服务端测到
 *  的能力（horizon 是探测回包自动填的，参与身份会自我作废；新建流程「先探测
 *  后补显示名」是常态，改名不该作废探测结论）。 */
function vlaDraftIdentity(): string {
  return JSON.stringify({
    uri: vlaDraft.uri.trim(),
    transport: vlaDraft.transport,
    embodiment: vlaDraft.embodiment,
    api_key: vlaDraft.apiKey,
    skip_first_step: vlaDraft.skipFirstStep,
    image_passing_mode: vlaDraft.imagePassingMode,
    profile: buildVlaProfileSpec(),
  });
}

function buildVlaUpsert(opts: { asNew?: boolean } = {}): VlaBackendUpsert {
  const profile: VlaProfileSpec = buildVlaProfileSpec();
  return {
    // asNew（另存为新配置）：不带 id——服务端按显示名铸造新 id，落一条新记录
    // 而不是合并回正在编辑的原条目。
    ...(vlaEditingId.value && !opts.asNew ? { id: vlaEditingId.value } : {}),
    label: vlaDraft.label.trim(),
    uri: vlaDraft.uri.trim(),
    ...(vlaDraft.notes.trim() ? { notes: vlaDraft.notes.trim() } : {}),
    transport: vlaDraft.transport,
    model_family: vlaDraft.modelFamily,
    ...(vlaPublic.value ? { embodiment: vlaDraft.embodiment } : {}),
    skip_first_step: vlaDraft.skipFirstStep,
    ...(vlaDraft.actionHorizon !== '' ? { action_horizon: vlaDraft.actionHorizon } : {}),
    image_passing_mode: vlaDraft.imagePassingMode,
    // 鉴权密钥：填了才带（服务端落机密侧文件、只回尾号；空串 = 清除）。
    ...(vlaDraft.apiKey.trim() ? { api_key: vlaDraft.apiKey.trim() } : {}),
    profile,
  };
}

/** 「另存为新配置」的请求体：原条目的完整拷贝。草稿覆盖编辑器暴露的字段
 *  （显示名/URL/备注/协议勾选/跳首帧/horizon/profile），其余注册表字段——
 *  image_passing_mode、version/capabilities、preset、
 *  env_override、以及部署自带的未知扩展键——从原条目原样带过去（与本文件
 *  「unknown field survives the round trip」的取向一致）：拷贝不是半份。
 *  唯一例外（F7，2026-09-19）：profile 的未知扩展节（preprocessing/auth 等，
 *  编辑器不渲染）不随拷贝——服务端 resolve_profile 遇未知节直接 400
 *  unknown section，整包复制会让「另存为新配置」稳定失败；profile 归一化到
 *  编辑器已知五节。普通保存路径不受影响（buildVlaUpsert 本就只发五节）。
 *  不带 id：服务端按新显示名铸 id，落一条新记录，原条目一字不动。 */
function buildVlaUpsertAsNew(): VlaBackendUpsert {
  const source = vlaEditingId.value
    ? allActionModels.value.find((option) => option.id === vlaEditingId.value)
    : null;
  const upsert: VlaBackendUpsert = {
    ...(source ?? {}),
    ...buildVlaUpsert({ asNew: true }),
  };
  delete upsert.rtc;
  delete upsert.id; // 原条目整份拷进来时把 id 摘掉（buildVlaUpsert 的 asNew 已省）
  // 草稿里清空的字段不能从原条目漏进拷贝（省略键在新条目上就是未设置）。
  if (!vlaDraft.notes.trim()) delete upsert.notes;
  if (vlaDraft.actionHorizon === '') delete upsert.action_horizon;
  // profile 归一化到 UI 已知白名单（state/views/task_first_frame/instruction/
  // response）：源条目的未知扩展节不随另存拷贝（服务端 resolve_profile 遇未知
  // 节 400 unknown section，F7）。五个已知节以草稿重建值为准，深拷贝走
  // cloneJsonValue（与卡片快照同一取向：不共享 reactive 对象）。
  const knownSections = new Set(['state', 'views', 'task_first_frame', 'instruction', 'response', 'pose_reference', 'gripper_convention', 'gripper_calibration']);
  upsert.profile = Object.fromEntries(
    Object.entries(upsert.profile ?? {})
      .filter(([key]) => knownSections.has(key))
      .map(([key, value]) => [key, cloneJsonValue(value)]),
  ) as VlaProfileSpec;
  return upsert;
}

/** 推理探针段的显示文案：能拆就写「往返＝服务端 + 网络」，拆不了如实说明。
 *  与 VlaLogView 的拆分字段同源（server_infer_ms / network_ms）。
 *  失败态不在这里带错误详情——模板给了独立的红字块（连通≠配置可用，
 *  服务端拒绝要一眼看到），这里只留「跳过」的说明。 */
const vlaProbeInferText = computed(() => {
  const inference = vlaProbe.value?.inference;
  if (!inference) return '';
  if (!inference.ok) {
    return inference.skipped
      ? tr(' · 推理探针跳过（{0}）', { '0': inference.note ?? tr('未执行') })
      : '';
  }
  const roundtrip = inference.roundtrip_ms != null
    ? `${Math.round(inference.roundtrip_ms)}ms` : '?';
  if (vlaProbe.value?.rtc_check) {
    let text = tr(' · 模型往返中位数 {0}', { '0': roundtrip });
    if (inference.server_infer_ms != null) {
      text += tr(' · 服务端推理 {0} ms', { '0': Math.round(inference.server_infer_ms) });
    }
    if (inference.upstream_unattributed_ms != null) {
      text += tr(' · 上游往返未归因 {0} ms', { '0': Math.round(inference.upstream_unattributed_ms) });
    }
    return text;
  }
  if (inference.server_infer_ms != null && inference.network_ms != null) {
    return tr(' · 推理探针 {0}＝服务端 {1}ms', { '0': roundtrip, '1': Math.round(inference.server_infer_ms) })
      + tr(' + 往返开销 {0}ms', { '0': Math.round(inference.network_ms) });
  }
  return tr(' · 推理探针 {0}{1}', { '0': roundtrip, '1': inference.note ? `（${inference.note}）` : '' });
});

const vlaRtcCheckText = computed(() => {
  const check = vlaProbe.value?.rtc_check;
  if (!check) return '';
  if (check.reason === 'model_rtc_not_declared') return tr('Action 模型服务未声明 RTC，使用同步推理');
  if (check.reason === 'system0_dense_rtc_unavailable') return tr('当前 System0 RAP 未提供连续动作能力，使用同步推理');
  if (check.status === 'runtime_check_required') return tr('模型支持 RTC，启动后按实际动作前缀与装载时序确认');
  if (check.effective_limit_ms == null) return tr('模型 RTC 契约不完整，使用同步推理');
  const timing = tr('热态 {0} 拍最慢 {1} ms，RTC 有效上限 {2} ms（含 {3} ms 调度余量）', {
    '0': check.sample_count, '1': check.measured_total_ms.toFixed(1),
    '2': check.effective_limit_ms.toFixed(1), '3': check.margin_ms ?? 0,
  });
  return check.eligible
    ? tr('{0}。满足自检预算，运行时继续检测', { '0': timing })
    : tr('{0}。超出预算，自动使用同步推理', { '0': timing });
});

const vlaProbeRtcStatus = computed(() => {
  const probe = vlaProbe.value;
  if (!probe?.handshake?.ok || vlaProbeIdentity.value !== vlaDraftIdentity()
      || typeof probe.rtc_supported !== 'boolean') return '';
  return probe.rtc_supported
    ? tr('握手确认模型支持 RTC，运行时仍检查 RAP 能力与延迟预算。')
    : tr('Action 模型服务未声明 RTC，使用同步推理');
});

/** 服务端缺键错误 → 草稿字段的自动修正（2026-09-18，用户要的「不用人工去选」）。
 *  服务端对缺字段的报错形态是 error="'instruction'"——键名在引号里。这里把
 *  该键写回草稿对应字段；返回「改了什么」的清单（没改动 = 空数组，不重复
 *  修同一个键）。修正后用户再点一次「测试连接」验证闭环。 */
function autoFixVlaDraftFromServer(missing: string): string[] {
  const fixes: string[] = [];
  const cameras = new Set(VLA_CAMERAS.map((cam) => cam.source));
  if (cameras.has(missing)) {
    // 服务端要这路相机（键名 = 源名）：没勾就勾上，键名不同就改成源名。
    if (!vlaDraft.viewEnabled[missing]) {
      vlaDraft.viewEnabled[missing] = true;
      fixes.push(tr('勾选相机「{0}」', { '0': missing }));
    }
    if ((vlaDraft.viewKeys[missing] ?? missing) !== missing) {
      vlaDraft.viewKeys[missing] = missing;
      fixes.push(tr('相机键名 {0}', { '0': missing }));
    }
    return fixes;
  }
  switch (missing) {
    case 'instruction':
      if (vlaDraft.instructionKey.trim() && vlaDraft.instructionKey.trim() !== 'instruction') {
        vlaDraft.instructionKey = 'instruction';
        fixes.push(tr('指令键名 instruction'));
      }
      break;
    case 'task':
      if (vlaDraft.taskKey.trim() && vlaDraft.taskKey.trim() !== 'task') {
        vlaDraft.taskKey = 'task';
        fixes.push(tr('任务键名 task'));
      }
      break;
    case 'follow1_pos':
      if (vlaDraft.leftKey.trim() && vlaDraft.leftKey.trim() !== 'follow1_pos') {
        vlaDraft.leftKey = 'follow1_pos';
        fixes.push(tr('左臂状态键名 follow1_pos'));
      }
      break;
    case 'follow2_pos':
      if (vlaDraft.rightKey.trim() && vlaDraft.rightKey.trim() !== 'follow2_pos') {
        vlaDraft.rightKey = 'follow2_pos';
        fixes.push(tr('右臂状态键名 follow2_pos'));
      }
      break;
    default:
      break;
  }
  return fixes;
}

/** 用探针回包补齐模型声明的图像编码和未设置的 action horizon。 */
function autoConfigureVlaDraftFromProbe(): string[] {
  const applied: string[] = [];
  const probe = vlaProbe.value;
  if (!probe?.ok) return applied;
  if (probe.view_encoding
      && vlaDraft.imagePassingMode !== probe.view_encoding) {
    vlaDraft.imagePassingMode = probe.view_encoding;
    applied.push(tr('图像编码 {0}（服务端声明）', { '0': probe.view_encoding }));
  }
  if (vlaDraft.actionHorizon === ''
      && typeof probe.inference?.action_count === 'number'
      && probe.inference.action_count > 0) {
    vlaDraft.actionHorizon = probe.inference.action_count;
    applied.push(tr('action horizon {0}（服务端实测）', { '0': probe.inference.action_count }));
  }
  return applied;
}

const vlaLiveBackend = computed(() => allActionModels.value.find(model => model.id === vlaEditingId.value
  && model.uri === vlaDraft.uri.trim() && model.transport === vlaDraft.transport
  && (!vlaPublic.value || model.embodiment === vlaDraft.embodiment) && !vlaDraft.apiKey.trim()));
async function probeVlaLive() {
  const backend = vlaLiveBackend.value;
  if (!backend || vlaProbing.value) return;
  vlaProbing.value = true;
  vlaProbe.value = null;
  vlaEditorMsg.value = null;
  const identity = vlaDraftIdentity();
  try {
    const reply = await props.client.testActionModelObservation(backend);
    if (identity !== vlaDraftIdentity()) return;
    vlaProbe.value = reply;
    vlaEditorMsg.value = { ok: reply.ok, text: tr('实时观测验证{0}：{1} 帧；未执行动作', { '0': reply.ok ? tr('成功') : tr('失败'), '1': reply.inference?.action_count ?? 0 }) };
  } catch (err) {
    vlaEditorMsg.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally { vlaProbing.value = false; }
}

async function probeVlaDraft() {
  if (vlaProbing.value) return;
  vlaProbing.value = true;
  vlaProbe.value = null;
  vlaProbeIdentity.value = null;
  vlaEditorMsg.value = null;
  // 把当前草稿的协议配置一起发上去（2026-09-18）：探针按这套配置构造观测、
  // 按生产解析器校验回包——「测试连接」测的是这套配置本身。没勾任何相机
  // 也没开首帧时构不出观测，退回纯连通探测（服务端也会如实说明）。
  const probeInference = vlaDraftViews.value.length > 0 || vlaDraft.firstFrame;
  const probeOpts = probeInference
    ? { profile: buildVlaProfileSpec(), skip_first_step: vlaDraft.skipFirstStep }
    : {};
  // 发送瞬间钉下草稿身份快照（F4/F6）：回包只对这份身份负责——探测请求秒级
  // 在飞期间用户仍可改草稿，resolve 时按它判定旧结果还适不适用。
  const probeIdentity = vlaDraftIdentity();
  try {
    // 探测走草稿选中的 transport：统一服务与 harrix 的握手形状不同，
    // 写死 harrix 会把一台正常的统一服务探成"不可用"。
    vlaProbe.value = await props.client.testVlaBackend(
      vlaDraft.uri.trim(), vlaWallSource.value ? 'auto' : vlaDraft.transport || 'harrix-msgpack', {
        ...probeOpts,
        model_family: vlaDraft.modelFamily,
        ...(vlaEditingId.value && allActionModels.value.find(option => option.id === vlaEditingId.value)?.uri === vlaDraft.uri.trim() ? { backend_id: vlaEditingId.value } : {}),
        ...(vlaPublic.value ? { embodiment: vlaDraft.embodiment } : {}),
        // 统一模型服务要 Bearer；其它 transport 忽略这个字段。
        ...(vlaDraft.apiKey.trim() ? { api_key: vlaDraft.apiKey.trim() } : {}),
      });
  } catch (err) {
    vlaProbe.value = {
      ok: false,
      uri: vlaDraft.uri.trim(),
      transport: vlaDraft.transport || 'harrix-msgpack',
      error: err instanceof Error ? err.message : String(err),
    };
  } finally {
    vlaProbing.value = false;
  }
  vlaProbeIdentity.value = probeIdentity;
  const probe = vlaProbe.value;
  if (!probe?.ok || vlaDraftError.value) return;

  // 在飞编辑（F6，2026-09-19）：resolve 时草稿身份 ≠ 发送时快照 → 回包测的是
  // 另一套配置，不能把它的测量值（自动修正/自动配置）盖到当前草稿上，也不能
  // 替当前草稿背「已连通」。结果块照常展示（只跳自动动作），提示重测。
  if (vlaDraftIdentity() !== probeIdentity) {
    vlaEditorMsg.value = {
      ok: false,
      text: tr('探测期间草稿有改动，已跳过自动修正和自动配置。')
        + tr('再点一次「测试连接」验证当前草稿。'),
    };
    return;
  }

  const protocolApplied: string[] = [];
  if (probe.transport && probe.transport !== 'auto' && probe.transport !== vlaDraft.transport) {
    vlaDraft.transport = probe.transport;
    await nextTick();
    if (vlaDraft.label === 'WALL X 自有服务' && probe.transport === 'wallx-public-v2') vlaDraft.label = 'WALL X API';
    protocolApplied.push(tr('服务协议已自动识别'));
  }

  // 服务端拒绝了当前配置：给出可自动修正的键名就直接修（用户不用人工对表）。
  const missing = probe.inference && !probe.inference.ok
    ? probe.inference.server_missing_key : undefined;
  if (missing) {
    const fixes = autoFixVlaDraftFromServer(missing);
    if (fixes.length) {
      vlaEditorMsg.value = {
        ok: false,
        text: tr('已连通，但服务端要求键名「{0}」——已自动修正：{1}。', { '0': missing, '1': fixes.join('、') })
          + tr('再点一次「测试连接」验证。'),
      };
      return;
    }
  }

  // 自动补齐图像编码和 action horizon，并绑定到应用自动配置后的草稿。
  const autoApplied = [...protocolApplied, ...autoConfigureVlaDraftFromProbe()];
  vlaProbeIdentity.value = vlaDraftIdentity();

  // 适配只更新草稿，保存入口决定是新建还是覆盖。
  const inference = probe.inference;
  const inferenceUsable = !inference || inference.ok || inference.skipped;
  if (!inferenceUsable) {
    vlaEditorMsg.value = {
      ok: false,
      text: tr('已连通，但推理探针被服务端拒绝：{0}', { '0': inference?.error ?? tr('未知错误') })
        + tr('。请修正配置后再保存。'),
    };
    return;
  }
  vlaEditorMsg.value = {
    ok: true,
    text: tr('已连通{0}', { '0': autoApplied.length ? tr('（已自动配置：{0}）', { '0': autoApplied.join('、') }) : '' })
      + tr('。请保存配置以应用。'),
  };
}

function applyVlaOptions(payload: { vla_options?: VlaBackendOption[]; vla_default?: string }) {
  if (!payload.vla_options) return;
  // 注册表写接口回包只带 vla_* 两个键：在既有 /config 缓存上原位合并，
  // 避免把类型收窄成不完整的 ConfigPayload。
  if (vlmDefaults.value) {
    vlmDefaults.value = {
      ...vlmDefaults.value,
      vla_options: payload.vla_options,
      ...(payload.vla_default ? { vla_default: payload.vla_default } : {}),
    };
  } else {
    // /config 尚未到达的极端时序：触发一次全量拉取，类型保持完整。
    void props.client.config().then((cfg) => {
      vlmDefaults.value = cfg;
    }).catch(() => { /* 下一次 /config 轮询仍会带上 */ });
  }
}

function reconcileVlaSelection(cfg: ConfigPayload, state?: System0StatePayload | null, adaptToDevice = true): void {
  const options = cfg.vla_options;
  if (!options) return;
  const preferred = String(form.vla_backend ?? '').trim().toLowerCase();
  if (!preferred) return; // A card with an unavailable dependency requires an explicit model selection.
  const registered = options.some(option => option.id === preferred);
  if (registered && !adaptToDevice) {
    form.vla_backend = preferred;
    return;
  }
  const fallback = [state?.vla_backend, cfg.saved_settings?.vla_backend, cfg.vla_default]
    .find(id => options.some(option => option.id === id));
  const compatible = state?.vla_compatible_ids ?? cfg.vla_compatible_ids;
  if (compatible !== undefined) {
    const available = compatible.filter(id => options.some(option => option.id === id));
    const adapted = compatibleActionBackend(options, available, preferred, fallback);
    form.vla_backend = adapted || (registered ? preferred : '');
  } else {
    form.vla_backend = registered ? preferred : options.find(option => option.id === fallback)?.id || '';
  }
}

async function refreshVlaCatalog(): Promise<ConfigPayload | null> {
  try {
    const cfg = await props.client.config();
    vlmDefaults.value = cfg;
    return cfg;
  } catch {
    return null;
  }
}

async function syncSystem0Vla(state: System0StatePayload): Promise<void> {
  const cfg = await refreshVlaCatalog();
  if (cfg) reconcileVlaSelection(cfg, props.system0 ?? state);
}

async function onSystem0Changed(state: System0StatePayload): Promise<void> {
  emit('system0-changed', state);
  await syncSystem0Vla(state);
}

/** 机配保存状态（System0Panel 推上来）：按钮已挪到卡片区下方，这里只转存
 *  状态并转交点击——机配草稿仍由 System0Panel 独占。 */
const system0PanelRef = ref<InstanceType<typeof System0Panel> | null>(null);
const system0SaveState = ref<System0SaveState | null>(null);
async function saveDeviceSettings(): Promise<void> {
  if (props.busy || sending.value || system0SaveState.value?.status === 'saving') return;
  try { await system0PanelRef.value?.save(); } catch { /* Panel owns the visible save error. */ }
}
function onSystem0SaveState(state: System0SaveState): void {
  system0SaveState.value = state;
}

/* ── 保存平台运行默认设置（卡片区下方整行按钮）────────────────────────────
 * 它保的是「整页默认」：平台托管的那批 /settings 键（录制/执行方案/Watcher/
 * 判定/纠错…）+ System 0 的主从端与场景。所以按钮可点性也必须看整页——
 * 只看机配 dirty 会让「改了录制视频按不动」，而恒定可点又会让人不知道
 * 有没有东西要存。
 *
 * 判定方式是**影子账本**而不是「上次保存时的快照」：挂载时、以及任何外部
 * 写回（老服务端无保存接口 → 回落 /settings；大脑 3s 轮询写回）之后，把
 * 服务端当前值重新记成基准。这样只有操作员真的改了东西，按钮才亮。 */
const platformBaseline = ref<string>('');

/** 参与平台默认的表单字段：整页「运行偏好」部分，排除指令/计划队列这类
 * 任务内容（它们存草稿不存默认）、纯 WebUI 偏好（弹窗壳、语音开合等，
 * 有各自的 Shadow 同步），以及密钥/端点这类单机信息。 */
const PLATFORM_DEFAULT_KEYS = [
  // 运行骨架
  'execution_scheme', 'start_teleop', 'master_follow', 'home_on_stop',
  'home_on_stop_triggers', 'home_duration_s', 'recording', 'recording_mode', 'auto_upload',
  'record_skip_replay_adjust', 'record_skip_reason_input', 'record_skip_pause',
  'record_skip_vla_wait', 'upload_prefix', 'rtc', 'enforce_stop', 'correction',
  // 接管
  'takeover_replay', 'takeover_replay_speed_ratio', 'takeover_parallel_reason',
  'takeover_reason_required', 'takeover_judge_equivalent',
  'takeover_judge_equivalent_state', 'takeover_on_error',
  'error_reason_required', 'complete_reason_required', 'correction_reason_required',
  // 判定（Watcher 方案 + 三个头的参数）
  'watcher_type', 'watcher_scheme_id', 'watcher_states', 'judge_initial_frame',
  'human_assist', 'judge_interval_s', 'judge_during_takeover',
  'human_confirm_n', 'link_confirm_n', 'link_confirm_window', 'link_prompt_profile',
  'mistake_confirm_n', 'correction_cycles', 'max_corrections_per_step',
  'home_judge', 'home_judge_settle_s', 'home_judge_tolerance_deg',
  'home_judge_pos_tol_m', 'home_judge_auto_calibrate',
  'motion_judge', 'motion_judge_timeout_s', 'thinking_judge', 'thinking',
  // Monitor 方案
  'monitor', 'monitor_thinking', 'monitor_thinking_long', 'mid_term_s',
  'long_term_midterms', 'watch_rules', 'long_memory_bridge', 'long_memory_builtin',
  'monitor_vlm_base_url', 'monitor_vlm_model',
  // 模型执行
  'cycles', 'vla_backend', 'vla_timeout_s', 'grounding_prompt', 'grounding_threshold',
] as const;

/** 当前表单的「平台默认」指纹。只取 form 里真实存在的键——版本差异（新键
 *  尚未水合 / 老服务端无此键）不会伪造出「有改动」。 */
function platformDefaultsFingerprint(): string {
  const record = form as unknown as Record<string, unknown>;
  const picked: Record<string, unknown> = {};
  for (const key of PLATFORM_DEFAULT_KEYS) {
    // 统一成 'null'：undefined 会被 JSON.stringify 丢掉，基准与现值就对不齐了。
    if (key in record) picked[key] = record[key] ?? null;
  }
  return JSON.stringify(picked);
}

/** 以当前表单为新的「已保存」状态。判定方式这里单独收口：注册表/方案水合会
 *  在首屏之后（异步 /watcher-schemes）改写它，那不是操作员的改动。 */
function rememberPlatformBaseline(): void {
  platformBaseline.value = platformDefaultsFingerprint();
  adoptSchemeDerivedWatcherType();
}
let platformBaselineWatcherType = form.watcher_type;

function setBaselineWatcherType(next: WatcherType): void {
  platformBaselineWatcherType = next;
  if (!platformBaseline.value) return;
  const base = JSON.parse(platformBaseline.value) as Record<string, unknown>;
  if (!('watcher_type' in base) || base.watcher_type === next) return;
  base.watcher_type = next;
  platformBaseline.value = JSON.stringify(base);
}

/** 判定方式的 wire 类型是方案的派生值（异步注册表到位后会对齐一次）：
 *  只有「没有本机草稿、纯靠水合从服务端带出」的方案会被这样改写一次，
 *  把基准跟过去，别让首屏就亮「有未保存改动」。其余键动过就是真改动。 */
function adoptSchemeDerivedWatcherType(): void {
  if (!storedKeys.has('watcher_type')) setBaselineWatcherType(form.watcher_type);
}

watch(() => form.watcher_type, (next) => {
  if (!platformBaselineReady.value || !platformDefaultsDirty.value) return;
  if (next === platformBaselineWatcherType || storedKeys.has('watcher_type')) return;
  setBaselineWatcherType(next);
});

const GATED_DEFAULT_KEYS = new Set<string>(['recording', 'home_on_stop', 'takeover_replay']);

/** 服务端侧键名与表单字段不总同名（/settings 存 watcher_scheme，表单叫
 *  watcher_scheme_id；接管等效判定的目标判定表单叫 takeover_judge_state）。 */
const PLATFORM_SETTINGS_ALIASES: Record<string, string> = {
  watcher_scheme: 'watcher_scheme_id',
  takeover_judge_equivalent_state: 'takeover_judge_state',
};

/** 记下「平台已有的那套」作为按钮基准，只读不改表单。
 *
 *  基准要回答的是「屏幕上报的这套 vs 平台已存的那套」，不是「这次水合改了
 *  什么」——所以这里的每个键都拿服务端已落盘值（缺省 = 出厂默认），而表单
 *  这边只取现值，绝不在这里写回任何字段（灌值是挂载期水合的活，改字段只会
 *  让一笔本不存在的改动冒出来）。
 *
 *  已知不在 /settings 里的键用各自数据源：VLA 选择存 /vla/backends、主从
 *  跟随走独立端点；能力门控的开关（无关节归零的机型上「结束归零」被强制
 *  关）一律以门控后的现值为准。最后兜一道：水合期若某键已被改成别的值
 *  （门控/按方案纠偏），以改后的现值为基，免得一进页面就亮「有改动」。 */
let platformMounted = false;
/** 记下「平台已有的那套」作为按钮基准。必须等挂载期水合跑完：注册表、门控、
 *  草稿迁移都会改表单字段（判定方式按方案纠偏就是典型），抢在那之前记账，
 *  基准会停在半路的值上，页面一打开就显示「有未保存改动」。 */
function rememberPlatformBaselineFromServer(): void {
  adoptPlatformBaselineFromServer();
  platformBaselineReady.value = true;
}
function adoptPlatformBaselineFromServer(): void {
  const record = form as unknown as Record<string, unknown>;
  if (!record) return;
  const saved = savedPlatformSettings.value;
  const hasSaved = Object.keys(saved).length > 0;
  const picked: Record<string, unknown> = {};
  for (const key of PLATFORM_DEFAULT_KEYS) {
    if (!(key in record)) continue;
    const sourceKey = Object.keys(PLATFORM_SETTINGS_ALIASES).find((k) => PLATFORM_SETTINGS_ALIASES[k] === key) ?? key;
    const remote = saved[sourceKey] ?? (hasSaved ? saved[key] : undefined);
    if (key === 'master_follow') picked[key] = followSaved.value ?? form.master_follow;
    else if (key === 'cycles') picked[key] = cyclesClamped.value;
    else if (GATED_DEFAULT_KEYS.has(key)) picked[key] = record[key];
    else if (key === 'vla_backend') {
      // VLA 选择存 /vla/backends（不在 /settings）：以本机草稿里仍然存在的
      // 条目为准；草稿里那条已下架才退回平台默认/首个可用项。空串/未选也按
      // 现值为准——不在这里替人「选一个」，否则一进页面就凭空多出一笔改动。
      const draft = record[key];
      const stillListed = allActionModels.value.some((o) => o.id === draft);
      picked[key] = typeof draft === 'string' && (draft === '' || stillListed)
        ? draft
        : (vlmDefaults.value?.vla_default || vlaOptionsList.value[0]?.id || draft || null);
    }
    else if (remote !== undefined && remote !== null) {
      // 只记服务端值、不改表单：灌值是页面开头水合的事，基准要回答的是
      // 「这台浏览器现在这套 vs 平台已有默认」，水合期悄悄改某个键（比如按
      // 方案纠偏判定方式）不该被算成操作员的改动，也不该反过来改写表单。
      const coerced = coerceLiveSetting(key, remote);
      picked[key] = coerced !== undefined ? coerced : record[key];
    } else picked[key] = record[key];
  }
  for (const key of PLATFORM_DEFAULT_KEYS) if (key in picked) picked[key] ??= null;
  // 挂载期（宿主水合还没跑完）现值还不是终值，不拿它兜底；挂载完成后以
  // 水合后的现值为准——水合本身会改的只有门控/派生这类键，它们不是改动。
  platformBaseline.value = JSON.stringify(platformMounted
    ? { ...picked, ...(JSON.parse(platformDefaultsFingerprint()) as Record<string, unknown>) }
    : picked);
  adoptSchemeDerivedWatcherType();
}

function refreshPlatformBaseline(): void {
  if (!platformBaselineReady.value) {
    if (platformMounted) rememberPlatformBaselineFromServer();
    return;
  }
  // 页面已经说过「有未保存改动」时，外部写回只更新服务端快照、不抹掉这条
  // 提示——操作员手上那笔改动还没存，不能因为一次后台轮询就变回「已是最新」。
  if (platformDefaultsDirty.value) return;
  rememberPlatformBaseline();
}

/** 原始比较（先声明，供 refresh 使用）：页面加载完成前一律视为「无改动」，
 *  免得 /settings 还没回来的空窗里按钮先蓝着闪一下。 */
const platformDefaultsDirty = computed(() => (platformBaselineReady.value
  ? platformDefaultsFingerprint() !== platformBaseline.value
  : false));

type PlatformDefaultsSaveState = 'idle' | 'saving' | 'saved' | 'error';
const platformSaveState = ref<PlatformDefaultsSaveState>('idle');
const platformSaveError = ref<string | null>(null);
let platformFlashTimer: number | undefined;

const defaultsDirty = platformDefaultsDirty;
const defaultsSaving = computed(() => platformSaveState.value === 'saving'
  || (!props.deviceSettingsTarget && system0SaveState.value?.status === 'saving'));
const defaultsFailed = computed(() => platformSaveState.value === 'error'
  || (!props.deviceSettingsTarget && system0SaveState.value?.status === 'error'));
const defaultsDone = computed(() => !defaultsDirty.value && !defaultsSaving.value && !defaultsFailed.value);
const defaultsError = computed(() => platformSaveError.value ?? (!props.deviceSettingsTarget ? system0SaveState.value?.error : null) ?? null);
const defaultsButtonLabel = computed(() => {
  if (defaultsSaving.value) return tr('保存中…');
  if (defaultsFailed.value) return tr('保存失败，重试');
  if (!defaultsDirty.value) return tr('平台运行默认已是最新');
  return tr('保存平台运行默认设置');
});
const defaultsButtonTitle = computed(() => (defaultsSaving.value
  ? tr('正在写入平台默认…')
  : !defaultsDirty.value
    ? tr('修改运行设置后即可保存为平台默认')
    : props.deviceSettingsTarget ? tr('将当前运行参数保存为默认；设备配置在设置中心单独保存。') : tr('把当前表单与 System 0 执行层的主/从端、仿真场景选择存成平台默认——下次打开页面、下次发车都用这套')));

/** 保存：先落本机草稿（下次打开就是这套），再按序提交——机配（主从端/场景）
 *  走 System0Panel 自己的接口，表单默认走 /settings。任一步失败都不改基线，
 *  按钮允许重试，回执里给出原因。 */
async function savePlatformDefaults(): Promise<void> {
  if (defaultsSaving.value || props.busy || sending.value) return;
  if (platformFlashTimer !== undefined) window.clearTimeout(platformFlashTimer);
  platformSaveError.value = null;
  platformSaveState.value = 'saving';
  try {
    const cfg = await refreshVlaCatalog();
    if (cfg) reconcileVlaSelection(cfg, props.system0, false);
    persistLocalDraft();
    if (!props.deviceSettingsTarget && system0SaveState.value?.dirty) await system0PanelRef.value?.save();
    const runDefaults = Object.fromEntries(Object.entries(buildRunSettings()).filter(([key]) => !key.startsWith('asr_')));
    const reply = await props.client.saveSettings(runDefaults);
    if (!reply.ok) throw new Error(tr('服务端未确认保存，请重试。'));
    // 服务端可能对个别键做了归一（clamp/换算）：重新读一次作为新基线，
    // 免得「存完却还亮着」。
    try {
      savedPlatformSettings.value = asSettingsRecord((await props.client.settings()).settings);
      hydrateMonitorSavedSecret(savedPlatformSettings.value);
    } catch { /* 读不回就以本机为准 */ }
    rememberPlatformBaseline();
    platformSaveState.value = 'saved';
    platformFlashTimer = window.setTimeout(() => {
      if (platformSaveState.value === 'saved') platformSaveState.value = 'idle';
    }, 2400);
  } catch (err) {
    platformSaveError.value = err instanceof Error ? err.message : String(err);
    platformSaveState.value = 'error';
  }
}

/** 服务端已落盘的平台默认（/settings 快照）：按钮基准的权威来源。 */
const savedPlatformSettings = shallowRef<Record<string, unknown>>({});
/** 是否已经拿到过服务端快照。没拿到之前表单里全是本机草稿，基准还没意义。 */
const platformBaselineReady = ref(false);
// 机型门控只在「机器做不了」时把开关锁到 false；从 false 变 true 一定是人点的。
for (const key of GATED_DEFAULT_KEYS) {
  watch(() => form[key as 'recording'], (next) => {
    if (next !== false) return;
    if (!platformBaselineReady.value || !platformBaseline.value) return;
    const base = JSON.parse(platformBaseline.value) as Record<string, unknown>;
    if (!(key in base) || base[key] === next) return;
    // 只收下「机器做不了」的关：先等能力快照落地，且确认这台机确实不支持。
    if (!gatedOffByMachine(key)) return;
    base[key] = next;
    platformBaseline.value = JSON.stringify(base);
  });
}

function gatedOffByMachine(key: string): boolean {
  const profile = selectedSystem0Profile.value;
  if (!profile) return false;
  if (key === 'recording') return profile.recording_available === false;
  if (key === 'home_on_stop') return profile.joint_zero_available !== true;
  if (key === 'takeover_replay') return profile.takeover_replay_available === false;
  return false;
}
const asSettingsRecord = (value: unknown): Record<string, unknown> => ({ ...(value as Record<string, unknown> | null) });
onMounted(async () => {
  try {
    savedPlatformSettings.value = asSettingsRecord((await props.client.settings()).settings);
    hydrateMonitorSavedSecret(savedPlatformSettings.value);
  } catch {
    // 老服务端没有 /settings：退化成「本机草稿即基准」，按钮至少可用。
    savedPlatformSettings.value = {};
  }
  platformMounted = true;
  rememberPlatformBaselineFromServer();
});
onBeforeUnmount(() => {
  if (platformFlashTimer !== undefined) window.clearTimeout(platformFlashTimer);
});

watch(() => system0ExecutionId(props.system0), () => {
  if (props.system0) void syncSystem0Vla(props.system0);
});


/** 新建和另存同时检查显示名及生成的 ID；原地编辑只豁免当前条目。 */
function vlaLabelCollision(opts: { includeSelf?: boolean } = {}): VlaBackendOption | null {
  const label = vlaDraft.label.trim();
  if (!label) return null;
  const slug = label.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
  return allActionModels.value.find((option) => {
    // 默认跳过正在原地编辑的那条（按条目 id 豁免，不按 slug——改名后 id 就
    // 不再是名字的 slug 了）。
    if (!opts.includeSelf && vlaEditingId.value && option.id === vlaEditingId.value) return false;
    return option.label === label || (slug !== '' && option.id === slug);
  }) ?? null;
}

function onVlaSaveClick() {
  if (vlaDraftError.value || vlaSaving.value) return;
  if (!vlaEditingId.value) {
    void saveVlaDraft();
    return;
  }
  vlaSaveChoiceOpen.value = true;
}

function confirmVlaOverwrite() {
  vlaSaveChoiceOpen.value = false;
  void saveVlaDraft();
}

function confirmVlaSaveAsNew() {
  vlaSaveChoiceOpen.value = false;
  void saveVlaDraftAsNew();
}

async function saveVlaDraft() {
  if (vlaDraftError.value || vlaSaving.value) return;
  const collision = vlaLabelCollision();
  if (collision) {
    vlaEditorMsg.value = {
      ok: false,
      text: tr('显示名「{0}」已被「{1}」使用，请换一个显示名', { '0': vlaDraft.label.trim(), '1': collision.label }),
    };
    return;
  }
  vlaSaving.value = true;
  vlaEditorMsg.value = null;
  try {
    const payload = await props.client.saveVlaBackend({
      ...buildVlaUpsert(),
      ...(!vlaEditingId.value ? { create_only: true } : {}),
    });
    if (!payload.ok || !payload.backend) {
      throw new Error(payload.error || tr('保存失败'));
    }
    applyVlaOptions(payload);
    await refreshActionCompatibility();
    if (!vlaEditorReturnToPicker.value) {
      form.vla_backend = payload.backend.id;
      if (payload.backend.transport === 'wallx-public-v2') { form.vla_timeout_s = Math.max(60, form.vla_timeout_s); }
    }
    // 密钥已落到机密侧：清掉表单里的明文，只留服务端回的「已设置 + 尾号」。
    vlaDraft.apiKey = '';
    closeVlaEditor(payload.backend);
  } catch (err) {
    vlaEditorMsg.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    vlaSaving.value = false;
  }
}

/** 另存为新配置（2026-09-17）：把当前表单落成一条新注册表条目，正在编辑的
 *  原条目一字不动——「复制一份再改参」不必再手工抄。与「保存配置」的区别只
 *  在不带 id（服务端按新显示名铸新 id），且连原条目的名称也参与同名检查。 */
async function saveVlaDraftAsNew() {
  if (vlaDraftError.value || vlaSaving.value) return;
  const collision = vlaLabelCollision({ includeSelf: true });
  if (collision) {
    vlaEditorMsg.value = {
      ok: false,
      text: collision.id === vlaEditingId.value
        ? tr('另存为新配置需要先改「显示名」：当前仍与原配置同名，同名保存只会覆盖原配置')
        : tr('显示名「{0}」已被「{1}」使用，请换一个显示名', { '0': vlaDraft.label.trim(), '1': collision.label }),
    };
    return;
  }
  vlaSaving.value = true;
  vlaEditorMsg.value = null;
  try {
    const payload = await props.client.saveVlaBackend({ ...buildVlaUpsertAsNew(), create_only: true });
    if (!payload.ok || !payload.backend) {
      throw new Error(payload.error || tr('保存失败'));
    }
    applyVlaOptions(payload);
    await refreshActionCompatibility();
    if (!vlaEditorReturnToPicker.value) {
      form.vla_backend = payload.backend.id;
      if (payload.backend.transport === 'wallx-public-v2') { form.vla_timeout_s = Math.max(60, form.vla_timeout_s); }
    }
    vlaDraft.apiKey = '';
    vlaEditingId.value = payload.backend.id;
    vlaEditorMsg.value = {
      ok: true,
      text: tr('已另存为新配置「{0}」；原配置未改动，仍在模型卡片中可选', { '0': payload.backend.label }),
    };
    closeVlaEditor(payload.backend);
  } catch (err) {
    vlaEditorMsg.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    vlaSaving.value = false;
  }
}

async function deleteVlaEntry() {
  if (!vlaEditingId.value || vlaSaving.value) return;
  if (!window.confirm(tr('删除 VLA 配置「{0}」？', { '0': vlaDraft.label || vlaEditingId.value }))) return;
  vlaSaving.value = true;
  vlaEditorMsg.value = null;
  try {
    const payload = await props.client.deleteVlaBackend(vlaEditingId.value);
    if (!payload.ok) throw new Error(payload.error || tr('删除失败'));
    applyVlaOptions(payload);
    await refreshActionCompatibility();
    if (form.vla_backend === payload.deleted) {
      form.vla_backend = payload.vla_default ?? vlaOptionsList.value[0]?.id ?? form.vla_backend;
    }
    vlaEditorMsg.value = { ok: true, text: tr('已删除 {0}', { '0': payload.deleted }) };
    closeVlaEditor();
    vlaEditingId.value = null;
  } catch (err) {
    vlaEditorMsg.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    vlaSaving.value = false;
  }
}

/* Monitor 方案栏的折叠摘要（Monitor 2026-09）：一栏说清"开没开、多久一段、
 *  写了几条规则"——折叠状态下不用展开就能核对。 */
const monitorSummary = computed(() => {
  if (form.monitor !== 'mid_term') return tr('关 · 无中期观察');
  const rules = form.watch_rules.split('\n').map((line) => line.trim()).filter(Boolean).length;
  const overlap = windowSeconds.value / midTermSeconds.value;
  return tr('中期 · {0}s/{1}s', { '0': midTermSeconds.value, '1': windowSeconds.value })
    + `${overlap > 1 ? tr('（重叠 {0}×）', { '0': overlap.toFixed(1) }) : ''}`
    + `${form.monitor_thinking ? tr(' · 思考') : ''}`
    + ` · ${rules > 0 ? tr('{0} 条规则', { '0': rules }) : tr('无规则')}`;
});

const watcherSummary = computed(() => {
  const laneParts = [
    form.long_memory_bridge && tr('大脑长期记忆'),
    monitorLongMemory.value && tr('Monitor 长期摘要'),
  ].filter(Boolean).join(' + ');
  const lanes = laneParts ? ` · ${laneParts}` : '';
  if (judgeChoice.value === 'human') {
    // 人工判定弹窗摘要（组在「Watcher 方案 · 人工」面板内）：只列 Watcher 能力
    // 还启用的理由必填行。
    const matrixOn = [
      completeStateOn.value && form.complete_reason_required && tr('完成'),
      errorStateOn.value && form.error_reason_required && tr('失败'),
      mistakeEnabled.value && form.correction_reason_required && tr('纠偏'),
    ].filter(Boolean) as string[];
    return tr('人工 · 点击判定 · 弹窗{0}{1} · 理由必填·{2}{3}', { '0': judgeDialogToast.value ? tr('吐司') : tr('整页'), '1': judgeVoiceAutoSend.value ? tr('·自动发') : "", '2': matrixOn.length ? matrixOn.join("/") : tr('无'), '3': lanes });
  }
  if (judgeChoice.value === 'rules') {
    const activeRules = [
      form.home_judge ? tr('归位判完成') : '',
      form.motion_judge ? tr('无运动判失败') : '',
    ].filter(Boolean).join(' · ');
    return tr('规则 · {0}{1}{2}', { '0': activeRules || tr('未启用规则'), '1': form.human_assist ? tr(' · 人工辅助') : '', '2': form.enforce_stop ? '' : tr(' · 影子') });
  }
  const judge = form.correction ? tr('模型 · 纠错') : tr('模型');
  return `${judge}${form.home_judge ? tr(' · 规则兜底') : ''}${form.enforce_stop ? '' : tr(' · 影子')}${lanes}`;
});

// Each tag explains only its own setting; full group summaries stay accessible.
type SettingTag = { text: string; title: string };
const settingTag = (text: string, title: string): SettingTag => ({ text, title });
const tags = (items: (SettingTag | false)[]) => items.filter((item): item is SettingTag => !!item);
const shortName = (name: string) => name.length > 16 ? `${name.slice(0, 15)}…` : name;
const systemSettingsTags = computed(() => tags([
  settingTag(tr(form.recording ? '录制' : '不录'), tr(form.recording ? '本次任务录制视频' : '本次任务不录制视频')),
  form.recording && form.auto_upload && settingTag(tr('上传'), tr('配置自己的云存储后，任务收尾可自动上传标准 bag。未配置时只保存在本地。')),
  settingTag(tr(form.home_on_stop ? '归零' : '保位'), tr(form.home_on_stop ? '任务结束动作：按已选结束类型自动归零' : '任务结束后保持当前位置')),
  settingTag(tr(asrOn.value ? '语音开' : '语音关'), tr(asrOn.value ? '已开启语音识别' : '语音识别未开启')),
  !!form.grounding_prompt.trim() && settingTag(tr('目标识别'), form.grounding_prompt.trim()),
]));
const teleopSettingsTags = computed(() => tags([
  settingTag(tr(followDraft.value ? '主从跟随' : '跟随关'), tr(followDraft.value ? '已开启主从跟随' : '未开启主从跟随')),
  gripperDraft.value && settingTag(tr('夹爪反转'), tr('已反转遥操夹爪的开合方向')),
  !takeoverCapable.value ? settingTag(tr('无接管（人工）'), tr('人工执行方案不提供模型接管'))
    : form.takeover_reason_required ? settingTag(tr('理由必填'), tr('填写理由后才交权。'))
    : form.takeover_replay ? settingTag(tr('接管回放 {0}×', { '0': replaySpeedRatioSend.value }), tr('接管后可通过轨迹回放调整位置，速度 {0}×', { '0': replaySpeedRatioSend.value }))
    : settingTag(tr('直接接管'), tr('无需填写理由，直接切换到人工遥操')),
]));
const runParamsTags = computed(() => tags(form.execution_scheme === 'manual'
  ? [settingTag(tr('人工遥操'), tr('由人工遥操执行，不调用动作模型'))] : [
  settingTag(shortName(selectedVlaOption.value ? vlaShort.value.replace(/\s+MaaS$/i, '') : tr('没有兼容模型')), selectedVlaOption.value ? vlaShort.value : tr('没有兼容模型')),
  settingTag(tr('{0} 轮', { '0': cyclesClamped.value }), tr('控制周期数：{0}', { '0': cyclesClamped.value })),
  form.start_teleop && settingTag(tr('遥操启动'), tr('以遥操启动')),
  form.rtc && settingTag('RTC', vlaRtcReason.value),
]));
const watcherTags = computed(() => tags([
  settingTag(tr(judgeChoice.value === 'human' ? '人工' : judgeChoice.value === 'rules' ? '规则' : '模型'), tr(judgeChoice.value === 'human' ? '由人工判定任务结果' : judgeChoice.value === 'rules' ? '根据已启用的规则判定任务结果' : '由视觉模型判定任务结果')),
  judgeChoice.value === 'human' && settingTag(tr(judgeDialogToast.value ? '浮窗' : '整页'), tr(judgeDialogToast.value ? '通过浮窗进行人工判定' : '通过整页进行人工判定')),
  judgeChoice.value === 'rules' && form.home_judge && settingTag(tr('归位'), tr('归位判完成')),
  judgeChoice.value === 'rules' && form.motion_judge && settingTag(tr('运动'), tr('无运动判失败')),
  judgeChoice.value === 'link' && form.correction && settingTag(tr('纠错'), tr('允许模型在执行过程中发起纠偏')),
  judgeChoice.value !== 'rules' && form.long_memory_bridge && settingTag(tr('长期记忆'), tr('将大脑保存的长期记忆作为历史上下文')),
  judgeChoice.value !== 'rules' && monitorLongMemory.value && settingTag(tr('中期摘要'), tr('将 Monitor 生成的长期摘要作为历史上下文')),
  judgeChoice.value === 'link' && form.home_judge && settingTag(tr('规则兜底'), tr('使用归位规则辅助模型判定完成')),
  judgeChoice.value !== 'human' && !form.enforce_stop && settingTag(tr('影子'), tr('只记录判定结果，不自动停止任务')),
]));
const monitorTags = computed(() => tags(form.monitor !== 'mid_term'
  ? [settingTag(tr('关闭'), tr('未开启中期观察'))] : [
  settingTag(tr('中期'), tr('已开启独立的中期观察通道')),
  settingTag(`${midTermSeconds.value}s / ${windowSeconds.value}s`, tr('每 {0} 秒观察一次，每次查看最近 {1} 秒的画面', { '0': midTermSeconds.value, '1': windowSeconds.value })),
  form.monitor_thinking && settingTag(tr('思考'), tr('中期观察启用模型思考')),
  settingTag(form.watch_rules.split('\n').filter(line => line.trim()).length
    ? tr('{0} 条规则', { '0': form.watch_rules.split('\n').filter(line => line.trim()).length }) : tr('无规则'), form.watch_rules.trim() || tr('未设置中期观察规则')),
]));

/* ── 生成任务卡片（专业模式 → 执行模式（collector）的交付通道）─────────────────
 * 技术员把当前表单（指令 + 全部参数分组）打包成卡：TaskCardDialog 负责用途/
 * 标题/注意事项与保存复制，此处只组装 props——
 *   - 指令块：form.mode 双形态原样（single 的 instruction/task/detail 或队列）；
 *   - 分组：cardGroups——固定按「指令（队列）文本 / 系统设置 / 运动执行方案 /
 *     Watcher 方案 / XR-Harness 配置 / System0 执行层」大纲组织；平台默认不额外
 *     注入，Watcher VLM URL 只在 Watcher 组出现一次；
 *   - VLA 后端定义：选中条目的注册表形状（含 profile 覆写）——数采机导入时经
 *     saveVlaBackend 重注册，卡里的 vla_backend id 才解析得到。 */
const cardDialogOpen = ref(false);
const cardVlaNote = ref<string | null>(null);

const cardInstructionBlock = computed(() => ({
  // Agent 档没有平台参数卡:折成 single,主文本取下发话术,便于直接复用成卡片种子。
  mode: form.mode === 'agent' ? ('single' as const) : form.mode,
  instruction: form.mode === 'agent' ? agentInstruction.value : form.instruction,
  task: form.task,
  detail: form.detail,
  steps: instructionList.value,
}));
/** 卡片参数分组与页面六大主 group 同构；instruction 顶层字段仍是运行协议的
 * 规范化载体，group 是可读投影。平台默认/顶栏 LLM 不在这里自动补入。 */
const cardGroups = computed(() => buildConfigGroups());

/** 选中 VLA 条目 → 注册表 upsert 形状（无覆写字段省略；人工遥操无 VLA 不带）。
 *  随卡片下发：数采机导入经 saveVlaBackend 重注册，vla_backend id 才解析得到。 */
const selectedVlaBackendDef = computed<Record<string, unknown> | null>(() => {
  if (form.execution_scheme !== 'model') return null;
  const option = selectedVlaOption.value;
  if (!option) return null;
  // 任务卡必须是可迁移的 VLA 接入定义，而不是只记一个 backend id。
  // 将服务端 registry 条目的所有连接字段连同「生效 profile」（预设默认与
  // 覆写合并后的完整数据协议）一起落卡；这样另一台机器人无需猜测 URL、协议、
  // 状态/相机键名或响应布局即可重注册并运行。
  const raw = cloneJsonValue(option) as Record<string, unknown>;
  // The raw profile is a partial override.  Replace only that field with the
  // fully resolved, portable profile; every other registry key is kept as-is,
  // including fields this WebUI version does not know about yet.
  delete raw.profile;
  return {
    ...raw,
    id: option.id,
    label: option.label,
    uri: option.uri,
    transport: option.transport ?? 'harrix-msgpack',
    rtc: option.rtc === true,
    image_passing_mode: option.image_passing_mode ?? 'base64',
    profile: effectiveVlaProfile(option),
  };
});

/**
 * Saving an imported/old card must not erase its embedded VLA definition just
 * because this machine has not installed that backend (or /config is briefly
 * unavailable).  A currently selected registry entry remains authoritative;
 * otherwise retain the edited card's original definition for model execution.
 * Switching to manual execution is the explicit way to remove the dependency.
 */
function vlaBackendDefForCardSave(existing: TaskCard): Record<string, unknown> | null {
  if (selectedVlaBackendDef.value) return selectedVlaBackendDef.value;
  if (form.execution_scheme !== 'model') return null;
  const original = existing.vla_backend_def;
  if (!original || typeof original !== 'object' || Array.isArray(original)) return null;
  return cloneJsonValue(original) as Record<string, unknown>;
}

async function openCardDialog(): Promise<void> {
  cardVlaNote.value = null;
  await refreshCardSystem0Group();
  if (form.execution_scheme === 'model') {
    const cfg = await refreshVlaCatalog();
    if (cfg) reconcileVlaSelection(cfg, props.system0, false);
    if (!selectedVlaBackendDef.value) {
      cardVlaNote.value = tr('当前是模型执行，但未取得所选 VLA 的完整注册表定义（URL、协议、profile）。为保证卡片换机后可直接使用，请先在“Action 方案”保存/选择 VLA 接入，再生成卡片。');
      return;
    }
  }
  cardDialogOpen.value = true;
}

/* ── 加载卡片（专业模式的反向交付通道）─────────────────────────────────────
 * 与执行模式同一个 TaskCardPickerDialog（专业 manage 开·编辑/删除，执行只选
 * 卡）：卡片库筛选 → 选中整卡回填当前表单，也可经弹窗内「📥 导入卡片」面板
 * 直接粘贴别人复制来的卡片全文（入库 + 随卡依赖安装，服务端幂等），导入
 * 成功即选中回填（指令块 + 全部参数分组），技
 * 术员核查后照常改参/发车；「编辑」不弹编辑框——映射到本表单进入编辑态
 * （见下方 startCardEdit 区块）。回填纪律（与提交组装同源）：
 *   - 密钥可随卡片回填：VLM 方案的卡片显式携带 vlm_api_key 时原样回填
 *     密码框（「导入有谁是什么」），随下次 /run/再保存沿用；
 *   - 卡片携带的 asr_* 是跨机器语音交付配置：加载时写入浏览器偏好并持久化；
 *     卡片完全不带 ASR 时保留本机现值；
 *   - null ↔ ''：卡片里「留空走服务端链」落成 null（buildConfigGroups），表单
 *     用 '' 表达同一语义，回填时反转；
 *   - 一致性收尾镜像 lived 表单规则(run_mode 已下线:manual 即仅 Watcher 由
 *     本方案键自含)、长期记忆三档
 *     优先于旧布尔伴随键 long_lane（早期卡片可能只有伴随键）、人工判定头
 *     不保留 human_assist（Link/规则两档都随卡回填）。 */
const cardPickerOpen = ref(false);
const cardLibrary = ref<TaskCardSummary[]>([]);
const cardLoadBusy = ref(false);
const cardLoadNote = ref<{ ok: boolean; text: string } | null>(null);

/** 整卡回填时忽略的键（表单键集之外的纵深防线；原因见上方纪律注释）。
 *  vlm_api_key 不在此：VLM 方案卡片显式携带密钥 = 交付意图，原样回填。 */
const CARD_APPLY_SKIP_KEYS: ReadonlySet<string> = new Set([
  'asr_url', 'asr_enabled', 'asr_recognize', 'asr_streaming',
  'asr_delivery_mode', 'asr_partial_mode', 'asr_vad_backend',
  'asr_vad_max_end_silence_time', 'asr_vad_max_start_silence_time',
  'asr_vad_max_single_segment_time', 'asr_vad_speech_noise_thres',
  'asr_vad_sil_to_speech_time_thres', 'asr_vad_speech_to_sil_time_thres',
  'asr_auto_stop_silence_ms', 'asr_auto_stop_min_ms', 'asr_auto_stop_rms_threshold',
  'judge_dialog_toast', 'judge_voice_auto_begin', 'judge_voice_auto_send',
  'takeover_dialog_toast', 'takeover_voice_auto_begin', 'takeover_voice_auto_send',
  // System 0 machine keys are consumed only by applySystem0CardConfig above;
  // keep them out of the generic form assignment even if FormState grows a
  // same-named field in a future schema revision.
  'system0', 'gripper_reverse',
  // 平台基座模型是平台级配置（顶栏「设置」页），卡片不回填表单键。
  'llm_base_url', 'llm_model',
]);

/* 方案联动字段的整卡回填复位表(用户定调 2026-09-13):卡片只存本方案用到的
 * 参数——加载时卡片未携带的联动字段一律回到空/默认,不在表单残留上一次的值。
 * 例:加载人工判定卡后,Link 的 VLM 接入三键必为空串;归位判完成宽度回到
 * 表单默认。文本→''、布尔→false、数值/枚举→下方默认表(与 form 初始同值)。 */
const CARD_APPLY_WATCHER_RESET_TEXT: readonly string[] = [
  'vlm_source', 'vlm_base_url', 'vlm_model', 'vlm_api_key', 'watch_rules',
  'monitor_vlm_source', 'monitor_vlm_base_url', 'monitor_vlm_model', 'monitor_vlm_api_key',
];
const CARD_APPLY_WATCHER_RESET_BOOL: readonly string[] = [
  'home_judge', 'motion_judge', 'takeover_on_error',
  // Monitor 思考自成一体（2026-10）：卡不携带思考键 = 回落缺省关。
  'monitor_thinking', 'monitor_thinking_long',
];
const CARD_APPLY_WATCHER_RESET_DEFAULTS: Record<string, unknown> = {
  judge_interval_s: '',
  human_confirm_n: '',
  link_confirm_n: '',
  link_confirm_window: '',
  link_prompt_profile: 'evidence_review',
  judge_initial_frame: 'instruction',
  home_judge_settle_s: 1.0,
  home_judge_tolerance_deg: 5.0,
  home_judge_pos_tol_m: 0.02,
  motion_judge_timeout_s: 10.0,
  wallbrain_timeout_s: '',
};

async function openCardPicker(): Promise<void> {
  if (cardLoadBusy.value) return;
  cardLoadBusy.value = true;
  cardLoadNote.value = null;
  try {
    cardLibrary.value = await props.client.list();
  } catch {
    // 列表拉不到（老服务端无 /cards）：照样打开弹窗，由空态文案提示。
    cardLibrary.value = [];
  } finally {
    cardLoadBusy.value = false;
  }
  cardPickerOpen.value = true;
}

/** 将卡片携带的 System 0 机配应用到独立 endpoint。
 *
 * System 0 不是普通 /settings 字段：不能把 `system0`/`gripper_reverse` 交给
 * 下方 flatten 逻辑，否则它们要么被静默丢掉，要么未来和表单字段同名时误写
 * 普通设置。卡片里只带附加开关时保留当前执行层选择；服务端 /system0 负责
 * 最终 id/类型校验，失败直接中止整卡回填，避免 UI 显示“已加载”但机配没生效。
 */
async function applySystem0CardConfig(card: TaskCard): Promise<string | null> {
  const config = system0CardConfig(card);
  if (!config) return null;
  try {
    const saved = await applyCardDeviceSelection(props.client, config);
    let masterFollow = form.master_follow;
    if (config.master_follow !== undefined) {
      const follow = await props.client.masterFollow(config.master_follow);
      masterFollow = follow.enabled;
      form.master_follow = follow.enabled;
      persistLocalDraft();
    }
    // Keep the generation snapshot fresh after importing a card so a subsequent
    // edit/save does not re-export the pre-import machine setting.
    cardSystem0Group.value = {
      title: 'System 0 执行层',
      panel: 'System0执行层',
      params: {
        system0: system0ExecutionId(saved),
        gripper_reverse: Boolean(saved.gripper_reverse),
        master_follow: masterFollow,
      },
    };
    return system0ExecutionId(saved);
  } finally {
    // 即便第二个独立 endpoint 失败，也要展示服务端已经实际落下的第一段状态，
    // 错误会继续抛给卡片加载提示，避免“显示成功、实际只应用一半”。
    system0RefreshKey.value += 1;
  }
}

/** 整卡回填：与 cardInstructionBlock/cardGroups 的组装逐字段互逆。 */
async function applyCardToForm(card: TaskCard, applyDevice = true): Promise<string | null> {
  // The task setup picker applies device changes only after explicit confirmation.
  const executor = applyDevice ? await applySystem0CardConfig(card) : null;
  // 指令块回填（生成侧 cardInstructionBlock 的反向投影）。
  const block = card.instruction;
  if (block.mode === 'instruction-list') {
    form.mode = 'instruction-list';
    form.plan_queue = (block.steps ?? []).filter((s): s is string => typeof s === 'string');
    form.task = (block.task ?? '').toString();
    form.instruction = '';
    form.detail = '';
  } else {
    form.mode = 'single';
    form.instruction = (block.instruction ?? '').toString() || (block.task ?? '').toString();
    form.detail = (block.detail ?? '').toString();
    form.task = '';
  }
  planDraft.value = '';
  cancelPlanEdit();

  // 参数分组回填（flattenCardGroups 是 cardGroups 拍平的互逆端）。
  const flat = flattenCardGroups(card);
  // ASR 不属于 /run form，但卡片是它的跨机器交付通道。缺席时 helper 是 no-op。
  applyAsrConfigValues(cardAsrConfig(card));
  // `/cards/import` re-registers the portable VLA definition and records the
  // normalized backend id in runtime.  Use that id when available so a card
  // authored on another machine (or with a mixed-case legacy group value)
  // cannot select a backend that was not the one actually installed.  For an
  // offline card with no runtime marker, the embedded definition is the only
  // portable source of truth when the group omitted vla_backend.
  const installedVla = card.runtime?.vla_backend_installed;
  if (typeof installedVla === 'string' && installedVla.trim()) {
    flat.vla_backend = installedVla.trim();
  } else if (flat.vla_backend === undefined || flat.vla_backend === null
      || (typeof flat.vla_backend === 'string' && !flat.vla_backend.trim())) {
    const definedVla = card.vla_backend_def?.id;
    if (typeof definedVla === 'string' && definedVla.trim()) flat.vla_backend = definedVla.trim();
  }
  cardVlaNote.value = null;
  if (flat.vla_backend != null && flat.vla_backend !== '') {
    const id = String(flat.vla_backend).trim().toLowerCase();
    if (!allActionModels.value.some(option => option.id === id)) await refreshVlaCatalog();
    const registered = allActionModels.value.some(option => option.id === id);
    flat.vla_backend = registered ? id : '';
    if (!registered && (flat.execution_scheme ?? form.execution_scheme) === 'model') {
      cardVlaNote.value = tr('卡片引用的 Action 模型「{0}」未注册。指令已加载，请在 Action 方案中选择连接，或重新导入带连接定义的卡片。', { 0: id });
    }
  }
  // 长期记忆两路新键优先；旧卡只带三档 long_memory_mode（或布尔 long_lane）
  // 时按服务端遗留映射兜底：bridge→通讯、builtin→内置、off→全关；long_lane
  // 单键在旧链上是静默无操作（旧默认即桥）——一律落默认通讯。
  if (!('long_memory_bridge' in flat) && !('long_memory_builtin' in flat)) {
    if (typeof flat.long_memory_mode === 'string') {
      flat.long_memory_bridge = flat.long_memory_mode === 'bridge';
      flat.long_memory_builtin = flat.long_memory_mode === 'builtin';
    } else if ('long_lane' in flat) {
      flat.long_memory_bridge = true;
    }
  }
  // Monitor 方案（Monitor 方案 2026-09）：legacyMappedMonitor 把旧卡的
  // mid_lane/memory 布尔键映射进 flat.monitor（新卡自带的 monitor 显式键
  // 优先）；monitor_params 信封把 mid_term_s/watch_rules/思考键平铺出来
  // （表单是平铺字段，信封键本身不进通用回填回路）。
  const cardMonitor = legacyMappedMonitor(flat);
  if (cardMonitor !== undefined) flat.monitor = cardMonitor;
  if (flat.monitor_params !== null && typeof flat.monitor_params === 'object'
      && !Array.isArray(flat.monitor_params)) {
    const mp = flat.monitor_params as Record<string, unknown>;
    const seconds = Number(mp.mid_term_s);
    if (mp.mid_term_s != null && Number.isFinite(seconds)) {
      flat.mid_term_s = Math.max(1, Math.min(300, seconds));
    }
    const windowSeconds = Number(mp.window_s);
    if (mp.window_s != null && Number.isFinite(windowSeconds)) {
      flat.window_s = Math.max(1, Math.min(300, windowSeconds));
    }
    if (typeof mp.watch_rules === 'string') flat.watch_rules = mp.watch_rules;
    // 观察思考/压缩思考（2026-10 自成一体）：信封显式布尔平铺进表单；
    // 旧卡的 thinking_mid（死车道遗留）按同义迁移到观察思考。
    if (typeof mp.thinking === 'boolean') flat.monitor_thinking = mp.thinking;
    else if (typeof mp.thinking_mid === 'boolean') flat.monitor_thinking = mp.thinking_mid;
    if (typeof mp.thinking_long === 'boolean') flat.monitor_thinking_long = mp.thinking_long;
    // 旧信封键（lin-v2 期卡片兼容）：monitor_params.vlm_* → 表单监视模型
    // 两列（新契约提交走顶层 monitor_vlm_*）。
    if (typeof mp.vlm_base_url === 'string') flat.monitor_vlm_base_url = mp.vlm_base_url;
    if (typeof mp.vlm_model === 'string') flat.monitor_vlm_model = mp.vlm_model;
  }
  if ('watcher_scheme' in flat && !('watcher_scheme_id' in flat)) {
    flat.watcher_scheme_id = flat.watcher_scheme;
  }
  if (flat.watcher_scheme_id === 'wallbrain_choice') {
    flat.watcher_scheme_id = 'link';
    flat.link_prompt_profile = 'p12a_choice';
  }
  if (flat.watcher_params && typeof flat.watcher_params === 'object') {
    const params = flat.watcher_params as Record<string, unknown>;
    if (flat.wallbrain_timeout_s === undefined && typeof params.wallbrain_timeout_s === 'number') {
      flat.wallbrain_timeout_s = params.wallbrain_timeout_s;
    }
  }
  // 联动字段先复位(复位表见 CARD_APPLY_WATCHER_RESET_TEXT 区块纪律),卡片实际
  // 携带的键再由下方平铺回路覆盖——「卡片没有的参数=空/默认」在此兑现。
  for (const key of CARD_APPLY_WATCHER_RESET_TEXT) {
    (form as unknown as Record<string, unknown>)[key] = '';
  }
  for (const key of CARD_APPLY_WATCHER_RESET_BOOL) {
    (form as unknown as Record<string, unknown>)[key] = false;
  }
  Object.assign(form as unknown as Record<string, unknown>, CARD_APPLY_WATCHER_RESET_DEFAULTS);
  for (const [key, value] of Object.entries(flat)) {
    if (CARD_APPLY_SKIP_KEYS.has(key) || value === undefined || !(key in form)) continue;
    // 数组/对象键（watcher_states、watcher_params 等）深拷贝进表单，
    // 不共享卡片对象的引用；未知 scheme 字段随后会随卡继续透传。
    (form as unknown as Record<string, unknown>)[key] = (Array.isArray(value)
      || (value !== null && typeof value === 'object'))
      ? cloneJsonValue(value)
      : value ?? '';
  }
  form.human_assist = typeof flat.human_assist === 'boolean'
    ? flat.human_assist : savedPlatformSettings.value.human_assist !== false;
  // 一致性收尾（与 lived 表单的 watcher/提交组装同源，见上方纪律注释）。
  // 判定首帧来源：老卡带的是布尔（true=带首帧），归一成新枚举档位后再进表单——
  // 否则布尔值会以 "true" 混进 /run 的枚举字段。
  form.judge_initial_frame = normalizeInitialFrameMode(form.judge_initial_frame);
  if (form.monitor !== 'none' && form.monitor !== 'mid_term') {
    form.monitor = monitorDefaultForJudge(judgeChoice.value);
  }
  form.long_memory_bridge = typeof flat.long_memory_bridge === 'boolean' ? flat.long_memory_bridge : true;
  form.long_memory_builtin = typeof flat.long_memory_builtin === 'boolean'
    ? flat.long_memory_builtin : form.monitor === 'mid_term';
  if (form.long_memory_builtin && isLinkJudgeForm()) form.monitor = 'mid_term';
  for (const key of LONG_MEMORY_KEYS) {
    if (typeof flat[key] === 'boolean') longMemoryDraftChoices.add(key);
    else longMemoryDraftChoices.delete(key);
  }
  // Link / 规则卡中缺省的人工辅助沿用平台默认。人工判定全程由操作者判定。
  return executor;
}

async function applyPickedCard(cardId: string): Promise<void> {
  if (cardLoadBusy.value) return;
  cardLoadBusy.value = true;
  cardLoadNote.value = null;
  try {
    const card = await props.client.get(cardId);
    if (!card) {
      cardLoadNote.value = { ok: false, text: tr('卡片不存在（可能刚被删除）——列表已刷新，请重选。') };
      cardLibrary.value = await props.client.list().catch(() => cardLibrary.value);
      return;
    }
    const executor = await applyCardToForm(card);
    emit('card-loaded', card, executor);
    editingCard.value = null; // 只借用不编辑：退出编辑态（若有）。
    cardPickerOpen.value = false;
    cardLoadNote.value = {
      ok: true,
      text: tr('已加载卡片「{0}」——指令与全部参数组已回填；已声明依赖沿用卡片安装记录。旧卡若缺依赖，请在「导入一张卡」里重新导入后再发车。', { '0': card.title }),
    };
  } catch (err) {
    cardLoadNote.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    cardLoadBusy.value = false;
  }
}

/* ── 编辑卡片（不弹窗：直接映射到左栏表单）───────────────────────────────────
 * 点击「编辑」= 整卡回填（同 applyPickedCard）+ 进入编辑态（横幅提示
 * 「编辑中」+ 保存/退出）。表单本身就是编辑器：指令块与全部参数照常改；
 * 文案（title/purpose/summary/collector_notes）在编辑框里同步编辑——保存
 * = 与「生成卡片」同一构造器组装（cardInstructionBlock/cardGroups + 随卡
 * 依赖重拉），card_id 不变（还是同一张卡，责任链不碎）。 */
const editingCard = ref<TaskCard | null>(null);
const cardSaveBusy = ref(false);
/** 编辑态文案字段（startCardEdit 时从卡片装载，保存时写回；退出不保存）。 */
const editCardTitle = ref('');
const editCardPurpose = ref<TaskCardPurpose>('collection');
const editCardType = ref<TaskCardType>('experience');
const editCardTags = ref('');
const editCardSummary = ref('');
const editCardNotes = ref('');

async function startCardEdit(cardId: string): Promise<void> {
  if (cardLoadBusy.value) return;
  cardLoadBusy.value = true;
  cardLoadNote.value = null;
  try {
    const card = await props.client.get(cardId);
    if (!card) {
      cardLoadNote.value = { ok: false, text: tr('卡片不存在（可能刚被删除）——列表已刷新，请重选。') };
      cardLibrary.value = await props.client.list().catch(() => cardLibrary.value);
      return;
    }
    const executor = await applyCardToForm(card);
    emit('card-loaded', card, executor);
    editingCard.value = card;
    editCardTitle.value = card.title;
    editCardPurpose.value = card.purpose;
    editCardType.value = card.card_type ?? 'experience';
    editCardTags.value = (card.tags ?? []).join(', ');
    editCardSummary.value = card.summary ?? '';
    editCardNotes.value = card.collector_notes ?? '';
    cardPickerOpen.value = false;
    cardLoadNote.value = {
      ok: true,
      text: tr('正在编辑卡片「{0}」——指令与参数已回填表单，文案在下方编辑框里改，改完点「保存卡片修改」。', { '0': card.title }),
    };
  } catch (err) {
    cardLoadNote.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    cardLoadBusy.value = false;
  }
}

/** 编辑保存：表单现场 → 整卡更新（服务端重校验 + 重装随卡依赖，id 不变）。 */
async function saveCardEdits(): Promise<void> {
  const editing = editingCard.value;
  if (!editing || cardSaveBusy.value) return;
  // 文案前端先拦一道（服务端 sanitize_card 会再校验一次；与服务端上限同源）。
  const title = editCardTitle.value.trim();
  if (!title) {
    cardLoadNote.value = { ok: false, text: tr('标题不能为空——卡片在列表/飞书里靠它区分。') };
    return;
  }
  cardSaveBusy.value = true;
  cardLoadNote.value = null;
  try {
    await refreshCardSystem0Group();
    // 分组归一 panel + 清洗（与 TaskCardDialog 落卡同一构造器：空值不进卡、
    // 全空组剔除；VLM 接入组合法带 vlm_api_key——显式交付通道，服务端放行）。
    const groups = cardGroups.value
      .map((group) => ({
      panel: (group.panel ?? group.title).trim(),
        params: sanitizeCardGroupParams(group.params),
      }))
      .filter((group) => group.panel && Object.keys(group.params).length > 0);
    const vlaBackendDef = vlaBackendDefForCardSave(editing);
    const card: TaskCard = {
      kind: editing.kind,
      schema_version: editing.schema_version,
      card_id: editing.card_id,
      ...(editing.created_by ? { created_by: editing.created_by } : {}),
      title,
      summary: editCardSummary.value.trim(),
      purpose: editCardPurpose.value,
      card_type: editCardType.value,
      tags: normalizeCardTags(editCardTags.value),
      instruction: cardInstructionBlock.value as TaskCardInstruction,
      ...(groups.length ? { groups } : {}),
      ...(vlaBackendDef ? { vla_backend_def: vlaBackendDef } : {}),
      ...(editCardNotes.value.trim() ? { collector_notes: editCardNotes.value.trim() } : {}),
    };
    const saved = await props.client.update(card);
    editingCard.value = null;
    cardLoadNote.value = { ok: true, text: tr('卡片「{0}」修改已保存（{1} 不变）。', { '0': saved.title, '1': saved.card_id }) };
    // 列表摘要同步（标题/用途可能已改，updated_at 必前进）。
    void props.client.list().then((cards) => { cardLibrary.value = cards; }).catch(() => {});
  } catch (err) {
    cardLoadNote.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    cardSaveBusy.value = false;
  }
}

/** 退出编辑态：表单与文案草稿内容保留（未写回卡片），可照常发车或改走「生成卡片」。 */
function exitCardEdit(): void {
  if (!editingCard.value) return;
  const title = editingCard.value.title;
  editingCard.value = null;
  cardLoadNote.value = { ok: true, text: tr('已退出编辑卡片「{0}」（表单与文案编辑内容保留，未写回卡片）。', { '0': title }) };
}



/** 删除库内卡片（仅专业模式暴露此入口）：确认框拦住误点；删完刷新列表。 */
async function deleteLibraryCard(cardId: string): Promise<void> {
  if (cardLoadBusy.value) return;
  const summary = cardLibrary.value.find((card) => card.card_id === cardId);
  const name = summary?.title || cardId;
  if (!window.confirm(tr('确定删除卡片「{0}」？删除后不可恢复。', { '0': name }))) return;
  cardLoadBusy.value = true;
  cardLoadNote.value = null;
  try {
    await props.client.remove(cardId);
    cardLibrary.value = cardLibrary.value.filter((card) => card.card_id !== cardId);
    cardLoadNote.value = { ok: true, text: tr('卡片「{0}」已删除。', { '0': name }) };
  } catch (err) {
    cardLoadNote.value = { ok: false, text: err instanceof Error ? err.message : String(err) };
  } finally {
    cardLoadBusy.value = false;
  }
}

async function submit() {
  if (!valid.value) {
    lastSubmit.value = { ok: false, text: validationMessage.value ?? tr('请检查运行参数') };
    return;
  }
  if (sending.value) return;
  sending.value = true;
  lastSubmit.value = null;
  // Agent 档:不组 /run 请求,一段话直接下发给大脑;执行由大脑派发,
  // 「运行控制」的大脑信号灯与右侧对话就是它干活的回显。
  if (form.mode === 'agent') {
    try {
      const text = agentInstruction.value.trim();
      // Agent uses the platform's explicitly saved defaults. Draft edits in
      // the debug workspace never mutate another session's configuration.
      await agentDispatch(text);
      lastSubmit.value = {
        ok: true,
        text: tr('已下发给大脑;动作/判定默认按平台当前配置执行。'),
      };
    } catch (err) {
      lastSubmit.value = {
        ok: false,
        text: tr('下发大脑失败: {0}', { '0': err instanceof Error ? err.message : String(err) }),
      };
    } finally {
      sending.value = false;
    }
    return;
  }
  try {
    const judgeModel = judgeModelSource.value === 'independent'
      ? { vlm_source: 'independent' as const, vlm_base_url: form.vlm_base_url.trim(),
          vlm_model: form.vlm_model.trim(), vlm_api_key: form.vlm_api_key || undefined }
      : { vlm_source: 'brain' as const, vlm_base_url: '', vlm_model: '' };
    const monitorModel = monitorModelSource.value === 'independent'
      ? { monitor_vlm_source: 'independent' as const, monitor_vlm_base_url: form.monitor_vlm_base_url.trim(),
          monitor_vlm_model: form.monitor_vlm_model.trim(),
          monitor_vlm_api_key: form.monitor_vlm_api_key.trim() || undefined }
      : { monitor_vlm_source: 'brain' as const, monitor_vlm_base_url: '', monitor_vlm_model: '' };
    const watcherParams = buildWatcherParamsForCard();
    const linkParams = isLinkJudgeForm() ? {
      ...watcherParams,
      ...judgeModel,
    } : {};
    // 规则判定头（watcher_type='rules'）：2026-09 v3 后采样节奏收回为内部固定
    // 0.2s/拍（探针实现细节，非用户参数——「进区 + 停留判定时长」是唯一用户
    // 语义）——不随 run 发送判定间隔；服务端对规则头豁免 vlm 必填门；模型系
    // 概念（task 预设/thinking/记忆/纠错）一律不发。滑窗确认防抖经
    // link_confirm_* 两键随主载荷走（规则票走与 Link 同一滑窗管道）。
    const req = {
      ...(form.mode === 'instruction-list'
        ? {
            // §4.2 指令清单：server 教学逐步推进；task 是总目标上下文（可选）。
            instructions: instructionList.value,
            task: form.task.trim() || undefined,
          }
        : {
            // 单指令合并形态：主指令走结构化 task 通道（detail 空时 VLA/watch
            // 收到的指令文本与旧「仅指令」逐字节一致）；填了 detail = Task + 当前 L1。
            task: form.instruction.trim(),
            detail: form.detail.trim() || undefined,
          }),
      // 运动执行方案（模型 / 人工遥操）：人工遥操由服务端同步拉起厂商遥操任务，
      // run 启动完成即标志机械臂已交给操作员；收尾自动退出。run_mode 字段不再
      // 发送(服务端由 execution_scheme 派生档位)。
      execution_scheme: form.execution_scheme,
      master_follow: followDraft.value ?? form.master_follow,
      // 终止连带操作：遥操会话随 run 结束自动关节回零（默认开）。
      home_on_stop: form.home_on_stop,
      home_on_stop_triggers: [...form.home_on_stop_triggers],
      home_duration_s: homeDurationAvailable.value ? form.home_duration_s : undefined,
      takeover_replay: form.takeover_replay,
      takeover_replay_speed_ratio: replaySpeedRatioSend.value,
      // 以遥操启动（仅模型档发送语义；manual 本义即遥操——发 false 避免
      // 服务端「语义冲突」教学 400）。
      start_teleop: form.execution_scheme === 'model' ? form.start_teleop : false,
      // 接管回放调整期并行补录理由面板入口（缺省 true；与交权门控无关）。
      takeover_parallel_reason: form.takeover_parallel_reason,
      // 交权弹窗唯一触发源（false 缺省 = 不弹窗、点接管直接交权；true = 按
      // 接管即悬停弹窗等非空理由提交才交权）。
      takeover_reason_required: form.takeover_reason_required,
      // 「覆盖理由必填」矩阵的失败/完成/纠偏三行（缺省 false/false/true）。
      error_reason_required: form.error_reason_required,
      complete_reason_required: form.complete_reason_required,
      correction_reason_required: form.correction_reason_required,
      // 「接管等效判定」（缺省 false/'mistake'）：接管确认时同记一笔等效判定
      // （事件带 triggered_by='takeover' 底稿）；仅模型运动 run 有意义。
      takeover_judge_equivalent: form.takeover_judge_equivalent,
      takeover_judge_equivalent_state: form.takeover_judge_equivalent_state,
      watcher_type: selectedWatcherType.value,
      // 人工辅助（共用设置 · Link/规则两档）：自动判定头都可叠加人侧覆盖通道
      // ——规则的判定来源是归位规则，人可确认完成（推进/终局）。人工判定头
      // 本身就是人判，恒 false。
      human_assist: form.watcher_type !== 'human'
        ? form.human_assist : false,
      // 归位判断（规则槽位）：Link 勾选 = 规则兜底（触发轮替换该轮判定为
      // complete）；规则判定头 = 判定来源（勾选即来源，未勾服务端 400 教学）。
      // 人工判定不提供规则兜底（2026-09 建制——人判的就是终局，自动票不
      // 入场；服务端对显式 human+home_judge 直接 400，故表单侧恒发 false）。
      // 容差/半径两旋钮与方案无关，照发。随 run 行设发送——系统默认链
      // （settings）对裸 API/卡片的未发 run 铺底。
      home_judge: form.watcher_type === 'human'
        ? false : form.home_judge,
      // 停留判定时长（秒）：归位判断自己的判断逻辑（2026-09 v2），不跟随宿主方案。
      home_judge_settle_s: form.home_judge_settle_s,
      home_judge_tolerance_deg: form.home_judge_tolerance_deg,
      home_judge_pos_tol_m: form.home_judge_pos_tol_m,
      // 无运动判失败（2026-10，规则判定方案私有的失败判定规则）：仅规则方案
      // 可启用（需在「判定状态」勾选「失败」；非规则方案恒发 false——服务端
      // 对显式 true 教学 400）。时长键随开关发（服务端带 [1,300] 校验）。
      motion_judge: form.watcher_type === 'rules' ? form.motion_judge : false,
      motion_judge_timeout_s: form.motion_judge_timeout_s,
      // 失败转接管：模型确认 error 不自动结束，按接管设定（回放/理由门）转
      // 人工接管——等价操作员此刻按下「接管」。规则头无模型失败判定可转。
      takeover_on_error: form.watcher_type === 'vlm'
        ? form.takeover_on_error : false,
      watcher_scheme: selectedScheme.value.id,
      // 判定状态圈选（UI 总是发送——复选组即选择；子集 ⊆ 服务端能力校验）。
      watcher_states: [...form.watcher_states],
      // Preserve the full scheme envelope for Link cards; human
      // watcher runs intentionally send no stale model-specific fields.
      watcher_params: isLinkJudgeForm() ? linkParams : watcherParams,
      link_prompt_profile: selectedScheme.value.id === 'link' ? form.link_prompt_profile : undefined,
      // 统一停机权（契约 §4.1）：两个判定头同义——Link 判定成立才停 VLA，
      // 人工点击即停。必须随所有方案发送（此前塞在 Link 专属块里，人工方案请求
      // 不带它 → 服务端回退 saved/env 默认 ON，影子模式按下ಡ被当 enforced）。
      enforce_stop: form.enforce_stop,
      // 判定进程：Guard 后端已整链移除，恒为 'kimi'；人工判定服务端忽略该键。
      watcher_backend: form.watcher_backend,
      // 连判防抖：确认次数按方案各自建制——人工键 + Link 滑窗（窗内触发次数 +
      // 窗口长度）；兼容键 confirm_n 由 UI 不再发送
      // （服务端三态回落链照旧）。空字段自动省略。
      human_confirm_n: humanConfirmNSend.value,
      link_confirm_n: linkConfirmNSend.value,
      link_confirm_window: linkConfirmWindowSend.value,
      // Monitor 监视方案（Monitor 方案 2026-09，与判定方式正交，中期记忆
      // 唯一棚）：UI 总是发送该选择（关/中期观察两档即语义），任何形式的
      // 判定方式都生效。旧 mid_lane/long_lane/memory 键不再随表单发送——
      // Monitor runs alongside either a model or an observation-only Watcher.
      monitor: form.monitor,
      ...(form.monitor === 'mid_term' ? {
        monitor_params: buildMonitorParams({
          midTermS: midTermSeconds.value,
          windowS: windowSeconds.value,
          watchRules: form.watch_rules,
          thinking: form.monitor_thinking,
          ...(form.long_memory_builtin ? { thinkingLong: form.monitor_thinking_long } : {}),
        }),
        ...monitorModel,
      } : {}),
      // 长期记忆两路独立开关（2026-10 重设计，可多选）：通讯 = 大脑权威副本
      // （小脑只读）；内置 = Monitor tier=long 汇报进判定上下文（勾选即点亮
      // 监视——表单 watch 已先行归一，此处发出的信封恒一致）。两路都开 =
      // 都加进上下文；都关 = judge 只看当前信息。旧三档键/布尔伴生键不再
      // 发送（服务端受理遗留映射只照顾老的外部调用）。仅 Link 内置 K3 记忆
      // 层随 run 发送；人工判定头无记忆车道。
      ...(isLinkJudgeForm()
        ? {
          long_memory_bridge: form.long_memory_bridge,
          long_memory_builtin: monitorLongMemory.value,
        }
        : {}),
      cycles: cyclesClamped.value,
      // VLA 单拍推理硬超时：UI 总是发送该选择（输入框即值，clamp 后恒在
      // [1, 600]）；服务端校验同带。
      vla_timeout_s: vlaTimeoutClamped.value,
      recording: form.recording,
      auto_upload: form.auto_upload,
      ...(form.recording ? {
        recording_mode: form.recording_mode,
        brain_session_id: currentEmbeddedBrainSession(),
      } : {}),
      // 录制空窗口四类开关（recording 关时无所谓——服务端只在录制视频打开时
      // 消费；随 run 行设发送，未显式带的 run 用 settings 铺底默认）。
      record_skip_replay_adjust: form.record_skip_replay_adjust,
      record_skip_reason_input: form.record_skip_reason_input,
      record_skip_pause: form.record_skip_pause,
      record_skip_vla_wait: form.record_skip_vla_wait,
      vla_backend: form.execution_scheme === 'model' ? form.vla_backend : undefined,
      // SAM3 grounding（可选观测项）：空 prompt 不发送（= 关）；阈值仅随 prompt 走。
      // 检出与否都不影响 VLA 调用——画框图落 <run>/grounding/，预览实时叠加。
      ...(form.grounding_prompt.trim()
        ? {
            grounding_prompt: form.grounding_prompt.trim(),
            grounding_threshold: form.grounding_threshold,
          }
        : {}),
      rtc: form.rtc,
      // Keep Link's legacy top-level fields for older platform servers. Human
      // runs do not leak Link-owned settings into their run contract；规则判定
      // 头按 v3 收回节奏键，不带任何规则顾虑的 Link 旧字段。
      ...(isLinkJudgeForm() ? linkParams : {}),
      // 升级前的老服务器只认顶层旧 Hz 字段：附上所选间隔的倒数（钳回带内，防浮点
      // 边缘越界 400），操作员的判定节奏在老服务器上同样生效。新服务器在
      // judge_interval_s 存在时忽略旧键，不会双重解释。规则头按 v3 收回节奏
      // 参数，只走服务端内部采样默认。
      ...(isLinkJudgeForm() && judgeIntervalSend.value !== undefined
        ? { judge_hz: Math.min(10, Math.max(0.1, 1 / judgeIntervalSend.value)) }
        : {}),
      // task_id 已由表单下架——不再发送，服务端每轮铸造 run-<hex>。
      grounding_id: props.groundingId || undefined,
      // 长程任务（group）已从提交表单下架——Plan 队列（§4.2）本身承担长程序列语义。
      // 后端的组注册表仍在：大脑/接口显式旧调用可继续用，历史页照常渲染既有分组。
      source: 'webui',
    };
    persistLocalDraft();

    const resp = await props.client.run(req);
    if ('error' in resp && !('started' in resp)) {
      if (resp.code === 'vla_contract_incompatible') {
        lastSubmit.value = { ok: false, text: resp.error };
        return;
      }
      // 409: 并发忙（组关闭的 409 只有大脑/接口旧调用会再遇到）。
      emit('conflict', {
        error: resp.error,
        activeTaskId: resp.active_task_id,
        activeInstruction: resp.active_instruction,
      });
      lastSubmit.value = { ok: false, text: tr('忙：{0}', { '0': resp.error }) };
      return;
    }
    if ('started' in resp) {
      if (resp.started === false) {
        lastSubmit.value = { ok: false, text: tr('启动失败: {0}', { '0': 'error' in resp ? resp.error : tr('未知错误') }) };
      } else {
        // 运行成功起跑过一次 → 本次显式填写的判定模型接入记为本机默认（下次自动带出）。
        if (resp.started === true
            && judgeChoice.value === 'link'
            && judgeModelSource.value === 'independent' && form.vlm_base_url.trim()) {
          rememberGoodVlmEndpoint(form.vlm_base_url.trim(), form.vlm_model.trim());
        }
        // 监视模型接入同款记录（独立键——2026-10 与判定解耦，不共用判定记录）。
        if (resp.started === true && form.monitor === 'mid_term'
            && monitorModelSource.value === 'independent' && form.monitor_vlm_base_url.trim()) {
          rememberGoodMonitorEndpoint(form.monitor_vlm_base_url.trim(),
                                      form.monitor_vlm_model.trim());
        }
        lastSubmit.value = {
          ok: true,
          text: resp.started === true ? tr('已启动 ({0})', { '0': resp.task_id }) : tr('已接受，启动未确认 ({0})', { '0': resp.task_id }),
        };
        emit('started', { taskId: resp.task_id, started: resp.started });
      }
    }
  } catch (err) {
    lastSubmit.value = { ok: false, text: renderQualityError(err)
      ?? tr('请求失败: {0}', { '0': err instanceof Error ? err.message : String(err) }) };
  } finally {
    sending.value = false;
  }
}

</script>

<template>
  <section class="card run-form" :class="{ 'external-panels': taskPanelTarget && runSettingsTarget }">
    <!-- run_mode 三档带已下线:链路档位由「运动执行方案」单档派生——
         模型=联合全家桶,人工遥操=仅 Watcher;表单不再发送 run_mode。 -->
    <Teleport :to="taskPanelTarget ?? 'body'" :disabled="!taskPanelTarget">
    <section class="setup-section setup-task" :aria-labelledby="taskPanelTarget ? undefined : 'debug-task-heading'">
      <h2 v-if="!taskPanelTarget" id="debug-task-heading" class="setup-heading">{{ tr('指令编排') }}</h2>
      <p class="form-context"><svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="M10 9v5m0-8h.01"/></svg><span>{{ tr('自动记住本机输入；平台默认需手动保存。') }}</span></p>

    <div class="mode-switch" data-setting-section="input">
      <button :class="{ on: form.mode === 'single' }" @click="form.mode = 'single'">{{ tr('单指令') }}</button>
      <button :class="{ on: form.mode === 'instruction-list' }" @click="form.mode = 'instruction-list'">
        {{ tr('Plan 队列') }}{{ form.plan_queue.length ? `（${form.plan_queue.length}）` : '' }}
      </button>
      <button
        v-if="agentModeVisible"
        :class="{ on: form.mode === 'agent', off: !xrHarnessEnabled }"
        :aria-disabled="!xrHarnessEnabled"
        @click="trySelectAgent"
      >Agent</button>
    </div>
    <!-- 点 Agent 未开联动时的理由:放三按钮下一整行,字段提示样式(琥珀色警示)。 -->
    <div v-if="agentGateHint" class="field-hint agent-gate-hint">{{ agentGateHint }}</div>

    <template v-if="form.mode === 'single'">
      <div class="instruction-label"><label>{{ tr('Instruction（必填）') }}</label><button type="button" @click="instructionVoiceOpen = true">{{ tr('语音输入') }}</button></div>
      <VoiceCapture v-if="instructionVoiceOpen" :client="client" @close="instructionVoiceOpen = false"
        @settings="instructionVoiceOpen = false; emit('voice-settings')"
        @insert="text => { form.instruction = [form.instruction, text].filter(Boolean).join(' '); instructionVoiceOpen = false; }" />
      <textarea v-model="form.instruction" class="primary-instruction" rows="2"
        :placeholder="tr('如：右臂抓起画面右前方的红色杯子')" />

      <details class="task-detail" :open="!!form.detail">
        <summary>{{ tr('补充说明（可选）') }}</summary>
        <textarea v-model="form.detail" rows="3" :aria-label="tr('补充说明')" :placeholder="tr('如：目标位置、操作限制或需要注意的事项')" />
      </details>
    </template>

    <template v-else-if="form.mode === 'agent'">
      <label>{{ tr('任务说明（必填，直接发给 XR-Harness）') }}</label>
      <textarea
        v-model="agentInstruction"
        rows="4"
        maxlength="500"
        :placeholder="tr('如：把桌上的红杯子放进抽屉里')"
      />
      <div class="field-hint">
        {{ tr('点运行只把这段话发给大脑去思考；动作/判定/记忆这些参数照常由下面各面板 决定（可调），大脑派发的任务缺省字段就走这套平台默认。') }}
      </div>
    </template>

    <template v-else>
      <label>{{ tr('Plan 队列（逐条提交子步，运行后 watcher 确认完成自动推进下一条）') }}</label>
      <div class="plan-queue">
        <div v-if="form.plan_queue.length === 0" class="plan-empty">
          {{ tr('队列为空——在下方输入一条子步后点「加入队列」') }}
        </div>
        <div
          v-for="(step, idx) in form.plan_queue"
          :key="idx"
          class="plan-row"
          :class="{ tooLong: step.trim().length > 200, dragging: planDragIdx === idx, 'drop-target': planDropIdx === idx && planDragIdx !== idx }"
          @dragover="onPlanDragOver(idx, $event)"
          @drop="onPlanDrop(idx, $event)"
          @dragend="clearPlanDrag"
        >
          <span class="plan-idx">{{ idx + 1 }}</span>
          <span
            v-if="planEditIdx !== idx"
            class="plan-drag-handle"
            draggable="true"
            :title="tr('拖拽调整顺序')"
            @dragstart="onPlanDragStart(idx, $event)"
          >⠿</span>
          <template v-if="planEditIdx === idx">
            <input
              v-model="planEditText"
              class="plan-edit-input"
              autofocus
              maxlength="200"
              @keyup.enter="commitPlanEdit"
              @keyup.escape="cancelPlanEdit"
            />
            <button class="plan-op" :disabled="!planEditValid" @click="commitPlanEdit" :aria-label="tr('保存')"><UiTooltip parent-trigger :label="tr('保存')">✓</UiTooltip></button>
            <button class="plan-op" @click="cancelPlanEdit" :aria-label="tr('取消')"><UiTooltip parent-trigger :label="tr('取消')">✕</UiTooltip></button>
          </template>
          <template v-else>
            <span class="plan-text" :title="step">{{ step }}</span>
            <button class="plan-op" @click="startPlanEdit(idx, step)" :aria-label="tr('修改')"><UiTooltip parent-trigger :label="tr('修改')">✎</UiTooltip></button>
            <button class="plan-op del" @click="removePlanStep(idx)" :aria-label="tr('删除')"><UiTooltip parent-trigger :label="tr('删除')">🗑</UiTooltip></button>
          </template>
        </div>
        <div
          v-if="planDragIdx != null"
          class="plan-drop-end"
          @dragover="onPlanDragOverEnd"
          @drop="onPlanDropEnd"
        >
          {{ tr('放到队尾') }}
        </div>
        <div class="plan-add">
          <input
            v-model="planDraft"
            :placeholder="tr('输入一条子步，如：抓取香蕉')"
            maxlength="200"
            :disabled="queueFull"
            @keyup.enter="addPlanStep"
          />
          <button type="button" class="plan-add-btn primary" :disabled="!planDraftValid || queueFull" @click="addPlanStep">
            {{ tr('＋ 加入队列') }}
          </button>
        </div>
      </div>
      <div v-if="listTooLong || listItemTooLong" class="preset-err">
        {{ listTooLong ? tr('队列已满（最多 20 条）') : tr('存在过长子步（每条 ≤ 200 字符）') }}
      </div>
      <div v-else class="field-hint">
        {{ tr('共') }} {{ planQueueCount }} {{ tr('步') }} {{ form.execution_scheme === 'manual'
          ? tr('· 仅 Watcher（人工遥操）：平台只观测画面按序判定，动作由操作员执行')
          : tr('· watcher 对每个子步判定 complete→error→mistake（可纠偏）') }}
      </div>

      <details class="task-detail">
        <summary>{{ tr('Task（总目标，可选）') }}</summary>
        <input v-model="form.task" :aria-label="tr('Task（总目标，可选）')"
          :placeholder="tr('如：把香蕉放进碗里（作为整段判定的上下文）')" />
      </details>
    </template>

    <div v-if="groundingId" class="grounding-ready">
      <span><strong>{{ tr('目标标注已绑定') }}</strong><code>{{ groundingId }}</code></span>
      <small>{{ tr('point / bbox 按冻结 JPEG 原始尺寸生成像素和 0–1000 坐标；运行前请勿移动相机或目标。') }}</small>
    </div>

    </section>

    </Teleport>
    <Teleport :to="runSettingsTarget ?? 'body'" :disabled="!runSettingsTarget">
    <section class="setup-section setup-settings" :aria-labelledby="runSettingsTarget ? undefined : 'debug-settings-heading'">
      <h2 v-if="!runSettingsTarget" id="debug-settings-heading" class="setup-heading">{{ tr('运行参数') }}</h2>
      <p class="setup-description">{{ tr('用于本次运行，保存为默认后供后续任务使用。') }}</p>
    <CollapsiblePanel :title="tr('系统设置')" :summary="systemSettingsSummary" :summary-tags="systemSettingsTags" class="panel-gap" hide-summary-when-open data-setting-section="system">
      <label class="check-row compact" for="recording-chk">
        <input id="recording-chk" v-model="form.recording" type="checkbox" :disabled="!platformRecordingAvailable" />
        {{ tr('录制视频') }}
      </label>
      <label v-if="form.recording">
        {{ tr('录制模式') }}
        <select v-model="form.recording_mode">
          <option value="collection">{{ tr('采集录制') }}</option>
          <option value="log">{{ tr('日志录制') }}</option>
        </select>
      </label>
      <div class="field-hint"
        :title="platformRecordingAvailable ? (remoteVendorBagAvailable ? tr('平台保存三路视频；远端厂商 bag 能力仅作诊断。') : tr('由平台保存三路视频，不依赖 System0 厂商录像。')) : tr('当前执行层不提供可观测视频。')">
        {{ platformRecordingAvailable ? tr('平台保存三路视频') : tr('当前执行层无视频') }}
      </div>
      <div v-if="form.recording" class="field-hint">
        {{ form.recording_mode === 'collection'
          ? tr('保存相机源数据、机器人状态和执行日志，并生成训练用 ROS 2 bag。')
          : tr('保存三视角 MP4 和回放日志。') }}
      </div>
      <details v-if="form.recording" class="record-skip-options setting-details">
        <summary>{{ tr('视频剪窗') }}</summary>
        <label class="check-row compact" :title="tr('接管回放时，跳过定位/调理过程')">
          <input v-model="form.record_skip_replay_adjust" type="checkbox" />
          {{ tr('跳过回放调整') }}
        </label>
        <label class="check-row compact" :title="tr('跳过等待接管理由和判定弹窗填写的过程')">
          <input v-model="form.record_skip_reason_input" type="checkbox" />
          {{ tr('跳过理由输入') }}
        </label>
        <label class="check-row compact" :title="tr(form.recording_mode === 'collection' ? '回看跳过暂停段，训练采集仍保留暂停期间数据。' : '暂停期间约每两秒保留一组关键帧和可配对状态，回看跳过暂停段。关闭时，暂停段按常规采样。')">
          <input v-model="form.record_skip_pause" type="checkbox" />
          {{ tr('跳过任务暂停') }}
        </label>
        <label class="check-row compact" :title="tr('跳过 Action 传输/推理等待；腿部静止的空等段，不含前三类')">
          <input v-model="form.record_skip_vla_wait" type="checkbox" />
          {{ tr('跳过 Action 等待') }}
        </label>
        <div class="field-hint">{{ form.recording_mode === 'collection' ? tr('剪窗只影响回放视频，采集数据连续保留。') : tr('跳过任务暂停会减少暂停段的录制数据。其余选项只剪回看视频。') }}</div>
      </details>

      <IndependentRecordingPanel :client="props.client" :system0="props.system0" />

      <label class="check-row compact" for="auto-upload-chk">
        <input id="auto-upload-chk" v-model="form.auto_upload" type="checkbox" :disabled="form.recording_mode === 'log'" />
        {{ tr('自动上传') }}
      </label>
      <div class="field-hint">{{ tr('配置自己的云存储后，任务收尾可自动上传标准 bag。未配置时只保存在本地。') }}</div>
      <div>
        <label for="upload-prefix-input">{{ tr('上传目标目录') }}</label>
        <input
          id="upload-prefix-input"
          v-model="form.upload_prefix"
          type="text"
          :placeholder="tr('可选，填写自己的桶内目录')"
          :title="tr('仅适用于 OSS/STS。留空时使用部署配置中的 prefix，未设置前缀时使用桶根目录。')"
          spellcheck="false"
        />
      </div>
      <div class="field-hint"
        :title="tr('只改云端桶内目录前缀（桶与凭证不变）；留空 = 用上传配置默认（xr-os/debug/cerebellum/）；保存后下一次上传生效。')">
        {{ tr('设备级设置：需显式保存平台默认后生效；不会随本次运行修改。') }}
      </div>

      <section class="home-settings" aria-labelledby="home-settings-title">
        <div class="home-settings-heading">
          <label class="check-row compact" for="home-on-stop-chk">
            <input id="home-on-stop-chk" v-model="form.home_on_stop" type="checkbox" :disabled="!homeAvailable" />
            <span id="home-settings-title">{{ tr('自动归零') }}</span>
          </label>
          <span v-if="homeMode" class="home-mode">{{ tr(homeMode === 'platform' ? '平台关节归位' : 'RAP 原生归位') }}</span>
        </div>
        <div v-if="!homeAvailable" class="field-hint">{{ tr('当前设备未提供归位。') }}</div>
        <div v-else-if="form.home_on_stop" class="home-trigger-options">
          <div class="field-hint">{{ tr('任务结束时触发') }}</div>
          <div class="home-trigger-row">
            <label class="check-row compact">
              <input v-model="form.home_on_stop_triggers" type="checkbox" value="complete" />
              {{ tr('完成') }}
            </label>
            <label class="check-row compact">
              <input v-model="form.home_on_stop_triggers" type="checkbox" value="error" />
              {{ tr('失败') }}
            </label>
            <label class="check-row compact">
              <input v-model="form.home_on_stop_triggers" type="checkbox" value="terminate" />
              {{ tr('终止') }}
            </label>
          </div>
          <label v-if="homeDurationAvailable" class="replay-speed-inline" for="home-duration-input">
            <span class="field-label">{{ tr('轨迹时长') }}</span>
            <input id="home-duration-input" v-model.number="form.home_duration_s"
              type="range" min="1" max="4" step="0.1" class="replay-speed-slider" />
            <span class="replay-speed-value">{{ form.home_duration_s.toFixed(1) }}s</span>
          </label>
          <div v-if="homeMode === 'platform'" class="field-hint">{{ tr('平台按设备声明的关节速度限制生成轨迹。') }}</div>
          <div v-else-if="homeDurationAvailable" class="field-hint">{{ tr('轨迹时长不含夹爪动作和到位确认，这两步由 RAP 执行。') }}</div>
          <div v-else class="field-hint">{{ tr('归位时长和夹爪动作由 RAP 决定。') }}</div>
          <div v-if="!form.home_on_stop_triggers.length" class="field-hint"
            :title="tr('未选择任何类型时，任务结束不会自动归零；遥操会话仍会一并退出。')">{{ tr('未选 = 不归零；遥操仍退出') }}</div>
        </div>
      </section>

      <!-- ===== 系统设置按功能分组（语音 / 目标识别），分组标题自带顶部
           分隔线。接管那组（回放调整 / 理由必填 / 等效判定 / 弹窗偏好）已挪到
           「遥操设置」面板；人工 Watcher 三弹窗的展示偏好与理由必填矩阵在
           「Watcher 方案 · 判定方式 = 人工」面板——与判定状态圈选就地联动。 -->

      <div class="settings-group-title">{{ tr('语音') }}</div>
      <!-- ===== ASR 语音识别（接管理由听录与纠偏语音指令共用）：开关开启后下方才
           出现服务地址栏；POST /asr* 转发回落链「请求头 > 平台默认 > 部署 env」。 -->
      <div class="asr-toggles">
        <label class="check-row compact" for="asr-chk">
          <input id="asr-chk" v-model="asrEnabled" type="checkbox" />
          {{ tr('语音输入（ASR）') }}
        </label>
        <label v-if="asrEnabled" class="check-row compact" for="asr-recognize-chk">
          <input id="asr-recognize-chk" v-model="asrRecognize" type="checkbox" />
          {{ tr('识别为文字') }}
        </label>
      </div>
      <template v-if="asrEnabled">
        <div v-if="asrHint || !asrRecognize" class="field-hint" :style="asrHint ? 'color:var(--xr-warn)' : ''">
          {{ asrHint ?? (!asrRecognize ? tr('仅录音，不识别') : '') }}
        </div>
        <div v-if="asrRecognize" class="asr-test-row">
          <a href="/xxrh/" target="_blank" rel="noopener">{{ tr('打开 XR Brain 语音设置') }}</a>
          <button type="button" class="asr-test-btn" :disabled="asrTestBusy" @click="testAsrConnection">
            {{ tr('检查识别状态') }}
          </button>
          <span v-if="micState !== 'unknown'" class="asr-test-result">
            {{ micState === 'granted' ? tr('麦克风 ✓') : tr('麦克风 ✗') }}
          </span>
          <span v-if="asrTestResult" class="asr-test-result" :class="{ error: !asrTestResult.ok }">
            {{ asrTestResult.message }}
          </span>
        </div>
      </template>

      <div class="settings-group-title">{{ tr('目标识别') }}</div>
      <!-- ===== grounding 目标定位：开关开启后下方才出现目标描述；取消勾选清空
           prompt（服务端语义不变——空 prompt = 关）。 -->
      <label class="check-row compact" for="grounding-enabled-chk">
        <input id="grounding-enabled-chk" v-model="groundingEnabled" type="checkbox" />
        {{ tr('grounding 目标定位（SAM3）') }}
      </label>
      <template v-if="groundingEnabled">
        <label for="grounding-prompt-input">{{ tr('目标描述') }}</label>
        <input
          id="grounding-prompt-input"
          v-model="form.grounding_prompt"
          :placeholder="tr('例：red cup / zip-tie head')"
        />
        <div class="field-hint" :title="tr('每次调用 Action 模型 前对主相机检测该目标并画框记录。')">{{ tr('每次 Action 模型 前检测并画框') }}</div>
        <label for="grounding-threshold-input">{{ tr('置信度阈值') }}</label>
        <input
          id="grounding-threshold-input"
          v-model.number="form.grounding_threshold"
          type="number"
          min="0.05"
          max="0.95"
          step="0.05"
          placeholder="0.5"
        />
        <div class="field-hint">{{ tr('0.3 宽松 · 0.7 严格。') }}</div>
      </template>

    </CollapsiblePanel>
    <!-- 遥操设置（2026-10 从 系统设置 / System0 执行层 拎出来）：接管那组与
         主从跟随、夹爪方向反转都是操作员上手时要做的选择，与机配（选哪台主/从
         机）分家——机配归下方 System0 执行层，本栏只放「怎么遥操」。 -->
    <CollapsiblePanel v-if="props.system0" :title="tr('遥操设置')" :summary="teleopSettingsSummary" :summary-tags="teleopSettingsTags"
      class="panel-gap" hide-summary-when-open data-setting-section="teleop">
      <div class="teleop-controls">
        <div class="teleop-input-fields">
          <label for="teleop-input-mode">
            <span>{{ tr('输入方式') }}</span>
            <select id="teleop-input-mode" v-model="teleopModeDraft" class="teleop-select" data-testid="teleop-input-mode"
              @change="scheduleTeleopInputSave">
              <option value="handles" :disabled="!masterInputModes?.handles">{{ tr('手引导/手柄') }}</option>
              <option value="pose_source" :disabled="!masterInputModes?.pose_source">{{ tr('臂姿态源') }}</option>
              <option value="joint_source" :disabled="!masterInputModes?.joint_source">{{ tr('臂关节源') }}</option>
            </select>
          </label>
          <label for="teleop-input-role">
            <span>{{ tr('输入臂') }}</span>
            <select id="teleop-input-role" v-model="teleopRoleDraft" class="teleop-select" data-testid="teleop-input-role"
              @change="scheduleTeleopInputSave">
              <option value="master" :disabled="!!masterInputModes?.source_roles?.length && !masterInputModes?.source_roles?.includes('master')">{{ tr('主臂') }}</option>
              <option value="slave" :disabled="!!masterInputModes?.source_roles?.length && !masterInputModes?.source_roles?.includes('slave')">{{ tr('从臂') }}</option>
            </select>
          </label>
        </div>
        <p v-if="teleopInputError" class="field-hint teleop-error" role="alert">{{ teleopInputError }}</p>
        <div class="teleop-row">
          <div>
            <span id="teleop-follow-label" class="teleop-title">{{ tr('主从跟随') }}
              <span v-if="followSupported && followModeText" class="teleop-mode-badge"
                data-testid="teleop-follow-mode">{{ followModeText }}</span>
            </span>
            <p v-if="!followSupported" class="field-hint">{{ tr('当前设备不支持跟随') }}</p>
          </div>
          <button
            class="teleop-switch"
            type="button"
            data-testid="teleop-follow-switch"
            :class="{ on: followDraft, busy: teleopSaving }"
            :disabled="!followSupported || followDraft === null"
            role="switch"
            :aria-checked="followDraft ? 'true' : 'false'"
            aria-labelledby="teleop-follow-label"
            :title="followSupported ? tr('模型运行时，主端跟随从端。切换在下一段动作生效。') : undefined"
            @click="followDraft = !followDraft"
          ><span class="knob" /></button>
          <p v-if="!followSupported && followMissingText" class="field-hint teleop-row-note"
            data-testid="teleop-follow-missing">{{ followMissingText }}</p>
          <p v-if="followSupported && followWarning" class="field-hint teleop-row-note"
            data-testid="teleop-follow-warning">{{ followWarning }}</p>
        </div>
        <div class="teleop-row">
          <div>
            <span id="teleop-gripper-label" class="teleop-title">{{ tr('夹爪方向反转') }}</span>
            <p v-if="!gripperSupported" class="field-hint">{{ tr('当前设备不支持夹爪控制') }}</p>
          </div>
          <button
            class="teleop-switch"
            type="button"
            data-testid="teleop-gripper-switch"
            :class="{ on: gripperDraft, busy: teleopSaving }"
            :disabled="!gripperSupported || teleopSaving"
            role="switch"
            :aria-checked="gripperDraft ? 'true' : 'false'"
            aria-labelledby="teleop-gripper-label"
            @click="gripperDraft = !gripperDraft"
          ><span class="knob" /></button>
        </div>
        <details v-if="masterInputNote || (followSupported && followModeNote)" class="setting-details teleop-details">
          <summary>{{ tr('设备能力') }}</summary>
          <p v-if="masterInputNote" class="field-hint">{{ masterInputNote }}</p>
          <p v-if="masterInputModes?.default === 'pose_source' && !masterInputModes.handles" class="field-hint">
            {{ tr('已默认使用臂姿态源；可用键盘/指针驱动虚拟主臂。') }}
          </p>
          <p v-if="followSupported && followModeNote" class="field-hint">{{ followModeNote }}</p>
        </details>
        <p v-if="teleopSaving || teleopInputSaving || teleopSavedFlash || teleopSaveError" class="field-hint teleop-status">
          <span v-if="teleopSaving || teleopInputSaving" role="status">{{ tr('保存中…') }}</span>
          <span v-else-if="teleopSavedFlash" role="status">{{ tr('已保存') }}</span>
          <span v-if="teleopSaveError" class="teleop-error" role="alert">{{ teleopSaveError }}</span>
        </p>
      </div>
      <button v-if="gripperDraft !== gripperSaved" type="button" :disabled="busy || teleopSaving" @click="saveTeleopSettings">{{ tr('应用夹爪设备设置') }}</button>
      <!-- ===== 接管：「理由必填」是弹窗的唯一触发源（勾 = 按接管即弹窗、
           填完才交权；不勾 = 点接管直接交权，弹窗根本不触发）。回放调整与
           回放调整期的并行补录都是可选增强；并行补录依赖下面「语音」组的
           ASR 听录——ASR 关了该项不显示；地址未置好仅置灰。脚本侧 watch(asrOn)
           会把已勾选的值回落关闭。 -->
      <div class="settings-group-title">{{ tr('接管') }}</div>
      <label class="check-row compact" for="takeover-replay-chk">
        <input id="takeover-replay-chk" v-model="form.takeover_replay" type="checkbox" :disabled="!takeoverReplayAvailable" />
        {{ tr('接管前调整回放') }}
      </label>
      <div v-if="!takeoverReplayAvailable" class="field-hint">{{ tr('当前设备未声明接管回放所需的状态与轨迹能力。') }}</div>
      <!-- 速度调节只在开了回放调整时才有意义——开关关掉整块收起。 -->
      <template v-if="form.takeover_replay">
        <div class="takeover-replay-row">
          <label class="replay-speed-inline" for="takeover-replay-speed-input">
            <span class="field-label">{{ tr('最高速度') }}</span>
            <input
              id="takeover-replay-speed-input"
              v-model.number="form.takeover_replay_speed_ratio"
              type="range"
              min="0.2"
              max="8"
              step="0.1"
              :aria-label="tr('接管回放最高速度倍率')"
              :title="tr('相对原轨迹速度')"
              class="replay-speed-slider"
            />
            <span class="replay-speed-value">{{ form.takeover_replay_speed_ratio }}×</span>
          </label>
        </div>
      </template>
      <!-- 并行补录开关：只在「接管回放」开着时出现（回放调整期边调整边补录
           理由）；ASR 关闭整项不显示；地址未配置好置灰。脚本侧 watch(asrOn)
           会把已勾选的值回落关闭。 -->
      <template v-if="asrEnabled && form.takeover_replay">
        <label
          class="check-row compact" for="takeover-parallel-reason-chk"
          :class="{ disabled: !asrOn }"
        >
          <input
            id="takeover-parallel-reason-chk"
            v-model="form.takeover_parallel_reason"
            type="checkbox"
            :disabled="!asrOn"
          />
          {{ tr('并行补录理由') }}
        </label>
        <div v-if="!asrOn" class="field-hint">
          {{ tr('请在系统设置中配置语音识别。') }}
        </div>
      </template>
      <!-- 理由弹窗的展示/语音开关（modal 扣门与并行补录一视同仁——同一个
           接管理由弹窗的两张皮）——接管专属 WebUI 偏好（takeoverPrefs），与
           「Watcher 方案 · 人工」判定弹窗的三键完全解耦，各选各的。出现条件 =
           弹窗可能出现（并行补录开 或 理由必填开）：静默浮窗不依赖 ASR——
           缺省关 = 整页弹窗（与失败/完成那套整页壳同一份实现），勾选才是
           右上角浮窗；自动录音/发送两项仍只在语音（ASR）开着时出现。 -->
      <template v-if="(form.takeover_replay && form.takeover_parallel_reason) || form.takeover_reason_required">
        <div class="check-row-inline">
          <label class="check-row compact" for="takeover-reason-toast-chk">
            <input id="takeover-reason-toast-chk" v-model="takeoverDialogToast" type="checkbox" />
            {{ tr('静默浮窗') }}
          </label>
          <template v-if="asrEnabled">
            <label
              class="check-row compact" for="takeover-voice-auto-begin-chk"
              :class="{ disabled: !asrOn }"
            >
              <input
                id="takeover-voice-auto-begin-chk"
                v-model="takeoverVoiceAutoBegin"
                type="checkbox"
                :disabled="!asrOn"
                :title="tr('接管理由弹窗一打开就自动开始录音')"
              />
              {{ tr('自动录音') }}
            </label>
            <label
              class="check-row compact" for="takeover-reason-auto-send-chk"
              :class="{ disabled: !asrOn }"
            >
              <input
                id="takeover-reason-auto-send-chk"
                v-model="takeoverVoiceAutoSend"
                type="checkbox"
                :disabled="!asrOn"
                :title="tr('识别出非空文本就直接补录发送，无需再点确认')"
              />
              {{ tr('自动发送') }}
            </label>
          </template>
        </div>
      </template>
      <!-- 等效判定：开关 → 条件展开「等效为」选择组（与上方「开关→条件
           展开」同款节奏）。目标判定 ∈「Watcher 判定状态圈选」——没圈选的
           状态不记等效判定（按钮置灰）；脚本侧 watch 会在圈选收窄时把已选
           目标重选到首个仍启用状态。人工遥操无可接管对象时主开关置灰。 -->
      <label class="check-row compact" for="takeover-judge-equivalent-chk" :class="{ disabled: !takeoverCapable }">
        <input
          id="takeover-judge-equivalent-chk"
          v-model="form.takeover_judge_equivalent"
          type="checkbox"
          :disabled="!takeoverCapable"
        />
        {{ tr('接管时记录判定') }}
      </label>
      <template v-if="form.takeover_judge_equivalent">
        <label>{{ tr('记录为') }}</label>
        <div class="mode-switch switch-wrap">
          <button
            v-for="s in BASE_WATCHER_STATE_OPTIONS"
            :key="s.id"
            :class="{ on: form.takeover_judge_equivalent_state === s.id }"
            :disabled="equivalentStateDisabled(s.id)"
            :title="equivalentStateDisabled(s.id) ? tr('未在 Watcher 判定状态圈选中启用') : tr(s.desc)"
            @click="form.takeover_judge_equivalent_state = s.id"
          >{{ tr(s.label) }}</button>
        </div>
      </template>
      <!-- 理由必填（理由必填矩阵的接管行）——弹窗的唯一触发源：勾 = 按
           接管即弹窗等理由，填完提交才正式交权；不勾 = 弹窗根本不触发，点
           接管直接交权。人工遥操无可接管对象时置灰。 -->
      <label class="check-row compact" for="takeover-reason-required-chk" :class="{ disabled: !takeoverCapable }">
        <input
          id="takeover-reason-required-chk"
          v-model="form.takeover_reason_required"
          type="checkbox"
          :disabled="!takeoverCapable"
        />
        {{ tr('理由必填') }}
      </label>
      <p v-if="form.takeover_reason_required" class="field-hint">{{ tr('填写理由后才交权。') }}</p>
    </CollapsiblePanel>

    <CollapsiblePanel ref="actionSettingsPanel" :title="tr('Action 方案')" :summary="runParamsSummary" :summary-tags="runParamsTags" class="panel-gap" hide-summary-when-open data-setting-section="execution">
      <!-- 执行方案：模型 = 动作模型驱动机械臂（下方一整组模型参数在这里）；
           人工 = 遥操模式，小脑不起运动环，操作员用所选 RAP 主端操作机械臂。 -->
      <div class="mode-switch">
        <button :class="{ on: form.execution_scheme === 'model' }" @click="selectExecution('model')">{{ tr('模型') }}</button>
        <button :class="{ on: form.execution_scheme === 'manual' }" @click="selectExecution('manual')">{{ tr('人工（遥操）') }}</button>
      </div>

      <!-- 以遥操启动（仅模型档）：发车即自动受理接管（等效启动瞬间按一下
           「接管」）——默认一启动就是人工遥操；随时点「↩ 取消接管」把机械臂
           交回模型执行。 -->
      <label v-if="form.execution_scheme === 'model'" class="check-row compact" for="start-teleop-chk">
        <input id="start-teleop-chk" v-model="form.start_teleop" type="checkbox" />
        {{ tr('以遥操启动') }}
      </label>
      <div v-if="form.execution_scheme === 'model' && form.start_teleop" class="field-hint"
        :title="tr('发车即进入人工遥操：机械臂从第一秒就在你手上（模型与判定照常后台跑）；随时点「↩ 取消接管（恢复模型驱动）」把机械臂交回模型。同时开「接管前轨迹回放调整」时，发车落在回放调整相位，再确认一次才交权。')">
        {{ tr('发车即接管；随时可点「取消接管」交回模型') }}
      </div>

      <!-- cycles / Action 模型 推理超时仅模型档有意义：人工遥操（仅 Watcher 链路）无
           cycle 预算、不跑 Action 模型 推理——整组不渲染（2026-09 用户反馈：置灰仍把
           「存在这项预算」摆在眼前，直接不显示更不误导）。 -->
      <div v-if="!watcherOnly" class="row">
        <div class="cell">
          <label>{{ tr('cycles（chunk 上限）') }}</label>
          <input v-model.number="form.cycles" type="number" min="1" max="2000" />
        </div>
        <div class="cell">
          <label for="vla-timeout-input">{{ tr('Action 模型推理超时（秒）') }}</label>
          <input
            id="vla-timeout-input"
            v-model.number="form.vla_timeout_s"
            type="number"
            min="1"
            max="600"
            step="0.5"
            :title="tr('单拍硬超时；慢推理可调大（如 30–120s）')"
          />
        </div>
      </div>
      <div v-if="watcherOnly" class="field-hint">
        {{ tr('仅 Watcher（人工遥操）无 cycle 预算，由操作员收尾。') }}
      </div>

      <!-- 遥操测试（2026-09-16）：不开 run 直接起停厂商遥操；motion 侧
           teleop_diag.py 旁听主臂位姿/扳机、从臂指令、从臂关节电流等逐拍
           落 JSONL，结束后自动出摘要——复盘「快速转抓夹卡、快速前后移
           不跟手」是 SDK 还是链路问题。刷新页面状态不丢（平台侧会话态）。 -->
      <div v-if="watcherOnly" class="teleop-test">
        <div class="teleop-test-row">
          <button
            v-if="!teleopTest.active"
            class="teleop-test-btn"
            :disabled="teleopTest.starting"
            @click="startTeleopTest"
          >{{ teleopTest.starting ? tr('启动中…') : tr('🛠 遥操测试') }}</button>
          <template v-else>
            <button
              class="teleop-test-btn running"
              :disabled="teleopTest.stopping"
              @click="stopTeleopTest"
            >{{ teleopTest.stopping ? tr('结束中…') : tr('⏹ 结束测试') }}</button>
            <span class="teleop-test-live" :class="{ stale: teleopTestStale }">
              {{ teleopTestDuration }}
              <template v-if="teleopTest.file"> {{ tr('· 录制') }} {{ formatBytes(teleopTest.file.bytes) }}</template>
            </span>
          </template>
        </div>
        <div v-if="teleopTest.error" class="teleop-test-note err">{{ teleopTest.error }}</div>
        <div v-else-if="teleopTest.active && !teleopTest.diagnosticsAvailable" class="teleop-test-note">
          {{ tr('遥操测试会话已启动；') }}{{ teleopTest.diagnosticsError || tr('当前执行层未提供诊断录制') }}。
        </div>
        <div v-else-if="teleopTest.active" class="teleop-test-note">
          {{ tr('遥操已直接交到你手上（无需点运行）。请重点试：') }}<strong>{{ tr('快速转抓夹关节') }}</strong>、
          <strong>{{ tr('快速前后移动机械臂') }}</strong>{{ tr('——每拍主臂/从臂/指令/关节电流都在逐拍记录； 数据滞后') }} <span :class="{ 'stale-text': teleopTestStale }">{{
            teleopTestStale ? tr('停滞（>3s 无新样本）') : tr('正常')
          }}</span>。
        </div>
        <div v-if="teleopTest.summary" class="teleop-test-result">
          <div class="teleop-test-result-head">
            {{ tr('📊 上次测试：') }}{{ formatDurationMs(teleopTest.summary.duration_ms) }} ·
            {{ formatBytes(teleopTest.summary.file_bytes) }}
          </div>
          <div class="teleop-test-channels">
            <span
              v-for="(stat, ch) in teleopTest.summary.by_channel"
              :key="ch"
              class="teleop-test-ch"
            >{{ teleopChannelLabel(ch) }} {{ stat.hz.toFixed(0) }}Hz</span>
          </div>
          <div v-if="teleopTest.file" class="teleop-test-file">{{ teleopTest.file.path }}</div>
        </div>
      </div>
      <template v-if="!watcherOnly || actionPickerOpen || vlaEditorOpen">
        <label>{{ tr('Action 模型') }}</label>
        <button type="button" class="action-model-trigger" @click="openActionPicker">
          <span class="action-model-trigger-icon">◈</span><span><strong>{{ selectedActionSource?.label || tr('选择 action 模型') }}</strong><small>{{ selectedVlaOption ? (actionConnectionLabel(selectedVlaOption)) : tr('WALL 自部署 / 云端 API / 更多模型') }}</small></span><span class="action-model-trigger-arrow">{{ tr('切换 ›') }}</span>
        </button>
        <ActionModelPicker v-if="actionPickerOpen" :options="allActionModels" :selected="form.vla_backend" :matches="vlaCompatibility" :initial-source="actionPickerSource" :initial-selection="actionPickerInitialSelection" :compatibility-check="actionCompatibilityCheck" @navigate="actionPickerSource = $event"
          @close="actionPickerOpen = false" @select="selectActionModel" @edit="openVlaEditor" @create="createActionModel" @retry="refreshActionCompatibility" />
        <ActionModelDialog v-if="vlaEditorOpen" :title="tr('配置 Action 模型')" @close="!vlaSaving && closeVlaEditor()">
        <div class="vla-editor">

          <div v-if="vlaEditingId && allActionModels.find(model => model.id === vlaEditingId)?.rap?.adapted" class="public-action-contract">{{ tr('模型已自动完成 RAP 适配，观测输入与预测输出由平台处理。') }}</div>
          <div class="vla-editor-title">
            {{ vlaEditingId ? tr('编辑服务连接（{0}）', { '0': vlaDraft.label || vlaEditingId }) : tr('新增服务连接') }}
            <button class="link-btn" type="button" :disabled="vlaSaving" @click="closeVlaEditor()">{{ tr('返回服务连接') }}</button>
          </div>

          <div class="row vla-connection-fields">
            <div class="cell">
              <label>{{ tr('服务连接名称') }}</label>
              <input v-model="vlaDraft.label" :placeholder="tr('例：张三的 4090 服务')" />
            </div>
            <div class="cell">
              <label>{{ tr('推理服务 URL') }}</label>
              <input v-model="vlaDraft.uri" placeholder="ws://10.0.0.9:9000" />
            </div>
          </div>
          <label>{{ tr('备注 / 能力与版本说明（可选）') }}</label>
          <input
            v-model="vlaDraft.notes"
            maxlength="300"
            :placeholder="tr('例：支持双臂抓取 v2；仅 32 步 chunk')"
          />
          <div class="field-hint">{{ tr('这段备注会随注册表和任务卡导出，帮助其他机器人/Agent 区分模型能力；不会当作指令发送给模型。') }}</div>
          <div class="cell">
            <label>{{ tr('鉴权密钥（API key）') }}</label>
            <input v-model="vlaDraft.apiKey" type="password" autocomplete="off"
              :placeholder="vlaSavedEndpointAuth ? tr('此地址已有认证；留空自动使用，输入可替换') : tr('输入 API key（可选）')" />
            <div class="field-hint">
              {{ vlaSavedEndpointAuth ? tr('已找到此服务地址保存的认证，留空即可自动使用。') : tr('认证仅保存在本机，不随模型卡片导出；相同地址可复用已保存认证。') }}
            </div>
          </div>
          <details v-if="!vlaWallSource && !vlaPublic" class="action-model-advanced">
          <summary><span><strong>{{ tr('高级连接设置') }}</strong><small>{{ tr('通常自动识别，无需手动调整') }}</small></span><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m6 8 4 4 4-4" /></svg></summary>
          <div class="action-advanced-body">
          <div class="row">
            <div class="cell">
              <label>{{ tr('传输协议') }}</label>
              <select v-model="vlaDraft.transport">
                <option value="harrix-msgpack">{{ tr('harrix-msgpack（Wall-X 自建直连）') }}</option>
                <option value="wallx-public-v2">WALLX API（public v2）</option>
              </select>
            </div>
            <div class="cell">
              <label class="check-row compact">
                <input v-model="vlaDraft.skipFirstStep" type="checkbox" :disabled="vlaPublic" />
                {{ tr('跳过首帧动作（当前姿态 echo）') }}
              </label>
              <div class="field-hint">{{ vlaPublic ? tr('public v2 保留完整 32 帧，不丢弃首帧。') : tr('仅在服务返回当前姿态回显时开启。') }}</div>
            </div>
          </div>

          </div></details>
          <div v-if="vlaPublic" class="public-action-contract">
            <label>{{ tr('本体与夹爪') }}</label>
            <select v-model="vlaDraft.embodiment">
              <option value="auto">{{ tr('自动跟随 System0（推荐）') }}</option>
              <option value="robotwin30_arx5">{{ tr('RoboDojo · 双 ARX X5（同步）') }}</option>
              <option value="quanta_x1_pro/gripper-g">quanta_x1_pro · G [0, 1.526]</option>
              <option value="quanta_x1_pro/gripper-h">quanta_x1_pro · H [0, 5.5]</option>
              <option value="teletwin_desktop/gripper-g">teletwin_desktop · G [0, 1.526]</option>
              <option value="teletwin_desktop/gripper-h">teletwin_desktop · H [0, 5.5]</option>
            </select>
            <small>{{ tr('TeleTwin Desktop 使用 RAP 声明的从臂位姿和夹爪开度。设备未声明夹爪型号时，请选择与实机匹配的 Desktop G 或 Desktop H。') }}</small>
            <p>{{ tr('三路 JPEG：前视、左腕、右腕 · 双臂绝对位姿 · 米 / 弧度') }}</p>
            <p>{{ vlaDraft.embodiment === 'robotwin30_arx5' ? tr('32 帧 · 同步推理') : tr('32 帧 × 33.7 ms · 支持同步与 RTC 推理') }}</p>
            <p>{{ tr('当前仅接入双臂；头部、腰部与底盘不发送。首次预热最多等待 60 秒。测试连接使用合成观测，只返回预测，不执行动作。') }}</p>
          </div>
          <details v-else-if="!vlaWallSource" class="action-model-advanced">
          <summary><span><strong>{{ tr('高级观测与动作配置') }}</strong><small>{{ tr('按需调整观测输入与动作格式') }}</small></span><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m6 8 4 4 4-4" /></svg></summary>
          <div class="action-advanced-body">
          <label>{{ tr('机器人状态') }}</label>
          <div class="row">
            <div class="cell">
              <select v-model="vlaDraft.pose">
                <option value="euler_xyz">{{ tr('每臂 7 维：xyz + 欧拉 rpy + 夹爪（Wall-X 默认）') }}</option>
                <option value="quat_xyzw">{{ tr('每臂 8 维：xyz + 四元数 + 夹爪') }}</option>
              </select>
            </div>
          </div>

          <div class="row">
            <div class="cell">
              <label>{{ tr('模型位姿参考') }}</label>
              <select v-model="vlaDraft.poseReference">
                <option value="native">{{ tr('沿用设备位姿') }}</option>
                <option value="init_ee_pose">{{ tr('相对 reset 时的末端位姿（init_ee_pose）') }}</option>
              </select>
            </div>
            <div v-if="vlaDraft.poseReference === 'init_ee_pose'" class="cell">
              <label>{{ tr('模型夹爪单位') }}</label>
              <select v-model="vlaDraft.gripperConvention">
                <option value="">{{ tr('沿用现有配置') }}</option>
                <option value="native">{{ tr('模型原生夹爪（需 checkpoint 标定）') }}</option>
                <option value="normalized_01">{{ tr('归一化开度（0 闭合，1 张开）') }}</option>
              </select>
            </div>
          </div>

          <label>{{ tr('视频输入（勾选模型需要的相机路）') }}</label>
          <div
            v-for="cam in VLA_CAMERAS"
            :key="cam.source"
            class="vla-view-row"
          >
            <label class="check-row compact">
              <input v-model="vlaDraft.viewEnabled[cam.source]" type="checkbox" />
              {{ tr(cam.label) }}
            </label>
            <input
              class="vla-view-key"
              :disabled="!vlaDraft.viewEnabled[cam.source]"
              v-model="vlaDraft.viewKeys[cam.source]"
              :placeholder="cam.source"
              :title="tr('发给模型的键名')"
            />
            <code class="vla-view-src">{{ cam.source }}</code>
          </div>

          <label class="check-row compact">
            <input v-model="vlaDraft.firstFrame" type="checkbox" />
            {{ tr('需要任务首帧（开跑前冻结一帧，之后每拍原样发送）') }}
          </label>
          <div v-if="vlaDraft.firstFrame" class="row">
            <div class="cell">
              <label>{{ tr('首帧源相机') }}</label>
              <select v-model="vlaDraft.firstFrameSource">
                <option v-for="cam in VLA_CAMERAS" :key="cam.source" :value="cam.source">{{ tr(cam.label) }}</option>
              </select>
            </div>
            <div class="cell">
              <label>{{ tr('首帧键名') }}</label>
              <input v-model="vlaDraft.firstFrameKey" placeholder="task_first_frame" />
            </div>
          </div>

          <label class="check-row compact">
            <input v-model="vlaDraft.sendPromptVariant" type="checkbox" />
            {{ tr('发送 prompt_variant 字段（harrix 的指令形态标记）') }}
          </label>

          <button class="link-btn" type="button" @click="vlaAdvanced = !vlaAdvanced">
            {{ vlaAdvanced ? tr('▾ 收起高级字段名') : tr('▸ 高级：字段名映射（键名不同才需要改）') }}
          </button>
          <template v-if="vlaAdvanced">
            <div class="row">
              <div class="cell">
                <label>{{ tr('左臂状态键名') }}</label>
                <input v-model="vlaDraft.leftKey" placeholder="follow1_pos" />
              </div>
              <div class="cell">
                <label>{{ tr('右臂状态键名') }}</label>
                <input v-model="vlaDraft.rightKey" placeholder="follow2_pos" />
              </div>
            </div>
            <div class="row">
              <div class="cell">
                <label>{{ tr('指令字段名') }}</label>
                <input v-model="vlaDraft.instructionKey" placeholder="instruction" />
              </div>
              <div class="cell">
                <label>{{ tr('任务字段名') }}</label>
                <input v-model="vlaDraft.taskKey" placeholder="task" />
              </div>
            </div>
            <div class="row">
              <div class="cell">
                <label>{{ tr('响应容器（\'pred\' 缺失退回顶层；留空 = 顶层）') }}</label>
                <input v-model="vlaDraft.respContainer" placeholder="pred" />
              </div>
              <div class="cell">
                <label>{{ tr('action horizon（留空 = 仅元信息）') }}</label>
                <input v-model.number="vlaDraft.actionHorizon" type="number" min="1" max="1024" placeholder="32" />
              </div>
            </div>
            <div class="row">
              <div class="cell">
                <label>{{ tr('响应左臂动作键名') }}</label>
                <input v-model="vlaDraft.respLeftKey" placeholder="follow1_pos" />
              </div>
              <div class="cell">
                <label>{{ tr('响应右臂动作键名') }}</label>
                <input v-model="vlaDraft.respRightKey" placeholder="follow2_pos" />
              </div>
            </div>
            <div class="field-hint">
              {{ tr('动作输出当前固定为双臂 14 维（左右各 7 维 [T,7] 拼接）——与机械臂执行链一致； 其他动作空间的后端可以连通推理但会在执行校验处被拦下。') }}
            </div>
          </template>

          </div></details>
          <div v-if="vlaDraftError" class="vla-msg err">{{ vlaDraftError }}</div>
          <div v-else-if="vlaProbe" class="vla-msg" :class="vlaProbe.ok ? 'ok' : 'err'">
            <template v-if="vlaProbe.ok">
              <div v-if="vlaProbe.source_embodiment">{{ tr('推理本体') }} · {{ vlaProbe.embodiment_mapping && vlaProbe.embodiment_mapping.device !== vlaProbe.source_embodiment ? vlaProbe.embodiment_mapping.device + ' → ' : '' }}{{ vlaProbe.source_embodiment }}</div>
              ✓ {{ vlaProbe.handshake || vlaProbe.tcp ? tr('连通') : tr('实时观测推理成功') }}{{ vlaProbe.handshake?.ok
                ? tr(' · 握手 {0} ms{1}{2}', { '0': vlaProbe.handshake.latency_ms ?? '—', '1': vlaProbe.model ? tr(' · 模型 {0}', { '0': vlaProbe.model }) : '', '2': vlaProbe.action_horizon ? ` · horizon ${vlaProbe.action_horizon}` : '' })
                : vlaProbe.tcp ? tr(' · TCP {0} ms（网络）{1}', { '0': vlaProbe.tcp.latency_ms, '1': vlaProbe.note ? `（${vlaProbe.note}）` : '' }) : '' }}{{ vlaProbeInferText }}
            </template>
            <template v-else>✗ {{ vlaProbe.error || tr('连接失败') }}</template>
          </div>
          <div v-if="vlaRtcCheckText" class="vla-msg" :class="vlaProbe?.rtc_check?.status === 'serial' ? 'warn' : 'ok'">
            {{ vlaRtcCheckText }}
          </div>
          <!-- 推理校验失败 = 服务端真实拒绝了当前配置：连通≠配置可用，
               必须红字带出服务端原始报错（2026-09-18，用户要求）。 -->
          <div
            v-if="vlaProbe?.ok && vlaProbe.inference && !vlaProbe.inference.ok && !vlaProbe.inference.skipped"
            class="vla-msg err"
          >
            {{ tr('推理校验失败（已按当前表单配置真实发送一拍合成观测）：') }}
            {{ vlaProbe.inference.error || tr('未知错误') }}
          </div>
          <div v-if="vlaProbe?.ok && vlaProbe.handshake?.metadata" class="field-hint">
            {{ tr('握手元数据：') }}{{ vlaProbe.handshake.metadata }}
          </div>
          <div v-if="vlaProbeRtcStatus" class="field-hint">{{ vlaProbeRtcStatus }}</div>
          <div v-if="vlaEditorMsg" class="vla-msg" :class="vlaEditorMsg.ok ? 'ok' : 'err'">
            {{ vlaEditorMsg.text }}
          </div>

          <div class="vla-editor-actions">
            <button class="probe-btn secondary" type="button" :disabled="vlaProbing || !vlaLiveBackend" :title="tr('保存后使用当前设备的实时三路相机和双臂状态验证；只推理，不执行动作')" @click="probeVlaLive">{{ tr('验证实时观测') }}</button>
            <button class="probe-btn secondary" type="button" :disabled="vlaProbing || !/^wss?:\/\/.+/.test(vlaDraft.uri.trim())" @click="probeVlaDraft">
              {{ vlaProbing ? tr('正在握手…') : tr('自动连接适配') }}
            </button>
            <button class="save-settings primary" type="button" :disabled="vlaSaving || !!vlaDraftError" @click="onVlaSaveClick">
              {{ vlaSaving ? tr('保存中…') : vlaEditingId ? tr('保存配置') : tr('保存为新配置') }}
            </button>
            <button
              v-if="vlaEditingId"
              class="vla-save-as secondary"
              type="button"
              :disabled="vlaSaving || !!vlaDraftError"
              :title="tr('以当前表单新建一条模型配置；原配置保持不动（显示名需改成与原配置不同）')"
              @click="saveVlaDraftAsNew"
            >
              {{ tr('另存为新配置') }}
            </button>
            <button v-if="vlaEditingId" class="vla-delete" type="button" :disabled="vlaSaving" @click="deleteVlaEntry">
              {{ tr('删除') }}
            </button>
          </div>
          <!-- 「保存配置」二次确认（2026-09-20）：编辑既有条目时先问覆盖还是另存。
               点遮罩空白处等同取消。 -->
          <div v-if="vlaSaveChoiceOpen && vlaEditingId" class="vla-choice-overlay" @click.self="vlaSaveChoiceOpen = false">
            <div class="vla-choice-dialog">
              <div class="vla-choice-title">{{ tr('保存模型配置') }}</div>
              <div class="vla-choice-text">
                {{ tr('你正在编辑既有模型配置「') }}{{ vlaDraft.label || vlaEditingId }}{{ tr('」。要直接覆盖这条配置，还是以当前表单内容另存一条新配置？') }}
              </div>
              <div class="vla-choice-actions">
                <button class="save-settings primary" type="button" :disabled="vlaSaving" @click="confirmVlaOverwrite">
                  {{ tr('覆盖当前配置') }}
                </button>
                <button class="vla-save-as secondary" type="button" :disabled="vlaSaving" @click="confirmVlaSaveAsNew">
                  {{ tr('另存为新配置') }}
                </button>
                <button class="vla-choice-cancel secondary" type="button" @click="vlaSaveChoiceOpen = false">{{ tr('取消') }}</button>
              </div>
              <div class="field-hint">
                {{ tr('「另存为新配置」原配置不动，显示名需改成与现有配置不同（同名会被拒绝）。') }}
              </div>
            </div>
          </div>
        </div>
        </ActionModelDialog>

        <label class="check-row compact" for="rtc-chk">
          <input id="rtc-chk" v-model="form.rtc" type="checkbox" />
          {{ tr('RTC 自动适配（real-time chunking）') }}
        </label>
        <div class="field-hint" :title="tr('综合判断模型服务、RAP 执行方法及端到端延迟；不满足衔接预算时自动使用同步推理。')">
          {{ form.rtc ? vlaRtcReason : tr('已关闭 RTC，使用同步推理。') }}
        </div>

      </template>
    </CollapsiblePanel>



    <CollapsiblePanel :title="tr('Watcher 方案')" :summary="watcherSummary" :summary-tags="watcherTags" class="panel-gap watcher-panel" hide-summary-when-open data-setting-section="watcher">
      <!-- ===== 主判定层 ===== -->
      <label>{{ tr('判定方式') }}</label>
      <div class="mode-switch">
        <button
          v-for="mode in JUDGE_MODES"
          :key="mode.id"
          :class="{ on: judgeMode === mode.id }"
          @click="judgeMode = mode.id"
        >{{ tr(mode.label) }}</button>
      </div>
      <div class="field-hint">{{ tr(JUDGE_MODES.find((m) => m.id === judgeMode)?.hint ?? '') }}</div>
      <!-- ===== 判定状态圈选（三方案通用）：能力上限 = 判定方案的注册表声明，
           圈选 ⊆ 上限且至少留一个；未启用状态：自动判定按「进行中」继续观察、
           人工页按键置灰、纠错链联动关闭 -->
      <label>{{ tr('判定状态') }}</label>
      <div class="mode-switch switch-wrap">
        <button
          v-for="s in watcherStateOptions"
          :key="s.id"
          :class="{ on: form.watcher_states.includes(s.id) }"
          :disabled="!verdictCapability.includes(s.id)"
          :title="verdictCapability.includes(s.id) ? tr(s.desc) : tr('当前判定方案/规则不支持「{0}」', { '0': s.label })"
          @click="toggleWatcherState(s.id)"
        >{{ tr(s.label) }}</button>
      </div>
      <div class="field-hint">
        {{ tr('勾选本次启用哪些判定（至少保留一个）；未启用的状态不再产生对应终局/纠偏。') }}
        <template v-if="!verdictCapability.includes('mistake')">
          {{ tr('当前判定方式不支持「纠错」判定，纠错能力一并关闭。') }}
        </template>
        <template v-else-if="!mistakeEnabled">{{ tr('已勾选关闭「纠错」：自动/人工纠偏本 run 不可用。') }}</template>
      </div>


      <template v-if="judgeChoice === 'link'">
        <label for="link-prompt-profile">{{ tr('判定提示词') }}</label>
        <select id="link-prompt-profile" v-model="form.link_prompt_profile">
          <option value="evidence_review">{{ tr('证据核验') }}</option>
          <option value="goal_check">{{ tr('目标直判') }}</option>
          <option value="p12a_choice">{{ tr('P12a 自动判定') }}</option>
        </select>
        <div class="field-hint">
          {{ form.link_prompt_profile === 'p12a_choice'
            ? tr('自动检测模型是否支持对十张图做首 token 打分。若不支持，使用同一个模型做 JSON 判定。')
            : form.link_prompt_profile === 'goal_check'
            ? tr('先看当前目标是否达成；证据不清楚时才参考前帧和过程。')
            : tr('结合当前画面、前帧、夹爪状态和过程记忆核验结果。') }}
        </div>
        <div class="link-judge-row">
          <div class="cell">
            <label>{{ tr('判定间隔（秒）') }}</label>
            <input
              v-model.number="form.judge_interval_s"
              type="number"
              min="0.1"
              max="10"
              step="0.1"
              :placeholder="fmtIntervalS(judgeIntervalEffective)"
            />
          </div>
          <div v-if="form.link_prompt_profile === 'p12a_choice'" class="cell">
            <label for="p12a-timeout">{{ tr('单次请求超时（秒）') }}</label>
            <input id="p12a-timeout" v-model.number="form.wallbrain_timeout_s"
              type="number" min="10" max="600" step="10" />
          </div>
          <div v-else class="cell rec-cell">
            <label class="check-row compact" for="thinking-judge-chk">
              <input id="thinking-judge-chk" v-model="form.thinking_judge" type="checkbox" />
              {{ tr('主判定思考') }}
            </label>
          </div>
        </div>
        <div class="link-judge-row">
          <div class="cell">
            <label>{{ tr('滑窗判数（最近 N 判内）') }}</label>
            <input
              v-model.number="form.link_confirm_window"
              type="number"
              min="1"
              max="20"
              step="1"
              :placeholder="String(vlmDefaults?.link_confirm_window_default ?? 5)"
            />
          </div>
          <div class="cell">
            <label>{{ tr('触发确认次数（窗内 M 判）') }}</label>
            <input
              v-model.number="form.link_confirm_n"
              type="number"
              min="1"
              max="10"
              step="1"
              :placeholder="String(vlmDefaults?.link_confirm_n_default ?? 2)"
            />
          </div>
        </div>
        <div class="field-hint">
          {{ tr('最近 N 次判定中，同一结果出现 M 次才确认（留空使用默认值 {0}/{1}）。', {
            '0': vlmDefaults?.link_confirm_window_default ?? 5,
            '1': vlmDefaults?.link_confirm_n_default ?? 2,
          }) }}
        </div>
        <!-- ===== 判定首帧（Link 私有，独立于 Watcher 共用设置） ===== -->
        <div v-if="form.link_prompt_profile !== 'p12a_choice'" class="initial-frame-setting">
          <div id="initial-frame-label" class="initial-frame-label">{{ tr('判定首帧') }}</div>
          <div class="mode-switch initial-frame-switch" role="group"
            aria-labelledby="initial-frame-label" aria-describedby="initial-frame-help">
            <button
              v-for="opt in INITIAL_FRAME_OPTIONS"
              :key="opt.id"
              type="button"
              :class="{ on: form.judge_initial_frame === opt.id }"
              :aria-pressed="form.judge_initial_frame === opt.id"
              :title="tr(opt.hint)"
              @click="form.judge_initial_frame = opt.id"
            >{{ tr(opt.label) }}</button>
          </div>
          <p id="initial-frame-help" class="initial-frame-hint">
            {{ tr(INITIAL_FRAME_OPTIONS.find((opt) => opt.id === form.judge_initial_frame)?.hint ?? '') }}
          </p>
        </div>
      </template>

      <!-- ===== 人工判定（人工 Watcher 私有）：纠偏 / 完成 / 失败三弹窗的展示
           偏好与理由必填矩阵（原「系统设置 · 人工判定」组，已挪回本方案下——
           本方案自己的弹窗开关就长在本方案里）。模型 Watcher（Link 自动
           判定头）有自己的判定设计，不读这里；接管的弹窗开关在「系统设置 ·
           接管」组，与本组解耦。「理由必填」横向一排：勾 = 确认后弹窗等理由；
           不勾 = 确认即生效。各行联动上面「判定状态」圈选——complete/error/
           mistake 未启用即置灰并回落关闭。 -->
      <template v-if="judgeChoice === 'human'">
        <div class="settings-group-title">{{ tr('人工确认次数') }}</div>
        <div class="row" style="margin-top:4px">
          <div class="cell">
            <label>{{ tr('连击 N 次同向判定才确认') }}</label>
            <input
              v-model.number="form.human_confirm_n"
              type="number"
              min="1"
              max="10"
              step="1"
              :placeholder="String(vlmDefaults?.human_confirm_n_default ?? 1)"
            />
          </div>
        </div>
        <div class="field-hint">
          {{ tr('空 =') }} {{ vlmDefaults?.human_confirm_n_default ?? 1 }}{{ tr('（点击即确认）；N>1 防误触。人工辅助（AI/规则判定下人的覆盖点击） 也用同一门——两者都是「人」在投票。') }}
        </div>
        <div class="settings-group-title">{{ tr('人工判定弹窗') }}</div>
        <div class="field-hint" style="color:var(--xr-accent-teal)">
          {{ tr('人工 Watcher 已默认启用同一套人工接管逻辑：完成无需理由；error 会先暂停并要求说明；mistake/纠偏会暂停等待指令。') }}
        </div>
        <label class="check-row compact" for="judge-dialog-toast-chk">
          <input id="judge-dialog-toast-chk" v-model="judgeDialogToast" type="checkbox" />
          {{ tr('静默吐司浮窗（判定弹窗不占整页）') }}
        </label>
        <div class="field-hint">{{ tr('开 = 纠偏 / 完成 / 失败弹窗收进右上角吐司浮窗（纠偏黄 · 完成绿 · 失败红），判定期间相机画面不被遮挡；关 = 整页暗化弹窗。') }}</div>
        <div class="reason-matrix">
          <label class="check-row compact" for="complete-reason-required-chk" :class="{ disabled: !completeStateOn }">
            <input id="complete-reason-required-chk" v-model="form.complete_reason_required" type="checkbox" :disabled="!completeStateOn" />
            {{ tr('完成理由必填') }}
          </label>
          <label class="check-row compact" for="error-reason-required-chk" :class="{ disabled: !errorStateOn }">
            <input id="error-reason-required-chk" v-model="form.error_reason_required" type="checkbox" :disabled="!errorStateOn" />
            {{ tr('失败理由必填') }}
          </label>
          <!-- 「纠偏指令必填」只在「判定状态」勾选了纠错时出现——纠错链本身
               都没启用时谈纠偏必填没有意义；取消勾选由 watch 回落关闭。 -->
          <label v-if="mistakeEnabled" class="check-row compact" for="correction-reason-required-chk">
            <input id="correction-reason-required-chk" v-model="form.correction_reason_required" type="checkbox" />
            {{ tr('纠偏指令必填') }}
          </label>
        </div>
        <div class="field-hint">
          {{ tr('勾 = 判定确认后弹窗等理由；不勾 = 确认即生效。完成/失败未启用时对应行置灰； 「纠偏指令必填」只在上面「判定状态」勾选了「纠错」时出现（取消勾选自动回落关闭）。') }}
        </div>
        <!-- 判定弹窗的语音交互：自动开工识别与自动发送（依赖「系统设置 · 语音」
             组的 ASR 听录——ASR 关了不显示；地址未配好仅置灰）。ASR 服务地址在
             「系统设置 · 语音」面板配置，可保存为平台默认。 -->
        <template v-if="asrEnabled">
          <div class="check-row-inline">
            <label
              class="check-row compact" for="judge-voice-auto-begin-chk"
              :class="{ disabled: !asrOn }"
              :title="tr('判定弹窗一打开就自动开始录音')"
            >
              <input
                id="judge-voice-auto-begin-chk"
                v-model="judgeVoiceAutoBegin"
                type="checkbox"
                :disabled="!asrOn"
              />
              {{ tr('自动录音') }}
            </label>
            <label
              class="check-row compact" for="judge-voice-auto-send-chk"
              :class="{ disabled: !asrOn }"
              :title="tr('识别出非空文本就直接发送，无需再点确认')"
            >
              <input
                id="judge-voice-auto-send-chk"
                v-model="judgeVoiceAutoSend"
                type="checkbox"
                :disabled="!asrOn"
              />
              {{ tr('自动发送') }}
            </label>
          </div>
          <div class="field-hint">
            {{ asrOn
              ? (judgeVoiceAutoSend ? tr('识别到非空文本即发送；识别为空留在弹窗。')
                                    : tr('关掉自动录音 = 弹窗里手动点 🎤 才开始。'))
              : tr('请先在「设置 → 平台偏好 → 语音输入」配置 ASR。') }}
          </div>
        </template>
      </template>

      <!-- ===== §4.2 纠错（Link / Wall Brain 的 mistake 共用）：C=mistake 确认 →
           K3 纠偏注入，回轨/兜底恢复。门控：未勾选「纠错」判定状态时整段关闭。 -->
      <template v-if="(judgeChoice === 'link') && !watcherOnly && mistakeEnabled">
        <label class="check-row compact" for="correction-chk">
          <input id="correction-chk" v-model="form.correction" type="checkbox" />
          {{ tr('自动纠错') }}
        </label>
        <div class="field-hint">
          {{ tr('判定到「做错但可纠偏」（mistake：抓错对象、放错容器——区别于目标不可达的 error）时，用 K3 快速生成一条短纠偏指令临时接管执行；判定回轨或纠偏 cycle 保底预算用尽后恢复原步——答错就地自己改， 不用打扰大脑。影子模式（判定控制权关）下只记录不注入。') }}
        </div>
        <template v-if="form.correction">
          <div class="row">
            <div class="cell">
              <label>{{ tr('纠错确认次数') }}</label>
              <input
                v-model.number="form.mistake_confirm_n"
                type="number"
                min="1"
                max="5"
                step="1"
                :placeholder="String(vlmDefaults?.mistake_confirm_n_default ?? 2)"
              />
            </div>
            <div class="cell">
              <label>{{ tr('纠偏 cycle 保底') }}</label>
              <input
                v-model.number="form.correction_cycles"
                type="number"
                min="1"
                max="30"
                step="1"
                :placeholder="String(vlmDefaults?.correction_cycles_default ?? 5)"
              />
            </div>
          </div>
          <div class="row">
            <div class="cell">
              <label>{{ tr('每步最大纠偏次数') }}</label>
              <input
                v-model.number="form.max_corrections_per_step"
                type="number"
                min="1"
                max="10"
                step="1"
                :placeholder="String(vlmDefaults?.max_corrections_per_step_default ?? 3)"
              />
            </div>
            <div class="cell" />
          </div>
          <div class="field-hint">
            {{ tr('mistake 确认（默认 2，滑窗同向票数；比终局 confirm_n 响应更快）触发纠偏； 同一子步纠偏集数用尽后再次 mistake 即升级为 error 并回报大脑——反复纠不回来的小错误不让机械臂死循环。') }}
          </div>
        </template>
      </template>

      <template v-if="judgeChoice === 'link'">
      <label>{{ tr('长期记忆来源') }}</label>
      <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;margin:4px 0 2px">
        <label class="check-row compact" for="long-memory-bridge-chk">
          <input
            id="long-memory-bridge-chk"
            v-model="form.long_memory_bridge"
            type="checkbox"
            @change="rememberLongMemoryChoice('long_memory_bridge')"
          />
          {{ tr('大脑长期记忆') }}
        </label>
        <label class="check-row compact" for="long-memory-builtin-chk">
          <input
            id="long-memory-builtin-chk"
            v-model="monitorLongMemory"
            type="checkbox"
            @change="rememberLongMemoryChoice('long_memory_builtin')"
          />
          {{ tr('Monitor 长期摘要') }}
        </label>
      </div>
      <div class="field-hint">
        {{ tr('大脑在关联任务中核实可复用的进展后写回记忆。Monitor 按设定频率生成摘要。两路都作为历史上下文，判定以当前画面为准。') }}
      </div>
      </template>

      <template v-if="judgeChoice === 'link'">
        <div class="lane-divider">{{ tr('判定模型') }}</div>
        <div class="monitor-model-group">
          <label class="monitor-field-row">
            <span>{{ tr('模型来源') }}</span>
            <select :value="judgeModelSource" data-testid="judge-model-source"
              @change="form.vlm_source = ($event.target as HTMLSelectElement).value as FormState['vlm_source']">
              <option value="brain">{{ tr('Brain 默认模型') }}</option>
              <option value="independent">{{ tr('独立配置') }}</option>
            </select>
          </label>
          <div v-if="judgeModelSource === 'brain'" class="model-source-description">{{ tr('跟随 Brain 模型设置，需支持图像输入。') }}</div>
          <template v-else>
            <label class="monitor-field-row">
              <span>URL</span>
              <input v-model="form.vlm_base_url" :placeholder="vlmDefaults?.vlm_base_url || 'http://host:8000/v1'"
                data-testid="judge-model-url" />
            </label>
            <label class="monitor-field-row">
              <span>{{ tr('模型名') }}</span>
              <input v-model="form.vlm_model" :placeholder="vlmDefaults?.vlm_model || tr('模型名称')" />
            </label>
            <label class="monitor-field-row">
              <span>API Key</span>
              <input v-model="form.vlm_api_key" type="password" autocomplete="off"
                :placeholder="vlmDefaults?.vlm_api_key_set ? tr('服务端已配置') : ''" />
            </label>
            <div v-if="vlmEndpointMissing" class="watcher-warning monitor-warning">
              {{ tr('请成对填写判定模型地址和模型名称') }}
            </div>
          </template>
        </div>
      </template>

      <!-- ===== 规则栏（2026-09 建制 v3 规则属块；2026-10 增列失败规则）：
           规则名即判断逻辑——「归位判完成」先实测任一臂实质离开 home 区（位移
           过远带）、再连续停留在
           归位带/球内达到「停留判定时长」即判 complete；「无运动判失败」持续
           无运动达到「无运动判定时长」即判 error，都不跟随别的 watcher 方案的
           判断逻辑。启用规则 = 规则方案的判定来源（至少一项）；开关打开才展开
           各自的服务选项（停留判定时长/球半径/球心/归零自动标定、无运动判定
           时长）。属规则方案栏——渲染于「Watcher 共用设置」之上，只在「判定
           方式 = 规则」时出现；归位关联字段与 Link 的「规则兜底」是同一个
           home_judge（切法回填不丢勾选）。 -->
      <template v-if="judgeChoice === 'rules'">
        <!-- 2026-09 v3：块内不再设栏标（「归位完成（判定来源）」标题下线）——
             规则名本身在下方开关（归位判完成 = 回位停留达标 → 判定完成）；老概念名
             「归位判断（home_judge）」仍旧贯穿代码、事件与文档，唯本规则页显示名
             改归位判完成。 -->
        <div class="home-judge-options">
          <div class="watcher-option">
            <div class="home-judge-switch-row">
              <label class="check-row compact" for="home-judge-chk">
                <input id="home-judge-chk" v-model="form.home_judge" type="checkbox" />
                {{ tr('归位判完成') }}
              </label>
              <span class="home-judge-ref-inline">
                <button type="button" class="home-ref-btn" :disabled="homeJudgeRefBusy" @click="onHomeJudgeCalibrate">
                  {{ homeJudgeRefBusy ? tr('标定中…') : tr('标定') }}
                </button>
                <button type="button" class="home-ref-btn" :disabled="homeJudgeRefBusy || !homeJudgeRef" @click="onHomeJudgeRefClear">
                  {{ tr('清除') }}
                </button>
                <span class="field-hint" style="margin:0">{{ homeJudgeRefSummary }}</span>
              </span>
            </div>
            <div class="field-hint">
              {{ tr('规则方案的') }}<strong>{{ tr('判定来源') }}</strong>{{ tr('之一：打开 = 启用「归位判完成」规则——先实测任一臂 实质离开 home 区（位移过远带：关节 ≳15° / 位姿 ≳15cm，微挪不算）、 再双臂同时回带内且连续停留达到「停留判定时长」即投「完成」票 （一直蹲在 home 区不会触发）。「完成」未在上方「判定状态」圈选时本规则不投票； 且此时若未启用「无运动判失败」，服务端将拒绝发车（表单侧回落关闭本开关、 开始按钮同闸）。 打开本开关才展开其专属选项进行调节。') }}
            </div>
            <div v-if="rulesSourceMissing" class="field-hint" style="color:#c02626">
              {{ tr('规则方案需要至少一项能投终局票的规则才能发车：勾选「归位判完成」/「无运动判失败」； 已启用「归位判完成」但「完成」未圈选且未启用「无运动判失败」的，服务端同样拒绝发车—— 圈选「完成」、启用「无运动判失败」，或关闭「归位判完成」。') }}
            </div>
          </div>
          <template v-if="form.home_judge">
          <div class="field-hint">
            {{ tr('判断逻辑：先实测任一臂实质离开 home 区（位移过远带 ≳15°/15cm，防发车即在带内 自动完成与步进后残摆复武装），再双臂同时回带内并连续停留 → 判「完成」； 带内口径两档——标定后 = 两臂末端位置落 home 球 （球心 ± 半径，只看位置不看朝向/夹爪，本页唯一要设的宽度）； 未标定 = 内置关节零位带（±5°、底座旋转电机豁免；不是面板参数）。 「完成」未圈选 / 暂停 / 悬停 / 弹窗 / 接管期间弃权。') }}
          </div>
          <div class="row" style="margin-top:6px">
            <div class="cell">
              <label>{{ tr('停留判定时长（秒）') }}</label>
              <input v-model.number="form.home_judge_settle_s" type="number" min="0.2" max="10" step="0.1" :placeholder="tr('缺省 1')" />
              <div class="field-hint">
                {{ tr('连续停留在归位带内达到本时长（默认 1 秒）即判「完成」 （内部 0.2s/拍采样，规则方案下时延咬在本时长内）。') }}
              </div>
            </div>
            <div class="watcher-option">
              <label class="check-row compact" for="home-judge-auto-cal-chk">
                <input id="home-judge-auto-cal-chk" v-model="form.home_judge_auto_calibrate" type="checkbox" />
                {{ tr('关节归零自动标定') }}
              </label>
              <div class="field-hint">
                {{ tr('每次关节归零到位后，自动把当前双臂末端位置重标为 home 球心 （后台执行、不阻塞主链路；下一条 run 起生效）；关（默认）= 球心只随上方手动「标定」变化。') }}
              </div>
            </div>
          </div>
          <div class="row" style="margin-top:6px" v-if="homeJudgeRef">
            <div class="cell">
              <label>{{ tr('归位球半径（厘米）') }}</label>
              <div class="home-radius-row">
                <input
                  v-model.number="homePosTolCm" type="range" min="0.5" max="50" step="0.1"
                  class="home-radius-slider" :aria-label="tr('归位球半径滑块')" />
                <input
                  v-model.number="homePosTolCm" type="number" min="0.5" max="50" step="0.1"
                  class="home-radius-input" />
              </div>
              <div class="field-hint">
                {{ tr('可拖滑块或在数字框直输（0.5 ~ 50cm，0.1cm 步进；默认 2cm）。 两臂末端位置离球心均 ≤ 半径即归位——只看位置，不看朝向/夹爪。 实机归零落地散布 ≤4mm，2cm ≈ 5× 裕量。且需先实测任一臂实质离开 （位移 ≥15cm / 3×半径 取大）再双臂同时落回才算归位；不带「离开 → 落回」 的微挪步不适用归位判完成。') }}
              </div>
            </div>
          </div>
          <div class="field-hint" v-else>
            {{ tr('未标定 home 球心：按内置关节零位带判定（每关节 |角度| ≤ 5° 视为归位、 底座旋转电机豁免——此口径是内置反误拍常量，不是面板参数，2026-09 v3 建制）。建议把双臂摆到认定的 home 位姿后点上方「标定」，判定 即改用位姿球模式（IK 关节散射免疫）。') }}
          </div>
          <div class="row" style="margin-top:6px">
            <div class="cell">
              <div class="field-hint">
                {{ tr('球心标定（按钮在上方开关同行）：平台「归零」归零到笛卡尔 home 位姿，IK 解不唯一——同一 home 位姿下部分关节能漂 ±9~12°，关节空间判定怎么调容差都糊不住。标定后归位 = 两臂末端 位置落「球心 ± 半径」的小球（与归零目标同一空间，IK 散射天然免疫）。 操作：先把双臂归零/摆到你认定的 home 位姿，再点上方「标定」（标定读取的就是当前位姿）—— 下一条 run 起生效；对正在跑的 run 不生效。标定只读当前位姿，不会驱动机械臂。') }}
              </div>
              <details v-if="homeJudgeRef" class="field-hint" style="margin-top:4px">
                <summary>{{ tr('查看球心坐标（米，左臂末端 xyz + 右臂末端 xyz）') }}</summary>
                <code style="font-size:12px">{{ homeJudgeRef.map((v) => v.toFixed(4)).join(', ') }}</code>
              </details>
              <div v-if="homeJudgeRefNote" class="field-hint" style="margin-top:4px">{{ homeJudgeRefNote }}</div>
            </div>
          </div>
          <!-- 「关节归零自动标定」已与「停留判定时长」同行（2026-09 v3 用户定调，
                 独立选项块下线）。 -->
          </template>
          <!-- 「无运动判失败」规则（2026-10 建制）：规则方案的失败判定规则——双臂
               持续无运动（任一关节累计位移超 1° 记一次运动）达到「无运动判定时长」即投
               「失败」票，与归位触发同一滑窗确认通道。门控：「失败」未在上方「判定状态」
               圈选时开关置灰、勾选由脚本 watch 回落关闭（服务端对「显式 true + 未圈失败」
               400 教学报错，同一条门）。 -->
          <div class="watcher-option">
            <label class="check-row compact" for="motion-judge-chk" :class="{ disabled: !errorStateOn }">
              <input
                id="motion-judge-chk" v-model="form.motion_judge" type="checkbox"
                :disabled="!errorStateOn"
                :title="errorStateOn ? tr('双臂持续无运动超时即投失败票') : tr('先在上方「判定状态」勾选「失败」，才能启用本规则')" />
              {{ tr('无运动判失败') }}
            </label>
            <div class="field-hint">
              {{ tr('规则方案的') }}<strong>{{ tr('失败判定规则') }}</strong>{{ tr('：双臂持续无运动达到「无运动判定时长」 即投「失败」票，走本道滑窗确认（任一关节累计位移超过 1° 记一次运动， 伺服保持位置的底噪不会记；暂停/悬停/弹窗/接管期间不计时）。') }}
              <template v-if="!errorStateOn">{{ tr('启用本规则要先在上方「判定状态」勾选「失败」。') }}</template>
            </div>
            <div v-if="form.motion_judge" class="row" style="margin-top:6px">
              <div class="cell">
                <label>{{ tr('无运动判定时长（秒）') }}</label>
                <input v-model.number="form.motion_judge_timeout_s" type="number" min="1" max="300" step="1" :placeholder="tr('缺省 10')" />
                <div class="field-hint">
                  {{ tr('持续无运动本时长（默认 10 秒）即判「失败」（内部 0.2s/拍采样， 规则方案下时延咬在本时长内）。') }}
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>

      <!-- ===== Watcher 共用选项：与具体判定方案分开 ===== -->
      <div class="watcher-common-divider"><span>{{ tr('Watcher 共用设置') }}</span></div>
      <div class="watcher-core-options watcher-common-options">
        <div class="watcher-option">
          <label class="check-row compact" for="enforce-stop-chk">
            <input id="enforce-stop-chk" v-model="form.enforce_stop" type="checkbox"
              aria-describedby="enforce-stop-help" @change="enforceTouched = true" />
            {{ tr('判定控制权') }}
          </label>
          <p id="enforce-stop-help" class="watcher-help">{{ form.enforce_stop ? tr('判定结果控制任务。') : tr('只记录判定。') }}</p>
        </div>
        <template v-if="judgeChoice === 'link' || judgeChoice === 'rules'">
          <div class="watcher-option">
            <label class="check-row compact" for="human-assist-chk">
              <input id="human-assist-chk" v-model="form.human_assist" type="checkbox" aria-describedby="human-assist-help" />
              {{ tr('人工辅助') }}
            </label>
            <p id="human-assist-help" class="watcher-help">{{ tr('可手动覆盖判定。') }}</p>
          </div>
        </template>
        <template v-if="judgeChoice === 'link'">
          <div class="watcher-option">
            <label class="check-row compact" for="takeover-on-error-chk">
              <input id="takeover-on-error-chk" v-model="form.takeover_on_error" type="checkbox" aria-describedby="takeover-on-error-help" />
              {{ tr('失败转接管') }}
            </label>
            <p id="takeover-on-error-help" class="watcher-help">{{ form.takeover_replay
              ? tr('判定失败后先调整回放，再交给人工。')
              : tr('判定失败时转为人工接管。') }}</p>
          </div>
        </template>
        <div v-if="judgeChoice === 'link'" class="watcher-option">
          <label class="check-row compact" for="home-judge-chk">
            <input id="home-judge-chk" v-model="form.home_judge" type="checkbox" aria-describedby="rule-fallback-help" />
            {{ tr('规则兜底') }}
          </label>
          <p id="rule-fallback-help" class="watcher-help">{{ tr('归位规则可判完成。') }}</p>
        </div>
      </div>

    </CollapsiblePanel>

    <!-- Monitor 方案（2026-09）：与判定方式正交的独立监视通道，三方案通用；
         中期记忆的唯一棚（旧 Link 栏下的「中期层」开关/节奏板块已并入本栏）。
         独立成栏而不是塞进「Watcher 方案」里——中期记忆的全部设置面就是这一栏，
         操作员在左列方案清单里一眼能找到。 -->
    <CollapsiblePanel
      :title="tr('Monitor 方案')"
      :summary="monitorSummary" :summary-tags="monitorTags"
      class="panel-gap monitor-panel"
      hide-summary-when-open data-setting-section="monitor"
    >
      <div class="home-judge-options monitor-options">
        <div class="monitor-switch-row">
          <span class="monitor-label">{{ tr('监视通道') }}</span>
          <div class="mode-switch">
            <button :class="{ on: form.monitor === 'none' }" @click="memoryLaneTouched = true; form.monitor = 'none'">
              {{ tr('关') }}
            </button>
            <button :class="{ on: form.monitor === 'mid_term' }" @click="memoryLaneTouched = true; form.monitor = 'mid_term'">
              {{ tr('中期观察') }}
            </button>
          </div>
        </div>
        <template v-if="form.monitor === 'mid_term'">
          <div class="monitor-grid">
            <label class="monitor-field" :title="tr('多久看一次（1–300 秒）')">
              <span>{{ tr('观察节奏（秒）') }}</span>
              <input v-model.number="form.mid_term_s" type="number" min="1" max="300" step="1" />
            </label>
            <label class="monitor-field" :title="tr('一次看多长（1–300 秒）；大于节奏即相邻窗口重叠')">
              <span>{{ tr('观察窗口（秒）') }}</span>
              <input v-model.number="form.window_s" type="number" min="1" max="300" step="1" />
            </label>
          </div>
          <label class="check-row compact" for="monitor-thinking-chk"
            :title="tr('Monitor 叙述时开思考（自成一体，不沿用判定侧思考开关/env）')">
            <input
              id="monitor-thinking-chk"
              v-model="form.monitor_thinking"
              type="checkbox"
              @change="memoryLaneTouched = true"
            />
            {{ tr('观察思考') }}
          </label>
          <!-- 内置长期（2026-10 重设计）：压缩参数随 Monitor 走——周期/压缩思考
               是监视进程自己的旋钮（自 Watcher 栏迁入）。 -->
          <template v-if="form.long_memory_builtin">
            <div class="monitor-grid">
              <label class="monitor-field"
                :title="tr('≈ 每 {0} 秒压缩一次长期', { '0': (midTermSeconds * longTermMidterms).toFixed(1) })">
                <span>{{ tr('长期周期（段）') }}</span>
                <input v-model.number="form.long_term_midterms" type="number" min="1" max="60" step="1" />
              </label>
              <label class="check-row compact monitor-check-cell" for="monitor-thinking-long-chk"
                :title="tr('压缩长期时也开思考')">
                <input
                  id="monitor-thinking-long-chk"
                  v-model="form.monitor_thinking_long"
                  type="checkbox"
                  @change="memoryLaneTouched = true"
                />
                {{ tr('压缩思考') }}
              </label>
            </div>
          </template>
          <div class="monitor-model-group">
            <div class="monitor-group-title">{{ tr('监视模型') }}</div>
            <label class="monitor-field-row">
              <span>{{ tr('模型来源') }}</span>
              <select :value="monitorModelSource" data-testid="monitor-model-source"
                @change="form.monitor_vlm_source = ($event.target as HTMLSelectElement).value as FormState['monitor_vlm_source']">
                <option value="brain">{{ tr('Brain 默认模型') }}</option>
                <option value="independent">{{ tr('独立配置') }}</option>
              </select>
            </label>
            <div v-if="monitorModelSource === 'brain'" class="model-source-description">{{ tr('跟随 Brain 模型设置，需支持图像输入。') }}</div>
            <template v-else>
              <label class="monitor-field-row">
                <span class="monitor-field-name">URL</span>
                <input
                  v-model="form.monitor_vlm_base_url"
                  placeholder="http://host:8000/v1"
                />
              </label>
              <label class="monitor-field-row">
                <span class="monitor-field-name">{{ tr('模型名') }}</span>
                <input v-model="form.monitor_vlm_model" :placeholder="tr('模型名称')" />
              </label>
              <label class="monitor-field-row"
                :title="monitorVlmSavedApiKey && !form.monitor_vlm_api_key.trim() ? tr('服务端已配置：显示脱敏占位符；可输入新密钥替换（只存服务端机密文件）') : tr('输入后保存为平台机密默认，不回显明文；只用于本次运行的密钥直接填在此处即可。')">
                <span class="monitor-field-name">API Key</span>
                <input v-model="displayMonitorVlmApiKey" type="password" autocomplete="off" data-testid="monitor-api-key" />
              </label>
            </template>
          </div>
          <div v-if="monitorModelMissing" class="watcher-warning monitor-warning">
            {{ tr('请成对填写监视模型地址和模型名称') }}
          </div>
          <div class="monitor-rules-block">
            <label for="monitor-rules">{{ tr('监视规则（一行一条）') }}</label>
            <textarea
              id="monitor-rules"
              v-model="form.watch_rules"
              rows="3"
              :placeholder="tr('留空只发阶段汇报')"
            />
            <div v-if="watchRulesWarn" class="field-hint" style="color:var(--xr-warn)">{{ watchRulesWarn }}</div>
          </div>
        </template>
      </div>
    </CollapsiblePanel>

    <!-- XR-Harness Agent 接入配置:基座模型三件套 + 「Agent 联动」开关(自检→拉起),只管
         Agent 模式通讯；右侧网页嵌入栏是独立的通用 iframe。
         放在 Watcher 方案之下、System0 之前,同属「平台对接层」配置带。 -->
    <XrHarnessPanel
      v-if="form.mode === 'agent' || agentConfigOpen"
      :client="props.client"
      class="panel-gap"
      data-setting-section="xr"
      @ready="onXrhReady"
      @disabled="onXrhDisabled"
    />
    <!-- The settings target belongs to the same app render; resolve it after
         the root has been inserted, including a direct reload into Debug. -->
    <Teleport defer :to="props.deviceSettingsTarget ?? 'body'" :disabled="!props.deviceSettingsTarget || !props.deviceSettingsActive">
    <System0Panel
      ref="system0PanelRef"
      :rtc="form.rtc"
      :vla-backend="form.vla_backend"
      :client="props.client"
      :refresh-key="system0RefreshKey"
      :system0="props.system0"
      :busy="props.busy || sending"
      class="system0-submit-panel"
      style="margin: 0"
      data-setting-section="system0"
      @changed="onSystem0Changed"
      @save-state="onSystem0SaveState"
    />

      <div v-if="props.deviceSettingsTarget && props.deviceSettingsActive" class="device-settings-save" role="status">
        <span v-if="system0SaveState?.status === 'saving'">{{ tr('保存中…') }}</span>
        <span v-else-if="system0SaveState?.error" role="alert">{{ system0SaveState.error }}</span>
        <span v-else>{{ tr('设备配置自动保存') }}</span>
        <button v-if="system0SaveState?.error" type="button" :disabled="props.busy || sending" @click="saveDeviceSettings">{{ tr('重试保存') }}</button>
      </div>
    </Teleport>
    <Teleport defer :to="props.deviceSettingsTarget ?? 'body'" :disabled="!props.deviceSettingsTarget">
    <RobotToolsPanel class="panel-gap" :client="props.client" :system0="props.system0" :refresh-key="system0RefreshKey" />
    </Teleport>

    <!-- Shared run defaults are saved separately from task cards and device settings. -->
    <div class="defaults-row">
      <button type="button" class="defaults-save" data-testid="platform-defaults-save"
        :class="{ dirty: defaultsDirty, primary: defaultsDirty && !defaultsFailed, done: defaultsDone, failed: defaultsFailed }"
        :disabled="!defaultsDirty || props.busy || sending || defaultsSaving"
        :aria-busy="defaultsSaving || undefined"
        :title="defaultsButtonTitle"
        @click="savePlatformDefaults">
        <span v-if="defaultsSaving" class="defaults-spinner" aria-hidden="true" />
        <span v-else-if="defaultsDone" class="defaults-check" aria-hidden="true">✓</span>
        <span class="defaults-label">{{ defaultsButtonLabel }}</span>
      </button>
      <span v-if="defaultsFailed" class="defaults-error" role="alert">{{ defaultsError || tr('保存失败，请重试。') }}</span>
      <span v-else-if="defaultsDirty" class="defaults-hint" role="status">{{ tr('有未保存的配置改动。') }}</span>
    </div>
    <div class="card-row" data-setting-section="card" role="group" :aria-label="tr('任务卡')">
      <button class="card-gen" type="button" @click="openCardDialog">{{ tr('生成卡片') }}</button>
      <button class="card-load" type="button" :disabled="cardLoadBusy" @click="openCardPicker">{{ tr('加载卡片') }}</button>
    </div>
    </section>

    <section v-if="editingCard || cardVlaNote || cardLoadNote" class="setup-section setup-cards" :aria-label="tr('任务卡')">
    <!-- 编辑卡片的落点：不弹新框，直接在上方表单改指令与参数，下方框改文案
         （标题/用途/摘要/注意事项）→ 这里整体保存（id 不变，还是同一张卡）。 -->
    <div v-if="editingCard" class="card-editing">
      <div class="card-editing-head">
        <span class="card-editing-tag">{{ tr('编辑中') }}</span>
        <code class="card-editing-id">{{ editingCard.card_id }}</code>
      </div>
      <div class="card-editing-fields">
        <label class="card-edit-field">
          <span>{{ tr('标题') }}<em>{{ tr('（必填，≤120 字）') }}</em></span>
          <input v-model="editCardTitle" maxlength="120" :placeholder="tr('卡片在列表/飞书里靠标题区分')" />
        </label>
        <label class="card-edit-field">
          <span>{{ tr('标签') }}<em>{{ tr('（逗号分隔；用途、能力和场景都写在这里）') }}</em></span>
          <input v-model="editCardTags" maxlength="1200" :placeholder="tr('整理衣物, 双臂, 精细抓取')" />
        </label>
        <label class="card-edit-field">
          <span>{{ tr('摘要') }}<em>{{ tr('（可选，≤600 字）') }}</em></span>
          <textarea v-model="editCardSummary" rows="2" maxlength="600" :placeholder="tr('一句话说清这张卡干什么')" />
        </label>
        <label class="card-edit-field">
          <span>{{ tr('注意事项') }}<em>{{ tr('（可选，≤2000 字；执行模式指南页展示给执行员）') }}</em></span>
          <textarea v-model="editCardNotes" rows="3" maxlength="2000" :placeholder="tr('执行前要注意什么，写给执行员看')" />
        </label>
      </div>
      <div class="card-editing-actions">
        <button class="card-save primary" type="button" :disabled="cardSaveBusy" @click="saveCardEdits">
          {{ cardSaveBusy ? tr('保存中…') : tr('保存卡片修改') }}
        </button>
        <button class="card-edit-exit" type="button" :disabled="cardSaveBusy" @click="exitCardEdit">{{ tr('退出编辑') }}</button>
      </div>
      <p class="card-editing-hint">{{ tr('指令与参数在上方表单直接改；标题、摘要、提醒和标签在本框改——保存后 card_id 不变。') }}</p>
    </div>
    <div v-if="cardVlaNote" class="transfer-note" :class="{ bad: true }">{{ cardVlaNote }}</div>
    <div v-if="cardLoadNote" class="transfer-note" :class="{ bad: !cardLoadNote.ok }">{{ cardLoadNote.text }}</div>

    </section>


    </Teleport>
    <!-- 加载卡片：与执行模式同一个选择弹窗（专业 manage 开·编辑/删除；
         「编辑」不弹编辑框——映射到本表单进入编辑态，横幅见卡片按钮区上方）。
         传 cards-api 后弹窗多出「导入卡片」面板（粘贴别人复制来的卡片全文，
         入库 + 依赖安装后当即选中回填）与每张卡的「复制」按钮（剥 runtime
         的整卡文本直发他人导入，即生成的反向通道）。 -->
    <TaskCardPickerDialog
      v-if="cardPickerOpen"
      :cards="cardLibrary"
      :cards-api="client"
      manage
      @close="cardPickerOpen = false"
      @select="applyPickedCard"
      @edit="startCardEdit"
      @delete="deleteLibraryCard"
    />

    <!-- 专业模式交付通道：当前表单 → 任务卡片（保存后复制发飞书；执行模式粘贴导入）。 -->
    <TaskCardDialog
      v-if="cardDialogOpen"
      :cards-api="client"
      :instruction="cardInstructionBlock"
      :groups="cardGroups"
      :vla-backend-def="selectedVlaBackendDef"
      :created-by="operatorId ?? ''"
      @close="cardDialogOpen = false"
      @operator="emit('operator', $event)"
    />
  </section>
</template>

<style scoped>
.instruction-label { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 4px 12px; }
.primary-instruction {
  width: 100%;
  box-sizing: border-box;
  min-height: 54px;
  max-height: 180px;
  padding: 8px 10px;
  line-height: 1.5;
  field-sizing: content;
  resize: vertical;
}
.instruction-label button { border:0;background:transparent;color:var(--xr-action);font:inherit;font-size:12px;cursor:pointer;padding:4px }

.settings-link { width: 100%; padding: 12px 0; text-align: left; border: 0; background: transparent; color: var(--xr-action-strong); cursor: pointer; font: inherit; }
.device-settings-save { display: flex; align-items: center; gap: 12px; margin: 12px 0 24px; color: var(--xr-muted); font-size: 12px; }
.device-settings-save button { padding: 8px 14px; border: 1px solid var(--xr-line-control); border-radius: 6px; background: var(--xr-surface-soft); color: var(--xr-text); cursor: pointer; font: inherit; }
.device-settings-save button:disabled { opacity: .5; cursor: default; }

.teleop-input-actions { display: flex; gap: 6px; align-items: center; }
.teleop-select { font-size: 11px; padding: 4px 6px; border: 1px solid var(--xr-line-control); border-radius: 6px; background: var(--xr-surface); }
.teleop-desc.danger { color: var(--xr-danger); }
.card {
  background: var(--xr-surface);
  border: 0;
  border-radius: var(--xr-radius-sm);
  padding: 0 18px 18px;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 0;
}
.card.external-panels { padding: 0; }
.setup-section { display: flex; flex-direction: column; gap: 5px; }
.setup-settings { gap: 0; }
.setup-settings :deep(.panel) { margin-top: 0; border: 0; border-radius: 0; border-bottom: 1px solid var(--xr-line-soft); }
.setup-settings :deep(.panel > .head) { padding: 10px 2px; gap: 8px; min-height: 42px; }
.setup-settings :deep(.panel > .head > .title) { font-weight: 500; }
.setup-settings :deep(.panel > .head > .summary) { flex: 1; margin-left: auto; text-align: right; font-size: 11px; }
.setup-settings :deep(.panel > .body) { border-top: 0; padding: 4px 6px 16px; }
.setup-settings > :is(.defaults-row, .card-row) { margin-top: 10px; }
.setup-description { margin: 0 0 12px; color: var(--xr-muted); font-size: 11px; line-height: 1.65; }
.form-context { display: flex; align-items: flex-start; gap: 6px; margin: 0 0 12px; font-size: 11px; color: var(--xr-muted); line-height: 1.6; }
.form-context svg { flex: none; width: 14px; height: 14px; margin-top: 2px; fill: none; stroke: currentColor; stroke-width: 1.35; }
.task-detail { margin-top: 12px; padding: 0 10px; border: 1px solid var(--xr-line-soft); border-radius: 6px; font-size: 12px; color: var(--xr-muted); }
.task-detail summary { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 9px 0; cursor: pointer; list-style: none; }
.task-detail summary::-webkit-details-marker { display: none; }
.task-detail summary::after { content: ''; width: 5px; height: 5px; flex: none; margin-inline-end: 2px; border-right: 1.5px solid currentColor; border-bottom: 1.5px solid currentColor; transform: rotate(45deg); }
.task-detail[open] summary { color: var(--xr-text); }
.task-detail[open] summary::after { transform: rotate(225deg); }
.task-detail :is(input, textarea) { width: 100%; box-sizing: border-box; margin: 0 0 10px; font: inherit; line-height: 1.65; }
.task-detail textarea { min-height: 78px; padding: 9px 10px; resize: vertical; }
.setup-task > .mode-switch { margin-top: 0; }

/* Secondary (rarely-touched) sections share one collapsible style with a gap rhythm. */
.panel-gap {
  margin-top: 8px;
}
/* Sub-section separator inside the watcher panel (判定模型接入). */
.lane-divider {
  margin: 10px 0 4px;
  padding-top: 8px;
  border-top: 1px dashed var(--xr-line-strong);
  font-size: var(--xr-fs-body);
  font-weight: 700;
  color: var(--xr-text-2);
  letter-spacing: 0.04em;
}
.mode-switch {
  display: flex;
  gap: 3px;
  margin: 6px 0 14px;
  padding: 3px;
  background: var(--xr-surface-2);
  border: 0;
  border-radius: var(--xr-radius-sm);
  overflow: hidden;
}
/* 遥操测试（2026-09-16）：人工遥操档下的独立会话按钮 + 录制状态行 +
   结束摘要（每通道频率徽章）。 */
.teleop-test {
  margin: 6px 0 4px;
  padding: 8px 10px;
  border: 1px solid var(--xr-info-line);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.teleop-test-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.teleop-test-btn {
  background: var(--xr-action-fill);
  color: #fff;
  border: none;
  border-radius: var(--xr-radius-sm);
  padding: 7px 14px;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  cursor: pointer;
}
.teleop-test-btn:hover:not(:disabled) {
  filter: brightness(0.93);
}
.teleop-test-btn:disabled {
  opacity: 0.6;
  cursor: default;
}
.teleop-test-btn.running {
  background: var(--xr-danger);
}
.teleop-test-btn.running:hover:not(:disabled) {
  filter: brightness(0.93);
}
.teleop-test-live {
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-info);
  font-variant-numeric: tabular-nums;
}
.teleop-test-live.stale {
  color: var(--xr-danger);
}
.teleop-test-note {
  margin-top: 6px;
  font-size: var(--xr-fs-caption);
  line-height: 1.6;
  color: var(--xr-text-soft);
}
.teleop-test-note.err {
  color: var(--xr-danger);
}
.stale-text {
  color: var(--xr-danger);
  font-weight: 600;
}
.teleop-test-result {
  margin-top: 8px;
  padding: 6px 8px;
  background: var(--xr-surface);
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
}
.teleop-test-result-head {
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.teleop-test-channels {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 6px;
  margin-top: 5px;
}
.teleop-test-ch {
  font-size: var(--xr-fs-micro);
  padding: 2px 7px;
  border-radius: var(--xr-radius-pill);
  background: var(--xr-surface-soft);
  color: var(--xr-info);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.teleop-test-file {
  margin-top: 5px;
  font-family: ui-monospace, monospace;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  word-break: break-all;
}
.mode-switch button {
  flex: 1;
  background: var(--xr-surface-2);
  color: var(--xr-text-soft);
  border: none;
  padding: 6px 4px;
  font-size: var(--xr-fs-caption);
  cursor: pointer;
  border-radius: 4px;
  min-height: 32px;
  white-space: nowrap;
}
.mode-switch button:last-child {
  border-right: none;
}
.initial-frame-setting {
  container: reference-frame / inline-size;
  margin: 8px 0;
}
.initial-frame-label {
  font-size: var(--xr-fs-caption);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.mode-switch.initial-frame-switch {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  margin: 4px 0 0;
}
.mode-switch.initial-frame-switch button {
  min-width: 0;
  min-height: 32px;
  padding: 6px 8px;
  font-weight: 600;
  white-space: normal;
  overflow-wrap: anywhere;
  transition: background .12s ease, color .12s ease;
}
.initial-frame-hint {
  margin: 4px 0 0;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
  line-height: 1.35;
}
@container reference-frame (max-width: 250px) {
  .mode-switch.initial-frame-switch { grid-template-columns: minmax(0, 1fr); }
  .mode-switch.initial-frame-switch button { border-right: 0; }
  .mode-switch.initial-frame-switch button + button { border-top: 1px solid var(--xr-line-strong); }
}
.mode-switch.initial-frame-switch button:hover {
  background: var(--xr-surface-soft);
}
.mode-switch.initial-frame-switch button.on,
.mode-switch.initial-frame-switch button.on:hover {
  background: var(--xr-action-fill);
  color: #fff;
}
.mode-switch button.on {
  background: var(--xr-surface-soft);
  color: var(--xr-action);
}
/* Agent 门禁:样式禁但可点(原生 disabled 吞事件)——点击弹理由小字。 */
.mode-switch button.off {
  opacity: 0.45;
}
.mode-switch button.off:hover {
  opacity: 0.7;
}
/* Agent 门禁理由:字段提示样式承载,只把颜色翻黄色警示(尺寸/间距随 .field-hint)。
 * 双类选择器抬特异性——单类写在 .field-hint 之前会被它的灰色盖掉。 */
.field-hint.agent-gate-hint {
  color: var(--xr-warn);
}
.scheme-intro,
.scheme-placeholder {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin: 8px 1px 10px;
  padding: 8px 10px;
  border-left: 3px solid var(--xr-action);
  background: var(--xr-surface);
  color: var(--xr-text-soft);
  font-size: var(--xr-fs-caption);
  line-height: 1.45;
}
.scheme-intro strong,
.scheme-placeholder strong {
  color: var(--xr-text-strong);
}
.scheme-placeholder {
  border-left-color: var(--xr-violet-line);
  background: var(--xr-surface);
}
.scheme-placeholder small {
  color: var(--xr-violet);
}
/* Run-mode band: sits above the task-mode switch, visually stronger. */
.mode-switch.run-mode {
  border-color: var(--xr-info-line);
}
.mode-switch.run-mode button.on {
  background: var(--xr-action-fill);
  color: #fff;
}
.mode-caption {
  font-size: var(--xr-fs-caption);
  color: var(--xr-text-placeholder);
  margin: 0 1px 6px;
  line-height: 1.45;
}
.watcher-off {
  margin-top: 10px;
  padding: 6px 10px;
  border: 1px dashed var(--xr-danger-line);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
  color: var(--xr-danger);
  font-size: var(--xr-fs-caption);
  line-height: 1.5;
}
.hint {
  color: var(--xr-text-placeholder);
  font-size: var(--xr-fs-caption);
}
.watcher-panel :deep(.field-hint) {
  display: none;
}
.watcher-summary {
  margin: 5px 0 7px;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
  line-height: 1.35;
}
.watcher-common-divider {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 12px 0 4px;
  color: var(--xr-text-soft);
  font-size: var(--xr-fs-micro);
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}
.watcher-common-divider::before,
.watcher-common-divider::after {
  content: '';
  height: 1px;
  flex: 1;
  background: var(--xr-line-control);
}
.watcher-core-options.watcher-common-options {
  border-color: var(--xr-line-control);
  background: var(--xr-surface-soft);
  grid-template-columns: 1fr;
  gap: 0;
}
/* 「归位判完成」块（规则栏）：单列竖排版式——每项控件一行，标签在上输入在下，
 *  数字输入统一窄宽，与共用设置的多列网格区分（用户实拍反馈 4 列格子棋盘化
 *  错位，2026-09 v3 定单行版式）。 */
.home-judge-options {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 4px 0 8px;
  padding: 10px 12px;
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-soft);
}
.home-judge-options .row {
  margin-top: 0 !important;
}
.home-judge-options .cell label {
  margin-bottom: 2px;
}
.home-judge-options input[type='number'] {
  max-width: 150px;
}
/* 「归位判完成」开关同行右侧：标定/清除按钮 + 球心状态（2026-09 v3 用户定调，
 *  替代原独立「home 球心（位姿标定）」格）。 */
.home-judge-switch-row {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.home-judge-ref-inline {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
  flex-wrap: wrap;
}
/* 「Monitor 方案」栏（2026-09）：与归位判完成块同款的单栏
 *  卡片（.home-judge-options）；switch 行左侧栏标、右侧档位。 */
.monitor-switch-row {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.monitor-label {
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  font-weight: 600;
}
.monitor-switch-row .mode-switch {
  margin: 0;
}
/* Monitor 栏：统一的两列网格；节奏/窗口同宽，模型三件套收进同一张子卡。
 *  行距由本栏 gap 统一控制，避免标签 margin 与 field-hint 高矮不一造成错位。 */
.monitor-options { gap: 6px; }
.monitor-options > .check-row { margin: 0; }
.monitor-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 135px), 1fr));
  gap: 8px;
}
.monitor-field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 0;
}
.monitor-field > span {
  font-size: var(--xr-fs-micro);
  line-height: 1.3;
  color: var(--xr-text-2);
}
.monitor-field input[type='number'] {
  width: 100%;
  max-width: none;
}
.monitor-check-cell {
  margin: 0;
  align-self: end;
  min-height: 34px;
}
/* URL / 模型名 / API Key 同属一个「监视模型」子卡：标签左对齐、输入等宽。 */
.model-source-description {
  color: var(--xr-text-3);
  font-size: var(--xr-fs-micro);
}
.monitor-model-group {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 7px 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.monitor-group-title {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  font-size: var(--xr-fs-micro);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.monitor-field-row {
  display: grid;
  grid-template-columns: minmax(64px, auto) minmax(0, 1fr);
  align-items: center;
  gap: 6px;
  margin: 0;
}
.monitor-field-name {
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-2);
}
.monitor-field-row input,
.monitor-field-row select {
  width: 100%;
  padding: 5px 8px;
  font-size: var(--xr-fs-body);
}
.monitor-warning { margin: 0; }
.monitor-rules-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.monitor-rules-block > label { margin: 0; }
.monitor-rules-block textarea {
  box-sizing: border-box;
  width: 100%;
  min-height: 66px;
  resize: vertical;
  border: 1px solid var(--xr-line);
  border-radius: 4px;
  padding: 6px 8px;
  background: var(--xr-control-bg);
  color: var(--xr-text-strong);
  font: inherit;
  font-size: var(--xr-fs-caption);
  line-height: 1.5;
}
/* 归位球半径滑块行（2026-09 v3 用户定调）：滑块拖动 + 数字直输。 */
.home-radius-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 2px 0;
}
.home-radius-slider {
  flex: 1 1 auto;
  min-width: 120px;
  max-width: 260px;
  accent-color: var(--xr-action);
}
.home-radius-input {
  width: 72px;
}
.watcher-core-options {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 4px 10px;
  margin: 4px 0 8px;
  padding: 6px 8px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.watcher-option {
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  min-height: 48px;
}
.watcher-option .check-row {
  margin: 0;
  min-height: 32px;
  padding-bottom: 1px;
}
.link-judge-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 125px), 1fr));
  gap: 8px;
  align-items: end;
  margin: 5px 0 7px;
}
.link-judge-row .check-row {
  margin-bottom: 0;
}
.watcher-warning {
  margin: 4px 0;
  padding: 5px 7px;
  border: 1px solid var(--xr-warn-line);
  border-radius: var(--xr-radius-xs);
  background: var(--xr-warn-surface);
  color: var(--xr-warn);
  font-size: var(--xr-fs-caption);
  line-height: 1.35;
}
.watcher-panel :deep(.row) {
  align-items: flex-end;
  gap: 8px;
}
.watcher-panel :deep(.check-row) {
  min-height: 26px;
  margin: 3px 0;
}
.watcher-panel :deep(.lane-divider) {
  margin-top: 8px;
  margin-bottom: 2px;
}
@media (max-width: 520px) {
  .watcher-core-options {
    grid-template-columns: 1fr;
  }
  .link-judge-row .rec-cell {
    grid-column: 1 / -1;
  }
}
.field-hint {
  overflow-wrap: anywhere;
  color: var(--xr-muted);
  font-size: 11px;
  line-height: 1.6;
  margin: 5px 0 8px;
}
label {
  display: block;
  font-size: 12px;
  color: var(--xr-text-soft);
  margin: 8px 0 4px;
}
input,
textarea,
select {
  width: 100%;
  background: var(--xr-surface-2);
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  color: var(--xr-text-strong);
  padding: 7px 9px;
  font-size: var(--xr-fs-title);
  font-family: inherit;
  box-sizing: border-box;
}
input:focus,
textarea:focus,
select:focus {
  outline: none;
  border-color: var(--xr-action);
}
input:disabled {
  color: var(--xr-text-3);
  background: var(--xr-surface-3);
}
textarea {
  resize: vertical;
}
.row {
  display: flex;
  align-items: flex-end;
  gap: 8px;
}
/* ── 遥操设置栏 ──────────────────────────────────────────────────────────── */
.teleop-controls {
  margin-top: 6px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  padding: 8px 10px 0;
  background: var(--xr-surface-2);
}
.setting-fields, .teleop-input-fields {
  display: grid;
  gap: 8px;
  align-items: end;
}
.setting-fields { grid-template-columns: repeat(auto-fit, minmax(min(100%, 118px), 1fr)); }
.teleop-input-fields {
  grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr);
  padding-bottom: 8px;
}
.setting-fields label, .teleop-input-fields label {
  display: grid;
  gap: 4px;
  margin: 0;
  min-width: 0;
}
.teleop-select {
  min-width: 0;
  min-height: 32px;
  padding: 4px 6px;
  border-color: var(--xr-line-control);
  background: var(--xr-surface);
  font-size: var(--xr-fs-body);
}
.teleop-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 4px 10px;
  padding: 8px 0;
  border-top: 1px solid var(--xr-line-soft);
}
.teleop-title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 6px;
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-text-strong);
}
.teleop-mode-badge {
  padding: 0 6px;
  border-radius: 999px;
  border: 1px solid var(--xr-teal-line);
  background: var(--xr-surface-soft);
  color: var(--xr-accent-teal);
  font-size: var(--xr-fs-micro);
  font-weight: 600;
}
.teleop-row-note { grid-column: 1 / -1; overflow-wrap: anywhere; }
.teleop-error { color: var(--xr-danger); }
.teleop-status { margin-bottom: 8px; }
.setting-details { margin: 6px 0; font-size: var(--xr-fs-caption); color: var(--xr-text-2); }
.setting-details > summary { cursor: pointer; padding: 4px 0; }
.setting-details p { overflow-wrap: anywhere; }
.teleop-details { margin: 0; padding: 2px 0 4px; border-top: 1px solid var(--xr-line-soft); }
@container run-form (max-width: 320px) {
  .teleop-input-fields { grid-template-columns: minmax(0, 1fr); }
}
.teleop-switch {
  flex: 0 0 auto;
  width: 38px;
  height: 22px;
  border-radius: var(--xr-radius-pill);
  border: none;
  background: var(--xr-line-control);
  position: relative;
  cursor: pointer;
  transition: background 0.15s ease;
  padding: 0;
}
.teleop-switch.on {
  background: var(--xr-action);
}
.teleop-switch:disabled {
  cursor: default;
  opacity: 0.6;
}
.teleop-switch .knob {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2);
  transition: left 0.15s ease;
}
.teleop-switch.on .knob {
  left: 18px;
}
.cell {
  flex: 1;
  min-width: 0;
}
.rec-cell .check-row.compact {
  align-items: center;
}
.takeover-replay-row { margin: 2px 0 6px 46px; }
.replay-speed-inline {
  display: grid;
  grid-template-columns: auto minmax(0, 160px) auto;
  align-items: center;
  gap: 5px;
  margin: 0;
  color: var(--xr-text-2);
}
.replay-speed-inline .replay-speed-slider {
  min-width: 0;
  margin: 0;
  accent-color: var(--xr-action);
  cursor: pointer;
}
.replay-speed-inline .replay-speed-value {
  text-align: right;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  color: var(--xr-action-strong);
}
@container run-form (max-width: 320px) {
  .replay-speed-inline { grid-template-columns: minmax(0, 1fr) auto; }
  .replay-speed-inline .replay-speed-slider { grid-column: 1 / -1; grid-row: 2; }
}
.preset-err {
  font-size: var(--xr-fs-caption);
  color: var(--xr-warn);
  margin-top: 4px;
}
/* §4.2 Plan 队列（子步增删改/调序编辑器） */
.plan-queue {
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-2);
  padding: 6px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.grounding-ready {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin: 8px 0 2px;
  padding: 7px 9px;
  border: 1px solid var(--xr-teal-line);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-soft);
  color: var(--xr-accent-teal);
  font-size: var(--xr-fs-caption);
}
.grounding-ready span { display: flex; justify-content: space-between; gap: 8px; }
.grounding-ready code { font-family: ui-monospace, monospace; font-size: var(--xr-fs-micro); }
.grounding-ready small { color: var(--xr-text-soft); }
.plan-empty {
  font-size: var(--xr-fs-body);
  color: var(--xr-text-3);
  text-align: center;
  padding: 10px 6px;
  border: 1px dashed var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
}
.plan-row {
  display: flex;
  align-items: center;
  gap: 4px;
  background: var(--xr-surface);
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  padding: 4px 6px;
  transition: border-color 0.15s ease, background 0.15s ease, opacity 0.15s ease;
}
.plan-row.tooLong { border-color: var(--xr-warn-line); background: var(--xr-warn-surface); }
.plan-row.dragging { opacity: 0.45; }
.plan-row.drop-target { border-color: var(--xr-action); background: var(--xr-surface-soft); }
.plan-drop-end {
  min-height: 24px;
  display: grid;
  place-items: center;
  border: 1px dashed var(--xr-info-line);
  border-radius: var(--xr-radius-sm);
  color: var(--xr-action);
  background: var(--xr-surface);
  font-size: var(--xr-fs-caption);
}
.plan-drop-end:hover { background: var(--xr-surface-soft); }
.plan-drag-handle {
  flex: none;
  width: 18px;
  color: var(--xr-text-3);
  font-size: var(--xr-fs-display);
  line-height: 20px;
  text-align: center;
  cursor: grab;
  user-select: none;
}
.plan-drag-handle:active { cursor: grabbing; }
.plan-idx {
  flex: none;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--xr-surface-soft);
  color: var(--xr-violet);
  font-size: var(--xr-fs-body);
  font-weight: 600;
  display: grid;
  place-items: center;
}
.plan-text {
  flex: 1;
  min-width: 0;
  font-size: var(--xr-fs-title);
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.plan-edit-input {
  flex: 1;
  min-width: 0;
  font-size: var(--xr-fs-title);
  border: 1px solid var(--xr-violet-line);
  border-radius: 4px;
  padding: 3px 6px;
}
.plan-op {
  flex: none;
  border: 1px solid var(--xr-line-soft);
  background: var(--xr-surface);
  border-radius: 4px;
  width: 24px;
  height: 24px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
  color: var(--xr-text-2);
  display: grid;
  place-items: center;
  padding: 0;
}
.plan-op:hover:not(:disabled) { background: var(--xr-surface-soft); color: var(--xr-text-strong); }
.plan-op:disabled { opacity: 0.35; cursor: default; }
.plan-op.del:hover:not(:disabled) { background: var(--xr-danger-surface); color: var(--xr-danger); border-color: var(--xr-danger-line); }
.plan-add { display: flex; gap: 6px; }
.plan-add input {
  flex: 1;
  min-width: 0;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  padding: 6px 8px;
  font-size: var(--xr-fs-title);
}
.plan-add-btn {
  flex: none;
  border: 1px solid;
  border-radius: var(--xr-radius-sm);
  font-size: var(--xr-fs-title);
  padding: 0 12px;
  cursor: pointer;
}
.check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 28px;
  margin: 4px 0 2px;
  padding: 2px 0;
  font-size: var(--xr-fs-body);
  color: var(--xr-text-strong);
  cursor: pointer;
}
.check-row input:not([type="checkbox"]) {
  width: auto;
  margin: 0;
}
.check-row.lane {
  margin: 4px 0;
}
.check-row.sub-check {
  margin-left: 22px;
}
.lane-row {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
}
.save-settings {
  border-radius: var(--xr-radius-xs);
  padding: 6px 12px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
  margin-top: 8px;
  flex: 1;
  border: 1px solid;
}
.transfer-note {
  margin-top: 8px;
  font-size: var(--xr-fs-caption);
  color: var(--xr-accent-teal);
}
.transfer-note.bad {
  color: var(--xr-danger);
}
.card-row {
  display: flex;
  gap: 10px;
}
/* 与下方任务卡按钮同宽，保存状态变化时保持尺寸。 */
.defaults-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.defaults-save {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  height: 32px;
  padding: 0 16px;
  border-radius: var(--xr-radius-sm);
  border: 1px solid var(--xr-line);
  background: var(--xr-disabled-bg);
  color: var(--xr-disabled-text);
  font-size: var(--xr-fs-body);
  font-weight: 600;
  cursor: default;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.defaults-save:enabled { cursor: pointer; }
.defaults-save.failed {
  border-color: var(--xr-danger-line);
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
}
.defaults-save.failed:hover:enabled { background: var(--xr-danger-hover); }
.defaults-check {
  font-size: var(--xr-fs-caption);
  line-height: 1;
}
.defaults-spinner {
  width: 12px;
  height: 12px;
  border: 2px solid color-mix(in srgb, currentColor 40%, transparent);
  border-top-color: currentColor;
  border-radius: 50%;
  animation: defaults-spin 0.7s linear infinite;
}
@keyframes defaults-spin {
  to { transform: rotate(360deg); }
}
@media (prefers-reduced-motion: reduce) {
  .defaults-spinner { animation-duration: 2.4s; }
}
.defaults-hint {
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  line-height: 1.45;
}
.defaults-error {
  font-size: var(--xr-fs-micro);
  color: var(--xr-danger);
  overflow-wrap: anywhere;
}
/* 卡片编辑态横幅（不弹编辑框：表单即编辑器，这里给保存/退出口）。 */
.card-editing {
  margin-top: 8px;
  padding: 8px 10px;
  border: 1px solid var(--xr-info-line);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface-soft);
}
.card-editing-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.card-editing-tag {
  flex: none;
  padding: 2px 7px;
  border-radius: var(--xr-radius-pill);
  background: var(--xr-action-fill);
  color: #fff;
  font-size: var(--xr-fs-micro);
  font-weight: 700;
}
.card-editing-id {
  flex: none;
  margin-left: auto;
  color: var(--xr-info);
  font-size: var(--xr-fs-micro);
}
/* 编辑框内文案字段（标题/用途/摘要/注意事项）：与表单控件同风格，密度稍高。 */
.card-editing-fields {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 8px;
}
.card-edit-field {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.card-edit-field > span {
  color: var(--xr-info);
  font-size: var(--xr-fs-micro);
  font-weight: 700;
}
.card-edit-field > span em {
  color: var(--xr-text-3);
  font-style: normal;
  font-weight: 400;
}
.card-edit-field input,
.card-edit-field select,
.card-edit-field textarea {
  width: 100%;
  box-sizing: border-box;
  border: 1px solid var(--xr-info-line);
  border-radius: var(--xr-radius-sm);
  padding: 5px 8px;
  background: var(--xr-control-bg);
  color: var(--xr-info);
  font-size: var(--xr-fs-body);
}
.card-edit-field textarea {
  resize: vertical;
  font-family: inherit;
  line-height: 1.5;
}
.card-editing-actions {
  display: flex;
  gap: 8px;
  margin-top: 6px;
}
.card-save {
  flex: 1;
  border: 0;
  border-radius: var(--xr-radius-sm);
  padding: 7px 0;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  cursor: pointer;
}
.card-edit-exit {
  border: 1px solid var(--xr-info-line);
  border-radius: var(--xr-radius-sm);
  padding: 7px 12px;
  background: var(--xr-surface);
  color: var(--xr-action);
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.card-edit-exit:disabled {
  opacity: 0.55;
  cursor: default;
}
.card-editing-hint {
  margin: 6px 0 0;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-micro);
  line-height: 1.5;
}
/* Separate quiet colors distinguish the two persistent card actions. */
.card-gen,
.card-load {
  flex: 1 1 0;
  min-width: 0;
  height: 34px;
  padding: 0 14px;
  border-radius: var(--xr-radius-sm);
  font-size: var(--xr-fs-body);
  font-weight: 700;
  line-height: 1;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease, box-shadow 0.15s ease;
}
.card-row .card-gen { background-color: var(--xr-violet-surface) !important; color: var(--xr-violet) !important; border: 0; }
.card-row .card-gen:hover:enabled { background-color: var(--xr-violet-surface) !important; }
.card-row .card-load { background-color: var(--xr-surface-soft) !important; color: var(--xr-info) !important; border: 0; }
.card-row .card-load:hover:enabled { background-color: var(--xr-info-surface) !important; color: var(--xr-info) !important; }
.card-load:disabled {
  opacity: 0.55;
  cursor: default;
  box-shadow: none;
}

/* ── 自定义 Action 模型 接入编辑器 ─────────────────────────────────────────────── */
.link-btn {
  background: none;
  border: none;
  color: var(--xr-action);
  font-size: var(--xr-fs-caption);
  cursor: pointer;
  padding: 0 4px;
}
.link-btn:hover { text-decoration: underline; }
.vla-edit-btn {
  flex: none;
  border: 1px solid var(--xr-action);
  background: var(--xr-control-bg);
  color: var(--xr-action);
  border-radius: var(--xr-radius-xs);
  padding: 5px 10px;
  font-size: var(--xr-fs-body);
  white-space: nowrap;
  cursor: pointer;
}
.vla-edit-btn:hover { background: var(--xr-surface-soft); }
.vla-config-hint {
  font-size: var(--xr-fs-micro);
  line-height: 1.3;
  color: var(--xr-text-placeholder);
}
.action-model-trigger {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding: 14px;
  border: 1px solid var(--xr-line-control);
  border-radius: var(--xr-radius-lg);
  background: var(--xr-surface-soft);
  text-align: left;
  cursor: pointer;
  color: var(--xr-text-strong);
}
.action-model-trigger:hover { background: var(--xr-hover-bg); border-color: var(--xr-control-hover-line); }
.action-model-trigger-icon { font-size: 25px; color: var(--xr-action-strong); }
.action-model-trigger strong { display: block; font-size: 14px; overflow-wrap: anywhere; }
.action-model-trigger small { display: block; color: var(--xr-text-3); font-size: 11px; margin-top: 5px; overflow-wrap: anywhere; }
.action-model-trigger-arrow { flex: none; margin-left: auto; color: var(--xr-action-strong); font-size: 12px; }
.public-action-contract {
  padding: 14px;
  margin: 12px 0;
  border-radius: var(--xr-radius-md);
  background: var(--xr-surface-soft);
  color: var(--xr-text-soft);
}
.public-action-contract p { font-size: 12px; line-height: 1.7; margin: 8px 0; }
.vla-editor {
  margin: 8px 0 4px;
  padding: 10px;
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-sm);
  background: var(--xr-surface);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.vla-editor label { margin-top: 6px; }
.action-model-advanced {
  margin: 6px 0;
  border: 1px solid var(--xr-line-soft);
  border-radius: 10px;
  background: var(--xr-surface);
  overflow: hidden;
}
.action-model-advanced > summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  list-style: none;
  cursor: pointer;
  user-select: none;
  transition: background .15s;
}
.action-model-advanced > summary::-webkit-details-marker { display: none; }
.action-model-advanced > summary::marker { content: ''; }
.action-model-advanced > summary:hover { background: var(--xr-hover-bg); }
.action-model-advanced[open] > summary:not(:hover) { background: var(--xr-surface-soft); }
.action-model-advanced > summary:focus-visible { outline-offset: -3px; }
.action-model-advanced > summary strong { display: block; color: var(--xr-text-strong); font-size: 12px; font-weight: 600; line-height: 1.5; }
.action-model-advanced > summary small { display: block; margin-top: 3px; color: var(--xr-text-3); font-size: 11px; line-height: 1.5; }
.action-model-advanced > summary svg { width: 20px; height: 20px; flex-shrink: 0; fill: none; stroke: var(--xr-muted); stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; transition: transform .15s; }
.action-model-advanced[open] > summary svg { transform: rotate(180deg); }
.action-advanced-body { padding: 12px 14px 14px; border-top: 1px solid var(--xr-line-soft); }
.vla-editor-title {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: var(--xr-fs-body);
  font-weight: 600;
  color: var(--xr-text-strong);
  margin-bottom: 2px;
  gap: 6px;
  flex-wrap: wrap;
  overflow-wrap: anywhere;
}
@media (max-width: 560px) {
  .vla-connection-fields { flex-direction: column; align-items: stretch; gap: 0; }
}
.vla-view-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 2px 0;
}
.vla-view-row .check-row { flex: none; margin: 0; min-width: 96px; }
.vla-view-key {
  flex: 1;
  min-width: 0;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-xs);
  padding: 3px 6px;
  font-size: var(--xr-fs-body);
  font-family: ui-monospace, monospace;
}
.vla-view-key:disabled { background: var(--xr-surface-3); color: var(--xr-text-3); }
.vla-view-src {
  flex: none;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-3);
  font-family: ui-monospace, monospace;
}
.vla-msg {
  margin-top: 6px;
  padding: 6px 8px;
  border-radius: var(--xr-radius-sm);
  font-size: var(--xr-fs-body);
}
.vla-msg.ok {
  border: 1px solid var(--xr-ok-line);
  background: var(--xr-ok-surface);
  color: var(--xr-ok-strong);
}
.vla-msg.err {
  border: 1px solid var(--xr-danger-line);
  background: var(--xr-danger-surface);
  color: var(--xr-danger);
}
.vla-msg.warn {
  color: var(--xr-warn);
  border: 1px solid var(--xr-warn-line);
  background: var(--xr-warn-surface);
}
.vla-editor-actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  margin-top: 12px;
}
.vla-editor-actions button { margin-top: 0; min-height: 34px; text-align: center; }
.vla-save-as {
  flex: 1;
  border: 1px solid;
  border-radius: var(--xr-radius-xs);
  padding: 6px 12px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
/* 「保存配置」二次确认弹层（覆盖当前 / 另存为新 / 取消）：全屏遮罩居中卡片。 */
.vla-choice-overlay {
  position: fixed;
  inset: 0;
  z-index: 90;
  background: var(--xr-dialog-backdrop);
  display: flex;
  align-items: center;
  justify-content: center;
}
.vla-choice-dialog {
  width: 380px;
  max-width: calc(100vw - 48px);
  background: var(--xr-surface);
  border: 1px solid var(--xr-line);
  border-radius: var(--xr-radius-sm);
  padding: 14px 16px;
  box-shadow: var(--xr-shadow-float);
}
.vla-choice-title {
  font-weight: 600;
  font-size: var(--xr-fs-title);
  color: var(--xr-text-strong);
  margin-bottom: 6px;
}
.vla-choice-text {
  font-size: var(--xr-fs-body);
  line-height: 1.6;
  color: var(--xr-text-strong);
}
.vla-choice-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 12px 0 8px;
}
.vla-choice-actions .save-settings { margin-top: 0; flex: 1; }
.vla-choice-actions .vla-save-as { flex: 1; }
.vla-choice-cancel {
  border: 1px solid;
  border-radius: var(--xr-radius-xs);
  padding: 6px 12px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.probe-btn {
  flex: 1;
  border: 1px solid;
  border-radius: var(--xr-radius-xs);
  padding: 6px 12px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.vla-delete {
  border: 1px solid var(--xr-danger-line);
  background: var(--xr-surface);
  color: var(--xr-danger);
  border-radius: var(--xr-radius-xs);
  padding: 6px 12px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
}
.vla-delete:hover:enabled { background: var(--xr-danger-hover); }
.vla-delete:disabled {
  border-color: var(--xr-line);
  background: var(--xr-disabled-bg);
  color: var(--xr-disabled-text);
}
/* 多个勾选放同一行（如并行输入的浮窗/自动发送两子开关）。 */
.check-row-inline {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px 18px;
}
.home-settings {
  display: grid;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
}
.home-settings-heading { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 12px; }
.home-settings-heading .check-row { margin: 0; }
.home-mode { color: var(--xr-text-soft); font-size: var(--xr-fs-caption); }
.home-trigger-options { display: grid; gap: 6px; }
.home-trigger-row {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}
.home-trigger-row .check-row { margin: 0; }
.asr-toggles .check-row.disabled {
  color: var(--xr-text-3);
}
/* ASR「高级：语音自动收尾」折叠块。 */
.asr-advanced {
  margin-top: 6px;
  border: 1px solid var(--xr-line-soft);
  border-radius: var(--xr-radius-sm);
  padding: 4px 8px;
}
.asr-advanced summary {
  cursor: pointer;
  font-size: var(--xr-fs-micro);
  color: var(--xr-text-2);
  user-select: none;
}
.asr-advanced-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 145px), 1fr));
  align-items: center;
  gap: 10px;
  margin-top: 6px;
}
.asr-advanced-row label {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: var(--xr-fs-micro);
  white-space: nowrap;
}
.asr-advanced-row input[type='range'] {
  width: 110px;
  padding: 0;
}
.asr-advanced-value {
  min-width: 62px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
/* 系统设置功能分组标题（自带顶部分隔线，把各功能区划开）。 */
.settings-group-title {
  border-top: 1px solid var(--xr-line-soft);
  margin-top: 10px;
  padding-top: 8px;
  font-size: var(--xr-fs-micro);
  font-weight: 600;
  color: var(--xr-text-2);
}
/* 「理由必填」四项横向一排：自动换行、行距收紧。 */
.reason-matrix {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 18px;
  margin: 6px 0 2px;
}
.reason-matrix .check-row.compact {
  margin: 4px 0 0;
}
.reason-matrix .check-row.disabled {
  color: var(--xr-text-3);
}
.home-ref-btn {
  border: 1px solid var(--xr-action);
  background: var(--xr-control-bg);
  color: var(--xr-action);
  border-radius: var(--xr-radius-xs);
  padding: 6px 12px;
  font-size: var(--xr-fs-body);
  cursor: pointer;
  white-space: nowrap;
}
.home-ref-btn:disabled { opacity: 0.55; cursor: default; }

#asr-url-input:not(:focus) { text-overflow: ellipsis; }

/* Use the available rail width, including when it is resized on a wide monitor. */
.card { container: run-form / inline-size; }
.card label, .card .field-hint, .watcher-help { overflow-wrap: anywhere; }
.card .mode-switch button {
  min-width: 0;
  white-space: normal;
  overflow-wrap: anywhere;
  line-height: 1.25;
}
.watcher-common-options .watcher-option {
  justify-content: flex-start;
  min-height: auto;
  padding: 6px 0;
}
.watcher-common-options .watcher-option + .watcher-option { border-top: 1px solid var(--xr-line-soft); }
.watcher-common-options .check-row { min-height: 26px; margin: 0; font-weight: 600; }
.watcher-help { margin: 2px 0 1px 46px; color: var(--xr-text-2); font-size: var(--xr-fs-caption); line-height: 1.4; }
.monitor-group-title, .asr-toggles { flex-wrap: wrap; }
.asr-advanced-row label { white-space: normal; flex-wrap: wrap; }
.home-radius-slider { min-width: 0; }
.vla-view-row { flex-wrap: wrap; }
.vla-view-key { flex-basis: 90px; }
.vla-editor-actions { grid-template-columns: repeat(auto-fit, minmax(min(100%, 120px), 1fr)); }
@container run-form (min-width: 440px) {
  .watcher-core-options.watcher-common-options { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 16px; }
  .watcher-common-options .watcher-option:nth-child(2) { border-top: 0; }
}
@container run-form (max-width: 300px) {
  .monitor-field-row { grid-template-columns: minmax(0, 1fr); gap: 3px; }
  .link-judge-row, .monitor-grid { grid-template-columns: minmax(0, 1fr); }
}

</style>
