import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, flushPromises } from '@vue/test-utils';
import { defineComponent, nextTick, ref } from 'vue';
import HeaderBar from '../src/components/HeaderBar.vue';
import SettingsView from '../src/components/SettingsView.vue';
import WorkflowNav from '../src/components/WorkflowNav.vue';
import { currentLocale, initializeLocale, LOCALE_STORAGE_KEY, SUPPORTED_LOCALES, setLocale, t } from '../src/i18n';
import english from '../src/i18n/en.json';
import { actorLabel, badLinesNotice, formatEventTime, sourceLabel } from '../src/systemStream';
import { cycleHeadline, cycleStatus } from '../src/actionLog';
import { kindModeLabel, statusLabel } from '../src/extensionsManage';
import { bottleneckBadge, linkCards } from '../src/sysmon';
import { system0DiagnosticText } from '../src/system0Text';

beforeEach(() => { localStorage.clear(); setLocale('zh-CN'); });
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setLocale('zh-CN');
});

describe('browser interface language', () => {
  it('translates workflow navigation labels and accessible names live', async () => {
    const nav = mount(WorkflowNav, { props: { mode: 'agent', activeTab: 'agent' } });
    setLocale('en-US');
    await nextTick();
    expect(nav.text()).toContain('Settings');
    expect(nav.findAll('button').map(button => button.attributes('aria-label')))
      .toEqual(['Agent workspace', 'Debug', 'System monitor', 'Task history', 'Settings']);
    setLocale('zh-CN');
    await nextTick();
    expect(nav.text()).toContain('设置');
    nav.unmount();
  });
  it('persists a supported selection and ignores invalid values', () => {
    setLocale('en-US');
    expect(currentLocale.value).toBe('en-US');
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe('en-US');
    expect(document.documentElement.lang).toBe('en-US');
    expect(document.title).toBe('XR Harness');
    expect(t('平台设置')).toBe('Platform settings');
    setLocale('unknown');
    expect(currentLocale.value).toBe('en-US');
    setLocale('zh-CN');
    expect(t('平台设置')).toBe('平台设置');
    expect(document.documentElement.lang).toBe('zh-CN');
  });

  it('loads the saved preference on a fresh page, with Chinese fallback', async () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, 'en-US');
    vi.resetModules();
    const fresh = await import('../src/i18n');
    expect(fresh.currentLocale.value).toBe('en-US');
    localStorage.setItem(LOCALE_STORAGE_KEY, 'ja-JP');
    vi.resetModules();
    expect((await import('../src/i18n')).currentLocale.value).toBe('zh-CN');
  });

  it('only supports Chinese and English and resets the former reading direction', () => {
    expect(SUPPORTED_LOCALES.map(({ value }) => value)).toEqual(['zh-CN', 'en-US']);
    document.documentElement.dir = 'rtl';
    setLocale('en-US');
    setLocale('ar');
    expect(document.documentElement.lang).toBe('en-US');
    expect(document.documentElement.dir).toBe('ltr');
  });

  it('still switches if browser storage is unavailable', () => {
    vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('blocked'); });
    expect(() => setLocale('en-US')).not.toThrow();
    expect(t('平台设置')).toBe('Platform settings');
  });

  it('formats parameters without translating their task or device content', () => {
    setLocale('en-US');
    expect(t('当前模型：{0}', { 0: '平台设置' })).toBe('Current model: 平台设置');
    expect(t('unregistered text')).toBe('unregistered text');
    expect(t('{0} 分钟', { 0: 15 })).toBe('15 min');
    expect(t('当前模型：{0}')).toBe('Current model: {0}');
  });

  it('synchronizes other tabs and falls back on removal, with cleanup', () => {
    const dispose = initializeLocale();
    window.dispatchEvent(new StorageEvent('storage', { key: 'unrelated', newValue: 'en-US' }));
    expect(currentLocale.value).toBe('zh-CN');
    window.dispatchEvent(new StorageEvent('storage', { key: LOCALE_STORAGE_KEY, newValue: 'en-US' }));
    expect(t('平台设置')).toBe('Platform settings');
    window.dispatchEvent(new StorageEvent('storage', { key: LOCALE_STORAGE_KEY, newValue: null }));
    expect(currentLocale.value).toBe('zh-CN');
    dispose();
    window.dispatchEvent(new StorageEvent('storage', { key: LOCALE_STORAGE_KEY, newValue: 'en-US' }));
    expect(currentLocale.value).toBe('zh-CN');
  });

  it('explains managed restarts when confirming exit in both languages', async () => {
    const shutdown = vi.fn().mockResolvedValue({ ok: true });
    const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
    vi.stubGlobal('confirm', confirm);
    const wrapper = mount(SettingsView, { props: { client: {
      platformSettingsLayout: vi.fn().mockResolvedValue({ groups: [] }),
      settings: vi.fn().mockResolvedValue({ settings: {} }),
      shutdown,
    } as never } });
    await flushPromises();
    const exitButton = wrapper.get('.shutdown-btn');

    expect(exitButton.text()).toBe('退出小脑进程');
    await exitButton.trigger('click');
    expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining('XR Harness 托管的实例会自动重启'));
    expect(shutdown).not.toHaveBeenCalled();

    setLocale('en-US');
    await nextTick();
    expect(exitButton.text()).toBe('Exit Cerebellum process');
    expect(wrapper.get('.maintenance-settings').text()).toContain('./xr-harness stop');
    await exitButton.trigger('click');
    await flushPromises();
    expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining('Instances managed by XR Harness restart automatically.'));
    expect(shutdown).toHaveBeenCalledExactlyOnceWith('web console shutdown');
    expect(wrapper.get('.maintenance-settings [role="status"]').text()).toBe('Cerebellum is exiting. This page will disconnect.');
    wrapper.unmount();
  });

  it('updates navigation and server-owned setting labels without remounting or saving defaults', async () => {
    const saveSettings = vi.fn(async (settings) => ({ ok: true, settings }));
    const client = {
      platformSettingsLayout: vi.fn().mockResolvedValue({ ok: true, groups: [{
        id: 'look', label: '回看缓存（look / MCP 帧缓存）', fields: [{
          key: 'frame_ring_window_s', label: '回看窗口（秒）', control: 'number', default: 900,
        }],
      }] }),
      settings: vi.fn().mockResolvedValue({ settings: {} }), saveSettings,
    };
    let mountCount = 0;
    const Host = defineComponent({
      components: { HeaderBar, SettingsView },
      setup() { mountCount++; return { client, instruction: ref('平台设置'), tabs: [{ id: 'settings', label: '平台设置', group: 'manage' }] }; },
      template: `<textarea v-model="instruction" data-task /><HeaderBar :tabs="tabs" active-tab="settings" /><SettingsView :client="client" />`,
    });
    const wrapper = mount(Host);
    await flushPromises();
    const draft = wrapper.get('input[type="number"]');
    await draft.setValue('1230');
    const textarea = wrapper.get('[data-task]').element;
    expect(wrapper.get('.tab').text()).toBe('平台设置');
    await wrapper.get('#platform-language').setValue('en-US');
    await nextTick();
    expect(wrapper.get('.tab').text()).toBe('Platform settings');
    expect(wrapper.get('.language-label').text()).toBe('Language');
    expect((wrapper.get('#platform-language').element as HTMLSelectElement).value).toBe('en-US');
    expect(wrapper.text()).toContain('Look-back window (seconds)');
    expect(wrapper.text()).toContain('Look-back cache (look / MCP frames)');
    expect(wrapper.get('[data-task]').element).toBe(textarea);
    expect((textarea as HTMLTextAreaElement).value).toBe('平台设置');
    expect((draft.element as HTMLInputElement).value).toBe('1230');
    expect(saveSettings).toHaveBeenCalledExactlyOnceWith({ output_locale: 'en-US' });
    expect(mountCount).toBe(1);
    expect(wrapper.findAll('#platform-language option').map(option => option.attributes('value')))
      .toEqual(['zh-CN', 'en-US']);
    await wrapper.get('#platform-language').setValue('zh-CN');
    expect(wrapper.get('.tab').text()).toBe('平台设置');
    expect(saveSettings).toHaveBeenLastCalledWith({ output_locale: 'zh-CN' });
    wrapper.unmount();
  });
});

