// @vitest-environment happy-dom
import {flushPromises, mount} from '@vue/test-utils';
import {describe, expect, it} from 'vitest';
import {actionEntry, actionLog, cycleHeadline, cycleMetrics, cycleStatus, duration} from '../src/actionLog';
import type {CerebellumClient} from '../src/api';
import VlaLogView from '../src/components/VlaLogView.vue';

const events = [
  {phase: 'cycle_complete', cycle: 1, logged_at_unix_ms: 1700000000000,
    capture_ms: 48, infer_ms: 90, server_infer_ms: 53, application_roundtrip_ms: 240,
    observation_to_prediction_ms: 308, motion_ms: 500, cycle_ms: 524, rtc_continuous: true,
    capture_source: 'shared_cache', capture_timing: {cache_select_ms: 13, jpeg_prepare_ms: 30, resident_total_ms: 43},
    adapter_timing: {admission_ms: 112}, application_timing: {prediction_read_ms: 20}},
  {phase: 'rtc_stream_handoff', cycle: 1, pipeline_to_load_ms: 393, ack_wait_ms: 60, platform_prepare_ms: .2},
  {phase: 'rtc_schedule', cycle: 1, trigger_source: 'device_publish_cursor', trigger_after_ms: 0},
  {phase: 'rtc_chunk_window', cycle: 1, exec_first_unix_ms: 1000, exec_last_unix_ms: 1864, executed_steps: 139},
];
const entries = (data: unknown[]) => data.map((e, i) => actionEntry(i, 12345, typeof e === 'string' ? e : JSON.stringify(e)));
const serialEvents = [
  {phase: 'cycle_complete', cycle: 1, motion_ms: 1400, exec_first_unix_ms: 1000,
    exec_last_unix_ms: 2080, executed_steps: 161, rtc_continuous: false, infer_source: 'sync'},
  {phase: 'cycle_complete', cycle: 2, motion_ms: 1410, exec_first_unix_ms: 2920,
    exec_last_unix_ms: 4000, executed_steps: 161, rtc_continuous: false, infer_source: 'sync'},
];

describe('Action chain evidence', () => {
  it('joins delayed native evidence and keeps nested timings separate', () => {
    const log = actionLog(entries(events));
    expect(log.cycles).toHaveLength(1);
    const c = log.cycles[0]!;
    expect(c.at).toBe(1700000000000);
    expect(cycleHeadline(c)).toEqual({label: '观测 → 装载', value: 393});
    expect(cycleMetrics(c)).toMatchObject({total: 240, upstream: 90, infer: 53, overhead: 37, applicationExtra: 150, captureTransfer: 5, nativeDuration: 864});
    expect(cycleStatus(c)).toBe('已接入并推进');
    expect(log.medians.cadence).toBe(524);
  });
  it('does not invent zero, NaN or physical execution time in legacy records', () => {
    const c = actionLog(entries([{phase: 'cycle_complete', cycle: 1, infer_ms: 82, motion_ms: 500}])).cycles[0]!;
    expect(cycleMetrics(c).total).toBeUndefined();
    expect(cycleMetrics(c).nativeDuration).toBeUndefined();
    expect(cycleMetrics(c).overhead).toBeUndefined();
    for (const value of [undefined, null, NaN, Infinity, -1, '90']) expect(duration(value)).toBe('未上报');
    expect(duration(0)).toBe('0.0ms');
    expect(duration(1500)).toBe('1.50s');
  });
  it('separates real command time and inter-segment gap from serial call time', () => {
    const {cycles} = actionLog(entries([...serialEvents,
      {phase: 'cycle_complete', cycle: 4, exec_first_unix_ms: 6000, exec_last_unix_ms: 6500}]));
    const serial = cycles[1]!;
    expect(cycleMetrics(serial)).toMatchObject({
      continuous: false, actionCall: 1410, nativeDuration: 1080, nativeSteps: 161, executionExtra: 330,
    });
    expect(serial.previousGap).toBe(840);
    expect(cycles[2]!.previousGap).toBeUndefined();
  });
  it('measures RTC command continuity independently of the load acknowledgement', () => {
    const handoff = {phase: 'rtc_stream_handoff', session_id: 'rtc', command_period_ms: 6.25};
    const window = {phase: 'rtc_chunk_window', executed_steps: 2};
    const log = actionLog(entries([
      {...handoff, cycle: 1, first_chunk: true}, {...window, cycle: 1, exec_first_unix_ms: 100, exec_last_unix_ms: 120},
      {...handoff, cycle: 2, first_chunk: false, ack_wait_ms: 54.5},
      {...window, cycle: 2, exec_first_unix_ms: 145, exec_last_unix_ms: 200},
      {...handoff, cycle: 3, first_chunk: true, session_id: 'replacement'},
      {...window, cycle: 3, exec_first_unix_ms: 240, exec_last_unix_ms: 300},
    ]));
    expect(log.cycles[1]!.previousGap).toBe(25);
    expect(cycleMetrics(log.cycles[1]!)).toMatchObject({actionCall: 54.5, excess: 18.75});
    expect(log.cycles[2]!.previousGap).toBeUndefined();
  });
  it('shows connection selection from old logs and cache evidence from new logs', () => {
    const log = actionLog(entries([
      {phase: 'cycle_complete', cycle: 1, adapter_timing: {connection_resolve_ms: 122}},
      {phase: 'cycle_complete', cycle: 2, adapter_timing: {connection_resolve_ms: .02,
        connection_resolution: {cache: 'hit', cpu_ms: .01}}},
    ]));
    expect(cycleMetrics(log.cycles[0]!).adapter.connection_resolve_ms).toBe(122);
    expect(cycleMetrics(log.cycles[0]!).connectionCache).toBeUndefined();
    expect(cycleMetrics(log.cycles[1]!).connectionCache).toBe('复用当前任务匹配');
  });
  it('explains why the task fell back to synchronous inference', () => {
    const {notices} = actionLog(entries([
      {phase: 'rtc_overlap_disabled', reason: 'model_declares_no_rtc'},
      {phase: 'rtc_overlap_disabled', reason: 'model_rtc_contract_unavailable'},
      {phase: 'rtc_overlap_disabled', reason: 'robot_contract_no_dense_rtc'},
    ]));
    expect(notices.map(n => n.text)).toEqual([
      '使用同步推理 · 握手未确认模型支持 RTC',
      '使用同步推理 · 模型的 RTC 协议无法用于连续执行',
      '使用同步推理 · 当前 System0 RAP 未提供连续动作能力',
    ]);
  });
  it('labels the playback handoff budget separately from model prediction time', () => {
    const {notices} = actionLog(entries([{
      phase: 'rtc_auto_sync', layer: 'playback_load', measured_total_ms: 660,
      effective_limit_ms: 519,
    }]));
    expect(notices[0]).toMatchObject({text: 'RTC 转为同步 · 续接用时 660ms，有效上限 519ms', tone: 'warn'});
  });
  it('surfaces startup failures and distinguishes stop interruption', () => {
    const log = actionLog(entries([
      {phase: 'cycle_failed', cycle: 0, error: 'binding missing'},
      'ValueError: invalid observation',
      {phase: 'cycle_failed', cycle: 2, error: 'preempted:stop_sentinel'},
      {phase: 'stopping', reason: 'cycles_exhausted'},
    ]));
    expect(log.notices.map(n => n.tone)).toEqual(['error', 'error', 'info']);
    expect(cycleStatus(log.cycles[0]!)).toBe('已中断');
    expect(log.completed).toBe(0);
    expect(log.notices.at(-1)?.text).not.toContain('成功');
  });
});

