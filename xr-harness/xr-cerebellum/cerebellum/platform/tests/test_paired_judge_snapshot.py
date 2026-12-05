"""Judge snapshots must retain the telemetry selected with their images."""
import base64
import io
from unittest.mock import Mock, patch

from PIL import Image
import pytest

import memory_lane
from observations.snapshot import paired_observation
from cerebellum_robot import motion_pb2, platform_observations
from cerebellum_robot.rap_protocol import rap_pb2


def selected():
    frame = rap_pb2.DataFrame()
    frame.samples.add(frame_id='epoch:state:7', clock_id='robot',
                      timestamp_unix_ns=123000000, timestamp_source='header')
    jpeg = io.BytesIO()
    Image.new('RGB', (4, 3)).save(jpeg, format='JPEG', quality=95)
    encoded = base64.b64encode(jpeg.getvalue()).decode()
    return dict(jpeg_views={f'camera_{name}': encoded for name in ('front', 'left', 'right')},
                capture_source='shared_cache',
                metadata={f'camera_{name}': dict(frame_id=f'epoch:{name}:6',
                          timestamp_unix_ms=123, timestamp_source='header')
                          for name in ('front', 'left', 'right')},
                state_frame=base64.b64encode(frame.SerializeToString()).decode(),
                timestamp_unix_ms=123, alignment_quality='receipt_only')


def test_one_selection_preserves_ids_and_has_no_independent_state_read():
    transport = Mock()
    transport._robot_state.return_value = motion_pb2.RobotState(timestamp_unix_ms=123)
    with patch.object(platform_observations, 'read_model_snapshot', return_value=selected()) as read:
        obs, state, refs = paired_observation('mock', transport, 3)
    read.assert_called_once()
    assert read.call_args.args == ('mock',)
    assert 0 <= read.call_args.kwargs['timeout'] <= 3
    assert read.call_args.kwargs['state_targets'] is transport._tx_targets.return_value
    transport.GetObs.assert_not_called()
    transport.GetState.assert_not_called()
    transport.status.assert_not_called()
    assert obs.camera_front.frame_id == 'epoch:front:6'
    assert Image.open(io.BytesIO(obs.camera_left.data)).size == (4, 3)
    assert state.timestamp_unix_ms == 123
    assert refs['state_samples'][0]['frame_id'] == 'epoch:state:7'
    assert refs['alignment_quality'] == 'receipt_only'
    assert refs['capture_source'] == 'shared_cache'


def test_memory_snapshot_carries_paired_text_even_without_monitor_state_flag():
    transport = Mock()
    transport._robot_state.return_value = motion_pb2.RobotState(timestamp_unix_ms=123)
    with patch.object(platform_observations, 'configured', return_value=True), \
         patch.object(platform_observations, 'read_model_snapshot', return_value=selected()), \
         patch.object(memory_lane.motion_client, 'stub_raw', return_value=transport), \
         patch.object(memory_lane.motion_client, 'call', side_effect=AssertionError('private read')):
        snap = memory_lane.grab_snapshot('mock')
        monitored = memory_lane.grab_snapshot('mock', with_state=True)
    assert '机器人遥测' in snap['robot_state_text']
    assert snap['state_samples'][0]['clock_id'] == 'robot'
    assert monitored['state_ts_unix_ms'] == 123
    assert monitored['front_frame_id'] == snap['front_frame_id']


def test_pairing_failure_does_not_replace_state_with_a_later_read():
    with patch.object(platform_observations, 'configured', return_value=True), \
         patch.object(platform_observations, 'read_model_snapshot', side_effect=RuntimeError('unaligned')), \
         patch.object(memory_lane.motion_client, 'stub_raw', return_value=Mock()), \
         patch.object(memory_lane.motion_client, 'call', side_effect=AssertionError('private read')):
        with pytest.raises(RuntimeError, match='unaligned'):
            memory_lane.grab_snapshot('mock', with_state=True)


def test_image_only_uses_shared_images_and_marks_state_unavailable():
    from observations.store import ObservationError
    images = selected()
    images.pop('state_frame')
    images['alignment_quality'] = 'source'
    with patch.object(platform_observations, 'configured', return_value=True), \
         patch.object(platform_observations, 'read_model_snapshot', side_effect=[
             ObservationError('alignment_unavailable'), images]) as read, \
         patch.object(memory_lane.motion_client, 'stub_raw', return_value=Mock()), \
         patch.object(memory_lane.motion_client, 'call', side_effect=AssertionError('private read')):
        snap = memory_lane.grab_snapshot('mock', with_state=True)
    assert read.call_count == 2
    assert 'state_targets' not in read.call_args.kwargs
    assert snap['observation_mode'] == 'image_only'
    assert snap['state_error'] == 'alignment_unavailable'
    assert snap['alignment_quality'] == 'unavailable'
    assert snap['image_alignment_quality'] == 'source'
    assert snap['state_samples'] == []
    assert 'state' not in snap
    assert 'unavailable' in snap['robot_state_text']
    assert snap['front_frame_id'] == 'epoch:front:6'


