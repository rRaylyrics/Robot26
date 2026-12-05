// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import AgentDevicePicker from '../src/components/AgentDevicePicker.vue';
import AgentDeviceInfo from '../src/components/AgentDeviceInfo.vue';
import type { CerebellumClient, System0Machine } from '../src/api';

vi.mock('../src/polling', () => ({ usePoller: (refresh: () => Promise<void>) => { void refresh(); } }));
vi.mock('../src/cacheStream', () => ({ cacheState: {}, startCacheStream: vi.fn() }));
const machines: System0Machine[] = ['one', 'two'].map(id => ({
  id, label: `Robot ${id}`, address: `${id}:50055`, runtime_id: id,
  online: true, error: null, master_ok: false, slave_ok: true,
  master_follow_ok: false, gripper: false, capabilities_count: 5,
}));
const wrappers: VueWrapper[] = [];
afterEach(() => { wrappers.splice(0).forEach(wrapper => wrapper.unmount()); });
function picker(busy = false, portal = false) {
  const client = { system0Machines: vi.fn().mockResolvedValue({ ok: true, machines }), saveSystem0: vi.fn(), connectSystem0: vi.fn() };
  const wrapper = mount(AgentDevicePicker, {
    attachTo: document.body,
    props: { client: client as unknown as CerebellumClient, executionId: 'one', busy },
    global: { stubs: { teleport: !portal, System0MachineDetailModal: { name: 'System0MachineDetailModal', props: ['machine'], template: '<div v-if="machine" role="dialog">{{ machine.label }}</div>' }, System0RegisterModal: { name: 'System0RegisterModal', props: ['visible'], emits: ['registered', 'close'], template: '<div v-if="visible" data-testid="registration" />' } } },
  });
  wrappers.push(wrapper);
  return { wrapper, client };
}
it('shows the execution device status separately from its navigation icon', async () => {
  const { wrapper } = picker();
  await wrapper.setProps({ navigation: true });
  await flushPromises();
  expect(wrapper.find('.rap-icon').exists()).toBe(true);
  expect(wrapper.get('.device-state-dot').attributes('data-connection')).toBe('online');
  expect(wrapper.get('[aria-haspopup="dialog"]').attributes('aria-description')).toContain('在线');
  await wrapper.setProps({ pendingId: 'two' });
  expect(wrapper.get('.device-state-dot').attributes('data-connection')).toBe('switching');
  await wrapper.setProps({ pendingId: '', executionId: 'unknown' });
  expect(wrapper.get('.device-state-dot').attributes('data-connection')).toBe('unknown');
});
it('requests a real execution switch and keeps the old checkmark until confirmed', async () => {
  const { wrapper } = picker();
  await flushPromises();
  await wrapper.get('[aria-haspopup="dialog"]').trigger('click');
  await wrapper.get('[aria-label="切换到 Robot two"]').trigger('click');
  expect(wrapper.emitted('select')).toEqual([['two']]);
  expect(wrapper.get('[aria-label="切换到 Robot one"]').attributes('aria-pressed')).toBe('true');
  expect(wrapper.find('[role="dialog"]').exists()).toBe(true);
  await wrapper.setProps({ pendingId: 'two' });
  expect(wrapper.get('[role="status"]').text()).toContain('正在切换');
  expect(wrapper.get('[aria-label="切换到 Robot two"]').attributes('disabled')).toBeDefined();
  await wrapper.setProps({ executionId: 'two', pendingId: '' });
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  expect(wrapper.get('[aria-haspopup="dialog"]').text()).toContain('Robot two');
});
it('shows a rejected switch in the menu and retains the actual execution checkmark', async () => {
  const { wrapper } = picker();
  await flushPromises();
  await wrapper.get('[aria-haspopup="dialog"]').trigger('click');
  await wrapper.get('[aria-label="切换到 Robot two"]').trigger('click');
  await wrapper.setProps({ selectionError: '设备正在执行，无法切换。' });
  expect(wrapper.get('[role="alert"]').text()).toContain('无法切换');
  expect(wrapper.get('[aria-label="切换到 Robot one"]').attributes('aria-pressed')).toBe('true');
});
it('adds the registered device to the menu without changing execution automatically', async () => {
  const { wrapper, client } = picker();
  await flushPromises();
  await wrapper.get('[aria-haspopup="dialog"]').trigger('click');
  await wrapper.get('.add-device').trigger('click');
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  expect(wrapper.find('[data-testid="registration"]').exists()).toBe(true);
  const added = { ...machines[0]!, id: 'three', label: 'Robot three' };
  client.system0Machines.mockResolvedValue({ ok: true, machines: [...machines, added] });
  const state = { ok: true, connected: 'three', execution: 'one' };
  wrapper.findComponent({ name: 'System0RegisterModal' }).vm.$emit('registered', state);
  await flushPromises();
  expect(wrapper.emitted('registered')).toEqual([[state]]);
  expect(wrapper.emitted('select')).toBeUndefined();
  expect(wrapper.get('[role="dialog"]').text()).toContain('设备已添加');
  expect(wrapper.emitted('inventory')?.at(-1)).toEqual([[...machines, added]]);
  expect(wrapper.find('[data-testid="registration"]').exists()).toBe(false);
});
it('prevents switching execution or adding a device while busy', async () => {
  const { wrapper } = picker(true);
  await flushPromises();
  await wrapper.get('[aria-haspopup="dialog"]').trigger('click');
  expect(wrapper.get('.add-device').attributes('disabled')).toBeDefined();
  await wrapper.get('.add-device').trigger('click');
  expect(wrapper.find('[data-testid="registration"]').exists()).toBe(false);
  await wrapper.get('[aria-label="切换到 Robot two"]').trigger('click');
  expect(wrapper.emitted('select')).toBeUndefined();
});
it('dismisses the dropdown with Escape and outside clicks', async () => {
  const { wrapper } = picker();
  await flushPromises();
  const trigger = wrapper.get('[aria-haspopup="dialog"]');
  await trigger.trigger('click');
  await wrapper.get('[role="dialog"]').trigger('keydown', { key: 'Escape' });
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  expect(document.activeElement).toBe(trigger.element);
  await trigger.trigger('click');
  document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
  await flushPromises();
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
});
it('closes details when inspecting a different device and updates its identity', async () => {
  const wrapper = mount(AgentDeviceInfo, {
    props: { client: {} as CerebellumClient, machine: machines[0]!, executionId: 'one', busy: false },
    global: { stubs: { System0MachineDetailModal: { props: ['machine'], template: '<div v-if="machine" role="dialog">{{ machine.label }}</div>' } } },
  });
  wrappers.push(wrapper);
  await wrapper.get('button').trigger('click');
  expect(wrapper.get('[role="dialog"]').text()).toBe('Robot one');
  await wrapper.setProps({ machine: machines[1]! });
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  expect(wrapper.get('h2').text()).toBe('Robot two');
  expect(wrapper.text()).toContain('two:50055');
  expect(wrapper.text()).not.toContain('当前执行设备');
});

