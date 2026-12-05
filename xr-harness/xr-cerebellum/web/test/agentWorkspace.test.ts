import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils';
import { nextTick } from 'vue';
import AgentWorkspace from '../src/components/AgentWorkspace.vue';
import { trackAgentSession } from '../src/agentRun';
import { currentLocale, setLocale } from '../src/i18n';
vi.mock('../src/agentRun', () => ({ trackAgentSession: vi.fn(), stopAgentPolling: vi.fn(), XR_AGENT_SESSION_EVENT: 'xr-agent-session' }));
let wrapper: VueWrapper | undefined;
const client = { saveSettings: vi.fn(async settings => ({ ok: true, settings })) } as never;
afterEach(() => { wrapper?.unmount(); setLocale('zh-CN'); vi.restoreAllMocks(); });
describe('managed Agent workspace', () => {
  it('uses the same-origin managed route without address configuration', () => {
    wrapper = mount(AgentWorkspace, { props: { client } });
    expect(wrapper.get('iframe').attributes('src')).toBe('/xxrh/?xrEmbed=platform');
    expect(wrapper.find('input[type=url]').exists()).toBe(false);
  });
  it('only tracks selection from the managed Harness, and releases its listener', () => {
    wrapper = mount(AgentWorkspace, { props: { client } });
    const select = (url: string, sessionId: string) => window.dispatchEvent(new StorageEvent('storage', {
      key: 'dsh.sessions.current', newValue: JSON.stringify({ sessionId }), url,
    }));
    select(`${location.origin}/unrelated`, 'wrong');
    expect(trackAgentSession).not.toHaveBeenCalled();
    select(`${location.origin}/xxrh/`, 'selected');
    expect(trackAgentSession).toHaveBeenCalledWith('selected', `${location.origin}/xxrh/`);
    wrapper.unmount(); wrapper = undefined;
    select(`${location.origin}/xxrh/`, 'later');
    expect(trackAgentSession).toHaveBeenCalledTimes(1);
  });
  it('synchronizes language on load, readiness and change without replacing the conversation frame', async () => {
    setLocale('zh-CN');
    wrapper = mount(AgentWorkspace, { props: { client } });
    const frame = wrapper.get('iframe').element as HTMLIFrameElement;
    const post = vi.fn();
    Object.defineProperty(frame, 'contentWindow', { value: { postMessage: post } });
    await wrapper.get('iframe').trigger('load');
    expect(post).toHaveBeenLastCalledWith({ type: 'xr-platform-locale', locale: 'zh-CN' }, location.origin);
    post.mockClear();
    const ready = (origin: string, source: Window | null) => window.dispatchEvent(new MessageEvent('message', {
      origin, source, data: { type: 'xr-platform-ready' },
    }));
    ready('https://foreign.example', frame.contentWindow);
    ready(location.origin, window);
    expect(post).not.toHaveBeenCalled();
    ready(location.origin, frame.contentWindow);
    expect(post).toHaveBeenCalledTimes(1);
    setLocale('en-US');
    await nextTick();
    expect(post).toHaveBeenLastCalledWith({ type: 'xr-platform-locale', locale: 'en-US' }, location.origin);
    await wrapper.setProps({ settingsOpen: true, settingsSection: 'models' });
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: true, section: 'models' }, location.origin);
    await wrapper.setProps({ settingsSection: 'agent-presets' });
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: true, section: 'agent-presets' }, location.origin);
    expect(wrapper.get('iframe').element).toBe(frame);
    expect(frame.getAttribute('src')).toBe('/xxrh/?xrEmbed=platform');
    expect(frame.title).toBe('Agent chat');
    setLocale('zh-CN');
    await nextTick();
    expect(post).toHaveBeenLastCalledWith({ type: 'xr-platform-locale', locale: 'zh-CN' }, location.origin);
    expect(wrapper.get('iframe').element).toBe(frame);
    const child = frame.contentWindow;
    wrapper.unmount(); wrapper = undefined;
    post.mockClear();
    ready(location.origin, child);
    setLocale('en-US');
    await nextTick();
    expect(post).not.toHaveBeenCalled();
  });
  it('saves embedded language requests globally, ignores foreign requests, and acknowledges failed saves', async () => {
    const saveSettings = vi.fn(async settings => ({ ok: true, settings }));
    wrapper = mount(AgentWorkspace, { props: { client: { saveSettings } as never } });
    const frame = wrapper.get('iframe').element as HTMLIFrameElement;
    const post = vi.fn();
    Object.defineProperty(frame, 'contentWindow', { value: { postMessage: post } });
    const request = (locale: string, origin = location.origin, source = frame.contentWindow) =>
      window.dispatchEvent(new MessageEvent('message', { origin, source, data: { type: 'xr-platform-locale-request', locale } }));
    request('en-US', 'https://foreign.example');
    request('en-US', location.origin, window);
    request('de');
    expect(saveSettings).not.toHaveBeenCalled();
    request('en-US');
    await flushPromises();
    expect(saveSettings).toHaveBeenCalledExactlyOnceWith({ output_locale: 'en-US' });
    expect(currentLocale.value).toBe('en-US');
    expect(post).toHaveBeenLastCalledWith({ type: 'xr-platform-locale', locale: 'en-US' }, location.origin);
    saveSettings.mockRejectedValueOnce(new Error('offline'));
    request('zh-CN');
    await flushPromises();
    expect(currentLocale.value).toBe('en-US');
    expect(post).toHaveBeenLastCalledWith({ type: 'xr-platform-locale', locale: 'en-US' }, location.origin);
  });
  it('coordinates the settings center without remounting the conversation or trusting foreign messages', async () => {
    wrapper = mount(AgentWorkspace, { props: { client, settingsOpen: false } });
    const frame = wrapper.get('iframe').element as HTMLIFrameElement;
    const post = vi.fn();
    Object.defineProperty(frame, 'contentWindow', { value: { postMessage: post } });
    const send = (type: string, origin = location.origin, source = frame.contentWindow) =>
      window.dispatchEvent(new MessageEvent('message', { origin, source, data: { type } }));
    send('xr-platform-settings-ready');
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: false }, location.origin);
    await wrapper.setProps({ settingsOpen: true });
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: true }, location.origin);
    send('xr-platform-settings-open', 'https://foreign.example');
    send('xr-platform-settings-close', location.origin, window);
    expect(wrapper.emitted('settings-open')).toBeUndefined();
    expect(wrapper.emitted('settings-close')).toBeUndefined();
    send('xr-platform-settings-open');
    send('xr-platform-settings-close');
    expect(wrapper.emitted('settings-open')).toHaveLength(1);
    expect(wrapper.emitted('settings-close')).toHaveLength(1);
    await wrapper.setProps({ settingsOpen: false });
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: false }, location.origin);
    await wrapper.setProps({ settingsOpen: true, settingsSection: 'models' });
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: true, section: 'models' }, location.origin);
    await wrapper.setProps({ settingsSection: 'agent-presets' });
    expect(post).toHaveBeenCalledWith({ type: 'xr-platform-settings', open: true, section: 'agent-presets' }, location.origin);
    expect(wrapper.get('iframe').element).toBe(frame);
    expect(frame.getAttribute('src')).toBe('/xxrh/?xrEmbed=platform');
  });

  it('leaves speech capture to the native Brain composer', async () => {
    wrapper = mount(AgentWorkspace, { props: { client } });
    expect(wrapper.get('iframe').attributes('allow')).toContain('microphone');
    expect(wrapper.find('.voice-capture').exists()).toBe(false);
  });
});

