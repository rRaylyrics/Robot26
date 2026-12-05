import { parseEvent, type FeedEntry } from './events';
import type { ReplayTimeline, ReplayWatcherPoint } from './replayTimeline';
import { isModelVerdict } from './retrieverDisplay';

export const retrieverSources = ['reward', 'execution_monitor', 'agent_monitor'];

/** Source order breaks equal-millisecond ties, so selecting a point cannot reveal a later event. */
export function replayEntries(timeline: ReplayTimeline, selected?: ReplayWatcherPoint, atMs?: number): FeedEntry[] {
  const history = timeline.watcher_history ?? [];
  const anchor = atMs === undefined && selected ? history.find(row => row.id === selected.history_id) : undefined;
  const cutoff = atMs ?? anchor?.at_ms ?? selected?.at_ms ?? Infinity;
  return history.filter(row => row.at_ms !== null && (row.at_ms < cutoff
    || (row.at_ms === cutoff && (!anchor || row.id <= anchor.id))))
    .map(row => ({ id: row.id, at: row.at_ms!, line: JSON.stringify(row.event), event: parseEvent(JSON.stringify(row.event)) }))
    .sort((a, b) => a.at - b.at || a.id - b.id);
}

/** Presentation-only candidate grouping. No judgment, mail, or execution state is changed. */
export function keyWatcherIds(timeline: ReplayTimeline): Set<number> {
  const keep = new Set<number>();
  const states = new Map<string, string>();
  const triggers = new Map<string, Set<string>>();
  const rearm = new Map<string, number>();
  for (const row of replayEntries(timeline)) {
    const e = row.event;
    if (e.type === 'watcher_plan_applied') { keep.add(row.id); continue; }
    if (!e.source || !retrieverSources.includes(e.source)) continue;
    const target = JSON.stringify([e.source, e.watcher_instance, e.step_id, e.plan_revision,
      e.runtime_revision, e.authority_epoch, e.correction_episode]);
    if (e.type === 'watcher_target_reset') {
      for (const key of new Set([...states.keys(), ...triggers.keys(), ...rearm.keys()])) if (key.startsWith(`["${e.source}",`)) {
        states.delete(key); triggers.delete(key); rearm.delete(key);
      }
      continue;
    }
    if (e.type === 'watcher_review_receipt' && e.review_after !== undefined) {
      rearm.set(target, e.review_after); continue;
    }
    if (!isModelVerdict(e)) continue;
    const boundary = rearm.get(target);
    if (boundary !== undefined && (e.observed_from ?? e.observed_at ?? 0) >= boundary) {
      states.delete(target); triggers.delete(target); rearm.delete(target);
    }
    if (e.state === 'ongoing') { states.delete(target); continue; }
    if (!['complete', 'mistake', 'error'].includes(e.state ?? '')) continue;
    if (e.source === 'reward' && (e.state !== 'complete' || e.success_last === undefined
      || e.threshold === undefined || e.success_last <= e.threshold || (e.streak ?? 0) < (e.need ?? 1))) continue;
    const trigger = e.response?.takeover_trigger_id;
    if (typeof trigger === 'string' && trigger) {
      const seen = triggers.get(target) ?? new Set<string>();
      if (seen.has(trigger)) continue;
      seen.add(trigger); triggers.set(target, seen);
    } else if (states.get(target) === e.state) continue;
    states.set(target, e.state!);
    keep.add(row.id);
  }
  return keep;
}

export function watcherLetter(point: ReplayWatcherPoint): string {
  return ({ reward: 'R', execution_monitor: 'M', agent_monitor: 'A' } as Record<string, string>)[point.judge ?? '']
    ?? (point.phase === 'watcher_plan_applied' ? '脑' : '');
}

/** Exact source-frame match when indexed; older videos offer an explicitly approximate reference. */
export function inputVideoFrame(stamp: number | undefined, video?: import('./replayTimeline').ReplayVideoInfo, t0?: number) {
  if (!video || stamp === undefined || video.fps <= 0 || video.frames <= 0) return;
  const exact = video.source_frames?.[String(stamp)];
  if (exact !== undefined && exact >= 0 && exact < video.frames) return { index: exact, exact: true, seconds: (exact + .05) / video.fps };
  const start = video.t0_unix_ms ?? t0;
  if (start === undefined || stamp < start || stamp >= start + video.frames / video.fps * 1000) return;
  const index = Math.min(video.frames - 1, Math.max(0, Math.round((stamp - start) * video.fps / 1000)));
  return { index, exact: false, seconds: (index + .05) / video.fps };
}
