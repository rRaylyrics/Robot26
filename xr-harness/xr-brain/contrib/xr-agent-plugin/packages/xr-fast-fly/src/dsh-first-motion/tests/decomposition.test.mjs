import { test } from 'node:test';
import assert from 'node:assert/strict';
import { planSchema, validatePlan, preparePlan, validatePlanningConfig } from '../decomposition.mjs';

export const limits = { maxTaskCharacters: 512, maxPlanSteps: 8, maxPlanBytes: 16384, maxStepCharacters: 200 };
const queue = () => ({ op: 'run', params: { mode: 'queue', confirm: true,
  task: 'Clear the box entrance, then put the blue bowl in the box. Keep the vase untouched.',
  plan: ['Place the purple package to the left of the open box.', 'Place the blue bowl upright in the open box.'] } });

test('direct output preserves native task and ordered queue without a scene-report schema', () => {
  const args = queue();
  assert.deepEqual(preparePlan(args, limits), args);
  assert.notEqual(preparePlan(args, limits), args);
  assert.deepEqual(planSchema(limits).properties.params.required, ['mode', 'task', 'plan', 'confirm']);
  assert.equal(planSchema(limits).properties.params.properties.plan.maxItems, 8);
});

test('a complete pick and place needs only one natural-language instruction', () => {
  const args = { op: 'run', params: { mode: 'queue', confirm: true, task: 'Put the red block in the tray.', plan: ['Pick up the red block and place it in the tray.'] } };
  validatePlan(args, limits);
});

test('direct queue cannot override control settings or request other operations', () => {
  const extra = queue(); extra.params.cycles = 1;
  assert.throws(() => preparePlan(extra, limits), /execution settings/);
  assert.throws(() => preparePlan({ ...queue(), op: 'action' }, limits));
  const missing = queue(); delete missing.params.confirm;
  assert.throws(() => preparePlan(missing, limits));
  const chinese = queue(); chinese.params.plan[0] = '把包装袋移开';
  assert.throws(() => preparePlan(chinese, limits), /ENGLISH/);
});

test('oversized or empty queues reject the complete request rather than truncating goals', () => {
  assert.throws(() => preparePlan(queue(), { ...limits, maxPlanSteps: 1 }), /without truncating/);
  assert.throws(() => preparePlan(queue(), { ...limits, maxPlanBytes: 20 }), /without truncation/);
  const empty = queue(); empty.params.plan = [];
  assert.throws(() => preparePlan(empty, limits));
});

test('every caption character reaches native handover within its text limits', () => {
  const args = queue(); args.params.plan[0] = 'A'.repeat(180) + 'Keep vase untouched.';
  assert.equal(preparePlan(args, limits).params.plan[0].length, 200);
  args.params.plan[0] += 'x';
  assert.throws(() => preparePlan(args, limits), /200 characters/);
});

test('planning limits stay inside native queue and handover bounds', () => {
  assert.throws(() => validatePlanningConfig({ ...limits, maxPlanSteps: 33 }), /native queue limit/);
  assert.throws(() => validatePlanningConfig({ ...limits, maxTaskCharacters: 513 }), /native task limit/);
  assert.throws(() => validatePlanningConfig({ ...limits, maxStepCharacters: 201 }), /native handover limit/);
});

test('human confirmation is an execution stop, not a natural-language movement', () => {
  const args = queue();
  args.params.task = 'Pour beans into the bowl, wait for my confirmation, then place the blue cup on the shelf.';
  args.params.plan = ['Pour the beans into the bowl.', 'Stop after pouring and wait for user confirmation.'];
  assert.throws(() => preparePlan(args, limits), /human confirmation stop/);
  assert.equal(args.params.plan.length, 2, 'reject the entire queue instead of submitting a shortened prefix');
  args.params.task = 'Find chopsticks and use them to put the cotton balls in the blue dish.';
  args.params.plan = ['Open the drawer to look for chopsticks.', 'Report the missing chopsticks if none are found.'];
  assert.throws(() => preparePlan(args, limits), /communication step/);
  args.params.task = 'Stop the rolling ball with the paddle.';
  args.params.plan = ['Use the paddle to stop the rolling ball.'];
  validatePlan(args, limits);
});


test('cognitive work cannot be dispatched as a physical prerequisite', () => {
  const args = queue();
  for (const step of ['Read the newly visible instructions and execute them.', 'Interpret the diagram.', 'Decide the next task.']) {
    args.params.plan = [step];
    assert.throws(() => preparePlan(args, limits), /cognitive operation/);
  }
  args.params.plan = ['Move only the obstruction that prevents access to the target area, leaving the other objects in place.'];
  assert.deepEqual(preparePlan(args, limits), args);
});
