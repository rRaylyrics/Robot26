/**
 * 回放时间线（GET /recordings/<task_id>/timeline，v2）的类型与纯函数。
 *
 * 这里只放「无副作用、可单测」的部分：时间 ↔ 百分比映射、刻度尺步长选择、
 * 视频对齐的 seek 秒数计算、人工接管段的回滚分叉树构建与回退重叠带宽度、
 * 时间/时长格式化。
 * 类型与 api.ts 的 recordingTimeline() 共用（api.ts 从这里 import，避免重复定义）。
 */

// ── 时间线 wire 类型（与 server _recording_timeline 的输出一一对应） ──────────

/** 子步判定终态：complete 成功 / error 失败 / incomplete 未完成 / null 未判定。 */
export type ReplayVerdict = 'complete' | 'error' | 'incomplete' | null;

/** 一条 §4.2 指令子步（时间轴轨道 1 的块）。 */
export interface ReplayInstruction {
  goal_id?: string;
  index: number;
  text: string;
  start_ms: number;
  end_ms: number;
  verdict: ReplayVerdict;
  corrections: number;
}

/** Durable instruction identity carried by an RTC transition/audit event.
 *  Missing fields stay null: replay never fills them from a later run.json. */
export interface ReplayInstructionIdentity {
  instruction?: string | null;
  mode?: string | null;
  goal_id?: string | null;
  step_id?: number | null;
  correction_episode?: number | null;
  revision?: number | null;
}

/** One durable event inside an instruction-change episode.  ``superseded`` is a
 *  physical race (an older candidate committed while a newer request waited);
 *  it is not a second successful instruction. */
export interface ReplayInstructionChangeEvent {
  type: string;
  at_ms: number | null;
  time_source: string | null;
  source: string | null;
  reason: string | null;
  old: ReplayInstructionIdentity | null;
  new: ReplayInstructionIdentity | null;
  committed: ReplayInstructionIdentity | null;
  desired: ReplayInstructionIdentity | null;
  request_id: string | null;
  session_id: string | null;
  error: string | null;
}

/** A requested instruction change and its physical outcome.
 *
 *  ``requested_ms`` is when the Plan/RTC request was observed; ``applied_ms`` is
 *  the device ACK receipt when the record has one; ``effective_ms`` is the first
 *  *measured* command window for the new identity.  They are deliberately three
 *  different facts.  Old packages may only have an estimated/unknown value. */
export interface ReplayInstructionChange {
  id: string;
  index: number;
  category: 'manual_edit' | 'plan_step' | 'mistake_correction' | 'correction_return' | 'unknown';
  subtype: 'enter' | 'update' | 'return' | null;
  category_basis: string;
  status: 'pending' | 'applied' | 'cancelled' | 'degraded' | 'unknown';
  old: ReplayInstructionIdentity | null;
  new: ReplayInstructionIdentity | null;
  old_text: string | null;
  new_text: string | null;
  revision: number | null;
  correction_episode: number | null;
  parent_goal_id: string | null;
  session_id: string | null;
  request_id: string | null;
  source_request_id: string | null;
  reason: string | null;
  source: string | null;
  requested_ms: number | null;
  requested_time_source: string | null;
  requested_estimated: boolean;
  applied_ms: number | null;
  applied_time_source: string | null;
  effective_ms: number | null;
  effective_end_ms: number | null;
  effective_time_source: string | null;
  effective_estimated: boolean;
  timing: 'measured' | 'unknown';
  cycle: number | null;
  window_cycle: number | null;
  physical_order: number;
  events: ReplayInstructionChangeEvent[];
  /** Present when an older candidate physically committed while a newer
   *  request was pending.  ``physical_ms`` comes from a measured command
   *  window, never from guesswork. */
  race?: {
    committed: ReplayInstructionIdentity | null;
    desired: ReplayInstructionIdentity | null;
    at_ms: number | null;
    time_source: string | null;
    physical_ms: number | null;
    physical_end_ms: number | null;
    physical_time_source: string | null;
  } | null;
}

/** A contiguous run of measured command windows under one instruction identity.
 *  The final run extends to the run end (the last applied instruction governs
 *  until the run stops). */
export interface ReplayInstructionEffective {
  index: number;
  text: string | null;
  goal_id: string | null;
  step_id: number | null;
  mode: string | null;
  correction_episode: number | null;
  revision: number | null;
  start_ms: number;
  end_ms: number;
  timing: 'measured';
  time_source: 'rtc_chunk_window';
  first_cycle: number | null;
  last_cycle: number | null;
  session_id: string | null;
  request_ids: string[];
  load_request_ids: string[];
  change_id: string | null;
}

export const INSTRUCTION_CHANGE_CATEGORY_LABELS: Record<string, string> = {
  manual_edit: '热编辑（非纠偏）',
  plan_step: '计划换步',
  mistake_correction: '执行纠偏（mistake）',
  correction_return: '纠偏返回父任务',
  unknown: '未分类（证据不足）',
};

export function instructionChangeCategoryLabel(category: string | null | undefined): string {
  if (!category) return '未分类（证据不足）';
  return INSTRUCTION_CHANGE_CATEGORY_LABELS[category] ?? category;
}

export const INSTRUCTION_CHANGE_STATUS_LABELS: Record<string, string> = {
  pending: '待生效',
  applied: '已生效',
  cancelled: '已取消（未执行）',
  degraded: '降级/拒绝（未成功）',
  superseded: '被更新请求取代',
  unknown: '未知',
};

export function instructionChangeStatusLabel(status: string | null | undefined): string {
  if (!status) return '未知';
  return INSTRUCTION_CHANGE_STATUS_LABELS[status] ?? status;
}

/** Clock provenance labels.  Unknown/estimated evidence is shown honestly. */
export const INSTRUCTION_CHANGE_TIME_SOURCE_LABELS: Record<string, string> = {
  requested_at_unix_ms: 'RTC 请求墙钟',
  ack_received_at_unix_ms: 'RTC ACK 回执',
  plan_updates: 'plan_updates 审计',
  watcher_step_advance: 'Watcher 换步时刻',
  watcher_correction: 'Watcher 纠偏时刻',
  watcher_clock: 'Watcher 事件时刻',
  execution_goal: '首个执行目标（估算）',
  rtc_chunk_window: '实测首条命令窗口',
  handoff_ack: '交接 ACK 回执',
  ts: '日志写入时刻',
  at: '审计写入时刻',
  unknown: '未知',
};

export function instructionChangeTimeSourceLabel(source: string | null | undefined): string {
  if (!source) return '未知';
  return INSTRUCTION_CHANGE_TIME_SOURCE_LABELS[source] ?? source;
}

/** 人工接管前的轨迹回滚分叉点：操作员把游标拨回历史 N% 处再接管。 */
export interface ReplayFork {
  at_ms: number;
  cursor_index: number;
  cursor_total: number;
  cursor_fraction: number;
  scrub_samples: number;
  directions: string[];
}

/** 一段运动执行（时间轴轨道 2 的块）：model 模型驱动 / manual 人工遥操接管 /
 *  replay 接管回放调整（F8：scrub 期与交接悬停期，机械臂沿已执行轨迹回放，
 *  非人工数据，与人工黄段严格分家）/ handoff 人工处理（F13/F14：接管受理后
 *  原地悬停**等接管理由**的那段，非人工操控数据——由后端按会话的
 *  awaiting_reason 判定后下发，前端只认 handoff_kind）。
 *
 *  「人工处理」只在**真的等过理由**时存在（理由必填扣门中）。理由必填关且未开
 *  接管回放时，点接管就是直接接管：受理→交权之间只剩运动环收手 + 厂商遥操
 *  拉起的机械空档，后端**不出段**——整段按一次人工接管呈现（2026-09 现场
 *  指正：此前每个直接接管前都凭空多出一小段「人工处理」，连贯动作把它当非
 *  人工数据剪掉，段里压着的在飞 chunk 收手轨迹就此整段丢失）。 */
export interface ReplayAction {
  start_ms: number;
  end_ms: number;
  scheme: 'model' | 'manual' | 'replay' | 'handoff';
  label: string;
  detail: string | null;
  session_id: string | null;
  source: 'web' | 'physical_button' | null;
  /** 人工段终局四值（server 的 TAKEOVER_TERMINAL_EVENTS 同款词表）+ null（模型段）。 */
  result: 'takeover_resumed_model' | 'takeover_cancelled' | 'takeover_run_ended' | 'takeover_failed' | null;
  handoff_ms: number | null;
  active_at_ms: number | null;
  /** 接管实体键按下墙钟（header.stamp 真值，F5.2）——与段起点（server 受理
   *  时刻）之差即「按键→受理」入栈滞后；web 按钮接管/模型段 null。 */
  pressed_ms: number | null;
  cycles: number | null;
  /** RTC continuous 合并后的连续动作带（2026-11 现场反馈）：相邻 cycle 的
   *  估算窗口合并为一条，handoffs_ms 是带内每次 chunk 交接的绝对墙钟。 */
  rtc_continuous?: boolean | null;
  rtc_handoffs?: number | null;
  handoffs_ms?: number[] | null;
  /** RTC 连续带的逐拍时间来源（2026-11）：合并后单块的 timing 可能是
   *  'mixed'——实测/推算拍数不能再被压成一个 estimated 徽标。 */
  timing_counts?: { measured: number; estimated: number } | null;
  rtc_chunks?: {
    cycle: number | null;
    timing: 'measured' | 'estimated' | null;
    session_id: string | null;
    vla_uri?: string | null;
  }[] | null;
  /** Recorded inference service for a standalone model chunk. */
  vla_uri?: string | null;
  /** 该 RTC cycle/连续带所属的物理 stream session（stop→restart 会换新 id）。 */
  rtc_session_id?: string | null;
  /** 单拍 RTC cycle 号（合并带里由 rtc_chunks 逐拍列出）。 */
  rtc_cycle?: number | null;
  fork: ReplayFork | null;
  /** 交接段性质（加性 wire 键，2026-09）：'reason' = 本段确实是「等接管理由」
   *  的人工处理阶段（后端按会话 awaiting_reason 判定）；'latency' = 纯机械
   *  空档（保留值：后端当前不出这种段，前端也不许把它当非人工数据剪掉）；
   *  null = 非交接段（模型/人工/回放调整段）。旧包无此键 → null 同退。 */
  handoff_kind: 'reason' | 'latency' | null;
  /** 模型 cycle 段的窗口来源徽标（F3.8）：measured = 底层命令墙钟直读、
   *  estimated = 锚点推算；RTC 连续带内实测/推算混合时为 mixed（逐拍计数见
   *  timing_counts/rtc_chunks）；人工段/无窗口段 null。旧包无此键 → null 同退。 */
  timing: 'measured' | 'estimated' | 'mixed' | null;
  /** 模型 cycle 段：本拍 VLA 推理所用观测的 **front 相机头戳**（帧身份，
   *  2026-09 加性 wire 键）。录制样本的枢轴就是 front 头戳（ReplayStore 按
   *  front 帧沿建样本），所以拿它去 state.json.samples[].timestamp_unix_ms
   *  里找即得「这一拍模型看的是哪一帧」——与 watcher 判定帧的 snap_ts 同一
   *  口径，两条链从此在底层对齐。旧包/无观测身份 → null 同退。 */
  obs_frame_ms: number | null;
  /** 已执行·已否定（F8）：段在回滚分叉点之后的部分——物理上走过，但被
   *  接管回放决策作废；前端画成回退虚线块。模型段之外：人工段在二次接管
   *  把回放游标拨回进前一次接管时同样被切开打标（全段可回放，那段遥操随
   *  侧枝一并作废）。旧包无此键 → null 同退。 */
  rolled_back: boolean | null;
  /** 失败/中止的模型执行尝试（2026-10 加性键）：这一拍真的跑了（波形/画面
   *  里看得见运动）但以错误收尾、没有 cycle_complete。前端画红色虚线块，
   *  error 是底层错误原文。正常模型段/人工段 → null。 */
  failed?: boolean | null;
  error?: string | null;
  /** 人工段的点级轨迹（F5.1，takeover_trajectory state_sample 抽样 ≤240 点）；
   *  模型段/无数据段 null（模型段底层真值在包内 trajectory.jsonl）。 */
  samples: ReplayTakeoverSample[] | null;
  /** 人工段的点级全量计数（wire 只带抽样点，全量在包内）。 */
  sample_total: number | null;
}

/** 人工接管段的一个点级轨迹点（F5.1）：双臂末端 xyz + 夹爪 + 双钟。 */
export interface ReplayTakeoverSample {
  at_ms: number;
  robot_ts_ms: number | null;
  left_xyz: number[] | null;
  right_xyz: number[] | null;
  left_gripper: number | null;
  right_gripper: number | null;
}

/** 接管终局 slug → 中文标签（与后端 _RESULT_LABELS 对齐；详情面板全中文）。 */
export const TAKEOVER_RESULT_LABELS: Record<string, string> = {
  takeover_resumed_model: '恢复模型驱动',
  takeover_cancelled: '取消接管',
  takeover_run_ended: '随任务收尾',
  takeover_failed: '接管失败',
};

/** 接管终局 slug → 中文标签；未知 slug 原样透出（wire 加性演进时不丢信息）。 */
export function takeoverResultLabel(result: string): string {
  return TAKEOVER_RESULT_LABELS[result] ?? result;
}

/** 回放判定来源标签。Retriever 会把各判定器写进 watcher.log 的 source 字段，
 *  后端统一透传到 judge；这里同时兼容旧 Link/人工判定标签。未知的非空来源
 *  原样展示，便于新增判定器上线后直接定位，而不是误报成「未知」。 */
const REPLAY_JUDGE_LABELS: Record<string, string> = {
  model: '模型',
  ai: 'AI 判定',
  human_assist: '人工（辅助覆盖）',
  human: '人工（人工判定头）',
  home_judge: '规则（归位判完成）',
  rule: '规则',
  rules: '规则',
  retriever: 'Retriever',
  reward: 'Reward',
  execution_monitor: 'Execution Monitor',
  agent_monitor: 'Agent Monitor',
  watcher_health: 'Watcher 健康监控',
  observation: '观测采集',
  mail: '邮件投递',
  gate: '证据门控',
};

