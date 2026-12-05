import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import { HttpError } from '../src/api';
import type { CerebellumClient, RapSnapshot } from '../src/api';
import SimulationQualityPanel from '../src/components/SimulationQualityPanel.vue';

const snapshot: RapSnapshot = {
  ok: true, status: {}, system0: 'sim',
  description: {
    devices: [{instance_id: 'world', type: 'simulation'}],
    capabilities: [{instance_id: 'world', capability: 'set_render_quality', definition: {kind: 'action'}}],
  },
  simulation: {render_quality: {settings: {
    maximum: 'standard', preview: 'preview', observation: 'standard', recording: 'standard', keep_warm: true,
  }}},
};

async function setup() {
  const client = {
    rapSnapshot: vi.fn().mockResolvedValue(snapshot),
    simulationPacing: vi.fn().mockResolvedValue({ok: true, policy: null}),
    rapExecute: vi.fn().mockResolvedValue({ok: true}),
  };
  const panel = mount(SimulationQualityPanel, {props: {client: client as unknown as CerebellumClient, system0: 'sim'}});
  await flushPromises();
  return {panel, client};
}

it('adjusts quality up or down in one draft and submits all fields atomically', async () => {
  const {panel, client} = await setup();
  const [maximum, preview, observation, recording] = panel.findAll<HTMLSelectElement>('select');
  await observation!.setValue('high');
  expect(maximum!.element.value).toBe('high');
  expect(panel.get('[role="status"]').text()).toBe('统一画质上限已自动提高到「高」。');
  await maximum!.setValue('standard');
  expect(preview!.element.value).toBe('preview');
  expect(observation!.element.value).toBe('standard');
  expect(recording!.element.value).toBe('standard');
  expect(panel.get('[role="status"]').text()).toBe('超过上限的项目已自动调低到「标准」。');
  expect(client.rapExecute).not.toHaveBeenCalled();
  await panel.get('button').trigger('click');
  await flushPromises();
  expect(client.rapExecute).toHaveBeenCalledWith('sim', [{
    instance_id: 'world', capability: 'set_render_quality',
    action: {maximum: 'standard', preview: 'preview', observation: 'standard', recording: 'standard'},
  }]);
  expect(panel.get('[role="status"]').text()).toBe('画质设置已应用。');
  panel.unmount();
});

it('explains the native quality error in text', async () => {
  const {panel, client} = await setup();
  client.rapExecute.mockRejectedValueOnce(new HttpError(500, JSON.stringify({
    error: '_MultiThreadedRendezvous: INVALID_ARGUMENT: preview minimum high exceeds render ceiling standard',
  })));
  await panel.get('button').trigger('click');
  await flushPromises();
  expect(panel.get('[role="alert"]').text()).toBe('仿真画质超出上限。请求为「高」，当前上限为「标准」。');
  panel.unmount();
});
