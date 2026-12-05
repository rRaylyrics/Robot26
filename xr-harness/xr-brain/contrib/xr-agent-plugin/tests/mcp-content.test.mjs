import assert from 'node:assert/strict';
import test from 'node:test';
import { canonicalResult, hostPlatformTools } from '../packages/xr-agent/src/host.mjs';

test('the registered XR tool renders structured values, resources, independent text, audio metadata and durable images', async t => {
  const endpoint = 'https://fixture.invalid/mcp';
  const value = { ok: true, views: ['front'], score: 0 };
  const binary = 'YmluYXJ5LXByb29m';
  const reply = { structuredContent: value, content: [
    { type: 'text', text: JSON.stringify(value, null, 2) },
    { type: 'resource_link', uri: 'file:///captures/frame.log', name: 'capture', title: 'Capture log',
      description: 'Frame timings', mimeType: 'text/plain', size: 42 },
    { type: 'image', mimeType: 'image/png', data: 'eHI=' },
    { type: 'text', text: 'Frame timestamps use the device clock.' },
    { type: 'resource', resource: { uri: 'sensor://summary', mimeType: 'text/plain', text: 'Camera ready' } },
    { type: 'resource', resource: { uri: 'sensor://raw', mimeType: 'application/octet-stream', blob: binary } },
    { type: 'audio', mimeType: 'audio/wav', data: binary },
    { type: 'resource_link', name: 'inline', uri: 'data:audio/wav;base64,' + binary },
  ] };
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, endpoint);
    const { id, method } = JSON.parse(init.body);
    calls.push(method);
    const result = method === 'tools/list' ? { tools: [{ name: 'look', inputSchema: { type: 'object' } }] } : reply;
    return Response.json({ jsonrpc: '2.0', id, result });
  });
  let registered;
  const attachments = { async saveImage({ data, mediaType }) {
    assert.equal(data.toString(), 'xr');
    assert.equal(mediaType, 'image/png');
    return { attachmentId: 'frame-1' };
  } };
  const ctx = {
    get: name => name === 'attachments' ? attachments : undefined,
    effect: install => install(),
    tools: { register: tool => { registered = tool; } },
  };
  await hostPlatformTools(ctx, { cerebellumUrl: 'https://fixture.invalid', mcpPath: '/mcp', timeoutMs: 1000,
    toolAllowlist: [], toolDenylist: [] }, { discipline: { record() {} } });
  const result = await registered.execute({}, { signal: new AbortController().signal });
  assert.deepEqual(result.value, value);
  assert.deepEqual(result.images, [{ type: 'image', attachment: { attachmentId: 'frame-1' } }]);
  const blocks = registered.output.render({}, result);
  assert.deepEqual(blocks.map(b => b.type), ['text', 'text', 'image', 'text', 'text', 'text', 'text', 'text']);
  assert.deepEqual(JSON.parse(blocks[0].text), value);
  assert.deepEqual(blocks[2], result.images[0]);
  assert.match(blocks[1].text, /file:\/\/\/captures\/frame\.log/);
  for (const field of ['capture', 'Capture log', 'Frame timings', 'text/plain', '42']) assert(blocks[1].text.includes(field));
  assert.equal(blocks[3].text, 'Frame timestamps use the device clock.');
  assert.match(blocks[4].text, /sensor:\/\/summary.*\nCamera ready/);
  assert.match(blocks[5].text, /binary.*sensor:\/\/raw.*application\/octet-stream.*12/);
  assert.match(blocks[6].text, /Audio.*metadata only.*audio\/wav.*12/);
  assert.match(blocks[7].text, /data:audio\/wav;base64,…/);
  assert(!JSON.stringify(result).includes(binary));
  assert.deepEqual(calls, ['tools/list', 'tools/call']);
  assert.deepEqual(registered.output.render({}, { value: null, images: [] }), [{ type: 'text', text: 'null' }]);
});

test('MCP resource-only errors and unsupported content are visible, including without an attachment store', async () => {
  const failed = await canonicalResult({ isError: true, content: [
    { type: 'resource', resource: { uri: 'mcp://errors/last', text: 'sensor offline' } },
    { type: 'image', mimeType: 'image/png', data: 'eHI=' }, { type: 'future' },
  ] });
  assert.equal(failed.ok, false);
  assert.match(failed.error, /sensor offline/);
  assert.match(failed.error, /attachment store unavailable/);
  assert.match(failed.error, /unsupported MCP content type: future/);
  assert(!JSON.stringify(failed).includes('eHI='));
});
