import { readonly, ref } from 'vue';
import english from './en.json';

export const LOCALE_STORAGE_KEY = 'xr-cerebellum-web:locale';
export const SUPPORTED_LOCALES = [
  { value: 'zh-CN', label: '简体中文' },
  { value: 'en-US', label: 'English' },
] as const;
export type Locale = typeof SUPPORTED_LOCALES[number]['value'];
export const DEFAULT_LOCALE: Locale = 'zh-CN';

export function isLocale(value: unknown): value is Locale {
  return SUPPORTED_LOCALES.some(option => option.value === value);
}

function storedLocale(): Locale {
  try {
    const saved = localStorage.getItem(LOCALE_STORAGE_KEY);
    return isLocale(saved) ? saved : DEFAULT_LOCALE;
  } catch {
    return DEFAULT_LOCALE;
  }
}

const locale = ref<Locale>(storedLocale());
export const currentLocale = readonly(locale);
const messages: Readonly<Record<string, string>> = english;

/** Translate platform-owned copy only. Never pass instructions, logs or device data here. */
export function t(source: string, params?: Record<string, unknown>): string {
  const key = source.trim().replace(/\s+/g, ' ');
  const message = locale.value === 'en-US' ? messages[key] ?? source : source;
  return params
    ? message.replace(/\{(\w+)\}/g, (token, name: string) => name in params ? String(params[name] ?? '') : token)
    : message;
}

function updateDocument(): void {
  if (typeof document === 'undefined') return;
  document.documentElement.lang = locale.value;
  document.documentElement.dir = 'ltr';
  document.title = 'XR Harness';
}

/** Apply a locale and cache it. System preference writes belong to systemLanguage. */
export function setLocale(value: string): void {
  if (!isLocale(value)) return;
  locale.value = value;
  try {
    localStorage.setItem(LOCALE_STORAGE_KEY, value);
  } catch {
    // Restricted storage still permits changing language for this page session.
  }
  updateDocument();
}

/** Install once from the entry point; preserve live form state on cross-tab updates too. */
export function initializeLocale(): () => void {
  updateDocument();
  const onStorage = (event: StorageEvent) => {
    if (event.key !== LOCALE_STORAGE_KEY && event.key !== null) return;
    if (event.storageArea && event.storageArea !== window.localStorage) return;
    const value = event.newValue;
    locale.value = isLocale(value) ? value : DEFAULT_LOCALE;
    updateDocument();
  };
  window.addEventListener('storage', onStorage);
  return () => window.removeEventListener('storage', onStorage);
}
