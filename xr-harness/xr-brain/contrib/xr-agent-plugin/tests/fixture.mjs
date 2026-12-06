/** Test-only model and driver loaded by the real XR web profile. */
import { LlmAdapter } from '@deepseek-ai/dsh-llm';
import { writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { PNG } from '../packages/xr-fast-fly/src/dsh-first-motion/tests/helpers.mjs';
export const name = 'xr-integration-fixture';
export const inject = ['agents', 'llm', 'agentPresets', 'permissionPresets', 'xrRuntime', 'appReady', 'settings'];
export function apply(ctx) {
  const calls = [], events = [];
  let firstStartup = true, steered = false;
  const parentSteps = new Map();
  class Adapter extends LlmAdapter {
    async resolveModel(provider, model) {
      return { provider, id: model, name: model, inputModalities: process.env.XR_TEST_TEXT_MODEL === '1' ? ['text'] : ['text', 'image'],
        reasoning: { efforts: ['off', 'low', 'high', 'max'].map(id => ({ id, name: id })), defaultEffort: 'high' } };
    }
    async *stream(options) {
      const names = options.tools?.map(t => t.name) ?? [];
      const fast = names.includes('robot_full_planning');
      const blocks = options.messages.flatMap(m => m.content ?? []);
      calls.push({ names, at_ms: Date.now(), provider: options.provider, model: options.model, effort: options.reasoningEffort,
        overrideSkillInPrompt: JSON.stringify(options.messages).includes('SITE_TASK_RULES_MARKER'),
        officialClientPersona: blocks.some(b => b.type === 'text' && b.text.includes('角色：EX001 衣物整理 Agent')),
        images: options.messages.flatMap(m => m.content ?? []).filter(b => b.type === 'image').length,
        feedback: blocks.filter(b => b.type === 'text' && b.text.startsWith('XR execution feedback')).map(b => b.text),
        fixedInput: fast ? blocks.filter(b => b.type === 'text' && /^[123]\. /.test(b.text)).map(b => b.text.split('\n')[0].replace(/ \(.*$/, '')) : undefined,
        skillCopies: blocks.filter(b => b.type === 'text' && b.text.startsWith('Already-loaded task planning skill ')).length,
        hasHandoff: blocks.some(b => b.type === 'text' && b.text.startsWith('Fast-fly handoff')),
        sessionId: options.sessionId });
      let name, args;
      if (fast && process.env.XR_TEST_HEDGE === '1' && firstStartup) {
        firstStartup = false;
        await new Promise(resolve => options.signal.aborted ? resolve() : options.signal.addEventListener('abort', resolve, { once: true }));
        return;
      }
      if (fast && process.env.XR_TEST_CANCEL_STARTUP === '1') {
        await ctx.get('settings').mutate('xr-fast-fly', [{ op: 'set', path: ['sessionModes', handle.agent.session.id], value: false }]);
        await ctx.get('xrFastFly').whenSettled();
      }
      if (fast && process.env.XR_TEST_STEER === '1' && !steered) {
        steered = true;
        handle.agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '先别动，只看现场。' }] });
      }
      if (fast && process.env.XR_TEST_NO_MOTION === '1') {
        name = 'robot_no_motion'; args = { reason: 'This message only needs a reply or read-only observation, with no new robot motion.' };
      } else if (fast && process.env.XR_TEST_DECLINE === '1') {
        name = 'robot_full_planning'; args = { reason: 'NEVER_PUBLIC_SCENE_DESCRIPTION: the requested object is missing.' };
      } else if (fast) {
        name = 'motion';
        args = { op: 'run', params: { mode: 'queue', task: 'Put the red block in the tray.',
          plan: ['Put the red block in the tray.'], confirm: true } };
      } else if (process.env.XR_TEST_REVIEW_LIMIT === '1') {
        const step = (parentSteps.get(options.sessionId) ?? 0) + 1;
        parentSteps.set(options.sessionId, step);
        if (step <= 2) {
          name = 'look';
          args = { what: 'current', streams: 'camera_front', return_images: 'inline' };
        }
      } else if (process.env.XR_TEST_REPLACE === '1') {
        const step = (parentSteps.get(options.sessionId) ?? 0) + 1; parentSteps.set(options.sessionId, step);
        if (step === 1) { name = 'platform'; args = { op: 'run_context' }; }
        if (step === 2) {
          const run = blocks.filter(b => b.type === 'text').flatMap(b => {
            try { const v = JSON.parse(b.text); return v.run_id && v.plan ? [v] : []; } catch { return []; }
          }).at(-1);
          if (!run) throw new Error('Original Agent did not receive native run_context');
          name = 'platform'; args = { op: 'write', params: { task_id: run.run_id, changes: [{ path: process.env.XR_TEST_EDIT_ACTIVE === '1' ? 'plan.edit' : 'plan.replace_pending',
            value: { instructions: ['Put the blue block in the tray.'] }, source: 'ai', expected_revision: run.plan.plan.revision,
            expected_runtime_revision: run.runtime.revision, authority_epoch: run.runtime.authority_epoch,
            step: run.plan.plan.active, correction_episode: run.plan.plan.correction.episode }] } };
        }
      }
      if (fast && process.env.XR_TEST_WORKFLOW === '1') {
        name = 'motion'; args = { op: 'run', params: { mode: 'queue', confirm: true,
          task: 'Pour beans, wait for user confirmation, then put the blue cup on the shelf.',
          plan: ['Pour beans into the bowl.', 'Put the blue cup on the shelf.'] } };
      }
      if (name) {
        const id = randomUUID(), encoded = JSON.stringify(args);
        yield { type: 'block-start', index: 0, blockType: 'tool-call' };
        yield { type: 'tool-call-delta', index: 0, id, name, argumentsDelta: encoded };
        yield { type: 'block-end', index: 0, block: { type: 'tool-call', id, name, arguments: encoded } };
        if (fast && process.env.XR_TEST_CONFLICT === '1') {
          const secondId = randomUUID();
          const secondArgs = JSON.stringify({ op: 'run', params: { mode: 'queue', task: 'Put the red block in the tray.', plan: ['Put the red block in the tray.'], confirm: true } });
          yield { type: 'block-start', index: 1, blockType: 'tool-call' };
          yield { type: 'tool-call-delta', index: 1, id: secondId, name: 'motion', argumentsDelta: secondArgs };
          yield { type: 'block-end', index: 1, block: { type: 'tool-call', id: secondId, name: 'motion', arguments: secondArgs } };
        }
        yield { type: 'finish', reason: { kind: 'tool-calls' } };
      } else {
        yield { type: 'block-start', index: 0, blockType: 'text' };
        yield { type: 'text-delta', index: 0, text: 'XR_FIXTURE_DONE' };
        yield { type: 'block-end', index: 0, block: { type: 'text', text: 'XR_FIXTURE_DONE' } };
        yield { type: 'finish', reason: { kind: 'stop' } };
      }
    }
  }
  ctx.effect(() => ctx.llm.registerAdapter(['xr-fixture'], new Adapter()));
  ctx.on('session/event', (session, event) => events.push({ sessionId: session.id, ...event }), { global: true });
  let handle, other;
  let disabledSessionExtraStartupCalls, disabledSessionEnabled, otherSessionEnabled;
  let platformTools, localeDescription, languageSwitchPreservedTools;
  ctx.effect(() => async () => { await handle?.dispose(); await other?.dispose(); });
  ctx.effect(() => ctx.get('appReady').onReady(() => {
    (async () => {
      handle = await ctx.agents.create({ sessionId: `session-${randomUUID()}`,
        meta: { cwd: process.cwd(), agentPreset: process.env.XR_TEST_SWITCH_PRESET === '1' ? 'standard' : 'xr-agent' },
        agentOptions: { provider: 'xr-fixture', model: 'parent-model', reasoningEffort: 'high' },
        async setup(child) { await child.get('agentPresets').mount(child, process.env.XR_TEST_SWITCH_PRESET === '1' ? 'standard' : 'xr-agent'); } });
      if (process.env.XR_TEST_SWITCH_PRESET === '1') await ctx.get('agentPresets').select(handle.agent, 'xr-agent');
      const permission = process.env.XR_TEST_WORKSPACE_WRITE === '1' ? 'workspace-write' : 'danger-full-access';
      ctx.permissionPresets.set(handle.agent.session, permission);
      if (ctx.permissionPresets.current(handle.agent.session) !== permission) throw new Error('Fixture permission did not apply');
      platformTools = ['platform', 'motion', 'look'].filter(name => handle.agent.ctx.get('tools').get(name, handle.agent));
      const skillName = process.env.XR_TEST_SKILL_NAME || 'xr-task-instructions';
      const skill = await handle.agent.ctx.get('skills').get(skillName, { cwd: process.cwd(), scope: handle.agent });
      const taskSkill = skill && { name: skill.name, content: skill.content, path: skill.path };
      const userImage = process.env.XR_TEST_USER_IMAGE === '1'
        ? await ctx.get('attachments').saveImage({ data: Buffer.from(PNG, 'base64'), mediaType: 'image/png', name: 'user-image.png' }) : undefined;
      handle.agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' },
        content: [{ type: 'text', text: process.env.XR_TEST_INPUT || (process.env.XR_TEST_BUDGET === '1' ? 'Put the red block in the tray, cycles=2.' : process.env.XR_TEST_READONLY === '1' ? 'Look at the red block; do not move.' : 'Put the red block in the tray.') }, ...(userImage ? [{ type: 'image', attachment: userImage }] : [])] });
      await handle.agent.whenIdle();
      if (process.env.XR_TEST_SECOND_TURN === '1') {
        ctx.permissionPresets.set(handle.agent.session, 'read-only');
        handle.agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' },
          content: [{ type: 'text', text: 'Put the blue block in the tray.' }] });
        await handle.agent.whenIdle();
      }
      if (process.env.XR_TEST_LOCALE === '1') {
        const motion = handle.agent.ctx.tools.get('motion', handle.agent);
        await fetch(process.env.XR_CEREBELLUM_URL + '/locale-switch-before');
        await ctx.get('settings').update('locale', { preference: 'zh' });
        localeDescription = (await ctx.agentPresets.list()).find(row => row.id === 'xr-agent').description;
        languageSwitchPreservedTools = motion === handle.agent.ctx.tools.get('motion', handle.agent);
        await fetch(process.env.XR_CEREBELLUM_URL + '/locale-switch-after');
      }
      if (process.env.XR_TEST_SESSION_MODE === '1') {
        await ctx.get('settings').mutate('xr-fast-fly', [{ op: 'set', path: ['sessionModes', handle.agent.session.id], value: false }]);
        await ctx.get('xrFastFly').whenSettled();
        const before = calls.filter(c => c.effort === 'off').length;
        disabledSessionEnabled = ctx.get('xrFastFly').isEnabled(handle.agent.session.id);
        handle.agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'Put the red block in the tray.' }] });
        await handle.agent.whenIdle();
        disabledSessionExtraStartupCalls = calls.filter(c => c.effort === 'off').length - before;
        other = await ctx.agents.create({ sessionId: `session-${randomUUID()}`, meta: { cwd: process.cwd(), agentPreset: 'xr-agent' },
          agentOptions: { provider: 'xr-fixture', model: 'parent-model', reasoningEffort: 'high' },
          async setup(child) { await child.get('agentPresets').mount(child, 'xr-agent'); } });
        otherSessionEnabled = ctx.get('xrFastFly').isEnabled(other.agent.session.id);
        ctx.permissionPresets.set(other.agent.session, 'danger-full-access');
        other.agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'Put the red block in the tray.' }] });
        await other.agent.whenIdle();
      }
      if (process.env.XR_TEST_TOGGLE === '1' || process.env.XR_TEST_DISCONNECT === '1') {
        if (process.env.XR_TEST_DISCONNECT === '1') await ctx.get('settings').update('xr-cerebellum', { cerebellumUrl: '' });
        else await ctx.get('settings').update('xr-fast-fly', { enabled: false });
        await ctx.get('xrFastFly').whenSettled();
        handle.agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'Put the red block in the tray.' }] });
        await handle.agent.whenIdle();
      }
      if (process.env.XR_TEST_MAIL === '1') {
        const url = ctx.get('xrMail').getUrl();
        const mail = { message_id: 'result-once', from: 'fixture', to: '', event: 'task_result', task_id: 'run-test', verdict: 'complete' };
        for (let i = 0; i < 2; i++) {
          const response = await fetch(url, { method: 'POST', body: JSON.stringify(mail), headers: { 'content-type': 'application/json' } });
          if (response.status !== 200) throw new Error('Mail delivery failed: ' + response.status);
          await Promise.all(ctx.get('xrRuntime').feedback.chains.values());
          await handle.agent.whenIdle();
        }
      }
      if (process.env.XR_TEST_FEEDBACK === '1') {
        const url = ctx.get('xrMail').getUrl();
        for (const event of ['progress', 'monitor_alert', 'task_result']) {
          const mail = { message_id: `feedback-${event}`, from: 'fixture', to: '', event,
            in_reply_to: 'run-test', period: { observed_from: 100, observed_at: 110 },
            attachments: event === 'progress' ? Array.from({ length: 5 }, (_, i) => ({ name: `frame-${i}.png`, type: 'image/png', data: PNG, size: 84 })) : [] };
          for (let duplicate = 0; duplicate < 2; duplicate++) {
            const response = await fetch(url, { method: 'POST', body: JSON.stringify(mail) });
            if (response.status !== 200) throw new Error('Feedback mail failed');
            await Promise.all(ctx.get('xrRuntime').feedback.chains.values());
            await handle.agent.whenIdle();
          }
        }
      }
      if (process.env.XR_TEST_OBSERVE === '1') {
        const deadline = Date.now() + 5000;
        while (calls.filter(c => c.feedback.some(text => text.includes('"event":"observation"'))).length < 3) {
          if (Date.now() > deadline) throw new Error('Insufficient periodic observations: ' + JSON.stringify(calls.map(c => ({ images: c.images, feedback: c.feedback.map(text => text.slice(0, 24)) }))));
          await new Promise(resolve => setTimeout(resolve, 10));
        }
        await handle.agent.whenIdle();
        await fetch(ctx.get('xrMail').getUrl(), { method: 'POST', body: JSON.stringify({ message_id: 'observed-end',
          from: 'fixture', event: 'task_result', task_id: 'run-test' }) });
        await Promise.all(ctx.get('xrRuntime').feedback.chains.values());
        await handle.agent.whenIdle();
      }
      await writeFile(process.env.XR_TEST_RESULT, JSON.stringify({ calls, events, parent: handle.agent.session.id,
        fastFlyState: ctx.get('xrFastFly').state(handle.agent.session.id),
        taskSkill, platformTools, localeDescription, languageSwitchPreservedTools, disabledSessionExtraStartupCalls, disabledSessionEnabled, otherSessionEnabled,
        mailRecords: ctx.get('xrMail').inbox().length, remainingWatches: ctx.get('xrRuntime').feedback.watches.size }, null, 2));
      process.kill(process.pid, 'SIGTERM');
    })().catch(async error => {
      await writeFile(process.env.XR_TEST_RESULT, JSON.stringify({ error: error.stack, calls, events }, null, 2));
      process.kill(process.pid, 'SIGTERM');
    });
  }));
}
