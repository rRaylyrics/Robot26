// @vitest-environment happy-dom
import { readFileSync } from 'node:fs';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CerebellumClient, type System0StatePayload, type IndependentRecordingSession } from '../api';
import IndependentRecordingPanel from './IndependentRecordingPanel.vue';

function makeSession(overrides: Partial<IndependentRecordingSession> = {}): IndependentRecordingSession {
  return {
    active: false,
    session_id: null,
    name: null,
    endpoint: '127.0.0.1:9000',
    started_at_unix_ms: null,
    ended_at_unix_ms: null,
    skip_action_wait: false,
    samples: 0,
    finalizing: false,
    degraded: false,
    error: '',
    artifact_url: null,
    state: 'inactive',
    task_id: '',
    evidence_scope: 'action_execution_command',
    physical_motion_detected: false,
    action_windows: 0,
    uncertain_attempts: 0,
    ...overrides,
  };
}

function makeClient() {
  const status = vi.fn(async () => ({
    ok: true, ...makeSession(), session: makeSession(),
  }));
  const start = vi.fn(async () => ({
    ok: true,
    session: makeSession({
      active: true, session_id: 'rec-test', task_id: 'rec-test',
      state: 'recording', skip_action_wait: true, samples: 0,
    }),
  }));
  const stop = vi.fn(async () => ({
    ok: true,
    stopped: true,
    session: makeSession({ finalizing: true, session_id: 'rec-test',
                           task_id: 'rec-test', state: 'finalizing' }),
  }));
  const run = vi.fn();
  const motionAction = vi.fn();
  const client = {
    independentRecordingStatus: status,
    independentRecordingStart: start,
    independentRecordingStop: stop,
    run,
    motionAction,
    recordingDownloadUrl: (taskId: string) => `/cerebellum/recordings/${taskId}/download`,
    url: (path: string) => `/cerebellum${path}`,
  } as unknown as CerebellumClient;
  return { client, status, start, stop, run, motionAction };
}

