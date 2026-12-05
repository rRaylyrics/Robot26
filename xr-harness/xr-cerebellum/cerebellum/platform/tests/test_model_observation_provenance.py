import importlib.util
import base64
import hashlib
import io
import json
from pathlib import Path
import zipfile

import av
import numpy as np
import pytest
import motion_loop
from google.protobuf import struct_pb2
from cerebellum_robot.rap_protocol import rap_pb2 as pb


def test_model_capture_log_keeps_identity_without_pixels(capsys):
    observation = {'rgb_arrays': {'camera_front': np.zeros((4, 4, 3))},
                   'metadata': {'camera_front': {'frame_id': 'epoch:7', 'clock_id': 'camera',
                                                'timestamp_unix_ms': 100, 'width': 4}},
                   'state_metadata': [{'frame_id': 'state:9'}], 'alignment_quality': 'receipt_only'}
    motion_loop._log_model_observation(observation, cycle=2, source='prefetch')
    event = json.loads(capsys.readouterr().out)
    assert event['phase'] == 'model_observation'
    assert event['capture_source'] == 'prefetch'
    assert event['camera_samples']['camera_front']['frame_id'] == 'epoch:7'
    assert event['state_samples'] == [{'frame_id': 'state:9'}]
    assert event['alignment_quality'] == 'receipt_only'
    assert 'rgb_arrays' not in event


