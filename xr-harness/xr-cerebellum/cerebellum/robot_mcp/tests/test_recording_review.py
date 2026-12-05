import base64
import io
import json

import cv2
import numpy as np
import pytest
from PIL import Image

from robot_toolset_mcp.recording_review import review_recording


def clip(root, ident='clip', episode='previous-episode'):
    directory = root / ident
    directory.mkdir()
    files = []
    for camera in ('front', 'left', 'right'):
        path = directory / f'{camera}.avi'
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 10, (32, 24))
        assert writer.isOpened()
        for intensity in (0, 40, 80, 120, 160):
            writer.write(np.full((24, 32, 3), intensity, dtype=np.uint8))
        writer.release()
        files.append(dict(camera=camera, path=f'/rap/output/{ident}/{path.name}', duration_s=.5, frames=5))
    value = dict(recording_id=ident, episode_id=episode, status='saved', fps=10, files=files)
    (directory / 'recording.json').write_text(json.dumps(value))
    return directory


def test_lists_previous_episodes_and_decodes_real_video(tmp_path):
    clip(tmp_path)
    result = review_recording(tmp_path).structuredContent
    assert result['recordings'][0]['episode_id'] == 'previous-episode'
    assert result['next_offset'] is None
    result = review_recording(tmp_path, 'clip')
    feedback = result.structuredContent['visual_feedback']
    assert result.structuredContent['historical'] and not result.structuredContent['current_observation']
    assert feedback['source'] == 'historical_recording'
    assert feedback['episode_id'] == 'previous-episode'
    assert feedback['status'] == 'ready'
    assert [f['frame_index'] for f in feedback['frames']] == [0, 2, 4] * 3
    images = [Image.open(io.BytesIO(base64.b64decode(c.data))) for c in result.content if c.type == 'image']
    assert len(images) == 9
    assert images[0].getpixel((10, 10))[0] < 5
    assert images[2].getpixel((10, 10))[0] > 150
    assert 'data_base64' not in json.dumps(result.structuredContent)


def test_camera_interval_and_pagination(tmp_path):
    clip(tmp_path, 'one'); clip(tmp_path, 'two')
    page = review_recording(tmp_path, limit=1).structuredContent
    assert page['total'] == 2 and page['next_offset'] == 1
    other = review_recording(tmp_path, offset=1, limit=1).structuredContent
    assert other['recordings'][0]['recording_id'] != page['recordings'][0]['recording_id']
    result = review_recording(tmp_path, 'one', camera='front', start_s=.1, end_s=.3, frame_count=2)
    frames = result.structuredContent['visual_feedback']['frames']
    assert [(f['camera'], f['time_s']) for f in frames] == [('front', .1), ('front', .3)]
    assert sum(c.type == 'image' for c in result.content) == 2


def test_missing_corrupt_or_out_of_range_video_is_not_visual_evidence(tmp_path):
    directory = clip(tmp_path)
    for start in (1, 100):
        result = review_recording(tmp_path, 'clip', start_s=start)
        assert result.structuredContent['visual_feedback']['status'] == 'unavailable'
        assert not any(c.type == 'image' for c in result.content)
    (directory / 'front.avi').write_bytes(b'not a video')
    assert review_recording(tmp_path, 'clip').structuredContent['visual_feedback']['status'] == 'unavailable'


def test_recording_path_is_confined(tmp_path):
    root = tmp_path / 'recordings'; root.mkdir()
    outside = clip(tmp_path, 'external')
    (root / 'external').symlink_to(outside, target_is_directory=True)
    for ident in ('../external', 'external', '/tmp/external'):
        with pytest.raises(ValueError):
            review_recording(root, ident)
    directory = clip(root)
    (directory / 'front.avi').unlink()
    (directory / 'front.avi').symlink_to(outside / 'front.avi')
    result = review_recording(root, 'clip')
    assert result.structuredContent['visual_feedback']['status'] == 'unavailable'
    assert 'leaves' in result.structuredContent['visual_feedback']['error']


def test_config_required_and_invalid_inputs(tmp_path):
    with pytest.raises(ValueError, match='rap_recording_dir'):
        review_recording(None)
    clip(tmp_path)
    for kwargs in ({'start_s': float('nan')}, {'start_s': 1, 'end_s': .5}, {'frame_count': 5}):
        with pytest.raises(ValueError):
            review_recording(tmp_path, 'clip', **kwargs)
    with pytest.raises(ValueError, match='camera'):
        review_recording(tmp_path, 'clip', camera='missing')
