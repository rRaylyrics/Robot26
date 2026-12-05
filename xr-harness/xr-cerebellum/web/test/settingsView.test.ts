import { mount, flushPromises } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import SettingsView from '../src/components/SettingsView.vue';

it('saves a mixed settings group with typed values while preserving a stored secret', async () => {
  const saveSettings = vi.fn(async settings => ({ ok: true, settings }));
  const wrapper = mount(SettingsView, { props: { client: {
    platformSettingsLayout: async () => ({ groups: [{ id: 'console', label: 'Console', fields: [
      { key: 'settings_follow_live', label: 'Live', control: 'toggle', default: true },
      { key: 'notify_style', label: 'Style', control: 'choice', options: ['follow', 'light'], default: 'follow' },
      { key: 'llm_api_key', label: 'Key', control: 'password', secret: true },
    ] }] }),
    settings: async () => ({ settings: { llm_api_key_set: true, llm_api_key_tail: '1234' } }), saveSettings,
  } as never }, global: { stubs: { AsrSettingsPanel: true } } });
  await flushPromises();
  await wrapper.get('#ps-notify_style').setValue('light');
  await wrapper.get('.save-btn').trigger('click');
  await flushPromises();
  expect(saveSettings).toHaveBeenCalledExactlyOnceWith({ settings_follow_live: true, notify_style: 'light' });
  expect((wrapper.get('#ps-llm_api_key').element as HTMLInputElement).value).toBe('');
  wrapper.unmount();
});