@pytest.mark.parametrize('fault', [None, 'identity', 'clock', 'video'])
@pytest.mark.parametrize('source', ['model', 'link', 'link_refs'])
def test_archive_resolver_decodes_exact_reference_and_never_guesses(tmp_path, fault, source):
    path = Path(__file__).resolve().parents[3] / 'cerebellum/tools/acceptance/verify_observation_archive.py'
    spec = importlib.util.spec_from_file_location('archive_verifier', path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    raw = io.BytesIO()
    with av.open(raw, 'w', format='mp4') as container:
        stream = container.add_stream('libx264', rate=1)
        stream.width = stream.height = 16
        stream.pix_fmt = 'yuv420p'
        frame = av.VideoFrame.from_ndarray(np.zeros((16, 16, 3), dtype=np.uint8), format='rgb24')
        for packet in stream.encode(frame): container.mux(packet)
        for packet in stream.encode(): container.mux(packet)
    state = {'frame_id': 'state:1', 'instance': 'slave_left',
             'capability': 'state', 'clock_id': 'robot',
             'timestamp_unix_ns': 1000000, 'timestamp_source': 'header'}
    native = pb.Sample(timestamp_unix_ns=1000000, clock_id='robot',
                       frame_id='device-native-old-id', timestamp_source='header',
                       values=struct_pb2.Struct(),
                       target=pb.TargetRef(instance_id='slave_left',
                                           capability='state'))
    native.values['joint'] = 1.0
    payload = native.SerializeToString()
    sidecar = {'schema': 'cerebellum-consumed-state-v1',
               'frame_id': state['frame_id'], 'instance': state['instance'],
               'capability': state['capability'], 'clock_id': state['clock_id'],
               'timestamp_unix_ns': state['timestamp_unix_ns'],
               'timestamp_source': state['timestamp_source'],
               'payload_bytes': len(payload),
               'payload_sha256': hashlib.sha256(payload).hexdigest(),
               'payload_b64': base64.b64encode(payload).decode('ascii')}
    row = {'timestamp_unix_ms': 100, 'path': 'frames/sample-100', 'state_samples': [state]}
    event = {'phase': 'model_observation', 'cycle': 1, 'capture_source': 'sync',
             'camera_samples': {}, 'state_samples': [state]}
    videos = {}
    for camera in ('front', 'left', 'right'):
        row.update({camera + '_frame_id': camera + ':1', camera + '_clock_id': 'camera',
                    camera + '_ts_unix_ms': 100})
        event['camera_samples']['camera_' + camera] = {
            'frame_id': camera + ':1', 'clock_id': 'camera', 'timestamp_unix_ms': 100}
        videos[camera] = {'url_name': camera + '.mp4', 'frame_sample_ms': [100]}
    references = {role + '_camera_sample': dict(event['camera_samples']['camera_front'])
                  for role in ('initial', 'prev')} if source == 'link_refs' else {}
    if source == 'link_refs' and fault in ('identity', 'clock'):
        references['prev_camera_sample']['frame_id' if fault == 'identity' else 'clock_id'] = 'other'
    if source != 'link_refs' and fault == 'identity': event['camera_samples']['camera_front']['frame_id'] = 'other:1'
    if source != 'link_refs' and fault == 'clock': event['camera_samples']['camera_front']['clock_id'] = 'other'
    watcher_events = []
    if source in ('link', 'link_refs'):
        from test_judge_states import SlidingWindowVoteTests
        harness = SlidingWindowVoteTests()
        try:
            watcher_events, _, _, _ = harness._run_loop([{'state': 'ongoing',
                'camera_samples': event['camera_samples'], 'state_samples': [state],
                'alignment_quality': 'receipt_only', **references}])
        finally:
            harness.doCleanups()
    archive_path = tmp_path / 'download.zip'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('state.json', json.dumps({'samples': [row]}))
        archive.writestr('manifest.json', json.dumps({'videos': videos}))
        archive.writestr('consumed_states.jsonl', json.dumps(sidecar) + '\n')
        archive.writestr('vla.log', json.dumps(event) + '\n')
        archive.writestr('watcher.log', 'I1108 native diagnostic\n' + ''.join(json.dumps(row) + '\n' for row in watcher_events))
        for camera in videos:
            if fault != 'video' or camera != 'front':
                archive.writestr(camera + '.mp4', raw.getvalue())
    result = verifier.verify(archive_path, 'model' if source == 'model' else 'judge')
    assert result['complete'] is (fault is None)
    if source != 'model':
        assert result['diagnostic_lines'] == {'watcher.log': [1]}
    assert verifier.verify(archive_path, 'all')['complete'] is (fault is None and source != 'model')
    if source == 'link_refs':
        assert [row['reference_role'] for row in result['captures']] == [None, 'initial', 'prev']
    if fault:
        index = -1 if source == 'link_refs' else 0
        assert result['captures'][index]['cameras']['camera_front']['status'] == 'missing'

    if source == 'link_refs' and fault is None:
        # Old logs that mention a sent historical image without its full source
        # must report incomplete instead of silently validating CURRENT alone.
        legacy_path = tmp_path / 'legacy.zip'
        for row in watcher_events:
            if row.get('phase') == 'watcher_judge':
                row.pop('prev_camera_sample', None)
                row['prev_md5'] = 'sent-image'
        with zipfile.ZipFile(archive_path) as original, zipfile.ZipFile(legacy_path, 'w') as legacy:
            for name in original.namelist():
                legacy.writestr(name, (''.join(json.dumps(row) + '\n' for row in watcher_events)
                                      if name == 'watcher.log' else original.read(name)))
        legacy_result = verifier.verify(legacy_path, 'judge')
        assert not legacy_result['complete']
        assert legacy_result['captures'][-1]['reference_role'] == 'prev'
        assert legacy_result['captures'][-1]['cameras']['camera_front']['status'] == 'missing'

        malformed_path = tmp_path / 'malformed.zip'
        with zipfile.ZipFile(archive_path) as original, zipfile.ZipFile(malformed_path, 'w') as malformed:
            for name in original.namelist():
                malformed.writestr(name, original.read(name) +
                    (b'{"phase": "watcher_judge", BROKEN\n' if name == 'watcher.log' else b''))
        with pytest.raises(json.JSONDecodeError):
            verifier.verify(malformed_path, 'judge')

    if source == 'model' and fault is None:
        bad_path = tmp_path / 'bad-state-hash.zip'
        bad_sidecar = dict(sidecar, payload_sha256='0' * 64)
        with zipfile.ZipFile(archive_path) as original, zipfile.ZipFile(bad_path, 'w') as bad:
            for name in original.namelist():
                content = (json.dumps(bad_sidecar) + '\n'
                           if name == 'consumed_states.jsonl' else original.read(name))
                bad.writestr(name, content)
        checked = verifier.verify(bad_path, 'model')
        assert not checked['complete']
        assert checked['captures'][0]['states'][0]['status'] == 'hash_mismatch'
