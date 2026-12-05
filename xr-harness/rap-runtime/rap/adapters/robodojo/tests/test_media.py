"""Shared capture, isolated encoding and video lifecycle without Isaac."""

from rap.tests import ROOT
import base64
import io
import os
from pathlib import Path
import sys
import tempfile
import time

import cv2
import numpy as np
import pytest

from rap.adapters.robodojo.frames import Frames, SIZE, SLOTS
from rap.adapters.robodojo.media import Recorder, StateReader
from rap.adapters.robodojo.transport import Channel


class RawRing:
    def __init__(self):
        self.file = tempfile.TemporaryFile()
        self.file.truncate(SIZE)
        self.frames = Frames(self.file.fileno())
        self.step = 0
        self.frames.publish(self.raw())

    def raw(self, recordable=False):
        self.step += int(recordable)
        return dict(scene={"objects": {}}, arms={}, env={'ready': True, 'steps': self.step, 'physics_steps': 10*self.step, 'episode_id': 'test', 'score': {'score': 0}},
            fps=25, timestamp_unix_ns=time.time_ns(), recordable=recordable,
            rgb={n: np.full((64, 96, 3), 80, np.uint8) for n in
                 ('camera.front', 'camera.wrist1', 'camera.wrist2')},
            depth={'camera.front': np.array([[1.25, np.inf, 0]], np.float32)},
            camera_geometry={'camera.front': {'capture_id': 'same', 'simulation_step': 0}})

    def close(self):
        self.frames.close()
        self.file.close()


@pytest.fixture
def ring():
    ring = RawRing()
    yield ring
    ring.close()


def test_rgbd_same_capture_lossless_and_no_physics_reads(ring):
    reader = StateReader(ring.frames)
    sequence = ring.frames.latest()
    result = reader.call('snapshot', images=True, geometry=True, depth=True)
    depth = np.load(io.BytesIO(base64.b64decode(result['depth']['camera.front'])), allow_pickle=False)
    np.testing.assert_array_equal(depth, ring.raw()['depth']['camera.front'])
    assert depth.dtype == np.float32
    assert result['camera_geometry']['camera.front']['capture_id'] == 'same'
    assert reader.call('snapshot', images=True, geometry=True, depth=True) is result
    assert ring.frames.latest() == sequence
    raw = ring.raw()
    raw['env'] = {'ready': False, 'episode_id': 'test', 'error': 'resetting'}
    ring.frames.publish(raw)
    with pytest.raises(RuntimeError, match='resetting'):
        reader.call('snapshot', images=True)
    assert not reader.call('env_state')['ready']
    with pytest.raises(RuntimeError, match='resetting'):
        reader.call('env_snapshot', include_score=True)


def test_state_and_images_copy_the_same_native_capture_once(ring, monkeypatch):
    reads = []
    read = ring.frames.read

    def counted_read():
        reads.append(1)
        return read()

    monkeypatch.setattr(ring.frames, 'read', counted_read)
    reader = StateReader(ring.frames)
    state = reader.call('snapshot')
    images = reader.call('snapshot', jpeg=True)
    reader.call('env_state')
    assert images['timestamp_unix_ns'] == state['timestamp_unix_ns']
    assert len(reads) == 1
    ring.frames.publish(ring.raw())
    assert reader.call('snapshot')['timestamp_unix_ns'] > state['timestamp_unix_ns']
    assert len(reads) == 2


def test_health_reads_only_committed_metadata_and_preserves_real_capture_time(ring, monkeypatch):
    from rap.adapters.robodojo import frames
    raw=ring.raw();raw['camera_error']='相机错误'*1000
    raw['env'].update(physics_steps=250, physics_dt_s=.004, decimation=10, simulation_time_s=1.)
    ring.frames.publish(raw)
    monkeypatch.setattr(frames.pickle,'loads',lambda _:pytest.fail('health must not deserialize pixels'))
    health=ring.frames.health()
    assert health['ready'] and health['episode_id']=='test'
    assert int(health['timestamp_unix_ns'])==raw['timestamp_unix_ns']
    assert health['camera_error'] and len(health['camera_error'])<=256
    assert health['physics_steps']==250 and health['simulation_time_s']==1.


def test_compressed_preview_and_lossless_collection_share_capture_without_relabeling(ring):
    reader=StateReader(ring.frames)
    raw=reader.call('snapshot',images=True,jpeg=True)
    for camera in raw['images']:
        assert base64.b64decode(raw['images'][camera]).startswith(b'\x89PNG')
        jpeg=base64.b64decode(raw['jpeg_images'][camera])
        assert jpeg.startswith(b'\xff\xd8')
        pixels=cv2.imdecode(np.frombuffer(jpeg,np.uint8),cv2.IMREAD_COLOR)
        assert pixels.shape==(64,96,3)
    assert raw['timestamp_unix_ns']==int(ring.frames.health()['timestamp_unix_ns'])


