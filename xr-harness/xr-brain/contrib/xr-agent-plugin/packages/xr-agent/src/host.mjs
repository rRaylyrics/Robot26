/** Dynamic platform tools, dispatched inside DSH's executor. */
import { randomUUID } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';
import { classifyTool, pipelineChild } from './classify.mjs';
import { mcpCallTool, mcpListTools } from './mcp.mjs';
import { runObserver, observationMode } from './observe.mjs';
function resourceMetadata(resource) {
  const { name, title, description, mimeType, size } = resource;
  let { uri } = resource;
  // Data URIs embed their payload. Keep the media type without putting bytes in model text.
  if (typeof uri === 'string' && /^data:/i.test(uri)) {
    const comma = uri.indexOf(',');
    uri = comma > 0 && comma < 160 ? uri.slice(0, comma) + ',…' : 'data:…';
  }
  return JSON.stringify({ name, title, uri, description, mimeType, size });
}

function base64Size(data) {
  return typeof data === 'string' ? Buffer.byteLength(data, 'base64') : undefined;
}

function describeContent(block) {
  switch (block?.type) {
    case 'resource_link':
      return `Resource link: ${resourceMetadata(block)}`;
    case 'resource': {
      const resource = block.resource ?? {};
      if (typeof resource.text === 'string')
        return `Embedded text resource: ${resourceMetadata(resource)}\n${resource.text}`;
      return `Embedded binary resource (metadata only): ${resourceMetadata({
        ...resource, size: resource.size ?? base64Size(resource.blob),
      })}`;
    }
    case 'audio':
      return `Audio (metadata only): ${resourceMetadata({ mimeType: block.mimeType ?? 'unknown media type', size: base64Size(block.data) })}`;
    case 'image':
      return `Image (attachment store unavailable): ${block.mimeType ?? 'unknown media type'}`;
    default:
      return `[unsupported MCP content type: ${block?.type ?? 'unknown'}]`;
  }
}

function mirrorsStructuredValue(text, value) {
  try { return isDeepStrictEqual(JSON.parse(text), value); }
  catch { return false; }
}

/** Keep the native value for callers and project additional MCP content into model-visible blocks. */
export async function canonicalResult(result, attachments) {
  const blocks = Array.isArray(result.content) ? result.content : [];
  const texts = blocks.filter(b => b?.type === 'text' && typeof b.text === 'string').map(b => b.text);
  const structured = result.structuredContent !== undefined;
  let value = result.structuredContent;
  if (!structured) {
    value = texts.length ? { text: texts.join('\n') } : {};
    if (texts.length === 1) {
      try { value = JSON.parse(texts[0]) ?? value; } catch { /* plain text */ }
    }
  }

  const images = [], supplemental = [];
  for (const block of blocks) {
    if (block?.type === 'image' && attachments) {
      const attachment = await attachments.saveImage({ data: Buffer.from(block.data, 'base64'), mediaType: block.mimeType });
      const image = { type: 'image', attachment };
      images.push(image);
      supplemental.push(image);
      continue;
    }
    if (block?.type === 'text' && (!structured || typeof block.text !== 'string' || mirrorsStructuredValue(block.text, value))) continue;
    const text = block?.type === 'text' ? block.text : describeContent(block);
    supplemental.push({ type: 'text', text });
  }
  const output = { ok: result.isError !== true && value?.ok !== false, value, images };
  if (supplemental.length > images.length) output.supplemental = supplemental;
  if (result.isError === true) {
    const messages = [...texts, ...supplemental.filter(item => item.type === 'text').map(item => item.text)];
    output.error = [...new Set(messages)].join('\n') || 'platform_tool_failed';
  }
  return output;
}
/** Resolve XR write admission from the same effective session policy as the permission selector. */
function sessionWritePolicy(ctx, session, fastFlyStartup = false) {
  const presets = ctx.get('permissionPresets');
  const name = presets?.current(session);
  const sandbox = ctx.get('sandboxPolicy');
  if (name === 'read-only' || (sandbox?.overrideOf(session) ?? sandbox?.defaultMode) === 'read-only') return 'read-only';
  if (name === 'danger-full-access') {
    const spec = presets.resolve(name);
    if (spec.sandbox === 'danger-full-access' && spec.approval === 'never') return 'direct';
  }
  if (fastFlyStartup && name === 'workspace-write' && presets.resolve(name).sandbox === 'workspace-write') return 'direct';
  return 'approval';
}

