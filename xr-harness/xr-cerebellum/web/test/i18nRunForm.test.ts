import { afterEach, expect, it, vi } from 'vitest';
import { shallowMount, flushPromises, type VueWrapper } from '@vue/test-utils';
import RunForm from '../src/components/RunForm.vue';
import TaskCardDialog from '../src/components/TaskCardDialog.vue';
import { CerebellumClient } from '../src/api';
import type { RunControls } from '../src/controls';
import { setLocale } from '../src/i18n';

let wrapper: VueWrapper | undefined;
afterEach(() => { wrapper?.unmount(); vi.unstubAllGlobals(); setLocale('zh-CN'); });

it('keeps Chinese task text and card routing values intact in an English run form', async () => {
  localStorage.clear();
  setLocale('en-US');
  localStorage.setItem('xr-cerebellum-web:run-form', JSON.stringify({
    mode: 'single', instruction: '平台设置', execution_scheme: 'manual',
    watcher_scheme_id: 'human', watcher_type: 'human', monitor: 'none',
  }));
  const posts: Record<string, Record<string, unknown>[]> = {};
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace('/cerebellum', '');
    if (init?.method === 'POST') (posts[path] ??= []).push(JSON.parse(String(init.body)));
    const payload = path === '/watcher-schemes' ? { schemes: [{ id: 'human', wire: { watcher_type: 'human' }, surface: 'human-judge' }] }
      : path === '/config' ? { saved_settings: {}, vla_options: [
          { id: 'default-vla', label: 'Test Action', uri: 'ws://action.test:9000' },
        ] }
      : path === '/settings' ? { ok: true, settings: {} }
      : path === '/system0' ? { ok: true, selected: 'robot-original', gripper_reverse: true }
      : path === '/run' ? { started: true, task_id: 'language-test' }
      : path === '/cards' ? [] : {};
    return new Response(JSON.stringify(payload), { status: 200 });
  }));
  const controls: RunControls = {};
  wrapper = shallowMount(RunForm, {
    props: { client: new CerebellumClient(), controls },
    global: { renderStubDefaultSlot: true },
  });
  await flushPromises();
  expect(controls.canRun?.()).toBe(true);
  await controls.submit?.();
  expect(posts['/run']?.at(-1)).toMatchObject({ task: '平台设置', execution_scheme: 'manual', watcher_type: 'human', watcher_scheme: 'human' });
  const button = wrapper.findAll('button').find(node => node.text().includes('Create card'));
  expect(button).toBeDefined();
  await button!.trigger('click');
  await flushPromises();
  const dialog = wrapper.getComponent(TaskCardDialog);
  expect(dialog.props('instruction')).toMatchObject({ instruction: '平台设置' });
  const groups = dialog.props('groups');
  expect(groups.map(group => group.panel ?? group.title)).toContain('System0执行层');
  expect(groups.find(group => group.panel === 'System0执行层')?.params).toMatchObject({ system0: 'robot-original', gripper_reverse: true });
  expect(groups.map(group => group.title)).toContain('Action 方案');
  setLocale('zh-CN');
  await flushPromises();
  expect(dialog.props('groups')).toEqual(groups);
  expect(dialog.props('instruction')).toMatchObject({ instruction: '平台设置' });
});

