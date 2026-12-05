import { executeNative } from '../execute.mjs';
import { createHash, randomUUID } from 'node:crypto';
import { appendFileSync } from 'node:fs';
import { startupDenial, readCurrent, snapshotFresh } from './startup.mjs';
import { installHedge } from './hedge.mjs';
import { planSchema, preparePlan, validatePlanningConfig } from './decomposition.mjs';

const TOOLS = ['motion', 'robot_no_motion', 'robot_full_planning'];
const LOADED_SKILL_PREFIX = 'Already-loaded task planning skill ';
const text = message => message?.content?.filter(x => x.type === 'text').map(x => x.text).join('\n') ?? '';
const bytes = value => Buffer.byteLength(typeof value === 'string' ? value : JSON.stringify(value));

export function resolveLaneConfig(raw) {
  validatePlanningConfig(raw);
  for (const key of ['provider', 'model']) {
    if (typeof raw[key] !== 'string' || !raw[key].trim()) throw new TypeError(`startup.${key} required`);
  }
  for (const key of ['timeoutMs', 'maxTokens', 'maxHumanBytes', 'maxAssistantBytes', 'maxContextBytes']) {
    if (!Number.isSafeInteger(raw[key]) || raw[key] <= 0) throw new TypeError(`startup.${key} must be positive`);
  }
  if (!Number.isSafeInteger(raw.maxMemoryBytes) || raw.maxMemoryBytes <= 0) throw new TypeError('startup.maxMemoryBytes must be positive');
  if (typeof raw.hedgeEnabled !== 'boolean' || !Number.isSafeInteger(raw.hedgeAfterMs) || raw.hedgeAfterMs <= 0) throw new TypeError('startup hedge configuration required');
  if (raw.telemetryPath !== undefined && typeof raw.telemetryPath !== 'string') throw new TypeError('startup.telemetryPath must be a path');
  return structuredClone(raw);
}

/** Keep all human constraints within a hard bound; overflow delegates without truncation. */
export function startupHistory(agent, current, tuning) {
  const events = agent.session.snapshotEvents();
  const currentUsers = current.filter(m => m.source.kind === 'user');
  const seen = new Set(currentUsers.map(m => m.id));
  const priorHumans = events
    .filter(e => e.type === 'user/message' && e.data.source?.kind === 'user' && !seen.has(e.data.id) && seen.add(e.data.id))
    .map(e => ({ id: e.data.id, text: text(e.data) }));
  const humanContext = [...priorHumans, ...currentUsers.map(m => ({ id: m.id, text: text(m) }))];
  if (bytes(humanContext) > tuning.maxHumanBytes) return { reason: 'human_constraints_exceed_startup_budget' };
  const lastAssistant = events.filter(e => e.type === 'assistant/message')
    .map(e => text(e.data.message)).filter(Boolean).at(-1) ?? '';
  if (bytes(lastAssistant) > tuning.maxAssistantBytes) return { reason: 'latest_assistant_context_exceeds_startup_budget' };
  const committed = new Set(events.filter(e => e.type === 'tool/result' && e.data.message?.content?.[0]?.isError === false)
    .map(e => e.data.message.source.callId));
  const memories = new Map();
  for (const e of events) if (e.type === 'tool/call' && e.data.name === 'robot_update_longterm' && committed.has(e.data.callId)) {
    const args = typeof e.data.arguments === 'string' ? JSON.parse(e.data.arguments) : e.data.arguments;
    if (typeof args.scope === 'string' && typeof args.text === 'string') memories.set(args.scope,
      { scope: args.scope, text: args.text, source_call_id: e.data.callId });
  }
  const priorTaskMemories = [...memories.values()];
  if (bytes(priorTaskMemories) > tuning.maxMemoryBytes) return { reason: 'reviewed_task_memories_exceed_startup_budget' };
  const data = { prior_human_messages: priorHumans, latest_assistant_reply: lastAssistant,
    prior_reviewed_task_memories: priorTaskMemories };
  if (bytes(data) > tuning.maxContextBytes) return { reason: 'startup_context_budget_exceeded' };
  return { data };
}

