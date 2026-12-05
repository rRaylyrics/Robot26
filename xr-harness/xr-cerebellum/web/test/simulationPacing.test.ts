import { afterEach, expect, it, vi } from 'vitest';
import { effectScope, nextTick, reactive } from 'vue';
import SimulationQualityPanel from '../src/components/SimulationQualityPanel.vue';

vi.mock('vue', async (original) => ({...await original<typeof import('vue')>(), useSSRContext: () => ({modules: new Set()})}));
const scopes: ReturnType<typeof effectScope>[] = [];
afterEach(() => {scopes.splice(0).forEach(scope => scope.stop());});
const measured = (rtc = true) => ({settings: {enabled: true, maximum: 'unlimited'}, rtc,
  report: {rtc_limit: rtc ? 2 : null, effective: rtc ? 2 : 'unlimited', state: 'measured', samples: 32, latency_p95_ms: 100}});

async function setup(policy = measured) {
  const client = {rapSnapshot: vi.fn().mockResolvedValue({description: {capabilities: []}}),
    simulationPacing: vi.fn().mockImplementation((_s, rtc) => Promise.resolve({ok: true, policy: policy(rtc)})),
    saveSimulationPacing: vi.fn().mockResolvedValue(measured())};
  const props = reactive({client, system0: 'sim', rtc: true, vlaBackend: 'model', busy: false});
  const scope = effectScope(); scopes.push(scope);
  const controller = scope.run(() => (SimulationQualityPanel as any).setup(props, {expose: () => {}}));
  await nextTick(); await nextTick();
  return {controller, props, client};
}

it('disables scales above the RTC bound and clamps an unlimited draft', async () => {
  const {controller} = await setup();
  expect(controller.scale.value).toBe('2');
  expect(controller.scaleOptions.value.find((o: any) => o.value === '16').disabled).toBe(true);
  expect(controller.scaleOptions.value.find((o: any) => o.value === 'unlimited').disabled).toBe(true);
});

it('removes RTC speed limits when the Action RTC switch is turned off', async () => {
  const {controller, props, client} = await setup();
  props.rtc = false;
  await nextTick(); await nextTick();
  expect(client.simulationPacing).toHaveBeenLastCalledWith('sim', false, 'model');
  expect(controller.scaleOptions.value.find((o: any) => o.value === 'unlimited').disabled).toBe(false);
});

it('saves the selected device and model plus the explicit world ceiling', async () => {
  const {controller, client} = await setup();
  await controller.savePacing();
  expect(client.saveSimulationPacing).toHaveBeenCalledWith('sim', true, 'model', true, 2);
});

it('preserves world drafts and restores the intended maximum across RTC toggles', async () => {
  const {controller, props} = await setup();
  controller.acceleration.value = false;
  props.rtc = false;
  await nextTick(); await nextTick();
  controller.scale.value = '16'; controller.rememberScale();
  props.rtc = true;
  await nextTick(); await nextTick();
  expect(controller.acceleration.value).toBe(false);
  expect(controller.scale.value).toBe('2');
  props.rtc = false;
  await nextTick(); await nextTick();
  expect(controller.scale.value).toBe('16');
});

it('retains the measured hardware ceiling when RTC is switched off', async () => {
  const {controller, props} = await setup((rtc) => ({...measured(rtc),
    hardware: {state: 'measured', quality: 'standard', limit: 2.25, measured_maximum: 2.5},
    report: {...measured(rtc).report, speed_limit: rtc ? 2 : 2.25}}));
  props.rtc = false;
  await nextTick(); await nextTick();
  expect(controller.scale.value).toBe('2.25');
  expect(controller.scaleOptions.value.find((o: any) => o.value === '2.25').disabled).toBe(false);
  expect(controller.scaleOptions.value.find((o: any) => o.value === '4').disabled).toBe(true);
  expect(controller.scaleOptions.value.find((o: any) => o.value === 'unlimited').disabled).toBe(true);
});

it('does not offer acceleration based only on idle rendering or historical RTC pace', async () => {
  const {controller, props} = await setup((rtc) => ({...measured(rtc),
    hardware: {state: 'awaiting_physics_measurement', limit: 1},
    report: {...measured(rtc).report, speed_limit: 1}}));
  props.rtc = false;
  await nextTick(); await nextTick();
  expect(controller.scale.value).toBe('1');
  expect(controller.scaleOptions.value.find((o: any) => o.value === '2').disabled).toBe(true);
});
