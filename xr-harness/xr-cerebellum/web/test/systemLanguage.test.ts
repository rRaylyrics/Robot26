import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { currentLocale, setLocale } from '../src/i18n';
import { createSystemLanguage } from '../src/systemLanguage';
import SystemLanguageSelect from '../src/components/SystemLanguageSelect.vue';

afterEach(() => setLocale('zh-CN'));

describe('shared system language', () => {
  it('restores the server preference over a stale browser cache without writing defaults', async () => {
    const language = createSystemLanguage();
    setLocale('en-US');
    const client = { settings: vi.fn().mockResolvedValue({ ok: true, settings: { output_locale: 'zh-CN' } }), saveSettings: vi.fn() };
    await language.refresh(client);
    expect(currentLocale.value).toBe('zh-CN');
    expect(client.saveSettings).not.toHaveBeenCalled();
    client.settings.mockResolvedValueOnce({ ok: true, settings: { output_locale: 'en-US' } });
    await language.refresh(client);
    expect(currentLocale.value).toBe('en-US');
    client.settings.mockRejectedValueOnce(new Error('offline'));
    await language.refresh(client);
    expect(currentLocale.value).toBe('en-US');
  });

  it('does not let a stale startup read overwrite a newer selection', async () => {
    const language = createSystemLanguage();
    let finishRead!: (value: unknown) => void;
    const client = { settings: vi.fn(() => new Promise(resolve => { finishRead = resolve; })),
      saveSettings: vi.fn(async settings => ({ ok: true, settings })) } as never;
    const read = language.refresh(client);
    expect(await language.select(client, 'en-US')).toBe(true);
    finishRead({ ok: true, settings: { output_locale: 'zh-CN' } });
    await read;
    expect(currentLocale.value).toBe('en-US');
  });

  it('waits for a confirmed save and reconciles configuration events received during it', async () => {
    const language = createSystemLanguage();
    let finishSave!: (value: unknown) => void;
    const client = { settings: vi.fn().mockResolvedValue({ ok: true, settings: { output_locale: 'en-US' } }),
      saveSettings: vi.fn(() => new Promise(resolve => { finishSave = resolve; })) } as never;
    const write = language.select(client, 'en-US');
    expect(language.saving.value).toBe(true);
    expect(currentLocale.value).toBe('zh-CN');
    expect(await language.select(client, 'zh-CN')).toBe(false);
    await language.refresh(client);
    finishSave({ ok: true, settings: { output_locale: 'en-US' } });
    await write;
    await flushPromises();
    expect(language.saving.value).toBe(false);
    expect(currentLocale.value).toBe('en-US');
    expect((client as { settings: unknown }).settings).toHaveBeenCalledTimes(1);
  });

  it('rejects invalid or unconfirmed values without splitting the interface and server language', async () => {
    const language = createSystemLanguage();
    const client = { settings: vi.fn(), saveSettings: vi.fn().mockResolvedValue({ ok: true, settings: { output_locale: 'zh-CN' } }) };
    expect(await language.select(client, 'fr')).toBe(false);
    expect(client.saveSettings).not.toHaveBeenCalled();
    expect(await language.select(client, 'en-US')).toBe(false);
    expect(language.saveError.value).toBe(true);
    expect(currentLocale.value).toBe('zh-CN');
  });

  it('restores the select on failure and lets the user retry the same choice', async () => {
    const saveSettings = vi.fn().mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ ok: true, settings: { output_locale: 'en-US' } });
    const control = mount(SystemLanguageSelect, { props: { id: 'test-language', client: { saveSettings } as never } });
    await control.get('select').setValue('en-US');
    await flushPromises();
    expect(control.get('[role=alert]').text()).toContain('保存失败');
    expect((control.get('select').element as HTMLSelectElement).value).toBe('zh-CN');
    await control.get('select').setValue('en-US');
    await flushPromises();
    expect(control.find('[role=alert]').exists()).toBe(false);
    expect(currentLocale.value).toBe('en-US');
    control.unmount();
  });
});
