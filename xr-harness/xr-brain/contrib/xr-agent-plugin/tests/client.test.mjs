import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { runInNewContext } from 'node:vm';

const require = createRequire(new URL('../../../apps/cli/package.json', import.meta.url));
const { Context } = require('@deepseek-ai/cordis');

test('shipped composer contribution uses injected Remote and writes only its session override', async t => {
  let plugin, contribution;
  const styles = new Set();
  runInNewContext(await readFile(new URL('../packages/xr-fast-fly/client.js', import.meta.url), 'utf8'), {
    window: { __ModuleLoader__: { load(module) { const load = () => ({}); load.asset = path => path; plugin = module.factory(load); } } },
    document: { createElement() { return { remove() { styles.delete(this); } }; },
      head: { appendChild(style) { styles.add(style); } } },
  });
  const ctx = new Context(), calls = [];
  let response = { ok: true, value: {} };
  const providers = [
    ctx.provide('slots', { inject(_name, callback) { return callback(); },
      register(spec) { contribution = spec; return () => {}; } }),
    ctx.provide('remote', { settings: { async mutate(...args) { calls.push(args); return response; } } }),
    ctx.provide('remote.settings', {}),
    ctx.provide('locale', { register() { return () => {}; }, bind() { return key => key; } }),
  ];
  const fiber = await ctx.plugin(plugin);
  t.after(async () => { await fiber.dispose(); assert.equal(styles.size, 0); for (const dispose of providers.reverse()) dispose(); });
  assert.equal(styles.size, 1);
  assert.equal(contribution.name, 'conversation.input.left');
  assert.equal(contribution.locale, 'xr-fast-fly');
  await contribution.inject('session-a').toggle(false);
  await contribution.inject('session-b').toggle(true);
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ['xr-fast-fly', [{ op: 'set', path: ['sessionModes', 'session-a'], value: false }], null],
    ['xr-fast-fly', [{ op: 'set', path: ['sessionModes', 'session-b'], value: true }], null],
  ]);
  response = { ok: false, error: { message: 'settings write rejected' } };
  await assert.rejects(contribution.inject('session-a').toggle(true), /settings write rejected/);
});

// Exercise the shipped contribution: embedding must not mutate saved layout
// preferences or activate in standalone / cross-origin frames.
for (const scenario of ['platform', 'clean-url', 'standalone', 'cross-origin', 'no-opt-in']) {
  test(`XR platform chrome is scoped and reversible: ${scenario}`, async () => {
    let plugin;
    const attributes = new Map(), styles = [], disposers = [];
    const root = {
      dataset: {}, getAttribute: key => attributes.get(key) ?? null,
      setAttribute: (key, value) => attributes.set(key, value),
      removeAttribute: key => attributes.delete(key), querySelectorAll: () => [],
    };
    const document = { documentElement: root, body: root, title: 'Original',
      head: { appendChild: tag => styles.push(tag) },
      createElement: () => ({ dataset: {}, remove() {} }),
    };
    const window = { location: { origin: 'http://localhost:5006', search: ['no-opt-in', 'clean-url'].includes(scenario) ? '' : '?xrEmbed=platform' },
      __ModuleLoader__: { load(module) { const load = () => ({}); load.asset = path => path; plugin = module.factory(load); } },
    };
    window.frameElement = scenario === 'clean-url' ? { getAttribute: () => '/xxrh/?xrEmbed=platform' } : null;
    window.parent = scenario === 'standalone' ? window : {
      location: { origin: scenario === 'cross-origin' ? 'https://unrelated.example' : window.location.origin },
    };
    runInNewContext(await readFile(new URL('../packages/xr-brand/client.js', import.meta.url), 'utf8'), {
      window, document, URLSearchParams, URL,
      MutationObserver: class { observe() {} disconnect() {} },
    });
    const saved = Object.freeze({ sidebarSide: 'right', topBar: true, newSessionStyle: 'gradient', brandTitle: 'XR' });
    let onOptions;
    plugin.apply({
      effect(fn, name) {
        if (['xr-brand: product vocabulary marker', 'xr-brand: visual theme stylesheet', 'xr-brand: appearance options'].includes(name)) disposers.push(fn());
      },
      slots: { inject() {} },
      configForms: { get: () => ({ getSnapshot: () => ({ value: saved }), subscribe(fn) { onOptions = fn; return () => {}; } }) },
    });
    onOptions();
    const embedded = ['platform', 'clean-url'].includes(scenario);
    assert.equal(attributes.get('data-xr-embed'), embedded ? 'platform' : undefined);
    assert.equal(root.dataset.xrSidebarSide, embedded ? 'left' : 'right');
    assert.equal(root.dataset.xrTopbar, embedded ? 'off' : 'on');
    assert.equal(styles[0].textContent.includes('.xr-embedded-welcome'), embedded);
    assert.equal(saved.sidebarSide, 'right');
    for (const dispose of disposers.reverse()) dispose();
    assert.equal(attributes.has('data-xr-embed'), false);
    assert.equal(document.title, 'Original');
  });
}

