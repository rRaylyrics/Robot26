"""Bounded discovery and lossless VLA proposals for the dedicated robot profile."""
import copy
import hashlib
import json
import math
import time
import uuid
from pathlib import Path
from .proposal_edits import apply_edits, exact_diff, joint_step_metrics

# Reviewing a paginated trajectory can take several model requests. Keep this
# separate from the wall-clock freshness window used outside step-driven simulation.
# Episode/step changes and any attempted motion still invalidate immediately.
PROPOSAL_REVIEW_SECONDS = 600

CORE_TOOLS = {'toolset_health', 'object_segment', 'robot_describe', 'robot_get_obs', 'execute_action',
              'robot_get_proposal', 'robot_get_action_status', 'robot_env_state', 'vla_infer'}


def describe_page(client, instance_id='', capability='', section='summary', offset=0):
    """Full contracts remain available through bounded RAP tool pages, never shell/read."""
    caps = [c for c in client.capabilities.values() if
            (not instance_id or c['instance_id'] == instance_id) and
            (not capability or c['capability'] == capability)]
    if section == 'summary':
        value = {'protocol_version': client.description['protocol_version'],
                 'runtime_id': client.description.get('runtime_id'),
                 'capabilities': [{'instance_id': c['instance_id'], 'capability': c['capability'],
                    'kind': c['definition']['kind'], 'profile': c['definition']['profile']} for c in caps],
                 'environment': {'engine': (client.environment or {}).get('engine'),
                    'recording': (client.environment or {}).get('recording')},
                 'usage': 'For exact contracts select instance_id + capability, section=input|semantics|output|verification. For Env select section=environment. Follow next_offset with identical selectors. No filesystem read is needed.'}
    elif section == 'devices':
        value = client.description.get('devices', [])
    elif section == 'environment':
        value = client.environment
    elif section in {'input', 'output', 'semantics', 'verification'}:
        if not caps:
            reason = ('Depth is not exposed by this MCP. ' if capability == 'depth' else '')
            raise ValueError(reason + f'No advertised capability matches instance_id={instance_id!r}, capability={capability!r}. '
                             'Call robot_describe(section="summary") for available instance/capability pairs.')
        if len(caps) != 1:
            raise ValueError(f'{len(caps)} capabilities match. Select one instance_id and capability from robot_describe(section="summary") for contract details.')
        value = caps[0].get(section) if section == 'verification' else caps[0]['definition'].get(section)
    else:
        raise ValueError('Unknown Describe section')
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if offset < 0 or offset > len(encoded):
        raise ValueError('Describe offset outside document')
    # ASCII escaping by the transport can expand non-ASCII text; cap characters.
    size = 3000
    if len(encoded) <= size and offset == 0:
        return {'section': section, 'data': value, 'next_offset': None}
    end = min(offset + size, len(encoded))
    return {'section': section, 'instance_id': instance_id, 'capability': capability,
            'offset': offset, 'json_fragment': encoded[offset:end],
            'next_offset': end if end < len(encoded) else None, 'total_characters': len(encoded)}


