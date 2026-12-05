/**
 * Pure parsing/classification for watcher stdout lines (JSON per line, with occasional
 * prose). Rendering decisions like colors stay here so every stream view agrees.
 *
 * The watcher's event vocabulary (watcher.py):
 *   watcher_start                        session opened
 *   capture_error                        a camera grab failed (retryable)
 *   judge_shed{reason}                   a judge pass was skipped (concurrency_cap|no_snapshot)
 *   watcher_judge{seq,elapsed_s,infer_s,state,reason,triggered_ts_unix_ms}   one VLM verdict
 *                                                  (ts = the dispatch tick, not drain time)
 *   watcher_candidate{seq,state,count,need,window_n}   滑窗投票候选（老日志: streak,need）
 *   watcher_streak_reset                 candidate streak broke（旧连击语义，新滑窗不再产生）
 *   watcher_stop{seq,state,count,need,window_n,reason,enforced}   confirmed terminal verdict:
 *                                                  enforced=true  → TERMINAL, the watcher stopped the VLA
 *                                                  enforced=false → judge-only run (enforce_stop off):
 *                                                  the verdict is recorded, the VLA keeps running to
 *                                                  its cycle budget; watcher_exit closes the run
 *   §4.2 指令清单 / mistake / 纠错 lanes:
 *   watcher_step_advance{completed_step,step,total,instruction}   子步 complete 确认 → 推进
 *   watcher_mistake{step,reason,note}             确认做错（可纠偏）；纠错关/无运动通道时只记录
 *   watcher_correction_start{step,episode,mistake_reason}
 *   watcher_correction_apply{step,episode,instruction,budget_cycles}   纠偏指令已注入计划
 *   watcher_correction_done{step,episode,resolved,note}   overlay 收口（回轨/预算兜底）
 *   watcher_correction_failed{note}               K3 纠偏生成失败（不注入，继续判定）
 *   mid_summary / long_summary{summary}  memory sink writes (summary truncated upstream)
 *   mid_summary_error / long_summary_error
 *   watcher_mail{verdict,success,status} final task_result mail spooled
 *   watcher_paused / watcher_resumed     /pause+suspend latch flips (capture continues)
 *   watcher_votes_reset{reason}          接管交回沿：滑窗/穿越锁存/升级锁存全清
 *   watcher_takeover{state,judge_suppressed}   接管进入沿（state=enter）
 *   watcher_exit                         watcher process exiting
 * The VLA loop's own phases also reach here (both streams feed these parsers):
 *   paused_enter{cycle} / paused_exit{cycle,held_s}      /pause hold at a cycle boundary
 * Lines that are not JSON (VLA stderr noise etc.) become type 'raw'.
 */

export type JudgeState = 'complete' | 'ongoing' | 'incomplete' | 'error' | string;

