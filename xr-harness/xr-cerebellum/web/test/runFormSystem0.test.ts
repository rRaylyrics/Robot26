import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils';
import RunForm from '../src/components/RunForm.vue';
import System0Panel from '../src/components/System0Panel.vue';
import ActionModelPicker from '../src/components/ActionModelPicker.vue';
import { CerebellumClient, type System0StatePayload } from '../src/api';
import type { RunControls } from '../src/controls';

let wrapper: VueWrapper | undefined;
let host: HTMLElement | undefined;
afterEach(() => {
  wrapper?.unmount();
  host?.remove();
  vi.unstubAllGlobals();
});

it.each([true, false])('uses refreshed device compatibility after saving an Action connection (compatible: %s)', async (compatible) => {
  localStorage.clear();
  const initial: System0StatePayload = {
    ok: true, selected: 'robot-a', execution: 'robot-a', options: [],
    selected_scene: null, scene_options: [], gripper_reverse: false, updated_at: null,
    vla_compatible_ids: [], vla_compatibility: [],
    selected_profile: {
      id: 'robot-a', label: 'Robot A', kind: 'test', status: 'deployed', summary: '', actuators: [],
      teleop_available: false, recording_available: false, vendor_recording_available: false,
      joint_zero_available: false, hand_eye_available: false, takeover_replay_available: false,
      reset_before_run: false, scene_switch_mode: 'none', scenes: [], max_action_interpolation: 1,
      action_chunk_alignment: false, check_count: 0,
    },
  };
  const model = { id: 'wall-x-test', label: 'WALL X test', uri: 'ws://127.0.0.1:15999', model_family: 'WALL' };
  let saved = false;
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace('/cerebellum', '');
    if (path === '/vla/backends') {
      const request = JSON.parse(String(init?.body));
      expect(request.create_only).toBe(true);
      expect(request.id).toBeUndefined();
      saved = true;
      return Response.json({ ok: true, backend: model, vla_options: [model] });
    }
    if (path === '/vla/test') {
      return Response.json({ ok: true, uri: model.uri, transport: 'harrix-msgpack' });
    }
    const payload = path === '/config' ? { vla_options: [], saved_settings: {} }
      : path === '/settings' ? { ok: true, settings: {} }
      : path === '/cards' ? [] : {};
    return Response.json(payload);
  });
  vi.stubGlobal('fetch', fetchMock);
  const controls: RunControls = {};
  const refreshSystem0 = vi.fn(async () => {
    if (!saved) return;
    await wrapper?.setProps({ system0: { ...initial,
      vla_compatible_ids: compatible ? [model.id] : [],
      vla_compatibility: [{ backend_id: model.id, label: model.label, compatible,
        status: compatible ? 'direct' : 'unsupported', summary: compatible ? '兼容' : '当前设备缺少模型能力',
        verification: 'declaration_only', reasons: [], conversions: [], model: {}, machine: { drive_modes: [] },
      }],
    } });
  });
  const form = shallowMount(RunForm, {
    props: { client: new CerebellumClient(), controls, system0: initial, refreshSystem0 },
    global: { renderStubDefaultSlot: true },
  });
  wrapper = form;
  await flushPromises();
  await form.get('.primary-instruction').setValue('Inspect the table.');
  expect(controls.canRun?.()).toBe(false);

  await form.get('.action-model-trigger').trigger('click');
  const picker = form.getComponent(ActionModelPicker);
  picker.vm.$emit('create', 'wall-x');
  await flushPromises();
  await form.get('input[placeholder="ws://10.0.0.9:9000"]').setValue(model.uri);
  const adapt = form.findAll('.vla-editor-actions .probe-btn').find(button => button.text() === '自动连接适配')!;
  await adapt.trigger('click');
  await flushPromises();
  expect(saved).toBe(false);
  expect(form.get('.vla-editor-actions .save-settings').text()).toBe('保存为新配置');
  expect(form.find('.vla-choice-overlay').exists()).toBe(false);
  expect(form.find('.vla-editor-actions .vla-save-as').exists()).toBe(false);
  refreshSystem0.mockClear();
  await form.get('.vla-editor-actions .save-settings').trigger('click');
  await flushPromises();

  expect(refreshSystem0).toHaveBeenCalledOnce();
  const reopened = form.getComponent(ActionModelPicker);
  expect(reopened.props('options')).toEqual([model]);
  expect(reopened.props('initialSelection')).toBe(model.id);
  expect(reopened.props('matches')[0]?.compatible).toBe(compatible);
  expect(controls.canRun?.()).toBe(false);
  if (!compatible) return;
  reopened.vm.$emit('select', model.id);
  await flushPromises();
  expect(controls.canRun?.()).toBe(true);
  expect(form.vm.actionSetupStatus()).toEqual({ manual: false, vlaId: model.id, compatible: true });
});