class RobotPolicy:
    """Process-scoped proposals with episode consistency and auditable edits."""
    def __init__(self, root, clock=time.monotonic, *, step_driven=False):
        self.root = Path(root) / 'robot_policy' / uuid.uuid4().hex
        self.root.mkdir(parents=True)
        self.clock = clock
        self.step_driven = step_driven
        self.proposal = None

    def save(self, value):
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        path = self.root / (digest + '.json')
        path.write_bytes(encoded)
        return {'path': str(path), 'sha256': digest}

    def invalidate(self):
        self.proposal = None

    @staticmethod
    def stamp(env):
        state = env.get('state', {})
        return (env['episode_id'], state.get('steps', state.get('step')), state.get('physics_steps'))

    def propose(self, inference, env):
        if inference['expected_episode_id'] != env['episode_id']:
            raise ValueError('VLA observation episode changed; infer again')
        stamp = self.stamp(env)
        states = [s['values'] for s in inference.get('observation', {}).get('samples', []) if 'values' in s and s.get('target', {}).get('capability') == 'state']
        state_bound = self.step_driven and bool(states) and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 and v == int(v)
            for v in stamp[1:])
        if state_bound and not all(s.get('episode_id') == stamp[0] and s.get('simulation_step') == stamp[2] for s in states):
            raise ValueError('VLA observation simulation state changed; infer again')
        handle = uuid.uuid4().hex
        artifact = self.save(inference)
        self.proposal = {'id': handle, 'inference': copy.deepcopy(inference),
                         'stamp': stamp, 'state_bound': state_bound, 'time': self.clock(), 'original_artifact': artifact}
        return {'proposal_id': handle, 'expected_episode_id': inference['expected_episode_id'],
                'expires_after_s': None if state_bound else PROPOSAL_REVIEW_SECONDS,
                'validity': 'simulation_state' if state_bound else 'wall_clock',
                'format': inference['format'], 'batch_count': len(inference['batches']),
                'first_batch': inference['batches'][0], 'last_batch': inference['batches'][-1],
                'validation_errors': inference['validation_errors'], 'original_artifact': artifact,
                'execution': 'Original: execute_action(proposal_id) without batches/edits. To correct joint/gripper/timing or a segment, inspect robot_get_proposal, then execute_action(proposal_id, proposal_edits); correction_reason is optional. Edits and original remain auditable; EEF conversion is unnecessary.'}

    def current_proposal(self, proposal_id, env):
        p = self.proposal
        if not p or p['id'] != proposal_id or p['stamp'] != self.stamp(env) or (not p['state_bound'] and self.clock()-p['time'] > PROPOSAL_REVIEW_SECONDS):
            raise ValueError('Unknown, consumed, stale or expired proposal; reconcile previous execution before inferring again')
        return p

    def proposal_page(self, proposal_id, env, offset=0, limit=10):
        p = self.current_proposal(proposal_id, env)
        batches = p['inference']['batches']
        if not 0 <= offset < len(batches) or not 1 <= limit <= 20:
            raise ValueError('Proposal page outside chunk or limit outside 1..20')
        end = min(offset+limit, len(batches))
        return {'proposal_id': proposal_id, 'batch_count': len(batches),
                'expires_in_s': None if p['state_bound'] else max(0, PROPOSAL_REVIEW_SECONDS - (self.clock() - p['time'])),
                'validity': 'simulation_state' if p['state_bound'] else 'wall_clock',
                'batches': [{'index': i, 'targets': copy.deepcopy(batches[i])} for i in range(offset, end)],
                'next_offset': end if end < len(batches) else None,
                'original_artifact': p['original_artifact'],
                'joint_step_metrics': joint_step_metrics(batches),
                'note': 'Read-only original proposal. Reading does not refresh expiry or authorize correction.'}

    def resolve(self, *, proposal_id, batches, correction_reason, episode, env,
                proposal_edits=None):
        if not episode or episode != env['episode_id']:
            raise ValueError('Current expected_episode_id is required')
        p = self.current_proposal(proposal_id, env) if proposal_id else None
        editing = batches is not None or proposal_edits is not None
        if p and not editing:
            if p['inference']['validation_errors']:
                raise ValueError('VLA proposal has validation errors; correct explicitly or infer again')
            return copy.deepcopy(p['inference']['batches']), {'mode': 'vla_original',
                'proposal_id': proposal_id, 'original_artifact': p['original_artifact']}
        if proposal_edits is not None and (not p or batches is not None):
            raise ValueError('proposal_edits requires proposal_id and cannot be combined with batches')
        original = p['inference']['batches'] if p else None
        edited = apply_edits(original, proposal_edits) if proposal_edits is not None else copy.deepcopy(batches)
        if not edited: raise ValueError('Provide nonempty batches or a proposal_id')
        provenance = {'mode': 'vla_edited' if p else 'direct'}
        if correction_reason:
            provenance['reason'] = correction_reason
        if p:
            diff = exact_diff(original, edited, '/batches')
            if not diff: raise ValueError('Edits make no change; execute the original proposal instead')
            audit = {'proposal_id': proposal_id, 'original_artifact': p['original_artifact'],
                     'proposal_edits': proposal_edits, 'batches': edited, 'diff': diff, **provenance}
            provenance.update({'proposal_id': proposal_id, 'original_artifact': p['original_artifact'],
                'edit_artifact': self.save(audit), 'diff_summary': {'changed_fields': len(diff),
                'original_batch_count': len(original), 'edited_batch_count': len(edited), 'first_changes': diff[:6]},
                'joint_step_metrics': joint_step_metrics(edited)})
        return edited, provenance


def summarize_execution(value):
    """A prepare failure applies to the next input, not earlier committed batches."""
    result = copy.deepcopy(value)
    committed = int(result.get('executed_sequence') or 0)
    result['execution_summary'] = {
        'committed_batch_count': committed,
        'partial_execution': committed > 0 and result.get('status') != 'succeeded',
        'terminal_input_completion': result.get('result', {}).get('completion'),
        'interpretation': ('Earlier batches DID execute. A terminal not_executed/prepare failure refers '
            'only to the failing input; do not replay the whole chunk. Read Env score/done to '
            'distinguish task completion from motion failure.' if committed else
            'No committed batches reported. Reconcile outcome by request_id before any retry.'),
    }
    return result


def episode_progress(snapshot):
    """Expose authoritative control-step budget; never infer it from physics substeps."""
    state = snapshot.get('state', {})
    score = snapshot.get('score', {})
    return {'status': 'available', 'source': 'RAP Env.GetState',
            'episode_id': snapshot['episode_id'], 'task': state.get('task'),
            'control_steps': state.get('steps'), 'physics_steps': state.get('physics_steps'),
            'control_step_limit': state.get('step_limit'),
            'remaining_control_steps': state.get('remaining_steps'),
            'done': state.get('done'), 'success': state.get('success'), 'score': score.get('score'),
            'units': 'Task budget is measured in CONTROL steps. Arm state simulation_step is a PHYSICS substep counter; never subtract it from control_step_limit.'}


def current_progress(client):
    """A failed extra read must not turn an already executed action into a retry."""
    try:
        return episode_progress(client.env_state(include_score=True))
    except Exception as exc:
        return {'status': 'unavailable', 'error': str(exc),
                'instruction': 'Execution outcome is unchanged. Read robot_env_state; do not infer a budget or retry motion.'}
