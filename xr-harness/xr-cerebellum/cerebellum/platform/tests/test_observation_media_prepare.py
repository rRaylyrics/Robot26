"""Render changes reuse the resident owner and wait for actual source frames."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.service import Service
from observations.store import ObservationError, SourceKey


class Media:
    def __init__(self, urls, frame_observer):
        self.camera = next(iter(urls))
        self.observe = frame_observer
        self.ready = set()
        self.nudges = 0
        self.release = threading.Event()
        self.thread = None

    def publish(self, width, stream):
        # Each fake capture has a distinct source time, even when two publishes
        # happen within one wall-clock millisecond. Store rejects duplicates.
        self.timestamp_ms = max(int(time.time()*1000), getattr(self, 'timestamp_ms', 0)+1)
        self.observe(self.camera, {'width': width, 'height': 48, 'stream_epoch': stream,
            'timestamp_unix_ms': self.timestamp_ms, 'clock_id': 'platform.receipt',
            'timestamp_source': 'receive_wallclock',
            'frame': SimpleNamespace(planes=[SimpleNamespace(buffer_size=3)])})
        self.ready.add(self.camera)

    def start(self): self.publish(64, 'old')
    def wait_some(self, timeout): return 0
    def stop(self):
        self.release.set()
        if self.thread: self.thread.join(1)
        return True
    def request_reconnect(self, camera):
        assert camera == self.camera
        self.nudges += 1
        def publish():
            if self.release.wait(.06): self.publish(128, 'new')
        self.thread = threading.Thread(target=publish, daemon=True)
        self.thread.start()


@pytest.fixture
def source(monkeypatch):
    from cerebellum_robot import platform_observations as client
    # IPC installs a process-global resident service. Restore it after each
    # test, including when a nested monkeypatch temporarily selects IPC.
    monkeypatch.setattr(client, '_LOCAL', None)
    media = []
    description = pb.Description(protocol_version='2', capabilities=[pb.CapabilityInstance(
        instance_id=instance, capability='rgb', definition=pb.CapabilityDefinition(kind='observation'))
        for instance in ('front', 'right')])
    device = SimpleNamespace(describe=lambda timeout: description, channel=SimpleNamespace(close=lambda: None))
    def factory(*args, **kwargs):
        value = Media(*args, **kwargs);media.append(value);return value
    service = Service(allowed=lambda: ['sim'], device_factory=lambda _: device, media_factory=factory)
    service._media_url = lambda *args: 'http://sim/whep'
    for instance in ('front', 'right'):
        key = service.ensure('sim', pb.TargetRef(instance_id=instance, capability='rgb'))
        service.store.snapshot([key], max_age_s=.5, timeout_s=1)
    yield service, media
    service.close()


def test_only_changed_camera_is_nudged_and_old_frames_do_not_release_startup(source):
    service, media = source
    front = next(m for m in media if m.camera == 'front')
    right = SourceKey('sim', 'right', 'rgb')
    right_epoch = service.store.sources[right].epoch
    front_epoch = service.store.sources[SourceKey('sim', 'front', 'rgb')].epoch
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor() as executor:
        pending = executor.submit(service.prepare_media, 'sim', {'front': {'width': 128, 'height': 48}}, timeout=1)
        time.sleep(.04)
        assert not pending.done()
        front.release.set()
        assert pending.result()['ready']
    assert front.nudges == 1
    assert next(m for m in media if m.camera == 'right').nudges == 0
    assert service.store.sources[right].epoch == right_epoch
    assert len(media) == 2 and service.stats['upstream_reads'] == 0
    assert service.store.sources[SourceKey('sim', 'front', 'rgb')].epoch != front_epoch


def test_unchanged_dimensions_never_reconnect(source):
    service, media = source
    assert service.prepare_media('sim', {'front': {'width': 64, 'height': 48}}, timeout=.2)['ready']
    assert all(m.nudges == 0 for m in media)


def test_transport_recovery_preserves_camera_epoch_and_new_sample_identity(source):
    service, media = source
    front = next(m for m in media if m.camera == 'front')
    key = SourceKey('sim', 'front', 'rgb')
    before = service.store.snapshot([key], max_age_s=.5, timeout_s=0)[0]
    front.publish(64, 'reconnected-peer')
    after = service.store.snapshot([key], max_age_s=.5, timeout_s=0)[0]
    assert after.epoch == before.epoch
    assert after.identity != before.identity
    assert after.payload['stream_epoch'] == 'reconnected-peer'


def test_format_change_without_transport_reconnect_still_replaces_epoch(source):
    service, media = source
    front = next(m for m in media if m.camera == 'front')
    key = SourceKey('sim', 'front', 'rgb')
    before = service.store.sources[key].epoch
    front.publish(128, 'old')
    assert service.store.sources[key].epoch != before


def test_missing_new_format_fails_with_bounded_wait(source):
    service, media = source
    with pytest.raises(ObservationError, match='media_configuration_not_ready'):
        service.prepare_media('sim', {'front': {'width': 128, 'height': 48}}, timeout=.1)
    assert sum(m.nudges for m in media) == 1


def test_readiness_is_not_authority_to_open_an_unregistered_source(source):
    service, _ = source
    with pytest.raises(ObservationError, match='unregistered_device'):
        service.prepare_media('other', {'front': {'width': 64, 'height': 48}})
    with pytest.raises(ValueError):
        service.prepare_media('sim', {'front': {'width': True, 'height': 48}})


def test_internal_client_preserves_media_readiness_operation(source, monkeypatch):
    from cerebellum_robot import platform_observations as client
    service, _ = source
    monkeypatch.setattr(client, '_LOCAL', service)
    assert client.prepare_media('sim', {'front': {'width': 64, 'height': 48}})['ready']


def test_worker_media_readiness_uses_authenticated_resident_ipc(source, monkeypatch):
    from cerebellum_robot import platform_observations as client
    from observations.ipc import Server
    service, _ = source
    server = Server(service).start()
    try:
        monkeypatch.setattr(client, '_LOCAL', None)
        assert client.prepare_media('sim', {'front': {'width': 64, 'height': 48}})['ready']
    finally:
        server.close()
