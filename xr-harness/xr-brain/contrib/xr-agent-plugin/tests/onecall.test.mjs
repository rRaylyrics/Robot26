import test from 'node:test';
import assert from 'node:assert/strict';
import { classifyTool } from '../packages/xr-agent/src/classify.mjs';
import { hostPlatformTools } from '../packages/xr-agent/src/host.mjs';
import { observationMode, runObserver } from '../packages/xr-agent/src/observe.mjs';

const platform = { name: 'platform', inputSchema: { properties: { op: { enum: ['read', 'snapshot', 'run_context'] } } } };
const look = { name: 'look' };
const pipeline = { name: 'pipeline', inputSchema: { properties: { steps: { items: { properties: {
  tool: { enum: ['platform', 'look', 'rap', 'motion'] },
} } } } } };
const run = { task_id: 'owned', result: { status: 'completed' } };
const picture = data => ({ type: 'image', mimeType: 'image/png', data });
const view = (what, images, active = 'owned', cache = {}) => ({
  what, status: { task_id: active }, frames: { images, cache },
});

function server(t, handle) {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (_url, options) => {
    const { id, method, params } = JSON.parse(options.body);
    calls.push(params);
    const result = await handle(method, params);
    return Response.json({ jsonrpc: '2.0', id, result });
  });
  return calls;
}

function observe(specs, historyFrames = 0) {
  return runObserver('http://fixture/mcp', 500, observationMode(specs))('owned', {
    historyFrames, historySeconds: 8, signal: new AbortController().signal,
  });
}

test('choose supervision routes from discovered grants', () => {
  assert.equal(observationMode([platform, pipeline]), undefined);
  assert.equal(observationMode([{ name: 'platform', inputSchema: { properties: { op: { enum: ['read'] } } } }, look]), undefined);
  assert.deepEqual(observationMode([{ name: 'platform' }, look, pipeline]), { combined: false, pipeline: false });
  assert.deepEqual(observationMode([platform, look, { name: 'pipeline' }]), { combined: true, pipeline: false });
  assert.deepEqual(observationMode([platform, look, pipeline]), { combined: true, pipeline: true });
});

test('current-only supervision reads scene, owned run and pixels once', async t => {
  const calls = server(t, () => ({ content: [picture('current')], structuredContent: { sections: {
    snapshot: { status: { task_id: 'owned' } }, run_context: run, frames: view('current', [{ frame_id: 4 }]),
  } } }));
  const evidence = await observe([platform, look, pipeline]);
  assert.deepEqual(calls, [{ name: 'platform', arguments: { op: 'read', params: {
    sections: 'snapshot,run_context,frames', task_id: 'owned', include_frames: 'inline',
  } } }]);
  assert.equal(evidence.attachments[0].frame_id, 4);
  assert.equal(evidence.attachments[0].name, 'current-1.png');
  assert.equal(evidence.terminal, true);
});

test('history and current views use one native pipeline with independent pixel ranges', async t => {
  const calls = server(t, () => ({ content: [picture('now'), picture('earlier')], structuredContent: { trace: [
    { index: 0, ok: true, output: { sections: { run_context: run } }, image_offset: 0, image_count: 0 },
    { index: 1, ok: true, output: { sections: { frames: view('current', [{ frame_id: 8, image_index: 0 }]) } },
      image_offset: 0, image_count: 1 },
    { index: 2, ok: true, output: { sections: { frames: view('recent', [
      { frame_id: 2, image_block: 'omitted' }, { frame_id: 3, image_index: 1, timestamp_unix_ms: 120 },
    ]) } }, image_offset: 1, image_count: 1 },
  ] } }));
  const evidence = await observe([platform, look, pipeline], 4);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].name, 'pipeline');
  assert.deepEqual(calls[0].arguments.steps[2], { tool: 'look', arguments: {
    what: 'recent', streams: 'camera_front', last_s: 8, fps: 0.5, max_frames: 4, return_images: 'inline',
  } });
  assert.deepEqual(evidence.attachments.map(a => [a.frame_id, a.data]), [[8, 'now'], [3, 'earlier']]);
  assert.equal(evidence.attachments[1].timestamp_unix_ms, 120);
  assert.match(evidence.views[1].missing_reason, /no inline image/);
});

