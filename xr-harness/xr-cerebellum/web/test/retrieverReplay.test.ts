import { describe, expect, it } from 'vitest';
import type { ReplayTimeline, ReplayWatcherPoint } from '../src/replayTimeline';
import { replayEntries, keyWatcherIds, inputVideoFrame } from '../src/retrieverReplay';
import { sourceView } from '../src/retrieverDisplay';
function timeline(events: Record<string, unknown>[]): ReplayTimeline {
  return { watcher_history: events.map((event, id) => ({ id, at_ms: Number(event.ts ?? id + 1) * 1000,
    event: { phase: 'watcher_verdict_progress', source: 'reward', step_id: 1, plan_revision: 1, ...event } })) } as unknown as ReplayTimeline;
}
const success = { state: 'complete', success_last: .95, threshold: .9, streak: 1, need: 1 };
describe('retriever replay', () => {
  it('shows all three sources as of a selected R point without later same-timestamp events', () => {
    const t = timeline([
      { ts: 1, source: 'execution_monitor', state: 'ongoing' },
      { ts: 2, source: 'agent_monitor', state: 'ongoing' },
      { ts: 3, ...success },
      { ts: 3, source: 'agent_monitor', state: 'complete' },
      { ts: 4, success_last: .2 },
    ]);
    const rows = replayEntries(t, { history_id: 2, at_ms: 3000 } as ReplayWatcherPoint);
    expect(sourceView(rows, 'reward').verdict?.event.success_last).toBe(.95);
    expect(sourceView(rows, 'execution_monitor').verdict?.event.state).toBe('ongoing');
    expect(sourceView(rows, 'agent_monitor').verdict?.event.state).toBe('ongoing');
    expect(rows.map(r => r.id)).toEqual([0, 1, 2]);
  });
  it('uses original event time when display coordinates are compacted', () => {
    const rows = replayEntries(timeline([{ ts: 10, ...success }, { ts: 20, ...success }]),
      { history_id: 0, at_ms: 1000 } as ReplayWatcherPoint);
    expect(rows.map(r => r.id)).toEqual([0]);
  });
  it('marks confirmed reward once, not threshold equality or incomplete confirmation', () => {
    const t = timeline([{ ...success, success_last: .9 }, { ...success, streak: 1, need: 2 },
      success, success, { state: 'ongoing' }, success, { ...success, plan_revision: 2 }]);
    expect([...keyWatcherIds(t)]).toEqual([2, 5, 6]);
  });
  it('ignores monitor ack states and groups persistent trigger updates', () => {
    const monitor = { source: 'execution_monitor', state: 'error', raw: { decision_ready: true, takeover_trigger_id: 'trigger-1' } };
    const t = timeline([monitor, { source: 'execution_monitor', state: 'ongoing', raw: { decision_ready: false } }, monitor,
      { source: 'execution_monitor', state: 'ongoing', raw: { decision_ready: true } }, monitor]);
    expect([...keyWatcherIds(t)]).toEqual([0]);
    expect(sourceView(replayEntries(t, { history_id: 1, at_ms: 2000 } as ReplayWatcherPoint), 'execution_monitor').verdict?.id).toBe(0);
  });
  it('shows fresh confirmation after explicit continue-observing deadline', () => {
    const t = timeline([success, { phase: 'watcher_review_receipt', review_after: 10 },
      { ...success, observed_from: 9 }, { ...success, observed_from: 11 }]);
    expect([...keyWatcherIds(t)]).toEqual([0, 3]);
  });
  it('retains agent exceptional candidates and applied Plan changes but not transport diagnostics', () => {
    const t = timeline([{ source: 'agent_monitor', phase: 'watcher_diagnostic', reason: 'JSONDecodeError' },
      { source: 'agent_monitor', state: 'mistake' }, { source: 'agent_monitor', state: 'mistake' },
      { source: undefined, phase: 'watcher_plan_applied', operation: 'run_completed' }]);
    expect([...keyWatcherIds(t)]).toEqual([1, 3]);
  });
  it('does not confuse candidate notification with a second judgment', () => {
    expect([...keyWatcherIds(timeline([success, { ...success, phase: 'watcher_review_requested' }]))]).toEqual([0]);
  });
});

describe('playback clock and video input references', () => {
  it('advances and rewinds source results with playback time', () => {
    const t = timeline([{ts:1,success_last:.2},{ts:2,success_last:.8},{ts:3,source:'agent_monitor',state:'complete'}]);
    expect(replayEntries(t, undefined, 2500).length).toBe(2);
    expect(replayEntries(t, undefined, 3500).length).toBe(3);
    expect(replayEntries(t, undefined, 1500).length).toBe(1);
  });
  it('uses indexed source frames and labels fallback instead of inventing exact matches', () => {
    const v = { url_name:'front.mp4',width:640,height:480,fps:10,frames:30,t0_unix_ms:1000,source_frames:{'1200':4} };
    expect(inputVideoFrame(1200,v)?.index).toBe(4);
    expect(inputVideoFrame(1200,v)?.exact).toBe(true);
    expect(inputVideoFrame(1300,v)?.exact).toBe(false);
    expect(inputVideoFrame(900,v)).toBeUndefined();
    expect(inputVideoFrame(4000,v)).toBeUndefined();
    expect(inputVideoFrame(1200)).toBeUndefined();
  });
});
