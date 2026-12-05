"""Explicit, replayable edits to a copy of a VLA chunk; never modify its source."""
import copy
import json
import math

from jsonschema import validate


def edit_schema(batch_schema=None):
    batch_schema = batch_schema or {'type': 'array', 'minItems': 1, 'items': {'type': 'object'}}
    span = {'start': {'type': 'integer', 'minimum': 0},
            'end': {'type': 'integer', 'minimum': 0}}
    vector = {'type': 'array', 'minItems': 6, 'maxItems': 6,
              'items': {'type': ['number', 'null']}}
    def variant(op, properties, required):
        return {'type': 'object', 'properties': {'op': {'const': op}, **span, **properties},
                'required': ['op', 'start', 'end', *required], 'additionalProperties': False}
    update = variant('update', {'instance_id': {'type': 'string', 'minLength': 1},
        'joint_positions': vector, 'joint_offsets': vector,
        'gripper': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'steps': {'type': 'integer', 'minimum': 1}}, ['instance_id'])
    update['anyOf'] = [{'required': [k]} for k in ['joint_positions', 'joint_offsets', 'gripper', 'steps']]
    update['not'] = {'required': ['joint_positions', 'joint_offsets']}
    return {'type': 'array', 'minItems': 1, 'maxItems': 100, 'items': {'oneOf': [
        update, variant('delete', {}, []),
        variant('replace', {'batches': {'type': 'array', 'minItems': 1, 'items': batch_schema}}, ['batches'])]}}


def apply_edits(original, edits):
    """Sequential zero-based [start,end) ranges refer to the working copy at that edit."""
    validate(edits, edit_schema())
    json.dumps(edits, allow_nan=False)
    result = copy.deepcopy(original)
    for edit in edits:
        start, end, op = edit['start'], edit['end'], edit['op']
        if not 0 <= start <= end <= len(result) or (start == end and op != 'replace'):
            raise ValueError('Edit range must be within the current chunk; only replace permits insertion at start=end')
        if op == 'delete':
            del result[start:end]
        elif op == 'replace':
            result[start:end] = copy.deepcopy(edit['batches'])
        else:
            for batch in result[start:end]:
                targets = [t for t in batch if t['instance_id'] == edit['instance_id']]
                if len(targets) != 1 or targets[0]['capability'] != 'move_joints':
                    raise ValueError('update requires exactly one move_joints target for that arm in every selected batch')
                action = targets[0]['action']
                for field in ['joint_positions', 'joint_offsets']:
                    if field in edit:
                        if len(action['joint_positions']) != 6:
                            raise ValueError('Joint updates require six joint positions')
                        for index, value in enumerate(edit[field]):
                            if value is not None:
                                action['joint_positions'][index] = (value if field == 'joint_positions'
                                    else action['joint_positions'][index] + value)
                for field in ['gripper', 'steps']:
                    if field in edit:
                        action[field] = edit[field]
    if not result:
        raise ValueError('Edited chunk cannot be empty')
    json.dumps(result, allow_nan=False)
    return result


def exact_diff(before, after, path=''):
    """Field-level before/after diff, including list length changes; not an executable patch."""
    if type(before) is type(after) and isinstance(before, dict):
        out = []
        for key in sorted(before.keys() | after.keys()):
            p = path + '/' + key.replace('~', '~0').replace('/', '~1')
            if key not in before: out.append({'op': 'add', 'path': p, 'after': after[key]})
            elif key not in after: out.append({'op': 'remove', 'path': p, 'before': before[key]})
            else: out.extend(exact_diff(before[key], after[key], p))
        return out
    if isinstance(before, list) and isinstance(after, list):
        out = []
        for i in range(max(len(before), len(after))):
            p = path + '/' + str(i)
            if i >= len(before): out.append({'op': 'add', 'path': p, 'after': after[i]})
            elif i >= len(after): out.append({'op': 'remove', 'path': p, 'before': before[i]})
            else: out.extend(exact_diff(before[i], after[i], p))
        return out
    return [] if before == after else [{'op': 'replace', 'path': path, 'before': before, 'after': after}]


def joint_step_metrics(batches, states=()):
    """Diagnostics only: angular jumps per control row, not a collision/speed certificate."""
    previous = {s['target']['instance_id']: s['values']['joints_pos'] for s in states
                if 'joints_pos' in s.get('values', {})}
    maxima = {}
    for batch in batches:
        for t in batch:
            if t['capability'] != 'move_joints': continue
            arm, action = t['instance_id'], t['action']; q = action['joint_positions']
            if arm in previous and len(previous[arm]) == len(q):
                jump = max(abs(a-b) for a,b in zip(q, previous[arm]))
                if not math.isfinite(jump): raise ValueError('Nonfinite joint step')
                maxima[arm] = max(maxima.get(arm, 0), jump)
            previous[arm] = q
    return {'max_joint_target_jump_rad': maxima,
            'interpretation': 'Includes current measured joints when supplied. A diagnostic, not a collision or velocity check; steps controls interpolation duration.'}