test('managed Brain palette follows the frame and releases the presentation scheme on teardown', async () => {
  let plugin, dispose, update, observing = false;
  let palette = 'dark', scheme = 'dark', surface = '#23222b';
  const attributes = new Map(), properties = new Map(), schemes = [];
  const host = { dataset: { xrTheme: palette } };
  const attribute = 'data-xr-platform-theme';
  const frameElement = {
    hasAttribute: name => name === attribute,
    getAttribute: name => name === attribute ? palette : null,
    ownerDocument: { documentElement: host, defaultView: {
      getComputedStyle(element) {
        assert.equal(element, host);
        return { colorScheme: scheme, getPropertyValue: key => key === '--xr-surface' ? surface : '#fff' };
      },
    } },
  };
  const window = {
    frameElement,
    location: { origin: 'http://localhost:5006', search: '' },
    parent: { location: { origin: 'http://localhost:5006' } },
    __ModuleLoader__: { load(module) { const load = () => ({}); load.asset = path => path; plugin = module.factory(load); } },
  };
  const document = { documentElement: {
    style: { setProperty: (key, value) => properties.set(key, value), removeProperty: key => properties.delete(key) },
    setAttribute: (name, value) => attributes.set(name, value),
    removeAttribute: name => attributes.delete(name),
  } };
  class MutationObserver {
    constructor(callback) { update = callback; }
    observe(target, options) {
      assert.equal(target, frameElement);
      assert.equal(options.attributeFilter.join(), attribute);
      observing = true;
    }
    disconnect() { observing = false; }
  }
  runInNewContext(await readFile(new URL('../packages/xr-brand/client.js', import.meta.url), 'utf8'), { window, document, URLSearchParams, MutationObserver });
  plugin.apply({
    slots: { inject() {} },
    effect(fn, name) { if (name === 'xr-brand: platform theme') dispose = fn(); },
    theme: { setPresentationScheme: scheme => schemes.push(scheme) },
  });
  assert.equal(observing, true);
  assert.equal(attributes.get(attribute), 'dark');
  assert.deepEqual(schemes, ['dark']);
  assert.equal(properties.get('--xr-platform-surface'), '#23222b');
  palette = host.dataset.xrTheme = 'black-pink';
  surface = '#221b24';
  update();
  assert.equal(attributes.get(attribute), 'black-pink');
  assert.deepEqual(schemes, ['dark', 'dark']);
  assert.equal(properties.get('--xr-platform-surface'), '#221b24');

  palette = host.dataset.xrTheme = 'moss';
  surface = '#f8fbf6';
  scheme = 'light';
  update();
  assert.equal(attributes.get(attribute), 'moss');
  assert.deepEqual(schemes, ['dark', 'dark', 'light']);
  assert.equal(properties.get('--xr-platform-surface'), '#f8fbf6');

  palette = 'unexpected';
  update();
  assert.equal(attributes.has(attribute), false);
  assert.equal(properties.size, 0);
  assert.equal(schemes.at(-1), undefined);
  palette = 'moss';
  update();
  dispose();
  assert.equal(observing, false);
  assert.equal(attributes.has(attribute), false);
  assert.equal(properties.size, 0);
});

