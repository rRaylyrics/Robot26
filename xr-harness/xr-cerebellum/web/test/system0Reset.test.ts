import { afterEach, describe, expect, it, vi } from 'vitest';
import { effectScope, nextTick } from 'vue';
import System0Panel from '../src/components/System0Panel.vue';
import { CerebellumClient, type System0StatePayload } from '../src/api';

// Exercise the component's setup controller in Vitest's Node environment.
// Lifecycle callbacks are drained explicitly; refs/computeds/watch are real.
const lifecycle = vi.hoisted(() => ({ mounted: [] as Array<() => Promise<void>>, unmounted: [] as Array<() => void> }));
vi.mock('vue', async (original) => ({
  ...await original<typeof import('vue')>(),
  onMounted: (callback: () => Promise<void>) => lifecycle.mounted.push(callback),
  onUnmounted: (callback: () => void) => lifecycle.unmounted.push(callback),
  useSSRContext: () => ({ modules: new Set() }),
}));
let scope = effectScope();
afterEach(() => { lifecycle.unmounted.splice(0).forEach(fn => fn()); scope.stop(); lifecycle.mounted.length = 0; vi.unstubAllGlobals(); });

async function setup(kind = 'simulation', busy = false) {
  const profile = { id: 'manaenv', label: 'ManaEnv', kind, status: 'deployed',
    reset_before_run: kind === 'simulation', scenes: [], scene_switch_mode: 'fixed' };
  const state = { selected: 'manaenv', selected_profile: profile, options: [profile],
    selected_scene: 'sort_blocks' } as unknown as System0StatePayload;
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }),
    resetSystem0: vi.fn().mockResolvedValue({ ok: true, detail: '重置请求已发送' }) };
  const confirm = vi.fn().mockReturnValue(true);
  vi.stubGlobal('window', { confirm, setTimeout: vi.fn() });
  scope = effectScope();
  const controller = scope.run(() => (System0Panel as any).setup(
    { client, system0: state, busy }, { expose: () => {}, emit: vi.fn() }));
  for (const callback of lifecycle.mounted.splice(0)) await callback();
  await nextTick();
  return { controller, client, confirm };
}

