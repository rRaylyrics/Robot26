import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils';
import CollectorConsole from '../src/components/CollectorConsole.vue';
import TaskCardPickerDialog from '../src/components/TaskCardPickerDialog.vue';
import type { CerebellumClient, RunBusy, RunReply, RunRequest, Snapshot, System0StatePayload } from '../src/api';
import CardRunSettings from '../src/components/CardRunSettings.vue';
import type { RunControls } from '../src/controls';
import type { TaskCard } from '../src/taskCard';
vi.mock('../src/uiPrefsSync', () => ({ startUiPrefsSync: vi.fn() }));
let wrapper: VueWrapper | undefined;
afterEach(() => { wrapper?.unmount(); vi.useRealTimers(); });
const idle = { busy: false, run_slot_busy: false } as Snapshot;
async function prepare(device = false) {
  const card: TaskCard = { kind: 'xr-cerebellum-task-card', schema_version: 1,
    card_id: 'tc-1234567890abcdef', title: '收纳验证', purpose: 'collection',
    instruction: { mode: 'single', instruction: '收纳验证' },
    groups: [{ panel: 'watcher', params: { watcher_type: 'human', watcher_scheme: 'human' } },
      ...(device ? [{ panel: 'system0', params: { system0: 'test-device' } }] : [])],
  };
  const client = {
    config: vi.fn(async () => ({})),
    run: vi.fn(async (_request: RunRequest): Promise<RunReply | RunBusy> => ({ ok: true, accepted: true, started: true, task_id: 'round-1' })),
    tasks: vi.fn(async () => ({ tasks: [{ task_id: 'round-1', verdict: 'complete', recording: { status: 'finalizing' } }] })),
    system0: vi.fn(async () => ({ selected: 'test-device', gripper_reverse: false })),
    saveSystem0: vi.fn(async () => ({})), masterFollow: vi.fn(),
  };
  const controls: RunControls = {};
  wrapper = shallowMount(CollectorConsole, { global: { stubs: { teleport: false } }, props: { client: client as unknown as CerebellumClient,
    snapshot: idle, controls, cardsApi: { list: async () => [], get: async () => card } as never } });
  await flushPromises();
  await wrapper.get('button.choose-card').trigger('click');
  await flushPromises();
  wrapper.getComponent(TaskCardPickerDialog).vm.$emit('select', card.card_id);
  await flushPromises();
  return { client, controls };
}
describe('collection workflow', () => {
  it('shows selection guidance until a card is explicitly loaded, even when cards are available', async () => {
    const card: TaskCard = { kind: 'xr-cerebellum-task-card', schema_version: 1,
      card_id: 'tc-empty-state', title: '待选择的卡片', purpose: 'collection',
      instruction: { mode: 'single', instruction: '收纳积木' }, groups: [],
    };
    const client = { config: vi.fn(async () => ({})), run: vi.fn(), saveSystem0: vi.fn() };
    const cardsApi = { list: vi.fn(async () => [card]), get: vi.fn(async () => card) };
    const controls: RunControls = {};
    wrapper = shallowMount(CollectorConsole, { global: { stubs: { teleport: false } }, props: {
      client: client as unknown as CerebellumClient, cardsApi: cardsApi as never, snapshot: idle, controls,
    } });
    await flushPromises();
    expect(wrapper.get('[data-testid="execution-empty"]').text()).toContain('先选择一张任务卡');
    expect(wrapper.text()).not.toContain(card.title);
    expect(wrapper.find('.readonly-label').exists()).toBe(false);
    expect(wrapper.findComponent(CardRunSettings).exists()).toBe(false);
    expect(controls.canRun?.()).toBe(false);
    expect(cardsApi.get).not.toHaveBeenCalled();
    await controls.submit?.();
    expect(client.run).not.toHaveBeenCalled();

    await wrapper.get('button.choose-card').trigger('click');
    await flushPromises();
    expect(wrapper.getComponent(TaskCardPickerDialog).props('cards')).toEqual([card]);
    wrapper.getComponent(TaskCardPickerDialog).vm.$emit('select', card.card_id);
    await flushPromises();
    expect(wrapper.find('[data-testid="execution-empty"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="selected-execution-card"]').text()).toContain('收纳积木');
    expect(wrapper.getComponent(CardRunSettings).props('card')).toEqual(card);
    expect(wrapper.get('.readonly-label').text()).toBe('只读');
    expect(controls.canRun?.()).toBe(true);
    expect(client.run).not.toHaveBeenCalled();
    expect(client.saveSystem0).not.toHaveBeenCalled();
  });
  it('separates loading a task card from applying its device configuration', async () => {
    const { client, controls } = await prepare(true);
    expect(client.saveSystem0).not.toHaveBeenCalled();
    expect(controls.canRun?.()).toBe(false);
    await controls.submit?.();
    expect(client.run).not.toHaveBeenCalled();
    expect(wrapper!.text()).toContain('应用卡片设备配置');
  });
  it('shares live System0 information and publishes only confirmed device configuration', async () => {
    const { client, controls } = await prepare(true);
    const current = { ok: true, selected: 'anchor', execution: 'old-device', gripper_reverse: false } as System0StatePayload;
    const applied = { ...current, execution: 'test-device' };
    await wrapper!.setProps({ system0: current });
    expect(wrapper!.getComponent(CardRunSettings).props('system0')).toEqual(current);
    expect(wrapper!.emitted('system0-changed')).toBeUndefined();
    client.system0.mockResolvedValue(current);
    client.saveSystem0.mockResolvedValue(applied);
    await wrapper!.get('button.apply-device').trigger('click');
    await flushPromises();
    expect(wrapper!.emitted('system0-changed')).toEqual([[applied]]);
    expect(controls.canRun?.()).toBe(true);
    expect(client.run).not.toHaveBeenCalled();
  });
  it('requires confirmation again after another page changes the executor', async () => {
    const { client, controls } = await prepare(true);
    const current = { ok: true, selected: 'anchor', execution: 'test-device', gripper_reverse: false } as System0StatePayload;
    await wrapper!.setProps({ system0: current });
    client.system0.mockResolvedValue(current);
    await wrapper!.get('button.apply-device').trigger('click');
    await flushPromises();
    await controls.submit?.();
    expect(client.run).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      expected_execution_system0: 'test-device',
    }));

    await wrapper!.setProps({ system0: { ...current, execution: 'other-device' } });
    expect(controls.canRun?.()).toBe(false);
    await controls.submit?.();
    expect(client.run).toHaveBeenCalledTimes(1);

    // Even returning to the original device requires a fresh confirmation.
    await wrapper!.setProps({ system0: current });
    expect(controls.canRun?.()).toBe(false);
  });
  it('requires confirmation again when admission sees a switch before the UI', async () => {
    const { client, controls } = await prepare(true);
    const current = { ok: true, selected: 'anchor', execution: 'test-device', gripper_reverse: false } as System0StatePayload;
    await wrapper!.setProps({ system0: current });
    client.system0.mockResolvedValue(current);
    await wrapper!.get('button.apply-device').trigger('click');
    await flushPromises();
    client.run.mockResolvedValueOnce({ ...idle, code: 'execution_device_changed', error: 'executor changed' });
    await controls.submit?.();
    expect(controls.note?.()).toMatchObject({ ok: false, text: expect.stringContaining('重新确认') });
    expect(controls.canRun?.()).toBe(false);
  });
  it('prevents another run while control release is pending and separates package state from verdict', async () => {
    const { client, controls } = await prepare();
    expect(controls.canRun?.()).toBe(true);
    await controls.submit?.();
    await wrapper!.setProps({ snapshot: { ...idle, busy: true } });
    await wrapper!.setProps({ snapshot: { ...idle, run_slot_busy: true } });
    await flushPromises();
    expect(controls.canRun?.()).toBe(false);
    await controls.submit?.();
    expect(client.run).toHaveBeenCalledTimes(1);
    expect(wrapper!.text()).toContain('等待释放');
    expect(wrapper!.text()).toContain('完成');
    expect(wrapper!.text()).toContain('正在录制或整理');
    await wrapper!.setProps({ snapshot: idle });
    expect(controls.canRun?.()).toBe(true);
  });
});

