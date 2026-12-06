/** Cross-language test driver, invoked by test_folding_workflow.py. */
import assert from 'node:assert/strict';
import { setTimeout } from 'node:timers/promises';
import { hostEx001Tools } from '../xr-brain/contrib/xr-agent-plugin/packages/xr-agent/src/ex001.mjs';

const [port, viewerPort, token] = process.argv.slice(2);
const tools = new Map();
const agent = { session: {} };
const services = {
  attachments: { saveImage: async ({ data, mediaType }) => ({ size: data.length, mediaType }) },
  permissionPresets: { current: () => 'danger-full-access',
    resolve: () => ({ sandbox: 'danger-full-access', approval: 'never' }) },
};
const desktopEvents = [];
const desktopJob = { rtc: true, emit: (type, value) => desktopEvents.push({ type, value }) };
services.xrRuntime = { desktopJobs: new Map([['test-desktop', desktopJob]]) };
agent.session.id = 'test-desktop';
hostEx001Tools({
  get: key => services[key], logger: console, on() {}, effect: fn => fn(),
  tools: { register: tool => tools.set(tool.name, tool) },
}, { url: 'http://127.0.0.1:' + port, token });
const call = (name, args) => tools.get(name).execute(args, { agent, signal: new AbortController().signal });
const before = await call('ex001_observe', {});
assert.deepEqual(before.frames.map(frame => frame.camera), ['front', 'left_wrist', 'right_wrist']);
const garment = { op: 'record', garment_id: 'red-hem', description: 'long wrap with a red hem',
  criterion: 'fold', target: 'short ends aligned', observation_id: before.id };
await call('ex001_garments', { ...garment, state: 'pending', evidence: 'Short ends apart.' });
const action = { instruction: 'Bring the two short ends of the red-hem wrap together.',
  request_id: 'wrap-fold', observation_id: before.id, timeout_s: 15 };
await assert.rejects(call('ex001_start', action), /Publish the observable plan/);
await call('ex001_plan', { steps: ['Bring the short ends together. Verify both edges after release.'] });
const started = await call('ex001_start', action);
assert.equal(started.state, 'running');
assert.equal(started.client_parameters['infer-type'], 'async');
assert.equal(started.client_parameters['infer-params'].async_params.algorithm, 'training_time_rtc');
assert.equal(started.client_parameters['camera-resize-width'], 448);
assert.equal(started.client_parameters['infer-params'].async_params.api_key, '<redacted>');
assert.deepEqual(desktopEvents.map(x => x.type), ['plan', 'dispatch', 'client']);
assert.equal((await call('ex001_status', {})).active.instruction, action.instruction);
const viewer = 'http://127.0.0.1:' + viewerPort;
let visible;
for (let attempt = 0; attempt < 40; attempt++) {
  visible = await (await fetch(viewer + '/snapshot')).json();
  if (visible.status === 'fresh' && visible.client?.active?.instruction === action.instruction) break;
  await setTimeout(50);
}
assert.equal(visible.client?.active?.run_id, action.request_id);
assert.equal(Object.keys(visible.observation.images).length, 3);
assert.deepEqual(visible.observation.arms.left.position_m, [0, 0, 0]);
assert.equal((await call('ex001_stop', { run_id: action.request_id })).stop_confirmed, true);
const after = await call('ex001_observe', { run_id: action.request_id, stationary: true });
assert.equal(after.stationary, true);
await call('ex001_garments', { ...garment, observation_id: after.id,
  state: 'uncertain', evidence: 'Fixture supplies no visual proof that the ends coincide.' });
const { garments } = await call('ex001_garments', { op: 'list' });
assert.equal(garments[0].criteria.fold.state, 'uncertain');
assert.equal(garments[0].criteria.fold.observation_id, after.id);
