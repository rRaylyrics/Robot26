import test from 'node:test';
import assert from 'node:assert/strict';
import { mcpListTools } from '../packages/xr-agent/src/mcp.mjs';
import { summarizeTool } from '../packages/xr-cerebellum/src/catalog.mjs';

const url = 'https://fixture.invalid/mcp';
function fixture(t, handler) {
    const seen = [];
    t.mock.method(globalThis, 'fetch', async (_url, options) => {
        assert.equal(_url, url);
        const call = JSON.parse(options.body);
        assert.equal(call.method, 'tools/list');
        seen.push(call.params);
        const payload = await handler(call, seen.length, options.signal);
        return payload instanceof Response ? payload : Response.json({ jsonrpc: '2.0', id: call.id, ...payload });
    });
    return seen;
}

test('all tools resolve together, including SSE pages with intermediate notifications', async t => {
    const inputSchema = { type: 'object', properties: { op: { enum: ['read'] } } };
    const seen = fixture(t, (call, page) => {
        if (page === 1) return { result: { tools: [{ name: 'platform', inputSchema }], nextCursor: 'more' } };
        const payload = { jsonrpc: '2.0', id: call.id, result: { tools: [{ name: 'rap' }] } };
        const bytes = new TextEncoder();
        return new Response(new ReadableStream({
            start(controller) {
                controller.enqueue(bytes.encode(': hello\r\n\r\ndata: {"method":"notifications/progress"}\r\n\r\n'));
                controller.enqueue(bytes.encode('data: ' + JSON.stringify(payload) + '\r\n\r\n'));
                // Keep open to verify discovery completes on the matching event.
            }
        }), { headers: { 'content-type': 'text/event-stream; charset=utf-8' } });
    });
    assert.deepEqual(await mcpListTools(url, 1000), [{ name: 'platform', inputSchema }, { name: 'rap' }]);
    assert.deepEqual(seen, [{}, { cursor: 'more' }]);
});

test('returns the complete catalog when page 128 is final', async t => {
    fixture(t, (_call, n) => ({
        result: { tools: [{ name: 'tool-' + n }], ...(n < 128 ? { nextCursor: 'page-' + n } : {}) }
    }));
    const tools = await mcpListTools(url, 1500);
    assert.equal(tools.length, 128);
    assert.equal(tools.at(-1).name, 'tool-128');
});

test('rejects the whole catalog when page 128 advertises another cursor', async t => {
    const calls = fixture(t, (_call, n) => ({
        result: { tools: [{ name: 'tool-' + n }], nextCursor: 'page-' + n }
    }));
    await assert.rejects(mcpListTools(url, 1500), { code: 'pagination-limit', message: /128-page limit/ });
    assert.equal(calls.length, 128);
});

test('accepts complete SSE replies from legacy bridges that omit the SSE content type', async t => {
    fixture(t, call => new Response('data: ' + JSON.stringify({
        jsonrpc: '2.0', id: call.id, result: { tools: [] }
    }) + '\n\n'));
    assert.deepEqual(await mcpListTools(url, 500), []);
});

for (const [name, reply] of [
    ['RPC error', { error: { code: -32600, message: 'Catalog failed' } }],
    ['missing tools', { result: {} }],
    ['wrong id', { id: -1, result: { tools: [] } }],
    ['unnamed tool', { result: { tools: [{}] } }],
    ['duplicate name', { result: { tools: [{ name: 'platform' }] } }],
    ['cursor loop', { result: { tools: [], nextCursor: 'page-2' } }],
    ['invalid cursor', { result: { tools: [], nextCursor: 3 } }],
]) {
    test(`discovery discards earlier pages after ${name}`, async t => {
        fixture(t, (_call, n) => n === 1 ?
            { result: { tools: [{ name: 'platform' }], nextCursor: 'page-2' } } : reply);
        await assert.rejects(mcpListTools(url, 500), /mcp:/);
    });
}

test('discovery enforces a single timeout budget over pages', async t => {
    const seen = fixture(t, async (_call, n, signal) => {
        const { setTimeout } = await import('node:timers/promises');
        await setTimeout(50, null, { signal });
        return { result: { tools: [{ name: 'tool-' + n }], nextCursor: 'p-' + n } };
    });
    await assert.rejects(mcpListTools(url, 80), { code: 'timeout' });
    assert(seen.length <= 2);
});

test('operator summary keeps names, types and allowed operations without schema defaults or examples', () => {
    const summary = summarizeTool({ name: 'platform', description: 'A'.repeat(1000), inputSchema: {
        type: 'object', required: ['op'], properties: {
            op: { type: 'string', enum: ['read'] }, params: { type: ['object', 'null'], default: 'PRIVATE' }
        }, examples: ['PRIVATE']
    } });
    assert.equal(summary.description.length, 560);
    assert.deepEqual(summary.operations, ['read']);
    assert.deepEqual(summary.fields, [
        { name: 'op', type: 'string', required: true }, { name: 'params', type: 'object | null', required: false },
    ]);
    assert(!JSON.stringify(summary).includes('PRIVATE'));
});

test('RAP field previews preserve real target pairs, union types and per-field descriptions', () => {
    const targets = Array.from({ length: 10 }, (_, i) => ({ type: 'object', properties: {
        instance_id: { const: 'camera' + i }, capability: { const: 'frame' + i },
    } }));
    const { fields } = summarizeTool({ name: 'sensors', inputSchema: { properties: {
        targets: { anyOf: [{ type: 'array', items: { oneOf: targets } }, { type: 'null' }] },
        section: { type: 'string', description: 'Select the section.', enum: ['summary', 'devices'] },
    } } });
    assert.equal(fields[0].type, 'array | null');
    assert.deepEqual(fields[0].targets[0], { instance_id: 'camera0', capability: 'frame0' });
    assert.equal(fields[0].targets.length, 8);
    assert.equal(fields[0].moreTargets, 2);
    assert.equal(fields[1].description, 'Select the section.');
    assert.deepEqual(fields[1].values, ['summary', 'devices']);
});
