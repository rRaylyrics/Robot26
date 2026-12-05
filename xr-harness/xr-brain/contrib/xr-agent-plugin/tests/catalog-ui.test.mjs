import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import test from 'node:test';

const require = createRequire(new URL('../../../packages/client/ui-renderer/package.json', import.meta.url));
const { JSDOM } = require('jsdom');

test('the shipped tool catalog shares its embedded-path probe and updates the visible tools', async t => {
    const dom = new JSDOM('<base href="/xxrh/"><div id="root"></div>', {
        url: 'https://fixture.invalid/xxrh/', runScripts: 'outside-only',
    });
    t.after(() => dom.window.close());
    const win = dom.window;
    for (const pkg of ['react', 'react-dom']) {
        const bundle = join(dirname(require.resolve(pkg + '/package.json')), 'umd', pkg + '.development.js');
        win.eval(await readFile(bundle, 'utf8'));
    }
    const { React, ReactDOM, document } = win;
    const components = new Map();
    let strings;
    const ctx = {
        effect: apply => apply(),
        slots: { inject: (_name, apply) => apply(), register: ({ id }, component) => components.set(id, component) },
        locale: { register: (_name, languages) => { strings = languages.zh; } },
    };
    const jsx = (type, props, key) => React.createElement(type, { ...props, key },
        ...(Array.isArray(props.children) ? props.children : [props.children]));
    win.__ModuleLoader__ = { load: entry => entry.factory(name => name === 'react' ? React : { jsx, jsxs: jsx }).apply(ctx) };
    win.eval(await readFile(new URL('../packages/xr-cerebellum/client.js', import.meta.url), 'utf8'));
    const calls = [];
    let complete;
    win.AbortSignal.timeout = AbortSignal.timeout;
    win.fetch = url => {
        calls.push(String(url));
        return new Promise(resolve => { complete = mcp => resolve(Response.json({ mcp })); });
    };

    const root = ReactDOM.createRoot(document.getElementById('root'));
    const mount = moduleName => ReactDOM.flushSync(() => root.render(React.createElement(React.Fragment, null,
        ...[...components].map(([key, view]) => React.createElement(view, {
            key, subject: { kind: 'row', row: { moduleName } }, t: id => strings[id],
        })))));
    mount('other');
    assert.equal(calls.length, 0);
    mount('@x2robot/xr-cerebellum');
    ReactDOM.flushSync(() => document.querySelector('button').click());
    assert.deepEqual(calls, ['https://fixture.invalid/xxrh/xr-cerebellum/probe/deep']);
    const tool = { name: 'platform', operations: ['read'], fields: [{ name: 'op', required: true, type: 'string' },
        { name: 'params', type: 'object', description: 'sections, include_frames' }] };
    complete({ ok: true, detail: 'fixture', tools: ['platform'], catalog: [tool] });
    await t.waitFor(() => assert(document.querySelector('details')));
    const details = document.querySelector('details');
    details.querySelector('summary').click();
    assert(details.open);
    assert(details.textContent.includes('sections, include_frames'));
    assert.deepEqual(JSON.parse(details.querySelector('pre').textContent).arguments.params, {
        sections: 'snapshot,run_context,frames', include_frames: 'inline',
    });
    assert(document.body.textContent.includes(strings['mcp.robotNote']));
    ReactDOM.flushSync(() => document.querySelector('section button').click());
    complete({ ok: false, detail: 'catalog failed' });
    await t.waitFor(() => assert(document.querySelector('.xrc-error')));
    assert.equal(document.querySelector('details'), null);
    assert.equal(document.querySelector('.xrc-error').textContent, 'catalog failed');
    root.unmount();
});