describe('IndependentRecordingPanel', () => {
  it('默认 skip_action_wait=true，无 run 也可 start，且不触发 motion', async () => {
    const { client, start, stop, run, motionAction } = makeClient();
    const wrapper = mount(IndependentRecordingPanel, { props: { client } });
    await flushPromises();

    const checkbox = wrapper.get('input[type="checkbox"]').element as HTMLInputElement;
    expect(checkbox.checked).toBe(true);
    expect(wrapper.get('button.ir-start').attributes('disabled')).toBeUndefined();

    await wrapper.get('button.ir-start').trigger('click');
    await flushPromises();

    expect(start).toHaveBeenCalledWith({ recording_mode: 'log', skip_action_wait: true });
    expect(stop).not.toHaveBeenCalled();
    expect(run).not.toHaveBeenCalled();
    expect(motionAction).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('录制中');
    wrapper.unmount();
  });

  it('keeps controls stable during a refresh and ignores a status reply from before Start', async () => {
    vi.useFakeTimers({toFake: ['setInterval', 'clearInterval']});
    const { client, status } = makeClient();
    const wrapper = mount(IndependentRecordingPanel, { props: { client } });
    try {
      const button = wrapper.get('button.ir-start');
      expect(button.attributes('disabled')).toBeDefined();
      await flushPromises();
      let finishRefresh!: () => void;
      status.mockImplementationOnce(() => new Promise(resolve => {
        finishRefresh = () => resolve({ok: true, ...makeSession(), session: makeSession()});
      }));
      await vi.advanceTimersByTimeAsync(2000);
      expect(status).toHaveBeenCalledTimes(2);
      expect(button.attributes('disabled')).toBeUndefined();
      await button.trigger('click');
      await flushPromises();
      finishRefresh();
      await flushPromises();
      expect(wrapper.get('button.ir-stop').attributes('disabled')).toBeUndefined();
      expect(wrapper.text()).toContain('录制中');
    } finally {
      wrapper.unmount();
      vi.useRealTimers();
    }
  });

  it('关闭跳过后 start 传 false，stop 带当前 session_id', async () => {
    const { client, start, stop } = makeClient();
    const wrapper = mount(IndependentRecordingPanel, { props: { client } });
    await flushPromises();

    await wrapper.get('input[type="checkbox"]').setValue(false);
    await wrapper.get('button.ir-start').trigger('click');
    await flushPromises();
    expect(start).toHaveBeenCalledWith({ recording_mode: 'log', skip_action_wait: false });

    await wrapper.get('button.ir-stop').trigger('click');
    await flushPromises();
    expect(stop).toHaveBeenCalledWith({ session_id: 'rec-test' });
    expect(wrapper.text()).toContain('收尾中');
    wrapper.unmount();
  });

  it('没有独立设备选择；start 跟随 System0，切换后 stop 仍使用本次绑定', async () => {
    const { client, start, stop } = makeClient();
    const state = (id: string) => ({execution: id, slave: {system0: id, selected_profile: {label: `Machine ${id}`}}}) as unknown as System0StatePayload;
    start.mockResolvedValueOnce({ok: true, session: makeSession({
      active: true, session_id: 'rec-machine', task_id: 'rec-machine', state: 'recording',
      machine_id: 'm1', target: {machine_id: 'm1', runtime_id: 'runtime-1', rap_addr: '10.0.0.1:9000'},
      target_source: 'selected_slave',
    })});
    const wrapper = mount(IndependentRecordingPanel, {props: {client, system0: state('m1')}});
    await flushPromises();
    expect(wrapper.findAll('select')).toHaveLength(1);
    await wrapper.get('select').setValue('collection');
    expect(wrapper.find('.recording-target').exists()).toBe(false);
    expect(wrapper.find('input[type=text]').exists()).toBe(false);
    await wrapper.get('button.ir-start').trigger('click');
    await flushPromises();
    expect(start).toHaveBeenCalledWith({recording_mode: 'collection', skip_action_wait: false});
    await wrapper.setProps({system0: state('m2')});
    expect(wrapper.get('.session-details').text()).toContain('m1');
    expect(wrapper.text()).toContain('下次录制使用 Machine m2');
    await wrapper.get('button.ir-stop').trigger('click');
    await flushPromises();
    expect(stop).toHaveBeenCalledWith({session_id: 'rec-machine', machine_id: 'm1'});
    wrapper.unmount();
  });

  it('失败在面板可见，且不会用 stop/motion 兜底', async () => {
    const { client, start, stop, run, motionAction } = makeClient();
    start.mockRejectedValueOnce(new Error('observer_unavailable'));
    const wrapper = mount(IndependentRecordingPanel, { props: { client } });
    await flushPromises();

    await wrapper.get('button.ir-start').trigger('click');
    await flushPromises();

    expect(wrapper.get('[role="alert"]').text()).toContain('observer_unavailable');
    expect(stop).not.toHaveBeenCalled();
    expect(run).not.toHaveBeenCalled();
    expect(motionAction).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('旧 wire 键保持不变，没有引入 record_skip_action_wait', () => {
    const runForm = readFileSync('src/components/RunForm.vue', 'utf8');
    expect(runForm).toContain('record_skip_vla_wait');
    expect(runForm).not.toContain('record_skip_action_wait');
  });
});

describe('CerebellumClient independent recording endpoints', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('start/stop/status 走独立录制端点，start/stop 用 JSON body', async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), init });
      return new Response(JSON.stringify({ ok: true, session: makeSession() }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }));

    const client = new CerebellumClient('/cerebellum');
    await client.independentRecordingStart({ skip_action_wait: true });
    await client.independentRecordingStop({ session_id: 'rec-1234' });
    await client.independentRecordingStatus();

    expect(calls.map((call) => call.url)).toEqual([
      '/cerebellum/recordings/independent/start',
      '/cerebellum/recordings/independent/stop',
      '/cerebellum/recordings/independent',
    ]);
    expect(JSON.parse(String(calls[0]!.init?.body))).toEqual({ skip_action_wait: true });
    expect(JSON.parse(String(calls[1]!.init?.body))).toEqual({ session_id: 'rec-1234' });
    expect(calls[2]?.init?.method).toBeUndefined();
  });
});
