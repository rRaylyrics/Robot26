/** XR tools for the team profile using the official EX001 Client. */
import { requireSessionWrite } from './write-permission.mjs';
import { registerGarments } from './garments.mjs';

const CAMERAS = ['front', 'left_wrist', 'right_wrist'];
const RUN_ID_PATTERN = '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$';
const RUN_ID = new RegExp(RUN_ID_PATTERN);
const RUN_ID_SCHEMA = { type: 'string', pattern: RUN_ID_PATTERN };
const MAX_JPEG_BYTES = 2 * 1024 * 1024;
const REQUEST_TIMEOUT_MS = 20000;

/**
 * Resolve the process-local EX001 endpoint and its private token.
 * @param env Runtime environment for the installed XR profile.
 * @returns A loopback endpoint and token, or undefined in standard XR mode.
 */
export function resolveEx001(env = process.env) {
  const raw = env.XR_EX001_CLIENT_URL?.trim();
  if (!raw) return undefined;
  const token = env.XR_EX001_CLIENT_TOKEN ?? '';
  const url = new URL(raw);
  if (url.protocol !== 'http:' || !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)
      || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('XR_EX001_CLIENT_URL must be a plain HTTP loopback origin.');
  }
  if (!/^[!-~]{16,512}$/.test(token)) throw new Error('XR_EX001_CLIENT_TOKEN is missing or invalid.');
  return { url: url.origin, token };
}

class Ex001ResponseError extends Error {}

async function request(config, path, { args, signal } = {}) {
  const response = await fetch(config.url + path, {
    method: args === undefined ? 'GET' : 'POST',
    body: args === undefined ? undefined : JSON.stringify(args),
    headers: { Authorization: 'Bearer ' + config.token, 'Content-Type': 'application/json' },
    signal: AbortSignal.any([AbortSignal.timeout(REQUEST_TIMEOUT_MS), ...(signal ? [signal] : [])]),
    redirect: 'error',
  });
  const value = await response.json();
  if (value?.ok === false && typeof value.code === 'string' && typeof value.error === 'string') {
    throw new Ex001ResponseError(`${value.code}: ${value.error}`);
  }
  if (!response.ok || value?.ok !== true) throw new Error('The EX001 bridge returned an invalid response.');
  return value;
}

function runPath(id) {
  if (typeof id !== 'string' || !RUN_ID.test(id)) throw new Error('Use a valid EX001 run ID.');
  return '/v1/runs/' + id;
}

function inputSchema(properties, required = []) {
  return { type: 'object', properties, required, additionalProperties: false };
}