for (const scenario of ['platform', 'standalone', 'cross-origin', 'no-opt-in']) {
  test(`platform locale bridge validates its parent and disposes: ${scenario}`, async () => {
    let plugin, dispose, contribution, active = 'zh';
    const listeners = new Set(), subscribers = new Set(), messages = [], changes = [];
    const window = {
      location: { origin: 'http://localhost:5006', search: scenario === 'no-opt-in' ? '' : '?xrEmbed=platform' },
      addEventListener(type, listener) { assert.equal(type, 'message'); listeners.add(listener); },
      removeEventListener(type, listener) { assert.equal(type, 'message'); listeners.delete(listener); },
      __ModuleLoader__: { load(module) { const load = () => ({}); load.asset = path => path; plugin = module.factory(load); } },
    };
    window.parent = scenario === 'standalone' ? window : {
      location: { origin: scenario === 'cross-origin' ? 'https://foreign.example' : window.location.origin },
      postMessage(data, origin) { messages.push([data.type, origin, data.locale]); },
    };
    runInNewContext(await readFile(new URL('../packages/xr-brand/client.js', import.meta.url), 'utf8'), { window, URLSearchParams });
    plugin.apply({
      effect(fn, name) { if (name === 'xr-brand: platform language') dispose = fn(); },
      slots: { inject(name, callback) { if (name === 'settings.general.item') callback(); },
        register(spec) { contribution = spec; return () => {}; } },
      locale: { getSnapshot: () => ({ active }),
        subscribe(fn) { subscribers.add(fn); return () => subscribers.delete(fn); },
        setLocale(value) { active = value; changes.push(value); for (const fn of subscribers) fn(); } },
    });
    if (scenario !== 'platform') {
      assert.equal(contribution, undefined);
      assert.equal(listeners.size, 0);
      assert.equal(messages.length, 0);
      dispose();
      return;
    }
    assert.deepEqual(messages, [['xr-platform-ready', window.location.origin, undefined]]);
    const language = contribution.inject().language;
    language.select('en-US');
    assert.equal(messages.length, 1, 'wait for platform readiness before allowing writes');
    const send = (data, origin = window.location.origin, source = window.parent) => {
      for (const listener of listeners) listener({ data, origin, source });
    };
    send({ type: 'xr-platform-locale', locale: 'en-US' }, 'https://foreign.example');
    send({ type: 'xr-platform-locale', locale: 'en-US' }, window.location.origin, window);
    send({ type: 'xr-platform-locale', locale: 'unsupported' });
    send({ type: 'unrelated', locale: 'en-US' });
    assert.deepEqual(changes, []);
    send({ type: 'xr-platform-locale', locale: 'en-US' });
    send({ type: 'xr-platform-locale', locale: 'en-US' });
    send({ type: 'xr-platform-locale', locale: 'zh-CN' });
    assert.deepEqual(changes, ['en', 'zh']);
    assert.equal(messages.length, 1, 'parent updates do not echo back as settings writes');
    active = 'en';
    for (const fn of subscribers) fn();
    assert.equal(active, 'zh', 'late Harness hydration cannot overwrite the platform preference');
    assert.equal(messages.length, 1);
    language.select('unsupported');
    assert.equal(messages.length, 1);
    language.select('en-US');
    assert.equal(language.getSnapshot().saving, true);
    assert.deepEqual(messages[1], ['xr-platform-locale-request', window.location.origin, 'en-US']);
    language.select('zh-CN');
    assert.equal(messages.length, 2, 'disable duplicate writes while saving');
    for (const fn of subscribers) fn();
    assert.equal(messages.length, 2, 'dictionary updates do not repeat the write');
    send({ type: 'xr-platform-locale', locale: 'zh-CN' });
    assert.equal(active, 'zh', 'a rejected request restores the authoritative system language');
    assert.equal(language.getSnapshot().saving, false);
    assert.equal(messages.length, 2);
    language.select('ja-JP');
    assert.equal(messages.length, 2);
    send({ type: 'xr-platform-locale', locale: 'ja-JP' });
    assert.equal(active, 'zh');
    dispose();
    send({ type: 'xr-platform-locale', locale: 'en-US' });
    assert.equal(listeners.size, 0);
    assert.equal(subscribers.size, 0);
    assert.equal(language.getSnapshot().ready, false);
    assert.deepEqual(changes, ['en', 'zh', 'zh']);
  });
}

