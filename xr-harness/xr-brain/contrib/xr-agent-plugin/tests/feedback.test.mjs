import test from 'node:test';
import assert from 'node:assert/strict';
import { setTimeout as delay } from 'node:timers/promises';
import { ExecutionFeedback, feedbackContent } from '../packages/xr-agent/src/feedback.mjs';
import { runObserver } from '../packages/xr-agent/src/observe.mjs';
import { createServer } from 'node:http';
import { PNG } from '../packages/xr-fast-fly/src/dsh-first-motion/tests/helpers.mjs';

function brain() {
  const messages = [], pending = [];
  return { messages, status: 'running', inbox: { nextStep: pending, remove(id) {
    const index = pending.findIndex(m => m.id === id); if (index >= 0) pending.splice(index, 1);
  }, replace(id, message) {
    const index = pending.findIndex(m => m.id === id); if (index < 0) return false;
    pending[index] = message; return true;
  } }, steer(message) { messages.push(message); pending.push(message); } };
}
const mail = (id, event = 'progress', extra = {}) => ({ message_id: id, event, from: 'fixture', in_reply_to: 'run-a', ...extra });
const settle = async f => { await Promise.all(f.chains.values()); };

test('mid mail wakes the owner at the nearest step, deduplicates and preserves user steering and alerts', async () => {
  const f = new ExecutionFeedback(), agent = brain(); f.own('run-a', agent);
  agent.inbox.nextStep.push({ id: 'user', source: { kind: 'user' }, content: [] });
  f.deliver(mail('m1')); await settle(f);
  f.deliver(mail('m1')); await settle(f);
  assert.equal(agent.messages.length, 1);
  f.deliver(mail('m2')); await settle(f);
  assert.equal(agent.messages.length, 1, 'replace only unconsumed progress');
  f.deliver(mail('a1', 'monitor_alert')); await settle(f);
  f.deliver(mail('done', 'task_result')); await settle(f);
  assert.equal(agent.inbox.nextStep.length, 4);
  assert.equal(agent.inbox.nextStep[0].id, 'user');
  assert.match(agent.inbox.nextStep[1].content[0].text, /m2/);
  agent.status = 'idle';
  f.deliver(mail('idle-again')); await settle(f);
  assert.equal(agent.messages.length, 4, 'parked steering must still wake an idle brain');
  assert.equal(agent.inbox.nextStep.length, 4);
  await f.dispose();
});

test('periodic observations have their own source and cannot replace unread mail', async t => {
  const f = new ExecutionFeedback(), a = brain();
  t.after(() => f.dispose());
  f.own('run-a', a);
  const observe = id => f.wake(a, mail(id, 'observation'));
  await observe('initial-scene');
  assert.equal(a.inbox.nextStep[0].source.kind, 'xr-observation');
  f.deliver(mail('period-report', 'progress', {
    summary: 'observed movement', period: { observed_from: 10, observed_at: 20 },
  }));
  // An observation can arrive while the report is queued, or after it has
  // been staged for model admission. Both paths must preserve the report.
  await observe('concurrent-scene');
  await observe('next-tick');
  assert.equal(a.inbox.nextStep.length, 1);
  const report = a.inbox.nextStep.shift();
  assert.equal(report.source.kind, 'xr-mail');
  const body = JSON.parse(report.content[0].text.split('\n')[1]);
  assert.equal(body.message_id, 'period-report');
  assert.deepEqual(body.period, { observed_from: 10, observed_at: 20 });
  await observe('after-consumption');
  assert.equal(a.inbox.nextStep[0].source.kind, 'xr-observation');
});

test('early progress and terminal mail wait for exact run ownership; unrelated mail cannot wake', async () => {
  const f = new ExecutionFeedback(), a = brain(), b = brain();
  f.own('run-b', b); f.deliver(mail('early')); f.deliver(mail('early-result', 'task_result'));
  f.deliver(mail('unrelated', 'chat', { in_reply_to: 'run-b' }));
  f.own('run-a', a); await settle(f);
  assert.equal(a.messages.length, 2); assert.equal(b.messages.length, 0);
  f.watch('run-a', a, () => assert.fail('terminal before ACK must prevent a timer'));
  assert.equal(f.watches.size, 0); await f.dispose();
});

