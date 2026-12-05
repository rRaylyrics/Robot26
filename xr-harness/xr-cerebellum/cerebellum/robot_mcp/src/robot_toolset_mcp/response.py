"""Small model-facing receipts; lossless originals remain in local artifacts."""
import copy
import hashlib
import json
import sys
from pathlib import Path


def archive(value, root):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    digest = hashlib.sha256(data).hexdigest()
    path = Path(root) / 'responses' / (digest + '.json')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError as exc:
        # An archive failure must not turn completed motion into a retryable error.
        print(f'Full result archive failed: {exc}', file=sys.stderr)
        return {'error': str(exc)}
    return {'path': str(path), 'sha256': digest}


def physical(value):
    return {k: v for k, v in value.items() if k not in {
        'joint_limits_m', 'joint_names', 'reachable_normalized_range',
        'closed_tolerance_m', 'opening_reference'}}


def compact(value):
    """Remove static contracts, never measured positions or execution outcomes."""
    value = copy.deepcopy(value)
    for sample in value.get('samples', []):
        sample.pop('semantics', None)
        state = sample.get('values', {})
        for key in ('physical', 'gripper_physical'):
            if key in state:
                state[key] = physical(state[key])
    progress = value.get('episode_progress', {})
    progress.pop('units', None)
    summary = value.get('execution_summary', {})
    summary.pop('interpretation', None)
    result = value.get('result', {})
    if isinstance(result, dict):
        for feedback in result.get('feedback', {}).values():
            measured = feedback.get('measured', {})
            if 'gripper_physical' in measured:
                measured['gripper_physical'] = physical(measured['gripper_physical'])
        recording = result.get('recording', {})
        for key in ('manifest', 'directory', 'rap_endpoint', 'storage'):
            recording.pop(key, None)
        for video in recording.get('files', []):
            video.pop('size_bytes', None)
            video.pop('mime_type', None)
    state, score = value.get('state', {}), value.get('score', {})
    if isinstance(score, dict):
        for key in ('episode_id', 'steps', 'step_limit', 'step_limit_enabled', 'done', 'success'):
            if key in score and score[key] == (value.get(key) if key == 'episode_id' else state.get(key)):
                score.pop(key)
    return value


def receipt(value, root):
    reference = archive(value, root)
    return {**compact(value), 'full_result_artifact': reference}