it('loads a card into the workspace and runs the live instruction and settings', async () => {
  const card: TaskCard = {
    kind: 'xr-cerebellum-task-card', schema_version: 1, card_id: 'tc-live', title: '联动任务',
    purpose: 'collection', instruction: { mode: 'single', instruction: '原始指令' },
    groups: [{ panel: 'motion', params: { cycles: 20 } }],
  };
  const controls: RunControls = {};
  const applyWorkspaceCard = vi.fn(async () => undefined);
  const client = { run: vi.fn(async () => ({ ok: true, accepted: true, started: true, task_id: 'run-linked' })) };
  wrapper = shallowMount(CollectorConsole, { global: { stubs: { teleport: false } }, props: {
    client: client as unknown as CerebellumClient, cardsApi: { list: async () => [], get: async () => card } as never,
    snapshot: idle, controls, directStart: true, applyWorkspaceCard,
    workspaceInstruction: { mode: 'single', instruction: '尚未加载时的工作区指令' },
  } });
  expect(wrapper.get('[data-testid="workspace-task-preview"]').text()).toContain('尚未加载时的工作区指令');
  await wrapper.get('.choose-card').trigger('click');
  await flushPromises();
  wrapper.getComponent(TaskCardPickerDialog).vm.$emit('select', card.card_id);
  await flushPromises();
  expect(applyWorkspaceCard).toHaveBeenCalledWith(card);
  await wrapper.setProps({
    workspaceInstruction: { mode: 'instruction-list', steps: ['编辑后的步骤'] },
    workspaceSettings: [{ panel: 'motion', params: { cycles: 42 } }],
  });
  expect(wrapper.get('[data-testid="selected-execution-card"]').text()).toContain('编辑后的步骤');
  expect(wrapper.getComponent(CardRunSettings).props('card')?.groups?.[0]?.params.cycles).toBe(42);
  await wrapper.setProps({ workspaceValidation: '请至少添加一条指令后再运行' });
  expect(controls.canRun?.()).toBe(false);
  await controls.submit?.();
  expect(client.run).not.toHaveBeenCalled();
  await wrapper.setProps({ workspaceValidation: null });
  await controls.submit?.();
  expect(client.run).toHaveBeenCalledWith(expect.objectContaining({ cycles: 42, instructions: ['编辑后的步骤'], card_id: card.card_id }));
});