export function replayJudgeLabel(
  judge: string | null | undefined,
  phase?: string | null,
): string {
  const source = judge?.trim() ?? '';
  const sourceLabel = source ? (REPLAY_JUDGE_LABELS[source] ?? source) : '';
  // receipt 是大脑返回的复核结论；source 记录触发此次复核的判定器。
  if (phase === 'watcher_review_receipt') {
    return sourceLabel ? `大脑复核（${sourceLabel}触发）` : '大脑复核';
  }
  if (phase === 'watcher_plan_applied') return '大脑复核（计划调整）';
  if (sourceLabel) return sourceLabel;
  if (phase === 'watcher_stop') return 'Watcher 汇总';
  if (phase === 'watcher_diagnostic') return 'Watcher 诊断';
  return '模型（老日志无标签）';
}

/** Watcher 事件点（时间轴轨道 3 的点）。 */
export interface ReplayWatcherPoint {
  history_id?: number;
  at_ms: number;
  /** 'takeover' = 接管点（server 按接管会话合成）：接管本身即一次状态判断
   *  ——这一刻人判定需要接管；无理由也恒有，有理由进 reason 字段。 */
  state: 'ongoing' | 'complete' | 'mistake' | 'error' | 'takeover' | null;
  states?: string[] | null;
  /** 判定者/来源：旧 Watcher 使用 model | human_assist | human | home_judge；
   *  Retriever 使用 reward | execution_monitor | agent_monitor | watcher_health。
   *  老录制包无此键 → null（按模型渲染）。 */
  judge: string | null;
  /** 判定底稿来源：'takeover' = 「接管等效判定」——人工接管确认时同记的那笔
   *  等效判定（悬停/tooltip 据此标「接管触发」）；老包无此键 → null。 */
  triggered_by: string | null;
  /** 失败转接管底稿（verdict_mixin watcher_stop takeover=true）：确认 error
   *  未停机、已按接管设定请求人工接管——与 live 事件流「转接管」同一标记
   *  （轨道徽标「转」+ 详情「触发源」行）；老包/正常终局 → null。 */
  takeover: boolean | null;
  /** Human reason-dialog cancellation: the original judgment was a false positive. */
  false_positive?: boolean | null;
  cancelled_action?: string | null;
  cancelled_at_unix_ms?: number | null;
  confirmed_at_unix_ms?: number | null;
  phase: string;
  reason: string | null;
  instruction: string | null;
  seq: number | null;
  /** Stable cross-run locator emitted by the watcher (task:link-watcher:seq). */
  judge_id?: string | null;
  step: number | null;
  episode: number | null;
  depth: number | null;
  count: number | null;
  need: number | null;
  /** watcher_stop 专属：false = 影子模式（只记录判定，未真正停机）。 */
  enforced: boolean | null;
  note: string | null;
  resolved: boolean | null;
  infer_s: number | null;
  /** VLM finish_reason 原样透传（'stop' 正常 / 'length' 推理截断 / 其它），空串被后端归一成 null。 */
  finish: string | null;
  snap_md5: string | null;
  /** F4 判定帧绑定：快照头戳（毫秒）——「看的是哪一帧」的原始材料。 */
  snap_ts_unix_ms: number | null;
  /** 时间对齐原则：snap_ts 的来源——header=帧产生时刻 / fallback=读取时刻
   *  顶替（绑定可信度降级）/ null=老日志未带。 */
  snap_ts_source: 'header' | 'fallback' | null;
  /** 绑定帧号：有视频锚点的包 = 该路 mp4 的帧号（帧号 ↔ 时刻是编码侧构造
   *  恒等，画面按需从 mp4 抽——包内不再重复存样本 JPEG）；无视频锚点的老
   *  包 = state.json samples[] 下标（帧级视图老路径兜底）。null = 无对应帧。 */
  video_frame: number | null;
  /** 绑定档位：md5 = 字节级同一物理帧 / exact_ts = 头戳精确相等 /
   *  nearest = 头戳最近邻（skew ≤ 上限）/ time = 无快照指纹（旧日志/人工
   *  判定），按判定时刻取当时视频帧（时刻参照，非模型实际看的画面）/
   *  none = 无对应。旧包无 snap → null。 */
  video_binding: 'md5' | 'exact_ts' | 'nearest' | 'time' | 'none' | null;
  /** 偏差（毫秒）：nearest 档 = 快照头戳与绑定帧头戳的差；time 档 = 判定
   *  时刻与最近录制样本帧产生时刻的真实距离（时间对齐修订；老包此档只报
   *  ≤ 半槽的槽位量化差）；无绑定材料可量 = null（未知，不伪报）。 */
  binding_skew_ms: number | null;
  /** INITIAL 当前有效指令/子步起点参考帧（--judge-initial-frame 且真发给模型才非空）：
   *  采集戳（毫秒）。纠偏 episode 使用其自身起点帧。 */
  initial_ts_unix_ms: number | null;
  /** INITIAL 帧绑定：语义与 video_frame/video_binding 同（前视单张）。 */
  initial_video_frame: number | null;
  initial_video_binding: 'md5' | 'exact_ts' | 'nearest' | 'none' | null;
  initial_binding_skew_ms: number | null;
  /** PREVIOUS 上一判定帧（2026-09-19 起判定消息固定携带，仅前视一路）：
   *  采集戳（毫秒）；该 run 的第一次判定 / 老包 = null。 */
  prev_ts_unix_ms: number | null;
  /** PREVIOUS 帧绑定：结构与 initial_* 完全镜像（前视单张，指纹同级——
   *  后端只走 _bind_judge_snapshot 指纹档，无 time 兜底档）。 */
  prev_video_frame: number | null;
  prev_video_binding: 'md5' | 'exact_ts' | 'nearest' | 'none' | null;
  prev_binding_skew_ms: number | null;
  /** Link 判定的结构化输出（放置类任务才有这些键）。 */
  output: ReplayWatcherOutput | null;
  /** 判定帧落盘基名（seq0012）——三路图 seq0012_{front,left,right}.jpg。 */
  judge_frame: string | null;
  /** 判定帧自己的左右腕头戳（2026-09 加性 wire）：watcher 早就落行
   *  （judge_one_mixin 的 snap_left/right_ts_unix_ms），此前无消费者——
   *  「这次判定看到的左右腕是不是旧帧」在回看里无从判断。老日志/缺键 → null。 */
  snap_left_ts_unix_ms: number | null;
  snap_right_ts_unix_ms: number | null;
  /** 判定帧三视角配对偏差（毫秒）= max(|left−front|, |right−front|)，与录制
   *  样本的配对口径同源（同一 hub 缓存帧的头戳，front 为枢轴）。任一路缺头戳
   *  → null（不伪报 0——0 会被读成「完美对齐」）。 */
  pair_skew_ms: number | null;
}

/** Link watcher 的结构化判定输出。四键全部可选：watcher.py 按「值非空才收」
 *  过滤（VLM 异常时 output 可能只剩 {current_held_object:'uncertain'} 一键），
 *  渲染侧只画存在的键、全缺时隐藏整个小节。 */
export interface ReplayWatcherOutput {
  named_objects_located?: string;
  current_held_object?: string;
  outside_target_count?: number;
  direct_placement_evidence?: boolean;
}

/** finish_reason → 中文（详情面板消费；stop 正常结束 / length 推理截断，
 *  其余值原样透出——词表演进时不丢信息，null/空 = 未记录）。 */
export function finishLabel(finish: string | null | undefined): string {
  if (finish == null || finish === '') return '—';
  if (finish === 'stop') return '正常结束';
  if (finish === 'length') return '推理截断';
  return finish;
}

/** 单路已编码 mp4 的元数据。 */
export interface ReplayVideoInfo {
  time_axis?: string;
  frame_presentation_ms?: number[];
  t0_unix_ms?: number;
  source_frames?: Record<string, number>;
  url_name: string;
  frames: number;
  width: number;
  height: number;
  fps: number;
}

export type ReplayCameraId = 'left' | 'front' | 'right';

/** 语音轨条目（F5.3）：录音窗口段 + 识别文本点 + 接管录音点，按时间混排。
 *  audio_file = 留存原始录音的包内相对名（audio/xxx.wav），回放端经
 *  /recordings/<task>/audio/<file> 取流播放；旧档无留存 = null。 */
export type ReplayVoiceItem =
  | { kind: 'window'; start_ms: number; end_ms: number }
  | {
      kind: 'asr';
      at_ms: number;
      text: string | null;
      language: string | null;
      ok: boolean;
      path: string | null;
      duration_ms: number | null;
      audio_bytes: number | null;
      audio_file: string | null;
      retained: boolean;
    }
  | {
      /** 接管理由点（run.json takeover_reasons[] 的条目）：语音提交的带留存
       *  音频，文字提交的只有文本（audio_file=null——此前被后端丢弃，回看里
       *  打字提交的理由凭空消失）。 */
      kind: 'audio';
      at_ms: number;
      audio_file: string | null;
      text: string | null;
    };

export type ReplayVoiceWindow = Extract<ReplayVoiceItem, { kind: 'window' }>;
export type ReplayVoicePoint = Extract<ReplayVoiceItem, { kind: 'asr' | 'audio' }>;

/** 语音轨展示段（回看简化：时间轴只画窗口，不画识别点）：一个录音窗口 +
 *  归属它的识别/接管录音条目。识别滞后（说完→识别返回常落在 end 之后），
 *  归属规则 = 「起点不晚于该点的最近窗口」；所有窗口之前的孤儿点合成一个
 *  伪窗口占位（信息不丢，时间轴上同样是一块可点的块）。 */
export interface ReplayVoiceSegment {
  window: ReplayVoiceWindow;
  entries: ReplayVoicePoint[];
  /** true = 孤儿点合成的伪窗口（本身没有 begin/end 锚点）。 */
  synthetic: boolean;
}

/** 语音轨原始条目（窗口 + 识别点 + 接管录音点混排）→ 展示用窗口段列表。
 *  纯函数：窗口段按 start 排序、点按 at 排序后一趟归并。 */
export function groupVoiceSegments(items: ReplayVoiceItem[]): ReplayVoiceSegment[] {
  const windows = items
    .filter((it): it is ReplayVoiceWindow => it.kind === 'window')
    .slice()
    .sort((a, b) => a.start_ms - b.start_ms);
  const points = items
    .filter((it): it is ReplayVoicePoint => it.kind !== 'window')
    .slice()
    .sort((a, b) => a.at_ms - b.at_ms);
  const segments: ReplayVoiceSegment[] = windows.map((w) => ({
    window: w,
    entries: [],
    synthetic: false,
  }));
  const orphans: ReplayVoicePoint[] = [];
  // 点有序 → 窗口游标单调推进：cursor-1 = 起点不晚于该点的最近窗口。
  let cursor = 0;
  for (const p of points) {
    while (cursor < segments.length && segments[cursor]!.window.start_ms <= p.at_ms) cursor += 1;
    if (cursor === 0) {
      orphans.push(p);
      continue;
    }
    segments[cursor - 1]!.entries.push(p);
  }
  if (orphans.length) {
    const ats = orphans.map((p) => p.at_ms);
    segments.unshift({
      window: { kind: 'window', start_ms: Math.min(...ats), end_ms: Math.max(...ats) },
      entries: orphans,
      synthetic: true,
    });
  }
  return segments;
}

/** 语音窗口详情的分组（2026-09-12 现场反馈：一个窗口点开列出 4 条录音，看着像
 *  说了 4 次）。分三组：
 *  - recognized：有文本的识别结果——逐条保留（每句都是信息）；
 *  - retained：**无文本的留存条目合并成一条**——流式识别失败后整段 WAV 会再走一次
 *    /asr，台账里就是两行；同一个录音（audio_bytes 相同）重复上送只算一次尝试，
 *    详情里如实写明次数，不静默吞掉；
 *  - reasons：接管理由录音——它属于接管交接（人工处理）阶段，与窗口自己的录音
 *    分开列，避免和「这次说话」混成一堆。 */
/** 老档（F13 之前）重复上送的判同窗：同一段音频两次上传换文件名但字节数相同、
 *  时间只差一两秒；平台侧去重是 F13 才有的，这里只作回退判定。 */
export const LEGACY_DUP_WINDOW_MS = 6_000;

export interface VoiceGroupedEntries {
  recognized: Array<Extract<ReplayVoiceItem, { kind: 'asr' }>>;
  retained: {
    entries: Array<Extract<ReplayVoiceItem, { kind: 'asr' }>>;
    /** 去重后的留存音频包内名（audio/asr_xxx.wav），保序。 */
    audios: string[];
    /** 与 audios 同序：每段音频实际被上送了几次（重复上送如实计数）。 */
    counts: number[];
    /** 代表时刻（最后一次尝试）。 */
    latest_ms: number;
    /** 实际收到几次上送（同一段音频重复上送也算，用于如实计数）。 */
    attempts: number;
    ok: boolean;
  } | null;
  reasons: Array<Extract<ReplayVoiceItem, { kind: 'audio' }>>;
}

