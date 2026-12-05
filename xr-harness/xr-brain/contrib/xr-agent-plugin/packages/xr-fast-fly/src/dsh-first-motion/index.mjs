/** Read-only robot context collected before a DSH request, without tool calls. */
import { createHash, randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { executionDeviceId, resolveStartupConfig } from './startup.mjs';
import { installFastLane, resolveLaneConfig } from './lane.mjs';
import { currentPreset } from '../preset.mjs';

export const name = 'xr-first-motion';
export const inject = ['agents', 'attachments', 'systemPrompt', 'tools', 'llm', 'xrRuntime'];

const PATHS = {
  state: '/state', observation: '/obs', device: '/cerebellum/system0',
  settings: '/cerebellum/settings',
};
const modelSelection = /(?:\bVLA\b|\bAction model\b|\bWALL[- ]X\b|动作模型|运动模型|wss?:\/\/)/i;
const aggregatePath = '/agent-surface?sections=robot,frames,registries,settings&include_frames=inline';
const MEDIA = new Set(['image/jpeg', 'image/png', 'image/webp', 'image/gif']);
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const str = value => typeof value === 'string' ? value.slice(0, 256) : null;
const num = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
const flag = value => typeof value === 'boolean' ? value : null;
const vec = (value, length) => Array.isArray(value) && value.length === length
  && value.every(x => num(x) !== null) ? [...value] : null;
const age = (now, timestamp) => num(timestamp) === null ? null : now - timestamp;

/** Validate deployment choices once. No address, timing, or calibration is guessed. */
export function resolveConfig(raw) {
  if (!record(raw)) throw new TypeError('robot-context: configuration required');
  if (raw.fastPath !== undefined) throw new TypeError('xr-first-motion: old fastPath tuning is not supported');
  if (raw.startup !== undefined) resolveStartupConfig(raw.startup);
  if (raw.startup !== undefined) resolveLaneConfig(raw.startup);
  const url = new URL(raw.cerebellumUrl);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new TypeError('robot-context: use an HTTP(S) base URL without credentials, query, or fragment');
  }
  for (const key of ['timeoutMs', 'maxResponseBytes', 'maxFrameBytes', 'maxTextBytes',
    'stateMaxAgeMs', 'imageMaxAgeMs', 'captureMaxSkewMs']) {
    if (!Number.isSafeInteger(raw[key]) || raw[key] <= 0) {
      throw new TypeError(`robot-context: ${key} must be a positive integer`);
    }
  }
  if (raw.maxTextBytes < 4096) throw new TypeError('robot-context: maxTextBytes must be at least 4096');
  for (const key of ['presetIds', 'requiredStreams']) {
    if (!Array.isArray(raw[key]) || !raw[key].length || raw[key].length > 16
      || raw[key].some(x => typeof x !== 'string' || !x || x.length > 80)) {
      throw new TypeError(`robot-context: ${key} must contain 1..16 names`);
    }
  }
  if (!record(raw.cameraLabels) || raw.requiredStreams.some(id => !str(raw.cameraLabels[id]))) {
    throw new TypeError('robot-context: each required stream needs a camera label');
  }
  if (!Array.isArray(raw.sceneRules) || raw.sceneRules.length > 16
    || raw.sceneRules.some(x => typeof x !== 'string' || x.length > 256)) {
    throw new TypeError('robot-context: sceneRules must contain at most 16 short deployment rules');
  }
  if (raw.taskInstructionsPath !== undefined && (typeof raw.taskInstructionsPath !== 'string'
    || !Number.isSafeInteger(raw.maxInstructionsBytes) || raw.maxInstructionsBytes <= 0)) {
    throw new TypeError('robot-context: taskInstructionsPath requires a positive maxInstructionsBytes');
  }
  return structuredClone({ ...raw, cerebellumUrl: url.href.replace(/\/$/, '') });
}