test('an incomplete pipeline reports partial evidence and never probes again in the same tick', async t => {
  const calls = server(t, () => ({ content: [picture('unrelated')], structuredContent: { ok: false, trace: [
    { index: 0, ok: true, output: run }, { index: 1, ok: false, error: 'camera unavailable' },
    { index: 2, ok: true, output: view('recent', [{ image_index: 0 }], 'other'), image_offset: 0, image_count: 1 },
  ] } }));
  const evidence = await observe([platform, look, pipeline], 1);
  assert.equal(calls.length, 1);
  assert.deepEqual(evidence.attachments, []);
  assert.match(evidence.views[0].missing_reason, /camera unavailable/);
  assert.match(evidence.views[1].missing_reason, /owned run/);
});

test('the grouped fallback preserves history and suppresses stale or wrong-run current pixels', async t => {
  let active = 'other', stale = false, taskId = 'owned';
  const calls = server(t, (_method, params) => params.name === 'platform'
    ? { content: [picture('now')], structuredContent: { sections: { run_context: { task_id: taskId },
      snapshot: { status: { task_id: active } }, frames: view('current', [{ frame_id: 8 }], 'owned', { stale }) } } }
    : { content: [picture('before')], structuredContent: view('recent', [{ frame_id: 3 }]) });
  const evidence = await observe([platform, look], 2);
  assert.deepEqual(calls.map(c => c.name), ['platform', 'look']);
  assert.equal(calls[1].arguments.last_s, 8);
  assert.deepEqual(evidence.attachments.map(a => a.frame_id), [3]);
  assert.match(evidence.views[0].missing_reason, /owned run/);
  active = 'owned'; stale = true;
  const expired = await observe([platform, look]);
  assert.deepEqual(expired.attachments, []);
  assert.match(expired.views[0].missing_reason, /stale/);
  taskId = 'other';
  await assert.rejects(observe([platform, look], 2), /owned run/);
  assert.equal(calls.length, 4);
});

test('only explicit read operations bypass write admission', () => {
  for (const op of ['profiles', 'describe', 'status', 'state', 'obs', 'action_status']) {
    assert.equal(classifyTool('rap', { op }), 'read');
  }
  for (const tool of ['platform_read', 'recording_status', 'attachment']) assert.equal(classifyTool(tool), 'read');
  const classifySteps = steps => classifyTool('pipeline', { steps });
  assert.equal(classifySteps([{ op: 'platform_read', sections: 'frames' }, { op: 'look' },
    { tool: 'rap', arguments: { op: 'obs' } }]), 'read');
  for (const steps of [
    [], [{ op: 'platform_write' }], [{ op: 'motion_run' }], [{ tool: 'rap', arguments: { op: 'call' } }],
    [{ tool: 'rap', arguments: { op: '$1.next_op' } }],
    [{ tool: 'platform', arguments: { op: 'control', params: { domain: 'run', operation: 'stop' } } }],
    [{ tool: 'pipeline', arguments: { steps: [] } }], [{ tool: 'look', op: 'motion_run', arguments: {} }],
    [{ tool: 'rap', arguments: { op: 'status', params: '$1' } }],
  ]) assert.equal(classifySteps(steps), 'write');
  for (const args of [{ op: 'status', params: { operation: 'refresh' } }, { op: 'refresh' }, { op: 'dynamic_tools' }]) {
    assert.equal(classifyTool('rap', args), 'write');
  }
  assert.equal(classifyTool('rap_future_device_tool'), 'write');
});

