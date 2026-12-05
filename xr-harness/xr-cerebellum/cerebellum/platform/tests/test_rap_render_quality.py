from types import SimpleNamespace
import pytest
from rap_render_quality import RecordingQuality
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from google.protobuf.struct_pb2 import Struct


def description():
    return pb.Description(capabilities=[pb.CapabilityInstance(instance_id='simulation', capability=name)
        for name in ('acquire_recording_quality', 'release_recording_quality')])


class Transport:
    def __init__(self):
        self.calls = []
    def describe(self): return description()
    def _tx_target(self, target): return target
    def execute(self, targets, **kw):
        self.calls.append(targets[0])
        return SimpleNamespace(status='succeeded', result=Struct(), error=''), 0, None


def test_only_declared_recording_owner_is_used_with_stable_token():
    transport = Transport()
    lease = RecordingQuality.discover(transport, {'quality': 'balanced'})
    lease.acquire(); lease.release(); lease.release()
    assert len(transport.calls) == 2
    assert transport.calls[0]['action'] == {'minimum': 'standard', 'token': lease.token}
    assert transport.calls[1]['action'] == {'token': lease.token}


def test_transition_frames_below_floor_cannot_be_archived():
    lease = RecordingQuality(Transport(), 'simulation', 'standard', description())
    lease.dimensions = {'front': {'width': 640, 'height': 360}}
    assert not lease.accepts('front', {'width': 480, 'height': 270})
    assert not lease.accepts('left', {'width': 640, 'height': 480})
    assert lease.accepts('front', {'width': 640, 'height': 360})


def test_unavailable_previously_declared_quality_owner_fails_closed():
    transport = Transport(); transport._native_description = description()
    transport.describe = lambda: (_ for _ in ()).throw(RuntimeError('disconnected'))
    with pytest.raises(RuntimeError, match='disconnected'):
        RecordingQuality.discover(transport, {'quality': 'balanced'})


def test_quality_ack_waits_for_platform_media_and_failed_start_can_release_lease(monkeypatch):
    from cerebellum_robot import platform_observations as pool
    from unittest.mock import Mock
    monkeypatch.setattr(pool, 'configured', lambda: True)
    ready = Mock(side_effect=[RuntimeError('media not ready'), {'ready': True}])
    monkeypatch.setattr(pool, 'prepare_media', ready)
    lease = RecordingQuality(Transport(), 'simulation', 'standard', description(), 'sim:123')
    lease._execute = Mock(return_value={'minimum_dimensions': {'front': {'width': 640, 'height': 360}}})
    with pytest.raises(RuntimeError, match='media not ready'):
        lease.acquire()
    assert lease.acquired
    lease.release()
    assert not lease.acquired
    assert ready.call_count == 2
    ready.assert_called_with('sim:123', {'front': {'width': 640, 'height': 360}}, timeout=10)


@pytest.mark.parametrize(('maximum', 'quality', 'expected'), [
    ('standard', 'high', 'standard'),
    ('preview', 'high', 'preview'),
    ('high', 'high', 'high'),
    ('high', 'low', 'preview'),
])
def test_recording_uses_best_requested_quality_within_declared_ceiling(maximum, quality, expected):
    transport = Transport()
    device = description()
    device.capabilities.add(instance_id='simulation', capability='render_quality',
                            definition=pb.CapabilityDefinition(kind='state'))
    transport.describe = lambda: device
    transport.state = SimpleNamespace(Read=object())

    def read(method, targets, timeout):
        assert method is transport.state.Read
        assert targets == [pb.TargetRef(instance_id='simulation', capability='render_quality')]
        settings = Struct()
        settings.update({'settings': {'maximum': maximum}})
        return SimpleNamespace(samples=[SimpleNamespace(target=targets[0], values=settings)])

    transport._once = read
    lease = RecordingQuality.discover(transport, {'quality': quality})
    lease.acquire()
    assert transport.calls == [{
        'instance_id': 'simulation', 'capability': 'acquire_recording_quality',
        'action': {'minimum': expected, 'token': lease.token},
    }]