export function groupVoiceEntries(items: ReplayVoicePoint[]): VoiceGroupedEntries {
  const recognized: VoiceGroupedEntries['recognized'] = [];
  const blank: VoiceGroupedEntries['recognized'] = [];
  const reasons: VoiceGroupedEntries['reasons'] = [];
  for (const item of items) {
    if (item.kind === 'audio') {
      reasons.push(item);
      continue;
    }
    if ((item.text ?? '') === '') blank.push(item);
    else recognized.push(item);
  }
  let retained: VoiceGroupedEntries['retained'] = null;
  if (blank.length) {
    // 去重两级：
    // 1) **同文件名**——平台侧（F13 routes/asr_relay.py）已把「同一次说话录了两遍」
    //    的重复留存指向同一个文件；同一文件多行 = 多次上送，只列一次、次数照记。
    // 2) 老档回退：同一段音频的两次上送会换文件名但字节数相同、时间挨着 → 并成
    //    一份（保留后一版）。没有文件名的行（近乎无声未留存 / 老档未留存）不产
    //    播放器，只计入上送次数。
    const recs: Array<{ file: string; at: number; bytes: number | null; count: number }> = [];
    for (const e of blank) {
      if (!e.audio_file) continue;
      const sameFile = recs.find((c) => c.file === e.audio_file);
      if (sameFile) {
        sameFile.count += 1;
        continue;
      }
      const twin = e.audio_bytes != null
        ? recs.find((c) => c.bytes === e.audio_bytes
            && Math.abs(e.at_ms - c.at) <= LEGACY_DUP_WINDOW_MS)
        : undefined;
      if (twin) {
        twin.file = e.audio_file;
        twin.at = e.at_ms;
        twin.count += 1;
        continue;
      }
      recs.push({ file: e.audio_file, at: e.at_ms, bytes: e.audio_bytes ?? null, count: 1 });
    }
    retained = {
      entries: blank,
      audios: recs.map((c) => c.file),
      counts: recs.map((c) => c.count),
      latest_ms: blank[blank.length - 1]!.at_ms,
      attempts: blank.length,
      ok: blank.some((e) => e.ok),
    };
  }
  return { recognized, retained, reasons };
}

/** 语音窗口详情的**录音行**（F13 现场反馈的最终形态）：一个窗口点开只该看到
 *  「实际录了几段」，而不是台账里有几行。规则：
 *
 *  - 接管理由录音（run.json takeover_reasons）与同一批的留存 WAV 是**同一段录音**
 *    的两份账：理由台账存文本（音频名常是空壳——客户端只发文本时平台照样落一个
 *    2 字节 {} 文件），留存 WAV 才是真音频。数量对上（去重后的留存音频数 == 理由
 *    条数）时按时间顺序一一配对，合成一条「有文本 + 能播」的记录。
 *  - 没配上理由的留存条目合并成一条（同一段音频重复上送按次数如实计数）。
 *  - 真识别出文本的条目各自成条。
 *
 *  实测（run-e86d19586e7f 三个窗口）：原样 3/4/2 条 → 归并后 1/2/1 条。 */
export type VoiceRecordingRow =
  | {
      kind: 'reason';
      at_ms: number;
      text: string | null;
      /** 可播音频：优先留存 WAV（理由台账那份可能只是空壳）。 */
      audio_file: string | null;
      /** 该音频被留存了几次。 */
      attempts: number;
      /** 音频来源说明（配对而来时非空，供详情面板如实标注）。 */
      audio_note: string | null;
    }
  | {
      kind: 'retained';
      at_ms: number;
      audio_files: string[];
      attempts: number;
      ok: boolean;
      /** 与接管理由同批时的说明（含「台账未记录一一对应」的如实提醒）。 */
      note: string | null;
    }
  | {
      kind: 'recognized';
      at_ms: number;
      text: string;
      language: string | null;
      audio_file: string | null;
      duration_ms: number | null;
    };

export function voiceRecordingRows(entries: ReplayVoicePoint[]): VoiceRecordingRow[] {
  const { recognized, retained, reasons } = groupVoiceEntries(entries);
  const rows: VoiceRecordingRow[] = [];
  const clips = retained?.audios ?? [];
  const counts = retained?.counts ?? [];
  const clipIndex = new Map<string, number>();
  clips.forEach((file, i) => {
    if (!clipIndex.has(file)) clipIndex.set(file, i);
  });
  const used = new Set<string>();
  reasons.forEach((reason) => {
    // 精确配对：平台把留存音频回填进理由台账（human_judge 挂靠）时，文件名就是
    // 同一份——文本与音频严格对应，不靠猜。
    const exact = reason.audio_file ? clipIndex.get(reason.audio_file) : undefined;
    // 老档回退：只有「一段留存音频 ↔ 一条理由」才谈得上确定对应。多条时台账不记录
    // 哪段音频属于哪条理由（理由提交序≠录音序，实测 run-e86d19586e7f 窗口 2 反序），
    // 硬按顺序配会张冠李戴，宁可分开列。
    const file = exact != null
      ? clips[exact]!
      : (reasons.length === 1 && clips.length === 1 ? clips[0]! : null);
    if (file) used.add(file);
    rows.push({
      kind: 'reason',
      at_ms: reason.at_ms,
      text: reason.text,
      audio_file: file ?? reason.audio_file,
      attempts: file ? (counts[clipIndex.get(file) ?? 0] ?? 1) : 1,
      audio_note: file && file !== reason.audio_file
        ? '音频：同批留存 WAV（理由台账里记录的是空壳名）'
        : null,
    });
  });
  const leftover = clips.filter((f) => !used.has(f));
  if (retained && leftover.length) {
    rows.push({
      kind: 'retained',
      at_ms: retained.latest_ms,
      audio_files: leftover,
      attempts: leftover.reduce(
        (n, f) => n + (counts[clips.indexOf(f)] ?? 1), 0),
      ok: retained.ok,
      note: reasons.length > 1 && clips.length === reasons.length
        ? '与上方接管理由录音是同批录音；台账未记录哪段音频对应哪条理由，请试听核对'
        : null,
    });
  }
  for (const e of recognized) {
    rows.push({
      kind: 'recognized',
      at_ms: e.at_ms,
      text: e.text ?? '',
      language: e.language,
      audio_file: e.audio_file,
      duration_ms: e.duration_ms,
    });
  }
  return rows.sort((a, b) => a.at_ms - b.at_ms);
}

/** 帧级回放索引条目（F6）：at_ms = 样本目录时间戳（采集完成墙钟），
 *  name = 包内样本目录名（frame/<name>/camera_*.jpg）。 */
export interface ReplayFrameSample {
  at_ms: number;
  name: string;
}

/** 运动波形轨的一个点（F7）：模型段 = 包内 trajectory.jsonl 的指令级轨迹
 *  （指令离手墙钟），人工段 = takeover state_sample 实测状态，后端已按
 *  at_ms 合并排序并均匀抽样降密（total 记全量）。 */
export interface ReplayMotionPoint {
  at_ms: number;
  /** 点来源：model 主线指令 / manual 人工段实测 / branch 回滚分叉被放弃
   *  侧枝的指令点（F8：物理发过、决策作废——波形上以虚线区分）。 */
  src: 'model' | 'manual' | 'branch';
  /** 末端 xyz（基座坐标系，米）；半畸形点另一侧可为 null。 */
  left_xyz: number[] | null;
  right_xyz: number[] | null;
}

/** 运动波形轨：无数据（老包/纯观测 run）→ null（一等退路，非错误）。 */
export interface ReplayMotionSeries {
  points: ReplayMotionPoint[];
  total: number;
}

/** 无动作空闲区间（F10，后端在全量运动点上推导）：模型推理延迟、弹窗/
 *  语音输入等待、步间判定空档等 —— 「连贯动作」模式连同回放调整/已否定
 *  段一并压缩隐藏。恒在键，无数据 = 空数组。 */
export interface ReplayIdleRange {
  start_ms: number;
  end_ms: number;
}

/** 邮件类别（F12 Mails 轨道）：类别说「这是什么邮件」，等级说「该不该打扰
 *  大脑」——两维各自编码（类别定色相，等级定深浅与描边），互不吞并。 */
export type ReplayMailCategory =
  | 'progress' | 'alert' | 'step' | 'result' | 'memory' | 'other';

/** 注意力等级（与 xr-mail v1 双侧共享映射同源）：1 重要 / 2 留意 / 3 常态。 */
export type ReplayMailLevel = 1 | 2 | 3;

/** 投递事实（与后端 MAIL_DELIVERIES 同序）：主通道落 spool / 抄送自留 / 节点信箱
 *  投递。node_in 只由直播收发件箱（GET /mails）产出——回放包的数据源里没有
 *  「外部投递给本机」这一路，词表先在这里登记，两侧不各说各话。 */
export type ReplayMailDelivery = 'primary' | 'cc_self' | 'node_in';

/** Mails 轨道的一个节点（F12）：一封邮件一个点，按 message_id 归并投递事实。
 *  at_ms = 信封 ts_unix_ms（Mailer 盖章的发送时刻）；mail = 完整信封原件，
 *  详情面板据此按真实邮件形态展示（收件人/抄送/正文/线程头）。 */
export interface ReplayMailNode {
  at_ms: number;
  message_id: string;
  thread_id: string | null;
  in_reply_to: string | null;
  correlation_id: string | null;
  event: string;
  category: ReplayMailCategory;
  level: ReplayMailLevel;
  /** false = 发送方未声明等级，level 是按事件类型推导的兜底档。 */
  level_declared: boolean;
  /** 本机（小脑 replay）视角：out = 本机发出，in = 本机收到。 */
  direction: 'out' | 'in';
  /** 投递事实：primary = 主通道落 outbox；cc_self = 抄送自留信箱收到；
   *  node_in = 外部投递到节点信箱（仅直播收发件箱产出）。 */
  deliveries: ReplayMailDelivery[];
  from: string;
  from_name: string | null;
  to: string;
  to_name: string | null;
  cc: Array<{ name: string; address: string }>;
  subject: string;
  /** 列表用一行摘要（后端按事件挑正文键）。 */
  digest: string;
  /** 本封是否属于当前查看的 run（**仅直播** GET /mails 的 scope=all 下带**）：
   *  混着同机其它 run 的邮件时要能一眼分出「这封不是本 run 的」。回放节点
   *  （时间轴只画本 run）不带该键——undefined = 按本 run 处理。 */
  in_view_run?: boolean;
  mail: Record<string, unknown>;
}

export const MAIL_CATEGORY_LABELS: Record<ReplayMailCategory, string> = {
  progress: '阶段汇报',
  alert: '监视规则命中',
  step: '逐步复核',
  result: '终局结果',
  memory: '长期记忆',
  other: '其他邮件',
};

export const MAIL_LEVEL_LABELS: Record<ReplayMailLevel, string> = {
  1: '重要',
  2: '留意',
  3: '常态',
};

export const MAIL_DELIVERY_LABELS: Record<ReplayMailDelivery, string> = {
  primary: '主送（outbox 已 spool）',
  cc_self: '抄送自留（本机收件）',
  node_in: '节点信箱投递（本机收件）',
};

export function mailCategoryLabel(category: string): string {
  return MAIL_CATEGORY_LABELS[category as ReplayMailCategory]
    ?? MAIL_CATEGORY_LABELS.other;
}

export function mailLevelLabel(level: number): string {
  return MAIL_LEVEL_LABELS[level as ReplayMailLevel] ?? '常态';
}

/** 整条回放时间线。无录制包 / 未勾选录制时 videos={}, video_t0_ms=null, samples=0。 */
/** 时间对齐自检（后端恒在键，2026-10-26）：各轨道的钟 + 可验证误差。 */
export interface ReplayAlignmentReport {
  clock: Record<string, string>;
  video: Record<string, {
    placement: string;
    frames: number | null;
    fps: number | null;
    max_gap_ms: number | null;
    median_gap_ms: number | null;
    drift_ms?: number;
  }>;
  samples: number;
  motion_points: number;
  rpc_events: number;
  vla_events: number;
  action_timing: {
    measured: number; estimated: number; failed: number;
    /** RTC 连续带按拍计数（2026-11）；旧后端无此键。 */
    rtc_cycles?: number; rtc_handoffs?: number;
    rtc_measured_cycles?: number; rtc_estimated_cycles?: number;
  };
  camera_link_delay: {
    samples: number; median_ms: number; max_ms: number; note: string;
  } | null;
  t0_unix_ms: number | null;
}

export interface ReplayTimeline {
  presentation_time_basis?: 'simulation';
  native_exposure?: {duration_s: number; origin_simulation_time_s: number};
  native_frame_samples?: {at_ms: number; elapsed_ms: number; physics_step: number;
    applied_action?: {completed_unix_ns: string; simulation_time_s: number} | null}[];
  recording_clock?: {
    kind: 'simulation'; status: 'ready' | 'unavailable'; elapsed_s: number;
    anchors: [number, number][];
  };
  task_id: string;
  duration_s: number | null;
  /** run.json 缺失（极老任务）时为 null——时间轴无法锚定，调用方按不可用处理。 */
  started_at_unix_ms: number | null;
  ended_at_unix_ms: number | null;
  instructions: ReplayInstruction[];
  /** Instruction change audit: requested vs device ACK vs measured effective
   *  command boundary.  Optional so an older backend/fixture still renders. */
  instruction_changes?: ReplayInstructionChange[];
  /** Measured contiguous effective runs (final run extends to run end). */
  instruction_effective?: ReplayInstructionEffective[];
  actions: ReplayAction[];
  watchers: ReplayWatcherPoint[];
  /** Immutable source events; timestamps stay in original wall-clock coordinates. */
  watcher_history?: { id: number; at_ms: number | null; event: Record<string, unknown> }[];
  videos: Partial<Record<ReplayCameraId, ReplayVideoInfo>>;
  /** 三路视频的公共起点（早于任务开始 = 相机先起流）。null = 回退 started_at。 */
  video_t0_ms: number | null;
  samples: number;
  /** 语音轨（F5.3）：旧包空数组。 */
  voice: ReplayVoiceItem[];
  /** 人工接管段点级样本总数（F5.1，wire 上各段另有抽样点）。 */
  takeover_samples: number;
  /** 帧级回放索引（F6）：无录制包 = 空数组（一等退路）。 */
  frame_samples: ReplayFrameSample[];
  /** 运动波形轨（F7）：恒在键，无数据 = null（一等退路）。 */
  motion: ReplayMotionSeries | null;
  /** 无动作空闲区间（F10）：恒在键，无数据 = 空数组。 */
  idle_ranges: ReplayIdleRange[];
  /** Mails 轨道（F12）：服务端恒在键（旧包/无监视 run = 空数组）；前端对未
   *  升级后端的不发键同样按空轨处理（渲染侧统一 `?? []`）。 */
  mails?: ReplayMailNode[];
  /** 时间对齐自检（2026-10-26 加性键；旧后端无此键 → 前端不显示面板）。 */
  alignment?: ReplayAlignmentReport;
  /** 录制空窗口剪集（record_skip，服务端恒在键；旧包/未升级后端 = 无键按
   *  无剪处理）：这段墙钟**已经不在录出来的视频里**——播放/seek/抽帧的
   *  墙钟↔视频换算走 buildVideoSkipAnchor 的分段压缩映射。 */
  video_skip?: ReplayVideoSkip;
}