for (const scenario of ['platform', 'standalone', 'cross-origin', 'no-opt-in']) {
  test(`settings center navigation preserves the shell editor and validates messages: ${scenario}`, async () => {
    let plugin, Launcher, cursor = 0;
    const refs = [], effects = [], pending = [], messages = [], listeners = new Set(), attributes = new Map();
    const react = {
      useRef(initial) { const i = cursor++; return refs[i] ??= { current: initial }; },
      useEffect(fn, deps) {
        const i = cursor++;
        if (effects[i] && deps.every((value, j) => Object.is(value, effects[i].deps[j]))) return;
        pending.push(() => { effects[i]?.dispose?.(); effects[i] = { deps, dispose: fn() }; });
      },
    };
    const jsx = (type, props) => ({ type, props });
    const window = {
      location: { origin: 'http://localhost:5006', search: scenario === 'no-opt-in' ? '' : '?xrEmbed=platform' },
      addEventListener(_type, fn) { listeners.add(fn); }, removeEventListener(_type, fn) { listeners.delete(fn); },
      __ModuleLoader__: { load(module) { const load = id => id === 'react' ? react : id === 'react/jsx-runtime' ? { jsx, jsxs: jsx } : {}; load.asset = path => path; plugin = module.factory(load); } },
    };
    window.parent = scenario === 'standalone' ? window : {
      location: { origin: scenario === 'cross-origin' ? 'https://foreign.example' : window.location.origin },
      postMessage(message) { messages.push(message.type); },
    };
    const document = { documentElement: { setAttribute: (key, value) => attributes.set(key, value), removeAttribute: key => attributes.delete(key) } };
    runInNewContext(await readFile(new URL('../packages/xr-brand/client.js', import.meta.url), 'utf8'), { window, document, URLSearchParams });
    plugin.apply({ effect() {}, slots: {
      inject(name, register) { if (name === 'settings.launcher') register(); },
      register(_spec, component) { Launcher = component; },
    } });
    let opened = 0, closed = 0; const sections = [];
    const render = settingsOpen => {
      cursor = 0;
      const result = Launcher({ wide: true, settingsOpen, openSettings: section => { opened++; sections.push(section); }, closeSettings: () => closed++, t: key => key });
      while (pending.length) pending.shift()();
      return result;
    };
    const view = render(false);
    if (scenario !== 'platform') {
      view.props.children.props.onClick();
      assert.equal(opened, 1);
      assert.equal(messages.length, 0);
      assert.equal(listeners.size, 0);
      return;
    }
    assert.equal(view, null, 'embedded client has no second Settings entrance');
    assert.deepEqual(messages, ['xr-platform-settings-ready']);
    const send = (open, origin = window.location.origin, source = window.parent, section) => {
      for (const fn of listeners) fn({ origin, source, data: { type: 'xr-platform-settings', open, section } });
    };
    send(true, 'https://foreign.example'); send(true, window.location.origin, {}); send('true');
    assert.equal(opened, 0);
    send(true); render(true);
    assert.equal(opened, 1);
    assert.equal(attributes.has('data-xr-settings-page'), true);
    send(true);
    assert.equal(opened, 1, 'an already-open editor keeps its current section and drafts');
    send(true, window.location.origin, window.parent, 'models');
    assert.equal(sections.at(-1), 'models');
    send(true, window.location.origin, window.parent, 'agent-presets');
    assert.equal(sections.at(-1), 'agent-presets');
    send(true, window.location.origin, window.parent, 'invalid');
    assert.equal(opened, 3, 'only declared embedded settings destinations are accepted');
    send(false); render(false);
    assert.equal(closed, 1);
    assert.equal(attributes.has('data-xr-settings-page'), false);
    render(true); // Native keyboard shortcut enters the same parent settings page.
    assert.deepEqual(messages, ['xr-platform-settings-ready', 'xr-platform-settings-open', 'xr-platform-settings-close', 'xr-platform-settings-open']);
    for (const effect of effects) effect?.dispose?.();
    assert.equal(listeners.size, 0);
    assert.equal(attributes.has('data-xr-settings-page'), false);
  });
}

