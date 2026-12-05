"""Encoded padding must not make missing camera samples pass quality checks."""
import pytest
import validators


@pytest.mark.parametrize('missing', [67, 100])
def test_padded_video_does_not_pass_camera_completeness(tmp_path, missing):
    samples = [{'timestamp_unix_ms': 1000 + n * 33, 'path': str(n)} for n in range(100)]
    manifest = {'videos': {c: {'frames': 100, 'placeholder_frames': missing if c == 'right' else 0}
                           for c in validators.RECORD_CAMERA_NAMES}}
    result = validators.camera_frame_count(tmp_path, samples=samples, manifest=manifest)
    assert not result['ok']
    assert result['counts']['right'] == 100 - missing
    assert result['failures'] == ['right']


@pytest.mark.parametrize('missing', [-1, 101, 'bad'])
def test_invalid_placeholder_accounting_is_not_healthy(tmp_path, missing):
    manifest = {'duration_s': 100 / 30, 'videos': {
        c: {'frames': 100, 'placeholder_frames': missing if c == 'right' else 0}
        for c in validators.RECORD_CAMERA_NAMES}}
    assert not validators.camera_frame_count(tmp_path, samples=[], manifest=manifest)['ok']