def test_quota_state_failure_keeps_watcher_image_and_marks_state_unavailable():
    """The real watcher capture call must keep fresh pixels on quota."""
    from observations.service import RAP_QUOTA_CODE, RAP_QUOTA_DETAIL
    from observations.store import ObservationError

    images = selected()
    images.pop('state_frame')
    images['alignment_quality'] = 'source'
    with patch.object(platform_observations, 'configured', return_value=True), \
         patch.object(platform_observations, 'read_model_snapshot', side_effect=[
             ObservationError(RAP_QUOTA_CODE, RAP_QUOTA_DETAIL), images]) as read, \
         patch.object(memory_lane.motion_client, 'stub_raw', return_value=Mock()), \
         patch.object(memory_lane.motion_client, 'call', side_effect=AssertionError('private read')):
        snap = memory_lane.grab_snapshot('mock')
    assert read.call_count == 2
    assert 'state_targets' not in read.call_args.kwargs
    assert snap['observation_mode'] == 'image_only'
    assert snap['state_error'] == RAP_QUOTA_CODE
    assert snap['state_samples'] == []
    assert 'state' not in snap
    assert 'unavailable' in snap['robot_state_text']
    assert RAP_QUOTA_CODE in snap['robot_state_text']
    assert snap['front'] and snap['front_frame_id'] == 'epoch:front:6'


def test_quota_does_not_degrade_state_required_consumers():
    from observations.service import RAP_QUOTA_CODE, RAP_QUOTA_DETAIL
    from observations.store import ObservationError

    with patch.object(platform_observations, 'read_model_snapshot',
                      side_effect=ObservationError(
                          RAP_QUOTA_CODE, RAP_QUOTA_DETAIL)) as read:
        with pytest.raises(ObservationError) as error:
            paired_observation('mock', Mock(), 3)
    assert error.value.code == RAP_QUOTA_CODE
    assert read.call_count == 1


@pytest.mark.parametrize('code', ['closed', 'unregistered_device', 'device_suspended', 'conversion_capacity'])
def test_image_degradation_does_not_mask_ownership_or_resource_failures(code):
    from observations.store import ObservationError
    with patch.object(platform_observations, 'read_model_snapshot', side_effect=ObservationError(code)) as read:
        with pytest.raises(ObservationError, match=code):
            paired_observation('mock', Mock(), 3, allow_image_only=True)
    assert read.call_count == 1


def test_image_degradation_does_not_accept_stale_images():
    from observations.store import ObservationError
    with patch.object(platform_observations, 'read_model_snapshot', side_effect=[
            ObservationError('alignment_unavailable'), ObservationError('stale_source_timestamp')]):
        with pytest.raises(ObservationError, match='stale_source_timestamp'):
            paired_observation('mock', Mock(), 3, allow_image_only=True)


def test_state_required_consumers_do_not_degrade():
    from observations.store import ObservationError
    with patch.object(platform_observations, 'read_model_snapshot', side_effect=ObservationError('missing_source')) as read:
        with pytest.raises(ObservationError, match='missing_source'):
            paired_observation('mock', Mock(), 3)
    assert read.call_count == 1


def test_state_deadline_reserves_time_for_a_fresh_image_read(monkeypatch):
    from observations import snapshot

    images = selected()
    images.pop('state_frame')
    clock = [10.]
    calls = []

    def read(address, *, timeout, state_targets=(), quality):
        assert quality == 95
        calls.append((timeout, bool(state_targets)))
        if state_targets:
            clock[0] += timeout
            raise platform_observations.ObservationClientError(
                'deadline_exceeded', 'Stream removed (Deadline Exceeded)')
        return images

    monkeypatch.setattr(snapshot.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(platform_observations, 'read_model_snapshot', read)
    obs, state, refs = paired_observation('mock', Mock(), 5, allow_image_only=True)
    assert calls == [(1., True), (4., False)]
    assert state is None and refs['observation_mode'] == 'image_only'
    assert refs['state_error'] == 'deadline_exceeded'
    assert obs.camera_front.frame_id == 'epoch:front:6'
    with pytest.raises(platform_observations.ObservationClientError):
        paired_observation('mock', Mock(), 5)
    assert calls[-1] == (5., True)