it('returns to the overwritten WALL X connection with its saved name and address', async () => {
  localStorage.clear();
  const current = { id: 'wall-x-maas', label: 'WALL X MaaS', uri: 'wss://maas.example.test/wallx' };
  const local = { id: 'wall-x-local', label: 'WALL X 自有服务', uri: 'ws://local.example.test:9000' };
  const updated = { ...local, label: 'new wall', uri: 'ws://new.example.test:9000' };
  const options = [current, local];
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace('/cerebellum', '');
    if (path === '/vla/backends') {
      const request = JSON.parse(String(init?.body));
      expect(request).toMatchObject(updated);
      options[1] = updated;
      return Response.json({ ok: true, backend: updated, vla_options: options });
    }
    return Response.json(path === '/config' ? { vla_options: options, vla_default: current.id, saved_settings: {} }
      : path === '/settings' ? { ok: true, settings: {} }
      : path === '/cards' ? [] : {});
  });
  vi.stubGlobal('fetch', fetchMock);
  const form = shallowMount(RunForm, {
    props: { client: new CerebellumClient(), controls: {} },
    global: { renderStubDefaultSlot: true },
  });
  wrapper = form;
  await flushPromises();
  expect(form.vm.actionSetupStatus().vlaId).toBe(current.id);
  await form.get('.action-model-trigger').trigger('click');
  const picker = form.getComponent(ActionModelPicker);
  picker.vm.$emit('navigate', 'wall-x');
  picker.vm.$emit('edit', local.id);
  await flushPromises();
  const fields = form.findAll('.vla-connection-fields input');
  await fields[0]!.setValue(updated.label);
  await fields[1]!.setValue(updated.uri);
  await form.get('.vla-editor-actions .save-settings').trigger('click');
  await form.get('.vla-choice-actions .save-settings').trigger('click');
  await flushPromises();

  const reopened = form.getComponent(ActionModelPicker);
  expect(reopened.props('options')).toEqual([current, updated]);
  expect(reopened.props('initialSource')).toBe('wall-x');
  expect(reopened.props()).toMatchObject({ selected: current.id, initialSelection: updated.id });
  expect(form.vm.actionSetupStatus().vlaId).toBe(current.id);
  reopened.vm.$emit('select', updated.id);
  await flushPromises();
  expect(form.vm.actionSetupStatus().vlaId).toBe(updated.id);
});

it('shares one device editor between Debug and Settings and immediately publishes confirmed selection changes', async () => {
  localStorage.clear();
  const initial = { ok: true, selected: 'anchor', execution: 'robot-a',
    selected_profile: { id: 'anchor', label: 'Robot A' },
    teleop_features: { master_follow: false, gripper_reverse: false } } as System0StatePayload;
  let delayConfig = false;
  let finishConfig!: (response: Response) => void;
  const fetchMock = vi.fn(async (input: string, _init?: RequestInit) => {
    const path = input.replace('/cerebellum', '');
    if (path === '/config' && delayConfig) return new Promise<Response>(resolve => { finishConfig = resolve; });
    const payload = path === '/system0' ? initial
      : path === '/config' ? { saved_settings: {}, vla_options: [] }
      : path === '/settings' ? { ok: true, settings: {} }
      : path === '/cards' ? [] : {};
    return new Response(JSON.stringify(payload), { status: 200 });
  });
  vi.stubGlobal('fetch', fetchMock);
  host = document.createElement('div');
  host.innerHTML = '<div id="system0-settings-test"></div><div id="system0-form-test"></div>';
  document.body.append(host);
  wrapper = shallowMount(RunForm, {
    attachTo: host.querySelector('#system0-form-test')!,
    props: { client: new CerebellumClient(), controls: {}, system0: initial,
      deviceSettingsTarget: '#system0-settings-test', deviceSettingsActive: false },
    global: { renderStubDefaultSlot: true, stubs: { teleport: false } },
  });
  await flushPromises();
  fetchMock.mockClear();
  const editor = wrapper.getComponent(System0Panel);
  const element = editor.element;
  expect(host.querySelector('.setup-settings')?.contains(element)).toBe(true);
  await wrapper.setProps({ deviceSettingsActive: true });
  expect(host.querySelector('#system0-settings-test')?.contains(element)).toBe(true);
  expect(wrapper.getComponent(System0Panel).vm).toBe(editor.vm);
  await wrapper.setProps({ deviceSettingsActive: false });
  expect(host.querySelector('.setup-settings')?.contains(element)).toBe(true);
  expect(host.querySelectorAll('system0-panel-stub')).toHaveLength(1);
  expect(fetchMock.mock.calls.every(([, options]) => !(options as RequestInit | undefined)?.method || (options as RequestInit).method === 'GET')).toBe(true);

  // A slow compatibility/config refresh must not leave the header on robot A
  // after System0 has already confirmed robot B.
  delayConfig = true;
  const next = { ...initial, execution: 'robot-b' };
  editor.vm.$emit('changed', next);
  expect(wrapper.emitted('system0-changed')?.at(-1)).toEqual([next]);
  delayConfig = false;
  finishConfig(new Response(JSON.stringify({ saved_settings: {}, vla_options: [] }), { status: 200 }));
  await flushPromises();
  await wrapper.setProps({ system0: next });
  expect(editor.props('system0')).toEqual(next);
  await flushPromises();
});
