// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils';
import { CerebellumClient, type System0StatePayload } from '../src/api';
import { setLocale } from '../src/i18n';
import type { RunControls } from '../src/controls';
import RunForm from '../src/components/RunForm.vue';

// /watcher-schemes uses the registry's nested wire object, not wire_type.
const registeredModel = {
  id: 'default-vla', label: 'Registered Action', uri: 'ws://action.test:9000', transport: 'harrix-msgpack',
};
const schemes = [
  { id: 'link', wire: { watcher_type: 'vlm' }, surface: 'link-lanes' },
  { id: 'human', wire: { watcher_type: 'human' }, surface: 'human-judge' },
  { id: 'rules', wire: { watcher_type: 'rules' }, surface: 'link-lanes' },
];
let wrapper: VueWrapper | undefined;
let posts: Record<string, Record<string, unknown>[]>;

beforeEach(() => {
  localStorage.clear();
  posts = {};
});
afterEach(() => {
  wrapper?.unmount();
  vi.unstubAllGlobals();
  setLocale('zh-CN');
});

async function mountForm(
  draft: Record<string, unknown>, saved: Record<string, unknown> = {}, config: Record<string, unknown> = {},
) {
  localStorage.setItem('xr-cerebellum-web:run-form', JSON.stringify({
    mode: 'single', instruction: '测试判定请求', execution_scheme: 'model',
    vlm_base_url: 'http://judge.test/v1', vlm_model: 'judge',
    home_judge: true, monitor: 'none', ...draft,
  }));
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace('/cerebellum', '');
    if (init?.method === 'POST') {
      (posts[path] ??= []).push(JSON.parse(String(init.body)));
    }
    const payload = path === '/watcher-schemes' ? { schemes }
      : path === '/config' ? { saved_settings: saved, vla_options: [registeredModel], vla_default: registeredModel.id, ...config }
      : path === '/settings' ? { ok: true, settings: saved }
      : path === '/run' ? { started: true, task_id: 'test-run' }
      : path === '/cards' ? [] : {};
    return new Response(JSON.stringify(payload), { status: 200 });
  }));
  const controls: RunControls = {};
  wrapper = shallowMount(RunForm, {
    props: { client: new CerebellumClient(), controls },
    global: { renderStubDefaultSlot: true },
  });
  await flushPromises();
  return controls;
}

async function expectSubmission(controls: RunControls, scheme: string, type: string) {
  expect(controls.canRun?.()).toBe(true);
  await controls.submit?.();
  const expected = { watcher_scheme: scheme, watcher_type: type };
  expect(posts['/run']?.at(-1)).toMatchObject(expected);
  expect(posts['/settings']).toBeUndefined();
}

