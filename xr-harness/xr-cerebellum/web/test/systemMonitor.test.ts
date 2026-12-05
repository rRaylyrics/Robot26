// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import type { CerebellumClient } from '../src/api';
import SystemMonitor from '../src/components/SystemMonitor.vue';
import '../src/panels';
import { setLocale } from '../src/i18n';

function emptySeries() {
  return {
    ok: true, cores: 12, from_ms: null, to_ms: null, count: 0,
    sampling_hz: 1, storage_dir: null, samples: [], events: [],
  };
}

function fakeClient(overrides: Record<string, unknown> = {}) {
  return {
    systemMonitorSeries: vi.fn(async () => emptySeries()),
    systemMonitorRpc: vi.fn(async () => ({ ok: true, motion: {}, platform: {} })),
    shadowWatchers: vi.fn(async () => ({
      ok: true,
      plugins: [{
        id: 'shadow-monitor', label: '影子监视 A', status: 'running',
        latest_evidence: {
          observed_at_ms: Date.now() - 1000, run_id: null,
          source: 'system0', summary: 'System0 状态新鲜',
        },
      }],
    })),
    ...overrides,
  };
}

async function mountMonitor(props: {
  client: CerebellumClient;
  active?: boolean;
}) {
  const wrapper = mount(SystemMonitor, { props });
  await flushPromises();
  await flushPromises();
  return wrapper;
}

it('opening the monitor does not mount or poll the shadow panel', async () => {
  const client = fakeClient();
  const wrapper = await mountMonitor({ client: client as never, active: true });
  expect(wrapper.find('.shadow-panel').exists()).toBe(false);
  expect(client.shadowWatchers).not.toHaveBeenCalled();
  wrapper.unmount();
});

it('ranks all CPU workloads together and localizes the list without changing its order', async () => {
  const time = Date.now();
  const client = fakeClient({
    systemMonitorSeries: vi.fn(async () => ({
      ...emptySeries(), from_ms: time, to_ms: time, count: 1,
      samples: [{
        t_ms: time, cpu_busy: 5, platform_workloads: { recording: 12.3, control: 0,
          camera_decode: 2, shared_image: 1, preview_convert: 10, preview_encode: 8, media_transport: 3,
        },
        platform_top: [
          { pid_name: 'Preview worker', cpu: 2, rss_mb: 40, cls: 'platform', cmd: 'Python' },
          { pid_name: 'Cerebellum', cpu: 13, rss_mb: 384, cls: 'platform', cmd: 'Python' },
        ],
      }],
    })),
  });
  setLocale('en-US');
  const wrapper = await mountMonitor({ client: client as never, active: true });
  try {
    const card = wrapper.get('.process-card');
    const list = card.get('.workload-list');
    expect(list.attributes('aria-label')).toBe('CPU usage by function');
    expect(card.get('.workload-total').text()).toContain('Video pipeline total24.0%');
    expect(list.findAll('li').map(row => row.text())).toEqual([
      'Capture & recording writes12.3%', 'Preview conversion & scaling10.0%',
      'Preview video encoding8.0%', 'WebRTC video transport3.0%', 'Camera video decoding2.0%',
      'Shared RGB / JPEG conversion1.0%', 'Motion execution & control0.0%',
    ]);

    setLocale('zh-CN');
    await flushPromises();
    expect(list.attributes('aria-label')).toBe('功能 CPU 占用排行');
    expect(card.get('.workload-total').text()).toContain('视频链路合计24.0%');
    expect(list.findAll('li').map(row => row.text())).toEqual([
      '录制采集与写盘12.3%', '预览画面转换与缩放10.0%', '预览视频编码8.0%', 'WebRTC 视频传输3.0%',
      '相机视频解码2.0%', '共享 RGB / JPEG 派生1.0%', '动作执行与控制0.0%',
    ]);

    await card.get('button:nth-child(2)').trigger('click');
    const processList = card.get('.process-list');
    expect(processList.attributes('aria-label')).toBe('进程 CPU 占用排行');
    expect(processList.findAll('li strong').map(row => row.text())).toEqual(['Cerebellum', 'Preview worker']);
  } finally {
    wrapper.unmount();
    setLocale('zh-CN');
  }
});

