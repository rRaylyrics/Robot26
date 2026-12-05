// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import { computed, effect, ref, stop } from 'vue';
import { EventFeed } from '../src/events';
import { useWatchLogEntries } from '../src/watchLog';
import { sourceView, rewardSamples } from '../src/retrieverDisplay';
describe('live Retriever rendering data', () => {
  it('invalidates downstream computations for successive batches on the same array and clears on task changes', () => {
    const feed = new EventFeed(); const version = ref(0);
    const entries = useWatchLogEntries({ feed, version });
    const views = computed(() => ['reward','execution_monitor','agent_monitor'].map(source => sourceView(entries.value,source)));
    let values: unknown[] = [];
    const render = effect(() => { values = views.value.map(row => row.verdict?.event.reason); });
    const append = (suffix: string, score: number) => { feed.apply(['reward','execution_monitor','agent_monitor'].map(source => JSON.stringify({phase:'watcher_verdict_progress',source,state:'ongoing',reason:source+suffix,success_last:score})).join('\n')+'\n', false); version.value++; };
    try {
      append('-first', .321); expect(values).toEqual(['reward-first','execution_monitor-first','agent_monitor-first']);
      const first = entries.value;
      append('-updated', .987); expect(values).toEqual(['reward-updated','execution_monitor-updated','agent_monitor-updated']);
      expect(entries.value).not.toBe(first);
      expect(rewardSamples(entries.value).at(-1)?.event.success_last).toBe(.987);
      feed.reset(); version.value++;
      expect(values).toEqual([undefined,undefined,undefined]);
    } finally { stop(render); }
  });
});
