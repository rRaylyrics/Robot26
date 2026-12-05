/** Passive camera previews are cheap; source files remain byte-for-byte recoverable. */
import sharp from 'sharp';
import { z } from 'zod';
import { isExecutionFeedbackSource } from './feedback-source.mjs';

export async function savePreview(file, data, attachments, jpegQuality) {
  const original = await attachments.saveFile({ data, name: file.name || 'camera-original.jpg' });
  const path = attachments.fileHostPath(original);
  const source = { ...original, ...(path ? { path } : {}) };
  try {
    const { data: encoded, info } = await sharp(data, { limitInputPixels: attachments.imageLimits?.maxImagePixels ?? 64_000_000 })
      .rotate().jpeg({ quality: jpegQuality }).toBuffer({ resolveWithObject: true });
    const preview = await attachments.saveImage({ data: encoded, mediaType: 'image/jpeg', name: file.name });
    return { preview, original: source,
      width: preview.width ?? info.width, height: preview.height ?? info.height, quality: jpegQuality };
  } catch (error) { return { original: source, error: String(error) }; }
}

const feedback = message => isExecutionFeedbackSource(message.source);
const startup = message => message.source?.kind === 'xr-first-motion' && message.source.form === 'snapshot';

function passive(message) {
  return (feedback(message) || startup(message)) && message.content?.some(block => block.type === 'image');
}

function archivedContent(message, event) {
  const content = message.content.filter(block => block.type !== 'image');
  if (!feedback(message)) return content;
  const text = content.find(block => block.type === 'text')?.text;
  if (!text?.startsWith('XR execution feedback')) return content;
  try {
    const { event: kind, summary, status, verdict, missing_reason, observed_at, period, task_id, in_reply_to, image_delivery } =
      JSON.parse(text.slice(text.indexOf('\n') + 1));
    const originals = image_delivery?.originals?.map(row => ({
      stream_id: row.stream_id, view: row.view, time: row.timestamp_unix_ms ?? row.period?.observed_at,
      path: row.file?.path ?? undefined,
    }));
    // Keep critical reports verbatim. Routine mail repeats state and policy;
    // retain the summary and original paths without the full runtime snapshot.
    if (!['observation', 'progress'].includes(kind)) return content;
    const label = kind === 'observation' ? 'observation' : 'mail';
    return [{ type: 'text', text: `Earlier XR ${label} (Session event ${event.seq}; archived evidence): `
      + JSON.stringify({ kind, task_id: task_id ?? in_reply_to, time: observed_at ?? period?.observed_at ?? event.time,
        status, verdict, summary, period, missing_reason, originals }) }];
  } catch {
    return content;
  }
}

/** A recoverable index of only the still-visible passive messages, not a log mirror. */
export const visualWindowProjection = {
  key: 'xr-passive-visual-window', stateVersion: 3,
  stateSchema: z.object({ entries: z.array(z.object({ seq: z.number(), event: z.any() })) }),
  init: () => ({ entries: [] }),
  apply(state, event) {
    let entries = state.entries;
    if (event.surfaceOp && event.surfaceOp !== 'append' && event.sourceEventSeqs?.length) {
      const removed = new Set(event.sourceEventSeqs);
      const retained = entries.filter(entry => !removed.has(entry.seq));
      if (retained.length !== entries.length) entries = retained;
    }
    if (event.type === 'user/message' && passive(event.data)) {
      entries = [...entries, { seq: event.seq, event }];
    }
    return entries === state.entries ? state : { entries };
  },
};

/** Shadow old passive evidence on the model surface; the append-origin record is untouched. */
export function pruneVisualWindow(agent, incoming, projection, tokenMeter, keepWindows) {
  const session = agent.session;
  const visible = new Set(session.surface.nodes);
  const entries = projection.stateOf(session).entries.filter(entry => visible.has(entry.seq));
  const fresh = incoming.filter(passive).length;
  const retain = Math.max(0, keepWindows - fresh);
  const snapshots = entries.filter(entry => startup(entry.event.data));
  const keep = new Set((retain ? snapshots.slice(-retain) : []).map(entry => entry.seq));
  for (const entry of entries) {
    if (keep.has(entry.seq)) continue;
    const message = session.deriveEventMessage(entry.event) ?? entry.event.data;
    const content = archivedContent(message, entry.event);
    const source = { kind: 'xr-visual-history', originalSource: message.source.kind, originalSeq: entry.seq };
    session.append('compaction/prune', { shadowedRange: { start: entry.seq, end: entry.seq },
      shadowedSeqs: [entry.seq], shadowedTokenCount: tokenMeter.estimateMessage(message) });
    session.append('user/message', { ...message, source, content }, {
      surfaceOp: { op: 'replace', startSeq: entry.seq, endSeq: entry.seq }, sourceEventSeqs: [entry.seq],
    });
  }
}
