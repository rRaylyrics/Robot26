import { test } from 'node:test';
import assert from 'node:assert/strict';
import { apply, collectRobotContext, contextMessage, resolveConfig } from '../index.mjs';
import { aggregatePayload, attachmentStore, configuration, fakePlatform } from './helpers.mjs';
import { startupDenial } from '../startup.mjs';

test('uses the execution profile when legacy selection differs; canonical arm actions remain visible', async t => {
  const fake = await fakePlatform(); t.after(fake.close);
  const device = fake.values['/cerebellum/system0'];
  device.execution = 'executor-linh';
  device.execution_profile = structuredClone(device.selected_profile);
  device.execution_profile.robot_description.runtime_id = 'desktop1-133-linh';
  device.execution_profile.robot_description.rap_capabilities[0].instance_id = 'arm1';
  device.slave.system0 = device.execution;
  const config = resolveConfig(configuration(fake.url));
  const result = await collectRobotContext(config, { attachments: attachmentStore() });
  assert.equal(result.bundle.device.id, 'executor-linh');
  assert.equal(result.bundle.device.runtime_id, 'desktop1-133-linh');
  assert.equal(result.bundle.device.actions[0].instance, 'arm1');
  assert.equal(startupDenial(fake.values['/state'], device, 'executor-linh', config), undefined);
  device.execution = null;
  assert.equal(startupDenial(fake.values['/state'], device, 'executor-linh', config), 'device changed or unavailable');
});

test('collects all four sources concurrently with GET and never sends actions', async t => {
  const waiting = [];
  const fake = await fakePlatform((req, res, values) => {
    waiting.push(() => res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(values[req.url])));
    if (waiting.length === 4) waiting.forEach(send => send());
    return true;
  });
  t.after(fake.close);
  const config = resolveConfig(configuration(fake.url));
  const attachments = attachmentStore();
  const result = await collectRobotContext(config, { attachments });
  assert.equal(fake.requests.length, 4);
  assert(fake.requests.every(x => x.method === 'GET'));
  assert.deepEqual(result.bundle.issues, []);
  assert.equal(attachments.saved.length, 3);
  assert.equal(result.bundle.settings.watcher_scheme, 'human');
  assert(!JSON.stringify(result.bundle).includes('NEVER_INCLUDE_THIS'));
  const message = contextMessage(result, config);
  assert.equal(message.source.kind, 'xr-first-motion');
  assert.equal(message.content.filter(x => x.type === 'image').length, 3);
  assert(Object.isFrozen(message));
  assert(!JSON.stringify(message).includes('iVBOR'));
  assert.equal(JSON.parse(message.content[0].text.split('\n')[1]).snapshot_id, result.bundle.snapshot_id);
});

test('reports stale state and missing camera without reusing previous evidence', async t => {
  const fake = await fakePlatform(); t.after(fake.close);
  fake.values['/state'].robot.timestamp_unix_ms -= 10_000;
  fake.values['/obs'].images.pop();
  const result = await collectRobotContext(resolveConfig(configuration(fake.url)), { attachments: attachmentStore() });
  assert(result.bundle.issues.includes('robot_state_not_fresh'));
  assert(result.bundle.issues.includes('frame_not_fresh:camera_right'));
  assert.equal(result.frames.filter(x => x.attachment).length, 2);
});

test('contains an endpoint failure and keeps it explicit in the same snapshot', async t => {
  const fake = await fakePlatform((req, res) => {
    if (req.url !== '/state') return false;
    res.writeHead(503).end('SECRET server detail'); return true;
  }); t.after(fake.close);
  const result = await collectRobotContext(resolveConfig(configuration(fake.url)), { attachments: attachmentStore() });
  assert(result.bundle.issues.includes('state:HTTP 503'));
  assert.equal(result.bundle.platform.busy, null);
  assert(!JSON.stringify(result).includes('SECRET'));
});

test('bounds a stalled endpoint while preserving the other sources', async t => {
  const fake = await fakePlatform((req) => req.url === '/state'); t.after(fake.close);
  const config = resolveConfig({ ...configuration(fake.url), timeoutMs: 100 });
  const result = await collectRobotContext(config, { attachments: attachmentStore() });
  assert(result.bundle.issues.includes('state:cancelled_or_timed_out'));
  assert(result.bundle.collection_ms < 1000);
});

test('cancellation does not admit an incomplete result', async t => {
  const fake = await fakePlatform(() => true); t.after(fake.close);
  const controller = new AbortController();
  const operation = collectRobotContext(resolveConfig(configuration(fake.url)), {
    attachments: attachmentStore(), signal: controller.signal,
  });
  controller.abort();
  await assert.rejects(operation, { name: 'AbortError' });
});

test('rejects oversized wire responses and attachment failures remain visible', async t => {
  const fake = await fakePlatform(); t.after(fake.close);
  fake.values['/state'].padding = 'x'.repeat(30000);
  const config = resolveConfig({ ...configuration(fake.url), maxResponseBytes: 10000 });
  const result = await collectRobotContext(config, { attachments: { saveImage: () => Promise.reject(new Error('disk failure')) } });
  assert(result.bundle.issues.includes('state:response exceeds configured byte limit'));
  assert.equal(result.bundle.issues.filter(x => x.startsWith('attachment_unavailable:')).length, 3);
});

test('rejects incomplete or credential-bearing deployment configuration', () => {
  assert.throws(() => resolveConfig({}), /URL/);
  assert.throws(() => resolveConfig({ ...configuration('http://user:password@localhost'), timeoutMs: 1 }), /credentials/);
  assert.throws(() => resolveConfig({ ...configuration('http://localhost'), timeoutMs: 0 }), /timeoutMs/);
  assert.throws(() => resolveConfig({ ...configuration('http://localhost'), cameraLabels: {} }), /camera label/);
});

