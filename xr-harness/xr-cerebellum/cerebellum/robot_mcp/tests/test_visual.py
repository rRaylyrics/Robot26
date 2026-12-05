import base64
import io
import json
from PIL import Image
from robot_toolset_mcp.visual import visual_result


def jpeg():
    buffer = io.BytesIO()
    Image.new('RGB', (32, 24), 'red').save(buffer, format='JPEG')
    return buffer.getvalue()


def recording():
    return {'status': 'saved', 'recording_id': 'clip', 'episode_id': 'episode',
            'files': [{'camera': 'front', 'path': '/remote/front.mp4'}],
            'keyframes': [{'camera': 'front', 'frame_index': 0, 'time_s': 0,
                          'data_base64': base64.b64encode(jpeg()).decode()}]}


def test_observation_has_actual_pixels_and_no_base64_in_json(tmp_path):
    path = tmp_path/'front.jpg'; path.write_bytes(jpeg())
    result = visual_result({'samples': [{'path': str(path), 'encoding': 'jpeg',
        'target': {'instance_id': 'front'}, 'timestamp_unix_ns': 12}]}, observation=True)
    assert [c.type for c in result.content] == ['text', 'text', 'image']
    assert result.structuredContent['visual_feedback']['status'] == 'ready'
    assert result.content[-1].mimeType == 'image/jpeg'
    assert Image.open(io.BytesIO(base64.b64decode(result.content[-1].data))).size == (32,24)
    assert 'data_base64' not in json.dumps(result.structuredContent)


def test_failed_motion_preserves_video_pixels_and_original_outcome():
    value = {'ok': False, 'status': 'failed', 'error': 'tolerance', 'result': {'recording': recording()}}
    result = visual_result(value)
    assert not result.isError and result.structuredContent['status'] == 'failed'
    assert result.structuredContent['ok'] is False  # invocation success != motion success
    assert result.structuredContent['visual_feedback']['status'] == 'ready'
    assert result.content[-1].type == 'image'
    assert 'keyframes' not in result.structuredContent['result']['recording']
    assert value['result']['recording']['keyframes']  # caller/cache unchanged


def test_broken_or_partial_visuals_never_relabel_successful_motion():
    for rec in [None, {**recording(), 'status': 'failed'},
                {**recording(), 'files': [{'camera': 'missing'}]},
                {**recording(), 'keyframes': [{'data_base64': 'invalid!'}]}]:
        result = visual_result({'ok': True, 'status': 'succeeded', 'result': {'recording': rec or {}}})
        assert not result.isError
        assert result.structuredContent['status'] == 'succeeded'
        assert result.structuredContent['visual_feedback']['status'] == 'unavailable'
        assert not any(c.type == 'image' for c in result.content)


def test_state_and_missing_images_do_not_produce_visual_proof():
    for value in [{'samples': [{'values': {'gripper': .185}}]},
                  {'samples': [{'path': '/missing', 'encoding': 'jpeg', 'target': {'instance_id': 'front'}}]}]:
        assert visual_result(value, observation=True).structuredContent['visual_feedback']['status'] == 'unavailable'


def test_image_feedback_has_no_motion_permission_or_expiry():
    result = visual_result({'ok': True, 'result': {'recording': recording()}})
    feedback = result.structuredContent['visual_feedback']
    assert feedback['status'] == 'ready'
    assert 'validity' not in feedback and 'expires_after_s' not in feedback
    assert any(c.type == 'image' for c in result.content)


def test_action_and_observation_deliver_same_native_size(tmp_path):
    buffer = io.BytesIO()
    Image.new('RGB', (640, 480), 'blue').save(buffer, format='JPEG')
    data = buffer.getvalue()
    path = tmp_path/'camera.jpg'; path.write_bytes(data)
    obs = visual_result({'samples': [{'path': str(path), 'encoding': 'jpeg',
        'target': {'instance_id': 'front'}, 'timestamp_unix_ns': 12}]}, observation=True)
    rec = recording()
    rec['keyframes'][0]['data_base64'] = base64.b64encode(data).decode()
    action = visual_result({'result': {'recording': rec}})
    for result in (obs, action):
        frame = result.structuredContent['visual_feedback']['frames'][0]
        assert (frame['width'], frame['height']) == (640, 480)
        assert (frame['native_width'], frame['native_height']) == (640, 480)
        assert Image.open(io.BytesIO(base64.b64decode(result.content[-1].data))).size == (640, 480)
        label = json.loads(result.content[-2].text)
        assert (label['width'], label['height']) == (640, 480)
    assert action.structuredContent['visual_feedback']['frames'][0]['native_to_display'] == [[1,0,0],[0,1,0],[0,0,1]]