export interface WatcherEvent {
  /** Event phase (watcher_*, mid_summary, ...) or 'raw' for non-JSON lines. */
  type: string;
  source?: string;
  observed_at?: number;
  observed_from?: number;
  produced_at?: number;
  started_at?: number;
  observation_age_s?: number;
  result_interval_s?: number;
  memory_scope?: string;
  source_seq?: number;
  prompt_version?: string;
  model?: string;
  reasoning_effort?: string;
  request_id?: string;
  input_request_id?: string;
  task_id?: string;
  runtime_revision?: number;
  watcher_instance?: string;
  /** Original model response, separate from raw stdout text. */
  response?: Record<string, unknown>;
  inputs?: WatcherInputs;
  goal_id?: string;
  change?: { completed_goal_ids: string[]; remaining_goal_ids: string[]; active_goal_id: string | null; reason: string; evidence: { id: string; observed_at: number }; steps: { id: number; goal_id: string; original_order?: number; instruction: string; status: string; completion?: { kind: string } }[] };
  review_after?: number;
  success_last?: number;
  progress_last?: number;
  threshold?: number;
  step_id?: number;
  plan_revision?: number;
  authority_epoch?: number;
  failure_streak?: number;
  failed_confirmations?: number;
  successful_confirmations?: number;
  event_id?: string;
  operation?: string;
  status?: string;
  /** Judge/candidate/stop state: complete | ongoing | error | … (incomplete = legacy spelling of ongoing, still seen in old logs) */
  state?: JudgeState;
  /** Optional simultaneous states emitted by configurable Link judges. */
  states?: string[];
  /** 判定者：model（缺省，Link/Guard 模型产出）| human_assist（人工辅助覆盖）|
   *  human（人工判定头）。回放详情靠它区分一条判定是谁判的。 */
  judge?: string;
  /** watcher_takeover(enter)：接管进入时模型判定是否被抑制（judge_during_takeover 取反）。 */
  judge_suppressed?: boolean;
  /** 判定底稿来源（可选）：'takeover' = 「接管等效判定」——人工接管确认时同记
   *  的那笔等效判定，系统事件流/回放据此标「接管触发」；缺省 = 模型/人工正常判定。 */
  triggered_by?: string;
  /** Stable watcher judgment locator (task:link-watcher:seq / task:human-watcher:seq). */
  judge_id?: string;
  seq?: number;
  reason?: string;
  /** For judge events. */
  infer_s?: number;
  elapsed_s?: number;
  /* For candidate. */ streak?: number;
  /** For candidate: streak needed to actually stop. */ need?: number;
  /** 滑窗投票（Link 新语义）：窗口内同向票数 / 窗口大小（次）。 */
  count?: number;
  window_n?: number;
  /** Human-facing summary prose. */ summary?: string;
  /** Exact machine-readable mid-term ledger, retained for audit/debug expansion. */ ledger?: string;
  /** For paused_exit: how long the /pause hold lasted. */ held_s?: number;
  /** Model finish_reason; "length" means the model service stopped at its length limit. */
  finish?: string;
  /** For watcher_mail. */ verdict?: string;
  /** For watcher_mail (mail success). */ success?: boolean;
  /** Guard V4 decision fields. */
  decision_id?: number;
  pred?: string;
  effective_pred?: string;
  should_takeover?: boolean;
  success_streak?: number;
  /** Guard V4: consecutive takeover assertions — symmetric debounce with success
   *  (see guard_v4_watcher DecisionTracker). */
  takeover_streak?: number;
  /** Guard V4：两条连判各自的确认阈值（x/N 的 N，随事件下发——不写死 /3）。 */
  success_need?: number;
  takeover_need?: number;
  /** Guard V4：本拍被判的指令（plan run = active 步文本）与该拍是否携带会话
   *  reset（换步后第一拍 = true）——用来核验「现在在评哪一步」。 */
  reset?: boolean;
  /** Watcher scheme the event came from: guard watcher_start.backend='guard_v4',
   *  human watcher_start.judge='human'（Link watcher_start 无此字段 → type-based）。 */
  backend?: string;
  /** watcher_start 的判定头口径（2026-09 规则判定建制）：'vlm' = Link 模型判定；
   *  'rules' = 规则合成票（不调模型——model/vlm_base_url 随之为空）。
   *  老 watcher 无此键 → 按 vlm 处理。 */
  judge_mode?: 'vlm' | 'rules';
  /** watcher_start/judge 的判定协议：'json' = Link；'wallbrain_choice' = P12a 十图
   *  四类首 token。旧 watcher 无此键 → 按 json 处理。 */
  judge_protocol?: 'json' | 'wallbrain_choice' | 'link_p12a';
  /** 判定方案 id（新 watcher_start/judge 行携带；旧日志无）。 */
  watcher_scheme?: string;
  /** Wall Brain 四类判定证据：四标签 softmax（未校准）、原始 logprob、十图
   *  时间清单与原始响应。其他方案不写该键。 */
  wallbrain?: {
    state?: string;
    filtered_state?: string | null;
    probabilities?: Record<string, number>;
    label_logprobs?: Record<string, number>;
    probability_scope?: string;
    error?: string;
    images?: Array<{
      slot?: string;
      camera?: string;
      label?: string;
      snap_ts?: number;
      advance_s?: number;
      file?: string;
      sha256?: string;
    }>;
    response?: Record<string, unknown>;
    [key: string]: unknown;
  };
  probabilities?: Record<string, number>;
  label_logprobs?: Record<string, number>;
  probability_scope?: string;
  /** Guard V4: piggyback round-trip ms (transport + guard-side inference combined). */
  rtt_ms?: number;
  /** Guard V4 分阶段计时：motion RPC (GetObs+GetState) 与图像准备 (3 路解码/缩放/base64) — 判定勾分期 obs_ms+prep_ms+rtt_ms+服务端 infer ≈ 整 tick。 */
  obs_ms?: number;
  prep_ms?: number;
  /** Link judge 帧指纹：快照累计秒（snap_ts）与首相机帧 MD5（snap_md5）。用来
   *  回答「这次判定基于什么样的画面」——判定给出与前帧相同画面时常有提示。 */
  snap_ts?: number;
  snap_md5?: string;
  /** For watcher_stop: true = the watcher really stopped the VLA (sentinel touched);
   *  false = judge-only run (enforce_stop off) — the verdict is recorded but the VLA
   *  keeps running to its cycle budget. Older watchers omit the field (= enforced). */
  enforced?: boolean;
  /** Judge-family dispatch wall-clock (unix ms, from watcher's triggered_ts_unix_ms):
   *  when the judge FIRED, not when the ordered drain collected it — drains batch under
   *  load and batching the display times is what made every row land in the same second. */
  ts_ms?: number;
  /** Human reason-dialog provenance.  Semantic time stays at the original
   *  trigger; these fields retain the later confirmation/cancellation audit time. */
  triggered_ts_unix_ms?: number;
  confirmed_at_unix_ms?: number;
  cancelled_at_unix_ms?: number;
  cancelled_action?: string;
  false_positive?: boolean;
  /** §4.2 指令清单：判定/事件归属的子步 id（watcher_judge/watcher_mistake/correction_*）。 */
  step?: number;
  /** §4.2：step_advance 刚完成的步 / 纠错 episode 序号。 */
  completed_step?: number;
  episode?: number;
  /** §4.2：计划总步数（step_advance）。 */ total?: number;
  /** §4.2：step_advance/correction_apply 的指令文本。 */ instruction?: string;
  /** §4.2：correction_apply 的 cycle 兜底预算。 */ budget_cycles?: number;
  /** §4.2 correction_done：true = 判定回轨提前清除；false = 预算/时间兜底清除。 */
  resolved?: boolean;
  /** §4.2 correction_done 的收口方式（back_on_track|budget_exhausted）。 */ note?: string;
  /** §4.2 correction_start 的 mistake 证据。 */ mistake_reason?: string;
  /** watcher_stop 升级标记：纠偏超限由 mistake 升级而来。 */ escalated_from?: string;
  /** watcher_stop 失败转接管标记（takeover_on_error）：确认 error 未停机，
   *  已请求按接管设定转人工接管；run 与判定继续。 */ takeover?: boolean;
  /** candidate 的补判标记（Link boost）。 */ boost?: boolean;
  /** watcher_step_stale：派发时盖的子步章与收集时活动步不一致，整条丢弃（防旧步
   *  complete 票凑成新步确认票）。 */
  dispatched_step?: number;
  current_step?: number;
  /** watcher_stale_target：人工判定盖章的纠偏 episode 已被先行收口，点击幂等
   *  丢弃——不推进、不终局，操作员对恢复的原步重新判定（计数已清零）。 */
  correction_episode?: number;
  /** Unparsed line content (type 'raw'). */ raw?: string;
}