/** 回放「系统事件」轨的数据点：来自统一系统事件流（GET /events），时间已在
 *  api 边界折成毫秒；at 为空 = 该源老日志行没有时间戳，不画到轴上。 */
export interface ReplaySystemEvent {
  at_ms: number | null;
  source: string;
  kind: string;
  actor: string;
  level: string;
  text: string;
}

/** 系统事件来源 → 中文短名（时间轴图例 / 详情面板共用）。 */
export const SYSTEM_EVENT_SOURCE_LABELS: Record<string, string> = {
  input: '人工输入', voice: '语音', runtime: '运行时', takeover: '接管',
  plan: '计划', action: '运动', watcher: '判定', monitor: '监视',
  mail: '邮件', system: '系统',
};

/** 时间轴上点选的详情面板载荷（四个轨道共用一个面板）。 */
export type TimelineSelection =
  | { kind: 'instruction'; item: ReplayInstruction }
  | { kind: 'instruction-change'; item: ReplayInstructionChange }
  | { kind: 'action'; item: ReplayAction; index: number }
  | { kind: 'watcher-stream' }
  | { kind: 'watcher'; item: ReplayWatcherPoint }
  /** Watcher 密集簇（胶囊点开）：at_ms = 簇首时刻（点击 seek 的落点），
   *  items = 全部成员判定——详情面板列清单，逐条可再点开单事件。 */
  | { kind: 'watcher-cluster'; items: ReplayWatcherPoint[]; at_ms: number }
  /** 语音轨窗口段（回看简化：只有窗口可点，识别/录音条目并进窗口详情）。 */
  | { kind: 'voice'; segment: ReplayVoiceSegment }
  /** Mails 轨道节点（F12）：详情面板按邮件形态展示完整信封。 */
  | { kind: 'mail'; item: ReplayMailNode }
  /** 系统事件轨节点：详情面板展示来源/等级/正文，点击 seek 到该刻。 */
  | { kind: 'system-event'; item: ReplaySystemEvent };

// ── 数值工具：clamp / 映射 ───────────────────────────────────────────────────

// ── 录制空窗口剪集（record_skip）：墙钟↔视频的分段压缩映射 ──────────────────

/** 剪集类型键（与后端 replay_timeline.RECORD_SKIP_KINDS 一词不差）。 */
export type ReplayVideoSkipKind =
  | 'replay_adjust'
  | 'reason_input'
  | 'pause'
  | 'vla_wait';

/** 实际进剪集的合并段（跨类合并，kinds 记录来源类）。 */
export interface ReplayVideoSkipRange {
  start_ms: number;
  end_ms: number;
  kinds: ReplayVideoSkipKind[];
}

/** manifest.video.skip 的时间线投影：四类开关 + 实际剪集 + 分类台账。 */
export interface ReplayVideoSkip {
  replay_adjust: boolean;
  reason_input: boolean;
  pause: boolean;
  vla_wait: boolean;
  /** 升序不重叠的实际剪集（旧包/四类全关 = 空数组）。 */
  ranges: ReplayVideoSkipRange[];
  /** 分类台账（与开关无关恒全量推导）；旧包 = 空对象。 */
  windows: Partial<Record<ReplayVideoSkipKind, { start_ms: number; end_ms: number }[]>>;
}

export const REPLAY_VIDEO_SKIP_KIND_LABELS: Record<ReplayVideoSkipKind, string> = {
  replay_adjust: '回放调整',
  reason_input: '理由输入',
  pause: '任务暂停',
  vla_wait: 'VLA 等待',
};

/** 剪集包的墙钟↔视频换算锚：wallMs（绝对 unix 毫秒）↔ videoMs（相对
 *  anchorMs 的视频呈现毫秒）。公式与后端 _compress_video_ms/_expand_video_ms
 *  逐字同一份——两端必须同步演进，否则事件标记与帧号错位。 */
export interface VideoSkipAnchor {
  ranges: ReplayVideoSkipRange[];
  /** 视频原点之后实际压缩的时长（毫秒）；原点之前的审计剪窗不计入。 */
  totalCutMs: number;
  /** 绝对墙钟 → 视频呈现毫秒（锚 = anchorMs）；落在剪集内 → 该段左缘压缩位。 */
  compressMs(wallMs: number): number;
  /** 视频呈现毫秒（锚 = anchorMs）→ 绝对墙钟；落在剪集右缘切点上 → 切点之后。 */
  expandMs(videoMs: number): number;
  /** 绝对墙钟此刻是否落在剪集内（播放头审计层据此做「硬跳」）。 */
  inside(wallMs: number): ReplayVideoSkipRange | null;
}

/** 剪集 → 换算锚。ranges 非升序/重叠也安全（先排序合并）。 */
export function buildVideoSkipAnchor(
  ranges: ReplayVideoSkipRange[] | undefined | null,
  anchorMs: number,
): VideoSkipAnchor {
  const clean = (ranges ?? [])
    .filter((r): r is ReplayVideoSkipRange =>
      r != null && Number.isFinite(r.start_ms) && Number.isFinite(r.end_ms)
      && r.end_ms > r.start_ms)
    .map((r) => ({ ...r }))
    .sort((a, b) => a.start_ms - b.start_ms);
  const merged: ReplayVideoSkipRange[] = [];
  for (const r of clean) {
    const last = merged[merged.length - 1];
    if (last && r.start_ms <= last.end_ms) {
      last.end_ms = Math.max(last.end_ms, r.end_ms);
      last.kinds = Array.from(new Set([...last.kinds, ...r.kinds]));
    } else {
      merged.push({ ...r });
    }
  }
  // The MP4 origin is its first retained sample, not the recording/run start.
  // Earlier cuts remain in the audit ledger, but remove no MP4 time. A cut
  // crossing the origin removes only its part at/after that origin.
  const playbackRanges = merged
    .filter((r) => r.end_ms > anchorMs)
    .map((r) => ({ ...r, start_ms: Math.max(anchorMs, r.start_ms) }));
  const totalCutMs = playbackRanges.reduce(
    (acc, r) => acc + (r.end_ms - r.start_ms), 0);
  return {
    ranges: merged,
    totalCutMs,
    compressMs(wallMs: number): number {
      let removed = 0;
      for (const r of playbackRanges) {
        if (wallMs < r.start_ms) break;
        if (wallMs < r.end_ms) {
          return Math.max(0, (r.start_ms - anchorMs) - removed);
        }
        removed += r.end_ms - r.start_ms;
      }
      return Math.max(0, (wallMs - anchorMs) - removed);
    },
    expandMs(videoMs: number): number {
      let removed = 0;
      for (const r of playbackRanges) {
        if (videoMs < (r.start_ms - anchorMs) - removed) break;
        removed += r.end_ms - r.start_ms;
      }
      return anchorMs + videoMs + removed;
    },
    inside(wallMs: number): ReplayVideoSkipRange | null {
      for (const r of merged) {
        if (wallMs < r.start_ms) break;
        if (wallMs < r.end_ms) return r;
      }
      return null;
    },
  };
}

/** 区间差：base 集减去 cuts 集（升序闭开段）——「连贯动作」播放泵要把
 *  录制时已剪（物理零宽）的段从预滚目标里剔掉，否则 skip pump 在切点
 *  对零宽目标做无意义换槽。 */
export function subtractRanges<T extends { start_ms: number; end_ms: number }>(
  base: T[], cuts: { start_ms: number; end_ms: number }[],
): T[] {
  let pieces = base
    .map((r) => ({ ...r }))
    .filter((r) => r.end_ms > r.start_ms);
  for (const cut of cuts) {
    const next: T[] = [];
    for (const piece of pieces) {
      if (cut.end_ms <= piece.start_ms || cut.start_ms >= piece.end_ms) {
        next.push(piece);
        continue;
      }
      if (piece.start_ms < cut.start_ms) {
        next.push({ ...piece, end_ms: cut.start_ms });
      }
      if (cut.end_ms < piece.end_ms) {
        next.push({ ...piece, start_ms: cut.end_ms });
      }
    }
    pieces = next;
    if (!pieces.length) break;
  }
  return pieces;
}

function clamp01(v: number): number {
  if (!Number.isFinite(v)) return 0;
  return Math.min(1, Math.max(0, v));
}

/** 绝对 unix 毫秒 → 时间轴百分比（0~100）。越界与 NaN 都收敛到两端/0。 */
export function msToPercent(atMs: number, startMs: number, durationMs: number): number {
  if (durationMs <= 0) return 0;
  return clamp01((atMs - startMs) / durationMs) * 100;
}

/** 段长（毫秒）→ 块宽百分比；保底 minPercent 让极短段仍可点。 */
export function spanToPercent(fromMs: number, toMs: number, durationMs: number, minPercent = 1.2): number {
  if (durationMs <= 0) return minPercent;
  return Math.max(clamp01((toMs - fromMs) / durationMs) * 100, minPercent);
}

/** 时间轴百分比 → 绝对 unix 毫秒（刻度尺点击/拖动的反解）。 */
export function percentToMs(percent: number, startMs: number, durationMs: number): number {
  return startMs + clamp01(percent / 100) * Math.max(durationMs, 0);
}

/** 绝对 unix 毫秒 → 任务相对秒，clamp 到 [0, durationS]（playhead 位置）。 */
export function msToRelSec(atMs: number, startMs: number, durationS: number): number {
  return Math.min(Math.max((atMs - startMs) / 1000, 0), Math.max(durationS, 0));
}

/** 视频对齐 seek 秒数：(at_ms - (video_t0_ms ?? started_at_unix_ms)) / 1000，
 *  clamp 到 [0, 时长]。锚点早于任务开始（相机先起流）时输出正值。 */
export function seekSeconds(atMs: number, anchorMs: number, durationS: number): number {
  return Math.min(Math.max((atMs - anchorMs) / 1000, 0), Math.max(durationS, 0));
}

/** 三路视频的公共锚点：video_t0_ms 优先，缺省回退任务开始时刻。 */
export function videoAnchorMs(timeline: ReplayTimeline): number {
  return timeline.video_t0_ms ?? timeline.started_at_unix_ms ?? 0;
}

/** 时长兜底：duration_s 缺失（老包）时用 ended-started 推，再不行 0。 */
export function timelineDurationS(timeline: ReplayTimeline): number {
  if (Number.isFinite(timeline.duration_s) && (timeline.duration_s ?? 0) > 0) return timeline.duration_s ?? 0;
  const { started_at_unix_ms: s, ended_at_unix_ms: e } = timeline;
  if (s != null && e != null && e > s) return (e - s) / 1000;
  return 0;
}

// ── 刻度尺 ───────────────────────────────────────────────────────────────────

/** 自适应刻度步长候选（秒）：5s / 10s / 30s / 1m / 5m。 */
export const TICK_STEPS_S = [5, 10, 30, 60, 300] as const;

/** 选能让总时长拆成 ≤ maxTicks 段的最小步长；超长任务退回最大档（5m）。 */
export function chooseTickStep(durationS: number, maxTicks = 12): number {
  for (const step of TICK_STEPS_S) {
    if (durationS / step <= maxTicks) return step;
  }
  return TICK_STEPS_S[TICK_STEPS_S.length - 1]!;
}

/** 刻度刻度值秒 → 刻度尺标签（5s/30s → "5s"/"30s"；≥1m → "1:00"/"5:00"）。 */
export function tickLabel(sec: number): string {
  return sec >= 60 ? fmtClock(sec) : `${sec}s`;
}

/** 可视窗口刻度步长：全幅/宽窗口沿用 chooseTickStep；滚轮缩到窄窗口时细到
 *  2s/1s——缩进来的目的就是逐段细看，刻度步长必须跟着窗口收窄。 */
export function chooseViewTickStep(spanS: number): number {
  if (spanS <= 11) return 1;
  if (spanS <= 22) return 2;
  return chooseTickStep(spanS);
}

// ── 可视窗口（滚轮缩放）：[startS, endS] 任务相对秒，主时间轴渲染成全幅时
//    窗口=全量；滚轮缩小后窗口是其中一段，缩放聚焦框指示它在整条上的位置。 ────

/** 可视窗口允许收窄到的最小跨度（秒）——帧级细看的下限。 */
export const MIN_VIEW_SPAN_S = 1;

/** 可视窗口（任务相对秒）。startS ∈ [0, dur]，跨度 ∈ [MIN_VIEW_SPAN_S, dur]。 */
export interface ViewWindow {
  startS: number;
  endS: number;
}

/** 全幅窗口（未缩放初始态）。 */
export function fullViewWindow(durationS: number): ViewWindow {
  return { startS: 0, endS: Math.max(0, durationS) };
}

/** 窗口钳制：跨度收到 [minSpan, duration]，位置收到 [0, duration]；
 *  跨度 ≥ 时长时按下全幅（缩回全量的落点也是这里）。 */
export function clampViewWindow(
  view: ViewWindow,
  durationS: number,
  minSpanS: number = MIN_VIEW_SPAN_S,
): ViewWindow {
  const dur = Math.max(0, durationS);
  if (dur <= 0) return { startS: 0, endS: 0 };
  const span = Math.min(Math.max(view.endS - view.startS, Math.min(minSpanS, dur)), dur);
  if (span >= dur) return fullViewWindow(dur);
  const start = Math.min(Math.max(view.startS, 0), dur - span);
  return { startS: start, endS: start + span };
}

