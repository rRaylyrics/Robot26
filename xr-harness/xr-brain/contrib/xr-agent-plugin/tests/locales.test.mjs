import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { syncClientLocales } from '../sync-client-locales.mjs';

const languages = ['en', 'zh', 'ja', 'es', 'fr', 'de', 'ru', 'pt'];
const ids = ['xr-app', 'xr-agent', 'xr-brand', 'xr-cerebellum', 'xr-mail', 'xr-preset', 'xr-fast-fly'];
const resource = async (id, lang) => JSON.parse(await readFile(new URL(`../packages/${id}/locale/${lang}.json`, import.meta.url), 'utf8'));

test('all XR packages ship titles and descriptions for every settings language', async () => {
  for (const id of ids) for (const lang of languages) {
    const data = await resource(id, lang);
    assert(data.meta.title.trim(), `${id}/${lang}: title`);
    assert(data.meta.description.trim(), `${id}/${lang}: description`);
  }
  await syncClientLocales({ check: true });
});

test('composer state text uses its locale seat, including pending, disabled and failed states', async () => {
  let entry, Component, dictionaries;
  const state = { enabled: true, masterEnabled: true, ready: true, reason_code: '' };
  let hook = 0, failure = null;
  const React = { createElement: (type, props, ...children) => ({ type, props, children }),
    useState: initial => [hook++ === 0 ? state : hook === 3 ? failure : initial, () => {}], useRef: value => ({ current: value }), useEffect() {} };
  runInNewContext(await readFile(new URL('../packages/xr-fast-fly/client.js', import.meta.url), 'utf8'), {
    window: { __ModuleLoader__: { load(module) { entry = module.factory(name => name === 'react' ? React : { Button: 'button' }); } } },
    document: { createElement() { return { remove() {} }; }, head: { appendChild() {} } },
  });
  const disposers = [];
  entry.apply({ effect(factory) { disposers.push(factory()); },
    locale: { register(_ns, value) { dictionaries = value; return () => {}; } },
    slots: { inject(_slot, factory) { return factory(); }, register(spec, component) { Component = component; assert.equal(spec.locale, 'xr-fast-fly'); return () => {}; } } });
  for (const lang of languages) {
    const dict = dictionaries[lang];
    const render = () => { hook = 0; return Component({ useProjection: () => 'xr-agent', useAccess: () => true, sessionId: 'a',
      t: (key, args = {}) => (dict[key] ?? key).replace(/\{(\w+)\}/g, (_, name) => args[name]) }); };
    const text = node => typeof node === 'string' ? node : (node?.children ?? []).map(text).join('');
    state.enabled = true; state.masterEnabled = true; state.ready = true;
    assert(text(render()).includes(dict.on));
    state.ready = false; state.reason_code = 'tools_pending';
    assert(text(render()).includes(dict.pending));
    assert.equal(render().props.title, dict['reason.tools_pending']);
    state.reason_code = 'queue_unavailable';
    assert(text(render()).includes(dict.noQueue));
    assert.equal(render().props.title, dict['reason.queue_unavailable']);
    state.enabled = false;
    assert(text(render()).includes(dict.off));
    state.masterEnabled = false;
    assert.equal(render().props.title, dict.masterOff);
    assert.equal(render().props.disabled, true);
    failure = { key: 'readFailed' };
    assert(text(render()).includes(dict.unknown));
    assert.equal(render().props.title, dict.readFailed);
    failure = null;
  }
  for (const dispose of disposers.reverse()) dispose();
});

test('configuration copy covers every visible current schema field, in all settings languages', async () => {
  const ts = (await import('typescript')).default;
  for (const id of ['xr-brand', 'xr-preset', 'xr-mail', 'xr-cerebellum', 'xr-fast-fly', 'xr-runtime']) {
    const pkg = id === 'xr-runtime' ? 'xr-agent' : id;
    const source = pkg === 'xr-agent' ? 'runtime.mjs' : 'index.mjs';
    const text = await readFile(new URL(`../packages/${pkg}/src/${source}`, import.meta.url), 'utf8');
    const file = ts.createSourceFile(source, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
    let fields;
    const visit = node => {
      if (ts.isVariableDeclaration(node) && node.name.getText(file) === 'Config') fields = node.initializer.arguments[0].properties;
      ts.forEachChild(node, visit);
    };
    visit(file);
    assert(fields, id);
    for (const field of fields) {
      if (field.initializer.getText(file).includes('.hidden(true)')) continue;
      const key = field.name.getText(file);
      for (const lang of languages) assert.equal(typeof (await resource('xr-brand', lang)).ui[`field.${id}.${key}`], 'string', `${id}/${key}/${lang}`);
    }
  }
});
