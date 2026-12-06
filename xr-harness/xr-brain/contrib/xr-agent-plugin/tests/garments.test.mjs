import assert from 'node:assert/strict';
import test from 'node:test';
import { registerGarments } from '../packages/xr-agent/src/garments.mjs';

test('a reversible wrap keeps its identity through a diagonal fold and a changed destination', async () => {
  let tool;
  const note = registerGarments({ effect: fn => fn(), tools: { register: value => { tool = value; } } });
  const session = {};
  const call = (args, owner = session) => tool.execute(args, { agent: { session: owner } });
  const item = { op: 'record', garment_id: 'wrap-1', description: 'reversible wrap with a striped corner' };
  const fold = { ...item, criterion: 'fold', target: 'diagonal triangle with both striped corners aligned',
    observation_id: 'wrist-1', state: 'verified', evidence: 'Both marked corners coincide after release.' };
  await assert.rejects(call(fold), /Inspect an EX001 image/);
  note(session, { id: 'moving', admissible: false });
  await assert.rejects(call({ ...fold, observation_id: 'moving' }), /stationary observation/);
  note(session, { id: 'wrist-1', admissible: true });
  await call(fold);
  await call({ ...item, criterion: 'sort', target: 'on the plain mat, by pattern',
    observation_id: 'wrist-1', state: 'pending', evidence: 'The triangle is still on the input table.' });
  note(session, { id: 'front-2', admissible: true });
  await call({ ...item, criterion: 'sort', target: 'on the plain mat, by pattern',
    observation_id: 'front-2', state: 'uncertain', evidence: 'A second cloth hides the mat boundary.' });
  const [{ criteria }] = (await call({ op: 'list' })).garments;
  assert.equal(criteria.fold.state, 'verified');
  assert.equal(criteria.sort.state, 'uncertain');
  await assert.rejects(call({ ...fold, criterion: 'sort' }), /newer observation/);
  assert.deepEqual((await call({ op: 'list' }, {})).garments, []);
  await assert.rejects(call(fold, {}), /Inspect an EX001 image/);
});