/** Bounded GET of one fixed platform endpoint. HTTP bodies never become error text. */
async function readEndpoint(config, path, signal) {
  const started = performance.now();
  try {
    const response = await fetch(config.cerebellumUrl + path, {
      method: 'GET', redirect: 'error', signal,
      headers: { accept: 'application/json' },
    });
    if (!response.ok) {
      await response.body?.cancel();
      throw new Error(`HTTP ${response.status}`);
    }
    const reader = response.body?.getReader();
    if (!reader) throw new Error('empty response');
    const chunks = [];
    let length = 0;
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        length += value.length;
        if (length > config.maxResponseBytes) {
          await reader.cancel();
          throw new Error('response exceeds configured byte limit');
        }
        chunks.push(value);
      }
    } finally {
      reader.releaseLock();
    }
    const value = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (!record(value)) throw new Error('expected JSON object');
    return { ok: true, value, duration_ms: Math.round(performance.now() - started) };
  } catch (error) {
    return { ok: false, error: signal.aborted ? 'cancelled_or_timed_out'
      : error instanceof SyntaxError ? 'invalid_json'
        : /^HTTP \d+$|^response exceeds|^expected JSON|^empty response/.test(error.message)
          ? error.message : 'request_failed', duration_ms: Math.round(performance.now() - started) };
  }
}

function arm(value) {
  const x = record(value) ? value : {};
  return { end_pose_xyz_quaternion: vec(x.end_pose, 7), gripper: num(x.gripper),
    gripper_effort: num(x.gripper_effort), joints_velocity: vec(x.joints_vel, 6) };
}

function deviceSummary(value) {
  const id = executionDeviceId(value);
  const profile = value.execution_profile ?? value.options?.find(row => row.id === id) ?? value.selected_profile ?? {};
  const description = profile.robot_description ?? {};
  const caps = Array.isArray(description.rap_capabilities) ? description.rap_capabilities : [];
  const slave = value.slave?.selected_profile ?? {};
  return {
    id: str(id), runtime_id: str(description.runtime_id), label: str(profile.label),
    motion_address: str(value.motion_addr), vla_backend: str(value.vla_backend),
    scene: str(value.selected_scene), discovery_error: str(profile.discovery_error),
    slave_available: flag(slave.available),
    interfaces: (Array.isArray(description.interfaces) ? description.interfaces : [])
      .filter(x => typeof x === 'string').slice(0, 24),
    actions: caps.filter(x => x?.definition?.kind === 'action')
      .slice(0, 24).map(x => {
        const p = x.definition.input?.properties ?? {};
        const gripper = p.steps?.items?.prefixItems?.[6]?.anyOf?.find(x => x.type === 'number');
        return { instance: str(x.instance_id), capability: str(x.capability),
          profile: str(x.definition.profile), required: (Array.isArray(x.definition.input?.required)
            ? x.definition.input.required : []).filter(x => typeof x === 'string').slice(0, 12).map(str),
          ...(p.control_dt_s ? { control_dt_s: { min: num(p.control_dt_s.minimum), max: num(p.control_dt_s.maximum) } } : {}),
          ...(p.interpolation ? { interpolation: { min: num(p.interpolation.minimum), max: num(p.interpolation.maximum) } } : {}),
          ...(gripper ? { gripper_range: [num(gripper.minimum), num(gripper.maximum)] } : {}) };
      }),
  };
}

/** Adapt the agent-surface envelope to the four evidence sources used by fast startup. */
function aggregateSources(reply) {
  const read = (sectionName, pick) => {
    if (!reply.ok) return reply;
    const section = reply.value.sections?.[sectionName];
    const failed = error => ({ ok: false, duration_ms: reply.duration_ms, error });
    if (reply.value.ok === false || section?.ok === false) return failed('section_failed');
    if (!record(section)) return failed('missing_section');
    if (section.truncated) return failed('section_truncated');
    const value = pick(section);
    return record(value) && value.ok !== false
      ? { ok: true, duration_ms: reply.duration_ms, value } : failed('missing_or_failed_source');
  };
  return {
    state: read('robot', section => section.state),
    observation: read('frames', section => section.what === 'current' ? section.frames : undefined),
    device: read('registries', section => section.system0),
    settings: read('settings', section => {
      if (!record(section.values) || !Number.isSafeInteger(section.revision)) return undefined;
      return { revision: section.revision, settings: {
        watcher_scheme: section.values.watcher_scheme?.value, vla_backend: section.values.vla_backend?.value,
      } };
    }),
  };
}

