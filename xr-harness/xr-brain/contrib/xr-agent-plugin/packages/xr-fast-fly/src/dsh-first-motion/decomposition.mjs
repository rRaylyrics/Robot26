/** Validate a single direct native queue request without an extra scene report. */
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export function validatePlanningConfig(config) {
  for (const key of ['maxPlanSteps', 'maxPlanBytes', 'maxTaskCharacters', 'maxStepCharacters']) {
    if (!Number.isSafeInteger(config[key]) || config[key] <= 0) throw new TypeError(`startup.${key} must be positive`);
  }
  if (config.maxPlanSteps > 32) throw new TypeError('startup.maxPlanSteps exceeds native queue limit 32');
  if (config.maxTaskCharacters > 512) throw new TypeError('startup.maxTaskCharacters exceeds native task limit 512');
  if (config.maxStepCharacters > 200) throw new TypeError('startup.maxStepCharacters exceeds native handover limit 200');
}

/** The only write exposed to the fast model is one native motion queue. */
export function planSchema(config) {
  validatePlanningConfig(config);
  return { type: 'object', properties: {
    op: { type: 'string', enum: ['run'] },
    params: { type: 'object', properties: {
      mode: { type: 'string', enum: ['queue'] },
      task: { type: 'string', minLength: 1, maxLength: config.maxTaskCharacters, description: 'The current physical purpose, sufficient endpoint and constraints in concise English. Missing information can be obtained by a bounded manipulation; do not include unresolved downstream goals or brain operations.' },
      plan: { type: 'array', minItems: 1, maxItems: config.maxPlanSteps,
        items: { type: 'string', minLength: 1, maxLength: config.maxStepCharacters },
        description: 'Ordered self-contained physical tasks for Cerebellum/VLA, with the minimum sufficient outcome. No reading, interpreting, reporting, image requests or invented sensor actuation.' },
      confirm: { type: 'boolean', enum: [true] },
    }, required: ['mode', 'task', 'plan', 'confirm'], additionalProperties: false },
  }, required: ['op', 'params'], additionalProperties: false };
}

function english(value, limit, name) {
  if (typeof value !== 'string' || !value.trim() || value.length > limit || /[\u3400-\u9fff]/u.test(value)) {
    throw new Error(`${name} must be concise ENGLISH within ${limit} characters; preserve the user's constraints.`);
  }
}

/** Reject extra settings and oversized output before entering the parent's executor. */
export function validatePlan(args, config) {
  validatePlanningConfig(config);
  if (!object(args) || Object.keys(args).some(key => !['op', 'params'].includes(key)) || args.op !== 'run'
    || !object(args.params) || Object.keys(args.params).some(key => !['mode', 'task', 'plan', 'confirm'].includes(key))
    || args.params.mode !== 'queue' || args.params.confirm !== true
    || !Array.isArray(args.params.plan) || !args.params.plan.length || args.params.plan.length > config.maxPlanSteps) {
    throw new Error(`Use one motion run/queue with 1..${config.maxPlanSteps} tasks; execution settings cannot be overridden. Delegate without truncating a longer task.`);
  }
  if (Buffer.byteLength(JSON.stringify(args)) > config.maxPlanBytes) throw new Error('Plan exceeds startup.maxPlanBytes; delegate without truncation.');
  english(args.params.task, config.maxTaskCharacters, 'task');
  args.params.plan.forEach((step, index) => english(step, config.maxStepCharacters, `plan[${index}]`));
  if ([args.params.task, ...args.params.plan].some(text => /\b(?:wait|pause|stop)\b[^.!?]*\b(?:confirmation|approval|permission|go[- ]ahead)\b/i.test(text))) {
    throw new Error('A human confirmation stop cannot be encoded as a VLA motion instruction; use the original planner and preserve the remaining goals.');
  }
  if (args.params.plan.some(text => /^\s*(?:report|tell|inform|read|interpret|understand|decide|analyze)\b/i.test(text))) {
    throw new Error('A communication step or cognitive operation is not a VLA motion instruction; use the original planner for observation, search decisions and reporting.');
  }
}

/** Preserve exact validated instructions and native argument names. */
export function preparePlan(args, config) {
  validatePlan(args, config);
  return structuredClone(args);
}