it('opens details while busy without selecting or connecting a device', async () => {
  const { wrapper, client } = picker(true);
  await flushPromises();
  await wrapper.get('.device-picker-trigger').trigger('click');
  await wrapper.get('[aria-label="查看 Robot two 的设备详情"]').trigger('click');
  expect(wrapper.find('.device-menu').exists()).toBe(false);
  expect(wrapper.findComponent({ name: 'System0MachineDetailModal' }).props('machine').id).toBe('two');
  expect(wrapper.emitted('select')).toBeUndefined();
  expect(client.saveSystem0).not.toHaveBeenCalled();
  expect(client.connectSystem0).not.toHaveBeenCalled();
});

it('keeps a portalled device menu interactive and returns focus after Escape', async () => {
  const { wrapper, client } = picker(false, true);
  await flushPromises();
  const trigger = wrapper.get('.device-picker-trigger');
  await trigger.trigger('click');
  await flushPromises();
  const menu = document.querySelector<HTMLElement>('#agent-device-menu')!;
  expect(menu.parentElement).toBe(document.body);
  menu.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
  await flushPromises();
  expect(document.querySelector('#agent-device-menu')).toBe(menu);
  menu.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  await flushPromises();
  expect(document.querySelector('#agent-device-menu')).toBeNull();
  expect(document.activeElement).toBe(trigger.element);
  await trigger.trigger('click');
  await wrapper.setProps({ active: false });
  expect(document.querySelector('#agent-device-menu')).toBeNull();
  expect(client.saveSystem0).not.toHaveBeenCalled();
});
