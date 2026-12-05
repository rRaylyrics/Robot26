// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import DeviceControls from '../src/components/DeviceControls.vue';
import SafetyStop from '../src/components/SafetyStop.vue';
import PlatformConnection from '../src/components/PlatformConnection.vue';
import HeaderBar from '../src/components/HeaderBar.vue';
import type { NetSnapshot } from '../src/netStats';

const net: NetSnapshot = {
  rttMs: 17, rttAvgMs: 16.5, rttP95Ms: 28, rttSamples: 12,
  videoRttMs: 32, videoLinks: 3,
  downBps: 13.8 * 1024, upBps: 512,
  rows: [{ kind: 'video', downBps: 1200, upBps: 40, downTotal: 3000, upTotal: 50 }],
  downTotal: 4096, upTotal: 1024, degraded: false,
};

describe('Workspace device controls and connection details', () => {
  it('keeps connection diagnostics behind the navigation status entry', async () => {
    const wrapper = mount(PlatformConnection, {
      global: { stubs: { Teleport: true } },
      props: {
        client: {} as never,
        snapshot: null,
        reachable: true,
        latencyMs: 18,
        serverLatencyMs: 0.8,
        controlConnected: true,
        controlPhase: '执行完成',
        controlMetrics: {
          platformMs: 0, gateMs: 1, processingMs: 1.953,
          rttMs: 17, queueDepth: 0,
        },
        netStats: net,
        activeTab: 'lanes',
        tabs: [{ id: 'lanes', label: '主窗口' }],
      },
    });
    expect(wrapper.find('.connection-trigger').attributes('aria-label')).toBe('平台连接');
    expect(wrapper.find('.connection-status').attributes('class')).toContain('ok');
    expect(wrapper.find('.connection-trigger svg').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('KB/s');
    expect(wrapper.find('.latency-popover').exists()).toBe(false);
    await wrapper.find('.connection-trigger').trigger('click');
    expect(wrapper.find('.latency-popover').text()).toContain('17ms');
    expect(wrapper.find('.latency-popover button').exists()).toBe(false);
    expect(wrapper.find('.latency-popover').attributes('tabindex')).toBe('-1');
    expect(wrapper.find('.latency-popover').text()).toContain('↓ 13.8 KB/s');
    expect(wrapper.find('.latency-popover').text()).toContain('门控');
    expect(wrapper.find('.latency-popover').text()).toContain('执行完成');
    expect(wrapper.find('.traffic-table').text()).toContain('相机视频');
    expect(wrapper.find('.traffic-estimate').text()).toContain('每小时约');
    expect(wrapper.find('.latency-grid').text()).toContain('32.0 ms');
    await wrapper.setProps({ netStats: { ...net, downBps: 1024 ** 2, upBps: 1 } });
    expect(wrapper.find('.latency-popover').text()).toContain('1.0 MB/s');
    await wrapper.setProps({ reachable: false });
    expect(wrapper.get('.connection-status').classes()).toContain('error');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await wrapper.vm.$nextTick();
    expect(wrapper.find('.latency-popover').exists()).toBe(false);
    wrapper.unmount();
  });

  it('shows measured RAP traffic and latency for the selected device only', async () => {
    const statusRow = (avg_ms: number, p99_ms: number) => ({
      avg_ms, p99_ms, latency_samples: 5, count: 6, errors: 1, active_streams: 0,
    });
    const client = { systemMonitorRpc: vi.fn().mockResolvedValue({
      ok: true,
      rap: {
        window_s: 120, traffic_window_s: 6,
        environments: {
          armA: { RuntimeStatus: statusRow(19.2, 28.5), Read: { ...statusRow(7.1, 11), active_streams: 2 } },
          armB: { Describe: statusRow(42.3, 55.9) },
        },
        traffic: { armA: { rx_bps: 2048, tx_bps: 150 } },
      },
    }) };
    const wrapper = mount(PlatformConnection, {
      global: { stubs: { Teleport: true } },
      props: { client, rapId: 'armA', rapLabel: 'RAP A', reachable: true, latencyMs: 18,
        serverLatencyMs: 0.8, controlConnected: true, controlPhase: '空闲', netStats: net },
    });
    try {
      expect(client.systemMonitorRpc).not.toHaveBeenCalled();
      await wrapper.get('.connection-trigger').trigger('click');
      await flushPromises();
      const link = () => wrapper.get('.rap-link').text();
      expect(link()).toContain('RAP A');
      expect(link()).toContain('19.2 ms / 28.5 ms');
      expect(link()).toContain('2.0 KB/s / 150.0 B/s');
      expect(link()).toContain('2 / 2');
      await wrapper.setProps({ rapId: 'armB', rapLabel: 'RAP B' });
      expect(link()).toContain('RAP B');
      expect(link()).toContain('设备描述请求往返');
      expect(link()).toContain('42.3 ms / 55.9 ms');
      expect(link()).not.toContain('2.0 KB/s');
      await wrapper.setProps({ rapId: '' });
      expect(link()).toContain('未选择 RAP 设备');
    } finally { wrapper.unmount(); }
  });

  it('closes the traffic panel from outside or Escape and keeps inside clicks open', async () => {
    const wrapper = mount(PlatformConnection, {
      attachTo: document.body, global: { stubs: { Teleport: true } },
      props: {
        client: {} as never, snapshot: null, reachable: true, latencyMs: 18,
        serverLatencyMs: 0.8, controlConnected: true, controlPhase: '空闲',
        netStats: net, activeTab: 'lanes', tabs: [{ id: 'lanes', label: '主窗口' }],
      },
    });
    const toggle = wrapper.get<HTMLButtonElement>('.connection-trigger');
    try {
      await toggle.trigger('click');
      expect(document.activeElement).toBe(wrapper.get('.latency-popover').element);
      await wrapper.get('.traffic-table').trigger('click');
      expect(toggle.attributes('aria-expanded')).toBe('true');

      document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
      await flushPromises();
      expect(toggle.attributes('aria-expanded')).toBe('false');

      await toggle.trigger('click');
      const panel = wrapper.get<HTMLElement>('.latency-popover');
      panel.element.focus();
      await panel.trigger('keydown', { key: 'Escape' });
      expect(wrapper.find('.latency-popover').exists()).toBe(false);
      expect(document.activeElement).toBe(toggle.element);

      await toggle.trigger('click');
      window.dispatchEvent(new Event('blur'));
      await flushPromises();
      expect(toggle.attributes('aria-expanded')).toBe('false');
    } finally {
      wrapper.unmount();
    }
  });

  it('disables joint zero when the selected System0 does not declare it', async () => {
    const base = {
      client: {} as never,
      snapshot: null,
      reachable: true,
      latencyMs: 18,
      serverLatencyMs: 0.8,
      controlConnected: true,
      controlPhase: '空闲',
      netStats: net,
      activeTab: 'lanes',
      tabs: [{ id: 'lanes', label: '主窗口' }],
    };
    const unsupported = mount(DeviceControls, {
      props: { ...base, system0: { selected_profile: { joint_zero_available: false } } as never },
    });
    const disabled = unsupported.find('.zero-btn');
    expect(disabled.attributes('disabled')).toBeDefined();
    expect(disabled.attributes('aria-description')).toContain('缺少原生回位或通用关节回位');
    unsupported.unmount();

    const supported = mount(DeviceControls, {
      props: { ...base, system0: { selected_profile: { joint_zero_available: true } } as never },
    });
    expect(supported.find('.zero-btn').attributes('disabled')).toBeUndefined();
    supported.unmount();
  });

  it('describes episode-initial home only from the declared semantics', async () => {
    const base = {
      client: {} as never,
      snapshot: null,
      reachable: true,
      latencyMs: 18,
      serverLatencyMs: 0.8,
      controlConnected: true,
      controlPhase: '空闲',
      netStats: net,
      activeTab: 'lanes',
      tabs: [{ id: 'lanes', label: '主窗口' }],
    };
    const declared = {
      joint_zero_available: true,
      robot_description: {
        rap_capabilities: [{
          instance_id: 'left',
          capability: 'return_home',
          definition: {
            kind: 'action',
            semantics: {
              home_source: 'measured post-reset arm joint snapshot of this episode',
              gripper: 'held; the gripper is not part of return_home',
            },
          },
        }],
      },
    };
    const wrapper = mount(DeviceControls, {
      props: { ...base, system0: { selected_profile: declared } as never },
    });
    const button = wrapper.find('.zero-btn');
    expect(button.attributes('aria-description')).toContain('回到本 episode 初始关节位置');
    expect(button.attributes('aria-description')).toContain('按声明的目标组执行');
    await button.trigger('click');
    const confirmText = document.body.querySelector('.jz-text')?.textContent ?? '';
    expect(confirmText).toContain('本 episode 初始关节位置');
    expect(confirmText).toContain('按声明的完整目标组发送原生 return_home');
    wrapper.unmount();

    const generic = mount(DeviceControls, {
      props: {
        ...base,
        system0: { selected_profile: { joint_zero_available: true } } as never,
      },
    });
    expect(generic.find('.zero-btn').attributes('aria-description')).not.toContain('episode');
    generic.unmount();

    const mixed = mount(DeviceControls, {
      props: {
        ...base,
        system0: {
          selected_profile: {
            joint_zero_available: true,
            robot_description: {
              rap_capabilities: [
                declared.robot_description.rap_capabilities[0],
                {
                  instance_id: 'right',
                  capability: 'return_home',
                  definition: { kind: 'action', semantics: {} },
                },
              ],
            },
          },
        } as never,
      },
    });
    expect(mixed.find('.zero-btn').attributes('aria-description')).not.toContain('episode');
    expect(mixed.find('.zero-btn').attributes('aria-description')).toContain('声明的目标组回位');
    mixed.unmount();
  });
});

it('uses the execution profile for Home instead of the settings anchor', async () => {
  const props = {
    client: {} as never, snapshot: null, reachable: true, latencyMs: 1,
    serverLatencyMs: 1, controlConnected: true, controlPhase: '空闲',
    activeTab: 'lanes', tabs: [{ id: 'lanes', label: '主窗口' }],
  };
  const anchor = { id: 'desktop', joint_zero_available: true };
  const native = { id: 'ur', joint_zero_available: false };
  const wrapper = mount(DeviceControls, { props: { ...props, system0: {
    selected: 'desktop', selected_profile: anchor, execution: 'ur',
    execution_profile: native, options: [anchor, native],
  } as never } });
  expect(wrapper.find('.zero-btn').attributes('disabled')).toBeDefined();
  const home = { id: 'g', joint_zero_available: true, robot_description: {
    rap_capabilities: [{ instance_id: 'arm1', capability: 'return_home',
      definition: { kind: 'action', semantics: {
        home_source: 'measured post-reset arm joint snapshot of this episode',
      } } }],
  } };
  await wrapper.setProps({ system0: {
    selected: 'desktop', selected_profile: { ...anchor, joint_zero_available: false },
    execution: 'g', execution_profile: home, options: [anchor, home],
  } as never });
  expect(wrapper.find('.zero-btn').attributes('disabled')).toBeUndefined();
  expect(wrapper.find('.zero-btn').attributes('aria-description')).toContain('本 episode 初始关节位置');
  await wrapper.setProps({ system0: {
    selected: 'desktop', selected_profile: anchor, execution: '', execution_profile: null,
    options: [anchor],
  } as never });
  expect(wrapper.find('.zero-btn').attributes('disabled')).toBeDefined();
  wrapper.unmount();
});

it('keeps the header free of device commands and diagnostics', () => {
  const wrapper = mount(HeaderBar, { props: { activeTab: 'lanes', tabs: [] }, slots: { device: '<button>Device picker</button>' } });
  expect(wrapper.text()).toContain('XR Harness');
  expect(wrapper.text()).toContain('Device picker');
  expect(wrapper.find('.zero-btn').exists()).toBe(false);
  expect(wrapper.find('.stop-btn').exists()).toBe(false);
  expect(wrapper.find('.reach').exists()).toBe(false);
  wrapper.unmount();
});
it('shares the stop request state between navigation and composer controls', async () => {
  const seat = document.createElement('div');
  document.body.append(seat);
  let resolveStop!: (value: { ok: null; pending: boolean }) => void;
  const result = new Promise<{ ok: null; pending: boolean }>(resolve => { resolveStop = resolve; });
  const stop = vi.fn(() => result);
  const wrapper = mount(DeviceControls, {
    props: { client: { stop } as never, snapshot: null, iconOnly: true, composerTarget: seat },
  });
  try {
    const nav = wrapper.get<HTMLButtonElement>('.stop-btn');
    const composer = seat.querySelector<HTMLButtonElement>('.stop-btn')!;
    expect(nav.text()).toBe('');
    expect(composer.querySelector('svg')).not.toBeNull();
    expect(composer.getAttribute('aria-label')).toBe('急停');
    composer.click();
    await flushPromises();
    expect(nav.element.disabled).toBe(true);
    expect(composer.disabled).toBe(true);
    nav.element.click();
    expect(stop).toHaveBeenCalledTimes(1);
    resolveStop({ ok: null, pending: true });
    await flushPromises();
    expect(nav.element.disabled).toBe(false);
    expect(seat.querySelector('.stop-note')?.textContent).toContain('等待设备确认');
    expect(wrapper.find('.stop-note').exists()).toBe(false);
  } finally {
    wrapper.unmount();
    seat.remove();
  }
});

it('keeps all four composer buttons visible and enables task controls only for an active task', async () => {
  const seat = document.body.appendChild(document.createElement('div'));
  const wrapper = mount(DeviceControls, {
    props: {
      client: {} as never, snapshot: null, composerTarget: seat, iconOnly: true,
      system0: { selected_profile: { joint_zero_available: true } } as never,
    },
  });
  try {
    const buttons = Array.from(seat.querySelectorAll('button'));
    expect(buttons.every(button => button.querySelector('svg'))).toBe(true);
    expect(buttons.map(button => button.getAttribute('aria-label'))).toEqual(['终止', '暂停', '归位', '急停']);
    expect(buttons.map(button => button.disabled)).toEqual([true, true, false, false]);
    expect(wrapper.find('.device-task-btn').exists()).toBe(false);

    const togglePause = vi.fn(async () => {});
    const terminate = vi.fn(async () => {});
    const active = {
      paused: false, pausePending: false, pauseDisabled: false, terminateDisabled: false,
      terminationLabel: '终止', togglePause, terminate, note: null,
    };
    await wrapper.setProps({ snapshot: { busy: true } as never, taskControls: active });
    expect(buttons.map(button => button.disabled)).toEqual([false, false, true, false]);
    buttons[1]!.click();
    expect(togglePause).toHaveBeenCalledOnce();
    await wrapper.setProps({ taskControls: { ...active, paused: true } });
    expect(buttons[1]?.querySelector('path')?.getAttribute('d')).toBe('m9 5 10 7-10 7V5Z');
    expect(buttons[1]?.getAttribute('aria-label')).toBe('继续');
    await wrapper.setProps({ taskControls: { ...active, terminationLabel: '停止确认中', terminateDisabled: true } });
    expect(buttons[0]?.querySelector('svg rect')).not.toBeNull();
    expect(buttons[0]?.getAttribute('aria-label')).toBe('停止确认中');
    expect(buttons[0]?.disabled).toBe(true);
    await wrapper.setProps({ snapshot: null, taskControls: undefined });
    expect(Array.from(seat.querySelectorAll('button'))).toEqual(buttons);
    expect(buttons.map(button => button.disabled)).toEqual([true, true, false, false]);
  } finally {
    wrapper.unmount();
    seat.remove();
  }
});

it('reports an asynchronous safety stop as accepted', async () => {
  const stop = vi.fn().mockResolvedValue({ ok: null, pending: true });
  const wrapper = mount(SafetyStop, { props: { client: { stop } as never } });
  expect(wrapper.get('.stop-btn').attributes('disabled')).toBeUndefined();
  await wrapper.get('.stop-btn').trigger('click');
  expect(stop).toHaveBeenCalledExactlyOnceWith('web console stop');
  expect(wrapper.get('[role="status"]').text()).toContain('等待设备确认');
  wrapper.unmount();
});
it('does not submit Home when execution becomes busy after opening confirmation', async () => {
  localStorage.removeItem('xr-cerebellum-web:joint-zero-confirm-skip');
  const jointZero = vi.fn();
  const wrapper = mount(DeviceControls, { props: { client: { jointZero } as never, snapshot: null,
    system0: { selected_profile: { joint_zero_available: true } } as never }, global: { stubs: { Teleport: true } } });
  await wrapper.get('.zero-btn').trigger('click');
  await wrapper.setProps({ snapshot: { run_slot_busy: true } as never });
  await wrapper.get('.jz-ok').trigger('click');
  expect(jointZero).not.toHaveBeenCalled();
  wrapper.unmount();
});
