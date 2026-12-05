import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, shallowMount } from '@vue/test-utils';
import { reactive } from 'vue';
import type { Snapshot } from '../src/api';
import type { RunControls } from '../src/controls';
import type { TaskCard, TaskCardSummary } from '../src/taskCard';
import ExecutionStatus from '../src/components/ExecutionStatus.vue';
import CollectorConsole from '../src/components/CollectorConsole.vue';
import CurrentTaskCard from '../src/components/CurrentTaskCard.vue';
import TaskCardPickerDialog from '../src/components/TaskCardPickerDialog.vue';
import { setLocale } from '../src/i18n';

const snap = (value: Partial<Snapshot> = {}): Snapshot => ({
  ok: true, busy: false, paused: false, active_instruction: null, active_task_id: null, started_at: null, ...value,
});
afterEach(() => { setLocale('zh-CN'); vi.restoreAllMocks(); });

describe('execution mode live view', () => {
  it('keeps Agent task content readable and restores idle controls after a task ends', async () => {
    const instruction = 'Pick up the whole red apple from the blue plate on the lower left and place it inside the yellow basket on the right without touching the other objects on the table.';
    const wrapper = mount(CurrentTaskCard, { props: {
      client: { humanDialog: vi.fn().mockResolvedValue({ ok: true }) } as never,
      controls: reactive<RunControls>({}), agentWorkspace: true, inDock: true,
      snapshot: snap({ busy: true, active_task_id: 'synthetic-run', active_instruction: instruction,
        active_vla_backend: 'test-backend', active_vla_prompt_variant: 'instruction_only', active_cycles: 50,
        active_plan: { total: 1, active: 1, current_instruction: instruction, active_instruction: instruction,
          steps: [{ id: 1, instruction, status: 'active', corrections: 0 }] },
      }),
    } });
    expect(wrapper.get('[data-testid="execution-instruction"]').text()).toBe(instruction);
    expect(wrapper.get('.task-technical').element.tagName).toBe('DETAILS');
    expect(wrapper.get('.task-technical').attributes('open')).toBeUndefined();
    expect(wrapper.get('.task-technical').text()).toContain('synthetic-run');
    expect(wrapper.get('.task-technical').text()).toContain('test-backend');
    expect(wrapper.find('.append-action').exists()).toBe(true);
    expect(wrapper.find('.quick-edit-btn').exists()).toBe(true);
    expect(wrapper.find('.phase-note').exists()).toBe(false);
    expect(wrapper.get('.run-btn').classes()).toContain('terminate');
    await wrapper.setProps({ snapshot: snap() });
    expect(wrapper.get('.run-btn').text()).toBe('▶ 运行');
    expect(wrapper.get('.run-btn').classes()).not.toContain('terminate');
    expect(wrapper.get<HTMLButtonElement>('.pause-btn').element.disabled).toBe(true);
    expect(wrapper.find('[data-testid="execution-instruction"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('当前无任务');
    expect(wrapper.text()).toContain('最近状态变化');
    wrapper.unmount();
  });
  it('keeps compact debug actions and live instruction visible while preserving detailed adjustment controls', async () => {
    const controls = reactive<RunControls>({ canRun: () => false });
    const wrapper = mount(CurrentTaskCard, { props: {
      client: { humanDialog: vi.fn().mockResolvedValue({ ok: true }) } as never,
      compact: true, controls, snapshot: snap(),
    } });
    expect(wrapper.find('.head').exists()).toBe(false);
    expect(wrapper.find('.pause-btn').exists()).toBe(false);
    expect(wrapper.find('.phase-detail').exists()).toBe(false);
    await wrapper.setProps({ snapshot: snap({ busy: true, active_instruction: '拿起杯子', active_task_id: 'test' }) });
    expect(wrapper.get('[data-testid="execution-instruction"]').text()).toBe('拿起杯子');
    expect(wrapper.get('.pause-btn').isVisible()).toBe(true);
    expect(wrapper.get('.run-btn').text()).toBe('终止执行');
    expect(wrapper.get('.task-details').attributes('open')).toBeUndefined();
    expect(wrapper.get('.task-details').text()).toContain('任务详情与调整');
    wrapper.unmount();
  });
  it('shows preparation readiness without confusing it with an active execution', async () => {
    const wrapper = mount(ExecutionStatus, { props: { snapshot: snap(), idleDetail: '请先确认并应用卡片设备配置' } });
    expect(wrapper.text()).toContain('请先确认并应用卡片设备配置');
    await wrapper.setProps({ ready: true });
    expect(wrapper.get('.phase-row').text()).toBe('待执行');
    expect(wrapper.text()).toContain('任务已准备好');
    expect(wrapper.find('[data-testid="execution-instruction"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it('follows a System2 task and step updates without any selected card', async () => {
    const wrapper = mount(ExecutionStatus, { props: { snapshot: snap() } });
    expect(wrapper.text()).toContain('Agent 发起的任务');
    const active = snap({ busy: true, active_task_id: 'system2-run', active_source: 'System 2', active_task: '整理桌面', active_instruction: '拿起杯子', active_plan: {
      total: 3, active: 1, active_instruction: '拿起杯子', current_instruction: '拿起杯子', steps: [
        { id: 1, instruction: '拿起杯子', status: 'active', corrections: 0 },
        { id: 2, instruction: '放入盒子', status: 'pending', corrections: 0 },
        { id: 3, instruction: '回到起点', status: 'pending', corrections: 0 },
      ],
    } });
    await wrapper.setProps({ snapshot: active });
    expect(wrapper.get('[data-testid="execution-instruction"]').text()).toBe('拿起杯子');
    expect(wrapper.get('.source').text()).toBe('Agent');
    expect(wrapper.get('[role="progressbar"]').attributes('aria-valuenow')).toBe('0');
    await wrapper.setProps({ snapshot: { ...active, active_plan: { ...active.active_plan!, current_instruction: '放入盒子', active: 2, steps: active.active_plan!.steps.map(s => ({ ...s, status: s.id === 1 ? 'complete' : s.id === 2 ? 'active' : 'pending' })) } } });
    expect(wrapper.get('[data-testid="execution-instruction"]').text()).toBe('放入盒子');
    expect(wrapper.get('[role="progressbar"]').attributes('aria-valuenow')).toBe('1');
    expect(wrapper.get('.step-list li.active').text()).toContain('放入盒子');
    await wrapper.setProps({ snapshot: { ...active, paused: true } });
    expect(wrapper.get('.phase-row').text()).toBe('已暂停');
    await wrapper.setProps({ snapshot: { ...active, takeover: { phase: 'active' } } });
    expect(wrapper.get('.phase-row').text()).toBe('已接管');
    setLocale('en-US');
    await flushPromises();
    expect(wrapper.get('.phase-row').text()).toBe('Manual control');
    expect(wrapper.get('[data-testid="execution-instruction"]').text()).toBe('拿起杯子');
    await wrapper.setProps({ snapshot: snap({ active_instruction: 'stale text' }) });
    expect(wrapper.find('[data-testid="execution-instruction"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('stale text');
    expect(wrapper.get('.recent-changes').text()).toContain('Run ended');
    wrapper.unmount();
  });

  it('keeps real hold, correction and unavailable states distinct', async () => {
    const wrapper = mount(ExecutionStatus, { props: { snapshot: snap({ busy: true, active_task_id: 'one', human_hold: true, paused: true }) } });
    expect(wrapper.get('.phase-row').text()).toBe('判定悬停');
    await wrapper.setProps({ snapshot: snap({ busy: true, active_task_id: 'two', active_plan: { total: 0, active: null, active_instruction: null, steps: [], correction: { pending: true } } }) });
    expect(wrapper.get('.phase-row').text()).toBe('等待纠偏指令');
    await wrapper.setProps({ snapshot: snap({ startup_state: 'failed', startup_error: 'model startup rejected' }) });
    expect(wrapper.get('.phase-row').text()).toBe('启动失败');
    expect(wrapper.get('.phase-detail').text()).toBe('model startup rejected');
    await wrapper.setProps({ snapshot: null });
    expect(wrapper.get('.phase-row').text()).toBe('连接中断');
    expect(wrapper.find('[role="progressbar"]').exists()).toBe(false);
    wrapper.unmount();
  });
});

const card: TaskCard = {
  kind: 'xr-cerebellum-task-card', schema_version: 1, card_id: 'tc-0123456789abcdef', title: '整理桌面', purpose: 'collection',
  instruction: { mode: 'single', instruction: '拿起杯子' },
  groups: [{ panel: 'motion', params: { execution_scheme: 'manual', cycles: 50 } }],
};
const summary = { ...card, instruction_preview: '拿起杯子' } as unknown as TaskCardSummary;
function collector(directStart = false) {
  const run = vi.fn().mockResolvedValue({ started: true, task_id: 'card-run' });
  const get = vi.fn().mockResolvedValue(card);
  const controls = reactive<RunControls>({});
  const wrapper = shallowMount(CollectorConsole, { global: { stubs: { teleport: false } }, props: {
    client: { run, config: vi.fn().mockResolvedValue({ saved_settings: {} }), saveSettings: vi.fn(), saveUiPrefs: vi.fn().mockResolvedValue({ ok: true }) } as never,
    cardsApi: { list: vi.fn().mockResolvedValue([summary]), get } as never,
    snapshot: snap(), controls, directStart,
  } });
  return { wrapper, controls, run, get };
}

describe('execution card entry', () => {
  it('selects and starts without an operator ID and keeps config out of the entry view', async () => {
    const { wrapper, controls, run } = collector();
    await flushPromises();
    expect(wrapper.find('input').exists()).toBe(false);
    expect(controls.canRun?.()).toBe(false);
    await wrapper.get('.choose-card').trigger('click');
    wrapper.getComponent(TaskCardPickerDialog).vm.$emit('select', card.card_id);
    await flushPromises();
    expect(wrapper.get('[data-testid="selected-execution-card"]').text()).toContain(card.title);
    expect(wrapper.text()).not.toContain('cycles');
    expect(wrapper.text()).not.toContain('执行员');
    expect(controls.canRun?.()).toBe(true);
    await controls.submit?.();
    expect(run).toHaveBeenCalledTimes(1);
    expect(run.mock.calls[0]?.[0]).toMatchObject({ card_id: card.card_id, task: '拿起杯子', source: 'webui' });
    expect(run.mock.calls[0]?.[0]).not.toHaveProperty('operator_id');
    await wrapper.setProps({ snapshot: snap({ busy: true, active_task_id: 'external-system2' }) });
    expect(controls.canRun?.()).toBe(false);
    expect(wrapper.get('.choose-card').attributes('disabled')).toBeDefined();
    await controls.submit?.();
    expect(run).toHaveBeenCalledTimes(1);
    wrapper.unmount();
    expect(controls.submit).toBeUndefined();
  });

  it('prepares a selected card without starting it until the shared start action is used', async () => {
    const { wrapper, controls, run, get } = collector();
    await flushPromises();
    await wrapper.get('.choose-card').trigger('click');
    wrapper.getComponent(TaskCardPickerDialog).vm.$emit('select', card.card_id);
    await flushPromises();
    expect(get).toHaveBeenCalledWith(card.card_id);
    expect(wrapper.get('[data-testid="selected-execution-card"]').text()).toContain(card.title);
    expect(run).not.toHaveBeenCalled();
    expect(controls.canRun?.()).toBe(true);
    wrapper.unmount();
  });

  it('previews and submits linked parameters while preserving the saved task and its instruction', async () => {
    const { wrapper, controls, run } = collector(true);
    await flushPromises();
    await wrapper.setProps({
      workspaceSettings: [{ panel: 'Action 方案', params: { execution_scheme: 'manual', cycles: 110 } }],
    });
    await wrapper.get('.choose-card').trigger('click');
    wrapper.getComponent(TaskCardPickerDialog).vm.$emit('select', card.card_id);
    await flushPromises();
    expect(wrapper.emitted('selection-changed')).toEqual([[true]]);
    expect(wrapper.get('.task-card-start').attributes('disabled')).toBeUndefined();
    expect(run).not.toHaveBeenCalled();
    await wrapper.get('.task-card-settings-link input').setValue(true);
    await wrapper.setProps({
      workspaceSettings: [{ panel: 'Action 方案', params: { execution_scheme: 'manual', cycles: 135 } }],
      workspaceSettingsError: '需要修复工作区参数',
    });
    expect(controls.canRun?.()).toBe(false);
    expect(wrapper.get('.task-card-start').attributes('disabled')).toBeDefined();
    await wrapper.setProps({ workspaceSettingsError: null });
    await wrapper.get('.task-card-start').trigger('click');
    expect(wrapper.emitted('run-card')).toHaveLength(1);
    await controls.submit?.();
    expect(run.mock.calls[0]?.[0]).toMatchObject({ card_id: card.card_id, task: '拿起杯子', cycles: 135 });
    expect(card.groups?.[0]?.params.cycles).toBe(50);
    expect(wrapper.emitted('started')).toEqual([[{ taskId: 'card-run', started: true }]]);
    wrapper.unmount();
  });

  it('keeps a busy System2 task authoritative and does not start on card UI clicks', async () => {
    const { wrapper, controls, run, get } = collector();
    await wrapper.setProps({ snapshot: snap({ busy: true, active_task_id: 'remote', active_instruction: '远程指令' }) });
    await wrapper.get('.choose-card').trigger('click');
    expect(wrapper.findComponent(TaskCardPickerDialog).exists()).toBe(false);
    expect(get).not.toHaveBeenCalled();
    await controls.submit?.();
    expect(run).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('renders the same task header and controls, with readiness and read-only details for execution', async () => {
    const fixtures = {
      client: { humanDialog: vi.fn().mockResolvedValue({ ok: true }) } as never,
      snapshot: snap(),
    };
    const submit = vi.fn(async () => {});
    const executionControls = reactive<RunControls>({
      canRun: () => false, validation: () => '请先选择任务卡', submit,
    });
    const debug = mount(CurrentTaskCard, { props: { ...fixtures, controls: {} } });
    const execution = mount(CurrentTaskCard, { props: { ...fixtures, controls: executionControls, readOnlyDetails: true } });
    expect(execution.get('.head').text()).toBe(debug.get('.head').text());
    expect(execution.get('.actions').text()).toBe(debug.get('.actions').text());
    expect(execution.get('.run-btn').attributes('aria-disabled')).toBe('true');
    expect(execution.get('.run-btn').attributes('title')).toBe('请先选择任务卡');
    expect(execution.find('[data-testid="execution-status"]').exists()).toBe(false);
    await execution.get('.run-btn').trigger('click');
    expect(execution.get('.ctl-note[role="status"]').text()).toContain('请先选择任务卡');
    expect(submit).not.toHaveBeenCalled();
    executionControls.canRun = () => true;
    await flushPromises();
    expect(execution.get('.run-btn').attributes('aria-disabled')).toBeUndefined();
    await execution.setProps({
      snapshot: snap({ busy: true, active_task_id: 'brain', active_instruction: '拿起杯子', active_vla_backend: 'internal-model', active_cycles: 50 }),
    });
    expect(execution.get('[data-testid="execution-instruction"]').text()).toBe('拿起杯子');
    expect(execution.find('.execution-toolbar').exists()).toBe(false);
    expect(execution.find('.task-body').exists()).toBe(true);
    expect(execution.find('.append-action, .quick-edit-btn').exists()).toBe(false);
    expect(execution.text()).not.toContain('internal-model');
    expect(execution.findAll('.actions .run-btn')).toHaveLength(1);
    debug.unmount();
    execution.unmount();
  });
});
