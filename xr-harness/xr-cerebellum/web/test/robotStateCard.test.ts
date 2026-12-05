// @vitest-environment happy-dom
/** RobotStateCard 夹爪百分比归一化（2026-09-19）：厂商原始量程 0~1.53（弧度，
 *  0=闭合、1.53=全开），直乘 100 的旧口径全开会显示 153%、失能冻结的负漂移
 *  会显示负数。归一口径 = 「开度%」（0=闭合、100=全开）——clamp 进量程再折算，
 *  缺值如实显示「—」。 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { nextTick } from 'vue';
import type { StatePayload } from '../src/api';
import { cacheState, stopCacheStream } from '../src/cacheStream';
import RobotStateCard from '../src/components/RobotStateCard.vue';

afterEach(() => { stopCacheStream(); cacheState.robot = null; });

function payloadWithGripper(v: number | undefined): StatePayload {
  const arm = {
    end_pose: [0, 0, 0],
    gripper: v,
    joints_pos: [],
    joints_vel: [],
    wrench_local: [],
  };
  return {
    ok: true,
    busy: false,
    paused: false,
    robot: {
      timestamp_unix_ms: 0,
      backend: 'stub',
      busy: false,
      left: arm,
      right: { ...arm },
      last_stop_reason: '',
      error: '',
    },
  } as unknown as StatePayload;
}

describe('RobotStateCard · 夹爪开度%（0~1.53 归一）', () => {
  it('uses each sampled arm range ahead of a legacy profile fallback', async () => {
    const value = payloadWithGripper(1);
    Object.assign(value.robot!.left,{gripper_range:[0,1],gripper_unit:'normalized_0_1'});
    Object.assign(value.robot!.right,{gripper:.02,gripper_range:[0,.04],gripper_unit:'m'});
    const client = {state:async()=>value} as never;
    const wrapper = mount(RobotStateCard,{props:{client,busy:false,gripperRange:[0,1.53]}});
    await flushPromises();
    expect(wrapper.findAll('.arm')[0]!.text()).toContain('100%');
    expect(wrapper.findAll('.arm')[1]!.text()).toContain('50%');
    wrapper.unmount();
  });
  it('uses the selected machine range and omits an absent arm', async () => {
    const value = payloadWithGripper(1);
    value.robot!.right.end_pose = [];
    const client = { state: async () => value } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false, gripperRange: [0, 1] } });
    await flushPromises();
    expect(wrapper.findAll('.arm')).toHaveLength(1);
    expect(wrapper.find('.arm').text()).toContain('100%');
    wrapper.unmount();
  });
  it.each([
    [undefined, '—'],
    [-0.05, '0%'],
    [0, '0%'],
    [0.765, '50%'],
    [1.53, '100%'],
    [1.7, '100%'],
  ] as Array<[number | undefined, string]>)('原始值 %s → 显示 %s', async (raw, expected) => {
    const client = { state: async () => payloadWithGripper(raw) } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false } });
    await flushPromises();
    // 左臂第一块：夹爪格式值落在这条 kv 的 code 里。
    expect(wrapper.findAll('.arm')[0]!.text()).toContain(expected);
    wrapper.unmount();
  });
});

describe('RobotStateCard · 状态流错误与恢复', () => {
  it('缓存流拿到新鲜 robot 后清掉一次 /state 的旧错误', async () => {
    const failed = {
      ...payloadWithGripper(undefined),
      robot: null,
      robot_error: 'TimeoutError: platform observation deadline exceeded',
    } as StatePayload;
    const client = {
      state: async () => failed,
      cacheStreamUrl: () => 'http://127.0.0.1:1/cache/stream',
    } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false } });
    await flushPromises();
    expect(wrapper.find('.error-box').text()).toContain(
      'platform observation deadline exceeded');

    cacheState.connected = true;
    cacheState.robot = { robot: payloadWithGripper(0.765).robot };
    await nextTick();
    await flushPromises();

    expect(wrapper.find('.error-box').exists()).toBe(false);
    expect(wrapper.findAll('.arm')[0]!.text()).toContain('50%');
    wrapper.unmount();
    stopCacheStream();
    cacheState.robot = null;
  });

  it('缓存流仍报告当前错误时不隐藏', async () => {
    const client = {
      state: async () => payloadWithGripper(0.765),
      cacheStreamUrl: () => 'http://127.0.0.1:1/cache/stream',
    } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false } });
    await flushPromises();

    cacheState.connected = true;
    cacheState.robot = {
      robot: null,
      robot_error: 'TimeoutError: platform observation deadline exceeded',
    };
    await nextTick();
    await flushPromises();

    expect(wrapper.find('.error-box').text()).toContain(
      'platform observation deadline exceeded');
    wrapper.unmount();
    stopCacheStream();
    cacheState.robot = null;
  });

  it('SSE 接管后，迟到的旧 /state 错误不覆盖已恢复状态', async () => {
    stopCacheStream();
    cacheState.active = false;
    cacheState.robot = null;
    let resolveState!: (value: StatePayload) => void;
    const pending = new Promise<StatePayload>((resolve) => {
      resolveState = resolve;
    });
    const client = {
      state: () => pending,
      cacheStreamUrl: () => 'http://127.0.0.1:1/cache/stream',
    } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false } });
    await nextTick();

    // Shared stream takes over while the fallback request is still in flight.
    cacheState.active = true;
    cacheState.connected = true;
    cacheState.robot = { robot: payloadWithGripper(0.765).robot, robot_error: null };
    await nextTick();

    resolveState({
      ...payloadWithGripper(undefined),
      robot: null,
      robot_error: 'TimeoutError: platform observation deadline exceeded',
    } as StatePayload);
    await flushPromises();

    expect(wrapper.find('.error-box').exists()).toBe(false);
    expect(wrapper.findAll('.arm')[0]!.text()).toContain('50%');
    wrapper.unmount();
    stopCacheStream();
    cacheState.robot = null;
  });

  it('共享流明确回传 robot_error:null 时清除旧错误', async () => {
    stopCacheStream();
    cacheState.active = false;
    cacheState.robot = null;
    const failed = {
      ...payloadWithGripper(undefined),
      robot: null,
      robot_error: 'TimeoutError: platform observation deadline exceeded',
    } as StatePayload;
    const client = {
      state: async () => failed,
      cacheStreamUrl: () => 'http://127.0.0.1:1/cache/stream',
    } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false } });
    await flushPromises();
    expect(wrapper.find('.error-box').exists()).toBe(true);

    cacheState.connected = true;
    cacheState.robot = { robot: null, robot_error: null };
    await nextTick();
    await flushPromises();

    expect(wrapper.find('.error-box').exists()).toBe(false);
    wrapper.unmount();
    stopCacheStream();
    cacheState.robot = null;
  });
});

it('shows reset loading without stale poses or a gRPC error and recovers on fresh data', async () => {
  stopCacheStream(); cacheState.active = false; cacheState.robot = null;
  const client = { state: async () => payloadWithGripper(0.765),
    cacheStreamUrl: () => 'http://127.0.0.1:1/cache/stream' } as never;
  const wrapper = mount(RobotStateCard, { props: { client, busy: false } });
  await flushPromises();
  expect(wrapper.findAll('.arm')).toHaveLength(2);
  cacheState.connected = true;
  cacheState.robot = { robot: null, robot_error: null, robot_loading: '场景切换中' };
  await nextTick();
  expect(wrapper.text()).toContain('场景切换中');
  expect(wrapper.find('.error-box').exists()).toBe(false);
  expect(wrapper.findAll('.arm')).toHaveLength(0);
  cacheState.robot = { robot: payloadWithGripper(0).robot, robot_loading: null };
  await nextTick();
  expect(wrapper.text()).not.toContain('场景切换中');
  expect(wrapper.findAll('.arm')).toHaveLength(2);
  wrapper.unmount(); stopCacheStream(); cacheState.robot = null;
});

describe('RobotStateCard · 当前设备与可信读数', () => {
  function devicePayload(id: string, gripper = 0.765): StatePayload {
    const value = payloadWithGripper(gripper);
    value.robot!.system0 = id;
    return value;
  }

  it('切设备立即清空旧读数，忽略旧设备的迟到推送', async () => {
    cacheState.active = true; cacheState.connected = true;
    cacheState.robot = { robot: devicePayload('a').robot };
    const wrapper = mount(RobotStateCard, { props: { client: {} as never, busy: false, executionId: 'a' } });
    expect(wrapper.find('.gripper strong').text()).toBe('50%');
    await wrapper.setProps({ executionId: 'b' });
    expect(wrapper.findAll('.arm')).toHaveLength(0);
    cacheState.robot = { robot: devicePayload('a').robot };
    await nextTick();
    expect(wrapper.findAll('.arm')).toHaveLength(0);
    cacheState.robot = { robot: devicePayload('b', 1.53).robot };
    await nextTick();
    expect(wrapper.find('.gripper strong').text()).toBe('100%');
    cacheState.robot = { robot: devicePayload('a').robot };
    await nextTick();
    expect(wrapper.find('.gripper strong').text()).toBe('100%');
    wrapper.unmount();
  });

  it('切设备后忽略在途旧请求，即使响应没有设备读数', async () => {
    let resolveState!: (value: StatePayload) => void;
    const client = { state: () => new Promise<StatePayload>(resolve => { resolveState = resolve; }) } as never;
    const wrapper = mount(RobotStateCard, { props: { client, busy: false, executionId: 'a' } });
    await wrapper.setProps({ executionId: 'b' });
    resolveState({ ...devicePayload('a'), robot: null, robot_error: 'old device failed' });
    await flushPromises();
    expect(wrapper.find('.error-box').exists()).toBe(false);
    expect(wrapper.findAll('.arm')).toHaveLength(0);
    wrapper.unmount();
  });

  it('切执行端时推送断线，从 /state 读取当前设备，收到其推送后交回', async () => {
    cacheState.active = true;
    cacheState.connected = true;
    cacheState.robot = { robot: devicePayload('sim').robot };
    let finish!: (value: StatePayload) => void;
    const state = vi.fn(() => new Promise<StatePayload>(resolve => { finish = resolve; }));
    const wrapper = mount(RobotStateCard, { props: { client: { state } as never, busy: false, executionId: 'sim' } });
    try {
      expect(state).not.toHaveBeenCalled();
      cacheState.connected = false;
      await wrapper.setProps({ executionId: 'desktop' });
      expect(wrapper.findAll('.arm')).toHaveLength(0);
      expect(wrapper.find('.occupancy').text()).toBe('读取中');
      finish(devicePayload('desktop', 1.53));
      await flushPromises();
      expect(wrapper.find('.gripper strong').text()).toBe('100%');
      cacheState.connected = true;
      cacheState.robot = { robot: devicePayload('sim').robot };
      await nextTick();
      expect(wrapper.find('.gripper strong').text()).toBe('100%');
      cacheState.robot = { robot: devicePayload('desktop', 0).robot };
      await nextTick();
      expect(wrapper.find('.gripper strong').text()).toBe('0%');
    } finally {
      wrapper.unmount();
    }
  });

  it('备用读取也失败时报告原因，新鲜推送恢复卡片', async () => {
    cacheState.active = true;
    cacheState.connected = true;
    cacheState.robot = { robot: devicePayload('a').robot };
    const state = vi.fn().mockRejectedValue(new Error('state unavailable'));
    const wrapper = mount(RobotStateCard, { props: { client: { state } as never, busy: false, executionId: 'a' } });
    try {
      cacheState.connected = false;
      await flushPromises();
      expect(wrapper.findAll('.arm')).toHaveLength(0);
      expect(wrapper.find('.error-box').text()).toContain('state unavailable');
      cacheState.connected = true;
      cacheState.robot = { robot: devicePayload('a').robot };
      await nextTick();
      expect(wrapper.findAll('.arm')).toHaveLength(2);
      expect(wrapper.find('.error-box').exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it('错误与旧样本同时到达时不显示旧数值或空闲状态', async () => {
    const value = { ...devicePayload('a'), robot_error: 'read deadline exceeded' };
    const wrapper = mount(RobotStateCard, { props: { client: { state: async () => value } as never, busy: false, executionId: 'a' } });
    await flushPromises();
    expect(wrapper.find('.occupancy').text()).toBe('不可用');
    expect(wrapper.findAll('.arm')).toHaveLength(0);
    expect(wrapper.find('.error-box').text()).toContain('read deadline exceeded');
    wrapper.unmount();
  });

  it('无效坐标和无效量程显示未知，进度条与实际开度一致', async () => {
    const value = devicePayload('a');
    value.robot!.left.end_pose = [Number.NaN, Number.POSITIVE_INFINITY, 0];
    value.robot!.left.gripper_range = [0, 0];
    const wrapper = mount(RobotStateCard, { props: { client: { state: async () => value } as never, busy: false, executionId: 'a' } });
    await flushPromises();
    const left = wrapper.findAll('.arm')[0]!;
    expect(left.findAll('dd').map(el => el.text())).toEqual(['—', '—', '0.000']);
    expect(left.find('meter').exists()).toBe(false);
    expect(left.find('.gripper strong').text()).toBe('—');
    expect(wrapper.findAll('.arm')[1]!.find('meter').attributes('value')).toBe('50');
    wrapper.unmount();
  });
});
