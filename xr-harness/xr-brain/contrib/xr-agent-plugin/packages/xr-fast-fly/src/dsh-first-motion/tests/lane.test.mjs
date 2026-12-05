import { test } from 'node:test';
import assert from 'node:assert/strict';
import { AsyncLocalStorage } from 'node:async_hooks';
import { startupHistory, resolveLaneConfig, openingPrompt, motionRequestDenial } from '../lane.mjs';
import { apply } from '../index.mjs';
import { attachmentStore, configuration, fakePlatform, payloads } from './helpers.mjs';

export const laneTuning = { provider: 'nice', model: 'flash', reasoningEffort: 'low',
  timeoutMs: 30000, maxTokens: 2048, maxHumanBytes: 16384,
  maxAssistantBytes: 4096, maxContextBytes: 32768,
  maxMemoryBytes: 24576,
  maxTaskCharacters:512, maxPlanSteps: 8, maxPlanBytes: 16384, maxStepCharacters: 200,
  hedgeEnabled: true, hedgeAfterMs: 2000 };

test('startup retains all human constraints and last assistant text, omits reasoning and old image/tool payloads', () => {
  const old = [
    { type: 'user/message', data: { id: '1', source: { kind: 'user' }, content: [{ type: 'text', text: '不要移动花瓶。' }] } },
    { type: 'tool/result', data: { content: 'x'.repeat(200000) } },
    { type: 'assistant/message', data: { message: { content: [{ type: 'reasoning', text: 'private-chain' }, { type: 'text', text: '瓶子仍在左侧。' }] } } },
  ];
  const current = [{ id: '2', source: { kind: 'user' }, content: [{ type: 'text', text: '把紫色袋子放到碗左边。' }] }];
  const r = startupHistory({ session: { snapshotEvents: () => old } }, current, laneTuning);
  assert.equal(r.data.prior_human_messages[0].text, '不要移动花瓶。');
  assert.equal(r.data.latest_assistant_reply, '瓶子仍在左侧。');
  assert(!JSON.stringify(r).includes('private-chain'));
  assert(JSON.stringify(r).length < 500);
});

test('oversized human constraints or assistant context delegates without silently truncating', () => {
  const agent = { session: { snapshotEvents: () => [] } };
  const current = [{ id: '1', source: { kind: 'user' }, content: [{ type: 'text', text: '约束'.repeat(10000) }] }];
  assert.match(startupHistory(agent, current, laneTuning).reason, /human_constraints/);
  const a = { session: { snapshotEvents: () => [{ type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'x'.repeat(5000) }] } } }] } };
  assert.match(startupHistory(a, [], laneTuning).reason, /assistant_context/);
});

test('a current input already recorded in the journal is excluded from prior constraints', () => {
  const source = { kind: 'user' };
  const prior = { id: 'prior', source, content: [{ type: 'text', text: 'Keep the vase in place.' }] };
  const current = { id: 'current', source, content: [{ type: 'text', text: 'Look again.' }] };
  const events = [prior, current].map(data => ({ type: 'user/message', data }));
  const r = startupHistory({ session: { snapshotEvents: () => events } }, [current], laneTuning);
  assert.deepEqual(r.data.prior_human_messages, [{ id: 'prior', text: 'Keep the vase in place.' }]);
});

