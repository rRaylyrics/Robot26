import { describe, expect, it } from 'vitest';
import { parseEvent, describeEvent } from '../src/events';

describe('Retriever watcher evidence display', () => {
  it('renders complete as a candidate, never an applied Plan step', () => {
    const event = parseEvent(JSON.stringify({ phase: 'watcher_verdict_progress', source: 'reward',
      state: 'complete', success_last: 0.99, streak: 2, need: 2, observed_at: 123 }));
    expect(event.source).toBe('reward');
    expect(event.success_last).toBe(.99);
    expect(describeEvent(event)).toContain('成功候选，待大脑复核');
  });
  it('preserves a re-review deadline and independent source identity', () => {
    const event = parseEvent(JSON.stringify({ phase: 'watcher_review_receipt', source: 'agent_monitor',
      event_id: 'event-1', state: 'complete', review_after: 1234 }));
    expect(event.review_after).toBe(1234);
    expect(describeEvent(event)).toContain('等待再次复核');
    expect(describeEvent(event)).toContain('agent_monitor');
  });
});