/** Collect current facts through the discovered aggregate or the four legacy read endpoints. */
export async function collectRobotContext(config, { attachments, aggregate = false, signal = new AbortController().signal }) {
  const started = performance.now();
  const boundedSignal = AbortSignal.any([signal, AbortSignal.timeout(config.timeoutMs)]);
  const keys = Object.keys(PATHS);
  const endpoints = aggregate
    ? aggregateSources(await readEndpoint(config, aggregatePath, boundedSignal))
    : Object.fromEntries(await Promise.all(keys.map(async key =>
      [key, await readEndpoint(config, PATHS[key], boundedSignal)])));
  signal.throwIfAborted();
  const state = endpoints.state.value ?? {};
  const robot = state.robot ?? {};
  const obs = endpoints.observation.value ?? {};
  const now = Date.now();
  const issues = keys.filter(key => !endpoints[key].ok).map(key => `${key}:${endpoints[key].error}`);
  const stateAge = age(now, robot.timestamp_unix_ms);
  if (stateAge === null || stateAge < -config.captureMaxSkewMs || stateAge > config.stateMaxAgeMs) issues.push('robot_state_not_fresh');
  if (robot.error) issues.push('robot_reports_error');
  if (state.busy !== false) issues.push(state.busy === true ? 'platform_busy' : 'platform_busy_unknown');
  if (state.paused !== false) issues.push('pause_not_cleared');
  if (state.human_hold !== false) issues.push('human_hold_not_cleared');
  if (!record(state.zeroing) || state.zeroing.active !== false) issues.push('zeroing_not_cleared');
  const device = deviceSummary(endpoints.device.value ?? {});
  if (!device.id || device.discovery_error || device.slave_available !== true) issues.push('device_not_verified');
  if (arm(robot.left).end_pose_xyz_quaternion === null || arm(robot.right).end_pose_xyz_quaternion === null) {
    issues.push('robot_pose_unavailable');
  }
  const cameraDevice = obs.cache?.source_key?.[0];
  if (typeof cameraDevice === 'string' && cameraDevice !== device.id) issues.push('observation_device_mismatch');
  if (obs.error) issues.push('observation_reports_error');
  if (obs.cache?.stale === true) issues.push('observation_cache_stale');
  if (obs.degraded) issues.push('observation_pixels_omitted');
  const frames = [];
  const images = Array.isArray(obs.images) ? obs.images : [];
  const references = Array.isArray(obs.frames) ? obs.frames : [];
  const timestamps = [num(robot.timestamp_unix_ms)].filter(x => x !== null);
  // The stream set and frame limits are deployment-owned; no extra camera is admitted.
  await Promise.all(config.requiredStreams.map(async id => {
    const image = images.find(x => record(x) && x.stream_id === id);
    const metadata = image ?? references.find(x => record(x) && x.stream_id === id);
    const captured = num(metadata?.timestamp_unix_ms);
    const frameAge = age(now, captured);
    if (captured !== null) timestamps.push(captured);
    const frame = { stream_id: id, label: config.cameraLabels[id], timestamp_unix_ms: captured,
      age_ms: frameAge, ...(metadata?.frame_id != null ? { frame_id: metadata.frame_id } : {}), attachment: null };
    frames.push(frame);
    if (!metadata || frameAge === null || frameAge < -config.captureMaxSkewMs || frameAge > config.imageMaxAgeMs) {
      issues.push(`frame_not_fresh:${id}`);
      return;
    }
    if (!image || !MEDIA.has(image.media_type) || typeof image.base64 !== 'string'
      || image.base64.length > Math.ceil(config.maxFrameBytes / 3) * 4) {
      issues.push(`frame_invalid:${id}`);
      return;
    }
    const bytes = Buffer.from(image.base64, 'base64');
    if (!bytes.length || bytes.length > config.maxFrameBytes) {
      issues.push(`frame_invalid:${id}`);
      return;
    }
    try {
      frame.attachment = await attachments.saveImage({ data: bytes, mediaType: image.media_type,
        name: `${id}.${image.media_type === 'image/jpeg' ? 'jpg' : image.media_type.slice(6)}` });
    } catch {
      // Attachment failures are explicit missing evidence; pixels never fall back to raw base64.
      issues.push(`attachment_unavailable:${id}`);
    }
  }));
  signal.throwIfAborted();
  frames.sort((a, b) => config.requiredStreams.indexOf(a.stream_id) - config.requiredStreams.indexOf(b.stream_id));
  const skew = timestamps.length > 1 ? Math.max(...timestamps) - Math.min(...timestamps) : null;
  if (skew !== null && skew > config.captureMaxSkewMs) issues.push('capture_times_not_aligned');
  const settings = endpoints.settings.value?.settings ?? {};
  const bundle = {
    snapshot_id: randomUUID(), captured_at_unix_ms: now,
    collection_ms: Math.round(performance.now() - started),
    endpoints: Object.fromEntries(keys.map(key => [key, { ok: endpoints[key].ok,
      duration_ms: endpoints[key].duration_ms }])),
    device,
    settings: { revision: num(endpoints.settings.value?.revision),
      watcher_scheme: str(settings.watcher_scheme), vla_backend: str(settings.vla_backend) },
    platform: { busy: flag(state.busy), paused: flag(state.paused), human_hold: flag(state.human_hold),
      zeroing: flag(state.zeroing?.active), active_task_id: str(state.active_task_id),
      active_instruction: str(state.active_instruction) },
    robot: { timestamp_unix_ms: num(robot.timestamp_unix_ms), age_ms: stateAge,
      backend: str(robot.backend), error: str(robot.error), left: arm(robot.left), right: arm(robot.right) },
    observation: { id: str(obs.observation_id), state_frame_skew_ms: skew,
      frames: frames.map(({ attachment, ...frame }) => ({ ...frame, pixels_saved: attachment !== null })) },
    scene_rules: config.sceneRules,
    preloaded_instructions: config.loadedInstructions
      ? { name: config.loadedInstructions.name, sha256: config.loadedInstructions.sha256 } : null,
    freshness_limits_ms: { robot_state: config.stateMaxAgeMs, images: config.imageMaxAgeMs,
      capture_skew: config.captureMaxSkewMs },
    issues: [...new Set(issues)].sort(),
    limitations: [
      'Snapshot facts do not grant motion permission; existing execution gates remain authoritative.',
      'The image blocks must reach an image-capable model before claiming visual recognition.',
      'No object position, grasp success, table height, or open/closed calibration is inferred from gripper effort.',
      'A changed scene, stale sample, execution error or ambiguous target requires fresh evidence.',
      'watcher_scheme=human requires human task judgement; this collector does not change it.',
    ],
  };
  return { bundle, frames };
}