export interface WatcherInputs {
  instruction: string;
  frames: { storage?: string; captured_at: number; cameras: Record<string, string>; timestamps?: Record<string, number> }[];
  state?: Record<string, unknown>;
  state_timestamp_unix_ms?: number;
  executed_steps?: unknown[];
  prompt?: string;
  context?: Record<string, unknown>;
  model_config?: Record<string, unknown>;
}

export interface FeedEntry {
  id: number;
  /** Display wall-clock ms: the event's own dispatch timestamp (ts_ms) when the wire
   *  carries one, else the line's ingest time (summary/mail lines have no clock). */
  at: number;
  event: WatcherEvent;
  line: string;
}

/** Parse one stdout line into an event. Never throws. */
export function parseEvent(line: string): WatcherEvent {
  const s = line.trim();
  if (s.startsWith('{')) {
    try {
      const obj = JSON.parse(s) as Record<string, unknown>;
      const phase = typeof obj.phase === 'string' ? obj.phase : 'unknown';
      const ev: WatcherEvent = { type: phase };
      for (const key of ['source', 'event_id', 'operation', 'status', 'goal_id', 'request_id', 'input_request_id', 'task_id', 'watcher_instance',
        'memory_scope', 'prompt_version', 'model', 'reasoning_effort'] as const) {
        if (typeof obj[key] === 'string') ev[key] = obj[key];
      }
      for (const key of ['observed_at', 'observed_from', 'produced_at', 'started_at', 'source_seq', 'observation_age_s', 'result_interval_s', 'runtime_revision', 'review_after', 'success_last', 'progress_last', 'threshold',
        'step_id', 'plan_revision', 'authority_epoch', 'failure_streak', 'failed_confirmations',
        'successful_confirmations'] as const) {
        if (typeof obj[key] === 'number' && Number.isFinite(obj[key])) ev[key] = obj[key];
      }
      if (obj.change && typeof obj.change === 'object') {
        const change = obj.change as Record<string, unknown>;
        if (Array.isArray(change.steps) && Array.isArray(change.completed_goal_ids) && Array.isArray(change.remaining_goal_ids)) ev.change = change as WatcherEvent['change'];
      }
      if (obj.raw && typeof obj.raw === 'object' && !Array.isArray(obj.raw)) ev.response = obj.raw as Record<string, unknown>;
      if (obj.inputs && typeof obj.inputs === 'object' && !Array.isArray(obj.inputs)) {
        const inputs = obj.inputs as WatcherInputs;
        if (typeof inputs.instruction === 'string' && Array.isArray(inputs.frames)) ev.inputs = inputs;
      }
      // Progress is display-only evidence; never derive a judgment from its trend.
      if (obj.source === 'reward' && obj.raw && typeof obj.raw === 'object') {
        const raw = obj.raw as Record<string, unknown>;
        const progress = raw.progress_last ?? (Array.isArray(raw.progress) ? raw.progress.at(-1) : undefined);
        if (typeof progress === 'number' && Number.isFinite(progress)) ev.progress_last = progress;
      }
      if (typeof obj.state === 'string') ev.state = obj.state;
      if (Array.isArray(obj.states)) {
        ev.states = obj.states.filter((s): s is string => typeof s === 'string');
      }
      // 判定者标签（model/human_assist/human）与接管期模型票抑制读数随行透传——
      // 泳道「人工」角标与接管进入行文案都读这两个键。
      if (typeof obj.judge === 'string') ev.judge = obj.judge;
      if (typeof obj.judge_suppressed === 'boolean') ev.judge_suppressed = obj.judge_suppressed;
      // 判定底稿来源（'takeover' = 接管等效判定）随行透传。
      if (typeof obj.triggered_by === 'string') ev.triggered_by = obj.triggered_by;
      if (typeof obj.judge_id === 'string') ev.judge_id = obj.judge_id;
      if (typeof obj.seq === 'number') ev.seq = obj.seq;
      if (typeof obj.reason === 'string') ev.reason = obj.reason;
      // Error phases (mid_summary_error, capture_error, ...) explain themselves in an
      // `error` field, not `reason` — normalize so renderers have one slot to read.
      else if (typeof obj.error === 'string') ev.reason = obj.error;
      if (typeof obj.infer_s === 'number') ev.infer_s = obj.infer_s;
      if (typeof obj.elapsed_s === 'number') ev.elapsed_s = obj.elapsed_s;
      if (typeof obj.streak === 'number') ev.streak = obj.streak;
      if (typeof obj.need === 'number') ev.need = obj.need;
      // 滑窗投票（Link 新语义）：窗口内同向票数 / 窗口大小。
      if (typeof obj.count === 'number') ev.count = obj.count;
      if (typeof obj.window_n === 'number') ev.window_n = obj.window_n;
      if (typeof obj.summary === 'string') ev.summary = obj.summary;
      if (typeof obj.ledger === 'string') ev.ledger = obj.ledger;
      if (typeof obj.held_s === 'number') ev.held_s = obj.held_s;
      if (typeof obj.finish === 'string') ev.finish = obj.finish;
      if (typeof obj.verdict === 'string') ev.verdict = obj.verdict;
      if (typeof obj.success === 'boolean') ev.success = obj.success;
      if (typeof obj.decision_id === 'number') ev.decision_id = obj.decision_id;
      if (typeof obj.pred === 'string') ev.pred = obj.pred;
      if (typeof obj.effective_pred === 'string') ev.effective_pred = obj.effective_pred;
      if (typeof obj.should_takeover === 'boolean') ev.should_takeover = obj.should_takeover;
      if (typeof obj.success_streak === 'number') ev.success_streak = obj.success_streak;
      if (typeof obj.takeover_streak === 'number') ev.takeover_streak = obj.takeover_streak;
      if (typeof obj.success_need === 'number') ev.success_need = obj.success_need;
      if (typeof obj.takeover_need === 'number') ev.takeover_need = obj.takeover_need;
      if (typeof obj.reset === 'boolean') ev.reset = obj.reset;
      if (typeof obj.rtt_ms === 'number') ev.rtt_ms = obj.rtt_ms;
      if (typeof obj.obs_ms === 'number') ev.obs_ms = obj.obs_ms;
      if (typeof obj.prep_ms === 'number') ev.prep_ms = obj.prep_ms;
      if (typeof obj.snap_ts === 'number') ev.snap_ts = obj.snap_ts;
      if (typeof obj.snap_md5 === 'string') ev.snap_md5 = obj.snap_md5;
      if (typeof obj.backend === 'string') ev.backend = obj.backend;
      if (obj.watcher_scheme === 'retriever_pipeline') ev.backend = 'retriever_pipeline';
      if (typeof obj.judge === 'string' && !ev.backend) ev.backend = obj.judge;
      if (typeof obj.enforced === 'boolean') ev.enforced = obj.enforced;
      if (typeof obj.triggered_ts_unix_ms === 'number') ev.ts_ms = obj.triggered_ts_unix_ms;
      // §4.2 指令清单 / 纠错字段
      if (typeof obj.step === 'number') ev.step = obj.step;
      if (typeof obj.completed_step === 'number') ev.completed_step = obj.completed_step;
      if (typeof obj.episode === 'number') ev.episode = obj.episode;
      if (typeof obj.total === 'number') ev.total = obj.total;
      if (typeof obj.instruction === 'string') ev.instruction = obj.instruction;
      if (typeof obj.budget_cycles === 'number') ev.budget_cycles = obj.budget_cycles;
      if (typeof obj.resolved === 'boolean') ev.resolved = obj.resolved;
      if (typeof obj.note === 'string') ev.note = obj.note;
      if (typeof obj.mistake_reason === 'string') ev.mistake_reason = obj.mistake_reason;
      if (typeof obj.escalated_from === 'string') ev.escalated_from = obj.escalated_from;
      // 失败转接管标记（watcher_stop takeover: true）。
      if (typeof obj.takeover === 'boolean') ev.takeover = obj.takeover;
      if (typeof obj.boost === 'boolean') ev.boost = obj.boost;
      if (typeof obj.dispatched_step === 'number') ev.dispatched_step = obj.dispatched_step;
      if (typeof obj.current_step === 'number') ev.current_step = obj.current_step;
      // 纠偏目标的判定章（watcher_stale_target / assist 系行内透传）。
      if (typeof obj.correction_episode === 'number') ev.correction_episode = obj.correction_episode;
      return ev;
    } catch {
      // fall through to raw
    }
  }
  return { type: 'raw', raw: line };
}