test('mail images become durable image blocks with timestamps, never base64 prompt text', async () => {
  const saved = [];
  const content = await feedbackContent(mail('pixels', 'progress', { period: { observed_from: 12, observed_at: 22 },
    attachments: [{ name: 'history.jpg', type: 'image/png', data: PNG, size: 84 }] }), {
    async saveImage(image) { saved.push(image); return { attachmentId: 'durable-image' }; },
  });
  assert.equal(content[1].attachment.attachmentId, 'durable-image');
  assert.equal(saved[0].data.toString('base64'), PNG);
  assert.match(content[0].text, /observed_from.*12/); assert(!content[0].text.includes(PNG));
  const omitted = await feedbackContent(mail('no-service', 'progress', { attachments: [{ type: 'image/png', data: PNG }] }));
  assert.match(omitted[0].text, /attachment_service_unavailable/);
  assert.match((await feedbackContent(mail('bad', 'progress', { attachments: [{ type: 'image/jpeg', data: 'garbage' }] })))[0].text, /invalid_image_encoding/);
});

test('busy attachment storage coalesces bursts before allocating more work', async () => {
  let release, saves = 0;
  const blocked = new Promise(resolve => { release = resolve; });
  const f = new ExecutionFeedback({ attachments: { async saveImage() { saves++; await blocked; return { attachmentId: 'p' }; } } });
  const a = brain(); f.own('run-a', a);
  f.wake(a, mail('first', 'observation', { attachments: [{ type: 'image/png', data: PNG }] }));
  await delay(0);
  for (let i = 0; i < 500; i++) f.deliver(mail(`burst-${i}`));
  f.wake(a, mail('after-burst-scene', 'observation'));
  assert.equal(f.queues.get(a).size, 1);
  release(); await settle(f);
  assert.equal(saves, 1); assert.match(a.inbox.nextStep[0].content[0].text, /burst-499/);
  await f.dispose();
});

test('observation lives past the initial turn; terminal, endpoint teardown and disposal stop it', async () => {
  const f = new ExecutionFeedback({ intervalMs: 100 }), a = brain();
  let calls = 0, active = 0, peak = 0;
  const observe = async (_id, options) => { calls++; peak = Math.max(peak, ++active); assert.equal(options.historyFrames, 10);
    await delay(25); active--; return { terminal: false, summary: 'still executing' }; };
  const controller = new AbortController(); f.watch('run-a', a, observe, controller.signal);
  await delay(280); assert(calls >= 2); assert.equal(peak, 1); assert(a.messages.length > 0);
  f.deliver(mail('done', 'task_result')); const count = calls; await delay(150);
  assert.equal(calls, count); assert.equal(f.watches.size, 0);
  f.watch('run-b', a, observe, controller.signal); controller.abort(); assert.equal(f.watches.size, 0);
  f.watch('run-c', a, observe); f.forget(a); assert.equal(f.watches.size, 0);
  await f.dispose();
});

test('native observation reads exact run, ten historical front frames and current views without writes', async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let text = ''; for await (const b of req) text += b;
    const rpc = JSON.parse(text), { name, arguments: args } = rpc.params; calls.push({ name, args });
    const count = args.what === 'recent' ? 10 : 3;
    const data = name === 'platform' ? { ok: true, sections: { run_context: { task_id: 'run-a', state: { status: 'running' } } } }
      : { ok: true, sections: { frames: { status: { task_id: 'run-a' }, frames: { images:
        Array.from({ length: count }, (_, i) => ({ frame_id: i, timestamp_unix_ms: i * 1000 })) } } } };
    const content = [{ type: 'text', text: JSON.stringify(data) }, ...(name === 'look'
      ? Array.from({ length: count }, () => ({ type: 'image', mimeType: 'image/png', data: PNG })) : [])];
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ jsonrpc: '2.0', id: rpc.id, result: { content } }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  const value = await runObserver(`http://127.0.0.1:${server.address().port}/mcp`, 2000)('run-a', {
    signal: new AbortController().signal, historyFrames: 10, historySeconds: 10 });
  assert.deepEqual(calls.map(c => c.name), ['platform', 'look', 'look']);
  assert.equal(calls[0].args.params.task_id, 'run-a');
  assert.equal(calls[2].args.max_frames, 10); assert.equal(calls[2].args.streams, 'camera_front');
  assert.equal(value.attachments.length, 13); assert.equal(value.attachments[12].timestamp_unix_ms, 9000);
});

test('read failures stay visible and supervision recovers; polled terminal stops without terminal mail', async () => {
  const a = brain(), f = new ExecutionFeedback({ intervalMs: 100 });
  let reads = 0;
  f.watch('run-a', a, async () => {
    if (++reads === 1) throw new Error('cache unavailable');
    return { terminal: true, run_context: { state: { status: 'terminated' } } };
  });
  await delay(130);
  assert.match(a.inbox.nextStep[0].content[0].text, /cache unavailable/);
  await delay(150);
  assert.equal(reads, 2); assert.equal(f.watches.size, 0);
  await f.dispose();
});
