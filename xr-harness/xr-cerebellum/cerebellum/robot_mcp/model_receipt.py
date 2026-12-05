"""Project Robot MCP text through the platform's existing receipt archive."""
from copy import deepcopy
import json
import logging


PROJECTED_TOOLS = {
    'toolset_health', 'robot_status', 'robot_get_state', 'robot_get_obs',
    'execute_action', 'robot_get_action_status', 'robot_env_state',
    'robot_env_score', 'execute_policy',
}
ARCHIVE_FIELDS = {
    'full_result_artifact', 'artifact_dir', 'trajectory_dir', 'original_artifact',
    'edit_artifact', 'execution_artifact', 'manifest', 'sha256',
}
RECORDING_FIELDS = {'recording_id', 'action_id', 'episode_id', 'status', 'error',
                    'keyframe_error', 'timebase', 'fps'}
FRAME_FIELDS = {'camera', 'frame', 'frame_index', 'time_s', 'timestamp_unix_ns',
                'width', 'height', 'native_width', 'native_height',
                'native_to_display', 'camera_geometry'}


def _project(value, field=''):
    if isinstance(value, list):
        return [_project(item, field) for item in value]
    if not isinstance(value, dict):
        return value
    if field == 'recording':
        return {k: deepcopy(v) for k, v in value.items() if k in RECORDING_FIELDS}
    if field == 'visual_feedback':
        result = {k: deepcopy(v) for k, v in value.items() if k != 'frames'}
        result['frames'] = [{k: deepcopy(v) for k, v in frame.items() if k in FRAME_FIELDS}
                            for frame in value.get('frames', [])]
        return result
    if field in {'camera_geometry', 'calibration', 'definition', 'semantics'}:
        return deepcopy(value)
    result = {}
    for key, item in value.items():
        if key in ARCHIVE_FIELDS or (key == 'search' and field == 'planning'):
            continue
        if key == 'last_call' and isinstance(item, dict):
            result[key] = {k: deepcopy(v) for k, v in item.items() if k in {'tool', 'call_id'}}
        else:
            result[key] = _project(item, key)
    return result


def project_receipt(name, result, *, store):
    """Archive first, shorten only JSON text; keep images and structured data exact.

    Contract/recording queries and unknown tools pass through. Archive failure
    returns the original reply, never turns completed motion into a retry.
    """
    content = result.get('content', [])
    if name not in PROJECTED_TOOLS or not content or content[0].get('type') != 'text':
        return result
    try:
        original = json.loads(content[0]['text'])
    except (KeyError, TypeError, ValueError):
        return result
    if not isinstance(original, dict):
        return result
    projected = _project(original)
    if projected == original:
        return result
    try:
        projected['full_receipt'] = store.save(result)
    except (OSError, ValueError, TypeError):
        logging.getLogger(__name__).exception('Robot MCP receipt archive failed; returning full result')
        return result
    return {**result, 'content': [
        {**content[0], 'text': json.dumps(projected, ensure_ascii=False, separators=(',', ':'))},
        *content[1:],
    ]}