export async function hostPlatformTools(ctx, config, runtime) {
  const connection = ctx.get('xrCerebellum');
  const endpoint = () => connection ? connection.effectiveMcpUrl()
    : (config.cerebellumUrl ? config.cerebellumUrl.replace(/\/+$/, '') + config.mcpPath : '');
  if (!endpoint()) return [];
  const installedEndpoint = endpoint();
  const controller = new AbortController();
  ctx.effect(() => () => controller.abort());
  const specs = await mcpListTools(endpoint(), config.timeoutMs, controller.signal);
  const permitted = name => !config.toolDenylist.includes(name)
    && (!config.toolAllowlist.length || config.toolAllowlist.includes(name));
  const discovered = new Set(specs.map(spec => spec.name));
  const granted = specs.filter(spec => permitted(spec.name));
  const mode = observationMode(granted);
  const schemas = new Map(granted.map(spec => [spec.name, spec.inputSchema ?? {}]));
  const host = { endpoint: installedEndpoint, tools: [...schemas.keys()], schemas, at_ms: Date.now() };
  runtime.toolHosts ??= new Map();
  ctx.effect(() => { runtime.toolHosts.set(host, host); return () => runtime.toolHosts.delete(host); });
  for (const spec of granted) {
    ctx.effect(() => ctx.tools.register({ name: spec.name, description: spec.description ?? spec.name,
      parameters: spec.inputSchema ?? { type: 'object', properties: {} },
      output: { schema: { type: 'object', additionalProperties: true },
        render: (_args, result) => [
          { type: 'text', text: JSON.stringify(Object.hasOwn(result, 'value') ? result.value : result) },
          ...(result.supplemental ?? result.images ?? []),
        ] },
      async execute(args, exec) {
        if (endpoint() !== installedEndpoint) throw new Error("XR platform changed; retry only after inspecting the new connection.");
        if (spec.name === 'pipeline' && Array.isArray(args.steps)) {
          for (const step of args.steps) {
            const child = pipelineChild(step, discovered);
            if (child && !permitted(child)) throw new Error(`Pipeline tool ${child} is disabled by the XR tool filter.`);
          }
        }
        const kind = classifyTool(spec.name, args);
        if (kind === 'write') {
          if (runtime.uncertainWrite) throw new Error('An XR write has an unknown acknowledgement. Read a current platform snapshot or stop before another write.');
          const refused = runtime.discipline.writeRefusal();
          if (refused) throw new Error(refused);
          if (runtime.writeInFlight) throw new Error('Another XR write is awaiting acknowledgement; reconcile before retrying.');
          const session = exec.agent?.session;
          if (!session) throw new Error('XR writes require an active session and its approval channel.');
          const startup = runtime.fastFlyStartup?.getStore();
          const fastFlyStartup = startup?.session === session && startup.callId === exec.callId
            && typeof exec.callId === 'string' && spec.name === 'motion' && args.op === 'run' && args.params?.mode === 'queue';
          const policy = sessionWritePolicy(ctx, session, fastFlyStartup);
          if (policy === 'read-only') throw new Error('This session is read-only. XR platform writes are disabled.');
          if (policy === 'approval') {
            const approval = ctx.get('approval');
            if (!approval) throw new Error('XR write requires an available session approval channel.');
            const result = await approval.request({ agent: exec.agent, toolName: spec.name, callId: exec.callId,
              reason: 'Approve this XR platform write.', signal: exec.signal });
            if (result !== 'allowed-once') throw new Error('XR platform write was not approved.');
            if (sessionWritePolicy(ctx, session) === 'read-only') throw new Error('This session is read-only. XR platform writes are disabled.');
          }
          if (endpoint() !== installedEndpoint) throw new Error("XR platform changed; retry only after inspecting the new connection.");
          if (runtime.writeInFlight) throw new Error('Another XR write started during approval.');
        }
        const signal = AbortSignal.any([exec.signal, controller.signal]);
        signal.throwIfAborted();
        let request = args;
        if (spec.name === 'motion' && args.op === 'run') {
          const requestId = args.params?.request_id || randomUUID();
          request = { ...args, params: { ...args.params, request_id: requestId } };
          runtime.own(requestId, exec.agent);
        }
        const brainSessionId = exec.agent?.session?.id;
        const canStartRecording = spec.name === 'recording_start' || spec.name === 'motion_run'
          || (spec.name === 'platform' && args.op === 'recording_start')
          || (spec.name === 'motion' && args.op === 'run')
          || (spec.name === 'pipeline' && kind === 'write');
        const metadata = canStartRecording && brainSessionId ? { 'xr/brain_session_id': brainSessionId } : undefined;
        if (kind === 'write') runtime.writeInFlight = true;
        let acknowledged = false;
        try {
          const reply = await mcpCallTool(installedEndpoint, spec.name, request, config.timeoutMs, signal, metadata);
          acknowledged = true;
          const result = await canonicalResult(reply, ctx.get('attachments'));
          if (!result.ok) throw new Error(result.error ?? JSON.stringify(result.value));
          runtime.discipline.record(kind, true);
          if (spec.name === 'motion' && args.op === 'run') {
            const id = result.value.task_id ?? result.value.taskId ?? result.value.run_id;
            runtime.own(id, exec.agent);
            // The installation owns supervision beyond the originating tool/turn signal.
            // Endpoint teardown aborts it; a finished model turn does not.
            if (mode) {
              runtime.watch?.(id, exec.agent, runObserver(installedEndpoint, config.timeoutMs, mode), controller.signal);
            }
          }
          if (kind === 'safety' || (spec.name === 'platform' && ['snapshot', 'run_context'].includes(args.op))) runtime.uncertainWrite = false;
          return result;
        } catch (error) {
          if (kind === 'write' && !acknowledged) runtime.uncertainWrite = true;
          runtime.discipline.record(kind, false); throw error;
        }
        finally { if (kind === 'write') runtime.writeInFlight = false; }
      },
    }));
  }
  return specs;
}
