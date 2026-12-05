import { describe, expect, it } from 'vitest';
import { parseEvent, type FeedEntry } from '../src/events';
import { monitorState, rewardSamples, sourceView } from '../src/retrieverDisplay';
function row(id: number, fields: Record<string, unknown>): FeedEntry {
  const line = JSON.stringify({ phase: 'watcher_verdict_progress', source: 'reward', observed_at: id, success_last: .4, ...fields });
  return { id, at: id * 1000, event: parseEvent(line), line };
}
describe('retriever display', () => {
  it('preserves reward history when another source changes revision or reward resets', () => {
    const entries = [row(1, { plan_revision: 1 }), row(2, { source: 'execution_monitor', plan_revision: 2 }), row(3, { phase: 'watcher_target_reset' })];
    expect(rewardSamples(entries).map(e => e.id)).toEqual([1]);
    expect(sourceView(entries, 'reward').verdict).toBeUndefined();
    entries.push(row(4, { plan_revision: 2 }));
    expect(rewardSamples(entries).map(e => e.generation)).toEqual([0, 1]);
  });
  it('splits changed targets even if the reset line has fallen out of the log window', () => {
    expect(rewardSamples([row(1, { plan_revision: 1 }), row(2, { plan_revision: 2 })]).map(e => e.generation)).toEqual([0, 1]);
  });
  it('plots success without requiring progress and reads display-only raw progress', () => {
    expect(rewardSamples([row(1, {})])).toHaveLength(1);
    const entry = row(2, { raw: { progress: [.8, .3] }, threshold: .95 });
    expect(entry.event.progress_last).toBe(.3);
    expect(entry.event.threshold).toBe(.95);
    expect(entry.event.state).toBeUndefined();
  });
  it('keeps service errors distinct from execution and takeover signals', () => {
    expect(monitorState({ type: 'watcher_diagnostic' })).toBe('error');
    expect(monitorState({ type: 'watcher_verdict_progress', state: 'error', pred: 'failed' })).toBe('failure');
    expect(monitorState({ type: 'watcher_verdict_progress', state: 'error', should_takeover: true })).toBe('takeover');
    expect(monitorState({ type: 'watcher_verdict_progress', state: 'complete' })).toBe('success');
    expect(monitorState({ type: 'watcher_request' })).toBeUndefined();
  });
  it('retains the last monitor response while a new request is in flight', () => {
    const entries = [row(1, { source: 'execution_monitor', state: 'complete' }), row(2, { source: 'execution_monitor', phase: 'watcher_request' })];
    const view = sourceView(entries, 'execution_monitor');
    expect(view.request?.id).toBe(2);
    expect(monitorState(view.response?.event)).toBe('success');
  });
});
