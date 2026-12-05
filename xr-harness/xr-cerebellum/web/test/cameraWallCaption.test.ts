import { mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CameraWall from '../src/components/CameraWall.vue';
import type { CerebellumClient, System0StatePayload } from '../src/api';

function state(camera_streams: System0StatePayload['camera_streams']): System0StatePayload {
  return {
    selected: 'desktop', motion_addr: 'desktop:50055', options: [], machines: [], camera_streams,
    selected_profile: { id: 'desktop', label: 'Desktop', kind: 'dual_arm', status: 'deployed',
      connection: { motion_addr: 'desktop:50055', configured: true }, scenes: [], scene_switch_mode: 'none' },
  } as unknown as System0StatePayload;
}

/** 题注不碰网络；client 只满足 props 类型。 */
const client = { observationStreamUrl: () => '/observation/stream' } as CerebellumClient;
function mountWall(system0: System0StatePayload) {
  return mount(CameraWall, { props: { system0, client, busy: false } });
}

const adapterStreams = [
  { id: 'camera_left', stream_id: 'left_wrist_rgb', role: 'left_wrist',
    label: 'left_wrist_view RGB 图像', whep_url: 'http://192.0.2.133:25938/live/0/whep' },
  { id: 'camera_front', stream_id: 'front_rgb', role: 'head',
    label: 'primary_front_view RGB 图像', whep_url: 'http://192.0.2.133:25938/live/1/whep' },
  { id: 'camera_right', stream_id: 'right_wrist_rgb', role: 'right_wrist',
    label: 'right_wrist_view RGB 图像', whep_url: 'http://192.0.2.133:25938/live/2/whep' },
] as System0StatePayload['camera_streams'];

// 组件挂载即尝试 WHEP；题注是纯展示，媒体连接在这里一律桩掉。
beforeEach(() => {
  vi.stubGlobal('EventSource', class { close() {} });
  vi.stubGlobal('RTCPeerConnection', class {
    addTransceiver() {} createDataChannel() { return {}; } close() {}
    setLocalDescription() { return Promise.resolve(); } setRemoteDescription() { return Promise.resolve(); }
    addIceCandidate() { return Promise.resolve(); } addEventListener() {}
  });
});
afterEach(() => vi.unstubAllGlobals());

describe('camera wall captions', () => {
  it('uses native mount labels ahead of legacy bimanual slot captions', () => {
    const wrapper = mountWall(state([
      {id:'camera_front',stream_id:'front',role:'head',label:'raw',display_label:'左侧外部相机',whep_url:''},
      {id:'camera_right',stream_id:'right',role:'right_wrist',label:'raw',display_label:'右侧外部相机',whep_url:''},
    ] as System0StatePayload['camera_streams']));
    const captions = wrapper.findAll('figcaption').map(node=>node.text());
    expect(captions[0]).toContain('左侧外部相机');
    expect(captions[1]).toContain('右侧外部相机');
    expect(wrapper.text()).not.toContain('右臂');
    wrapper.unmount();
  });
  it('names the three tiles by position instead of echoing the adapter stream label', () => {
    // 服务端的 label 是流名（「… RGB 图像」），题注要的是操作员认画面用的方位。
    const wrapper = mountWall(state(adapterStreams));
    const captions = wrapper.findAll('figcaption').map((node) => node.text());
    expect(captions[0]).toContain('左臂');
    expect(captions[1]).toContain('正前方');
    expect(captions[2]).toContain('右臂');
    expect(wrapper.text()).not.toContain('RGB 图像');
    wrapper.unmount();
  });

  it('keeps the stream URL out of the caption and makes it a hover title', () => {
    // 地址是排障信息：占三行把画面挤小不值当，挂到悬停上就够。
    const wrapper = mountWall(state(adapterStreams));
    expect(wrapper.text()).not.toContain('192.0.2.133');
    const side = wrapper.findAll('.wrist-fig .fig-side');
    expect(side[0]!.attributes('title')).toBe('http://192.0.2.133:25938/live/0/whep');
    wrapper.unmount();
  });

  it('uses an overlay for all three captions and keeps annotation on the front view', async () => {
    const wrapper = mountWall(state(adapterStreams));
    expect(wrapper.findAll('.camera-caption.wrist-fig')).toHaveLength(2);
    expect(wrapper.find('.capture').exists()).toBe(false);
    await wrapper.setProps({ showAnnotationButton: true });
    expect(wrapper.get('.camera-caption.face-fig button').text()).toBe('标注');
    expect(wrapper.findAll('.camera-caption.wrist-fig button')).toHaveLength(0);
    wrapper.unmount();
  });

  it('keeps familiar role captions when only two cameras exist', () => {
    const wrapper = mountWall(state([
      { id: 'camera_front', stream_id: 'front_rgb', role: 'head', label: 'Head Cam RGB 图像', whep_url: '' },
      { id: 'camera_left', stream_id: 'left_wrist_rgb', role: 'left_wrist', label: 'wrist', whep_url: '' },
    ] as System0StatePayload['camera_streams']));
    const captions = wrapper.findAll('figcaption').map((node) => node.text());
    expect(captions[0]).toContain('左臂');
    expect(captions[1]).toContain('正前方');
    expect(wrapper.text()).not.toContain('RGB 图像');
    expect(wrapper.text()).not.toContain('Head Cam');
    wrapper.unmount();
  });

  it('uses the actual single-arm camera roles instead of inventing a right arm', () => {
    const wrapper = mountWall(state([
      { id: 'camera_front', stream_id: 'camera_front', role: 'external_left', label: 'exterior_1_cam', whep_url: '' },
      { id: 'camera_left', stream_id: 'camera_left', role: 'wrist', label: 'wrist_cam', whep_url: '' },
      { id: 'camera_right', stream_id: 'camera_right', role: 'external_right', label: 'exterior_2_cam', whep_url: '' },
    ] as System0StatePayload['camera_streams']));
    const captions = wrapper.findAll('figcaption').map(node => node.text());
    ['左侧外部相机', '腕部相机', '右侧外部相机'].forEach((label, index) =>
      expect(captions[index]).toContain(label));
    wrapper.unmount();
  });

  it('lays out extra declared cameras and renders only the selected views and details', async () => {
    const streams = [...(adapterStreams ?? []),
      { id: 'camera_overhead', stream_id: 'overhead', role: 'overhead', label: 'Overhead', whep_url: '' },
      { id: 'camera_loading_bay', stream_id: 'loading_bay', role: 'external', label: 'Loading bay', whep_url: '' },
    ];
    const wrapper = mountWall(state(streams));
    try {
      expect(wrapper.findAll('.tile')).toHaveLength(5);
      expect(wrapper.get('.grid').attributes('style')).toContain('--camera-column-count: 5');
      await wrapper.setProps({ layout: 'square' });
      expect(wrapper.get('.grid').attributes('style')).toContain('--camera-column-count: 3');
      await wrapper.setProps({ layout: 'triple' });
      expect(wrapper.get('.grid').attributes('style')).toContain('--camera-column-count: 2');
      const rows = () => wrapper.findAll<HTMLElement>('.tile').map(tile => tile.element.style.gridRow);
      expect(rows()).toEqual(['1', '1', '2', '2', '3']);
      await wrapper.setProps({ cameraIds: ['camera_left', 'camera_front', 'camera_right', 'camera_overhead'] });
      expect(rows()).toEqual(['1', '1', '2', '3']);
      await wrapper.setProps({ cameraIds: ['camera_overhead', 'camera_front'], showCameraNames: false, showCameraFps: false });
      expect(wrapper.findAll('.tile').map(tile => tile.attributes('data-camera-id'))).toEqual(['camera_overhead', 'camera_front']);
      expect(wrapper.get('.grid').attributes('style')).toContain('--camera-column-count: 1');
      await wrapper.setProps({ layout: 'single', cameraIds: ['camera_front', 'camera_right'] });
      expect(rows()).toEqual(['1', '1']);
      expect(wrapper.findAll<HTMLElement>('.tile').map(tile => tile.element.style.getPropertyValue('--camera-width-share')))
        .toEqual([String(4 / 7), String(3 / 7)]);
      expect(wrapper.findAll('.camera-name, .fps-chip')).toHaveLength(0);
      expect(wrapper.find('figcaption').exists()).toBe(false);
      await wrapper.setProps({ showAnnotationButton: true });
      expect(wrapper.findAll('figcaption')).toHaveLength(1);
      expect(wrapper.find('.capture').exists()).toBe(true);
      await wrapper.setProps({ showAnnotationButton: false });
      expect(wrapper.find('figcaption').exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });
});

describe('录制计时（跳过任务暂停）', () => {
  // 计时器读 Date.now()：用假时钟让「暂停不动、恢复继续」可断言。
  const startedAt = 1_700_000_000; // unix 秒
  function mountTimer(opts: { skipPause: boolean; paused?: boolean }) {
    return mount(CameraWall, {
      props: {
        system0: state([]), client, busy: true, recording: true,
        startedAt, recordSkipPause: opts.skipPause, paused: opts.paused ?? false,
      },
    });
  }
  const clockText = (w: ReturnType<typeof mountTimer>): string =>
    w.find('.rec-clock').text();

  beforeEach(() => {
  vi.stubGlobal('EventSource', class { close() {} });
    vi.useFakeTimers();
    vi.setSystemTime(startedAt * 1000);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('勾了跳过暂停：暂停期间计时冻结，恢复后继续且不回退', async () => {
    const w = mountTimer({ skipPause: true });
    await vi.advanceTimersByTimeAsync(5000);
    expect(clockText(w)).toBe('00:05');
    await w.setProps({ paused: true });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(clockText(w)).toBe('00:05');
    await w.setProps({ paused: false });
    await vi.advanceTimersByTimeAsync(2000);
    // 暂停的 10 秒不计入：5s 之前 + 现在 2s = 7s。
    expect(clockText(w)).toBe('00:07');
  });

  it('没勾跳过暂停：暂停与否都按墙钟走', async () => {
    const w = mountTimer({ skipPause: false });
    await vi.advanceTimersByTimeAsync(2000);
    await w.setProps({ paused: true });
    await vi.advanceTimersByTimeAsync(3000);
    expect(clockText(w)).toBe('00:05');
    await w.setProps({ paused: false });
    await vi.advanceTimersByTimeAsync(1000);
    expect(clockText(w)).toBe('00:06');
  });

  it('老服务器无此键（null）：按未勾选处理', async () => {
    const w = mount(CameraWall, {
      props: { system0: state([]), client, busy: true, recording: true,
        startedAt, recordSkipPause: null, paused: true },
    });
    await vi.advanceTimersByTimeAsync(4000);
    expect(clockText(w)).toBe('00:04');
  });
});
