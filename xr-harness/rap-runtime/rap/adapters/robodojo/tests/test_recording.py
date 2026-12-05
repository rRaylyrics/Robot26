"""Video files and engine capture semantics, without Isaac or moving a robot."""
import json
import base64
from pathlib import Path

import numpy as np
import pytest

from rap.adapters.robodojo.recording import Recording
from rap.adapters.robodojo.tests.test_robodojo_engine import engine, target


def frames():
    return {name: np.full((64, 96, 3), 80, dtype=np.uint8)
            for name in ('camera.front', 'camera.wrist1', 'camera.wrist2')}


def test_action_keyframes_are_decoded_from_saved_video_and_bounded(tmp_path):
    cv2 = pytest.importorskip('cv2')
    recording = Recording(tmp_path, 'episode', 25, keyframes=True)
    for level in (20, 60, 100, 140, 180):
        recording.append({name: np.full((64, 96, 3), level, dtype=np.uint8) for name in frames()})
    result = recording.stop()
    assert result['status'] == 'saved' and not result['keyframe_error']
    assert len(result['keyframes']) == 9
    assert recording.stop() == result
    for frame in result['keyframes']:
        assert frame['frame_index'] in (0, 2, 4)
        assert frame['time_s'] == frame['frame_index'] / 25
        image = cv2.imdecode(np.frombuffer(base64.b64decode(frame['data_base64']), np.uint8), cv2.IMREAD_COLOR)
        assert abs(image.mean() - (20 + 40 * frame['frame_index'])) < 8
    assert sum(len(f['data_base64']) for f in result['keyframes']) < 2_000_000


def test_keyframe_failure_preserves_saved_video(tmp_path, monkeypatch):
    recording = Recording(tmp_path, 'episode', 25, keyframes=True)
    recording.append(frames())
    def fail():
        raise RuntimeError('decode failed')
    monkeypatch.setattr(recording, '_keyframes', fail)
    result = recording.stop()
    assert result['status'] == 'saved' and len(result['files']) == 3
    assert result['keyframes'] == [] and result['keyframe_error'] == 'decode failed'


def test_encoding_failure_is_not_reported_as_saved(tmp_path):
    recording = Recording(tmp_path, 'episode', 25)
    recording.append(frames())
    for writer in recording.writers.values():
        writer.kill()
        writer.wait()
    saved = recording.stop()
    assert saved['status'] == 'failed' and saved['error']
    assert saved['files'] == []
    assert recording.stop() == saved
