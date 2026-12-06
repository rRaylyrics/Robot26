import { once } from 'node:events';
import assert from 'node:assert/strict';
import test from 'node:test';
import { desktopService } from '../packages/xr-preset/src/desktop.mjs';

test('desktop starts one XR Agent turn, records visible planning, and can cancel it', async t => {
  const runtime = {};
  const token = 'ab'.repeat(32);
  const handlers = new Map();
  let end, input, plans, cancelled = false, permissions;
  const idle = new Promise(resolve => { end = resolve; });
  const services = {
    xrRuntime: runtime,
    permissionPresets: { set: (_session, value) => { permissions = value; } },
    agents: { async create(config) {
      assert.equal(config.meta.agentPreset, 'robot26-desktop');
      assert.equal(config.agentOptions.model, 'fixture-vision');
      assert.equal(config.agentOptions.reasoningEffort, undefined);
      await config.setup({ get: () => ({ mount: async (_ctx, preset) => assert.equal(preset, 'robot26-desktop') }) });
      const session = { id: config.sessionId };
      return {
        agent: {
          session, whenIdle: () => idle,
          followup(message) {
            input = message.content[0].text;
            plans = runtime.desktopJobs.get(session.id);
            plans.emit('plan', { steps: ['Fold once and check the hem.'] });
            handlers.get('session/event')(session, { type: 'assistant/message', data: { message: {
              content: [{ type: 'text', text: 'Reviewed the initial view.' }, { type: 'thinking', text: 'private' }],
            } } });
          },
          cancel() { cancelled = true; end(); },
        },
        async dispose() {},
      };
    } },
  };
  const server = desktopService({
    get: key => services[key], on: (event, callback) => { handlers.set(event, callback); },
    effect: fn => fn(), logger: console,
  }, { XR_DESKTOP_TOKEN: token, XR_EX001_CLIENT_URL: 'http://127.0.0.1:8765',
    XR_DESKTOP_MODEL: 'fixture-vision' }, 0);
  t.after(() => { end(); server.close(); });
  await once(server, 'listening');
  const url = 'http://127.0.0.1:' + server.address().port;
  const send = (path, payload, authenticated = true) => fetch(url + path, {
    headers: authenticated ? { authorization: 'Bearer ' + token } : {},
    ...(payload === undefined ? {} : { method: 'POST', body: JSON.stringify(payload) }),
  });
  const path = '/task/10000000-2000-3000-4000-500000000000';
  assert.equal((await send('/health', undefined, false)).status, 401);
  const task = { task: 'Fold the scarf.', preset: 'Keep the striped side visible.', rtc: true };
  assert.equal((await send(path, task)).status, 200);
  assert.match(input, /striped side.*\n[\s\S]*Fold the scarf/);
  assert.equal(permissions, 'danger-full-access');
  assert.equal(plans.rtc, true);
  assert.equal((await send('/task/10000000-2000-3000-4000-500000000001', task)).status, 409);
  const feed = await (await send(path + '?after=1')).json();
  assert.deepEqual(feed.events.map(event => event.type), ['plan', 'message']);
  assert.doesNotMatch(JSON.stringify(feed), /private/);
  await send(path + '/cancel', {});
  assert.equal(cancelled, true);
  assert.equal((await (await send(path)).json()).done, true);
});