def test_native_recording_group_uses_one_physics_capture_and_reuses_idle_identity(ring, monkeypatch):
    def publish(step=10, episode='one'):
        raw = ring.raw()
        raw['env'].update(physics_steps=step, physics_dt_s=.004, decimation=10,
            simulation_time_s=step*.004, episode_id=episode)
        raw['arms'] = {side: dict(capture_id=f'{episode}:{step}', simulation_step=step,
            episode_id=episode, joints_pos=[0]*6) for side in ('left','right')}
        raw['camera_geometry'] = {camera: dict(capture_id=f'{episode}:{step}',
            simulation_step=step, episode_id=episode, optical_frame_id=camera+'.optical') for camera in raw['rgb']}
        ring.frames.publish(raw)
        return raw
    raw = publish()
    reader = StateReader(ring.frames)
    frame = reader.call('recording_frame')
    assert frame['clock']['simulation_time_s'] == .04
    assert len(frame['images']) == 3 and len(frame['states']) == 2
    assert all(image['simulation_clock'] == frame['clock'] for image in frame['images'])
    assert frame['timestamp_unix_ns'] == str(raw['timestamp_unix_ns'])
    with monkeypatch.context() as patch:
        patch.setattr(ring.frames, 'read', lambda: pytest.fail('idle cursor must not copy pixels'))
        assert reader.call('recording_frame', after=['one',10]) is None
    publish()  # Idle render captures are not more simulation time.
    assert reader.call('recording_frame') is frame
    assert reader.call('recording_frame')['timestamp_unix_ns'] == str(raw['timestamp_unix_ns'])
    publish(20)
    assert reader.call('recording_frame')['clock']['simulation_time_s'] == .08
    publish(0,'two')
    assert reader.call('recording_frame')['clock']['episode_id'] == 'two'
    bad = publish(10,'two'); bad['camera_geometry']['camera.front']['simulation_step'] = 9
    ring.frames.publish(bad)
    with pytest.raises(RuntimeError, match='camera and physics clock differ'):
        reader.call('recording_frame')
    bad['camera_error'] = 'camera unavailable'; ring.frames.publish(bad)
    with pytest.raises(RuntimeError, match='camera unavailable'):
        reader.call('recording_frame')


def test_manual_and_action_video_share_raw_frames_and_idle_is_not_recorded(ring, tmp_path):
    recorder = Recorder(ring.frames, tmp_path)
    started = recorder.call('start_recording')
    assert recorder.call('start_recording') == started
    action = recorder.call('start_action_recording', action_id='a')
    assert action['recording_id'] != started['recording_id']
    for recordable in (False, True, False, True):
        ring.frames.publish(ring.raw(recordable=recordable))
        recorder.drain()
    assert all(n == 2 for n in recorder.call('recording_info')['frames'].values())
    clip = recorder.call('stop_action_recording', action_id='a')
    assert clip['status'] == 'saved' and len(clip['keyframes']) == 6
    assert recorder.recordings['manual'].active
    assert recorder.call('stop_action_recording', action_id='other')['status'] == 'empty'
    saved = recorder.call('stop_recording')
    assert saved == recorder.call('stop_recording')
    for item in saved['files']:
        assert item['frames'] == 2 and item['duration_s'] == .08
        cap = cv2.VideoCapture(item['path'])
        assert cap.read()[0] and cap.get(cv2.CAP_PROP_FRAME_COUNT) == 2
        cap.release()
    recorder.close()


def test_capture_error_and_overrun_report_incomplete_video(ring, tmp_path):
    recorder = Recorder(ring.frames, tmp_path)
    recorder.call('start_recording')
    raw = ring.raw(True)
    raw['camera_error'] = 'camera unavailable'
    ring.frames.publish(raw)
    result = recorder.call('stop_recording')
    assert result['status'] == 'failed' and result['error'] == 'camera unavailable'
    recorder.call('start_recording')
    for _ in range(SLOTS + 2):
        ring.frames.publish(ring.raw(True))
    result = recorder.call('stop_recording')
    assert result['status'] == 'failed' and 'behind' in result['error']
    recorder.close()