test('each new turn runs fast fly with fresh evidence and reuses the parent skill while it is retained', async t => {
  const platform = await fakePlatform();
  t.after(platform.close);
  const requests = [];
  const events = [];
  const retained = [];
  const cleanups = [];
  let listener;
  let skill = 'Planning rules v1.';
  let enabled = true;
  let dispatchMotion = false;
  const fastFlyStartup = new AsyncLocalStorage();
  const nativeCalls = [];
  const plan = { op: 'run', params: { mode: 'queue', task: 'Move the block onto the tray.',
    plan: ['Put the block on the tray.'], confirm: true } };
  const services = {
    attachments: attachmentStore(),
    xrFastFly: { isEnabled: () => enabled, canStart: () => true },
    xrTaskPlanning: { skillName: 'xr-task-instructions' },
    xrRuntime: { fastFlyStartup },
  };
  const ctx = {
    get: name => services[name],
    logger: { info() {} },
    systemPrompt: { section: () => () => {} },
    effect: factory => cleanups.push(factory()),
    on: (_event, callback) => { listener = callback; },
    llm: { resolveModelInfo: async () => ({ inputModalities: ['image'] }) },
    agents: {
      async create({ sessionId, setup }) {
        const tools = new Map();
        const child = {
          session: { id: sessionId, snapshotEvents: () => [] },
          followup: input => requests.push(input),
          whenIdle: () => dispatchMotion
            ? tools.get('motion').execute(plan, { callId: 'startup-call', signal: new AbortController().signal, concludeTurn() {} })
            : tools.get('robot_no_motion').execute({ reason: 'Read-only test' }, { concludeTurn() {} }),
        };
        setup({
          effect: factory => factory(), on() {},
          systemPrompt: { section() {}, suppressRuntimeContext() {} },
          tools: { restrict() {}, guard() {}, register: tool => tools.set(tool.name, tool) },
        }, child);
        return { agent: child, async dispose() {} };
      },
    },
  };
  const agent = {
    session: { id: 'one-parent', header: { agentPreset: 'xr-agent' },
      snapshotEvents: () => events, deriveMessages: () => retained },
    ctx: { tools: { get() {}, async execute({ calls, agent: caller }) {
      nativeCalls.push({ calls, caller, admission: fastFlyStartup.getStore() });
      return { results: [{ result: { isError: false, value: { task_id: 'fixture-run' } } }] };
    } }, get: () => ({ get: async () => ({ invocation: { modelInvocable: true }, content: skill }) }) },
    inbox: { nextStep: [], nextTurn: [] },
    model: { current: () => ({ provider: 'nice', model: 'flash' }) },
  };
  apply(ctx, { ...configuration(platform.url), maxInstructionsBytes: 32768,
    startup: { ...laneTuning, hedgeEnabled: false } });
  t.after(async () => { for (const cleanup of cleanups.reverse()) await cleanup(); });
  const signal = new AbortController().signal;
  async function send(turn) {
    Object.assign(platform.values, payloads());
    platform.values['/obs'].observation_id = `observation-${turn}`;
    const user = { id: `message-${turn}`, role: 'user', source: { kind: 'user' },
      content: [{ type: 'text', text: dispatchMotion ? plan.params.task : `Inspect turn ${turn}. Do not move.` }] };
    const result = await listener({ agent, signal, turn, step: 1 }, async () => ({ kind: 'enter', messages: [user] }));
    retained.push(...result.messages);
    events.push({ type: 'user/message', data: user });
    return result.messages.slice(1);
  }

  const first = await send(1);
  assert.equal(first.length, 3);
  assert.match(first[0].content[0].text, /Planning rules v1/);
  const second = await send(2);
  assert.equal(second.length, 2);
  assert.equal(second[0].metadata.kind, 'no_motion');
  assert.equal(second[0].metadata.task_planning_skill.sha256, first[1].metadata.task_planning_skill.sha256);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1].content[0], requests[0].content[0]);
  assert.match(requests[1].content[2].text, /observation-2/);
  assert.match(requests[1].content.at(-1).text, /Inspect turn 1/);
  assert.doesNotMatch(requests[1].content.at(-1).text, /Inspect turn 2/);

  skill = 'Planning rules v2.';
  const third = await send(3);
  assert.match(third[0].content[0].text, /Planning rules v2/);
  assert.notEqual(third[1].metadata.task_planning_skill.sha256, first[1].metadata.task_planning_skill.sha256);
  retained.splice(0);
  assert.match((await send(4))[0].content[0].text, /Planning rules v2/);
  assert.equal(requests.length, 4);
  assert.equal(platform.requests.length, 32);
  assert(platform.requests.every(request => request.method === 'GET'));

  const internalStep = { kind: 'enter', messages: [] };
  assert.equal(await listener({ agent, signal, turn: 4, step: 2 }, async () => internalStep), internalStep);
  dispatchMotion = true;
  const startup = await send(5);
  assert.equal(startup.find(message => message.metadata?.kind === 'native_receipt').metadata.native_value.task_id, 'fixture-run');
  assert.equal(nativeCalls.length, 1);
  assert.equal(nativeCalls[0].caller, agent);
  assert.deepEqual(nativeCalls[0].admission, { session: agent.session, callId: 'startup-call' });
  assert.deepEqual(JSON.parse(nativeCalls[0].calls[0].arguments), plan);
  assert.equal(fastFlyStartup.getStore(), undefined);

  const requestsBeforeDisabledTurn = platform.requests.length;
  enabled = false;
  assert.deepEqual(await send(6), []);
  assert.equal(nativeCalls.length, 1);
  assert.equal(platform.requests.length, requestsBeforeDisabledTurn);
});

