/** Per-session object identity and independent visual acceptance criteria. */
const criteria = ['fold', 'sort'];
const states = ['pending', 'uncertain', 'verified'];

function requiredText(value, name) {
  if (typeof value !== 'string' || !value.trim() || value.length > 512) {
    throw new Error(`Provide 1–512 characters for ${name}.`);
  }
  return value.trim();
}

export class GarmentLedger {
  observations = new Map();
  garments = new Map();
  sequence = 0;

  noteObservation({ id, admissible }) {
    if (typeof id !== 'string' || !id || this.observations.has(id)) return;
    this.observations.set(id, { sequence: ++this.sequence, admissible });
    // Historical verdicts retain their evidence IDs. New edits use recent images.
    if (this.observations.size > 64) this.observations.delete(this.observations.keys().next().value);
  }

  apply(args) {
    if (args.op === 'list') return { garments: [...this.garments.values()] };
    if (args.op !== 'record' || !criteria.includes(args.criterion) || !states.includes(args.state)) {
      throw new Error('Choose record with a fold/sort criterion and a pending, uncertain or verified state.');
    }
    const id = requiredText(args.garment_id, 'garment_id');
    const description = requiredText(args.description, 'description');
    const target = requiredText(args.target, 'target');
    const evidence = requiredText(args.evidence, 'evidence');
    const observation = this.observations.get(args.observation_id);
    if (observation === undefined) throw new Error('Inspect an EX001 image in this session before recording its evidence ID.');
    if (args.state === 'verified' && observation.admissible !== true) {
      throw new Error('Verify the outcome using an initial or post-stop stationary observation.');
    }
    const priorCriteria = this.garments.get(id)?.criteria ?? {};
    const previous = priorCriteria[args.criterion];
    if (previous && previous.sequence > observation.sequence) throw new Error('A newer observation already updated this criterion.');
    const judgment = {
      target, state: args.state, evidence, observation_id: args.observation_id, sequence: observation.sequence,
    };
    const garment = { garment_id: id, description, criteria: { ...priorCriteria, [args.criterion]: judgment } };
    this.garments.set(id, garment);
    return { garment };
  }
}

export function registerGarments(ctx) {
  const sessions = new WeakMap();
  function ledger(session) {
    if (!session) throw new Error('Garment evidence requires an active Brain session.');
    if (!sessions.has(session)) sessions.set(session, new GarmentLedger());
    return sessions.get(session);
  }
  ctx.effect(() => ctx.tools.register({
    name: 'ex001_garments',
    description: 'List garment evidence or record one visual judgment against the goal. Keep a stable ID per physical item and record each requested fold or sort criterion independently. Use the actual observation ID and describe what the images show.',
    parameters: { type: 'object', additionalProperties: false, required: ['op'], properties: {
      op: { enum: ['list', 'record'], type: 'string' },
      garment_id: { type: 'string' }, description: { type: 'string' },
      criterion: { enum: criteria, type: 'string' }, state: { enum: states, type: 'string' },
      target: { type: 'string' }, evidence: { type: 'string' }, observation_id: { type: 'string' },
    } },
    output: { schema: { type: 'object', additionalProperties: true },
      render: (_args, result) => [{ type: 'text', text: JSON.stringify(result) }] },
    async execute(args, exec) { return ledger(exec.agent?.session).apply(args); },
  }));
  return (session, observation) => ledger(session).noteObservation(observation);
}