def test_empty_clip_and_no_encoding_on_producer(ring, tmp_path):
    recorder = Recorder(ring.frames, tmp_path)
    recorder.call('start_recording')
    for _ in range(3):
        ring.frames.publish(ring.raw())
        recorder.drain()
    result = recorder.call('stop_recording')
    assert result['status'] == 'empty' and not result['files']
    assert not list(tmp_path.rglob('*.mp4'))
    recorder.close()


def test_processes_use_shared_frames_and_slow_recorder_does_not_block_state_or_publisher(ring, tmp_path):
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    channels = {}
    try:
        for role in ('state', 'record'):
            channels[role] = Channel([sys.executable, '-m', 'rap.adapters.robodojo.media',
                '--frames-fd', str(ring.file.fileno()), '--role', role, '--output', str(tmp_path)],
                env=env, directory=tmp_path, log=tmp_path / (role + '.log'),
                pass_fds=(ring.file.fileno(),))
        channels['record'].call('start_recording')
        # Stop the encoding process: simulation publishing and state still work.
        import signal
        os.kill(channels['record'].process.pid, signal.SIGSTOP)
        started = time.monotonic()
        for _ in range(SLOTS + 2):
            ring.frames.publish(ring.raw(True))
        assert time.monotonic() - started < 1
        result = channels['state'].call('snapshot', images=True, depth=True, geometry=True)
        assert result['images'] and result['depth']
        os.kill(channels['record'].process.pid, signal.SIGCONT)
        result = channels['record'].call('stop_recording')
        assert result['status'] == 'failed' and 'behind' in result['error']
    finally:
        for channel in channels.values():
            if channel.process.poll() is None:
                import signal
                os.kill(channel.process.pid, signal.SIGCONT)
            channel.close()


def test_reset_finalizes_after_success_and_rejected_reset_keeps_recording():
    from unittest.mock import Mock
    from rap.adapters.robodojo.transport import WorkerProcess
    worker = WorkerProcess.__new__(WorkerProcess)
    control, recorder = Mock(), Mock()
    worker.channels = {'control': control, 'record': recorder}
    worker.info = {'current_task': 'old'}
    order = []
    completion = {'success_stages': []}
    control.call.side_effect = lambda *a, **kw: order.append('reset') or {'ready': True, 'task': 'new', 'completion': completion}
    recorder.call.side_effect = lambda method, **kw: order.append(method) or {'status': 'saved'}
    worker.call('reset')
    assert order == ['reset', 'stop_recording', 'stop_action_recording']
    assert worker.info['current_task'] == 'new'
    assert worker.info['completion'] == completion
    order.clear()
    control.call.side_effect = ValueError('wrong episode')
    with pytest.raises(ValueError, match='wrong episode'):
        worker.call('reset')
    assert order == []


def test_missing_final_capture_marks_trace_incomplete(ring, tmp_path):
    recorder = Recorder(ring.frames, tmp_path)
    recorder.call("start_action_recording", action_id="a", step=0)
    ring.frames.publish(ring.raw(True))
    clip = recorder.call("stop_action_recording", action_id="a", step=2)
    assert clip["status"] == "saved"
    assert clip["state_trace"]["status"] == "incomplete"
    assert clip["state_trace"]["end_step"] == 1


def test_scene_failure_keeps_rgb_and_does_not_publish_truth_via_state(ring, tmp_path):
    recorder = Recorder(ring.frames, tmp_path)
    recorder.call("start_action_recording", action_id="a")
    raw = ring.raw(True)
    raw["scene"] = {"error": "object capture unavailable"}
    ring.frames.publish(raw)
    assert "scene" not in StateReader(ring.frames).call("snapshot")
    clip = recorder.call("stop_action_recording", action_id="a")
    assert clip["status"] == "saved"
    assert clip["state_trace"]["status"] == "failed"
    assert clip["state_trace"]["error"] == "object capture unavailable"


def test_preview_reads_one_strided_plane_without_unpickling_depth(ring, monkeypatch):
    raw = ring.raw()
    rgba = np.arange(12 * 8 * 4, dtype=np.uint8).reshape(12, 8, 4)
    raw['rgb']['camera.front'] = rgba[:, :, :3]
    ring.frames.publish(raw)
    seq = ring.frames.latest()
    np.testing.assert_array_equal(ring.frames.read(seq)[1]['rgb']['camera.front'], rgba[:, :, :3])
    monkeypatch.setattr('pickle.loads', lambda *_: pytest.fail('preview decoded complete snapshot'))
    stamp, (pixels, h, w) = ring.frames.read(seq, camera='camera.front')
    assert (stamp, h, w) == (raw['timestamp_unix_ns'], 12, 8)
    assert pixels == rgba[:,:,:3].tobytes()
