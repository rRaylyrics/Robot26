import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils';
import ReplayView from '../src/components/ReplayView.vue';
import ReplayTimelineTracks from '../src/components/ReplayTimeline.vue';

let wrapper: VueWrapper;
afterEach(() => { wrapper?.unmount(); vi.restoreAllMocks(); vi.useRealTimers(); });

it('keeps archived video, compact progress, audit seek and natural end on the same clock', async () => {
  vi.useFakeTimers();
  const paused = new WeakMap<HTMLMediaElement, boolean>();
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(function (this: HTMLMediaElement) {
    paused.set(this, false); return Promise.resolve();
  });
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(function (this: HTMLMediaElement) {
    paused.set(this, true);
  });
  vi.spyOn(HTMLMediaElement.prototype, 'paused', 'get').mockImplementation(function (this: HTMLMediaElement) {
    return paused.get(this) ?? true;
  });
  vi.spyOn(HTMLMediaElement.prototype, 'duration', 'get').mockReturnValue(9.511);
  vi.spyOn(HTMLMediaElement.prototype, 'readyState', 'get').mockReturnValue(4);
  const origin = 1794759544086;
  const timeline = {
    task_id: 'archived-g-rtc', started_at_unix_ms: 1794759539483,
    ended_at_unix_ms: 1794759553502, duration_s: 14.019, video_t0_ms: origin,
    videos: Object.fromEntries(['left', 'front', 'right'].map(camera => [camera, {
      url_name: `${camera}.mp4`, frames: 96, fps: 10.089209855565, placement: 'vfr', time_axis: 'compressed',
    }])),
    samples: 96, instructions: [], actions: [], watchers: [], voice: [], takeover_samples: 0,
    frame_samples: [], motion: null, idle_ranges: [], mails: [],
    video_skip: { ranges: [
      { start_ms: 1794759536761, end_ms: 1794759544035, kinds: ['vla_wait'] },
      { start_ms: 1794759553612, end_ms: 1794759553684, kinds: ['vla_wait'] },
    ] },
  };
  const client = {
    recordingTimeline: async () => timeline, recordingManifest: async () => null,
    events: async () => ({ events: [] }), settings: async () => ({ settings: {} }),
    uploadQueueStatus: async () => ({ items: [] }), recordingVideoUrl: (_task: string, camera: string) => `/video/${camera}.mp4`,
  } as never;
  wrapper = shallowMount(ReplayView, { props: { client, taskId: timeline.task_id, playlist: null } });
  await flushPromises();
  const tracks = () => wrapper.findComponent(ReplayTimelineTracks);
  const front = wrapper.find('video[src="/video/front.mp4"]:not(.standby)').element as HTMLVideoElement;
  for (const video of wrapper.findAll('video:not(.standby)')) await video.trigger('loadedmetadata');
  const button = (text: string) => wrapper.findAll('button').find(b => b.text().includes(text))!;
  await button('播放').trigger('click');
  front.currentTime = .2;
  await vi.advanceTimersByTimeAsync(200);
  expect(tracks().props('playSec')).toBeCloseTo(.251, 3);
  front.currentTime = 5;
  await vi.advanceTimersByTimeAsync(200);
  expect(tracks().props('playSec')).toBeCloseTo(5.051, 3);
  expect(tracks().props('playSec')).toBeLessThan(tracks().props('durationS'));
  await button('连贯动作').trigger('click');
  expect(front.currentTime).toBeCloseTo(5, 3);
  expect(tracks().props('playSec')).toBeCloseTo(9.603, 3);
  await button('连贯动作').trigger('click');
  expect(front.currentTime).toBeCloseTo(5, 3);
  tracks().vm.$emit('seek', 2.051);
  await flushPromises();
  expect(front.currentTime).toBeCloseTo(2, 3);
  front.currentTime = 9.511;
  await wrapper.find('video[src="/video/front.mp4"]:not(.standby)').trigger('ended');
  expect(tracks().props('playSec')).toBe(tracks().props('durationS'));
  expect(wrapper.find('.rv-progress .fill').attributes('style')).toContain('100%');
  expect(wrapper.findAll('video').every(v => (v.element as HTMLVideoElement).paused)).toBe(true);
  expect(button('播放').exists()).toBe(true);
});