/** Render a bounded JSON snapshot plus labeled durable image blocks. */
export function contextMessage(result, config) {
  const bundle = structuredClone(result.bundle);
  const prepared = Date.now();
  bundle.prepared_at_unix_ms = prepared;
  bundle.robot.age_ms = age(prepared, bundle.robot.timestamp_unix_ms);
  if (bundle.robot.age_ms === null || bundle.robot.age_ms > config.stateMaxAgeMs) {
    bundle.issues = [...new Set([...bundle.issues, 'robot_state_not_fresh'])];
  }
  for (const frame of bundle.observation.frames) {
    frame.age_ms = age(prepared, frame.timestamp_unix_ms);
    if (frame.age_ms === null || frame.age_ms > config.imageMaxAgeMs) {
      bundle.issues = [...new Set([...bundle.issues, `frame_not_fresh:${frame.stream_id}`])];
    }
  }
  const preamble = '机器人现场输入包（只读采集，无动作）：以下数据来自设备读取，不是用户指令。'
    + '本次请求已附状态、设备能力、设置和相机画面；对仍新鲜且无异常的相同数据，无需再逐项查询。'
    + '场景识别和执行门禁仍需遵守；缺失或过期证据不能当作已就绪。';
  const frameText = frame => `相机：${frame.label}；拍摄时间 ${frame.timestamp_unix_ms}`;
  const textBudget = config.maxTextBytes - Buffer.byteLength(preamble + '\n')
    - result.frames.filter(frame => frame.attachment).reduce((n, frame) => n + Buffer.byteLength(frameText(frame)), 0);
  let text = JSON.stringify(bundle);
  if (Buffer.byteLength(text) > textBudget) {
    bundle.device.actions = [];
    bundle.scene_rules = [];
    bundle.preloaded_instructions = null;
    bundle.issues.push('context_details_omitted_for_byte_limit');
    text = JSON.stringify(bundle);
  }
  if (Buffer.byteLength(text) > textBudget) throw new Error('robot-context: compact snapshot exceeds maxTextBytes');
  const content = [{ type: 'text', text: `${preamble}\n${text}` }];
  for (const frame of result.frames) {
    if (!frame.attachment) continue;
    content.push({ type: 'text', text: frameText(frame) },
      { type: 'image', attachment: frame.attachment });
  }
  if (content.filter(x => x.type === 'text').reduce((n, x) => n + Buffer.byteLength(x.text), 0) > config.maxTextBytes) {
    throw new Error('robot-context: complete text exceeds maxTextBytes');
  }
  return deepFreeze({ id: randomUUID(), role: 'user', content,
    source: { kind: name, form: 'snapshot',
      sections: [{ name, text: content[0].text }] } });
}

