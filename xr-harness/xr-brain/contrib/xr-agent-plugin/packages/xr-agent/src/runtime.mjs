/** Shared robot ownership, admission and mail transport for one XR installation. */
import { AsyncLocalStorage } from 'node:async_hooks';
import { Service } from '@deepseek-ai/cordis';
import z from '@deepseek-ai/schemastery';
import { MailInbox } from './inbox.mjs';
import { WriteDiscipline } from './discipline.mjs';
import { ExecutionFeedback } from './feedback.mjs';
import { visualWindowProjection, pruneVisualWindow } from './visual-context.mjs';
import { installReviewLimits } from './review-limits.mjs';
export const name = 'xr-runtime';
export const inject = ['agents', 'attachments', 'sessionProjections', 'tokenMeter'];
export const Config = z.object({
  observationIntervalMs: z.number().min(0).default(10000).description('Read-only observation cadence during accepted runs (ms); 0 disables the timer, mail still wakes the Agent.'),
  observationJpegQuality: z.number().step(1).min(1).max(100).default(25).description('JPEG quality of passive camera previews; verbatim originals remain available on demand.'),
  observationContextWindows: z.number().step(1).min(1).max(3).default(1).description('Startup visual windows retained until newer feedback. Mail images are sent once.'),
  observationHistorySeconds: z.number().min(1).max(60).default(10).description('Seconds of front-camera history to review per observation.'),
  observationHistoryFrames: z.number().step(1).min(0).max(10).default(0).description('Maximum front-camera history frames, in addition to the current camera views.'),
});
export class XrRuntime extends Service {
  constructor(ctx, config = {}, visualProjection) {
    super(ctx, 'xrRuntime');
    this.inbox = new MailInbox();
    this.discipline = new WriteDiscipline(3);
    this.feedback = new ExecutionFeedback({ attachments: ctx.get('attachments'),
      intervalMs: config.observationIntervalMs ?? 10000,
      historySeconds: config.observationHistorySeconds ?? 10,
      historyFrames: config.observationHistoryFrames ?? 0,
      jpegQuality: config.observationJpegQuality ?? 25,
      onError: error => ctx.logger.warn(error) });
    ctx.on('agent/pre-step', async ({ agent }, next) => {
      const decision = await next();
      if (decision.kind === 'enter') pruneVisualWindow(agent, decision.messages, visualProjection,
        ctx.get('tokenMeter'), config.observationContextWindows ?? 1);
      return decision;
    }, { global: true });
    installReviewLimits(ctx);
    this.owners = this.feedback.owners;
    this.listeners = new Set();
    this.writeInFlight = false;
    // Carries the parent session and call ID only while Fast Fly dispatches its startup queue.
    this.fastFlyStartup = new AsyncLocalStorage();
    ctx.effect(() => async () => { await this.feedback.dispose(); await this.inbox.dispose(); });
    this.inbox.bind({ onMail: envelope => this.deliver(envelope) });
    ctx.on('agent/disposed', ({ agent }) => {
      this.feedback.forget(agent);
    });
  }
  /** Bind before dispatch; an unknown acknowledgement is never replayed. */
  own(id, agent) {
    this.feedback.own(id, agent);
  }
  watch(id, agent, observe, signal) { this.feedback.watch(id, agent, observe, signal); }
  subscribe(listener) { this.listeners.add(listener); return () => this.listeners.delete(listener); }
  /** Store every mail; execution feedback wakes only its associated session. */
  deliver(envelope) {
    if (!this.feedback.deliver(envelope)) return;
    for (const listener of this.listeners) listener(envelope);
  }
}
export async function apply(ctx, config) {
  const projection = await ctx.get('sessionProjections').register(visualWindowProjection);
  ctx.effect(() => () => projection.dispose());
  new XrRuntime(ctx, config, projection);
}