describe('RunForm watcher registry → submitted JSON', () => {
  it.each(['goal_check', 'p12a_choice'])('submits Link profile %s and the interface language', async (value) => {
    const controls = await mountForm({ watcher_scheme_id: 'link' });
    const profile = wrapper!.get('#link-prompt-profile');
    expect((profile.element as HTMLSelectElement).value).toBe('evidence_review');
    await profile.setValue(value);
    setLocale('en-US');
    await expectSubmission(controls, 'link', 'vlm');
    expect(posts['/run']?.at(-1)).toMatchObject({
      link_prompt_profile: value, output_locale: 'en-US',
    });
    // Run-specific edits must not publish defaults for unrelated Agent runs.
    expect(posts['/settings']).toBeUndefined();
  });
  it.each([
    ['human', 'human'], ['rules', 'rules'], ['link', 'vlm'],
  ])('restores %s with a stale local type and submits the registry type', async (scheme, type) => {
    const controls = await mountForm({ watcher_scheme_id: scheme, watcher_type: 'vlm' });
    await expectSubmission(controls, scheme, type);
  });

  it('restores the platform scheme even when its saved type is stale', async () => {
    const controls = await mountForm({}, { watcher_scheme: 'human', watcher_type: 'vlm' });
    await expectSubmission(controls, 'human', 'human');
  });

  it('keeps the local scheme when platform defaults arrive', async () => {
    const controls = await mountForm(
      { watcher_scheme_id: 'human', watcher_type: 'human' },
      { watcher_scheme: 'link', watcher_type: 'vlm' },
    );
    await expectSubmission(controls, 'human', 'human');
  });

  it('does not pre-fill anything the operator did not choose', async () => {
    // 平台默认带一大片键、本机草稿里没有：灌回表单是水合，不该被记成改动，
    // 也不该在首屏就显示「有未保存改动」。
    const controls = await mountForm({}, { watcher_scheme: 'human', watcher_type: 'vlm', cycles: 30 });
    expect(controls.canRun?.()).toBe(true);
    expect(wrapper!.find('[data-testid="platform-defaults-save"]').classes()).not.toContain('dirty');
  });

  it('switches human → rules → model/Link without leaving the previous type in either request', async () => {
    // 切回「模型」档时 Monitor 按方案跟随翻回 mid_term（main 契约：Link 开
    // 中期，草稿值不挡跟随），监视门禁随之要求监视模型成对——本测焦点是
    // watcher wire，草稿先带齐监视对以免被 monitor 门禁劫持。
    const controls = await mountForm({
      watcher_scheme_id: 'human', watcher_type: 'vlm',
      monitor_vlm_base_url: 'http://mon.test/v1', monitor_vlm_model: 'mon',
    });
    for (const [label, scheme, type] of [
      ['人工', 'human', 'human'], ['规则', 'rules', 'rules'],
    ] as const) {
      await wrapper!.findAll('.watcher-panel .mode-switch button')
        .find((button) => button.text() === label)!.trigger('click');
      await expectSubmission(controls, scheme, type);
    }
    // The Model tab can submit directly using the existing Link wire identifier.
    await wrapper!.findAll('.watcher-panel .mode-switch button')
      .find((button) => button.text() === '模型')!.trigger('click');
    await expectSubmission(controls, 'link', 'vlm');
  });

  it('defaults both memories on without inheriting stale draft defaults', async () => {
    const controls = await mountForm({
      monitor: 'mid_term', long_memory_bridge: false, long_memory_builtin: false,
    });
    expect(wrapper!.get<HTMLInputElement>('#long-memory-bridge-chk').element.checked).toBe(true);
    expect(wrapper!.get<HTMLInputElement>('#long-memory-builtin-chk').element.checked).toBe(true);
    await expectSubmission(controls, 'link', 'vlm');
    expect(posts['/run']?.at(-1)).toMatchObject({
      long_memory_bridge: true, long_memory_builtin: true, monitor: 'mid_term',
    });
  });

  it('honors explicit browser and platform memory choices', async () => {
    const controls = await mountForm({
      monitor: 'mid_term', long_memory_choices: { long_memory_bridge: false },
    }, { long_memory_bridge: true, long_memory_builtin: false });
    await expectSubmission(controls, 'link', 'vlm');
    expect(posts['/run']?.at(-1)).toMatchObject({
      long_memory_bridge: false, long_memory_builtin: false, monitor: 'mid_term',
    });
  });

  it('migrates a legacy Wall Brain draft to P12a with the same independent endpoint', async () => {
    const controls = await mountForm({
      watcher_scheme_id: 'wallbrain_choice', watcher_type: 'vlm',
      link_prompt_profile: 'evidence_review', wallbrain_timeout_s: 180,
    });
    expect(wrapper!.get<HTMLSelectElement>('#link-prompt-profile').element.value).toBe('p12a_choice');
    await expectSubmission(controls, 'link', 'vlm');
    expect(posts['/run']?.at(-1)).toMatchObject({
      link_prompt_profile: 'p12a_choice', vlm_source: 'independent',
      vlm_base_url: 'http://judge.test/v1', vlm_model: 'judge',
      watcher_params: { wallbrain_timeout_s: 180 },
    });
  });
});


it('recovers an obsolete local model before saving and opening card generation', async () => {
  await mountForm(
    { watcher_scheme_id: 'human', vla_backend: '1234' }, {},
    { vla_compatible_ids: [registeredModel.id] },
  );
  expect(wrapper!.get('.action-model-trigger').text()).toContain(registeredModel.label);
  const rtc = wrapper!.get<HTMLInputElement>('#rtc-chk');
  await rtc.setValue(!rtc.element.checked);
  const save = wrapper!.get('[data-testid="platform-defaults-save"]');
  await save.trigger('click');
  await flushPromises();
  expect(posts['/settings']?.at(-1)?.vla_backend).toBe(registeredModel.id);
  await wrapper!.get('.card-gen').trigger('click');
  await flushPromises();
  expect(wrapper!.find('task-card-dialog-stub').exists()).toBe(true);
});