test('the Getting Started launcher occupies the platform sidebar footer without task controls', async () => {
  let plugin, entry;
  const window = { location: { origin: 'http://localhost:5006', search: '?xrEmbed=platform' },
    parent: { location: { origin: 'http://localhost:5006' } },
    __ModuleLoader__: { load(module) { const load = id => id === 'react' ? { createElement: (tag, props) => ({ tag, props }) } : {}; load.asset = path => path; plugin = module.factory(load); } } };
  runInNewContext(await readFile(new URL('../packages/xr-brand/client.js', import.meta.url), 'utf8'), { window, URLSearchParams });
  plugin.apply({ effect() {}, slots: {
    inject(name, register) { if (name === 'sidebar.footer.action') register(); },
    register(spec, component) { entry = { spec, component }; },
  } });
  assert.equal(entry.spec.id, 'xr-getting-started');
  const node = entry.component({ wide: true });
  assert.equal(node.props['data-xr-getting-started-seat'], '');
  assert.equal(node.props['data-wide'], 'true');
});

test('XR activity copy is stable through clock ticks and rotates for a new Turn', async () => {
  let plugin, Status, dictionaries, cursor = 0;
  const values = [], effects = [];
  const react = {
    Fragment: 'fragment', createElement: (type, props, ...children) => ({ type, props, children }),
    useRef(initial) { const i = cursor++; return values[i] ??= { current: initial }; },
    useState(initial) { const i = cursor++; if (!(i in values)) values[i] = typeof initial === 'function' ? initial() : initial; return [values[i], next => { values[i] = typeof next === 'function' ? next(values[i]) : next; }]; },
    useEffect(fn, deps) { const i = cursor++; if (!effects[i] || deps.some((v, j) => effects[i][j] !== v)) { fn(); effects[i] = deps; } },
  };
  const window = { location: { origin: 'http://localhost', search: '' }, __ModuleLoader__: { load(module) {
    const require = id => id === 'react' ? react : {}; require.asset = value => value; plugin = module.factory(require);
  } } }; window.parent = window;
  runInNewContext(await readFile(new URL('../packages/xr-brand/client.js', import.meta.url), 'utf8'), { window, URLSearchParams, Math: { ...Math, floor: Math.floor, random: () => 0 } });
  plugin.apply({ effect(fn, name) { if (name === 'xr-brand: activity locale') fn(); }, locale: { register(_name, copy) { dictionaries = copy; } }, slots: { inject(name, fn) { if (name === 'conversation.chat.flow.running') fn(); }, register(_spec, component) { Status = component; } } });
  const render = (startTime, duration, holding = false, language = 'zh') => {
    cursor = 0;
    return Status({ startTime, duration, holding, t: (key, params) => dictionaries[language][key].replace('{duration}', params?.duration) });
  };
  const text = value => typeof value === 'string' ? value : (value?.children ?? []).map(text).join('');
  const initial = render(undefined, undefined);
  const started = render(1000, '1秒');
  assert.equal(text(started.children[0]), text(initial.children[0]), 'acknowledging the start does not change the phrase');
  const tick = render(1000, '9秒');
  assert.equal(text(tick.children[0]), text(started.children[0]));
  assert.equal(text(tick.children[1]), '正在梳理目标 · 9秒 …');
  assert.equal(render(1000, '9秒', true).children[0], false, 'holding does not announce status');
  render(2000, '1秒');
  const next = render(2000, '1秒');
  assert.notEqual(text(next.children[0]), text(started.children[0]));
  const english = render(2000, '1s', false, 'en');
  assert.equal(Object.keys(dictionaries.zh).filter(key => /^running\.\d+$/.test(key)).length, 18);
  assert.equal(text(english.children[1]), 'Planning the next step · 1s …');
  const japanese = render(2000, '1秒', false, 'ja');
  assert.equal(text(japanese.children[1]), '次の手順を検討中 · 1秒 …');
  const actual = { initial: text(initial.children[1]), tick: text(tick.children[1]), next: text(next.children[1]), english: text(english.children[1]) };
  assert.deepEqual(actual, JSON.parse(await readFile(new URL('./activity.snapshot.json', import.meta.url), 'utf8')));
});