/** 窗口平移（缩放聚焦框拖动）：跨度不变平移 deltaS，两端 clamp。 */
export function panViewWindow(view: ViewWindow, deltaS: number, durationS: number): ViewWindow {
  return clampViewWindow({ startS: view.startS + deltaS, endS: view.endS + deltaS }, durationS);
}

/** 滚轮缩放：以 cursorSec（指针所指的任务时刻）为锚，deltaY<0（向上滚）收窄
 *  窗口看细，deltaY>0 放宽回全幅；锚点时刻在窗口里的相对位置保持不变
 *  （所见即所缩）。单次事件按 |deltaY|/100 幂步进（触控板细脉冲逐次生效），
 *  每次最多 ±3 幂防止一次大 delta 直接跳穿；首尾钳制走 clampViewWindow。 */
export function zoomViewWindow(
  view: ViewWindow,
  cursorSec: number,
  deltaY: number,
  durationS: number,
  minSpanS: number = MIN_VIEW_SPAN_S,
): ViewWindow {
  const power = Math.min(3, Math.max(-3, deltaY / 100));
  const scale = Math.pow(1.2, power);
  const c = Math.min(Math.max(cursorSec, view.startS), view.endS);
  return clampViewWindow(
    { startS: c - (c - view.startS) * scale, endS: c + (view.endS - c) * scale },
    durationS,
    minSpanS,
  );
}

// ── Watcher 轨道疏密布局（长任务下点重叠 → 密集段聚成胶囊） ───────────────────

/** 已映射到轨道百分比的 watcher 点（ReplayTimeline.vue 的 watcherPoints computed 产物）。 */
export interface WatcherPointAt {
  item: ReplayWatcherPoint;
  /** 该点在轨道上的左端百分比（0~100，msToPercent 的输出）。 */
  left: number;
}

/** watcher 点严重度（取色优先级）：takeover > error > mistake > complete >
 *  ongoing > 未知（null）。人工接管排最高——回看时「人在这里介入过」是第一
 *  关注的事件，密集段聚簇后不能被普通判定盖掉。 */
export type WatcherSeverity =
  'takeover' | 'error' | 'mistake' | 'complete' | 'ongoing' | 'unknown';

const SEVERITY_ORDER: Record<WatcherSeverity, number> = {
  unknown: 0,
  ongoing: 1,
  complete: 2,
  mistake: 3,
  error: 4,
  takeover: 5,
};

/** state → 严重度键（null/未知归 unknown）。 */
function severityOf(state: ReplayWatcherPoint['state']): WatcherSeverity {
  return state == null ? 'unknown' : SEVERITY_ORDER[state] !== undefined ? state : 'unknown';
}

/** Watcher 轨道的布局节点：
 *  - dot：独立点（间距足够，原样交互——点击 seek+选中、悬停单事件 tooltip）；
 *  - cluster：相邻过密并入的胶囊（count 徽标 = 成员数，颜色取成员最高严重度，
 *    点击 seek 到簇首 + 选中——详情面板列出全部成员）。
 *  at_ms/left 锚定首成员位置（升序输入下即簇的起点）。 */
export interface WatcherLayoutNode {
  kind: 'dot' | 'cluster';
  at_ms: number;
  left: number;
  members: ReplayWatcherPoint[];
  /** dot = 该点严重度；cluster = 成员里最严重的（一眼看出密集段里有没有 error）。 */
  color: WatcherSeverity;
  count: number;
}

/** Watcher 点疏密布局（纯函数）：把按时间序排好的点按像素间距贪心装桶——
 *  相邻像素间距 < minGapPx 的连续点并入同一 cluster（链式传递：整条密集段
 *  收成一个胶囊），间距足够的保持独立 dot。
 *  背景：300 个判定点（10min run × 2s 判定间隔）在 800px 轨道上相邻仅
 *  ~2.7px，11px 的点互相盖死——点不中、悬停不出；聚簇后密集段一枚胶囊可点开。
 *  widthPx 用容器实测宽度（ResizeObserver 跟踪，初始按 900 估）。
 *  splitOnStateChange=true 时状态变化强制断簇，保证不同状态各自占据时间轴节点。 */
export function layoutWatcherPoints(
  points: WatcherPointAt[],
  widthPx: number,
  minGapPx = 10,
  splitOnStateChange = false,
): WatcherLayoutNode[] {
  const pxOf = (p: WatcherPointAt): number => (p.left / 100) * widthPx;
  const out: WatcherLayoutNode[] = [];
  let bucket: WatcherPointAt[] = [];

  /** 攒下的桶 → 布局节点（单点 dot / 多点 cluster，颜色取桶内最高严重度）。 */
  const flush = (): void => {
    if (!bucket.length) return;
    const worst = bucket.reduce(
      (acc, p) => (SEVERITY_ORDER[severityOf(p.item.state)] > SEVERITY_ORDER[acc] ? severityOf(p.item.state) : acc),
      'unknown' as WatcherSeverity,
    );
    out.push({
      kind: bucket.length === 1 ? 'dot' : 'cluster',
      at_ms: bucket[0]!.item.at_ms,
      left: bucket[0]!.left,
      members: bucket.map((p) => p.item),
      color: worst,
      count: bucket.length,
    });
    bucket = [];
  };

  for (const p of points) {
    const prev = bucket[bucket.length - 1];
    // 与前一个点（而非桶首）比像素间距：链式并入，密集段整条收进一个胶囊。
    const sameState = !splitOnStateChange || p.item.state === prev?.item.state;
    if (prev && sameState && pxOf(p) - pxOf(prev) < minGapPx) {
      bucket.push(p);
    } else {
      flush();
      bucket = [p];
    }
  }
  flush();
  return out;
}

// ── 格式化 ───────────────────────────────────────────────────────────────────

