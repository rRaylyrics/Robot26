/** Embed locale resources into the shipped module-loader clients. */
import { readFile, writeFile } from 'node:fs/promises';
const ids = ['xr-brand', 'xr-cerebellum', 'xr-mail', 'xr-fast-fly'];
export async function syncClientLocales({ check = false } = {}) {
  for (const id of ids) {
    const base = new URL(`./packages/${id}/`, import.meta.url), dictionaries = {};
    for (const lang of ['en', 'zh', 'ja', 'es', 'fr', 'de', 'ru', 'pt']) {
      const resource = JSON.parse(await readFile(new URL(`locale/${lang}.json`, base), 'utf8'));
      dictionaries[lang] = resource.ui;
      if (!resource.ui || JSON.stringify(Object.keys(resource.ui).sort()) !== JSON.stringify(Object.keys(dictionaries.en).sort())) throw new Error(`${id}/${lang}: incomplete UI dictionary`);
      for (const [key, text] of Object.entries(resource.ui)) {
        if (typeof text !== 'string' || !text.trim()) throw new Error(`${id}/${lang}/${key}: missing text`);
        const placeholders = value => [...value.matchAll(/\{([a-zA-Z]\w*)\}/g)].map(x => x[1]).sort().join(',');
        if (placeholders(text) !== placeholders(dictionaries.en[key])) throw new Error(`${id}/${lang}/${key}: inconsistent placeholders`);
      }
    }
    const path = new URL('client.js', base), source = await readFile(path, 'utf8');
    const updated = source.replace(/\/\/ XR_LOCALES_BEGIN[\s\S]*?\/\/ XR_LOCALES_END/, '// XR_LOCALES_BEGIN\nconst XR_LOCALES = ' + JSON.stringify(dictionaries, null, 2) + ';\n// XR_LOCALES_END');
    if (source === updated) continue;
    if (check) throw new Error(`${id}: run node contrib/xr-agent-plugin/sync-client-locales.mjs`);
    await writeFile(path, updated);
  }
}
if (process.argv[1] && new URL(process.argv[1], 'file://').href === import.meta.url) await syncClientLocales({ check: process.argv.includes('--check') });
