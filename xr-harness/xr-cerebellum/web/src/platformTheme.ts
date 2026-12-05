import { readonly, ref } from 'vue';

export const platformThemes = {
  system: '跟随系统',
  light: '亮色',
  dark: '暗色',
  warm: '暖炭黑',
  pink: '粉白',
  moss: '苔绿',
  cream: '米黄',
  'blue-pink': '蓝粉',
  'black-pink': '黑粉',
  ink: '水墨',
} as const;

type ThemePreference = keyof typeof platformThemes;
type Palette = Exclude<ThemePreference, 'system'>;

const storageKey = 'xr-cerebellum-web:theme';
const preference = ref<ThemePreference>('system');
const palette = ref<Palette>('light');
let prefersDark: MediaQueryList | undefined;

export const platformThemePreference = readonly(preference);
export const platformPalette = readonly(palette);

function applyPreference(value: unknown): void {
  preference.value = typeof value === 'string' && Object.hasOwn(platformThemes, value)
    ? value as ThemePreference
    : 'system';
  palette.value = preference.value === 'system'
    ? (prefersDark?.matches ? 'dark' : 'light')
    : preference.value;
  document.documentElement.dataset.xrTheme = palette.value;
}

export function setPlatformTheme(value: ThemePreference): void {
  applyPreference(value);
  try { localStorage.setItem(storageKey, preference.value); }
  catch { /* Storage may be unavailable; retain the selection for this page. */ }
}

export function initializePlatformTheme(): () => void {
  const media = prefersDark = window.matchMedia?.('(prefers-color-scheme: dark)');
  let saved: string | null = null;
  try { saved = localStorage.getItem(storageKey); }
  catch { /* Follow the system when browser storage is unavailable. */ }
  applyPreference(saved);

  const onSchemeChange = () => applyPreference(preference.value);
  const onStorage = (event: StorageEvent) => {
    if (event.storageArea === localStorage && (event.key === storageKey || event.key === null)) {
      applyPreference(event.newValue);
    }
  };
  media?.addEventListener('change', onSchemeChange);
  window.addEventListener('storage', onStorage);
  return () => {
    media?.removeEventListener('change', onSchemeChange);
    window.removeEventListener('storage', onStorage);
  };
}
