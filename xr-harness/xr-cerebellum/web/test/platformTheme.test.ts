import { afterEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { mount } from '@vue/test-utils';
import AgentWorkspace from '../src/components/AgentWorkspace.vue';
import SettingsView from '../src/components/SettingsView.vue';
import { initializePlatformTheme, platformPalette, platformThemePreference, platformThemes, setPlatformTheme } from '../src/platformTheme';

const key = 'xr-cerebellum-web:theme';
let dispose: (() => void) | undefined;

afterEach(() => {
  dispose?.();
  setPlatformTheme('system');
  localStorage.removeItem(key);
  delete document.documentElement.dataset.xrTheme;
  vi.restoreAllMocks();
});

describe('platform theme', () => {
  it('restores the browser choice, follows system changes and honors explicit palettes', () => {
    let dark = false;
    const media = new EventTarget();
    Object.defineProperty(media, 'matches', { get: () => dark });
    vi.spyOn(window, 'matchMedia').mockReturnValue(media as MediaQueryList);

    localStorage.setItem(key, 'warm');
    dispose = initializePlatformTheme();
    expect(platformThemePreference.value).toBe('warm');
    expect(platformPalette.value).toBe('warm');
    expect(document.documentElement.dataset.xrTheme).toBe('warm');

    dark = true;
    media.dispatchEvent(new Event('change'));
    expect(platformPalette.value).toBe('warm');

    setPlatformTheme('system');
    expect(platformPalette.value).toBe('dark');
    expect(localStorage.getItem(key)).toBe('system');
    dark = false;
    media.dispatchEvent(new Event('change'));
    expect(platformPalette.value).toBe('light');

    const sync = (newValue: string | null, storageArea = localStorage) =>
      window.dispatchEvent(new StorageEvent('storage', { key, newValue, storageArea }));
    sync('dark', sessionStorage);
    expect(platformPalette.value).toBe('light');
    sync('dark');
    expect(platformPalette.value).toBe('dark');
    sync('unknown');
    expect(platformThemePreference.value).toBe('system');
    expect(platformPalette.value).toBe('light');
  });

  it('changes the managed Agent frame in place from platform settings', async () => {
    const client = { platformSettingsLayout: vi.fn(async () => ({ groups: [] })), settings: vi.fn(async () => ({ settings: {} })) } as never;
    const settings = mount(SettingsView, { props: { client } });
    const workspace = mount(AgentWorkspace, { props: { client } });
    try {
      const frame = workspace.get('iframe').element as HTMLIFrameElement;
      expect(settings.get('#platform-theme option[value="warm"]').text()).toBe('暖炭黑');
      for (const palette of Object.keys(platformThemes).filter(name => name !== 'system')) {
        await settings.get('#platform-theme').setValue(palette);
        await nextTick();
        expect(workspace.get('iframe').element).toBe(frame);
        expect(frame.dataset.xrPlatformTheme).toBe(palette);
        expect(localStorage.getItem(key)).toBe(palette);
      }
    } finally {
      workspace.unmount();
      settings.unmount();
    }
  });
});
