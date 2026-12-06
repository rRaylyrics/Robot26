import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, resolve, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import { aggregatePayload, payloads, PNG } from '../packages/xr-fast-fly/src/dsh-first-motion/tests/helpers.mjs';
const root = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');
const bin = join(root, 'apps/cli/lib/bin.js');
async function command(args, env, timeout = 45000) {
  const child = spawn(process.execPath, args, { cwd: root, env, stdio: ['ignore', 'pipe', 'pipe'] });
  let output = '', timedOut = false;
  child.stdout.on('data', b => output += b); child.stderr.on('data', b => output += b);
  const timer = setTimeout(() => { timedOut = true; child.kill('SIGTERM'); }, timeout);
  try {
    const [code, signal] = await new Promise((res, rej) => { child.once('error', rej); child.once('exit', (...args) => res(args)); });
    assert.equal(timedOut, false, output); assert.equal(signal, null, output); assert.equal(code, 0, output);
    return output;
  } finally { clearTimeout(timer); }
}
for (const scenario of ['enabled', 'disabled', 'official-client', 'action-only', 'aggregate', 'aggregate-busy', 'replace', 'edit-active', 'review-limit', 'mail', 'feedback', 'observe', 'text-model', 'explicit-budget', 'unconfigured', 'toggle', 'hedge', 'revision-conflict', 'unknown-ack', 'native-error', 'disconnect', 'skill-override', 'skill-alternate', 'skill-missing', 'config-only', 'preset-switched', 'session-mode', 'model-declined', 'workflow-output', 'cancel-before-submit', 'steer-before-submit', 'busy-before-submit', 'read-only', 'read-only-write', 'scene-instruction', 'scene-question', 'greeting', 'user-image', 'no-motion-conflict', 'locale-live']) test(`packed install and real Loader: ${scenario}`, { timeout: 120000 }, async t => {
  const home = await mkdtemp(join(tmpdir(), 'xr-linh-test-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  const writes = [], writeTimes = [];
  const aggregate = ['aggregate', 'aggregate-busy'].includes(scenario);
  const evidenceReads = [], targetedLooks = [];
  let stateReads = 0;
  let runReads = 0, catalogues = 0, beforeLocale, afterLocale;
  const run = { run_id: 'run-test', plan: { running: true, plan: { revision: 1, active: 1,
    steps: [{ goal_id: 'g1', instruction: 'Put the red block in the tray.' }], correction: { episode: null } } },
    runtime: { authority: 'ai', phase: 'running', revision: 2, authority_epoch: 1 } };
  const server = createServer(async (req, res) => {
    const send = value => res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(value));
    if (req.method === 'GET') {
      const path = req.url.split('?')[0];
      if (['/agent-surface', '/state', '/obs', '/cerebellum/system0', '/cerebellum/settings'].includes(path)) evidenceReads.push(path);
      if (path === '/agent-surface') return send(aggregatePayload(payloads()));
      if (req.url === '/locale-switch-before') beforeLocale = catalogues;
      if (req.url === '/locale-switch-after') afterLocale = catalogues;
      if (req.url === '/api/v1/runs/run-test') {
        if (scenario === 'revision-conflict' && ++runReads === 2) run.plan.plan.revision++;
        return send(run);
      }
      const value = payloads()[req.url] ?? { ok: true, version: 'test' };
      if (req.url === '/state' && (scenario === 'aggregate-busy' || (scenario === 'busy-before-submit' && ++stateReads > 1))) value.busy = true;
      return send(value);
    }
    let raw = ''; for await (const b of req) raw += b;
    const body = JSON.parse(raw);
    let result;
    if (body.method === 'tools/list') { catalogues++; result = { tools: ['platform', 'motion', 'look'].map(name => ({ name,
      inputSchema: name === 'look' ? { type: 'object', properties: {} } : { type: 'object', properties: { op: { type: 'string', ...(scenario === 'action-only' && name === 'motion' ? { enum: ['action'] } : {}), ...(aggregate && name === 'platform' ? { enum: ['read', 'run_context', 'snapshot'] } : {}) }, params: { type: 'object' } }, required: ['op'] } })) }; }
    else if (body.method === 'initialize') result = { protocolVersion: '2025-06-18', capabilities: {}, serverInfo: { name: 'fixture', version: '1' } };
    else {
      const { name, arguments: args } = body.params;
      if (name === 'platform' && args.op === 'run_context') result = { content: [{ type: 'text', text: JSON.stringify(run) }] };
      else if (name === 'look') {
        if (args.streams === 'camera_front' && args.what === 'current') targetedLooks.push(args);
        const count = args.what === 'recent' ? 10 : 3;
        result = { content: [{ type: 'text', text: JSON.stringify({ ok: true, sections: { frames: {
          status: { task_id: 'run-test' }, frames: { images: Array.from({ length: count }, (_, i) => ({ frame_id: i, timestamp_unix_ms: i * 1000 })) },
        } } }) }, ...Array.from({ length: count }, () => ({ type: 'image', mimeType: 'image/png', data: PNG }))] };
      } else {
        writes.push(body.params); writeTimes.push(Date.now());
        let value = { ok: true, task_id: 'run-test', started: true };
        if (name === 'platform') {
          const change = args.params.changes[0];
          if (scenario === 'revision-conflict') run.plan.plan.revision++;
          if (change.expected_revision !== run.plan.plan.revision || change.expected_runtime_revision !== run.runtime.revision
            || change.authority_epoch !== run.runtime.authority_epoch || change.step !== run.plan.plan.active) {
            value = { ok: false, error: 'plan_or_authority_changed' };
          } else {
            run.plan.plan.revision++;
            run.plan.plan.steps = [...run.plan.plan.steps.slice(0, change.path === 'plan.edit' ? 0 : 1), ...change.value.instructions.map(instruction => ({ goal_id: 'g2', instruction }))];
            if (scenario === 'unknown-ack') value = {};
          }
        }
        result = scenario === 'native-error' ? { isError: true, content: [{ type: 'text', text: 'native dispatch rejected' }] }
          : { content: [{ type: 'text', text: JSON.stringify(value) }] };
      }
    }
    send({ jsonrpc: '2.0', id: body.id, result });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  const env = { ...process.env, DSH_HOME: home, XR_CEREBELLUM_URL: `http://127.0.0.1:${server.address().port}`,
    XR_TEST_DISCONNECT: scenario === 'disconnect' ? '1' : '0', XR_TEST_HEDGE: scenario === 'hedge' ? '1' : '0', XR_TEST_TOGGLE: scenario === 'toggle' ? '1' : '0', XR_PACK_DIR: join(home, 'dist'), XR_TEST_MAIL: scenario === 'mail' ? '1' : '0', XR_TEST_TEXT_MODEL: scenario === 'text-model' ? '1' : '0', XR_TEST_BUDGET: scenario === 'explicit-budget' ? '1' : '0',
    XR_TEST_RESULT: join(home, 'result.json'), XR_TEST_REPLACE: ['replace', 'edit-active', 'revision-conflict', 'unknown-ack'].includes(scenario) ? '1' : '0' };
  env.XR_EX001_CLIENT_URL = scenario === 'official-client' ? env.XR_CEREBELLUM_URL : '';
  env.XR_EX001_CLIENT_TOKEN = scenario === 'official-client' ? 'fixture-ex001-client-token' : '';
  env.XR_TEST_SWITCH_PRESET = scenario === 'preset-switched' ? '1' : '0';
  env.XR_TEST_WORKSPACE_WRITE = scenario === 'aggregate' ? '1' : '0';
  env.XR_TEST_SESSION_MODE = scenario === 'session-mode' ? '1' : '0';
  env.XR_TEST_LOCALE = scenario === 'locale-live' ? '1' : '0';
  env.XR_TEST_DECLINE = scenario === 'model-declined' ? '1' : '0';
  env.XR_TEST_WORKFLOW = scenario === 'workflow-output' ? '1' : '0';
  env.XR_TEST_CANCEL_STARTUP = scenario === 'cancel-before-submit' ? '1' : '0';
  env.XR_TEST_STEER = scenario === 'steer-before-submit' ? '1' : '0';
  env.XR_TEST_READONLY = ['read-only', 'read-only-write'].includes(scenario) ? '1' : '0';
  env.XR_TEST_INPUT = ({ 'official-client': '把条纹围巾对折，放到同款围巾旁边。', 'scene-instruction': '你看下当前画面是要做什么？你去按要求做了', 'scene-question': '你看看现在的画面能？能做啥', greeting: '你好', 'user-image': '这张图里有什么？' })[scenario] || '';
  env.XR_TEST_NO_MOTION = ['read-only', 'scene-question', 'greeting', 'user-image', 'no-motion-conflict'].includes(scenario) ? '1' : '0';
  env.XR_TEST_USER_IMAGE = scenario === 'user-image' ? '1' : '0';
  env.XR_TEST_CONFLICT = scenario === 'no-motion-conflict' ? '1' : '0';
  env.XR_TEST_REVIEW_LIMIT = scenario === 'review-limit' ? '1' : '0';
  env.XR_TEST_EDIT_ACTIVE = scenario === 'edit-active' ? '1' : '0';
  env.XR_TEST_FEEDBACK = scenario === 'feedback' ? '1' : '0';
  env.XR_TEST_OBSERVE = scenario === 'observe' ? '1' : '0';
  env.XR_TEST_SECOND_TURN = scenario === 'enabled' ? '1' : '0';
  const configuredUrl = env.XR_CEREBELLUM_URL;
  if (['unconfigured', 'config-only'].includes(scenario)) env.XR_CEREBELLUM_URL = '';
  const skillName = scenario === 'skill-alternate' ? 'site-task-rules' : scenario === 'skill-missing' ? 'missing-task-rules' : 'xr-task-instructions';
  env.XR_TEST_SKILL_NAME = skillName;
  if (['skill-override', 'skill-alternate'].includes(scenario)) {
    const directory = join(home, 'skills', skillName);
    await mkdir(directory, { recursive: true });
    await writeFile(join(directory, 'SKILL.md'), `---\nname: ${skillName}\ndescription: Site planning policy\n---\nSITE_TASK_RULES_MARKER: use one complete action per object. Motion instructions in English.`);
  }
  await command([join(root, 'contrib/xr-agent-plugin/install.mjs'), 'xr'], env);
  const patch = join(home, 'profiles/xr/cordis.patch.yml');
  const legacyPermission = scenario === 'enabled' ? '    permissionMode: safe\n' : '';
  await writeFile(patch, `- id: session-title-llm\n  disabled: true\n- id: xr-preset\n  config:\n    taskPlanningSkill: ${skillName}\n${legacyPermission}- id: xr-cerebellum\n  config:\n    cerebellumUrl: ${JSON.stringify(scenario === 'config-only' ? configuredUrl : env.XR_CEREBELLUM_URL)}\n- id: xr-mail\n  config:\n    mailPort: 0\n- id: xr-fast-fly\n  config:\n    enabled: ${scenario !== 'disabled'}\n${scenario === 'hedge' ? '    hedgeEnabled: true\n    hedgeAfterMs: 10\n' : ''}- insert:\n    - id: xr-test-fixture\n      name: ${JSON.stringify(join(root, 'contrib/xr-agent-plugin/tests/fixture.mjs'))}\n`);
  if (scenario === 'observe') await writeFile(patch, (await readFile(patch, 'utf8')) + '\n- id: xr-runtime\n  config:\n    observationIntervalMs: 100\n');
  const log = await command([bin, '--profile', 'xr', '--no-open', '--host', '127.0.0.1', '--port', '0'], env);
  let result;
  try { result = JSON.parse(await readFile(env.XR_TEST_RESULT, 'utf8')); }
  catch (error) { throw new Error(log + '\n' + error); }
  assert.equal(result.error, undefined, result.error || log);
  if (scenario === 'skill-missing') assert.equal(result.taskSkill, undefined);
  else {
    assert.equal(result.taskSkill.name, skillName);
    assert.match(result.taskSkill.content, ['skill-override', 'skill-alternate'].includes(scenario) ? /SITE_TASK_RULES_MARKER/ : /L3 总目标/);
  }
  const errors = result.events.filter(e => e.type === 'turn/end' && e.data.reason.kind === 'error');
  assert.deepEqual(errors, [], JSON.stringify({ errors, log }));
  if (scenario === 'official-client') {
    assert.equal(result.fastFlyState.reason_code, 'ex001_client_mode');
    assert.equal(result.fastFlyState.masterEnabled, false);
    assert.deepEqual(result.platformTools, []);
    assert.deepEqual(result.calls.map(call => call.effort), ['high']);
    const [call] = result.calls;
    assert.equal(call.officialClientPersona, true);
    for (const name of ['ex001_observe', 'ex001_start', 'ex001_status', 'ex001_stop', 'ex001_garments']) assert(call.names.includes(name));
    assert.deepEqual(evidenceReads, []);
    assert.deepEqual(writes, []);
    return;
  }
  if (scenario !== 'unconfigured') assert.deepEqual(result.platformTools, ['platform', 'motion', 'look']);
  if (aggregate) {
    assert.equal(evidenceReads.length, 4);
    assert.equal(evidenceReads[0], '/agent-surface');
    assert.deepEqual(evidenceReads.slice(1, 3).sort(), ['/cerebellum/system0', '/state']);
    assert.equal(evidenceReads[3], '/agent-surface');
    assert.deepEqual(result.calls.map(call => call.effort), ['off', 'high']);
    assert.deepEqual(result.calls.map(call => call.images), [3, 3]);
    assert.equal(writes.filter(w => w.name === 'motion').length, scenario === 'aggregate-busy' ? 0 : 1);
    return;
  }
  if (scenario === 'enabled') {
    assert.equal(evidenceReads.length, 20);
    assert(!evidenceReads.includes('/agent-surface'));
  }
  if (scenario === 'action-only') {
    assert.equal(result.fastFlyState.ready, false);
    assert.equal(result.fastFlyState.reason_code, 'queue_unavailable');
    assert.deepEqual(result.calls.map(call => call.effort), ['high']);
    assert.deepEqual(evidenceReads, []);
    assert.equal(writes.length, 0);
    return;
  }
  if (['read-only', 'read-only-write', 'scene-question', 'greeting', 'user-image', 'no-motion-conflict', 'explicit-budget'].includes(scenario)) {
    if (scenario === 'user-image') assert.equal(result.calls[0].images, 4, 'the fast model retains the user image alongside three machine views');
    assert.equal(writes.length, 0, 'a fast decision must not invent motion, stop or home writes');
    assert.deepEqual(result.calls.map(c => c.effort), ['off', 'high']);
    assert.equal(result.calls[1].hasHandoff, true);
    const handoff = result.fastFlyState.recent.find(e => e.event === 'handoff');
    assert.equal(handoff.submission_attempted, false);
    assert.equal(handoff.kind, ['read-only', 'scene-question', 'greeting', 'user-image', 'no-motion-conflict'].includes(scenario) ? 'no_motion' : 'full_planning');
    return;
  }
  if (scenario === 'workflow-output') {
    assert.equal(writes.length, 0);
    assert.deepEqual(result.calls.map(c => c.effort), ['off', 'high']);
    assert.equal(result.calls[1].hasHandoff, true);
    return;
  }
  if (scenario === 'model-declined') {
    assert.equal(writes.length, 0);
    assert.deepEqual(result.calls.map(c => c.effort), ['off', 'high']);
    assert.doesNotMatch(JSON.stringify(result.fastFlyState.recent), /NEVER_PUBLIC_SCENE_DESCRIPTION/);
    assert.equal(result.fastFlyState.recent.find(e => e.event === 'handoff').fallback_reason, 'model_requested_full_planning');
    return;
  }
  if (['cancel-before-submit', 'steer-before-submit', 'busy-before-submit'].includes(scenario)) {
    assert.equal(writes.length, 0, JSON.stringify({ writes, calls: result.calls, log }));
    if (scenario === 'busy-before-submit') assert.equal(result.fastFlyState.recent.find(e => e.event === 'handoff').submission_attempted, false);
    return;
  }
  if (scenario === 'locale-live') {
    const meta = JSON.parse(await readFile(new URL('../packages/xr-preset/locale/zh.json', import.meta.url), 'utf8'));
    assert.equal(result.localeDescription, meta.meta.description);
    assert.equal(result.languageSwitchPreservedTools, true);
    assert.equal(afterLocale, beforeLocale, 'Language changes must not reinitialize platform tools');
  }
  if (scenario === 'enabled') {
    const handoffs = result.fastFlyState.recent.filter(e => e.event === 'handoff');
    assert.equal(handoffs[0].native_task_id, 'run-test');
    assert.equal(result.events.filter(e => e.type === 'approval/asked').length, 0);
    assert(result.events.some(e => e.sessionId === result.parent && e.type === 'user/message'
      && e.data.metadata?.native_is_error === true && JSON.stringify(e.data.metadata.content).includes('This session is read-only')));
    const [fast, parent, followup, followupParent] = result.calls;
    const queue = structuredClone(writes[0]);
    assert.equal(typeof queue.arguments.params.request_id, 'string');
    delete queue.arguments.params.request_id;
    const recorded = { fast: { tools: fast.names.sort(), effort: fast.effort, fixedInput: fast.fixedInput, images: fast.images },
      queue, beforeParent: writeTimes[0] <= parent.at_ms,
      parent: { effort: parent.effort, skillCopies: parent.skillCopies, hasHandoff: parent.hasHandoff },
      followup: { effort: followup.effort, images: followup.images, decision: handoffs[1].kind,
        status: handoffs[1].status, fallbackReason: handoffs[1].fallback_reason,
        sameParent: followupParent.sessionId === parent.sessionId, skillCopies: followupParent.skillCopies },
      modelSessions: new Set(result.calls.map(c => c.sessionId)).size,
      skillSha256: createHash('sha256').update(result.taskSkill.content).digest('hex') };
    assert.deepEqual(recorded, JSON.parse(await readFile(new URL('./direct-startup.snapshot.json', import.meta.url), 'utf8')));
  }
  if (scenario === 'session-mode') {
    assert.equal(result.disabledSessionExtraStartupCalls, 0);
    assert.equal(result.disabledSessionEnabled, false);
    assert.equal(result.otherSessionEnabled, true);
    assert.equal(writes.filter(w => w.name === 'motion').length, 2);
    return;
  }
  if (['disabled', 'text-model', 'unconfigured', 'skill-missing'].includes(scenario)) {
    assert.equal(writes.length, 0); assert.equal(result.calls.length, 1);
  } else {
    assert.equal(writes.filter(w => w.name === 'motion').length, 1, JSON.stringify({ calls: result.calls, handoff: result.events.filter(e => e.type === "user/message" && e.data.metadata).map(e => e.data.metadata), writes, log }));
    assert.deepEqual(writes[0].arguments.params.plan, ['Put the red block in the tray.']);
    const efforts = ['off', ...(scenario === 'hedge' ? ['off'] : []), 'high',
      ...(scenario === 'enabled' ? ['off', 'high'] : []),
      ...(['replace', 'edit-active', 'review-limit', 'revision-conflict', 'unknown-ack'].includes(scenario) ? ['high', 'high'] : []),
      ...(['mail', 'toggle', 'disconnect'].includes(scenario) ? ['high'] : []),
      ...(scenario === 'feedback' ? ['high', 'high', 'high'] : [])];
    if (scenario === 'observe') {
      assert.equal(result.calls[0].effort, 'off');
      assert(result.calls.slice(1).every(c => c.effort === 'high'));
      const observations = result.calls.filter(c => c.feedback.some(text => text.includes('"event":"observation"')));
      assert(observations.length >= 3);
      assert(observations.every(c => c.images === 3 && c.feedback.filter(text => text.includes('"event":"observation"')).length === 1), 'only the newest three passive camera previews reach each request');
      const recorded = result.events.filter(e => e.type === 'user/message' && e.data.source?.feedbackKind === 'observation');
      assert(recorded.length >= 3, 'the append-origin transcript retains historical evidence');
      assert(recorded.every(e => e.data.source.kind === 'xr-observation'));
      for (const e of recorded) {
        const delivery = JSON.parse(e.data.content[0].text.split('\n')[1]).image_delivery;
        assert.equal(delivery.originals.length, 3);
        assert(delivery.originals.every(row => row.jpeg_quality === 25 && row.file.path && row.preview));
      }
      assert(result.events.some(e => e.type === 'compaction/prune'));
      assert.equal(result.remainingWatches, 0);
    } else assert.deepEqual(result.calls.map(c => c.effort), efforts, JSON.stringify({ calls: result.calls, log }));
    assert.equal(result.calls[0].images, 3);
    if (['skill-override', 'skill-alternate'].includes(scenario)) assert.equal(result.calls[0].overrideSkillInPrompt, true);
    assert.equal(result.calls[1].images, 3);
    assert.equal(writes.filter(w => w.name === 'platform').length, ['replace', 'edit-active', 'revision-conflict', 'unknown-ack'].includes(scenario) ? 1 : 0);
    if (scenario === 'review-limit') {
      assert.equal(targetedLooks.length, 1, 'the second targeted image request is stopped before MCP');
      assert.equal(result.calls.length, 4);
    }
    if (scenario === 'mail') assert.equal(result.mailRecords, 1);
    if (scenario === 'feedback') {
      assert.equal(result.mailRecords, 3);
      assert.equal(result.calls[2].images, 3, 'progress mail carries exactly the current camera views');
      assert.equal(result.calls[3].images, 0, 'previous progress images do not repeat in the alert request');
      assert.equal(result.calls[4].images, 0);
      const progress = JSON.parse(result.calls[2].feedback.find(text => text.includes('"event":"progress"')).split('\n')[1]);
      assert.deepEqual(progress.image_delivery.originals.map(row => row.name), ['current-1.png', 'current-2.png', 'current-3.png']);
      assert.deepEqual(progress.period, { observed_from: 100, observed_at: 110 });
      assert(result.calls[2].feedback.some(text => text.includes('"observed_at":110')));
      assert(result.calls.slice(2).every(call => call.sessionId === result.parent));
      assert.equal(result.calls.filter(call => call.names.includes('robot_full_planning')).length, 1);
    }
    if (['replace', 'edit-active', 'revision-conflict', 'unknown-ack'].includes(scenario)) {
      assert.equal(run.plan.plan.steps[0].instruction, scenario === 'edit-active' ? 'Put the blue block in the tray.' : 'Put the red block in the tray.');
      assert.deepEqual(run.plan.plan.steps.slice(1).map(x => x.instruction), ['revision-conflict', 'edit-active'].includes(scenario) ? [] : ['Put the blue block in the tray.']);
      const change = writes.find(w => w.name === 'platform').arguments.params.changes[0];
      assert.equal(change.path, scenario === 'edit-active' ? 'plan.edit' : 'plan.replace_pending');
      assert.deepEqual([change.expected_revision, change.expected_runtime_revision, change.authority_epoch, change.step], [1, 2, 1, 1]);
    }
  }
});