it('saves unrelated defaults without sending an unregistered backend when no model is available', async () => {
  const controls = await mountForm(
    { watcher_scheme_id: 'human', vla_backend: '1234' }, {},
    { vla_options: [], vla_compatible_ids: [] },
  );
  expect(controls.canRun?.()).toBe(false);
  const rtc = wrapper!.get<HTMLInputElement>('#rtc-chk');
  await rtc.setValue(!rtc.element.checked);
  await wrapper!.get('[data-testid="platform-defaults-save"]').trigger('click');
  await flushPromises();
  expect(posts['/settings']?.at(-1)).toBeDefined();
  expect(posts['/settings']?.at(-1)).not.toHaveProperty('vla_backend');
});

it('submits the negotiated Action connection after the operator changes execution devices', async () => {
  const options = [
    { id: 'self-hosted', label: 'Self-hosted', uri: 'ws://example.test:9000', transport: 'harrix-msgpack' },
    { id: 'body-frame', label: 'Body-frame API', uri: 'wss://example.test/action', transport: 'wallx-public-v2' },
  ];
  const controls = await mountForm(
    { watcher_scheme_id: 'human', vla_backend: 'self-hosted' }, {},
    { vla_options: options, vla_default: 'self-hosted', vla_compatible_ids: ['self-hosted'] },
  );
  await wrapper!.setProps({
    system0: {
      selected: 'serial', selected_profile: { id: 'serial' }, execution: 'serial',
      vla_compatible_ids: ['body-frame'], vla_backend: 'body-frame',
      options: [], machines: [], scene_options: [], master: {}, slave: {},
    } as unknown as System0StatePayload,
  });
  await flushPromises();
  expect(wrapper!.get('.action-model-trigger').text()).toContain('Body-frame API');
  expect(controls.canRun?.()).toBe(true);
  await controls.submit?.();
  expect(posts['/run']?.at(-1)?.vla_backend).toBe('body-frame');
});

describe('RunForm saved Monitor API key presence', () => {
  it('hydrates a masked secret and does not submit that mask as a credential', async () => {
    await mountForm({ monitor: 'mid_term', monitor_vlm_base_url: 'http://mon.test/v1', monitor_vlm_model: 'mon' }, {
      monitor: 'mid_term', monitor_vlm_api_key_set: true, monitor_vlm_api_key_tail: '***demo',
    });
    const keyInput = wrapper!.get('[data-testid="monitor-api-key"]');
    expect(String((keyInput.element as HTMLInputElement).value)).toMatch(/^•+$/);
    await wrapper!.get('[data-testid="platform-defaults-save"]').trigger('click');
    await flushPromises();
    const saved = posts['/settings']?.at(-1) ?? {};
    expect(saved.monitor_vlm_api_key).toBeUndefined();
    expect(JSON.stringify(saved)).not.toContain('•');
  });
});

describe('RunForm master follow → submitted JSON', () => {
  async function showTeleop() {
    await wrapper!.setProps({ system0: {
      selected: 'desktop', selected_profile: { id: 'desktop' },
      options: [], scene_options: [], machines: [],
      teleop_features: { master_follow: true, gripper_reverse: true },
      gripper_reverse: false, master: {}, slave: {},
    } as never });
    await flushPromises();
  }

  it('submits the displayed switch without requiring a separate settings save', async () => {
    const controls = await mountForm({ watcher_scheme_id: 'human' });
    await showTeleop();
    await wrapper!.find('[data-testid="teleop-follow-switch"]').trigger('click');
    await controls.submit?.();
    expect(posts['/run']?.at(-1)?.master_follow).toBe(true);
    expect(posts['/settings']).toBeUndefined();
    await wrapper!.find('[data-testid="teleop-follow-switch"]').trigger('click');
    await controls.submit?.();
    expect(posts['/run']?.at(-1)?.master_follow).toBe(false);
  });

  it('uses the saved switch after refresh despite a stale local form value', async () => {
    const controls = await mountForm({ watcher_scheme_id: 'human', master_follow: false },
                                     { master_follow: true });
    await showTeleop();
    expect(wrapper!.find('[data-testid="teleop-follow-switch"]').attributes('aria-checked')).toBe('true');
    await controls.submit?.();
    expect(posts['/run']?.at(-1)?.master_follow).toBe(true);
    expect(posts['/settings']).toBeUndefined();
  });
});

it('keeps automatic upload in the run snapshot without writing shared defaults', async () => {
  const controls = await mountForm({ watcher_scheme_id: 'human', watcher_type: 'human', auto_upload: true });
  await controls.submit?.();
  expect(posts['/run']?.at(-1)?.auto_upload).toBe(true);
  expect(posts['/settings']).toBeUndefined();
});
