/** The integrated platform's one-shot model requests use Brain's live model route. */
import { timingSafeEqual } from 'node:crypto';

const MAX_BODY_BYTES = 16 * 1024 * 1024;
const MAX_CONCURRENT = 16;
const LOOPBACK = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);

function send(res, status, payload) {
  if (res.destroyed) return;
  res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
  res.end(JSON.stringify(payload));
}

async function readInput(req) {
  const size = Number(req.headers['content-length']);
  if (!Number.isSafeInteger(size) || size < 1 || size > MAX_BODY_BYTES) return;
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = JSON.parse(Buffer.concat(chunks, size).toString('utf8'));
  const scoreChoice = body?.vision_protocol === 'p12a';
  const system = scoreChoice && body?.messages?.[0];
  if (scoreChoice && (system?.role !== 'system' || typeof system.content !== 'string')) return;
  const user = body?.messages?.length === (scoreChoice ? 2 : 1) && body.messages.at(-1);
  const content = user?.role === 'user' ? user.content : undefined;
  const parts = typeof content === 'string' ? [{ type: 'text', text: content }] : content;
  if (!Array.isArray(parts) || !parts.length) return;
  const wire = [];
  const images = [];
  const ordered = [];
  for (const part of parts) {
    if (part?.type === 'text' && typeof part.text === 'string') {
      const text = { type: 'text', text: part.text };
      ordered.push(text);
      wire.push(text);
      continue;
    }
    const url = part?.type === 'image_url' ? part.image_url?.url : undefined;
    const match = typeof url === 'string' && /^data:(image\/(?:png|jpeg|webp|gif));base64,([a-zA-Z0-9+/]+={0,2})$/.exec(url);
    if (!match) return;
    ordered.push(images.length);
    wire.push({ type: 'image_url', image_url: { url } });
    images.push({ mediaType: match[1], data: Buffer.from(match[2], 'base64') });
  }
  if (scoreChoice && images.length !== 10) return;
  return { images, ordered, thinking: body.thinking?.type === 'enabled',
    choiceMessages: scoreChoice ? [{ role: 'system', content: system.content }, { role: 'user', content: wire }] : undefined };
}

async function infer(call, attachments, input, signal) {
  const complete = async refs => {
    signal.throwIfAborted();
    const content = input.ordered.map(part => typeof part === 'number'
      ? { type: 'image', attachment: refs[part] } : part);
    const text = [];
    let reason;
    let usage;
    for await (const chunk of call.stream({ ...call.config, messages: [{ role: 'user', content }], signal })) {
      if (chunk.type === 'block-end' && chunk.block.type === 'text') text.push(chunk.block.text);
      if (chunk.type === 'usage') usage = chunk.usage;
      if (chunk.type === 'finish') reason = chunk.reason;
    }
    if (reason?.kind !== 'stop' && reason?.kind !== 'max-tokens') {
      const status = reason?.failure?.status;
      return { status: status >= 400 && status <= 599 ? status : 502, body: { error: 'brain_model_request_failed' } };
    }
    return { status: 200, body: {
      model: call.config.model,
      choices: [{ message: { content: text.join('') }, finish_reason: reason.kind === 'max-tokens' ? 'length' : 'stop' }],
      ...(usage && { usage: {
        prompt_tokens: usage.inputTokens + (usage.cacheReadTokens ?? 0) + (usage.cacheWriteTokens ?? 0),
        completion_tokens: usage.outputTokens,
        completion_tokens_details: { reasoning_tokens: usage.reasoningTokens },
      } }),
    } };
  };
  return input.images.length ? attachments.withRequestImages(input.images, complete) : complete([]);
}

/**
 * Create a loopback handler authenticated with the managed stack's shared service token.
 * @param ctx - Brain context containing the current default and provider runtime.
 * @param token - per-supervisor service token.
 * @param options - Use the text-only endpoint without requiring vision support.
 * @returns HTTP handler for readiness and one-shot inference.
 */
export function visionHandler(ctx, token, { textOnly = false } = {}) {
  const expected = Buffer.from('Bearer ' + token);
  let active = 0;
  return async (req, res) => {
    const actual = Buffer.from(req.headers.authorization ?? '');
    if (!LOOPBACK.has(req.socket.remoteAddress) || actual.length !== expected.length || !timingSafeEqual(actual, expected)) {
      send(res, 404, { error: 'not_found' });
      return;
    }
    if (req.method !== 'GET' && req.method !== 'POST') {
      send(res, 405, { error: 'method_not_allowed' });
      return;
    }
    if (active >= MAX_CONCURRENT) {
      send(res, 429, { error: 'brain_vision_busy' });
      return;
    }
    active++;
    const disconnected = new AbortController();
    res.once('close', () => disconnected.abort());
    const signal = AbortSignal.any([disconnected.signal, AbortSignal.timeout(req.method === 'GET' ? 4000 : 120000)]);
    try {
      const llm = ctx.get('llm');
      const route = ctx.get('agentDefaultModel')?.currentSelection();
      const attachments = ctx.get('attachments');
      if (!llm || !route?.provider || !route.model || (!textOnly && !attachments?.withRequestImages)) {
        send(res, 503, { error: 'brain_vision_unavailable' });
        return;
      }
      const input = req.method === 'POST' ? await readInput(req) : undefined;
      if (req.method === 'POST' && (!input || (textOnly && input.images.length))) {
        send(res, 400, { error: 'invalid_vision_request' });
        return;
      }
      const call = await llm.prepareCall({ provider: route.provider, model: route.model }, signal, (_controls, info) => {
        const reasoningEffort = input?.thinking
          ? (route.reasoningEffort === 'off' ? info.reasoning?.defaultEffort : route.reasoningEffort)
          : info.reasoning?.efforts.find(effort => effort.id === 'off')?.id;
        return reasoningEffort === undefined ? {} : { reasoningEffort };
      });
      if (!call.inputModalities?.includes(textOnly ? 'text' : 'image')) {
        send(res, 422, { error: textOnly ? 'brain_model_requires_text' : 'brain_model_requires_vision' });
        return;
      }
      if (!input) {
        send(res, 200, { provider: route.provider, model: route.model });
        return;
      }
      if (input.choiceMessages) {
        const scored = await call.scoreVisionChoice?.(input.choiceMessages, signal);
        if (!scored || [400, 404, 405, 422, 501].includes(scored.status)) {
          await scored?.body?.cancel();
          send(res, 501, { error: 'p12a_unsupported' });
        } else if (!scored.ok) {
          await scored.body?.cancel();
          send(res, scored.status, { error: 'brain_model_request_failed' });
        } else {
          send(res, 200, { expected_model: call.config.model, completion: await scored.json() });
        }
        return;
      }
      const { status, body } = await infer(call, attachments, input, signal);
      send(res, status, body);
    } catch (error) {
      const invalid = error instanceof SyntaxError || error?.name === 'AttachmentError';
      send(res, invalid ? 400 : 503, { error: invalid ? 'invalid_vision_request' : 'brain_vision_unavailable' });
    } finally {
      active--;
    }
  };
}
