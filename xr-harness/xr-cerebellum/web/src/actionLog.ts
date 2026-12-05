import { actionStopNotice } from './actionStop';
import { t as tr } from './i18n';

export type ActionEvent = Record<string, unknown>;
export interface ActionEntry { id: number; at: number; text: string; event: ActionEvent | null }
export interface ActionCycle {
  number: number; at: number; entries: ActionEntry[];
  complete?: ActionEvent; handoff?: ActionEvent; window?: ActionEvent;
  schedule?: ActionEvent; failure?: ActionEvent; interrupted?: boolean;
  previousGap?: number;
}
export interface ActionNotice { id: number; at: number; text: string; tone: 'info' | 'warn' | 'error' }

export function finite(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : undefined;
}
export function record(value: unknown): ActionEvent {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as ActionEvent : {};
}
export function duration(value: unknown): string {
  const n = finite(value);
  return n == null ? tr('未上报') : (n >= 1000 ? (n / 1000).toFixed(2) + 's' : (n >= 100 ? n.toFixed(0) : n.toFixed(1)) + 'ms');
}
export function difference(total: unknown, part: unknown): number | undefined {
  const a = finite(total), b = finite(part);
  return a != null && b != null && a >= b ? a - b : undefined;
}
function commandWindow(c: ActionCycle) {
  // RTC publishes a separate window; finite Write carries it on the cycle.
  for (const event of [c.window, c.complete, c.failure]) {
    const start = finite(event?.exec_first_unix_ms), end = finite(event?.exec_last_unix_ms);
    if (start != null && start > 0 && end != null && end >= start) {
      return {start, end, steps: finite(event?.executed_steps)};
    }
  }
}
export function median(values: unknown[]): number | undefined {
  const numbers = values.map(finite).filter((n): n is number => n != null).sort((a, b) => a - b);
  const middle = Math.floor(numbers.length / 2);
  return numbers.length ? numbers.length % 2 ? numbers[middle] : (numbers[middle - 1]! + numbers[middle]!) / 2 : undefined;
}
export function actionEntry(id: number, at: number, text: string): ActionEntry {
  let event: ActionEvent | null = null;
  try { const parsed: unknown = JSON.parse(text); if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) event = parsed as ActionEvent; } catch { /* Retain non-JSON diagnostics in the raw view. */ }
  return {id, at: (finite(event?.logged_at_unix_ms) || at), text, event};
}
function notice(entry: ActionEntry): ActionNotice | undefined {
  const e = entry.event;
  if (!e) {
    return /Traceback|\b[A-Za-z]*(?:Error|Exception)\b/.test(entry.text)
      ? {id: entry.id, at: entry.at, text: entry.text, tone: 'error'} : undefined;
  }
  let text = '', tone: ActionNotice['tone'] = 'info';
  switch (e.phase) {
    case 'cycle_validated': text = tr('开始运行 · {0}', { 0: e.instruction ?? '' }); break;
    case 'rtc_continuous_enabled': text = tr('连续 RTC 已启用 · 下一段推理与当前队列执行重叠'); break;
    case 'rtc_auto_sync': {
      const timings = { 0: duration(e.measured_total_ms), 1: duration(e.effective_limit_ms ?? e.budget_ms) };
      text = e.layer === 'playback_load'
        ? tr('RTC 转为同步 · 续接用时 {0}，有效上限 {1}', timings)
        : tr('RTC 转为同步 · 观测到预测 {0}，有效上限 {1}', timings);
      tone = 'warn';
      break;
    }
    case 'rtc_auto_recovered': text = tr('RTC 已自动恢复'); break;
    case 'rtc_overlap_disabled': {
      let reason = e.reason ?? tr('未满足连续执行条件');
      switch (e.reason) {
        case 'model_declares_no_rtc': reason = tr('握手未确认模型支持 RTC'); break;
        case 'training_time_only':
        case 'model_rtc_contract_unavailable': reason = tr('模型的 RTC 协议无法用于连续执行'); break;
        case 'robot_contract_no_dense_rtc': reason = tr('当前 System0 RAP 未提供连续动作能力'); break;
      }
      text = tr('使用同步推理 · {0}', { 0: reason });
      break;
    }
    case 'paused_enter': text = tr('运行已暂停'); break;
    case 'paused_exit': text = tr('运行已继续'); break;
    case 'correction_pending': text = tr('等待纠偏指令'); tone = 'warn'; break;
    case 'correction_active': text = tr('执行纠偏 · {0}', { 0: e.instruction ?? '' }); break;
    case 'stopping': {
      const known = actionStopNotice(entry.text);
      text = known?.text ?? (e.reason === 'cycles_exhausted' ? tr('已达到运行轮数，执行已结束') : tr('运行结束 · {0}', { 0: e.reason ?? '' }));
      tone = known?.tone === 'warn' ? 'warn' : 'info'; break;
    }
    case 'cycle_failed':
    case 'cycle_preempted':
      if (!(typeof e.cycle === 'number' && e.cycle >= 1)) {
        text = tr('运行中断 · {0}', { 0: e.error ?? e.reason ?? tr('未知错误') });
        tone = /preempted:|stop_sentinel/.test(String(e.error ?? '')) ? 'warn' : 'error';
      }
      break;
    case 'rtc_progress_stall': text = tr('执行进度停止推进 · {0}', { 0: e.reason ?? '' }); tone = 'error'; break;
  }
  return text ? {id: entry.id, at: entry.at, text, tone} : undefined;
}
export function actionLog(entries: ActionEntry[]) {
  const byCycle = new Map<number, ActionCycle>();
  const notices: ActionNotice[] = [];
  for (const entry of entries) {
    const e = entry.event;
    const item = notice(entry);
    if (item && notices.at(-1)?.text !== item.text) notices.push(item);
    if (!e || e.final) continue;
    const number = finite(e.cycle);
    if (number == null || number < 1 || !Number.isInteger(number)) continue;
    let c = byCycle.get(number);
    if (!c) { c = {number, at: entry.at, entries: []}; byCycle.set(number, c); }
    c.entries.push(entry);
    switch (e.phase) {
      case 'cycle_complete': c.complete = e; break;
      case 'rtc_stream_handoff': c.handoff = e; break;
      case 'rtc_chunk_window': c.window = e; break;
      case 'rtc_schedule': c.schedule = e; break;
      case 'cycle_failed': c.failure = e; c.interrupted = /preempted:|stop_sentinel/.test(String(e.error ?? '')); break;
      case 'cycle_preempted': c.failure = e; c.interrupted = true; break;
    }
  }
  const cycles = [...byCycle.values()].sort((a, b) => a.number - b.number);
  for (let i = 1; i < cycles.length; i++) {
    const current = cycles[i]!, previous = cycles[i - 1]!;
    const sameStream = !current.handoff && !previous.handoff
      || (current.handoff?.session_id != null && current.handoff.session_id === previous.handoff?.session_id
        && current.handoff.first_chunk !== true);
    if (current.number === previous.number + 1 && sameStream) {
      current.previousGap = difference(commandWindow(current)?.start, commandWindow(previous)?.end);
    }
  }
  const completed = cycles.filter(c => c.complete);
  return {cycles, notices: notices.slice(-8), completed: completed.length,
    medians: {capture: median(completed.map(c => c.complete?.capture_ms)),
      model: median(completed.map(c => c.complete?.application_roundtrip_ms ?? c.complete?.infer_ms)),
      cadence: median(completed.map(c => c.complete?.cycle_ms))}};
}
export function cycleStatus(c: ActionCycle): string {
  if (c.failure) return c.interrupted ? tr('已中断') : tr('出现异常');
  if (c.complete) return c.complete.rtc_continuous ? tr('已接入并推进') : tr('已执行');
  return c.handoff ? tr('已装载') : tr('处理中');
}
export function cycleHeadline(c: ActionCycle): {label: string; value: number | undefined} {
  const loaded = finite(c.handoff?.pipeline_to_load_ms);
  if (loaded != null) return {label: tr('观测 → 装载'), value: loaded};
  const predicted = finite(c.complete?.observation_to_prediction_ms);
  if (predicted != null) return {label: tr('观测 → 预测'), value: predicted};
  return {label: tr('调度周期'), value: finite(c.complete?.cycle_ms)};
}
export function cycleMetrics(c: ActionCycle) {
  const e = c.complete ?? {}, capture = record(e.capture_timing), app = record(e.application_timing);
  const adapter = record(e.adapter_timing), server = record(e.server_timing);
  const connection = record(adapter.connection_resolution);
  const connectionCache = connection.cache === 'hit' ? tr('复用当前任务匹配')
    : connection.cache === 'miss' ? tr('重新匹配')
    : connection.cache === 'live' ? tr('按当前设备匹配') : undefined;
  const upstream = finite(e.infer_ms), total = finite(e.application_roundtrip_ms);
  const infer = finite(e.server_infer_ms) ?? finite(server.infer_ms);
  const queue = finite(server.queue_ms) ?? finite(server.queue_wait_ms);
  const overhead = finite(e.network_ms) ?? difference(upstream, infer != null ? infer + (queue ?? 0) : undefined);
  const continuous = e.rtc_continuous === true || !!c.handoff;
  const window = commandWindow(c);
  const nativeDuration = difference(window?.end, window?.start);
  const actionCall = finite(continuous ? c.handoff?.ack_wait_ms : e.motion_ms);
  const transport = record(c.handoff?.provider_timings_ms);
  const period = finite(c.handoff?.command_period_ms);
  const excess = period != null && c.previousGap != null ? Math.max(0, c.previousGap - period) : undefined;
  return {capture, app, adapter, connection, connectionCache, upstream, total, infer, queue, overhead,
    transport, excess, afterAdmission: difference(transport.ack_wait_ms, transport.admission_ack_ms),
    applicationExtra: difference(total, upstream),
    captureTransfer: difference(e.capture_ms, capture.resident_total_ms),
    continuous, actionCall, nativeDuration, nativeSteps: window?.steps,
    executionExtra: continuous ? undefined : difference(actionCall, nativeDuration)};
}
