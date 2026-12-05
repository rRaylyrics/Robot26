import { shallowMount } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import CameraWall from '../src/components/CameraWall.vue';
import type { CerebellumClient } from '../src/api';

afterEach(() => {vi.useRealTimers(); vi.unstubAllGlobals();});

it('uses actual simulation progress and never advances it with wall time or requested speed', async () => {
  vi.useFakeTimers();
  vi.stubGlobal('EventSource', class { close() {} });
  const wrapper = shallowMount(CameraWall, {global: {stubs: {teleport: true, RunStatusStrip: false}}, props: {
    composerStatusTarget: document.createElement('div'),
    activeInstruction: 'Move the block into the basket',
    flow: {key: 'running', text: '运行中', title: '运行中', tone: 'blue'},
    client: {observationStreamUrl: () => '/obs'} as CerebellumClient,
    busy: true, recording: true, startedAt: Date.now()/1000-100,
    recordingClock: {kind: 'simulation', status: 'ready', elapsed_s: 2.75},
  }});
  try {
    expect(wrapper.find('.rec-clock').text()).toBe('00:02');
    expect(wrapper.find('.rec-timer').classes()).toContain('simulation');
    await vi.advanceTimersByTimeAsync(30000);
    expect(wrapper.find('.rec-clock').text()).toBe('00:02');
    await wrapper.setProps({recordingClock: {kind: 'simulation', status: 'ready', elapsed_s: 5.25}});
    expect(wrapper.findAll('.rec-clock').map(clock => clock.text())).toEqual(['00:05', '00:05']);
    expect(wrapper.find('.composer-run-status .vla-instruction-text').text())
      .toBe('Move the block into the basket');
    expect(wrapper.find('.composer-run-status .flow-chip').classes()).toContain('tone-blue');
    await wrapper.setProps({recordingClock: {kind: 'simulation', status: 'unavailable', elapsed_s: 5.25, error: 'stale'}});
    expect(wrapper.find('.rec-clock').text()).toBe('--:--');
    await wrapper.setProps({recordingClock: {kind: 'simulation', status: 'unavailable', elapsed_s: 5.25, holding_last_sample: true, error: 'stale'}});
    await vi.advanceTimersByTimeAsync(3000);
    expect(wrapper.findAll('.rec-clock').map(clock => clock.text())).toEqual(['00:05', '00:05']);
    expect(wrapper.find('.rec-timer').attributes('title')).toContain('stale');
    await wrapper.setProps({recordingClock: null, startedAt: Date.now()/1000-23});
    expect(wrapper.find('.rec-timer').classes()).not.toContain('simulation');
    expect(wrapper.find('.rec-clock').text()).toBe('00:23');
  } finally {wrapper.unmount();}
});
