"""Export integrity, task identity and filesystem isolation across the RPC boundary."""
import hashlib
import io
import json
from pathlib import Path
from unittest import mock
import zipfile

import pytest
from cerebellum_robot import motion_pb2 as pb
import device_recording


def exported(extra=None, task='task-a'):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('device.json', json.dumps({'schema': 'system0-recording-v1',
            'task_id': task, 'recording_id': 'record-a', 'clock_synchronized': False}))
        archive.writestr('samples/sample-100-000001/sample.json', json.dumps({'state': {}, 'images': {}}))
        for cam in ('front', 'left', 'right'):
            archive.writestr(f'samples/sample-100-000001/camera_{cam}.jpg', b'jpeg')
        if extra: archive.writestr(*extra)
    data = stream.getvalue()
    status = pb.RecordArtifacts(recording_id='record-a', task_id=task, status='ready',
        sample_count=1, started_at_unix_ms=90, ended_at_unix_ms=110, clock_id='robot:clock',
        artifacts=[pb.RecordArtifact(artifact_id='device', name='/ignored/robot/path.zip',
            size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
            media_type='application/vnd.system0.recording+zip')])
    stub = mock.Mock()
    stub.GetRecordArtifacts.return_value = status
    stub.DownloadRecordArtifact.side_effect = lambda *a, **kw: iter([
        pb.RecordArtifactChunk(offset=0, data=data[:40]), pb.RecordArtifactChunk(offset=40, data=data[40:])])
    return stub, status


def test_download_import_preserves_clocks_and_never_uses_remote_path(tmp_path):
    stub, info = exported()
    meta, root = device_recording.collect(stub, 'token', 'task-a', tmp_path)
    assert root.is_relative_to(tmp_path)
    assert (root / 'sample-100-000001/camera_front.jpg').read_bytes() == b'jpeg'
    assert meta['clock_id'] == 'robot:clock'
    assert not meta['clock_synchronized']
    assert not list(tmp_path.rglob('*.partial'))
    assert stub.DownloadRecordArtifact.call_args.args[0].recording_token == 'token'


@pytest.mark.parametrize('failure', ['task', 'checksum', 'offset', 'truncated', 'error'])
def test_invalid_or_incomplete_export_is_not_merged(tmp_path, failure):
    stub, info = exported()
    if failure == 'task': info.task_id = 'other'
    if failure == 'checksum': info.artifacts[0].sha256 = 'a' * 64
    if failure == 'offset': stub.DownloadRecordArtifact.side_effect = lambda *a, **kw: iter([pb.RecordArtifactChunk(offset=1, data=b'bad')])
    if failure == 'truncated': stub.DownloadRecordArtifact.side_effect = lambda *a, **kw: iter([])
    if failure == 'error': info.status, info.error = 'error', 'camera disconnected'
    with pytest.raises(RuntimeError): device_recording.collect(stub, 'token', 'task-a', tmp_path)
    assert not (tmp_path / 'system0/.import').exists()


@pytest.mark.parametrize('path', ['../escape', '/absolute', 'samples/../../escape', 'device.json', 'unexpected.txt'])
def test_archive_cannot_escape_task_or_replace_platform_files(tmp_path, path):
    stub, _ = exported((path, 'bad'))
    with pytest.raises(RuntimeError): device_recording.collect(stub, 'token', 'task-a', tmp_path)
    assert not (tmp_path / 'escape').exists()
    assert not (tmp_path / 'system0/.import').exists()