/** Frames growings-file chunks into complete lines, keeping the tail. */
export class LineSplitter {
  private buf = '';

  /** Append a chunk; returns the complete lines it finished. */
  push(chunk: string): string[] {
    this.buf += chunk;
    const lines = this.buf.split('\n');
    // The last fragment stays buffered (it may be an in-flight line); drop nothing else.
    this.buf = lines.pop() ?? '';
    return lines.filter((l) => l.length > 0);
  }

  /** Flush whatever partial line remains (e.g. when the task died mid-write). */
  flush(): string[] {
    if (this.buf === '') return [];
    const out = [this.buf];
    this.buf = '';
    return out;
  }

  /** The truncated-read signal says bytes were skipped: a partial line no longer means
   *  "waiting for the rest", so drop it instead of silently concatenating past the gap. */
  reset(): void {
    this.buf = '';
  }
}

/** Incremental parser used by stream views: one splitter + monotonic ids + a cap so
 *  days-long tasks don't grow the DOM forever (the full text is still in the log file). */
export class EventFeed {
  private splitter = new LineSplitter();
  private nextId = 1;
  readonly entries: FeedEntry[] = [];

  constructor(private cap = 2000) {}

  /** Apply one /logs-chunk. Returns the new entries (for cheap UI update semantics). */
  apply(chunk: string | undefined, truncated: boolean): FeedEntry[] {
    if (truncated) this.splitter.reset();
    if (!chunk) return [];
    const added: FeedEntry[] = [];
    for (const line of this.splitter.push(chunk)) {
      const event = parseEvent(line);
      // Judge-family lines carry their dispatch time — display truth (the fixed 2 Hz
      // fire cadence), unsmudged by poll ingestion batching. Everything else keeps
      // ingest time (the wire carries no clock for it).
      const entry: FeedEntry = { id: this.nextId++, at: event.ts_ms ?? Date.now(), event, line };
      this.entries.push(entry);
      added.push(entry);
    }
    // Bulk-splice the overflow: shift() inside a loop is O(n) per entry, and a 128KB
    // chunk of short lines can blow way past the cap in a single poll.
    const over = this.entries.length - this.cap;
    if (over > 0) this.entries.splice(0, over);
    return added;
  }

