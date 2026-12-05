/** Bound optional visual exploration while the Agent reviews a live XR task. */
import { pipelineChild } from './classify.mjs';
import { isExecutionFeedbackSource } from './feedback-source.mjs';

const changedPhase = new Set(['task_step', 'task_result', 'task_error', 'error']);
const nonInline = new Set(['none', 'refs']);

function imageQueries(name, args) {
  if (name === 'look') return nonInline.has(args?.return_images) ? 0 : 1;
  if (name === 'platform' && ['read', 'snapshot', 'run_context', 'attachment'].includes(args?.op)) {
    const params = args.params ?? {};
    if (args.op === 'attachment') return ['jpeg', 'png'].includes(params.format) ? 1 : 0;
    return params.include_frames === 'inline' || params.return_images === 'inline' ? 1 : 0;
  }
  if (name === 'pipeline' && Array.isArray(args?.steps)) {
    return args.steps.reduce((count, step) => {
      const child = pipelineChild(step);
      // Native pipelines cannot nest. Legacy steps carry their parameters directly.
      if (!child || child === 'pipeline') return count;
      const op = step.op === 'attachment' ? 'attachment' : 'read';
      return count + imageQueries(child, step.arguments
        ?? (child === 'platform' ? { op, params: step.params } : step.params));
    }, 0);
  }
  return 0;
}

export function installReviewLimits(ctx) {
  const reviews = new WeakMap();

  // Handoff messages are added by an outer pre-step hook. Start the budget
  // when the final message is committed, before the original Agent calls tools.
  ctx.on('session/event', (session, event) => {
    if (event.type !== 'user/message') return;
    const { source, metadata } = event.data;
    if (source?.kind === 'user') {
      reviews.delete(session);
      return;
    }
    const receipt = metadata?.native_value;
    const handoff = source?.kind === 'xr-first-motion' && metadata?.type === 'xr-first-motion-handoff'
      && metadata.submission_attempted && !metadata.native_is_error
      && (receipt?.task_id || receipt?.taskId || receipt?.run_id);
    const feedback = isExecutionFeedbackSource(source)
      && (!reviews.has(session) || changedPhase.has(source.feedbackKind));
    if (handoff || feedback) reviews.set(session, { look: 0, bash: 0, read_image: 0 });
  }, { global: true });

  ctx.on('tools/pre-execute', async (exec, next) => {
    const decision = await next();
    const review = exec.agent && reviews.get(exec.agent.session);
    if (!review || decision.kind !== 'allow') return decision;
    const count = imageQueries(exec.name, exec.arguments);
    const key = count ? 'look' : exec.name;
    if (!count && key !== 'bash' && key !== 'read_image') return decision;
    if (review[key] + (count || 1) > 1) {
      return { kind: 'deny', reason: 'Visual review limit reached for this XR task phase. Use the evidence already available to continue, revise the active goal or verify completion. If a specific detail is still missing, wait for new execution evidence or report that blocker. Do not retry the image or crop through another tool.' };
    }
    review[key] += count || 1;
    return decision;
  }, { global: true });
}