/** Reuse the latest matching skill only while its full body is visible to the parent model. */
function skillHandoff(session, { name, sha256, text: body }) {
  const content = `${LOADED_SKILL_PREFIX}${name} (${sha256}); reuse this version without another skill lookup:\n${body}`;
  const retained = session.deriveMessages().findLast(message => message.role === 'user'
    && message.source.kind === 'xr-first-motion' && message.content[0]?.type === 'text'
    && message.content[0].text.startsWith(LOADED_SKILL_PREFIX));
  if (retained?.content[0].text === content) return [];
  return [{ role: 'user', id: randomUUID(), source: { kind: 'xr-first-motion' }, content: [{ type: 'text', text: content }] }];
}

export function openingPrompt(config) {
  return [
    'Handle EVERY current user message with ONE tool call. The input is assembled by code: selected task skill, current camera views and robot state, then the user task and prior constraints. Apply the skill to select the next useful physical stage supported by the scene. Supported does not mean certain: for ordinary reversible actions, use the best-supported interpretation and correct it from execution feedback instead of demanding perfect semantic confidence. Unknown downstream information does not block an already-supported prerequisite. Information-gathering manipulation is itself a valid executable stage, such as exposing task data, clearing access or obtaining a needed tool. Visible obstruction can itself ground a useful physical stage: change only the obstructing relation enough to obtain the needed information; you do not need to know the hidden content first.',
    'Use motion when execution is requested and a useful next stage is grounded; robot_no_motion for a question, greeting, observation-only request or a goal already satisfied; robot_full_planning when no useful physical stage is grounded, for native stop/cancel/home controls, model registration or selection (including a reference to a model just selected in this conversation), explicit execution settings, required human stops or output limits. Never invent motion for a non-execution request. If execution is requested but the intended stage is unresolved, use robot_full_planning rather than robot_no_motion.',
    'Plan toward the user goal, not a stronger substitute goal. If an unresolved fact changes the downstream action, submit just one minimum physical prerequisite with an observable endpoint. Do not queue more preparatory actions before that decision. If the evidence already supports the real action, dispatch it directly. If the goal already appears satisfied, use robot_no_motion and let the original Agent verify it. The original Agent reviews new evidence during execution and can hot-switch the active step as soon as the prerequisite is sufficient, without waiting for its original completion condition.',
    'Interpret the meaning already visible in text, pictograms, arrows, diagrams and spatial relations; information need not be written words. Interpret the visible information in this same request and bind its meaning to observed objects by appearance and spatial relations. When the next action is clear, execute it instead of seeking a clearer image or creating a separate interpretation/reporting stage. Distinguish occlusion from illegibility: physical obstruction may require changing the obstructing relationship, rather than repeatedly observing the same visible parts. Use only the supplied hardware capabilities; do not invent camera/base actuation or request a change of image as if it were an effector action.',
    'Cerebellum/VLA handles grasp poses, coordinates, approach, grasp, lift, carry and release. Keep coherent operations intact rather than splitting by verb, object count or arm. Reading, interpreting, reporting and human confirmation are brain operations, never VLA queue items. Distinguish actual objects from markings and shadows; describe only supported physical relations.',
    `Use concise English: task at most ${config.startup.maxTaskCharacters} characters, each plan item at most ${config.startup.maxStepCharacters} characters, at most ${config.startup.maxPlanSteps} items. Put mode, task, plan and confirm inside params. Describe only the currently executable stage, preserving user constraints, order and budgets. The original Agent retains every unfinished goal. Do not invent destinations, identities, counts or execution settings.`,
    'Output only the tool call, with no narration, scene report, analysis tools, skill lookup, shell or image processing. The original Agent resumes immediately to review and revise the running plan through native controls; that review does not replace current permission and platform checks.',
  ].join('\n');
}