  reset(): void {
    this.splitter.reset();
    this.entries.length = 0;
  }
}

// ── Classification for rendering ──────────────────────────────────────────────

export type EventTone = 'ok' | 'err' | 'info' | 'muted';

export function toneOf(event: WatcherEvent): EventTone {
  switch (event.type) {
    case 'watcher_stop':
      return event.state === 'complete'
        ? 'ok'
        : event.state === 'incomplete' || event.state === 'ongoing'
          ? 'muted'
          : 'err';
    case 'watcher_exit':
    case 'watcher_start':
      return 'info';
    case 'watcher_judge':
    case 'watcher_candidate':
      if (event.state === 'complete') return 'ok';
      if (event.state === 'error') return 'err';
      if (event.state === 'mistake') return 'err';
      return 'muted';
    case 'watcher_step_advance':
      return 'ok';
    case 'watcher_step_stale':
      return 'muted';  // 跨步陈票：整条丢弃，只作审计痕迹
    case 'watcher_stale_target':
      return 'muted';  // 纠偏目标陈票：点击未生效，只作审计痕迹
    case 'watcher_mistake':
    case 'watcher_correction_failed':
      return 'err';
    case 'watcher_correction_skipped':
      return 'muted';
    case 'watcher_correction_done':
      return event.resolved ? 'ok' : 'muted';
    case 'watcher_correction_start':
    case 'watcher_correction_apply':
      return 'info';
    case 'guard_decision': {
      // 色调按【有效语义】而非单帧原始 should_takeover：pred_coupled（平台唯一
      // 下发策略）下是 pred 驱动连判——failed 堆接管、successful 堆成功、
      // on-going 双清零。按原始信号染红会让 "on-going+takeover" 帧（实际是把
      // 连判清零的安全帧）整行飘红，正是"怎么一直提示需要接管"的来源。
      const pred = event.effective_pred ?? event.pred;
      return pred === 'failed'
        ? 'err'
        : pred === 'successful'
          ? 'ok'
          : 'muted';
    }
    case 'capture_error':
    case 'guard_error':
    case 'judge_shed':
    case 'mid_summary_error':
    case 'long_summary_error':
      return 'err';
    case 'watcher_mail':
      return event.success ? 'ok' : 'err';
    case 'mid_summary':
    case 'long_summary':
    case 'watcher_paused':
    case 'watcher_resumed':
    case 'watcher_votes_reset':
    case 'watcher_takeover':
    case 'paused_enter':
    case 'paused_exit':
      return 'info';
    default:
      return 'muted';
  }
}

/** Terminal signal for polling-rate decisions: once the watcher stopped, the task is done
 *  for UI purposes (the run thread's reap also flips busy=false in parallel). A judge-only
 *  run's watcher_stop (enforced=false — the verdict was logged but the VLA keeps going to
 *  its cycle budget) is NOT terminal; the trailing watcher_exit closes that run. */
export function isTerminal(event: WatcherEvent): boolean {
  return (
    (event.type === 'watcher_stop' && event.enforced !== false) || event.type === 'watcher_exit'
  );
}

/**
 * watcher 事件的归类：判定流 vs 两条记忆摘要车道。Display lanes of the 三栏监控 view,
 * minus the tier summaries. Everything that isn't a tier summary stays in the judge
 * lane — start/judge/candidate/stop/exit, the task_result watcher_mail (progress
 * mails land only in the outbox, not in the log), plus raw/unknown noise.
 *
 * 「主窗口」（原 Watcher 监控）改版（2026-09）后该视图第一栏只收 judge 类（判定内容），记忆摘要
 * 改在「系统事件流」页签整条可见；分类语义仍被两个视图共用，故类型与函数保留。
 */
export type WatcherLane = 'judge' | 'mid' | 'long';

export function laneOf(event: WatcherEvent): WatcherLane {
  switch (event.type) {
    case 'mid_summary':
    case 'mid_summary_error':
      return 'mid';
    case 'long_summary':
    case 'long_summary_error':
      return 'long';
    default:
      return 'judge';
  }
}

/** Short type chip for list rows: strips the watcher_ prefix. */
export function chipOf(event: WatcherEvent): string {
  return event.type.replace(/^watcher_/, '');
}

/** One judge-lane display row: an entry plus the count of identical rows it absorbed. */
export interface JudgeDisplayRow {
  entry: FeedEntry;
  count: number;
}

/**
 * Collapse runs of adjacent judge_shed events that share a reason into one row (×N).
 * The dispatcher sheds every tick the in-flight cap is full — with K3 always reasoning
 * (~4-10s/call vs the thinking-off design point ~1.5s), the shed rows vastly outnumber
 * the judge rows and would drown the 主判断 lane. Sheds carry no verdict, only the fact
 * the cadence outran the model, so a counter loses nothing. The full 系统事件流 view keeps
 * the raw entries.
 */
