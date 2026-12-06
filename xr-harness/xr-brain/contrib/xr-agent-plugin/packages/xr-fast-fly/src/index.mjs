/** Per-session direct startup; the original Agent resumes after native dispatch. */
import z from '@deepseek-ai/schemastery';
import * as FirstMotion from './dsh-first-motion/index.mjs';
export const name = 'xr-fast-fly';
export const inject = ['agents', 'tools', 'attachments', 'systemPrompt', 'llm', 'xrCerebellum', 'xrRuntime', 'settings', 'webServer'];
export const Config = z.object({
  enabled: z.boolean().volatile().default(true).description('Enable direct fast startup followed by normal Agent review.'),
  sessionModes: z.dict(z.boolean()).volatile().default({}).hidden(true).description('Per-session overrides; absent sessions follow the enabled master switch.'),
  cerebellumUrl: z.string().default('').description('Empty follows the XR connection panel.'),
  startupProvider: z.string().default('inherit').description('Startup provider, or inherit the current parent model route.'),
  startupModel: z.string().default('inherit').description('Image-capable startup model, or inherit the current parent route.'),
  reasoningEffort: z.union(['off', 'low']).default('off'),
  startupMaxTokens: z.number().step(1).min(256).default(2048).description('Maximum output tokens for the single startup request.'),
  startupTimeoutMs: z.number().min(100).default(30000),
  requestTimeoutMs: z.number().min(100).default(4000),
  hedgeEnabled: z.boolean().default(false).description('Race a second complete response after the configured delay; at most one queue is submitted.'),
  hedgeAfterMs: z.number().min(1).default(2000),
  stateMaxAgeMs: z.number().min(1).default(2000),
  imageMaxAgeMs: z.number().min(1).default(2000),
  captureMaxSkewMs: z.number().min(1).default(1000),
  maxPlanSteps: z.number().step(1).min(1).max(20).default(8),
  requiredStreams: z.array(z.string()).default(['camera_front', 'camera_left', 'camera_right']),
  sceneRules: z.array(z.string()).default([]),
});

export function startupConfig(c, url) {
  return { cerebellumUrl: url, presetIds: ['xr-agent'], timeoutMs: c.requestTimeoutMs,
    maxResponseBytes: 8388608, maxFrameBytes: 2097152, maxTextBytes: 16384, maxInstructionsBytes: 32768,
    stateMaxAgeMs: c.stateMaxAgeMs, imageMaxAgeMs: c.imageMaxAgeMs, captureMaxSkewMs: c.captureMaxSkewMs,
    requiredStreams: c.requiredStreams, cameraLabels: { camera_front: '机身正前方', camera_left: '左腕相机', camera_right: '右腕相机' },
    sceneRules: c.sceneRules,
    startup: { reasoningEffort: c.reasoningEffort, provider: c.startupProvider, model: c.startupModel,
      timeoutMs: c.startupTimeoutMs, maxTokens: c.startupMaxTokens, maxHumanBytes: 16384, maxAssistantBytes: 4096, maxContextBytes: 49152,
      hedgeEnabled: c.hedgeEnabled, hedgeAfterMs: c.hedgeAfterMs, maxMemoryBytes: 24576,
      maxTaskCharacters: 512, maxPlanSteps: c.maxPlanSteps, maxPlanBytes: 16384, maxStepCharacters: 200 } };
}

function queueReadiness(schemaFor) {
  const motion = schemaFor('motion');
  if (!motion || !schemaFor('platform') || !schemaFor('look')) return 'tools_pending';
  const operations = motion.properties?.op?.enum;
  return Array.isArray(operations) && !operations.includes('run') ? 'queue_unavailable' : '';
}

