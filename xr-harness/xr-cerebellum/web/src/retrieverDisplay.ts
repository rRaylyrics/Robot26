import { currentLocale, t } from './i18n';
import type { FeedEntry, WatcherEvent } from './events';

export const monitorStates = [
  { id: 'ongoing', label: '继续观察', caption: 'ONGOING' },
  { id: 'success', label: '成功信号', caption: 'SUCCESS' },
  { id: 'failure', label: '执行失败信号', caption: 'FAILURE' },
  { id: 'takeover', label: '接管信号', caption: 'TAKEOVER' },
  { id: 'error', label: t('服务异常'), caption: 'SERVICE ERROR' },
] as const;
export type MonitorState = typeof monitorStates[number]['id'];

/** Monitor acknowledgments and busy notifications are not new model judgments. */
export function isModelVerdict(event?: WatcherEvent): boolean {
  if (!event || event.type !== 'watcher_verdict_progress') return false;
  if (event.source !== 'execution_monitor') return true;
  const raw = event.response;
  return raw?.decision_ready !== false && raw?.model_ran !== false
    && !['observation_ack', 'model_pending', 'model_skipped_busy'].includes(String(raw?.event_type ?? ''));
}

/** Service diagnostics remain distinct from model evidence about task execution. */
export function monitorState(event?: WatcherEvent): MonitorState | undefined {
  if (!event) return;
  if (event.type === 'watcher_diagnostic') return 'error';
  if (!isModelVerdict(event)) return;
  if (event.should_takeover) return 'takeover';
  if (event.state === 'complete') return 'success';
  const pred = (event.effective_pred || event.pred || '').toLowerCase();
  if (['error', 'serving_error'].includes(pred)) return 'error';
  if (['failed', 'failure'].includes(pred) || event.state === 'error' || event.state === 'mistake') return 'failure';
  if (['success', 'successful', 'complete'].includes(pred)) return 'success';
  if (event.state === 'ongoing' || ['on-going', 'ongoing', 'continue'].includes(pred)) return 'ongoing';
}

export function sourceView(entries: FeedEntry[], source: string) {
  const history = entries.filter(row => row.event.source === source);
  const reset = history.map(row => row.event.type).lastIndexOf('watcher_target_reset');
  const current = history.slice(reset + 1);
  const verdict = current.findLast(row => isModelVerdict(row.event));
  const review = current.findLast(row => ['watcher_review_requested', 'watcher_review_receipt'].includes(row.event.type));
  const response = current.findLast(row => isModelVerdict(row.event) || row.event.type === 'watcher_diagnostic');
  const request = current.findLast(row => ['watcher_request', 'watcher_verdict_progress', 'watcher_diagnostic'].includes(row.event.type));
  return { source, history, current, verdict, review, response, request };
}

export function requestLabel(entry?: FeedEntry) {
  if (!entry) return t('等待采样');
  if (entry.event.type === 'watcher_diagnostic') return t('服务异常');
  if (entry.event.type === 'watcher_verdict_progress') return isModelVerdict(entry.event) ? t('已返回') : t('等待有效判定');
  return entry.event.status === 'pending' ? t('请求中 · 保留最新待处理观测') : t('请求中');
}

export function observationTime(entry?: FeedEntry): number | undefined {
  if (!entry) return;
  return typeof entry.event.observed_at === 'number' ? entry.event.observed_at * 1000 : entry.at;
}
export function timeLabel(value?: number) {
  return value === undefined ? '—' : new Date(value).toLocaleTimeString(currentLocale.value, { hour12: false });
}

/** Keep historical windows, but never connect scores across a target reset. */
export function rewardSamples(entries: FeedEntry[]) {
  let generation = 0;
  let target: string | undefined;
  return entries.filter(row => row.event.source === 'reward').flatMap(row => {
    const e = row.event;
    if (e.type === 'watcher_target_reset') { generation++; target = undefined; return []; }
    if (e.type !== 'watcher_verdict_progress' || typeof e.success_last !== 'number' || !Number.isFinite(e.success_last)) return [];
    const next = JSON.stringify([e.step_id, e.plan_revision, e.authority_epoch, e.correction_episode]);
    if (target !== undefined && target !== next) generation++;
    target = next;
    return [{ ...row, generation, time: observationTime(row)! }];
  }).slice(-60);
}