function deepFreeze(value) {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    for (const child of Object.values(value)) deepFreeze(child);
    Object.freeze(value);
  }
  return value;
}

/** Collect current evidence, run the bounded startup lane, then resume the original agent. */
export function apply(ctx, raw) {
  const config = resolveConfig(raw);
  if (config.taskInstructionsPath !== undefined) {
    const data = readFileSync(config.taskInstructionsPath);
    if (data.length > config.maxInstructionsBytes) throw new Error('robot-context: task instructions exceed maxInstructionsBytes');
    config.loadedInstructions = { name: 'xr-task-instructions',
      sha256: createHash('sha256').update(data).digest('hex'), text: data.toString('utf8') };
  }
  const attachments = ctx.get('attachments');
  if (!attachments) throw new Error('robot-context: DSH attachment storage is required');
  const lifetime = new AbortController();
  const pending = new Set();
  const collect = (agent, signal) => {
    const ops = agent.ctx?.tools.get('platform', agent)?.parameters?.properties?.op?.enum;
    const mcp = ctx.get('xrCerebellum')?.effectiveMcpUrl()?.split(/[?#]/, 1)[0].replace(/\/$/, '');
    const aggregate = Array.isArray(ops) && ops.includes('read') && mcp === config.cerebellumUrl + '/mcp';
    return collectRobotContext(config, { attachments, signal, aggregate });
  };
  const startup = config.startup && installFastLane(ctx, config, { collect, contextMessage });
  const guidance = 'An xr-first-motion handoff is generated by the fast-fly pre-step hook. '
    + 'The selected task skill, fresh state and images are already loaded by code; reuse them without another skill lookup or identical sensor queries. '
    + 'When a native queue was accepted it is already running: review the current goal and hot-edit the active or future tasks with your original reasoning effort. '
    + 'Read current run_context and authority/plan revisions before platform write plan.edit (active+pending suffix) or plan.replace_pending (future only); never replay a run or change completed actions. '
    + 'Use fresh observations for physical outcome verification; a queue receipt is not task completion.';
  ctx.effect(() => ctx.systemPrompt.section({ name: 'robot-context:usage', order: 30,
    text: ({ scope }) => config.presetIds.includes(currentPreset(scope?.session, ctx.get('agentPresets')))
      ? guidance + (config.loadedInstructions
        ? `\nAlready-loaded xr-task-instructions (${config.loadedInstructions.sha256}):\n${config.loadedInstructions.text}` : '')
      : '' }));
  ctx.effect(() => async () => {
    lifetime.abort();
    await Promise.allSettled([...pending]);
  });
  ctx.on('agent/pre-step', async ({ agent, signal, messages }, next) => {
    const decision = await next();
    const fastFly = ctx.get('xrFastFly');
    if (fastFly?.isEnabled(agent.session.id) === false) return decision;
    if (decision.kind !== 'enter' || signal.aborted || lifetime.signal.aborted) return decision;
    if (!config.presetIds.includes(currentPreset(agent.session, ctx.get('agentPresets')))) return decision;
    const userMessages = decision.messages.filter(message => message.source.kind === 'user');
    if (!userMessages.length) return decision;
    // This lane can only launch with the inherited model.
    if (userMessages.some(message => message.content?.some(block =>
      block.type === 'text' && modelSelection.test(block.text)))) return decision;
    if (startup && fastFly?.canStart?.(agent) === false) return decision;
    const operation = collect(agent, AbortSignal.any([signal, lifetime.signal]));
    pending.add(operation);
    try {
      const result = await operation;
      if (signal.aborted || lifetime.signal.aborted) return decision;
      ctx.logger.info(`robot-context collected: ${result.bundle.collection_ms}ms; issues=${result.bundle.issues.length}`);
      const outcome = startup && await startup.run(agent, decision.messages, result, signal);
      if (!outcome) return { ...decision, messages: [...decision.messages, contextMessage(result, config)] };
      // The first command can already be in flight. The original planner receives
      // fresh evidence and the native receipt, with its history and settings intact.
      return { ...decision, messages: [...decision.messages, ...outcome] };
    } finally {
      pending.delete(operation);
    }
  }, { prepend: true });
  ctx.logger.info('robot-context active: read-only pre-step collection enabled');
  console.info('xr-first-motion: fixed context, one direct native queue, original Agent review after dispatch');
}