export async function apply(ctx, c) {
  let mounted = [], previous = '', closed = false;
  let updates = Promise.resolve();
  const recent = [];
  const controllers = new Map();
  const connection = ctx.get('xrCerebellum');
  const officialClient = Boolean(process.env.XR_EX001_CLIENT_URL?.trim());
  const masterEnabled = () => !closed && !officialClient && c.enabled.get();
  const enabledFor = sessionId => masterEnabled() && (!sessionId || c.sessionModes.get()[sessionId] !== false);
  const toolReadiness = agent => {
    const hosts = [...(ctx.get('xrRuntime').toolHosts?.values() ?? [])]
      .filter(host => host.endpoint === connection.effectiveMcpUrl());
    if (!hosts.length) return 'tools_pending';
    if (agent) return queueReadiness(name => agent.ctx.tools.get(name, agent)?.parameters);
    const reasons = hosts.map(host => queueReadiness(name => host.schemas?.get(name) ?? (host.tools.includes(name) ? {} : undefined)));
    if (reasons.includes('')) return '';
    return reasons.includes('queue_unavailable') ? 'queue_unavailable' : 'tools_pending';
  };
  const state = sessionId => {
    const enabled = enabledFor(sessionId);
    const reason = officialClient ? 'ex001_client_mode' : !enabled ? 'disabled' : !connection.getUrl() ? 'unconfigured'
      : toolReadiness(sessionId && ctx.get('agents').get(sessionId)) || (mounted.length !== 1 ? 'loading' : '');
    return { enabled, masterEnabled: masterEnabled(), ready: !reason, reason_code: reason,
      reason: ({ ex001_client_mode: 'EX001 官方 Client 模式使用逐步观测和执行',
        disabled: '已关闭快启动，使用普通规划', unconfigured: '尚未配置平台连接',
        tools_pending: '等待平台工具就绪', queue_unavailable: '当前工具权限未授予 motion.run，使用普通规划', loading: '正在加载快飞' })[reason] ?? '',
      recent: recent.filter(event => !sessionId || event.parent_session_id === sessionId).slice(-12) };
  };
  ctx.provide('xrFastFly', { isEnabled: enabledFor, canStart: agent => !officialClient && !toolReadiness(agent), whenSettled: () => updates, state,
    sessionSignal(sessionId) {
      if (!controllers.has(sessionId)) controllers.set(sessionId, new AbortController());
      const controller = controllers.get(sessionId);
      if (!enabledFor(sessionId)) controller.abort();
      return controller.signal;
    },
    record(value) {
      const keys = ['event', 'parent_session_id', 'child_session_id', 'started_ms', 'parent_turn_start_ms', 'snapshot_collection_ms',
        'kind', 'reason', 'fallback_reason', 'evidence_issues', 'submission_attempted', 'elapsed_ms', 'tool', 'native_task_id', 'status'];
      const entry = Object.fromEntries(keys.filter(key => value[key] !== undefined).map(key => [key, value[key]]));
      // This read-only status route is not a Session transcript. Keep only
      // machine reason codes; model explanations can quote private scene/task
      // content and remain in the authenticated Session journal instead.
      for (const key of ['reason', 'fallback_reason']) if (typeof entry[key] === 'string'
          && !/^[a-z0-9_.:-]{1,96}$/i.test(entry[key])) entry[key] = 'model_requested_full_planning';
      recent.push({ at_ms: Date.now(), ...entry });
      if (recent.length > 32) recent.shift();
    } });
  ctx.effect(() => ctx.get('webServer').register({ kind: 'exact', path: '/xr-fast-fly/state',
    handler(req, res) {
      if (req.method !== 'GET') { res.writeHead(405, { allow: 'GET' }); res.end(); return; }
      res.writeHead(200, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
      res.end(JSON.stringify(state(new URL(req.url, 'http://localhost').searchParams.get('sessionId'))));
    } }));
  const update = () => {
    updates = updates.then(async () => {
      if (closed) return;
      for (const [sessionId, controller] of controllers) if (!enabledFor(sessionId)) {
        controller.abort(); controllers.delete(sessionId);
      }
      const url = (c.cerebellumUrl || connection.getUrl()).replace(/\/cerebellum\/?$/, '').replace(/\/$/, '');
      const key = JSON.stringify([masterEnabled(), url]);
      if (key === previous) return;
      for (const fiber of mounted.reverse()) await fiber.dispose();
      mounted = []; previous = key;
      if (!masterEnabled() || !url) return;
      try {
        mounted.push(await ctx.plugin(FirstMotion, startupConfig(c, url)));
      } catch (error) {
        for (const fiber of mounted.reverse()) await fiber.dispose();
        mounted = []; previous = '';
        throw error;
      }
    });
    return updates;
  };
  const schedule = () => { update().catch(error => ctx.logger.error(error)); };
  ctx.effect(() => connection.subscribe(schedule));
  ctx.on('settings/document-updated', ns => { if (ns === name) schedule(); });
  ctx.effect(() => async () => {
    closed = true;
    for (const controller of controllers.values()) controller.abort();
    controllers.clear();
    await updates.catch(error => ctx.logger.warn(error));
    for (const fiber of mounted.reverse()) await fiber.dispose();
  });
  await update();
}