const sources = import.meta.glob<string>('../src/**/*.vue', { query: '?raw', import: 'default', eager: true });
describe('translation catalog', () => {
  it('has an English message for every explicit translation call', () => {
    const missing: string[] = [];
    for (const [file, source] of Object.entries(sources)) {
      for (const match of source.matchAll(/\btr\('((?:[^'\\]|\\.)*)'/gu)) {
        const key = match[1]!.replace(/\\'/g, "'").replace(/\\r/g, '\r').replace(/\\n/g, '\n').replace(/\\\\/g, '\\').trim().replace(/\s+/g, ' ');
        if (!(key in english)) missing.push(`${file}: ${key}`);
      }
    }
    expect(missing).toEqual([]);
  });

  it('keeps the Watcher toggle labels distinct from their descriptions', () => {
    setLocale('en-US');
    expect(t('判定控制权')).toBe('Judgment control');
    expect(t('人工辅助')).toBe('Human assistance');
    expect(t('失败转接管')).toBe('Take over on failure');
    expect(t('规则兜底')).toBe('Rule fallback');
  });

  it('localizes display labels derived from live events and inventory', () => {
    setLocale('en-US');
    expect(sourceLabel('input')).toBe('Human input');
    expect(sourceLabel('future_event_source')).toBe('future_event_source');
    expect(actorLabel('operator')).toBe('Operator');
    expect(formatEventTime(null)).toBe('No timestamp');
    expect(badLinesNotice(3)).toBe('Unparsed lines: 3');
    const cycle = { number: 1, at: 0, entries: [], complete: { cycle_ms: 400 } };
    expect(cycleStatus(cycle)).toBe('Executed');
    expect(cycleHeadline(cycle)).toEqual({ label: 'Scheduling cycle', value: 400 });
    expect(bottleneckBadge(null).text).toBe('Normal');
    expect(linkCards({ camera_hub: { camera_front_hz: 30 } })[0]?.name).toBe('Observation cameras');
    expect(kindModeLabel('base-single')).toBe('One per base');
    expect(statusLabel('selected')).toBe('Selected');
  });

  it('localizes System0 capability diagnostics without altering their identifiers', () => {
    const message = '缺少 rap://state/arm/v1 的 master_left state 能力；position_unit 应为 m';
    expect(system0DiagnosticText(message)).toBe(message);
    setLocale('en-US');
    expect(system0DiagnosticText(message)).toBe('Missing master_left state capability for rap://state/arm/v1. · position_unit must be m.');
    expect(system0DiagnosticText('状态流频率 ≥ 10 Hz（可用 7.5 Hz）')).toBe('State stream ≥ 10 Hz (7.5 Hz available)');
    expect(system0DiagnosticText('从端未声明 move_joints')).toBe('The slave declares no move_joints capability.');
    expect(system0DiagnosticText('实时不可用：base.move、base.rotate')).toBe('Currently unavailable: base.move, base.rotate');
    expect(system0DiagnosticText('vendor.arm.state')).toBe('vendor.arm.state');
  });

  it('ships an English core interface dictionary and preserves interpolation', () => {
    const placeholders = (value: string) => [...value.matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
    for (const source of ['设置', '系统语言', '当前任务', '急停', '归位', '任务记录', '系统监控'] as const) {
      expect(english[source], source).toBeTruthy();
    }
    for (const [source, message] of Object.entries(english)) {
      expect(placeholders(message), source).toEqual(placeholders(source));
    }
  });
});