function client(data: unknown[]) {
  return {logs: async () => ({task_id: 'run-test', missing: false, size: 100, offset: 100, truncated: false,
    path: '/logs/action.log', data: data.map(e => JSON.stringify(e)).join('\n') + '\n'})} as unknown as CerebellumClient;
}

describe('Action chain view', () => {
  it('starts compact, expands real stages, and retains original events', async () => {
    const w = mount(VlaLogView, {props: {client: client(events), taskId: 'run-test', busy: false}});
    await flushPromises();
    expect(w.findAll('.cycle-card')).toHaveLength(1);
    expect(w.find('.cycle-detail').exists()).toBe(false);
    await w.get('.cycle-head').trigger('click');
    expect(w.findAll('.stage')).toHaveLength(3);
    expect(w.text()).toContain('60.0ms');
    expect(w.text()).toContain('864ms');
    expect(w.text()).toContain('执行端游标到达后立即触发');
    expect(w.text()).not.toContain('500ms');
    await w.findAll('.ctl')[0]!.trigger('click');
    expect(w.get('.raw-view').text()).toContain('rtc_stream_handoff');
    expect(w.get('.raw-view').text()).toContain('/logs/action.log');
    w.unmount();
  });
  it('ignores a late response for the previous task', async () => {
    let resolve!: (value: unknown) => void;
    const pending = new Promise(r => {resolve = r;});
    const w = mount(VlaLogView, {props: {client: {logs: () => pending} as unknown as CerebellumClient, taskId: 'old', busy: false}});
    await w.setProps({taskId: 'new'});
    resolve({task_id: 'old', missing: false, offset: 100, data: JSON.stringify(events[0]) + '\n'});
    await flushPromises();
    expect(w.find('.cycle-card').exists()).toBe(false);
    w.unmount();
  });
  it('displays the serial metrics and omits RTC-only fields in that view', async () => {
    const w = mount(VlaLogView, {props: {client: client(serialEvents), taskId: 'run-test', busy: false}});
    await flushPromises();
    const rounds = w.findAll('.cycle-head');
    expect(rounds.map(round => round.get('.cycle-title strong').text())).toEqual(['第 2 轮', '第 1 轮 首轮']);
    await rounds[0]!.trigger('click');
    expect(w.text()).toContain('串行执行');
    expect(w.text()).toContain('相邻指令间隔 840ms');
    const detail = w.get('.cycle-detail').text();
    expect(detail).toContain('1.08s');
    expect(detail).toContain('330ms');
    expect(detail).toContain('161');
    expect(detail).not.toContain('观测到装载总耗时');
    w.unmount();
  });
  it('summarizes the progress timeout and a task stop while keeping raw diagnostics', async () => {
    const timeout = 'RtcStreamReset: RTC progress read timed out twice: ObservationClientError: DEADLINE_EXCEEDED';
    const w = mount(VlaLogView, {props: {client: client([
      {phase: 'cycle_failed', cycle: 2, error: timeout},
      {phase: 'cycle_preempted', cycle: 3, reason: 'stop_sentinel'},
    ]), taskId: 'run-test', busy: false}});
    await flushPromises();
    const [stopped, failed] = w.findAll('.cycle-card');
    expect(stopped!.get('.cycle-error.interrupted').text()).toBe('任务已停止，本轮中断');
    expect(failed!.get('.cycle-error').text()).toBe('RAP 执行进度读取连续两次超时');
    expect(w.text()).not.toContain('DEADLINE_EXCEEDED');
    await failed!.get('.cycle-head').trigger('click');
    expect(failed!.get('.error-detail').text()).toBe(timeout);
    w.unmount();
  });
});
