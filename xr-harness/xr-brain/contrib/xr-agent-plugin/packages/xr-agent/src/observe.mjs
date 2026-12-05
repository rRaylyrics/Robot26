/** Supervise an owned run with the read routes advertised by this installation. */
import { mcpCallTool } from './mcp.mjs';
import { evidenceMetadata } from './feedback.mjs';

export function observationMode(granted) {
  const platform = granted.find(spec => spec.name === 'platform');
  if (!platform || !granted.some(spec => spec.name === 'look')) return undefined;
  const ops = platform.inputSchema?.properties?.op?.enum;
  if (!Array.isArray(ops)) return { combined: false, pipeline: false };
  if (!ops.includes('run_context')) return undefined;
  const pipeline = granted.find(spec => spec.name === 'pipeline');
  const children = pipeline?.inputSchema?.properties?.steps?.items?.properties?.tool?.enum;
  return {
    pipeline: Array.isArray(children) && ['platform', 'look'].every(name => children.includes(name)),
    combined: ['snapshot', 'read'].every(op => ops.includes(op)),
  };
}

function unpack(reply, partial = false) {
  let value = reply?.structuredContent;
  if (!value) {
    for (const block of reply?.content ?? []) if (block.type === 'text') {
      try { value = JSON.parse(block.text); break; } catch { /* other explanatory text */ }
    }
  }
  if (!value || ((reply.isError || value.ok === false) && !(partial && Array.isArray(value.trace)))) {
    throw new Error(value?.error ?? 'Missing platform observation result');
  }
  return value;
}

function evidenceFor(id, value) {
  const run = value?.sections?.run_context ?? value;
  if (run?.found === false || (run?.task_id ?? run?.run_id) !== id) {
    throw new Error('Observation did not resolve the owned run');
  }
  const terminal = [run.state?.status, run.state?.phase, run.runtime?.phase, run.result?.status].some(status =>
    ['stopped', 'terminated', 'finished', 'completed', 'complete', 'failed', 'cancelled', 'canceled', 'error'].includes(status));
  return { run_context: run, terminal, views: [], attachments: [] };
}

const imageExtensions = new Map(Object.entries({
  'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif',
}));
const imagesOf = reply => (reply.content ?? []).filter(block => block.type === 'image');

function addView(evidence, what, value, blocks, step, snapshot) {
  const frames = value?.sections?.frames ?? value;
  const id = evidence.run_context.task_id ?? evidence.run_context.run_id;
  const issue = reason => evidence.views.push({ what, missing_reason: reason });
  if (!frames?.frames || frames.what && frames.what !== what) return issue(frames?.error ?? 'Missing requested frame section');
  if (frames.status?.task_id !== id || (snapshot && snapshot.status?.task_id !== id)) {
    return issue('Scene is not attributed to the owned run');
  }
  if (what === 'current' && (frames.frames.cache?.stale === true || frames.frames.stale === true)) {
    return issue('Current camera cache is stale');
  }
  const view = { ...evidenceMetadata(frames), what };
  evidence.views.push(view);
  const rows = frames.frames.images ?? [];
  if (!Array.isArray(rows) || !rows.length) {
    view.missing_reason ??= frames.frames.error ?? 'No inline frames available';
    return;
  }
  const offset = step?.image_offset ?? 0, count = step?.image_count ?? blocks.length;
  const indexed = step !== undefined || rows.some(row => Number.isInteger(row?.image_index));
  if ((step && (!Number.isInteger(step.image_offset) || !Number.isInteger(step.image_count)))
      || offset < 0 || count < 0 || offset + count > blocks.length || (!indexed && rows.length !== count)) {
    view.missing_reason ??= 'Image blocks could not be matched to frame metadata';
    return;
  }
  let delivered = 0;
  for (const [ordinal, row] of rows.entries()) {
    const index = indexed ? row?.image_index : ordinal;
    if (!Number.isInteger(index) || index < offset || index >= offset + count) continue;
    const block = blocks[index];
    const extension = imageExtensions.get(block.mimeType) ?? 'bin';
    evidence.attachments.push({ ...evidenceMetadata(row), name: `${what}-${ordinal + 1}.${extension}`,
      type: block.mimeType, data: block.data });
    delivered++;
  }
  if (delivered < rows.length) view.missing_reason ??= 'Some frame rows have no inline image block';
}

export function runObserver(endpoint, timeoutMs, mode = {}) {
  return async (id, { signal, historyFrames, historySeconds }) => {
    const call = (name, args) => mcpCallTool(endpoint, name, args, timeoutMs, signal);
    const context = { op: 'run_context', params: { task_id: id, include_frames: 'none' } };
    const recent = { what: 'recent', streams: 'camera_front', last_s: historySeconds,
      fps: historyFrames / historySeconds, max_frames: historyFrames, return_images: 'inline' };
    const current = { what: 'current', return_images: 'inline' };
    const views = historyFrames > 0 ? [current, recent] : [current];
    if (mode.pipeline && (historyFrames > 0 || !mode.combined)) {
      const reply = await call('pipeline', { steps: [
        { tool: 'platform', arguments: context }, ...views.map(args => ({ tool: 'look', arguments: args })),
      ], collect_images: 24, include_steps: true, on_error: 'continue' });
      const { trace } = unpack(reply, true);
      const stepAt = index => trace?.find(step => step.index === index);
      const first = stepAt(0);
      if (!first?.ok) throw new Error(first?.error ?? 'Missing run context in pipeline');
      const evidence = evidenceFor(id, first.output);
      const blocks = imagesOf(reply);
      for (const [i, { what }] of views.entries()) {
        const step = stepAt(i + 1);
        if (step?.ok) addView(evidence, what, step.output, blocks, step);
        else evidence.views.push({ what, missing_reason: step?.error ?? step?.output?.error ?? 'Missing pipeline step' });
      }
      return evidence;
    }
    const combined = mode.combined;
    const reply = await call('platform', combined ? { op: 'read',
      params: { sections: 'snapshot,run_context,frames', task_id: id, include_frames: 'inline' } } : context);
    const value = unpack(reply);
    const evidence = evidenceFor(id, value);
    for (const args of views) {
      try {
        if (combined && args === current) {
          addView(evidence, args.what, value, imagesOf(reply), undefined, value.sections?.snapshot ?? {});
        } else {
          const camera = await call('look', args);
          addView(evidence, args.what, unpack(camera), imagesOf(camera));
        }
      } catch (error) {
        if (signal.aborted) throw error;
        evidence.views.push({ what: args.what, missing_reason: String(error) });
      }
    }
    return evidence;
  };
}