export function coalesceSheds(entries: FeedEntry[]): JudgeDisplayRow[] {
  const rows: JudgeDisplayRow[] = [];
  for (const entry of entries) {
    const last = rows[rows.length - 1];
    if (
      entry.event.type === 'judge_shed' &&
      last?.entry.event.type === 'judge_shed' &&
      last.entry.event.reason === entry.event.reason
    ) {
      last.count += 1;
    } else {
      rows.push({ entry, count: 1 });
    }
  }
  return rows;
}

/** One-line human description of an event — shared so the 系统事件流 and 主判断 lane agree. */
export function describeEvent(event: WatcherEvent): string {
  if (event.source && ['reward', 'execution_monitor', 'agent_monitor'].includes(event.source)) {
    const state = event.state === 'complete' ? '成功候选，待大脑复核' : event.state ?? '';
    const phase = event.type === 'watcher_review_receipt' ? '等待再次复核' :
      event.type === 'watcher_review_requested' ? '已提交大脑' :
      event.type === 'watcher_diagnostic' ? '服务异常' :
      event.type === 'watcher_request' ? '请求中' :
      event.state === 'ongoing' && (event.streak ?? 0) > 0 ? '待确认' : '观察中';
    return `${event.source} · ${phase} · ${state}${event.reason ? ' · ' + event.reason : ''}`;
  }
  switch (event.type) {
    case 'watcher_start':
      return 'watcher 启动';
    case 'watcher_judge': {
      // 行显示完整信息：seq · state · 推理/累计时长 · 快照指纹 · 判定理由全文（
      // 主判定是否级的核心语义，不能被省略号削掉）；服务端长度截断警示保留。
      const snap =
        event.snap_ts != null || event.snap_md5
          ? ` · 快照 ${event.snap_ts != null ? `#${event.snap_ts}` : '?'}${event.snap_md5 ? ` / md5 ${event.snap_md5.slice(0, 8)}` : ''}`
          : '';
      const trigger = event.triggered_by === 'takeover' ? ' · 接管触发' : '';
      const states = event.states && event.states.length > 1 ? ` [${event.states.join(' + ')}]` : '';
      // Wall Brain 的 max_tokens=1 正常以 finish_reason=length 结束，不是截断。
      const choiceMode = event.judge_protocol === 'link_p12a' || event.judge_protocol === 'wallbrain_choice'
        || event.watcher_scheme === 'wallbrain_choice';
      const finish = event.finish === 'length' && !choiceMode ? ' ⚠模型服务长度截断' : '';
      return `#${event.seq ?? '?'} ${event.state ?? '?'}${states} · 推理 ${event.infer_s ?? '?'}s · 累计 ${event.elapsed_s ?? '?'}s${snap}${trigger}${event.reason ? ` — ${event.reason}` : ''}${finish}`;
    }
    case 'guard_decision': {
      const prediction = event.effective_pred ?? event.pred ?? '?';
      // should_takeover 是 Guard fail 层判器的【单帧原始信号】，不是平台接管决定：
      // 真正决定是否停机的是 pred 驱动的连判（pred_coupled：failed 堆接管连判、
      // successful 堆成功连判、on-going 双清零）——文案必须把两者分开。
      const takeover = event.should_takeover == null
        ? '接管信号未知'
        : event.should_takeover
          ? '帧信号:需接管'
          : '帧信号:无需接管';
      const streaks = `连判 接管 ${event.takeover_streak ?? 0}/${event.takeover_need ?? '?'} · 成功 ${event.success_streak ?? 0}/${event.success_need ?? '?'}`;
      const target = event.instruction ? ` · 评「${event.instruction}」` : '';
      const session = event.reset ? ' · 会话重置' : '';
      const stages = [event.obs_ms != null ? `采集 ${event.obs_ms}ms` : '',
        event.prep_ms != null ? `构图 ${event.prep_ms}ms` : '',
        event.rtt_ms != null ? `往返(含服务端推理) ${event.rtt_ms}ms` : ''].filter(Boolean).join(' · ');
      return `#${event.decision_id ?? '?'} ${prediction} · ${takeover} · ${streaks}${target}${session}${stages ? ` · ${stages}` : ''}`;
    }
    case 'watcher_candidate': {
      // 滑窗投票（Link 新语义）字段优先；老日志只有 streak/need 时按连击展示。
      if (event.count != null) {
        return `候选 #${event.seq ?? '?'} ${event.state ?? '?'} · 近 ${event.window_n ?? '?'} 次里 ${event.count}/${event.need ?? '?'}`;
      }
      return `候选 #${event.seq ?? '?'} ${event.state ?? '?'} · streak ${event.streak ?? '?'}/${event.need ?? '?'}`;
    }
    case 'watcher_streak_reset':
      return '候选 streak 中断';
    case 'watcher_step_advance':
      return `✔ 第 ${event.completed_step ?? '?'} 步完成 → 进入第 ${event.step ?? '?'}/${event.total ?? '?'} 步：${event.instruction ?? '?'}${event.reason ? ` — ${event.reason}` : ''}`;
    case 'watcher_step_stale':
      return `⧉ 跨步陈票丢弃 #${event.seq ?? '?'}：派发时第 ${event.dispatched_step ?? '?'} 步 → 当前第 ${event.current_step ?? '?'} 步（旧步的 ${event.state ?? '?'} 不计入新步投票）`;
    case 'watcher_mistake':
      return `⚠ 判定做错（mistake，可纠偏）${event.step != null ? ` · 第 ${event.step} 步` : ''} — ${event.reason ?? event.mistake_reason ?? '?'}${event.note ? `（${event.note}）` : ''}`;
    case 'watcher_correction_start':
      return `🛠 纠错启动 ${event.step != null ? `第 ${event.step} 步#${event.episode ?? '?'}` : ''} — ${event.mistake_reason ?? event.reason ?? '?'}`;
    case 'watcher_correction_apply':
      return `🛠 纠偏指令下发 ${event.step != null ? `第 ${event.step} 步#${event.episode ?? '?'}` : ''}：${event.instruction ?? '?'}（保底 ${event.budget_cycles ?? '?'} cycles）`;
    case 'watcher_correction_done':
      return event.resolved
        ? `🛠 纠偏完成 ✓ ${event.step != null ? `第 ${event.step} 步#${event.episode ?? '?'}` : ''} — 已回轨，恢复原指令`
        : `🛠 纠偏收口（预算兜底） ${event.step != null ? `第 ${event.step} 步#${event.episode ?? '?'}` : ''} — 恢复原指令继续`;
    case 'watcher_correction_skipped':
      return `🛠 暂不纠偏${event.note ? ` — ${event.note}` : ''}`;
    case 'watcher_correction_failed':
      return `🛠 纠偏生成失败（本次不注入，继续判定）${event.note ? ` — ${event.note}` : ''}`;
    case 'watcher_stale_target':
      return `⧉ 陈票丢弃：「${event.state ?? '?'}」判的是纠偏 #${event.correction_episode ?? '?'}，但它已先行收口——本次点击未生效（不推进、不终局），请对恢复的原步重新判定`;
    case 'watcher_stop': {
      // 滑窗投票（Link 新语义）优先；Guard 观测桥没有 judge seq，streak 可能经由
      // success_streak 过来；老日志只有 streak 字段。
      const vote = event.count != null
        ? `近 ${event.window_n ?? '?'} 次里 ${event.count}/${event.need ?? '?'}`
        : `streak ${event.streak ?? event.success_streak ?? '?'}`;
      // 升级标记：mistake = 纠偏超限；stasis = 停摆监控（机械臂长时间零运动）。
      const escalation = event.escalated_from === 'mistake'
        ? ' · mistake 纠偏超限升级'
        : event.escalated_from === 'stasis'
          ? ' · 停摆升级'
          : '';
      // 接管等效判定触发的停车判定（服务端下发则带底稿）：与判定行同款后缀。
      const trigger = event.triggered_by === 'takeover' ? ' · 接管触发' : '';
      return event.takeover
        ? `🕹 判定失败 · 转接管（run 不停，等人工接管） · ${vote}${escalation}${trigger}${event.reason ? ` — ${event.reason}` : ''}`
        : event.enforced === false
          ? `◈ 判定终态 ${event.state ?? '?'}（仅判定，不停 VLA） · ${vote}${trigger}${event.reason ? ` — ${event.reason}` : ''}`
          : `■ 停止判定 ${event.state ?? '?'} · ${vote}${escalation}${trigger}${event.reason ? ` — ${event.reason}` : ''}`;
    }
    case 'capture_error':
      return `相机抓取失败${event.reason ? `: ${event.reason}` : ''}`;
    case 'guard_error':
      return `Guard 判定失败${event.reason ? `: ${event.reason}` : ''}`;
    case 'judge_shed':
      return `judge 跳过（${event.reason ?? '?'}）`;
    case 'mid_summary_error':
    case 'long_summary_error':
      return `摘要生成失败${event.reason ? `: ${event.reason}` : ''}`;
    case 'watcher_mail':
      return `task_result 邮件 verdict=${event.verdict ?? '?'} success=${String(event.success ?? '?')}`;
    case 'paused_enter':
      return '⏸ VLA 循环进入暂停（cycle 边界待命）';
    case 'paused_exit':
      return `▶ 恢复执行（暂停 ${event.held_s ?? '?'}s）`;
    case 'watcher_paused':
      return '⏸ judge/摘要暂停（画面仍采集）';
    case 'watcher_resumed':
      return '▶ watcher 恢复判定';
    case 'watcher_votes_reset':
      return '↻ 接管交回模型 · 投票道重置（转接管锁存解除，仍失败将再次请求接管）';
    case 'watcher_takeover':
      return event.judge_suppressed === false
        ? '🕹 进入人工接管 · AI 判定继续'
        : '🕹 进入人工接管 · AI 判定挂起（仅人工判断）';
    case 'watcher_exit':
      return 'watcher 退出';
    default:
      return event.raw ?? event.type;
  }
}