const receipt = value => ({ role: 'user', id: randomUUID(), source: { kind: 'xr-first-motion' },
  metadata: { type: 'xr-first-motion-handoff', ...value }, content: [{ type: 'text', text:
    'Fast-fly handoff from the pre-step hook. This is a native tool receipt, not a new user request.\n'
    + JSON.stringify(value) + '\n'
    + (value.native_is_error
      ? 'The native tool returned an error. Report the actual error and do not treat the queue as running. If the write was rejected by permission or approval, wait for the user before attempting any further write. If acknowledgement is uncertain, reconcile through a read before retrying.'
      : value.submission_attempted
      ? 'Review the live queue now with the supplied post-dispatch images and the original user goal. Determine whether the next physical goal is grounded, already satisfied, or still blocked by a specific unknown. If the active step is obsolete or only a prerequisite whose evidence is now sufficient, read the owned run revisions and use plan.edit to replace the active and pending suffix in the same run. Preserve completed history, user stops, required pending goals and actual grasp state. Verify a possibly satisfied goal in the current scene and safely end unnecessary motion. Use one targeted fresh read or original crop per unresolved detail; a crop of the same source cannot remove occlusion. If detail is still missing, change viewpoint or wait for a new feedback event. Reconcile unknown acknowledgements by readback. A receipt does not prove physical success.'
      : value.kind === 'no_motion'
        ? 'Fast fly completed its decision: no new robot motion is needed. Recheck this assessment against the actual user request: verify any claimed satisfied outcome from the supplied scene, and continue any unfinished execution goal through normal planning. Otherwise respond using the assessment and fresh evidence; inspect read-only information if necessary. Do not invent a motion task, stop or home action. An existing valid run may continue. This decision is not an execution failure.'
        : 'No motion was submitted by fast fly. Continue normal planning with the loaded skill, original tools and full context. Explain the blocking condition before further investigation; do not claim fast execution started. A request to cancel an owned run must use native stop, confirm its state, and respect its configured home-on-stop policy; do not home an idle robot or an unrelated run.') }] });

/** Constraints gate only the write, never admission to the fast decision. */
export function motionRequestDenial(instruction) {
  if (/只读|不要(?:启动|执行|运动|下发)|先别动|仅(?:观察|查看)|\b(?:read.only|do not (?:move|execute|start))\b/iu.test(instruction)) return 'read_only_request';
  if (/\b(?:cycles|rounds|run_mode|control_dt_s|interpolation)\b|(?:只跑|限定|预算).*?\d+.*?(?:圈|轮|周期)|速度|夹爪开度/iu.test(instruction)) return 'execution_settings_require_full_planning';
}