describe('simulation reset controller', () => {
  it('configures a new episode only from the selected environment declaration', async () => {
    const {controller, client} = await setup();
    const snapshot = {ok:true, env:{description:{episode_budget:{unit:'native_control_steps', applies_to:'new_episode',
      limit_option:'step_limit', disable_option:'disable_step_limit', default_state_field:'native_step_limit', current_state_field:'step_limit'},
      reset_options:{properties:{step_limit:{type:'integer',minimum:1}, disable_step_limit:{type:'boolean'}}}},
      state:{episode_id:'actual-episode', step_limit:200, native_step_limit:200}}};
    Object.assign(client, {rapSnapshot:vi.fn().mockResolvedValue(snapshot)});
    controller.requestReset();
    await Promise.resolve(); await nextTick();
    expect(controller.resetBudget.value.native).toBe(200);
    expect(controller.resetLimitMode.value).toBe('unlimited');
    controller.resetLimitMode.value = 'custom'; controller.resetStepLimit.value = 2000;
    await controller.resetScene();
    expect(client.resetSystem0).toHaveBeenCalledWith('manaenv','sort_blocks',{step_limit:2000},'actual-episode');
    controller.requestReset(); await Promise.resolve(); await nextTick();
    controller.resetLimitMode.value = 'unlimited';
    await controller.resetScene();
    expect(client.resetSystem0).toHaveBeenLastCalledWith('manaenv','sort_blocks',{disable_step_limit:true},'actual-episode');
  });
  it('is hidden for hardware', async () => {
    const { controller } = await setup('dual_arm');
    expect(controller.showReset.value).toBe(false);
  });
  it('shows new episode settings for a native reset capability regardless of motion classification', async () => {
    const {controller, client} = await setup('input');
    controller.applyExternalState({...controller.state.value,
      execution_profile:{...controller.state.value.selected_profile, reset_available:true}});
    expect(controller.showReset.value).toBe(true);
    Object.assign(client, {rapSnapshot:vi.fn().mockResolvedValue({ok:true,env:{
      state:{episode_id:'end',native_step_limit:1800},description:{reset_options:{properties:{}}}}})});
    controller.requestReset();
    await Promise.resolve(); await nextTick();
    expect(controller.resetBudget.value).toBeNull();
    expect(controller.resetSnapshot.value.env.state.native_step_limit).toBe(1800);
  });
  it('confirms and sends the selected simulator and scene', async () => {
    const { controller, client, confirm } = await setup();
    expect(controller.showReset.value).toBe(true);
    controller.requestReset();
    await controller.resetScene();
    expect(confirm).not.toHaveBeenCalled();
    expect(client.resetSystem0).toHaveBeenCalledWith('manaenv', 'sort_blocks');
    expect(controller.resetNote.value).toBe('重置请求已发送');
  });
  it('does nothing when confirmation is cancelled', async () => {
    const { controller, client } = await setup();
    controller.requestReset();
    controller.resetTarget.value = null;
    await controller.resetScene();
    expect(client.resetSystem0).not.toHaveBeenCalled();
  });
  it('rejects clicks while a task is active', async () => {
    const { controller, client, confirm } = await setup('simulation', true);
    expect(controller.resetDisabled.value).toBe(true);
    controller.requestReset();
    await controller.resetScene();
    expect(confirm).not.toHaveBeenCalled();
    expect(client.resetSystem0).not.toHaveBeenCalled();
  });
  it('prevents duplicate requests and shows server failures', async () => {
    const { controller, client } = await setup();
    let reject!: (reason: Error) => void;
    client.resetSystem0.mockImplementation(() => new Promise((_resolve, fail) => { reject = fail; }));
    controller.requestReset();
    const pending = controller.resetScene();
    expect(controller.resetDisabled.value).toBe(true);
    expect(controller.resetting.value).toBe(true);
    controller.requestReset();
    await controller.resetScene();
    expect(client.resetSystem0).toHaveBeenCalledOnce();
    reject(new Error('仿真重置失败'));
    await pending;
    expect(controller.resetError.value).toBe('仿真重置失败');
    expect(controller.resetDisabled.value).toBe(false);
  });
});

it('POSTs reset through the normal API prefix and propagates HTTP errors', async () => {
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true })));
  vi.stubGlobal('fetch', fetchMock);
  const client = new CerebellumClient('/cerebellum');
  await client.resetSystem0('manaenv', 'sort_blocks');
  expect(fetchMock).toHaveBeenCalledWith('/cerebellum/system0/reset', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ system0: 'manaenv', scene: 'sort_blocks' }),
  }));
  fetchMock.mockResolvedValue(new Response(JSON.stringify({ error: '任务正在运行' }), { status: 409 }));
  await expect(client.resetSystem0('manaenv', 'sort_blocks')).rejects.toThrow('409');
});


