"""Compact model receipts retain lossless evidence and control semantics."""
import copy
import json
from pathlib import Path
from unittest.mock import patch

from robot_toolset_mcp.response import compact, receipt
from robot_toolset_mcp.visual import visual_result
from robot_toolset_mcp.rap_visual import observation_result
from robot_toolset_mcp.rap_server import action_schema
from test_visual import recording, jpeg


def test_terminal_images_and_polling_keep_full_failed_recording(tmp_path):
    rec = recording()
    rec.update(fps=25, frames={c: 11 for c in ('front', 'left', 'right')})
    rec['files'] = [dict(camera=c, path=f'/remote/{c}.mp4') for c in ('front', 'left', 'right')]
    rec['keyframes'] = [{**rec['keyframes'][0], 'camera': c, 'frame_index': i, 'time_s': i / 25}
                        for c in ('front', 'left', 'right') for i in (0, 5, 10)]
    raw = dict(ok=False, status='failed', executed_sequence=2, error='third batch failed',
               result={'recording': rec, 'completion': 'not_executed'})
    for selection, count in [('last', 3), ('keyframes', 9)]:
        result = visual_result(raw, frame_selection=selection, artifact_dir=tmp_path)
        value = result.structuredContent
        assert sum(c.type == 'image' for c in result.content) == count
        assert not value['ok'] and value['executed_sequence'] == 2
        # Replay consumers use these to align control steps and video segments.
        assert value['result']['recording']['fps'] == 25
        assert value['result']['recording']['frames'] == rec['frames']
        assert value['result']['completion'] == 'not_executed'
        assert json.loads(Path(value['full_result_artifact']['path']).read_text()) == raw
        if selection == 'last':
            assert {f['frame_index'] for f in value['visual_feedback']['frames']} == {10}
    poll = visual_result(raw, include_images=False, artifact_dir=tmp_path)
    assert not any(c.type == 'image' for c in poll.content)
    assert poll.structuredContent['visual_feedback']['status'] == 'not_requested'
    assert len(rec['keyframes']) == 9


def test_missing_frame_and_archive_failure_do_not_change_motion_outcome(tmp_path):
    rec = recording(); rec['keyframes'] = [{'data_base64': 'bad'}]
    raw = {'ok': True, 'status': 'succeeded', 'result': {'recording': rec}}
    with patch.object(Path, 'write_bytes', side_effect=OSError('disk full')):
        result = visual_result(raw, frame_selection='last', artifact_dir=tmp_path)
    assert result.structuredContent['ok'] and not result.isError
    assert result.structuredContent['full_result_artifact']['error'] == 'disk full'
    assert result.structuredContent['visual_feedback']['status'] == 'unavailable'


def test_geometry_is_once_and_explicit_geometry_read_keeps_static_calibration(tmp_path):
    path = tmp_path / 'frame.jpg'; path.write_bytes(jpeg())
    rgb = dict(target=dict(instance_id='front', capability='rgb'), encoding='jpeg', path=str(path))
    geometry = dict(target=dict(instance_id='front', capability='camera_geometry'),
        semantics={'calibration': {'optical_frame_id': 'front.optical'}},
        values={'width': 32, 'height': 24, 'K': [[10, 0, 16], [0, 10, 12], [0, 0, 1]]})
    raw = {'samples': [rgb, geometry]}
    result = observation_result(raw, artifact_dir=tmp_path)
    assert len(result.structuredContent['samples']) == 1
    assert json.loads(result.content[1].text) == {
        'camera': 'front', 'frame': 0, 'width': 32, 'height': 24}
    assert result.structuredContent['visual_feedback']['frames'][0]['camera_geometry']['optical_frame_id'] == 'front.optical'
    assert json.loads(Path(result.structuredContent['full_result_artifact']['path']).read_text()) == raw
    explicit = observation_result({'samples': [geometry]}).structuredContent
    assert explicit['samples'][0]['values']['optical_frame_id'] == 'front.optical'
    assert explicit['samples'][0]['values']['K'] == geometry['values']['K']


def test_only_identical_score_fields_removed_and_physical_measurements_retained(tmp_path):
    raw = dict(episode_id='e', state={'steps': 3, 'done': False, 'success': False},
        score={'episode_id': 'e', 'steps': 3, 'done': False, 'success': True, 'score': 15},
        samples=[dict(semantics={'long': 'contract'}, values={'gripper_native': .5,
            'gripper': .38, 'gripper_physical': {'joint_positions_m': [.017],
                'opening_m': .017, 'grasp_status': 'unknown', 'joint_names': ['finger']}})])
    value = receipt(raw, tmp_path)
    assert value['score'] == {'success': True, 'score': 15}
    measured = value['samples'][0]['values']
    assert measured['gripper_native'] == .5 and measured['gripper'] == .38
    assert measured['gripper_physical']['grasp_status'] == 'unknown'
    assert measured['gripper_physical']['opening_m'] == .017
    assert json.loads(Path(value['full_result_artifact']['path']).read_text()) == raw
    assert compact(value) == value


def test_shared_schema_does_not_merge_instance_binding_or_change_inputs():
    from jsonschema import Draft202012Validator
    definition = {'input': {'type': 'object', '$defs': {'angle': {'type': 'number'}},
        'properties': {'q': {'$ref': '#/$defs/angle'}}, 'required': ['q']}}
    caps = [dict(instance_id=i, capability='move', definition=copy.deepcopy(definition)) for i in ('left', 'right')]
    original = copy.deepcopy(caps)
    variants, definitions = action_schema(caps)
    schema = {'oneOf': variants, '$defs': definitions}
    assert len(schema['$defs']) == 1 and len(schema['oneOf']) == 2
    validator = Draft202012Validator(schema)
    assert validator.is_valid({'instance_id': 'left', 'capability': 'move', 'action': {'q': 1}})
    assert not validator.is_valid({'instance_id': 'left', 'capability': 'move', 'action': {'q': '1'}})
    assert not validator.is_valid({'instance_id': 'unknown', 'capability': 'move', 'action': {'q': 1}})
    assert caps == original