/** The fresh session owns cognition only. All robot writes use the original agent's pipeline. */
export function installFastLane(ctx, config, { collect, contextMessage }) {
  const tuning = resolveLaneConfig(config.startup), active = new Set();
  const activeSessions = new Set();
  const lifetime = new AbortController();
  const note = value => {
    ctx.get('xrFastFly')?.record?.(value);
    if (tuning.telemetryPath) {
      try { appendFileSync(tuning.telemetryPath, JSON.stringify({ version: '0.5.0', at_ms: Date.now(), ...value }) + '\n', { mode: 0o600 }); }
      catch { ctx.logger.warn('xr-first-motion telemetry unavailable'); }
    }
  };
  installHedge(ctx, activeSessions, tuning, note);
  ctx.effect(() => async () => {
    lifetime.abort();
    await Promise.allSettled([...active].map(h => h.dispose()));
  });
  return { async run(parent, messages, initial, callerSignal) {
    const current = messages.filter(m => m.source.kind === 'user');
    const instruction = current.map(text).join('\n');
    if (!current.length) return;
    const log = { parent_session_id: parent.session.id, user_message_ids: current.map(m => m.id), started_ms: Date.now(),
      parent_turn_start_ms: parent.session.snapshotEvents().findLast(e => e.type === 'turn/start')?.time,
      snapshot_collection_ms: initial.bundle.collection_ms };
    const history = startupHistory(parent, current, tuning);
    const ready = ctx.get('xrFastFly')?.canStart?.(parent) ?? Boolean(parent.ctx.tools.get('motion', parent));
    if (history.reason || initial.bundle.issues.length || !ready) {
      note({ ...log, event: 'fallback_before_model', reason: history.reason ?? 'initial_evidence_or_native_tool_unavailable', evidence_issues: initial.bundle.issues });
      return;
    }
    let attempted = false, decisionTaken = false, outcome, submittedPlan;
    const sessionSignal = ctx.get('xrFastFly')?.sessionSignal?.(parent.session.id);
    const signal = AbortSignal.any([callerSignal, lifetime.signal, AbortSignal.timeout(tuning.timeoutMs), ...(sessionSignal ? [sessionSignal] : [])]);
    let requestConfig = config;
    const skillName = ctx.get('xrTaskPlanning')?.skillName;
    if (skillName) {
      try {
        const skill = await parent.ctx.get('skills')?.get(skillName, {
          cwd: parent.session.header.cwd, signal, scope: parent });
        if (!skill?.invocation.modelInvocable || bytes(skill.content) > config.maxInstructionsBytes) { note({ ...log, event: 'fallback_before_model', reason: 'task_skill_unavailable_or_oversized' }); return; }
        requestConfig = { ...config, loadedInstructions: { name: skillName, text: skill.content,
          sha256: createHash('sha256').update(skill.content).digest('hex') } };
        initial.bundle.preloaded_instructions = { name: skillName, sha256: requestConfig.loadedInstructions.sha256 };
      } catch { note({ ...log, event: 'fallback_before_model', reason: 'task_skill_unavailable' }); return; }
    }
    if (!requestConfig.loadedInstructions) return;
    let handle;
    const selected = parent.model.current() ?? ctx.get('agentDefaultModel')?.currentSelection();
    const route = { provider: tuning.provider === 'inherit' ? selected?.provider : tuning.provider,
      model: tuning.model === 'inherit' ? selected?.model : tuning.model, reasoningEffort: tuning.reasoningEffort, maxTokens: tuning.maxTokens };
    if (!route.provider || !route.model) return;
    const finish = (value, exec) => { outcome = value; exec.concludeTurn(); return value; };
    const readPreflight = async () => {
      const [state, device] = await Promise.all([readCurrent(config, '/state', signal), readCurrent(config, '/cerebellum/system0', signal)]);
      return startupDenial(state, device, initial.bundle.device.id, config);
    };
    try {
      const info = await ctx.llm.resolveModelInfo(route.provider, route.model, signal);
      if (!info.inputModalities?.includes('image')) return;
      handle = await ctx.agents.create({ sessionId: `session-${randomUUID()}`,
        meta: { cwd: parent.session.header.cwd, parentSession: parent.session.id, origin: 'subagent', agentPreset: 'xr-first-motion-startup' },
        agentOptions: route, signal,
        setup(childCtx, child) {
          childCtx.effect(() => childCtx.systemPrompt.section({ name: 'xr-first-motion:complete', order: 0, complete: true, text: openingPrompt(requestConfig) }));
          childCtx.effect(() => childCtx.systemPrompt.suppressRuntimeContext());
          childCtx.on('agent/pre-step', async ({ step }, next) => {
            const d = await next();
            // This session has no filesystem/development capabilities. Repository
            // instruction injectors belong to the untouched original planner.
            if (d.kind === 'enter' && step > 1) return { kind: 'reject', reason: 'One startup model request only; continue in the original planner.' };
            return d.kind === 'enter' ? { ...d, messages: d.messages.filter(m => m.source.kind === 'xr-first-motion') } : d;
          }, { prepend: true });
          childCtx.effect(() => childCtx.tools.restrict({ allow: [] }));
          // The executor checks this too: an assembly filter is not a permission gate.
          childCtx.effect(() => childCtx.tools.guard(exec => !TOOLS.includes(exec.name) ? 'startup tool unavailable' : undefined));
          const register = (name, description, parameters, execute) => childCtx.effect(() => childCtx.tools.register({ name, description,
            parameters, output: { schema: { type: 'object', additionalProperties: true },
              render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) },
                ...(value.images ?? []).map(x => ({ type: 'image', attachment: x.image }))] },
            execute(args, exec) {
              if (decisionTaken) return { kind: 'decision_ignored', reason: 'startup_decision_already_selected', submission_attempted: false };
              decisionTaken = true;
              return execute(args, exec);
            } }));
          register('robot_full_planning', 'Use only when no useful next physical stage is supported, or native execution controls, explicit settings, user stops or output limits require the original Agent. Unknown downstream details or a desire for greater confidence alone are not blockers; dispatch supported information-gathering prerequisites with motion.',
            { type: 'object', properties: { reason: { type: 'string', minLength: 1, maxLength: 500 } }, required: ['reason'], additionalProperties: false },
            (args, exec) => finish({ kind: 'full_planning', reason: args.reason, submission_attempted: false }, exec));
          register('robot_no_motion', 'Use for questions, greetings, observation-only requests, keeping an existing run unchanged, or when current evidence shows the requested outcome already holds. An unresolved goal uses motion for a grounded prerequisite or robot_full_planning. This tool never stops or homes the robot.',
            { type: 'object', properties: { reason: { type: 'string', minLength: 1, maxLength: 500 } }, required: ['reason'], additionalProperties: false },
            (args, exec) => finish({ kind: 'no_motion', reason: 'no_motion_needed', assessment: args.reason, submission_attempted: false }, exec));
          register('motion', 'Execute the next useful physical stage now, including a bounded manipulation that obtains missing information. Its endpoint should be sufficient for the next decision, not an exhaustive substitute goal. Later goals may remain unresolved; the original Agent reviews and hot-edits this same run.',
            planSchema(tuning), async (args, exec) => {
              if (ctx.get('xrFastFly')?.isEnabled(parent.session.id) === false) return finish({ kind: 'full_planning', reason: 'fast_fly_disabled', submission_attempted: false }, exec);
              if (attempted) throw new Error('startup submission already attempted; reconcile in original planner');
              const constraint = motionRequestDenial(instruction);
              if (constraint) return finish({ kind: 'full_planning', reason: constraint, submission_attempted: false }, exec);
              const nativeArgs = preparePlan(args, tuning);
              if (parent.inbox.nextStep.some(m => m.source.kind === 'user') || parent.inbox.nextTurn.some(m => m.source.kind === 'user')) return finish({ kind: 'full_planning', reason: 'new_user_steering_pending', submission_attempted: false }, exec);
              const denied = await readPreflight();
              if (denied) return finish({ kind: 'full_planning', reason: denied, submission_attempted: false }, exec);
              signal.throwIfAborted();
              if (ctx.get('xrFastFly')?.isEnabled(parent.session.id) === false) return finish({ kind: 'full_planning', reason: 'fast_fly_disabled', submission_attempted: false }, exec);
              attempted = true;
              submittedPlan = nativeArgs;
              note({ ...log, event: 'native_tool_enter', child_session_id: child.session.id, tool: 'motion' });
              const dispatchSignal = AbortSignal.any([signal, exec.signal]);
              const result = await ctx.get('xrRuntime').fastFlyStartup.run({ session: parent.session, callId: exec.callId },
                () => executeNative(parent, 'motion', nativeArgs, exec.callId, dispatchSignal));
              return finish({ kind: 'native_receipt', tool: 'motion', submission_attempted: true,
                native_is_error: result.isError, ...(result.isError ? { error: result.error, content: result.content }
                  : { native_value: result.value?.value ?? result.value, content: result.content }), plan: nativeArgs }, exec);
            });
        } });
      active.add(handle);
      activeSessions.add(handle.agent.session.id);
      // Model resolution, skill loading and durable child creation can outlive
      // the initial sample's freshness budget. Acquire real new samples rather
      // than sending an already-expired snapshot or relabeling old pixels.
      let requestEvidence = initial;
      if (!snapshotFresh(initial, config)) {
        requestEvidence = await collect(parent, signal);
      }
      if (!snapshotFresh(requestEvidence, config) || requestEvidence.bundle.device.id !== initial.bundle.device.id) {
        outcome = { kind: 'full_planning', reason: 'fresh_startup_evidence_unavailable', submission_attempted: false };
      }
      const shortSnapshot = { ...requestEvidence, bundle: { ...requestEvidence.bundle, preloaded_instructions: null } };
      const input = { role: 'user', id: randomUUID(), source: { kind: 'xr-first-motion' },
        content: [
          { type: 'text', text: '1. TASK SKILL (' + requestConfig.loadedInstructions.name + ', sha256=' + requestConfig.loadedInstructions.sha256 + '):\n' + requestConfig.loadedInstructions.text },
          { type: 'text', text: '2. CURRENT MACHINE VIEWS AND ROBOT STATE:' }, ...contextMessage(shortSnapshot, config).content,
          { type: 'text', text: '3. CURRENT USER TASK:' }, ...current.flatMap(message => message.content),
          { type: 'text', text: 'Applicable prior conversation constraints (not a queue to replay):\n' + JSON.stringify(history.data) },
        ] };
      if (outcome) {
        // No model request or native write is made from unusable evidence.
      } else if (bytes(input.content.filter(x => x.type === 'text')) > tuning.maxContextBytes) {
        outcome = { kind: 'full_planning', reason: 'complete_startup_input_exceeds_budget', submission_attempted: false };
      } else {
        note({ ...log, event: 'short_request_ready', child_session_id: handle.agent.session.id,
          input_text_bytes: bytes(input.content.filter(x => x.type === 'text')), system_bytes: bytes(openingPrompt(config)) });
        const abort = () => handle.agent.cancel({ kind: 'disposed' });
        signal.addEventListener('abort', abort, { once: true });
        try {
          signal.throwIfAborted(); handle.agent.followup(input); await handle.agent.whenIdle();
        } finally { signal.removeEventListener('abort', abort); }
        outcome ??= { kind: 'full_planning', reason: 'startup_returned_without_submission', submission_attempted: attempted };
      }
      const childEvents = handle.agent.session.snapshotEvents();
      const models = childEvents.filter(e => e.type === 'assistant/message');
      const failure = childEvents.findLast(e => e.type === 'turn/end' && e.data.reason.kind === 'error');
      if (!attempted && failure) outcome.reason = 'startup_model_error';
      note({ ...log, event: 'handoff', child_session_id: handle.agent.session.id, kind: outcome.kind,
        submission_attempted: attempted, elapsed_ms: Date.now() - log.started_ms, model_requests: models.length,
        native_task_id: outcome.native_value?.taskId ?? outcome.native_value?.task_id ?? outcome.native_value?.run_id ?? null, native_status: outcome.native_value?.status ?? null,
        plan_steps: submittedPlan?.params.plan.length ?? 0,
        fallback_reason: outcome.reason ?? (outcome.native_is_error ? 'native_tool_error' : null),
        status: outcome.native_is_error ? 'failed' : outcome.native_value?.status ?? null,
        ...(failure ? { failure: failure.data.reason.error } : {}),
        usage: models.map(e => e.data.usage), model_timing: models.map(e => {
          const step = childEvents.find(x => x.type === 'step/start' && x.data.turn === e.data.turn && x.data.step === e.data.step);
          const first = e.data.stream?.find(x => x.type === 'chunk')?.time;
          return { wait_ms: first === undefined ? null : first - step.time,
            generation_ms: first === undefined ? null : e.time - first };
        }) });
      outcome.child_session_id = handle.agent.session.id;
    } catch (error) {
      callerSignal.throwIfAborted(); lifetime.signal.throwIfAborted();
      outcome = { kind: 'full_planning', reason: signal.aborted ? 'startup_timeout' : 'startup_error',
        submission_attempted: attempted, ...(handle ? { child_session_id: handle.agent.session.id } : {}),
        ...(submittedPlan ? { plan: submittedPlan } : {}) };
      note({ ...log, event: 'handoff_error', reason: outcome.reason, message: String(error?.message ?? error).slice(0, 400), submission_attempted: attempted });
    } finally {
      if (handle) {
        activeSessions.delete(handle.agent.session.id);
        active.delete(handle);
        try { await handle.dispose(); } catch { ctx.logger.warn('xr-first-motion startup disposal reported an error'); }
      }
    }
    // Restoring context is a fresh read, not a mutation or replay of parent history.
    const fresh = await collect(parent, callerSignal);
    const skill = requestConfig.loadedInstructions;
    outcome.task_planning_skill = { name: skill.name, sha256: skill.sha256 };
    return [...skillHandoff(parent.session, skill), receipt(outcome), contextMessage(fresh, config)];
  } };
}