test('bounds all emitted text together while preserving valid JSON and critical state', async t => {
  const fake = await fakePlatform(); t.after(fake.close);
  const config = resolveConfig({ ...configuration(fake.url), maxTextBytes: 4096,
    sceneRules: Array(16).fill('长'.repeat(256)) });
  const result = await collectRobotContext(config, { attachments: attachmentStore() });
  const message = contextMessage(result, config);
  const bytes = message.content.filter(x => x.type === 'text').reduce((n, x) => n + Buffer.byteLength(x.text), 0);
  assert(bytes <= config.maxTextBytes);
  const payload = JSON.parse(message.content[0].text.split('\n')[1]);
  assert(payload.issues.includes('context_details_omitted_for_byte_limit'));
  assert.equal(payload.robot.left.gripper, .3);
});

test('pre-step injects once for new user input, skips other presets and tool followups, and disposes', async t => {
  const fake = await fakePlatform(); t.after(fake.close);
  let listener;
  const cleanups = [];
  const attachments = attachmentStore();
  const ctx = { get: name => name === "attachments" ? attachments : undefined, logger: { info() {} },
    systemPrompt: { section: () => () => {} },
    effect: factory => { cleanups.push(factory()); },
    on: (event, callback) => { assert.equal(event, 'agent/pre-step'); listener = callback; } };
  apply(ctx, configuration(fake.url));
  const agent = { session: { header: { agentPreset: 'xr-agent' } } };
  const signal = new AbortController().signal;
  const user = { source: { kind: 'user' }, content: [{ type: 'text', text: '查看现场，不要运动' }] };
  const decision = { kind: 'enter', startsRequestSeries: true, messages: [user] };
  const result = await listener({ agent, signal }, async () => decision);
  assert.equal(result.messages.length, 2);
  assert.equal(result.startsRequestSeries, true);
  assert.equal(fake.requests.length, 4);
  const following = { kind: 'enter', messages: [] };
  assert.equal(await listener({ agent, signal }, async () => following), following);
  const coding = { session: { header: { agentPreset: 'standard' } } };
  assert.equal(await listener({ agent: coding, signal }, async () => decision), decision);
  assert.equal(fake.requests.length, 4);
  const modelRequest = { ...decision, messages: [{ ...user,
    content: [{ type: 'text', text: '注册新的 VLA 地址并用它拿起杯子' }] }] };
  assert.equal(await listener({ agent, signal }, async () => modelRequest), modelRequest);
  assert.equal(fake.requests.length, 4);
  for (const cleanup of cleanups.reverse()) await cleanup();
  assert.equal(await listener({ agent, signal }, async () => decision), decision);
});

test('one aggregate GET carries identical device contracts, state, revision and source pixels', async t => {
  const path = '/agent-surface?sections=robot,frames,registries,settings&include_frames=inline';
  const fake = await fakePlatform((req, res, values) => {
    if (req.url !== path) return false;
    res.writeHead(200).end(JSON.stringify(aggregatePayload(values))); return true;
  }); t.after(fake.close);
  const config = resolveConfig(configuration(fake.url)), single = attachmentStore(), legacy = attachmentStore();
  const grouped = await collectRobotContext(config, { attachments: single, aggregate: true });
  assert.deepEqual(fake.requests, [{ method: 'GET', path }]);
  const individual = await collectRobotContext(config, { attachments: legacy });
  assert.equal(fake.requests.length, 5);
  assert.deepEqual(grouped.bundle.issues, []);
  for (const key of ['device', 'settings', 'platform']) assert.deepEqual(grouped.bundle[key], individual.bundle[key]);
  assert.equal(grouped.bundle.settings.revision, 3);
  assert.deepEqual(grouped.bundle.robot.left, individual.bundle.robot.left);
  assert.deepEqual(grouped.frames.map(f => [f.stream_id, f.timestamp_unix_ms]), individual.frames.map(f => [f.stream_id, f.timestamp_unix_ms]));
  assert.deepEqual(single.saved, legacy.saved);
  assert(!JSON.stringify(grouped).includes('NEVER_INCLUDE_THIS'));
});

test('partial, stale and over-budget aggregate sources stay visible and never fan out', async t => {
  let envelope;
  const fake = await fakePlatform((_req, res) => {
    res.writeHead(200).end(JSON.stringify(envelope)); return true;
  }); t.after(fake.close);
  const config = resolveConfig(configuration(fake.url));
  envelope = aggregatePayload(fake.values);
  envelope.sections.settings = { ok: false, error: 'private service response' };
  envelope.sections.registries = { truncated: true };
  envelope.sections.frames.frames = { degraded: 'size limit', cache: { stale: true }, frames: [
    { stream_id: 'camera_front', frame_id: 12, timestamp_unix_ms: Date.now() },
  ] };
  const partial = await collectRobotContext(config, { attachments: attachmentStore(), aggregate: true });
  for (const issue of ['settings:section_failed', 'device:section_truncated', 'observation_cache_stale', 'observation_pixels_omitted'])
    assert(partial.bundle.issues.includes(issue), issue);
  assert.equal(partial.bundle.platform.busy, false);
  assert.equal(partial.frames[0].frame_id, 12); assert.equal(partial.frames[0].attachment, null);
  assert(!JSON.stringify(partial).includes('private service response'));
  envelope = { padding: 'x'.repeat(8192) };
  const oversize = await collectRobotContext({ ...config, maxResponseBytes: 4096 }, { attachments: attachmentStore(), aggregate: true });
  for (const source of ['state', 'observation', 'device', 'settings']) {
    assert(oversize.bundle.issues.includes(source + ':response exceeds configured byte limit'));
  }
  assert.equal(fake.requests.length, 2);
});
