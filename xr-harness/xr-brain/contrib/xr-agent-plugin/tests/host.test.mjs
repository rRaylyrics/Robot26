import test from 'node:test';
import assert from 'node:assert/strict';
import { AsyncLocalStorage } from 'node:async_hooks';
import { createServer } from 'node:http';
import { hostPlatformTools, canonicalResult } from '../packages/xr-agent/src/host.mjs';
import { classifyTool } from '../packages/xr-agent/src/classify.mjs';
import { WriteDiscipline } from '../packages/xr-agent/src/discipline.mjs';
import { MailInbox } from '../packages/xr-agent/src/inbox.mjs';

test('v2 umbrella operations classify reads and stop individually; unknown operations require admission', () => {
  assert.equal(classifyTool('platform', { op: 'snapshot' }), 'read');
  assert.equal(classifyTool('platform', { op: 'write' }), 'write');
  assert.equal(classifyTool('platform', { op: 'control', params: { domain: 'run', operation: 'stop' } }), 'safety');
  assert.equal(classifyTool('platform', { op: 'control', params: { domain: 'ops', operation: 'stop' } }), 'write');
  assert.equal(classifyTool('future_tool'), 'write');
});

test('MCP errors remain failures and images become durable attachments', async () => {
  const failure = await canonicalResult({ isError: true, content: [{ type: 'text', text: '{"ok":true}' }] });
  assert.equal(failure.ok, false);
  const saved = [];
  const result = await canonicalResult({ content: [{ type: 'text', text: '{"ok":true}' }, { type: 'image', mimeType: 'image/png', data: 'YWJj' }] },
    { async saveImage(image) { saved.push(image); return { attachmentId: 'image-test' }; } });
  assert.equal(result.images[0].attachment.attachmentId, 'image-test');
  assert.equal(saved[0].data.toString(), 'abc');
});

test('XR writes follow the live permission of the calling session and safety bypasses cooldown', async t => {
  const remoteCalls = [], tools = new Map(), disposers = [];
  const server = createServer(async (req, res) => {
    let body = ''; for await (const b of req) body += b;
    const call = JSON.parse(body);
    const result = call.method === 'tools/list' ? { tools: ['platform', 'motion'].map(name => ({ name,
      inputSchema: { type: 'object', properties: { op: { type: 'string' }, params: { type: 'object' } } } })) }
      : (remoteCalls.push(call.params), { content: [{ type: 'text', text: '{"ok":true}' }] });
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  let endpoint = `http://127.0.0.1:${server.address().port}/mcp`;
  const session = { preset: 'workspace-write' };
  const presets = {
    current: session => session.preset,
    resolve: name => ({ sandbox: name, approval: 'never' }),
  };
  let approval;
  const ctx = { effect(fn) { const dispose = fn(); disposers.push(dispose); return dispose; },
    get(name) {
      if (name === 'xrCerebellum') return { effectiveMcpUrl: () => endpoint };
      if (name === 'permissionPresets') return presets;
      if (name === 'approval') return approval;
    },
    tools: { register(tool) { assert.equal(Array.isArray(tool), false); tools.set(tool.name, tool); return () => tools.delete(tool.name); } } };
  const runtime = { discipline: new WriteDiscipline(1), own() {}, fastFlyStartup: new AsyncLocalStorage() };
  await hostPlatformTools(ctx, { toolAllowlist: [], toolDenylist: [], timeoutMs: 2000 }, runtime);
  const exec = { signal: new AbortController().signal, agent: { session }, callId: 'call-test' };
  const move = { op: 'run', params: { mode: 'queue' } };
  await tools.get('platform').execute({ op: 'snapshot' }, exec);
  await assert.rejects(tools.get('motion').execute(move, exec), /approval channel/);
  let asked = 0;
  approval = { request: async () => { asked++; return 'rejected'; } };
  await assert.rejects(tools.get('motion').execute(move, exec), /not approved/);
  assert.equal(remoteCalls.length, 1);
  session.preset = 'danger-full-access';
  await tools.get('motion').execute(move, exec);
  assert.equal(asked, 1);
  assert.equal(remoteCalls.length, 2);
  const anotherAgent = { session: { preset: 'workspace-write' } };
  await assert.rejects(tools.get('motion').execute(move, { ...exec, agent: anotherAgent }), /not approved/);
  assert.equal(asked, 2);
  assert.equal(remoteCalls.length, 2);

  session.preset = 'workspace-write';
  approval = { request: async () => { session.preset = 'read-only'; return 'allowed-once'; } };
  await assert.rejects(tools.get('motion').execute(move, exec), /read-only/);
  approval = { request: async () => { assert.fail('Read-only writes cannot ask for approval'); } };
  await assert.rejects(tools.get('motion').execute(move, exec), /read-only/);
  assert.equal(remoteCalls.length, 2);
  session.preset = 'workspace-write';
  approval = { request: async () => 'allowed-once' };
  await tools.get('motion').execute(move, exec);
  assert.equal(remoteCalls.length, 3);

  approval = { request: async () => { asked++; return 'rejected'; } };
  const startup = fn => runtime.fastFlyStartup.run({ session, callId: exec.callId }, fn);
  await startup(() => tools.get('motion').execute(move, exec));
  assert.equal(asked, 2);
  await assert.rejects(tools.get('motion').execute(move, exec), /not approved/);
  await assert.rejects(startup(() => tools.get('motion').execute(move, { ...exec, callId: 'another-call' })), /not approved/);
  await assert.rejects(startup(() => tools.get('motion').execute(move, { ...exec, agent: anotherAgent })), /not approved/);
  await assert.rejects(startup(() => tools.get('platform').execute({ op: 'write' }, exec)), /not approved/);
  session.preset = 'auto';
  await assert.rejects(startup(() => tools.get('motion').execute(move, exec)), /not approved/);
  session.preset = 'read-only';
  await assert.rejects(startup(() => tools.get('motion').execute(move, exec)), /read-only/);
  assert.equal(asked, 7);
  assert.equal(remoteCalls.length, 4);

  runtime.discipline.record('write', false);
  session.preset = 'read-only';
  await tools.get('platform').execute({ op: 'control', params: { domain: 'run', operation: 'stop' } }, exec);
  assert.equal(remoteCalls.length, 5);
  endpoint += '-changed';
  await assert.rejects(tools.get('platform').execute({ op: 'snapshot' }, exec), /platform changed/);
  for (const dispose of disposers.reverse()) await dispose?.();
  assert.equal(tools.size, 0);
});

test('mail transport accepts standalone envelopes, reports bind conflicts and releases its port', async t => {
  const inbox = new MailInbox(), received = [];
  t.after(() => inbox.dispose());
  const port = await inbox.ensureListening(0, '127.0.0.1');
  inbox.bind({ onMail: value => received.push(value) });
  const url = `http://127.0.0.1:${port}/mail`;
  const response = await fetch(url, { method: 'POST', body: JSON.stringify({ message_id: 'm1', event: 'task_result', from: 'fixture', to: '' }) });
  assert.equal(response.status, 200); assert.equal(received.length, 1);
  const conflict = new MailInbox();
  await assert.rejects(conflict.ensureListening(port, '127.0.0.1'), /EADDRINUSE/);
  await conflict.dispose();
  await inbox.dispose();
  const replacement = new MailInbox();
  t.after(() => replacement.dispose());
  assert.equal(await replacement.ensureListening(port, '127.0.0.1'), port);
});
