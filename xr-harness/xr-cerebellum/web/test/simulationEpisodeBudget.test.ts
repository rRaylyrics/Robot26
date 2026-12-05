import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import type { CerebellumClient, RapSnapshot } from '../src/api';
import SimulationQualityPanel from '../src/components/SimulationQualityPanel.vue';
import SimulationEpisodeBudgetPanel from '../src/components/SimulationEpisodeBudgetPanel.vue';

const snapshot: RapSnapshot = {
  ok: true, status: {}, system0: 'sim',
  description: {capabilities: [{
    instance_id: 'world', capability: 'budget', definition: {
      access: 'write', kind: 'action', profile: 'rap://management/simulation/set-episode-budget/v1',
      input: {properties: {step_limit: {type: 'integer', minimum: 1, maximum: 1000},
        disable_step_limit: {type: 'boolean'}}},
    },
  }]},
  env: {score: {}, state: {episode_id: 'ep-1', steps: 20, step_limit: 200, native_step_limit: 200, ready: true},
    description: {episode_budget: {
      unit: 'native_control_steps', live_target: {instance_id: 'world', capability: 'budget'},
      current_state_field: 'step_limit', default_state_field: 'native_step_limit',
      limit_option: 'step_limit', disable_option: 'disable_step_limit',
    }}},
};

it('uses the discovered target even while the simulator owns the motion slot', async () => {
  const client = {
    rapSnapshot: vi.fn().mockResolvedValue(snapshot),
    simulationPacing: vi.fn().mockResolvedValue({ok: true, policy: null}),
    rapCallNative: vi.fn().mockResolvedValue({ok: true}),
  };
  const wrapper = mount(SimulationQualityPanel, {props: {
    client: client as unknown as CerebellumClient, system0: 'sim', busy: true,
  }});
  await flushPromises();
  const panel = wrapper.getComponent(SimulationEpisodeBudgetPanel);
  await panel.get('select').setValue('unlimited');
  expect(panel.get('button').attributes('disabled')).toBeUndefined();
  await panel.get('button').trigger('click');
  await flushPromises();
  expect(client.rapCallNative).toHaveBeenCalledWith('sim', 'world', 'budget',
    {expected_episode_id: 'ep-1', disable_step_limit: true}, expect.any(String));
  expect(client.rapSnapshot).toHaveBeenCalledTimes(2);
  wrapper.unmount();
});

it('enforces the declared bounds and refuses a stale episode in the form', async () => {
  const client = {rapCallNative: vi.fn().mockResolvedValue({ok: true})};
  const panel = mount(SimulationEpisodeBudgetPanel, {props: {
    client: client as unknown as CerebellumClient, system0: 'sim', snapshot,
  }});
  await panel.get('select').setValue('custom');
  await panel.get('input').setValue('20');
  expect(panel.get('button').attributes('disabled')).toBeDefined();
  await panel.get('input').setValue('1001');
  expect(panel.get('button').attributes('disabled')).toBeDefined();
  await panel.get('input').setValue('220');
  expect(panel.get('button').attributes('disabled')).toBeUndefined();
  await panel.setProps({episodeId: 'ep-2'});
  expect(panel.get('button').attributes('disabled')).toBeDefined();
  expect(client.rapCallNative).not.toHaveBeenCalled();
  panel.unmount();
});
