import { mount } from '@vue/test-utils';
import { nextTick } from 'vue';
import { afterEach, expect, it } from 'vitest';
import SettingsNavigation from '../src/components/SettingsNavigation.vue';
import { setLocale } from '../src/i18n';
afterEach(() => {
  setLocale('zh-CN');
  localStorage.removeItem('xr.sidebar.settings.folded');
});
it('offers one set of settings categories without a redundant workspace action', async () => {
  setLocale('en-US');
  const wrapper = mount(SettingsNavigation, { props: { category: 'agent' } });
  const buttons = wrapper.findAll('.workspace-sidebar-item');
  expect(buttons.map(button => button.text())).toEqual(['General', 'Chat & appearance', 'Models', 'Agent presets', 'Devices & tools', 'Agent plugins', 'Platform extensions']);
  expect(buttons[1]!.attributes('aria-current')).toBe('page');
  await wrapper.get('[aria-label="Collapse sidebar"]').trigger('click');
  expect(wrapper.classes()).toContain('workspace-sidebar-collapsed');
  expect(wrapper.findAll('.workspace-sidebar-item').map(button => button.element)).toEqual(buttons.map(button => button.element));
  expect(buttons.every(button => button.find('svg').exists())).toBe(true);
  await wrapper.get('[aria-label="Devices & tools"]').trigger('click');
  expect(wrapper.emitted('select')).toEqual([['devices']]);
  await wrapper.setProps({ category: 'devices' });
  expect(buttons[4]!.attributes('aria-current')).toBe('page');
  expect(buttons[1]!.attributes('aria-current')).toBeUndefined();
  setLocale('zh-CN');
  await nextTick();
  expect(wrapper.get('[aria-current="page"]').text()).toBe('设备与工具');
  wrapper.unmount();
});