export interface MailEntry {
  id: number;
  at: number;
  /** Raw JSONL line (kept for the expandable raw view). */
  line: string;
  /** Parsed envelope fields, undefined when the line was not JSON. */
  fields?: Record<string, unknown>;
}

/** Stable grouping key for the v1 xr-mail envelope.
 *
 * New producers should send thread_id/correlation_id.  The remaining fallbacks
 * keep legacy outboxes useful while they are being drained, and the final local
 * key prevents unrelated unstructured lines from collapsing into one thread. */
export function mailThreadKey(fields: Record<string, unknown> | undefined, id: number): string {
  if (!fields) return `local:${id}`;
  for (const key of ['thread_id', 'correlation_id', 'in_reply_to', 'task_id']) {
    const value = fields[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  const messageId = fields.message_id;
  if (typeof messageId === 'string' && messageId.trim()) return messageId.trim();
  return `local:${id}`;
}

/** Event-specific reference used by card-style mail rows.  It is deliberately
 * additive: old mails may only expose task_id, while new protocol messages can
 * carry card_id/operator_id without changing the envelope. */
export interface MailCardRef {
  cardId?: string;
  taskId?: string;
  operatorId?: string;
  round?: string;
}

export function mailCardRef(fields: Record<string, unknown> | undefined): MailCardRef {
  if (!fields) return {};
  const text = (key: string): string | undefined => {
    const value = fields[key];
    return typeof value === 'string' && value.trim() ? value.trim() : undefined;
  };
  const numeric = fields.round ?? fields.round_index;
  return {
    cardId: text('card_id'),
    taskId: text('task_id') ?? text('correlation_id'),
    operatorId: text('operator_id'),
    round: numeric == null ? undefined : String(numeric),
  };
}

/** Prefer the producer's wall clock over the browser ingest time. */
export function mailAt(fields: Record<string, unknown> | undefined, fallback: number): number {
  if (fields) {
    const unix = fields.ts_unix_ms;
    if (typeof unix === 'number' && Number.isFinite(unix) && unix > 0) return unix;
    const date = fields.date;
    if (typeof date === 'string') {
      const parsed = Date.parse(date);
      if (Number.isFinite(parsed)) return parsed;
    }
  }
  return fallback;
}

/** Mail outbox entries use these to pick a badge: task_result mails carry verdict;
 *  progress mails carry tier (mid|long) instead. */
export function mailBadge(fields: Record<string, unknown>): { kind: string; tone: EventTone } {
  if (fields.verdict != null) {
    const v = String(fields.verdict);
    return { kind: v, tone: v === 'complete' ? 'ok' : 'err' };
  }
  if (fields.tier != null) return { kind: `tier:${String(fields.tier)}`, tone: 'info' };
  const event = String(fields.event ?? 'mail');
  if (event === 'anomaly' || event.endsWith('_error') || event === 'error') {
    return { kind: event, tone: 'err' };
  }
  if (event === 'task_step' || event === 'long_memory_update' || event === 'progress') {
    return { kind: event, tone: 'info' };
  }
  return { kind: event, tone: 'muted' };
}

/** 邮件注意力等级的展示词（与 xr-mail v1 双侧共享映射同源）。 */
export const MAIL_LEVEL_NOTES: Record<1 | 2 | 3, string> = {
  1: '重要',
  2: '留意',
  3: '常态',
};

/**
 * 信封里**显式声明**的注意力等级（1 重要 / 2 留意 / 3 常态），未声明或非法
 * 返回 undefined。
 *
 * 只读声明，不推导：推导档是收件方的缺省兜底，属于 MailService 与回放轨道的
 * 语义（那里两侧同一份映射已实现）。直播流据此如实展示「发送方自己说了这是
 * 几级」——Monitor 的刻意降档（阶段汇报 L3、规则命中 L1）就在这里显形。
 * @param fields 信封字段。
 * @returns 声明等级，或 undefined（未声明/非法）。
 */
export function mailDeclaredLevel(fields: Record<string, unknown> | undefined): 1 | 2 | 3 | undefined {
  const level = fields?.level;
  return level === 1 || level === 2 || level === 3 ? level : undefined;
}

/** 抄送展示串（顿号分隔的 `昵称<地址>`），无抄送返回 undefined。 */
export function mailCcText(fields: Record<string, unknown> | undefined): string | undefined {
  const cc = fields?.cc;
  if (!Array.isArray(cc)) return undefined;
  const items = cc
    .map((item): string | undefined => {
      if (typeof item === 'string' && item.trim()) return item.trim();
      if (typeof item !== 'object' || item === null) return undefined;
      const entry = item as Record<string, unknown>;
      const address = typeof entry.address === 'string' && entry.address.trim() ? entry.address.trim() : undefined;
      const name = typeof entry.name === 'string' && entry.name.trim() ? entry.name.trim() : undefined;
      if (name && address && name !== address) return name + '<' + address + '>';
      return address ?? name;
    })
    .filter((item): item is string => !!item);
  return items.length ? items.join('、') : undefined;
}

const MAIL_SUMMARY_CAP = 200;

/** Mid-term summaries in the log are truncated upstream; hard-cap display length anyway. */
export function capSummary(text: string): string {
  return text.length > MAIL_SUMMARY_CAP ? `${text.slice(0, MAIL_SUMMARY_CAP)}…` : text;
}

export class MailFeed {
  private splitter = new LineSplitter();
  private nextId = 1;
  readonly entries: MailEntry[] = [];

  constructor(private cap = 500) {}

  apply(chunk: string | undefined, truncated: boolean): MailEntry[] {
    if (truncated) this.splitter.reset();
    if (!chunk) return [];
    const added: MailEntry[] = [];
    for (const line of this.splitter.push(chunk)) {
      let fields: Record<string, unknown> | undefined;
      if (line.trimStart().startsWith('{')) {
        try {
          const obj = JSON.parse(line) as Record<string, unknown>;
          fields = obj;
        } catch {
          fields = undefined;
        }
      }
      const entry: MailEntry = {
        id: this.nextId++,
        at: mailAt(fields, Date.now()),
        line,
        fields,
      };
      this.entries.push(entry);
      added.push(entry);
    }
    const over = this.entries.length - this.cap;
    if (over > 0) this.entries.splice(0, over);
    return added;
  }

  reset(): void {
    this.splitter.reset();
    this.entries.length = 0;
  }
}