describe('System0 selection', () => {
  it('preserves a seed draft across polling and submits it through System0', async () => {
    const { controller, client } = await setup();
    controller.state.value.selected_profile.scene_seed_available = true;
    controller.applyExternalState({ ...controller.state.value, scene_runtime: { scene_state: 'ready', seed: 21 } });
    expect(controller.sceneSeed.value).toBe(21);
    controller.sceneSeed.value = 22;
    controller.applyExternalState({ ...controller.state.value });
    expect(controller.sceneSeed.value).toBe(22);
    const save = vi.fn().mockResolvedValue({ ...controller.state.value,
      scene_runtime: { scene_state: 'ready', seed: 22 } });
    Object.assign(client, { saveSystem0: save });
    await controller.onSceneSelect();
    expect(save).toHaveBeenCalledWith('manaenv', false, 'sort_blocks', undefined, 22);
    expect(controller.sceneSeed.value).toBe(22);
  });
  it('changes the slave binding without changing the executor or its scene', async () => {
    const { controller, client } = await setup();
    const hardware = { id: 'desktop', label: 'Desktop', kind: 'dual_arm', scenes: [] };
    controller.state.value.options.push(hardware);
    const save = vi.fn().mockResolvedValue({ ...controller.state.value,
      slave: { system0: 'desktop' } });
    Object.assign(client, { saveSystem0: save });
    controller.slaveDraft.value = 'desktop';
    // 保存从端绑定，不激活另一台 System0 或改变当前场景。
    await controller.commitSettings();
    expect(save).toHaveBeenCalledExactlyOnceWith('manaenv', undefined, undefined, {
      slave: { system0: 'desktop' },
    });
    expect(controller.state.value.selected).toBe('manaenv');
    expect(controller.sceneSelection.value).toBe('sort_blocks');
    expect(controller.saveError.value).toBeNull();
  });

  it('restores the target simulator scene returned by the server', async () => {
    const { controller, client } = await setup();
    const simulation = { id: 'sim-b', label: 'Simulator B', kind: 'simulation',
      scenes: [{id:'first'}, {id:'saved'}] };
    controller.state.value.options.push(simulation);
    const save = vi.fn().mockResolvedValue({ ...controller.state.value,
      selected: 'sim-b', selected_profile: simulation, selected_scene: 'saved' });
    Object.assign(client, { saveSystem0: save });
    controller.slaveDraft.value = 'sim-b';
    await controller.commitSettings();
    expect(save).toHaveBeenCalledExactlyOnceWith('manaenv', undefined, undefined, {
      slave: { system0: 'sim-b' },
    });
    expect(controller.sceneSelection.value).toBe('saved');
  });
});

describe('asynchronous scene loading', () => {
  it('shows loading, prevents another switch/reset, and accepts the backend completion', async () => {
    const { controller, client } = await setup();
    const loading = { ...controller.state.value, selected_scene:'cup_flip',
      scene_runtime:{scene_state:'loading', selected_scene:'cup_flip', operation_id:'op1'} };
    const save = vi.fn().mockResolvedValue(loading);
    Object.assign(client, { saveSystem0:save });
    controller.sceneSelection.value = 'cup_flip';
    await controller.onSceneSelect();
    expect(save).toHaveBeenCalledWith('manaenv', false, 'cup_flip');
    expect(controller.scenePending.value).toBe(true);
    expect(controller.resetDisabled.value).toBe(true);
    controller.sceneSelection.value = 'stack_cups';
    await controller.onSceneSelect();
    expect(save).toHaveBeenCalledOnce();
    controller.applyExternalState({...loading, scene_runtime:{scene_state:'ready', current_scene:'cup_flip'}});
    expect(controller.scenePending.value).toBe(false);
    expect(controller.sceneSelection.value).toBe('cup_flip');
  });
  it('allows retry of a failed selected scene', async () => {
    const {controller, client} = await setup();
    controller.state.value.scene_runtime = {scene_state:'failed', error:'startup failed'};
    const save=vi.fn().mockResolvedValue({...controller.state.value, scene_runtime:{scene_state:'loading'}});
    Object.assign(client, {saveSystem0:save});
    await controller.onSceneSelect();
    expect(save).toHaveBeenCalledOnce();
  });
});

it('polls authoritative scene state after loading, including a page refresh', async () => {
  const {controller, client} = await setup();
  controller.state.value.selected_profile.scene_switch_mode = 'restart';
  controller.state.value.scene_runtime = {scene_state:'loading', operation_id:'one'};
  const completed = {...controller.state.value, selected_scene:'cup_flip', scene_runtime:{scene_state:'ready', operation_id:'one'}};
  const getState = vi.fn().mockResolvedValue(completed);
  Object.assign(client, {system0:getState});
  await controller.pollScene();
  expect(getState).toHaveBeenCalledOnce();
  expect(controller.sceneSelection.value).toBe('cup_flip');
  expect(controller.scenePending.value).toBe(false);
});