it('submits an unconfigured Link and Monitor using the Brain default', async () => {
  localStorage.clear();
  localStorage.setItem('xr-cerebellum-web:run-form', JSON.stringify({
    mode: 'single', instruction: 'Check the scene', execution_scheme: 'model',
    watcher_scheme_id: 'link', watcher_type: 'vlm', monitor: 'mid_term',
  }));
  const posted: Record<string, unknown>[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace('/cerebellum', '');
    if (path === '/run' && init?.method === 'POST') posted.push(JSON.parse(String(init.body)));
    const data = path === '/watcher-schemes' ? { schemes: [
      { id: 'retriever_pipeline', wire: { watcher_type: 'vlm' } },
      { id: 'link', wire: { watcher_type: 'vlm' }, surface: 'link-lanes' },
      { id: 'wallbrain_choice', wire: { watcher_type: 'vlm' }, surface: 'link-lanes' },
    ] }
      : path === '/config' ? { saved_settings: {}, vla_options: [
          { id: 'default-vla', label: 'Test Action', uri: 'ws://action.test:9000' },
        ] }
      : path === '/run' ? { started: true, task_id: 'vision-test' }
      : path === '/settings' ? { ok: true, settings: {} }
      : {};
    return new Response(JSON.stringify(data));
  }));
  const controls: RunControls = {};
  wrapper = shallowMount(RunForm, {
    props: { client: new CerebellumClient(), controls },
    global: { renderStubDefaultSlot: true },
  });
  await flushPromises();
  expect(wrapper.find('[data-testid="model-judge-scheme"]').exists()).toBe(false);
  expect(wrapper.findAll('#link-prompt-profile option').map(option => option.attributes('value')))
    .toEqual(['evidence_review', 'goal_check', 'p12a_choice']);
  const judgeSelect = wrapper.get<HTMLSelectElement>('[data-testid="judge-model-source"]');
  const monitorSelect = wrapper.get<HTMLSelectElement>('[data-testid="monitor-model-source"]');
  expect(judgeSelect.element.value).toBe('brain');
  expect(monitorSelect.element.value).toBe('brain');
  expect(wrapper.find('[data-testid="judge-model-url"]').exists()).toBe(false);
  expect(wrapper.find('[data-testid="monitor-api-key"]').exists()).toBe(false);
  expect(controls.canRun?.()).toBe(true);
  await controls.submit?.();
  expect(posted.at(-1)).toMatchObject({
    watcher_scheme: 'link', vlm_source: 'brain', vlm_base_url: '', vlm_model: '',
    monitor: 'mid_term', monitor_vlm_source: 'brain', monitor_vlm_base_url: '', monitor_vlm_model: '',
  });
  await judgeSelect.setValue('independent');
  await wrapper.get('[data-testid="judge-model-url"]').setValue('https://example.test/v1');
  expect(controls.canRun?.()).toBe(false);
  expect(monitorSelect.element.value).toBe('brain');
  await judgeSelect.setValue('brain');
  expect(controls.canRun?.()).toBe(true);
  await judgeSelect.setValue('independent');
  expect(wrapper.get<HTMLInputElement>('[data-testid="judge-model-url"]').element.value).toBe('https://example.test/v1');
  await monitorSelect.setValue('independent');
  expect(wrapper.find('[data-testid="monitor-api-key"]').exists()).toBe(true);
  await wrapper.get('#link-prompt-profile').setValue('p12a_choice');
  await judgeSelect.setValue('brain');
  expect(judgeSelect.element.value).toBe('brain');
  expect(wrapper.get<HTMLSelectElement>('#link-prompt-profile').element.value).toBe('p12a_choice');
  expect(wrapper.text()).toContain('若不支持，使用同一个模型做 JSON 判定。');
  expect(monitorSelect.element.value).toBe('independent');
  await monitorSelect.setValue('brain');
  await controls.submit?.();
  expect(posted.at(-1)).toMatchObject({
    watcher_scheme: 'link', link_prompt_profile: 'p12a_choice', vlm_source: 'brain',
    monitor_vlm_source: 'brain',
  });
});

it('reports a simulator quality conflict as readable task feedback', async () => {
  localStorage.clear();
  localStorage.setItem('xr-cerebellum-web:run-form', JSON.stringify({
    mode: 'single', instruction: 'Check the simulator', execution_scheme: 'manual',
    watcher_scheme_id: 'human', watcher_type: 'human', monitor: 'none', recording: true,
  }));
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const path = input.replace('/cerebellum', '');
    if (path === '/run') {
      return Response.json({
        error: '_MultiThreadedRendezvous: INVALID_ARGUMENT: preview minimum high exceeds render ceiling standard',
      }, {status: 500});
    }
    const payload = path === '/watcher-schemes' ? {schemes: [{id: 'human', wire: {watcher_type: 'human'}, surface: 'human-judge'}]}
      : path === '/config' ? {saved_settings: {}, vla_options: []}
      : path === '/settings' ? {ok: true, settings: {}}
      : path === '/system0' ? {ok: true, selected: 'sim'}
      : {};
    return Response.json(payload);
  }));
  const controls: RunControls = {};
  wrapper = shallowMount(RunForm, {props: {client: new CerebellumClient(), controls}});
  await flushPromises();
  await controls.submit?.();
  expect(controls.note?.()).toEqual({
    ok: false, text: '仿真画质超出上限。请求为「高」，当前上限为「标准」。',
  });
});
