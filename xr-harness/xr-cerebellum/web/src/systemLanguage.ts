import { readonly, ref } from 'vue';
import type { CerebellumClient } from './api';
import { DEFAULT_LOCALE, isLocale, setLocale } from './i18n';

type LanguageClient = Pick<CerebellumClient, 'settings' | 'saveSettings'>;
/** One saved preference for the whole workspace; browser storage is only a startup cache. */
export function createSystemLanguage() {
  const saving = ref(false);
  const saveError = ref(false);
  let revision = 0;
  let readId = 0;
  let refreshPending = false;

  async function refresh(client: LanguageClient): Promise<void> {
    if (saving.value) { refreshPending = true; return; }
    const version = revision;
    const request = ++readId;
    try {
      const result = await client.settings();
      if (version !== revision || request !== readId || !result.ok) return;
      const value = result.settings?.output_locale;
      setLocale(isLocale(value) ? value : DEFAULT_LOCALE);
    } catch { /* Keep the last known language while disconnected. */ }
  }

  async function select(client: LanguageClient, value: unknown): Promise<boolean> {
    if (!isLocale(value) || saving.value) return false;
    revision++;
    saving.value = true;
    saveError.value = false;
    try {
      const result = await client.saveSettings({ output_locale: value });
      if (!result.ok || result.settings?.output_locale !== value) throw new Error('Language was not saved');
      setLocale(value);
      return true;
    } catch {
      saveError.value = true;
      return false;
    } finally {
      saving.value = false;
      if (refreshPending) {
        refreshPending = false;
        void refresh(client);
      }
    }
  }

  return { saving: readonly(saving), saveError: readonly(saveError), refresh, select };
}

export const systemLanguage = createSystemLanguage();
