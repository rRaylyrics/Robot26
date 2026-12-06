import { randomUUID, timingSafeEqual } from 'node:crypto';
import { createServer } from 'node:http';

const route = /^\/task\/([0-9a-f-]{36})(\/cancel)?$/;
const write = (res, status, value) => res.writeHead(status, {
  'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store',
}).end(JSON.stringify(value));

async function read(req) {
  const chunks = [];
  let bytes = 0;
  for await (const chunk of req) {
    bytes += chunk.length;
    if (bytes > 32768) throw new Error('Task payload exceeds 32 KiB');
    chunks.push(chunk);
  }
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

export function desktopService(ctx, env = process.env, port = 18766) {
  const secret = env.XR_DESKTOP_TOKEN;
  if (!secret) return;
  if (!env.XR_EX001_CLIENT_URL || !env.XR_DESKTOP_MODEL || !/^[a-f0-9]{64}$/.test(secret)) {
    throw new Error('Desktop operation requires official EX001 tools, a model and a 32-byte hex token');
  }
  const token = Buffer.from('Bearer ' + secret);
  const runtime = ctx.get('xrRuntime');
  const jobs = runtime.desktopJobs = new Map();
  let active;
  ctx.on('session/event', (session, event) => {
    const job = jobs.get(session.id);
    if (!job) return;
    if (event.type === 'assistant/message') {
      const text = event.data.message.content.filter(block => block.type === 'text').map(block => block.text).join('\n');
      if (text) job.emit('message', text);
    }
    if (event.type === 'step/start') job.emit('step', { step: event.data.step });
  }, { global: true });
  ctx.on('agent/error', ({ agent, error }) => {
    const job = jobs.get(agent.session.id);
    if (!job) return;
    let message = error instanceof Error ? error.message : 'System 2 request failed';
    for (const secret of [env.XR_API_KEY, env.XR_DESKTOP_TOKEN, env.XR_EX001_CLIENT_TOKEN]) {
      if (secret) message = message.replaceAll(secret, '<redacted>');
    }
    job.emit('error', message);
  }, { global: true });

  async function run(job, input) {
    try {
      job.handle = await ctx.get('agents').create({
        sessionId: job.id, meta: { cwd: process.cwd(), agentPreset: 'robot26-desktop' },
        agentOptions: { provider: 'xr', model: env.XR_DESKTOP_MODEL },
        async setup(child) { await child.get('agentPresets').mount(child, 'robot26-desktop'); },
      });
      const { agent } = job.handle;
      if (job.cancelled) return;
      ctx.get('permissionPresets').set(agent.session, 'danger-full-access');
      agent.followup({ id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{
        type: 'text',
        text: ['本次比赛预设（动作和验收约束）', input.preset, '本批任务', input.task].join('\n'),
      }] });
      const deadline = setTimeout(() => {
        job.cancelled = true;
        job.emit('deadline', '480 秒已到，正在结束本批任务');
        agent.cancel({ kind: 'user' });
      }, 480_000);
      try { await agent.whenIdle(); } finally { clearTimeout(deadline); }
      job.emit('ended', job.cancelled ? '已停止' : 'Agent 已结束本轮，请查看验收结果');
    } catch (error) {
      job.emit('error', error instanceof Error ? error.message : 'Agent startup failed');
    } finally {
      try { await job.handle?.dispose(); }
      finally { job.done = true; active = undefined; }
    }
  }

  const server = createServer(async (req, res) => {
    const auth = Buffer.from(req.headers.authorization ?? '');
    if (auth.length !== token.length || !timingSafeEqual(auth, token)) return write(res, 401, { error: 'Invalid desktop token' });
    if (req.method === 'GET' && req.url === '/health') return write(res, 200, { ready: true, active: active?.id ?? null });
    const url = new URL(req.url.startsWith('/') ? 'http://localhost' + req.url : 'http://localhost');
    const match = route.exec(url.pathname);
    if (!match) return write(res, 404, { error: 'Unknown desktop route' });
    const [, id, cancel] = match;
    try {
      let job = jobs.get(id);
      if (req.method === 'POST' && !cancel && !job) {
        const input = await read(req);
        job = jobs.get(id);
        if (job) return write(res, 200, { id, done: Boolean(job.done), events: job.events, next: job.events.length });
        if (active) return write(res, 409, { error: 'Another task is active' });
        if (typeof input?.task !== 'string' || !input.task.trim() || input.task.length > 3000
            || typeof input.preset !== 'string' || input.preset.length > 6000 || typeof input.rtc !== 'boolean') {
          return write(res, 400, { error: 'Invalid task, preset or RTC setting' });
        }
        job = { id, rtc: input.rtc, events: [], emit(type, value) {
          this.events.push({ type, value });
        } };
        jobs.set(id, job);
        if (jobs.size > 8) jobs.delete(jobs.keys().next().value);
        active = job;
        job.emit('started', { rtc: input.rtc, task: input.task });
        void run(job, input).catch(() => { job.done = true; });
      }
      if (!job) return write(res, 404, { error: 'Task not found' });
      if (req.method === 'POST' && cancel && !job.done) {
        job.cancelled = true;
        job.handle?.agent.cancel({ kind: 'user' });
      }
      const cursor = Math.max(0, Math.min(job.events.length, Number(url.searchParams.get('after')) || 0));
      return write(res, 200, { id, done: Boolean(job.done), events: job.events.slice(cursor), next: job.events.length });
    } catch (error) {
      return write(res, 400, { error: error instanceof Error ? error.message : 'Invalid desktop request' });
    }
  });
  server.requestTimeout = 8_000;
  server.on('error', error => ctx.logger.error(error));
  server.listen(port, '127.0.0.1');
  ctx.effect(() => () => {
    active?.handle?.agent.cancel({ kind: 'user' });
    server.close();
  });
  return server;
}