describe('系统监视页 · 趋势时间范围', () => {
  it('放大历史范围时保留缺样区，点击缺样区不会吸附到最早样本', async () => {
    const end = new Date(2026, 10, 20, 18, 30).getTime();
    const samples = [
      { t_ms: end - 60_000, cpu_busy: 20, mem_used_pct: 40, disk_free_pct: 50, obs_capture_ms: null, top: [] },
      { t_ms: end, cpu_busy: 40, mem_used_pct: 40, disk_free_pct: 50, obs_capture_ms: null, top: [] },
    ];
    const client = fakeClient({ systemMonitorSeries: vi.fn(async (minutes: number) => ({
      ...emptySeries(), window_start_ms: end - minutes * 60_000, window_end_ms: end, samples,
    })) });
    const wrapper = await mountMonitor({ client: client as never, active: true });
    const getPath = () => wrapper.get('.chart-line').attributes('d');
    const hourPath = getPath();
    const hourTicks = wrapper.find('.time-axis').text();
    await wrapper.get('.segmented.dark button:first-child').trigger('click');
    await flushPromises();
    expect(client.systemMonitorSeries).toHaveBeenLastCalledWith(5, 360);
    expect(getPath()).not.toBe(hourPath);
    expect(wrapper.find('.time-axis').text()).not.toBe(hourTicks);
    expect(wrapper.get('.trend-note').text()).toContain('18:29:00');
    await wrapper.get('.plot').trigger('click', { clientX: 0 });
    expect(wrapper.find('.sample-mark').exists()).toBe(false);
    wrapper.unmount();
  });

  it('上一次请求尚未完成时，完成后立即读取最新选择', async () => {
    let finish: (value: ReturnType<typeof emptySeries>) => void = () => {};
    const fetchSeries = vi.fn(() => Promise.resolve(emptySeries())).mockImplementationOnce(
      () => new Promise(resolve => { finish = resolve; }),
    );
    const wrapper = await mountMonitor({
      client: fakeClient({ systemMonitorSeries: fetchSeries }) as never, active: true,
    });
    const options = wrapper.findAll('.segmented.dark button');
    await options[1]!.trigger('click');
    await options[4]!.trigger('click');
    expect(fetchSeries).toHaveBeenCalledTimes(1);
    finish(emptySeries());
    await flushPromises();
    expect(fetchSeries.mock.calls).toEqual([[60, 360], [360, 360]]);
    wrapper.unmount();
  });
});

describe('系统监视页 · RAP 调用', () => {
  it('默认展示当前执行端，切换环境只读取对应平台统计', async () => {
    const client = fakeClient({
      systemMonitorNow: vi.fn(async () => ({
        latest: {}, resources: { environments: [
          { id: 'sim', label: 'Simulation', execution: false },
          { id: 'robot', label: 'Desktop', execution: true, sources: [{
            instance: 'arm1', capability: 'state', transport: 'RAP', received_hz: 19.9, subscription_hz: 20,
          }] },
        ] },
      })),
      systemMonitorRpc: vi.fn(async () => ({
        rap: { window_s: 120, environments: {
          sim: { Read: { count: 3, active_streams: 1, avg_ms: 2, p99_ms: 3, errors: 0 } },
          robot: { Read: { count: 0, active_streams: 6, avg_ms: 5, p99_ms: 12, errors: 2 } },
        } },
      })),
    });
    const wrapper = await mountMonitor({ client: client as never, active: true });
    const card = wrapper.get('.rpc-card');
    expect(card.text()).toContain('RAP 调用与性能');
    expect(card.findAll('tbody td').slice(1).map(cell => cell.text())).toEqual(['6 条活跃流', '5.0', '12.0', '2']);
    expect(card.get('.state-rate').text()).toContain('19.9 Hz');
    await card.get('select').setValue('sim');
    expect(card.findAll('tbody td').slice(1).map(cell => cell.text())).toEqual(['1 条活跃流', '2.0', '3.0', '0']);
    expect(card.find('.state-rate').exists()).toBe(false);
    expect(client.systemMonitorRpc).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });
});

it('RAP 表格实时切换列名、运行状态和调用计数单位', async () => {
  const metrics = { active_streams: 0, avg_ms: null, p99_ms: null, errors: 0 };
  const client = fakeClient({
    systemMonitorNow: vi.fn(async () => ({
      latest: {}, resources: { environments: [{ id: 'robot', label: '桌面 RAP', execution: true }] },
    })),
    systemMonitorRpc: vi.fn(async () => ({
      rap: { window_s: 120, environments: { robot: {
        Describe: { ...metrics, count: 0 },
        RuntimeStatus: { ...metrics, count: 1 },
        Read: { ...metrics, count: 0, active_streams: 6 },
      } } },
    })),
  });
  const wrapper = await mountMonitor({ client: client as never, active: true });
  const card = wrapper.get('.rpc-card');
  try {
    setLocale('en-US');
    await flushPromises();
    expect(card.get('th:nth-child(2)').text()).toBe('Activity');
    expect(card.get('tbody tr:nth-child(2) b').text()).toBe('Runtime');
    expect(card.findAll('tbody tr td:nth-child(2)').map(cell => cell.text()))
      .toEqual(['0 calls', '1 call', '6 active']);
    expect(card.get('option').text()).toBe('桌面 RAP');
    setLocale('zh-CN');
    await flushPromises();
    expect(card.get('th:nth-child(2)').text()).toBe('活动');
    expect(card.get('tbody tr:nth-child(2) b').text()).toBe('运行时');
    expect(card.findAll('tbody tr td:nth-child(2)').map(cell => cell.text()))
      .toEqual(['0 次调用', '1 次调用', '6 条活跃流']);
  } finally {
    setLocale('zh-CN');
    wrapper.unmount();
  }
});