/** Register the EX001 tool family in the managed XR Agent preset. */
export function hostEx001Tools(ctx, config) {
  const controller = new AbortController();
  const logger = ctx.logger;
  const noteObservation = registerGarments(ctx);
  const desktop = exec => ctx.get?.('xrRuntime')?.desktopJobs?.get(exec.agent?.session?.id);
  let owned;
  const call = (path, args, signal) =>
    request(config, path, { args, signal: AbortSignal.any([controller.signal, signal]) });
  const stop = async run => {
    const value = await request(config, runPath(run.id) + '/stop', { args: {} });
    run.job?.emit('stop', { run_id: run.id, state: value.state, stop_confirmed: value.stop_confirmed });
    if (value.stop_confirmed === true && owned === run) owned = undefined;
    return value;
  };
  const stopOwned = async (run, operation) => {
    if (!run) return;
    try {
      const result = await stop(run);
      if (result.stop_confirmed !== true) logger.error(`EX001 ${operation} stop is unconfirmed for ${run.id}.`);
    } catch (error) {
      logger.error(`EX001 ${operation} stop could not be reconciled for ${run.id}: ${error?.name ?? 'Error'}.`);
    }
  };
  ctx.effect(() => async () => {
    controller.abort();
    await stopOwned(owned, 'preset shutdown');
  });
  ctx.on('agent/status', ({ agent, status }) => {
    if (status === 'idle' && owned?.agent === agent) void stopOwned(owned, 'agent idle');
  }, { global: true });
  ctx.on('agent/disposed', ({ agent }) => {
    if (owned?.agent === agent) void stopOwned(owned, 'agent disposal');
  }, { global: true });

  const register = (tool, render) => ctx.effect(() => ctx.tools.register({
    ...tool,
    output: {
      schema: { type: 'object', additionalProperties: true },
      render: render ?? ((_args, value) => [{ type: 'text', text: JSON.stringify(value) }]),
    },
  }));

  if (ctx.get?.('xrRuntime')?.desktopJobs) register({
    name: 'ex001_plan',
    description: 'Publish a concise user-facing plan or revision with observable acceptance conditions before dispatching a step. Summarize decisions and evidence.',
    parameters: inputSchema({ steps: { type: 'array', minItems: 1, maxItems: 12,
      items: { type: 'string', maxLength: 400 } }, evidence: { type: 'string', maxLength: 800 } }, ['steps']),
    async execute(args, exec) {
      const job = desktop(exec);
      if (job) {
        job.planPublished = true;
        job.emit('plan', args);
      }
      return { recorded: true };
    },
  });

  register({
    name: 'ex001_observe',
    description: 'Read fresh synchronized EX001 camera images and measured arm state. Set stationary=true with the latest stopped run_id when checking the post-stop physical outcome. Initial observation can omit both fields.',
    parameters: inputSchema({ run_id: RUN_ID_SCHEMA, stationary: { type: 'boolean' } }),
    async execute(args, exec) {
      const attachments = ctx.get('attachments');
      if (!attachments) throw new Error('EX001 observation requires the Brain image attachment store.');
      const value = await call('/v1/observe', args, exec.signal);
      if (!value.observation?.images) throw new Error('EX001 observation has no usable camera payload.');
      const { images, ...observation } = value.observation;
      const frames = [];
      for (const camera of CAMERAS) {
        const encoded = images[camera];
        if (typeof encoded !== 'string' || encoded.length > Math.ceil(MAX_JPEG_BYTES / 3) * 4) {
          throw new Error(`EX001 observation has no usable ${camera} frame.`);
        }
        const data = Buffer.from(encoded, 'base64');
        if (data.length > MAX_JPEG_BYTES || data[0] !== 0xff || data[1] !== 0xd8) {
          throw new Error(`EX001 observation has an invalid ${camera} JPEG.`);
        }
        frames.push({ camera, attachment: await attachments.saveImage({ data, mediaType: 'image/jpeg' }) });
      }
      if (exec.agent?.session) noteObservation(exec.agent.session, observation);
      return { ...observation, frames };
    },
  }, (_args, { frames, ...observation }) => [
    { type: 'text', text: JSON.stringify(observation) },
    ...frames.flatMap(({ camera, attachment }) => [
      { type: 'text', text: `EX001 ${camera} camera, observation ${observation.id}` },
      { type: 'image', attachment },
    ]),
  ]);

  register({
    name: 'ex001_start',
    description: 'Start one instruction on the official EX001 Client, subject to XR session permission. Use the current admissible observation, a new request ID and a bounded duration. The returned run ID equals request ID. Acknowledgement does not establish completion.',
    parameters: inputSchema({
      instruction: { type: 'string', minLength: 1, maxLength: 500 },
      observation_id: { type: 'string', pattern: '^[a-f0-9]{32}$' },
      timeout_s: { type: 'integer', minimum: 1, maximum: 30 },
      request_id: RUN_ID_SCHEMA,
    }, ['instruction', 'observation_id', 'timeout_s', 'request_id']),
    async execute(args, exec) {
      runPath(args.request_id);
      await requireSessionWrite(ctx, exec, 'ex001_start');
      exec.signal.throwIfAborted();
      if (owned && owned.id !== args.request_id) {
        throw new Error(`Reconcile EX001 run ${owned.id} before sending a different command.`);
      }
      const previouslyOwned = owned !== undefined;
      const job = desktop(exec);
      if (job && !job.planPublished) throw new Error('Publish the observable plan with ex001_plan before starting the Client.');
      const run = owned ?? { id: args.request_id, agent: exec.agent, job };
      owned = run;
      try {
        const payload = { ...args, rtc: job?.rtc ?? false };
        job?.emit('dispatch', payload);
        const result = await call('/v1/runs', payload, exec.signal);
        job?.emit('client', { run_id: result.run_id, state: result.state, parameters: result.client_parameters });
        if (result.stop_confirmed === true && owned === run) owned = undefined;
        return result;
      } catch (error) {
        if (error instanceof Ex001ResponseError) {
          if (!previouslyOwned && owned === run) owned = undefined;
          throw error;
        }
        await stopOwned(run, 'start acknowledgement');
        throw new Error(`EX001 start acknowledgement is unknown. Read status for run ${run.id} before any further motion.`);
      }
    },
  });

  register({
    name: 'ex001_status',
    description: 'Read the status of an EX001 run, including the request ID after a lost acknowledgement. Omit run_id for the active/latest run and remaining batch budget.',
    parameters: inputSchema({ run_id: RUN_ID_SCHEMA }),
    async execute({ run_id }, exec) {
      const value = await call(run_id === undefined ? '/v1/status' : runPath(run_id), undefined, exec.signal);
      const resolved = run_id === undefined ? value.latest : value;
      if (owned && resolved?.run_id === owned.id && resolved.stop_confirmed === true) owned = undefined;
      return value;
    },
  });

  register({
    name: 'ex001_stop',
    description: 'Stop the specified EX001 Client session, or revoke a start with the same request ID if it was delayed. Check stop_confirmed and obtain a stationary SDK observation before evaluating the action.',
    parameters: inputSchema({ run_id: RUN_ID_SCHEMA }, ['run_id']),
    async execute({ run_id }) {
      return stop(owned?.id === run_id ? owned : { id: run_id });
    },
  });
}
