import { expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { applyCardDeviceSelection, useExecutionDeviceSelection } from '../src/executionDeviceSelection';
import type { CerebellumClient, System0Machine, System0StatePayload } from '../src/api';
const stateOf = (execution: string) => ({ ok: true, selected: 'anchor', execution,
  master: { system0: 'input' }, slave: { system0: execution } }) as System0StatePayload;
function setup() {
  const state = ref<System0StatePayload | null>(stateOf('old'));
  const blocked = ref(false);
  const machines = ref([{ id: 'new', online: true, slave_ok: true }] as System0Machine[]);
  const client = { system0: vi.fn().mockResolvedValue(stateOf('old')),
    saveSystem0: vi.fn().mockResolvedValue(stateOf('new')) };
  const selection = useExecutionDeviceSelection(client as unknown as CerebellumClient, state, machines, blocked);
  return { state, blocked, machines, client, selection };
}
it('patches the executor using fresh settings and updates only after server confirmation', async () => {
  const { state, client, selection } = setup();
  let finish!: (value: System0StatePayload) => void;
  client.system0.mockResolvedValue({ ...stateOf('old'), selected: 'fresh-anchor' });
  client.saveSystem0.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const saved = selection.select('new');
  await Promise.resolve();
  expect(client.saveSystem0).toHaveBeenCalledExactlyOnceWith('fresh-anchor', undefined, undefined, { slave: { system0: 'new' } });
  expect(state.value?.execution).toBe('old');
  expect(selection.pendingId.value).toBe('new');
  expect(await selection.select('new')).toBe(false);
  finish(stateOf('new'));
  expect(await saved).toBe(true);
  expect(state.value?.execution).toBe('new');
  expect(state.value?.master?.system0).toBe('input');
  expect(selection.pendingId.value).toBe('');
});
it('retains confirmed execution and displays the error if the save is rejected', async () => {
  const { state, client, selection } = setup();
  client.saveSystem0.mockRejectedValue(new Error('busy: system0 control is owned'));
  expect(await selection.select('new')).toBe(false);
  expect(state.value?.execution).toBe('old');
  expect(selection.error.value).toContain('busy');
  expect(selection.pendingId.value).toBe('');
});
it('reconciles a lost response before deciding whether the device really switched', async () => {
  const { state, client, selection } = setup();
  client.system0.mockResolvedValueOnce(stateOf('old')).mockResolvedValueOnce(stateOf('new'));
  client.saveSystem0.mockRejectedValue(new Error('connection lost'));
  expect(await selection.select('new')).toBe(true);
  expect(state.value?.execution).toBe('new');
  expect(selection.error.value).toBe('');
});
it.each(['busy', 'offline', 'unsupported'])('does not save when %s', async reason => {
  const { blocked, machines, client, selection } = setup();
  if (reason === 'busy') blocked.value = true;
  if (reason === 'offline') machines.value[0]!.online = false;
  if (reason === 'unsupported') machines.value[0]!.slave_ok = false;
  expect(await selection.select('new')).toBe(false);
  expect(client.saveSystem0).not.toHaveBeenCalled();
  expect(selection.error.value).not.toBe('');
});
it('rejects switching if a task starts during the fresh-state read', async () => {
  const { blocked, client, selection } = setup();
  client.system0.mockImplementation(async () => { blocked.value = true; return stateOf('old'); });
  expect(await selection.select('new')).toBe(false);
  expect(client.saveSystem0).not.toHaveBeenCalled();
});
it('ignores an old background read that returns after a successful device switch', async () => {
  const { state, client, selection } = setup();
  let finish!: (value: System0StatePayload) => void;
  client.system0.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const reading = selection.refresh();
  expect(await selection.select('new')).toBe(true);
  finish(stateOf('old'));
  await reading;
  expect(state.value?.execution).toBe('new');
});

it('applies a confirmed card to the slave, retaining the settings anchor and master', async () => {
  const { client } = setup();
  const result = await applyCardDeviceSelection(client as unknown as CerebellumClient, { selected: 'new' });
  expect(client.saveSystem0).toHaveBeenCalledExactlyOnceWith('anchor', undefined, undefined, { slave: { system0: 'new' } });
  expect(result.execution).toBe('new');
  expect(result.master?.system0).toBe('input');
});

it('keeps the executor when a card carries only gripper configuration', async () => {
  const { client } = setup();
  client.saveSystem0.mockResolvedValue({ ...stateOf('old'), gripper_reverse: true });
  const result = await applyCardDeviceSelection(client as unknown as CerebellumClient, { gripper_reverse: true });
  expect(client.saveSystem0).toHaveBeenCalledExactlyOnceWith('anchor', true);
  expect(result.execution).toBe('old');
});

it('does not report a card device applied if the server retains another executor', async () => {
  const { client } = setup();
  client.saveSystem0.mockResolvedValue(stateOf('old'));
  await expect(applyCardDeviceSelection(client as unknown as CerebellumClient, { selected: 'new' })).rejects.toThrow('执行设备未切换');
});