test('pipeline checks the local child filter before dispatch', async t => {
  const calls = server(t, method => method === 'tools/list' ? { tools: [platform, look, pipeline, { name: 'rap' }] }
    : { content: [{ type: 'text', text: '{"ok":true}' }] });
  const registered = new Map(), disposers = [];
  const ctx = { effect(fn) { disposers.push(fn()); }, get() {}, tools: {
    register(tool) { registered.set(tool.name, tool); return () => registered.delete(tool.name); },
  } };
  await hostPlatformTools(ctx, { cerebellumUrl: 'http://fixture', mcpPath: '/mcp', timeoutMs: 500,
    toolAllowlist: [], toolDenylist: ['rap', 'platform'] }, {
    discipline: { writeRefusal() {}, record() {} },
  });
  t.after(() => disposers.reverse().forEach(dispose => dispose?.()));
  const exec = { signal: new AbortController().signal };
  for (const step of [{ tool: 'rap', arguments: { op: 'status' } }, { op: 'platform_read' }]) {
    await assert.rejects(registered.get('pipeline').execute({ steps: [step] }, exec), /disabled/);
  }
  assert.equal(calls.length, 1);
  await registered.get('pipeline').execute({ steps: [{ tool: 'look', arguments: {} }] }, exec);
  assert.equal(calls.length, 2);
});

for (const filter of ['allow', 'deny']) test(`legacy named grants apply inside pipeline with the ${filter} list`, async t => {
  const calls = server(t, method => method === 'tools/list' ? { tools: [
    { name: 'pipeline' }, { name: 'platform_read' }, { name: 'platform_write' },
  ] } : { content: [{ type: 'text', text: '{"ok":true}' }] });
  const registered = new Map(), disposers = [];
  const ctx = { effect(fn) { disposers.push(fn()); }, get() {}, tools: {
    register(tool) { registered.set(tool.name, tool); return () => registered.delete(tool.name); },
  } };
  await hostPlatformTools(ctx, { cerebellumUrl: 'http://fixture', mcpPath: '/mcp', timeoutMs: 500,
    toolAllowlist: filter === 'allow' ? ['pipeline', 'platform_read'] : [],
    toolDenylist: filter === 'deny' ? ['platform_write'] : [],
  }, { discipline: { writeRefusal() {}, record() {} } });
  t.after(() => disposers.reverse().forEach(dispose => dispose?.()));
  const exec = { signal: new AbortController().signal };
  const tool = registered.get('pipeline');
  await assert.rejects(tool.execute({ steps: [{ op: 'platform_write' }] }, exec), /platform_write is disabled/);
  assert.equal(calls.length, 1);
  await tool.execute({ steps: [{ op: 'platform_read' }] }, exec);
  await registered.get('platform_read').execute({}, exec);
  assert.equal(calls.length, 3);
});


test('recordings are linked to the executing Brain session, including pipeline steps', async t => {
  const calls = server(t, method => method === 'tools/list' ? { tools: [platform, pipeline] }
    : { structuredContent: { ok: true } });
  const registered = new Map(), disposers = [];
  const ctx = { effect(fn) { disposers.push(fn()); }, get(name) {
    if (name === 'approval') return { request: async () => 'allowed-once' };
  }, tools: {
    register(tool) { registered.set(tool.name, tool); return () => registered.delete(tool.name); },
  } };
  await hostPlatformTools(ctx, { cerebellumUrl: 'http://fixture', mcpPath: '/mcp', timeoutMs: 500,
    toolAllowlist: [], toolDenylist: [] }, {
    discipline: { writeRefusal() {}, record() {} },
  });
  t.after(() => disposers.reverse().forEach(dispose => dispose?.()));
  const exec = { signal: new AbortController().signal, agent: { session: { id: 'brain-active' } } };
  const args = { op: 'recording_start', params: { recording_mode: 'log' } };
  await registered.get('platform').execute(args, exec);
  await registered.get('pipeline').execute({ steps: [{ tool: 'platform', arguments: args }] }, exec);
  assert.deepEqual(calls[1]._meta, { 'xr/brain_session_id': 'brain-active' });
  assert.deepEqual(calls[2]._meta, calls[1]._meta);
  assert.deepEqual(calls[1].arguments, args);
});
