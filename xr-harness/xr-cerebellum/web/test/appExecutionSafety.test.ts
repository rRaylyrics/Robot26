import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import App from '../src/App.vue';
import { CerebellumClient, type Snapshot, type System0StatePayload } from '../src/api';
import AgentDevicePicker from '../src/components/AgentDevicePicker.vue';
import DeviceControls from '../src/components/DeviceControls.vue';
import WorkflowNav from '../src/components/WorkflowNav.vue';
import type { ControlStream } from '../src/controlStream';
import { setMode } from '../src/mode';

vi.mock('../src/taskHistoryCache', () => ({ primeTaskHistoryCache: vi.fn() }));
vi.mock('../src/agentAnnouncements', () => ({
  TAKEOVER_RETURNED: 'task.takeover.returned',
  startAgentAnnouncements: vi.fn(),
  stopAgentAnnouncements: vi.fn(),
  onAgentAnnouncements: vi.fn(),
  fetchAgentAnnouncementHistory: async () => [],
}));

let wrapper: VueWrapper | undefined;
const originalWidth = window.innerWidth;
afterEach(() => {
  wrapper?.unmount();
  vi.restoreAllMocks();
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: originalWidth });
  localStorage.clear();
});

async function mountConsole() {
  let executor = 'anchor';
  const control = vi.spyOn(CerebellumClient.prototype, 'connectControl').mockReturnValue({ stop() {} } as ControlStream);
  const system0 = vi.spyOn(CerebellumClient.prototype, 'system0').mockImplementation(async () =>
    ({ ok: true, selected: 'anchor', execution: executor }) as System0StatePayload);
  vi.spyOn(CerebellumClient.prototype, 'statusWithTiming').mockImplementation(async () => ({
    snapshot: { ok: true, busy: false, system0: 'anchor', execution_system0: executor } as Snapshot,
    serverMs: 1,
  }));
  vi.spyOn(CerebellumClient.prototype, 'settings').mockResolvedValue({} as never);
  vi.spyOn(CerebellumClient.prototype, 'watcherSchemes').mockResolvedValue({} as never);
  setMode('agent');
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1024 });
  wrapper = shallowMount(App, {
    attachTo: document.body,
    global: { renderStubDefaultSlot: true, stubs: { WorkflowNav: false, DeviceControls: false, SafetyStop: false, teleport: true } },
  });
  await flushPromises();

  const onControl = control.mock.calls[0]![0];
  onControl({ type: 'state.changed' } as never);
  await flushPromises();
  return { app: wrapper, onControl, system0, setExecutor: (next: string) => { executor = next; } };
}

it('keeps the selected device and one safety control pair visible in navigation across views', async () => {
  const { app } = await mountConsole();
  const controls = app.get('.workflow-nav .nav-device-controls');
  expect(controls.isVisible()).toBe(true);
  expect(controls.find('.zero-btn').exists()).toBe(true);
  expect(controls.find('.stop-btn').exists()).toBe(true);
  const devices = controls.get('.nav-device-group');
  const system = controls.get('.nav-system-group');
  expect(devices.attributes('role')).toBe('group');
  expect(devices.findComponent(AgentDevicePicker).exists()).toBe(true);
  expect(devices.find('.zero-btn').exists()).toBe(true);
  expect(devices.find('.stop-btn').exists()).toBe(true);
  expect(system.findComponent(AgentDevicePicker).exists()).toBe(false);
  expect(system.find('.stop-btn').exists()).toBe(false);
  for (const tab of ['history', 'sysmon', 'settings'] as const) {
    app.getComponent(WorkflowNav).vm.$emit('tab', tab);
    await flushPromises();
    expect(controls.isVisible()).toBe(true);
  }
  expect(app.findAllComponents(DeviceControls)).toHaveLength(1);
  expect(app.findAllComponents(AgentDevicePicker)).toHaveLength(1);
});

it('reloads device context on a slave-only change or an unbind while the anchor stays fixed', async () => {
  const { app, onControl, system0, setExecutor } = await mountConsole();
  expect(app.getComponent(AgentDevicePicker).props('executionId')).toBe('anchor');
  system0.mockClear();

  for (const [index, next] of ['new-slave', ''].entries()) {
    setExecutor(next);
    onControl({ type: 'state.patch', revision: index + 1, payload: { set: { execution_system0: next } } } as never);
    await flushPromises();
    expect(app.getComponent(AgentDevicePicker).props('executionId')).toBe(next);
  }
  expect(system0).toHaveBeenCalledTimes(2);
});