it('keeps the sidebar onboarding seat across conversation phases and releases a removed seat', async () => {
  wrapper = mount(AgentWorkspace, { props: { client } });
  const frame = wrapper.get('iframe').element as HTMLIFrameElement;
  const doc = document.implementation.createHTMLDocument();
  doc.body.innerHTML = '<aside><span data-xr-getting-started-seat></span></aside><section data-content-phase="hero"><span data-model-id="vision-a"></span></section>';
  Object.defineProperty(frame, 'contentDocument', { value: doc });
  await wrapper.get('iframe').trigger('load');
  expect(wrapper.emitted('getting-started-seat')?.at(-1)?.[0]).toBe(doc.querySelector('[data-xr-getting-started-seat]'));
  expect(wrapper.emitted('model-selected')?.at(-1)?.[0]).toBe('vision-a');
  doc.querySelector('[data-model-id]')!.setAttribute('data-model-id', 'vision-b');
  await flushPromises();
  expect(wrapper.emitted('model-selected')?.at(-1)?.[0]).toBe('vision-b');
  doc.querySelector('section')!.setAttribute('data-content-phase', 'inactive');
  await flushPromises();
  expect(wrapper.emitted('model-selected')?.at(-1)?.[0]).toBe('');
  expect(wrapper.emitted('getting-started-seat')?.at(-1)?.[0]).toBe(doc.querySelector('[data-xr-getting-started-seat]'));
  doc.querySelector('aside')!.remove();
  await flushPromises();
  expect(wrapper.emitted('getting-started-seat')?.at(-1)?.[0]).toBeUndefined();
});