test('one startup request decomposes complete actions while retaining original native execution ownership', () => {
  assert.deepEqual(resolveLaneConfig(laneTuning), laneTuning);
  assert.throws(() => resolveLaneConfig({ ...laneTuning, maxHumanBytes: 0 }));
  assert.throws(() => resolveLaneConfig({ ...laneTuning, model: '' }));
  const p = openingPrompt({ startup: laneTuning });
  assert(p.includes('at most 8 items'));
  assert(p.includes('ONE tool call'));
  assert(p.includes('Cerebellum/VLA handles grasp poses'));
  assert(p.includes('no narration, scene report'));
  assert(p.includes('original Agent resumes immediately'));
  assert(!p.includes('Use subagent'));
  assert(!p.includes('do not plan later steps'));
});

test('all inputs may reach the fast model while read-only and execution constraints still block writes', () => {
  assert.equal(motionRequestDenial('你看下当前画面是要做什么？你去按要求做了'), undefined);
  assert.equal(motionRequestDenial('你好'), undefined);
  assert.equal(motionRequestDenial('你看看现在的画面能？能做啥'), undefined);
  assert.equal(motionRequestDenial('Look at the red block; do not move.'), 'read_only_request');
  assert.equal(motionRequestDenial('Put the red block in the tray, cycles=2.'), 'execution_settings_require_full_planning');
});

test('latest committed task memories retain prior failed motion lessons; failed memory writes are ignored', () => {
  const events = [
    { type: 'tool/call', data: { name: 'robot_update_longterm', callId: '1', arguments: JSON.stringify({ scope: 'vine', text: 'Old observation.' }) } },
    { type: 'tool/result', data: { message: { source: { callId: '1' }, content: [{ isError: false }] } } },
    { type: 'tool/call', data: { name: 'robot_update_longterm', callId: '2', arguments: JSON.stringify({ scope: 'vine', text: 'Long vine previously knocked over the bottle; do not repeat a whole-vine drag.' }) } },
    { type: 'tool/result', data: { message: { source: { callId: '2' }, content: [{ isError: false }] } } },
    { type: 'tool/call', data: { name: 'robot_update_longterm', callId: '3', arguments: JSON.stringify({ scope: 'vine', text: 'Bad update.' }) } },
    { type: 'tool/result', data: { message: { source: { callId: '3' }, content: [{ isError: true }] } } },
  ];
  const r = startupHistory({ session: { snapshotEvents: () => events } }, [], laneTuning);
  assert.equal(r.data.prior_reviewed_task_memories.length, 1);
  assert(r.data.prior_reviewed_task_memories[0].text.includes('knocked over'));
  assert.match(startupHistory({ session: { snapshotEvents: () => events } }, [], { ...laneTuning, maxMemoryBytes: 10 }).reason, /memories/);
});