/** 秒 → m:ss（≥1h 用 h:mm:ss）。用于播放器时钟与刻度标签。 */
export function fmtClock(totalSec: number): string {
  const s = Math.max(0, Math.floor(totalSec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  const p = (n: number) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${p(m)}:${p(sec)}` : `${m}:${p(sec)}`;
}

/** 毫秒时长 → 人读文本（"850ms" / "12.4s" / "2m05s" / "1h03m"）。 */
export function fmtSpanMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  if (m < 60) return `${m}m${String(Math.floor(sec % 60)).padStart(2, '0')}s`;
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
}

/** unix 毫秒 → 本地 "MM-DD HH:MM:SS"（详情面板的墙钟列）。 */
export function fmtWallMs(unixMs: number | null | undefined): string {
  if (unixMs == null || !Number.isFinite(unixMs)) return '—';
  const d = new Date(unixMs);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

// ── Action 树（人工接管的回滚分叉可视化） ─────────────────────────────────────

export type ActionTreeKind =
  | 'mainline' | 'fork' | 'manual' | 'replay' | 'handoff' | 'resumed' | 'abandoned';

/** 详情面板里 Action 轨道的树节点：主线 → 分叉点 →（回放调整段 / 人工段
 *  → 模型恢复段 / 被放弃侧枝）；F8 起「已执行·已否定」模型段也以虚线
 *  abandoned 节点呈现。 */
export interface ActionTreeNode {
  key: string;
  kind: ActionTreeKind;
  label: string;
  detail?: string;
  /** 虚线节点 = 被放弃的原始轨迹侧枝（点级数据未归档）。 */
  dashed?: boolean;
  children?: ActionTreeNode[];
}

/** 分叉标记在块内的横向位置（百分比 0~100）：fork.at_ms（分叉确认点）在
 *  块内按墙钟占比定位。F8 起 fork 挂在「回放调整」段上（接管受理→遥操
 *  投入，scrub 期机械臂沿模型已执行轨迹回放，与人工黄段分家呈现）——
 *  本函数只作标记定位，不再画重叠带；无分叉 / 零宽段返回 0。 */
export function forkOverlapWidthPercent(action: ReplayAction): number {
  const span = action.end_ms - action.start_ms;
  if (!action.fork || span <= 0) return 0;
  return clamp01((action.fork.at_ms - action.start_ms) / span) * 100;
}

/** 找 manual 段之前最近的一段模型执行（树根「任务主线」的素材）。 */
function precedingModelAction(actions: ReplayAction[], index: number): ReplayAction | null {
  for (let i = index - 1; i >= 0; i -= 1) {
    const a = actions[i]!;
    if (a.scheme === 'model') return a;
  }
  return null;
}

/** 把 actions[index] 展开成树节点数组：
 *  - 模型段：单节点主线（无分叉故事可讲）。
 *  - 人工段：主线（前一段模型执行）→ [回滚分叉点] → 人工操控段 → 模型恢复段，
 *    分叉存在时并列一个虚线节点「被放弃的原始轨迹侧枝」（点级数据未归档）。
 *    无前序模型段（全人工 run / 接管即首个动作）时不造幻影主线——人工段
 *    （或分叉点）自身即根。
 *  startedAtMs 用来把分叉时刻换算成任务相对秒，仅作展示文本。 */
export function buildActionTree(
  actions: ReplayAction[],
  index: number,
  startedAtMs: number | null = null,
): ActionTreeNode[] {
  const action = actions[index];
  if (!action) return [];

  // 人工段的附加信息：时长 / cycles / 来源 / 会话。
  const manualBits: string[] = [
    `时长 ${fmtSpanMs(action.end_ms - action.start_ms)}`,
    action.cycles != null ? `${action.cycles} cycles` : null,
    action.source === 'physical_button' ? '手柄触发' : action.source === 'web' ? '网页触发' : null,
    action.handoff_ms != null ? `交接 ${fmtSpanMs(action.handoff_ms)}` : null,
    // 实体键按下→server 受理的入栈滞后（F5.2）：header.stamp 真值与受理
    // 墙钟之差——只在两者都在且差为正时展示（负值=时钟毛刺，不出）。
    action.pressed_ms != null && action.pressed_ms < action.start_ms
      ? `按键→受理 ${action.start_ms - action.pressed_ms}ms` : null,
    action.session_id ? `session ${action.session_id}` : null,
  ].filter((s): s is string => !!s);

  // 回滚分叉点之后的已执行段——物理走过但被接管回放作废（虚线节点）。
  // 不限于模型段：二次接管把回放游标拨回进前一次接管时，人工段被切开的
  // rolled 残片同样以「已否定」呈现（那段遥操随侧枝一并作废）。
  if (action.rolled_back) {
    return [{
      key: 'negated',
      kind: 'abandoned',
      label: `已执行·已否定 · ${action.label}`,
      detail: action.detail ?? undefined,
      dashed: true,
    }];
  }

  if (action.scheme === 'model') {
    return [{
      key: 'main',
      kind: 'mainline',
      label: `任务主线 · ${action.label}`,
      detail: [action.detail, `${fmtSpanMs(action.end_ms - action.start_ms)}`,
        action.cycles != null ? `${action.cycles} cycles` : null].filter((s): s is string => !!s).join(' · ') || undefined,
    }];
  }

  // F8：回放调整段（fork 挂在本段上）——scrub 期机械臂在搬运旧轨迹，
  // 不是人工数据：树里独立成节点，人工操控段单挂会话的另一段。
  if (action.scheme === 'replay') {
    const replayNode: ActionTreeNode = {
      key: 'replay',
      kind: 'replay',
      label: `回放调整段 · ${action.label}`,
      detail: action.detail ?? undefined,
      children: action.fork
        ? [{
            key: 'abandoned',
            kind: 'abandoned',
            label: '被放弃的原始轨迹侧枝',
            detail: '分叉点之后的原轨迹指令点已在运动波形上以虚线呈现（decision 作废，物理画面仍在）',
            dashed: true,
          }]
        : undefined,
    };
    if (!action.fork) return [replayNode];
    const fork = action.fork;
    const pct = Math.round(fork.cursor_fraction * 100);
    const atRel = startedAtMs != null ? ` · @${fmtClock(msToRelSec(fork.at_ms, startedAtMs, Number.POSITIVE_INFINITY))}` : '';
    const chain: ActionTreeNode = {
      key: 'fork',
      kind: 'fork',
      label: `回滚分叉点 · 回退到 ${pct}%（${fork.cursor_index}/${fork.cursor_total}）`,
      detail: [
        `游标拨回 ${fork.cursor_index}/${fork.cursor_total}（${pct}%）${atRel}`,
        fork.scrub_samples != null ? `回放采样 ${fork.scrub_samples} 步` : null,
        fork.directions?.length ? `拨向 ${fork.directions.join(' → ')}` : null,
      ].filter((s): s is string => !!s).join(' · ') || undefined,
      children: [replayNode],
    };
    const prev = precedingModelAction(actions, index);
    if (!prev) return [chain];
    return [{
      key: 'root',
      kind: 'mainline',
      label: `任务主线 · ${prev.label}`,
      detail: prev.detail ?? undefined,
      children: [chain],
    }];
  }

  // F13/F14：人工处理（交接）段——接管受理后原地悬停**等接管理由**，机械臂
  // 未被人操控。纯机械空档（handoff_kind='latency'）不是阶段，节点名照实写。
  if (action.scheme === 'handoff') {
    const reasonWait = action.handoff_kind !== 'latency';
    return [{
      key: 'handoff',
      kind: 'handoff',
      label: reasonWait
        ? `人工处理阶段 · ${action.label}`
        : `接管交接空档 · ${action.label}`,
      detail: action.detail ?? undefined,
      dashed: true,
    }];
  }

  const manualNode: ActionTreeNode = {
    key: 'manual',
    kind: 'manual',
    label: `人工操控段 · ${action.label}`,
    detail: manualBits.join(' · ') || undefined,
    children: action.result === 'takeover_resumed_model'
      ? [{
          key: 'resumed',
          kind: 'resumed',
          label: '模型恢复段',
          detail: '取消接管后模型无缝恢复驱动（takeover_resumed_model）',
        }]
      : undefined,
  };

  // 挂在主线下的子链：无回滚分叉 = 人工段（→ 模型恢复段）；
  // 有分叉 = 分叉点 →（人工段 + 被放弃侧枝）。
  let chain: ActionTreeNode;
  if (!action.fork) {
    chain = manualNode;
  } else {
    const fork = action.fork;
    const pct = Math.round(fork.cursor_fraction * 100);
    const atRel = startedAtMs != null ? ` · @${fmtClock(msToRelSec(fork.at_ms, startedAtMs, Number.POSITIVE_INFINITY))}` : '';
    chain = {
      key: 'fork',
      kind: 'fork',
      label: `回滚分叉点 · 回退到 ${pct}%（${fork.cursor_index}/${fork.cursor_total}）`,
      detail: [
        `游标拨回 ${fork.cursor_index}/${fork.cursor_total}（${pct}%）${atRel}`,
        fork.scrub_samples != null ? `回放采样 ${fork.scrub_samples} 步` : null,
        fork.directions?.length ? `拨向 ${fork.directions.join(' → ')}` : null,
      ].filter((s): s is string => !!s).join(' · ') || undefined,
      children: [
        manualNode,
        {
          key: 'abandoned',
          kind: 'abandoned',
          label: '被放弃的原始轨迹侧枝',
          detail: '分叉点之后的原轨迹指令点已在运动波形上以虚线呈现（decision 作废，物理画面仍在）',
          dashed: true,
        },
      ],
    };
  }

  // F13：紧接着的人工处理（交接）段作为前置兄弟节点挂上——操作员点开人工操控段
  // 时能一眼看到「接管受理 → 等理由（人工处理）→ 真正操控」这条链路。
  const priorAction = actions[index - 1];
  const handoffNode: ActionTreeNode | null = (
    priorAction && priorAction.scheme === 'handoff' && priorAction.end_ms === action.start_ms
  )
    ? {
        key: 'handoff',
        kind: 'handoff',
        label: '人工处理阶段 · 等待接管交接',
        detail: priorAction.detail ?? undefined,
        dashed: true,
      }
    : null;
  const siblings = handoffNode ? [handoffNode, chain] : [chain];

  // 无前序模型段（manual 方案发射的全人工 run，或接管就是首个动作）：没有
  // 模型主线可指——直接以实际段为根（人工段 / 分叉点），不造「任务主线 ·
  // 模型执行」幻节点（全人工 run 凭空出现模型主线即失真）。
  const prev = precedingModelAction(actions, index);
  if (!prev) return siblings;

  const mainline: ActionTreeNode = {
    key: 'root',
    kind: 'mainline',
    label: `任务主线 · ${prev.label}`,
    detail: prev.detail ?? undefined,
    children: siblings,
  };
  return [mainline];
}

// ── 有效动作模式（F9/F10）：隐藏回退/回放调整/无动作空闲段的压缩时间轴 ───────

/** 被隐藏区间的闭开段（绝对墙钟毫秒，排序合并后）。[s, e) 内 = 需要跳过的
 *  非有效动作数据：回放调整段（scrub+交接悬停）+ 已执行·已否定的模型段 +
 *  无动作空闲区间（F10：模型推理延迟/弹窗输入等待/步间判定空档）。 */
export interface HiddenRange {
  start_ms: number;
  end_ms: number;
}

/** 同 session 已独立出「回放调整」段的 session_id 集合（F8 三分段：受理→
 *  回放调整→遥操投入，replay 段与 manual 段同挂一个 session_id）。 */
function replaySessionIds(timeline: ReplayTimeline): Set<string> {
  const ids = new Set<string>();
  for (const a of timeline.actions) {
    if (a.scheme === 'replay' && a.session_id) ids.add(a.session_id);
  }
  return ids;
}

/** manual 段可信的交接时长（**只认后端显式标注的「等接管理由」**）。
 *
 *  2026-09 现场指正（run-fbce6cfa87ef）：此前这里只按 `handoff_ms > 0` 判，
 *  而 handoff_ms = 受理→交权 = 运动环收手 + 厂商遥操拉起的机械空档——**直接
 *  接管也有**。于是「理由必填没开、接管回放没开」的 run 里，每个人工接管前
 *  都凭空长出一小段「人工处理」，连贯动作把它当非人工数据剪掉，段里压着的
 *  在飞 chunk 收手轨迹与视频截帧位置一起错位。
 *
 *  现在两道门：`handoff_kind === 'reason'`（后端按会话 awaiting_reason 判定，
 *  只有真的扣过理由门才标）＋ 同 session 无回放调整段（F8 三分段里悬停已在
 *  那边呈现，再切一遍就是从真实遥操段头切）。直接接管的机械空档后端不再
 *  下发 handoff 段，这里也永不认它。 */
function effectiveHandoffMs(a: ReplayAction, replaySessions: Set<string>): number {
  if (a.scheme !== 'manual') return 0;
  if (a.handoff_kind !== 'reason') return 0;
  const handoff = Math.max(0, a.handoff_ms ?? 0);
  if (handoff <= 0) return 0;
  return a.session_id && replaySessions.has(a.session_id) ? 0 : handoff;
}

/** 交接段是否属于「非人工数据」（连贯动作可剪）：只有真的等过理由的人工处理
 *  段才算。纯机械空档（handoff_kind='latency'）里机械臂在收手/等遥操拉起，
 *  画面是真实运动尾巴——剪掉就是「跳过了应该是正确运动轨迹的部分」。 */
function isHiddenHandoff(a: ReplayAction): boolean {
  return a.scheme === 'handoff' && a.handoff_kind !== 'latency';
}

/** 接管交接阶段（F13，2026-09-12 现场反馈）：把人工接管段里的**等待接管理由**
 *  部分拆成独立的 scheme='handoff' 段。
 *
 *  接管链路（server domains/takeover.py + launch/run_launch.py）：理由必填开着
 *  时按接管/实体键 → 机械臂**原地悬停**等接管理由（awaiting_reason，操作员在
 *  说/写理由，语音录音窗口就在这段里）→ 理由送达才真正交权。会话台账里的
 *  handoff_ms 正是这段「受理 → 交权」的时长（takeover_active.handoff_duration_ms）。
 *
 *  这段时间机械臂没被人操控，整段画成「人工接管」是失真的：它不是人工操控数据，
 *  而是**人工处理**（等语音/输入理由）。拆出来后与回放调整段同款呈现（青绿虚线框），
 *  并进隐藏区间——点「连贯动作」时被剪掉。
 *
 *  拆分只动 [start, start+handoff)：交接占满整段（拆分后人工段零宽）时原样保留，
 *  宁可不拆也不造零宽块。
 *
 *  2026-09 现场指正后：**当前后端已经自己出 handoff 段**（按会话 awaiting_reason
 *  判定，直接接管根本不出段），本函数只服务「后端把 handoff_ms 挂在人工段上」的
 *  旧形态，且必须由 handoff_kind='reason' 显式授权——不再凭 handoff_ms 猜阶段。 */
export function splitTakeoverHandoff(timeline: ReplayTimeline): ReplayTimeline {
  const replaySessions = replaySessionIds(timeline);
  const needs = timeline.actions.some(
    (a) => effectiveHandoffMs(a, replaySessions) > 0);
  if (!needs) return timeline;
  const actions: ReplayAction[] = [];
  let changed = false;
  for (const a of timeline.actions) {
    const handoff = effectiveHandoffMs(a, replaySessions);
    const cut = a.start_ms + handoff;
    if (handoff > 0 && cut < a.end_ms) {
      changed = true;
      actions.push({
        ...a,
        scheme: 'handoff',
        end_ms: cut,
        label: '人工处理',
        detail: `接管受理 → 交权之间原地悬停 ${fmtSpanMs(handoff)}（等接管理由），`
          + '机械臂未被人操控——不属于人工操控数据',
        handoff_ms: null,
        handoff_kind: 'reason',
        fork: null,
        cycles: null,
        samples: null,
        sample_total: null,
      });
      actions.push({ ...a, start_ms: cut, handoff_ms: null, fork: null });
    } else {
      actions.push(a);
    }
  }
  // 一段都没拆（交接占满整段）：原样返回同一引用，调用方按「无交接」处理。
  return changed ? { ...timeline, actions } : timeline;
}

/** 时间线的隐藏区间：回放调整段 + 人工处理（等理由）交接段 + rolled_back 块（模型/人工皆可） + 无动作空闲区间
 *  （统一裁剪到呈现边界内、重叠相接合并，供压缩映射与「本包是否有可隐藏
 *  内容」判断共用）。
 *
 *  纪律（2026-09 现场指正）：**只有真的等过理由的人工处理段**才进隐藏集。
 *  直接接管的受理→交权机械空档（handoff_kind='latency'）里机械臂正在收手 /
 *  等遥操拉起，那是真实运动尾巴——剪掉就是「跳过了应该是正确运动轨迹的
 *  部分」。后端当前根本不出这种段；这里的判据是防回归的第二道门。 */
export function hiddenRanges(timeline: ReplayTimeline | null): HiddenRange[] {
  if (!timeline || timeline.started_at_unix_ms == null) return [];
  const lo = timeline.started_at_unix_ms;
  const hi = timeline.ended_at_unix_ms ?? Number.POSITIVE_INFINITY;
  // The action track is authoritative for robot motion.  An idle range is only
  // a gap fallback; old recordings can contain a broad idle range spanning a
  // manually controlled action (for example the final terminate-during-replay
  // handoff).  Do not let that fallback erase a real manual Action block from
  // the coherent-motion view.
  // 人工保护段 = 真实操控部分（交接阶段不算：那段时间机械臂原地悬停，正是要被
  // 剪掉的人工处理）。拆过段的 manual 已把 start 移到交接之后（handoff_ms=null）。
  // 交接时长经 effectiveHandoffMs 过滤：三分段人工段上旧档错位的 handoff_ms
  // 不采信，否则保护区间从错误的段中点开始、甚至整段失去保护被空闲包络吞掉。
  const replaySessions = replaySessionIds(timeline);
  const manualActions = timeline.actions
    .filter((a) => a.scheme === 'manual' && a.end_ms > a.start_ms)
    .map((a) => ({
      start_ms: Math.min(
        a.end_ms, a.start_ms + effectiveHandoffMs(a, replaySessions)),
      end_ms: a.end_ms,
    }));
  const idlePieces = (idle: HiddenRange): HiddenRange[] => {
    let pieces: HiddenRange[] = [idle];
    for (const manual of manualActions) {
      const next: HiddenRange[] = [];
      for (const piece of pieces) {
        if (manual.end_ms <= piece.start_ms || manual.start_ms >= piece.end_ms) {
          next.push(piece);
          continue;
        }
        if (piece.start_ms < manual.start_ms) {
          next.push({ start_ms: piece.start_ms, end_ms: manual.start_ms });
        }
        if (manual.end_ms < piece.end_ms) {
          next.push({ start_ms: manual.end_ms, end_ms: piece.end_ms });
        }
      }
      pieces = next;
      if (!pieces.length) break;
    }
    return pieces;
  };
  // 交接阶段（F13）：未拆段的原始时间线按 handoff_ms 现算，拆过的直接取段。
  // 未拆段同样走 effectiveHandoffMs——旧档三分段人工段的错位 handoff_ms 若照
  // 原值现算，span 从遥操段头起算覆盖真实操控，handoff ≥ 段长时整段成隐藏区。
  // 纯机械空档（handoff_kind='latency'）一律不进隐藏集（见 isHiddenHandoff）。
  const handoffSpans = timeline.actions
    .flatMap((a) => {
      if (a.scheme === 'handoff') {
        return isHiddenHandoff(a)
          ? [{ start_ms: a.start_ms, end_ms: a.end_ms }]
          : [];
      }
      const handoff = effectiveHandoffMs(a, replaySessions);
      return handoff > 0
        ? [{ start_ms: a.start_ms, end_ms: Math.min(a.end_ms, a.start_ms + handoff) }]
        : [];
    });
  // A record_skip window has no video media at all.  Treat it as a physical
  // zero-width interval in the coherent replay view, just like the other
  // hidden ranges.  The audit view can still be restored with the mode toggle,
  // while the default replay never presents a blank pause/wait segment.
  const recordedVideoCuts = (timeline.video_skip?.ranges ?? [])
    .map((r) => ({ start_ms: r.start_ms, end_ms: r.end_ms }));
  const clipped = [
    ...timeline.actions
      .filter((a) => a.scheme === 'replay'
        || isHiddenHandoff(a)
        || (a.rolled_back && a.scheme !== 'handoff'))
      .map((a) => ({ start_ms: a.start_ms, end_ms: a.end_ms })),
    ...handoffSpans,
    ...(timeline.idle_ranges ?? []).flatMap(idlePieces),
    ...recordedVideoCuts,
  ]
    .map((r) => ({
      start_ms: Math.max(lo, r.start_ms),
      end_ms: Math.min(hi, r.end_ms),
    }))
    .filter((r) => r.end_ms > r.start_ms)
    .sort((x, y) => x.start_ms - y.start_ms);
  const merged: HiddenRange[] = [];
  for (const r of clipped) {
    const last = merged[merged.length - 1];
    if (last && r.start_ms <= last.end_ms) {
      last.end_ms = Math.max(last.end_ms, r.end_ms);
    } else {
      merged.push({ ...r });
    }
  }
  return merged;
}

/** 连贯动作模式的**直接跳过**档（2026-09-12 二版，按操作员反馈定稿）。

 *  一版（同日早些时候）：隐藏段不删，按自适应倍速**播**过去——播放头连续，时间轴
 *  上留一条「快进带」。操作员反馈：不要快进，要「直接剪掉、接着演」。
 *  二版：隐藏段（回退/回放调整/已否定/无动作空闲）在压缩坐标里**零宽**——播放头
 *  跨过去就是一次硬切；视频侧由 SkipPump 用 A/B 双元素**预滚**实现无感跳过
 *  （切点前把下一段缓冲到就绪，切点整拍换槽；网络慢时宁可停一拍等预缓冲，也不
 *  原地 seek——原地 seek 才是「因为跳过而卡住」的来源）。
 *
 *  时间轴上每处剪切留一条像素宽的标记（零宽在页面上不可见），点它 = 从剪切后看。 */
export interface TimelineMask {
  ranges: HiddenRange[];
  /** 隐藏段总时长（毫秒）——「一共剪掉了多少」。 */
  cutTotalMs: number;
  compactTotalMs: number;
  toCompactMs(wallMs: number): number;
  toWallMs(compactMs: number): number;
  /** 墙钟此刻落在哪个隐藏段（不在任何段内 = null）——tick 据此触发换槽跳过。 */
  rangeAt(wallMs: number): HiddenRange | null;
  /** 墙钟之后（严格晚于此刻）最近的一段隐藏区间（没有 = null）——预滚目标。 */
  nextRangeAfter(wallMs: number): HiddenRange | null;
}

export function buildTimelineMask(
  ranges: HiddenRange[],
  startedMs: number,
  endedMs: number,
): TimelineMask {
  const cutTotalMs = ranges.reduce(
    (acc, r) => acc + Math.max(0, r.end_ms - r.start_ms), 0);
  return {
    ranges,
    cutTotalMs,
    compactTotalMs: Math.max(0, (endedMs - startedMs) - cutTotalMs),
    /** 隐藏段内部一律压到该段左缘（切点）——段内在压缩坐标里不存在。 */
    toCompactMs(wallMs: number): number {
      let removed = 0;
      for (let i = 0; i < ranges.length; i += 1) {
        const r = ranges[i]!;
        if (wallMs < r.start_ms) break;
        if (wallMs < r.end_ms) return Math.max(startedMs, r.start_ms - removed);
        removed += r.end_ms - r.start_ms;
      }
      return Math.max(startedMs, wallMs - removed);
    },
    /** 压缩坐标踩在切点上（或其后）一律落到切点**之后**：点剪切标记 = 从剪切后
     *  的内容接着看（连贯动作的语义就是不看被剪掉的那段）。 */
    toWallMs(compactMs: number): number {
      let removed = 0;
      for (let i = 0; i < ranges.length; i += 1) {
        const r = ranges[i]!;
        if (compactMs < r.start_ms - removed) break;
        removed += r.end_ms - r.start_ms;
      }
      return compactMs + removed;
    },
    rangeAt(wallMs: number): HiddenRange | null {
      for (let i = 0; i < ranges.length; i += 1) {
        const r = ranges[i]!;
        if (wallMs < r.start_ms) break;
        if (wallMs < r.end_ms) return r;
      }
      return null;
    },
    nextRangeAfter(wallMs: number): HiddenRange | null {
      for (let i = 0; i < ranges.length; i += 1) {
        const r = ranges[i]!;
        if (r.start_ms > wallMs) return r;
      }
      return null;
    },
  };
}

/** 有效动作模式视图：整表压缩——隐藏段从所有轨道抽掉，保留轨道的时刻
 *  平移到压缩坐标；视频/锚点不动（播放侧负责跨段跳帧）。无隐藏段原样返回。
 *  压缩模式下所有时间读数都是「有效动作坐标」，真实墙钟由审计模式呈现。 */
export function compactReplayTimeline(t: ReplayTimeline): ReplayTimeline {
  const started = t.started_at_unix_ms;
  if (started == null) return t;
  const ranges = hiddenRanges(t);
  if (!ranges.length) return t;
  const mask = buildTimelineMask(
    ranges, started,
    t.ended_at_unix_ms ?? started + (t.duration_s ?? 0) * 1000);
  const inHidden = (atMs: number): boolean =>
    ranges.some((r) => atMs >= r.start_ms && atMs < r.end_ms);
  const overlapsHidden = (startMs: number, endMs: number): boolean =>
    ranges.some((r) => startMs < r.end_ms && endMs > r.start_ms);
  const instructions = t.instructions
    .map((i) => ({
      ...i,
      start_ms: mask.toCompactMs(i.start_ms),
      end_ms: mask.toCompactMs(i.end_ms),
    }))
    // 整段藏进隐藏区的步压缩成零宽——直接收掉（未执行零宽是另一种语义，
    // 这里不混淆呈现）。
    .filter((i) => i.end_ms > i.start_ms);
  const actions = t.actions
    .filter((a) => !(a.scheme === 'replay'
      || isHiddenHandoff(a)
      || (a.rolled_back && a.scheme !== 'handoff')))
    .map((a) => ({
      ...a,
      start_ms: mask.toCompactMs(a.start_ms),
      end_ms: mask.toCompactMs(a.end_ms),
    }))
    .filter((a) => a.end_ms > a.start_ms);
  // Instruction change markers are never dropped by clipping: a change that
  // happened inside a pause/removed window collapses to the cut point and keeps
  // its original old/new text.  This is audit evidence, not a media segment.
  const mapTime = (value: number | null | undefined): number | null =>
    value == null ? null : mask.toCompactMs(value);
  const instructionChanges = (t.instruction_changes ?? []).map((change) => ({
    ...change,
    requested_ms: mapTime(change.requested_ms),
    applied_ms: mapTime(change.applied_ms),
    effective_ms: mapTime(change.effective_ms),
    effective_end_ms: mapTime(change.effective_end_ms),
    events: change.events.map((event) => ({
      ...event, at_ms: mapTime(event.at_ms),
    })),
    race: change.race
      ? {
          ...change.race,
          at_ms: mapTime(change.race.at_ms),
          physical_ms: mapTime(change.race.physical_ms),
          physical_end_ms: mapTime(change.race.physical_end_ms),
        }
      : change.race,
  }));
  const instructionEffective = (t.instruction_effective ?? []).map((segment) => ({
    ...segment,
    start_ms: mask.toCompactMs(segment.start_ms),
    end_ms: mask.toCompactMs(segment.end_ms),
  }));
  const watchers = t.watchers
    .filter((w) => !inHidden(w.at_ms))
    .map((w) => ({ ...w, at_ms: mask.toCompactMs(w.at_ms) }));
  // F12 邮件点与判定点同款：落在隐藏时段的邮件收掉，其余平移到压缩坐标
  // （信件本身仍在，Mails 轨道只是「这一秒发/收了什么」的定位面）。旧后端
  // 不发该键（前端先上）→ 空轨，不是错误。
  const mails = (t.mails ?? [])
    .filter((m) => !inHidden(m.at_ms))
    .map((m) => ({ ...m, at_ms: mask.toCompactMs(m.at_ms) }));
  // 窗口与隐藏区相交 → 整窗收掉（录音内容本就在被隐藏时段里）；其余轨道
  // 点/窗口边界平移到压缩坐标。
  const voice: ReplayVoiceItem[] = [];
  for (const item of t.voice) {
    if (item.kind === 'window') {
      if (!overlapsHidden(item.start_ms, item.end_ms)) {
        voice.push({
          ...item,
          start_ms: mask.toCompactMs(item.start_ms),
          end_ms: mask.toCompactMs(item.end_ms),
        });
      }
    } else if (!inHidden(item.at_ms)) {
      voice.push({ ...item, at_ms: mask.toCompactMs(item.at_ms) });
    }
  }
  const frameSamples = t.frame_samples
    .filter((f) => !inHidden(f.at_ms))
    .map((f) => ({ ...f, at_ms: mask.toCompactMs(f.at_ms) }));
  const motion = t.motion
    ? {
        total: t.motion.total,
        points: t.motion.points
          .filter((p) => !inHidden(p.at_ms))
          .map((p) => ({ ...p, at_ms: mask.toCompactMs(p.at_ms) })),
      }
    : null;
  return {
    ...t,
    duration_s: Math.round(mask.compactTotalMs) / 1000,
    ended_at_unix_ms: started + mask.compactTotalMs,
    instructions,
    instruction_changes: instructionChanges,
    instruction_effective: instructionEffective,
    actions,
    watchers,
    voice,
    frame_samples: frameSamples,
    motion,
    mails,
    samples: frameSamples.length,
    takeover_samples: actions.reduce(
      (acc, a) => acc + (a.samples?.length ?? 0), 0),
  };
}

// ── 帧级导航（F6）：帧表上的最近邻定位与逐帧步进 ─────────────────────────────

/** 绝对毫秒 → 帧表最近邻下标（二分；空表 -1）。帧表按 at_ms 升序（wire 保证）。 */
export function nearestFrameIndex(frames: ReplayFrameSample[], atMs: number): number {
  if (!frames.length) return -1;
  let lo = 0;
  let hi = frames.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (frames[mid]!.at_ms < atMs) lo = mid + 1;
    else hi = mid;
  }
  // lo = 首个 ≥ atMs；候选只剩 lo 与 lo-1，取 |Δ| 较小者。
  if (lo > 0 && Math.abs(frames[lo - 1]!.at_ms - atMs) <= Math.abs(frames[lo]!.at_ms - atMs)) {
    return lo - 1;
  }
  return lo;
}

/** 逐帧步进：从当前时刻（绝对毫秒）向 delta 方向走一帧。
 *  与最近邻的下标关系：站在帧上 = 移动 ±1；站在两帧之间 = 向该方向取下一帧。
 *  越界（首帧再向前 / 末帧再向后）返回 null（调用方保持原位）。 */
export function stepFrame(
  frames: ReplayFrameSample[],
  currentMs: number,
  delta: 1 | -1,
): ReplayFrameSample | null {
  if (!frames.length) return null;
  const idx = nearestFrameIndex(frames, currentMs);
  let next = idx;
  if (delta > 0) {
    // 已在（或越过）当前最近帧：前进到下一帧；帧上往前一步 = 下一帧。
    next = frames[idx]!.at_ms <= currentMs ? idx + 1 : idx;
  } else {
    next = frames[idx]!.at_ms < currentMs ? idx : idx - 1;
  }
  if (next < 0 || next >= frames.length) return null;
  return frames[next]!;
}

// ── 帧样本轨 / 语音轨的疏密布局（F6） ────────────────────────────────────────

/** 帧样本轨的刻度节点：密集段（minGapPx 内多帧）收成「帧束」，稀疏段逐帧
 *  独立刻度。束的 hover 文案给帧号范围与时间范围，点击 seek 到束首帧。 */
export interface FrameTickNode {
  /** 束内首帧下标（点击 seek 的落点）。 */
  index: number;
  at_ms: number;
  left: number;
  /** 束内帧数（1 = 独立刻度）。 */
  count: number;
  /** 束内末帧下标（独立刻度 = index）。 */
  lastIndex: number;
}

/** 帧表 → 帧样本轨布局（纯函数，与 layoutWatcherPoints 同款像素贪心）。
 *  minGapPx 内的连续帧收成一束：10Hz 采样在 800px 轨道上相邻 ~1.3px，
 *  逐帧画竖线就是一条实心带——收束后束宽可视、束内帧号可读。 */
export function layoutFrameTicks(
  frames: ReplayFrameSample[],
  startMs: number,
  durationMs: number,
  widthPx: number,
  minGapPx = 6,
): FrameTickNode[] {
  if (!frames.length || durationMs <= 0 || widthPx <= 0) return []; // 无坐标系 → 不画
  const pxOf = (ms: number): number => msToPercent(ms, startMs, durationMs) / 100 * widthPx;
  const out: FrameTickNode[] = [];
  let bucketStart = 0;
  const flush = (endExclusive: number): void => {
    if (bucketStart >= endExclusive) return;
    out.push({
      index: bucketStart,
      at_ms: frames[bucketStart]!.at_ms,
      left: msToPercent(frames[bucketStart]!.at_ms, startMs, durationMs),
      count: endExclusive - bucketStart,
      lastIndex: endExclusive - 1,
    });
    bucketStart = endExclusive;
  };
  for (let i = 1; i < frames.length; i += 1) {
    const gap = pxOf(frames[i]!.at_ms) - pxOf(frames[bucketStart]!.at_ms);
    if (gap >= minGapPx) {
      flush(i);
    }
  }
  flush(frames.length);
  return out;
}

/** 帧样本轨的覆盖带：时刻连载的采样段连成底带，采样真洞（间隔超阈值）
 *  断开——30fps 视频帧理论上基本均匀，均匀段应「看起来连续」，洞被诚实
 *  暴露而不是混在刻度的视觉空隙里。洞阈值 = max(4×采样间隔中位数, 150ms)
 *  （4× 吸收采集抖动，150ms 下限防 30Hz 高速档灵敏感断）。 */
export interface FrameBand { left: number; width: number }

export function layoutFrameBands(
  frames: ReplayFrameSample[],
  startMs: number,
  durationMs: number,
): FrameBand[] {
  const endMs = startMs + durationMs;
  const pts = frames.filter((f) => f.at_ms >= startMs && f.at_ms <= endMs);
  if (!pts.length || durationMs <= 0) return [];
  const deltas: number[] = [];
  for (let i = 1; i < pts.length; i += 1) deltas.push(pts[i]!.at_ms - pts[i - 1]!.at_ms);
  const median = deltas.length
    ? [...deltas].sort((a, b) => a - b)[Math.floor(deltas.length / 2)]!
    : 0;
  const holeMs = Math.max(median * 4, 150);
  const bands: FrameBand[] = [];
  let segStart = pts[0]!.at_ms;
  let prev = segStart;
  const push = (segEnd: number): void => {
    const left = msToPercent(segStart, startMs, durationMs);
    const right = msToPercent(segEnd, startMs, durationMs);
    bands.push({ left, width: Math.max(0.4, right - left) });
  };
  for (let i = 1; i < pts.length; i += 1) {
    const gap = pts[i]!.at_ms - prev;
    if (gap > holeMs) {
      push(prev);
      segStart = pts[i]!.at_ms;
    }
    prev = pts[i]!.at_ms;
  }
  push(prev);
  return bands;
}

// ── 运动波形轨（F7）：波形条 / 多通道详情图 / 基座系轨迹投影 ──────────────────

/** 每个点一条曲线段需要至少两个点；单点段画竖点也看不清，返回空串隐藏。 */
function _pathOrEmpty(d: string, count: number): string {
  return count >= 2 ? d : '';
}

/** 每轴（x/y/z）在全段的取值范围：左右臂共享同一范围——两臂并看时有公共纵比，
 *  且缩放/移动可视窗口时纵轴不跳变（窗口内重算会让同一段数据忽大忽小）。 */
export function motionAxisBounds(points: ReplayMotionPoint[]): Array<[number, number]> | null {
  if (!points.length) return null;
  const bounds: Array<[number, number]> = [
    [Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY],
    [Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY],
    [Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY],
  ];
  let seen = false;
  for (const p of points) {
    for (const xyz of [p.left_xyz, p.right_xyz]) {
      if (!xyz) continue;
      seen = true;
      for (let a = 0; a < 3; a += 1) {
        const v = xyz[a]!;
        if (!Number.isFinite(v)) continue;
        if (v < bounds[a]![0]) bounds[a]![0] = v;
        if (v > bounds[a]![1]) bounds[a]![1] = v;
      }
    }
  }
  return seen ? bounds : null;
}

export interface MotionStripPath {
  arm: 'left' | 'right';
  axis: 0 | 1 | 2;
  /** SVG path（viewBox 0..1 × 0..1；x = 时刻归一，y = 值归一）。 */
  d: string;
  /** 子段点来源：branch = 回滚侧枝（虚线渲染）；缺省 = 主线连续样式。
   *  F8 起折线按 src 连续段切分，同臂同轴可能多出数条子段。 */
  src?: 'model' | 'manual' | 'branch';
}

/** 运动波形轨 → 折线族（纯函数，时间轴波形条与详情多通道大图共用）：
 *  窗口 [winStartMs, winStart+winDur] 内每臂每轴一条 L 折线，y 按 motionAxisBounds
 *  全程范围归一。窗口外邻点参与连线（边沿曲线不被窗口切开——缩放到窗口边界
 *  处仍读得出曲线延伸至窗外）。窗内点不足两点的曲线返回空串（模板隐藏）。 */
export function motionStripPaths(
  points: ReplayMotionPoint[],
  winStartMs: number,
  winDurMs: number,
  bounds: Array<[number, number]> | null,
): MotionStripPath[] {
  const out: MotionStripPath[] = [];
  if (!bounds || winDurMs <= 0 || !points.length) return out;
  const winEndMs = winStartMs + winDurMs;
  // 窗口范围 + 两侧各一个邻点（二分找窗内段，lo-1/hi+1 是悬挂点）。
  let lo = 0;
  while (lo < points.length && points[lo]!.at_ms < winStartMs) lo += 1;
  let hi = points.length - 1;
  while (hi >= 0 && points[hi]!.at_ms > winEndMs) hi -= 1;
  const from = Math.max(0, lo - 1);
  const to = Math.min(points.length - 1, hi + 1);
  for (const arm of ['left', 'right'] as const) {
    for (const axis of [0, 1, 2] as const) {
      const [vMin, vMax] = bounds[axis]!;
      const vSpan = vMax - vMin || 1;
      // F8：按 src 连续段切分——回滚侧枝点物理上发过但决策作废，与主线
      // 同图但换虚线样式；子段起点回填上一真实点，跨段连线视觉连续。
      let d = '';
      let count = 0;
      let currentSrc: string | null = null;
      let lastX = '';
      let lastY = '';
      for (let i = from; i <= to; i += 1) {
        const p = points[i]!;
        const xyz = arm === 'left' ? p.left_xyz : p.right_xyz;
        if (!xyz) continue;
        const v = xyz[axis];
        if (v == null || !Number.isFinite(v)) continue;
        const src = p.src ?? 'model';
        const x = clamp01((p.at_ms - winStartMs) / winDurMs);
        const y = 1 - clamp01((v - vMin) / vSpan) * 0.9 - 0.05; // 上下各 5% 留白
        if (currentSrc !== null && src !== currentSrc) {
          out.push({
            arm, axis,
            d: _pathOrEmpty(d, count),
            src: currentSrc as MotionStripPath['src'],
          });
          d = lastX !== '' ? `M${lastX} ${lastY}` : '';
          count = lastX !== '' ? 1 : 0;
        }
        d += `${count === 0 ? 'M' : 'L'}${x.toFixed(4)} ${y.toFixed(4)}`;
        count += 1;
        currentSrc = src;
        lastX = x.toFixed(4);
        lastY = y.toFixed(4);
      }
      if (currentSrc !== null) {
        out.push({
          arm, axis,
          d: _pathOrEmpty(d, count),
          src: currentSrc as MotionStripPath['src'],
        });
      }
    }
  }
  return out;
}

/** 绝对毫秒 → 运动轨迹最近邻点（二分；空表 null）。点列按 at_ms 升序（wire 保证）。 */
export function nearestMotionPoint(
  points: ReplayMotionPoint[],
  atMs: number,
): ReplayMotionPoint | null {
  if (!points.length) return null;
  let lo = 0;
  let hi = points.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid]!.at_ms < atMs) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(points[lo - 1]!.at_ms - atMs) <= Math.abs(points[lo]!.at_ms - atMs)) {
    return points[lo - 1]!;
  }
  return points[lo]!;
}

export interface MotionPathPlot {
  /** 轨迹折线（viewBox 0..1 方形坐标，横轴=axisA，纵轴=axisB，等比缩放）。 */
  d: string;
  /** 轨迹起点 / 终点（等比坐标）；无有效点时为 null。 */
  start: { x: number; y: number } | null;
  end: { x: number; y: number } | null;
  /** 播放头最近邻点的投影位置（等比坐标）；无播放头锚时为 null。 */
  play: { x: number; y: number } | null;
  /** 横/纵轴的数据范围（米），给坐标轴标签用。 */
  aMin: number;
  aMax: number;
  bMin: number;
  bMax: number;
  /** 在投影里的横轴实际张幅占比（等比缩放后 <1 说明该方向没走满视图）。 */
  aSpanUsed: number;
  bSpanUsed: number;
}

/** 末端轨迹的基座坐标系平面投影（俯视 XY / 侧视 XZ 等）：等比方格归一——
 *  机器人轨迹的米级比例不失真（各轴独立归一会把「走了多远」压平）。
 *  playMs 为播放头锚（绝对毫秒），null = 不画播放头亮点。 */
export function motionPathPlot(
  points: ReplayMotionPoint[],
  arm: 'left' | 'right',
  axisA: 0 | 1 | 2,
  axisB: 0 | 1 | 2,
  playMs: number | null,
): MotionPathPlot | null {
  const samples = points
    .map((p) => ({ at_ms: p.at_ms, xyz: arm === 'left' ? p.left_xyz : p.right_xyz }))
    .filter((s): s is { at_ms: number; xyz: number[] } =>
      s.xyz != null && Number.isFinite(s.xyz[axisA]!) && Number.isFinite(s.xyz[axisB]!));
  if (samples.length < 2) return null;
  let aMin = Infinity; let aMax = -Infinity; let bMin = Infinity; let bMax = -Infinity;
  for (const s of samples) {
    aMin = Math.min(aMin, s.xyz[axisA]!); aMax = Math.max(aMax, s.xyz[axisA]!);
    bMin = Math.min(bMin, s.xyz[axisB]!); bMax = Math.max(bMax, s.xyz[axisB]!);
  }
  const aSpan = aMax - aMin;
  const bSpan = bMax - bMin;
  const span = Math.max(aSpan, bSpan, 1e-6);
  // 方形视图内被实际占据的方向居中留白。
  const aOff = (span - aSpan) / 2;
  const bOff = (span - bSpan) / 2;
  const proj = (s: { xyz: number[] }): { x: number; y: number } => ({
    x: (s.xyz[axisA]! - aMin + aOff) / span,
    y: 1 - (s.xyz[axisB]! - bMin + bOff) / span, // 纵轴翻转：数据向上 = 视图向上
  });
  const d = samples
    .map((s, i) => {
      const { x, y } = proj(s);
      return `${i === 0 ? 'M' : 'L'}${x.toFixed(4)} ${y.toFixed(4)}`;
    })
    .join(' ');
  let play: { x: number; y: number } | null = null;
  if (playMs != null) {
    // 已按 at_ms 升序（wire 保证）——直接二分最近邻。
    let i = 0;
    let j = samples.length - 1;
    while (i < j) {
      const mid = (i + j) >> 1;
      if (samples[mid]!.at_ms < playMs) i = mid + 1;
      else j = mid;
    }
    if (i > 0 && Math.abs(samples[i - 1]!.at_ms - playMs) <= Math.abs(samples[i]!.at_ms - playMs)) {
      i -= 1;
    }
    play = proj(samples[i]!);
  }
  return {
    d,
    start: proj(samples[0]!),
    end: proj(samples[samples.length - 1]!),
    play,
    aMin, aMax, bMin, bMax,
    aSpanUsed: aSpan / span,
    bSpanUsed: bSpan / span,
  };
}

/** 米 → 人读（"0.412 m" / "3.2 mm"）。 */
export function fmtMeters(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—';
  if (Math.abs(v) < 0.002) return `${(v * 1000).toFixed(1)} mm`;
  return `${v.toFixed(3)} m`;
}

// ── 画面轨迹叠加（F8）：基座系末端点 → face 相机像素 ───────────────────────────
// 数据链：settings.trajectory_overlay（POST /settings 服务端清洗）→ GET /settings
// 展示层透出（刻意不随 /run 合并——显示偏好不是运行参数）。矩阵约定：存
// camera_from_neutral（基座系 → face/head 相机系），末端点乘完即针孔投影。

/** 画面轨迹标定（与 api.ts TrajectoryOverlayCalib 同形；本文件是 api 的类型源，
 *  反向 import 会环——同形镜像 + parse 运行期校验对齐）。 */
export interface TrajectoryOverlayCalib {
  /** 行主序 4×4：基座系末端点 → face 相机系。 */
  camera_from_neutral: number[];
  fx: number;
  fy: number;
  cx: number;
  cy: number;
  width: number;
  height: number;
  calibrated_at?: string | null;
  note?: string | null;
}

/** wire 值（GET /settings）→ 合法标定对象；缺字段/非法值 → null（按未标定处理，
 *  开关禁用——带病标定上线比未标定更糟，与服务端清洗同哲学）。 */
export function parseTrajectoryOverlay(value: unknown): TrajectoryOverlayCalib | null {
  if (!value || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  const m = v.camera_from_neutral;
  if (!Array.isArray(m) || m.length !== 16 || !m.every((x) => Number.isFinite(x))) return null;
  const nums = ['fx', 'fy', 'cx', 'cy', 'width', 'height']
    .map((k) => Number(v[k]));
  if (!nums.every((x) => Number.isFinite(x))) return null;
  const [fx, fy, cx, cy, width, height] = nums as [number, number, number, number, number, number];
  if (fx <= 0 || fy <= 0 || width < 16 || height < 16) return null;
  return {
    camera_from_neutral: (m as number[]).map(Number),
    fx, fy, cx, cy, width, height,
    calibrated_at: typeof v.calibrated_at === 'string' ? v.calibrated_at : null,
    note: typeof v.note === 'string' ? v.note : null,
  };
}

/** 相机近裁剪面（米）：相机背后/贴面的点不投影（针孔在 zc≤0 处发散）。 */
const NEAR_Z_M = 0.02;

/** 基座系 xyz → face 像素（针孔）；相机背后/贴面/非有限 → null。 */
export function projectPointToImage(
  calib: TrajectoryOverlayCalib,
  xyz: number[],
): { x: number; y: number } | null {
  const m = calib.camera_from_neutral;
  const [x, y, z] = xyz;
  if (x == null || y == null || z == null
    || !Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) {
    return null;
  }
  const xc = m[0]! * x + m[1]! * y + m[2]! * z + m[3]!;
  const yc = m[4]! * x + m[5]! * y + m[6]! * z + m[7]!;
  const zc = m[8]! * x + m[9]! * y + m[10]! * z + m[11]!;
  if (!Number.isFinite(zc) || zc <= NEAR_Z_M) return null;
  const px = (calib.fx * xc) / zc + calib.cx;
  const py = (calib.fy * yc) / zc + calib.cy;
  if (!Number.isFinite(px) || !Number.isFinite(py)) return null;
  return { x: px, y: py };
}

export interface MotionImageOverlay {
  /** 全程轨迹（鬼影底纹）：相机背后点断段（M 换笔，不把穿帮的两点连起来）。 */
  ghost: string;
  /** playMs 之前的轨迹（亮线）。 */
  live: string;
  /** 播放头所在的最近 valid 点（≤ playMs）；无 → null。 */
  play: { x: number; y: number } | null;
}

/** 运动点列 → face 画面轨迹投影（纯函数，回放 face 视图「轨迹」开关消费）。
 *  ghost 用全量点、live 截止 playMs——播放走过的地方从鬼影里「点亮」出来，
 *  与视频画面严格同一时间轴。 */
export function motionImageOverlay(
  points: ReplayMotionPoint[],
  calib: TrajectoryOverlayCalib,
  arm: 'left' | 'right',
  playMs: number,
): MotionImageOverlay | null {
  const projected: Array<{ at_ms: number; x: number; y: number } | null> = points.map((p) => {
    const xyz = arm === 'left' ? p.left_xyz : p.right_xyz;
    const px = xyz ? projectPointToImage(calib, xyz) : null;
    return px ? { at_ms: p.at_ms, x: px.x, y: px.y } : null;
  });
  if (!projected.some((p) => p !== null)) return null;

  const pathOf = (items: typeof projected): string => {
    let d = '';
    let pen = false; // 断段后另起一笔（相机背后点不把两侧连起来）
    for (const it of items) {
      if (!it) { pen = false; continue; }
      d += `${pen ? 'L' : 'M'}${it.x.toFixed(1)} ${it.y.toFixed(1)}`;
      pen = true;
    }
    return d;
  };

  const liveItems = projected.map((p) => (p && p.at_ms <= playMs ? p : null));
  let play: { x: number; y: number } | null = null;
  for (let i = liveItems.length - 1; i >= 0; i -= 1) {
    if (liveItems[i]) { play = { x: liveItems[i]!.x, y: liveItems[i]!.y }; break; }
  }
  return { ghost: pathOf(projected), live: pathOf(liveItems), play };
}
