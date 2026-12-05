import { describe, expect, it } from 'vitest';
import { mount } from '@vue/test-utils';
import ReplayTimeline from '../src/components/ReplayTimeline.vue';
import type { ReplayInstructionChange, ReplayTimeline as ReplayTimelineData } from '../src/replayTimeline';

const START = 1_750_000_000_000;

function change(over: Partial<ReplayInstructionChange>): ReplayInstructionChange {
  return {
    id: 'instruction-change-1', index: 0, category: 'manual_edit',
    subtype: null, category_basis: 'plan operation=replace', status: 'applied',
    old: null, new: null, old_text: 'A', new_text: 'B',
    revision: 2, correction_episode: null, parent_goal_id: null,
    session_id: 's-1', request_id: 'load-2', source_request_id: null,
    reason: 'instruction_changed', source: 'monitor',
    requested_ms: START + 5_000, requested_time_source: 'requested_at_unix_ms',
    requested_estimated: false, applied_ms: START + 6_000,
    applied_time_source: 'ack_received_at_unix_ms',
    effective_ms: START + 10_000, effective_end_ms: START + 20_000,
    effective_time_source: 'rtc_chunk_window', effective_estimated: false,
    timing: 'measured', cycle: 2, window_cycle: 2, physical_order: 0,
    events: [], race: null, ...over,
  };
}

function timeline(changes: ReplayInstructionChange[]): ReplayTimelineData {
  return {
    task_id: 'run-x', duration_s: 60,
    started_at_unix_ms: START, ended_at_unix_ms: START + 60_000,
    instructions: [
      { index: 0, text: 'A', start_ms: START, end_ms: START + 10_000, verdict: null, corrections: 0 },
      { index: 1, text: 'B', start_ms: START + 10_000, end_ms: START + 60_000, verdict: null, corrections: 0 },
    ],
    instruction_changes: changes,
    instruction_effective: [],
    actions: [], watchers: [], videos: {}, video_t0_ms: null,
    samples: 0, voice: [], takeover_samples: 0, frame_samples: [],
    motion: null, idle_ranges: [], mails: [],
  };
}

describe('ReplayTimeline · 指令变更标记', () => {
  it('renders measured and cancelled markers with category/status classes', () => {
    const wrapper = mount(ReplayTimeline, {
      props: {
        timeline: timeline([
          change({}),
          change({
            id: 'instruction-change-2', index: 1, category: 'plan_step',
            status: 'cancelled', requested_ms: START + 30_000,
            applied_ms: null, effective_ms: null, effective_end_ms: null,
            timing: 'unknown', old_text: 'B', new_text: 'C',
          }),
        ]),
        playSec: 0, durationS: 60,
      },
    });
    const markers = wrapper.findAll('.tl-change-marker');
    expect(markers).toHaveLength(2);
    expect(markers[0]!.classes()).toContain('manual_edit');
    expect(markers[0]!.classes()).toContain('applied');
    expect(markers[0]!.classes()).toContain('measured');
    expect(markers[0]!.text()).toBe('编');
    expect(markers[1]!.classes()).toContain('plan_step');
    expect(markers[1]!.classes()).toContain('cancelled');
    expect(markers[1]!.classes()).toContain('unmeasured');
    expect(markers[1]!.text()).toBe('步');
    // Request ticks are visible independently of the measured effective dot.
    expect(wrapper.findAll('.tl-change-request')).toHaveLength(2);
  });

  it('clicking a marker emits the instruction-change selection', async () => {
    const item = change({});
    const wrapper = mount(ReplayTimeline, {
      props: { timeline: timeline([item]), playSec: 0, durationS: 60 },
    });
    await wrapper.find('.tl-change-marker').trigger('click');
    const selected = wrapper.emitted('select')!;
    expect(selected[0]![0]).toMatchObject({ kind: 'instruction-change', item });
  });
});
