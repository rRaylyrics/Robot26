import time
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import av
import numpy as np
import pytest
from cerebellum_robot import platform_observations as client
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.service import Service
from observations.consumer import Frames
from observations.ipc import Server


def test_ipc_reuses_thread_handlers_but_refreshes_endpoint_credentials_and_timeout(monkeypatch):
    import io
    import threading
    requests=[];factories=[]
    class Opener:
        def open(self, request, timeout):
            requests.append((request.full_url, request.get_header('Authorization'), timeout))
            return io.BytesIO(b'ok')
    def build(*handlers):
        assert handlers[0].proxies == {}
        factories.append(1)
        return Opener()
    monkeypatch.setattr(client, '_LOCAL', None)
    monkeypatch.setattr(client, '_HTTP', threading.local())
    monkeypatch.setattr(client, 'build_opener', build)
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_URL', 'http://127.0.0.1:1111/observations')
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_TOKEN', 'first')
    assert client._invoke('generations', 'robot', timeout=1) == b'ok'
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_URL', 'http://127.0.0.1:2222/observations')
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_TOKEN', 'second')
    assert client._invoke('generations', 'robot', timeout=2) == b'ok'
    assert len(factories) == 1
    assert requests == [('http://127.0.0.1:1111/observations', 'Bearer first', 2),
                        ('http://127.0.0.1:2222/observations', 'Bearer second', 3)]


@pytest.fixture
def camera():
    image=np.arange(18*24*3,dtype=np.uint8).reshape(18,24,3)
    frame=av.VideoFrame.from_ndarray(image,format='rgb24')
    receivers=[]
    class Media:
        def __init__(self,urls,frame_observer):
            self.observer=frame_observer;self.ready=set();self.stopped=False
            receivers.append(self)
        def start(self):
            self.observer('camera.front',{'frame':frame,'timestamp_unix_ms':int(time.time()*1000),
                'clock_id':'platform.receipt','timestamp_source':'receive_wallclock'})
            self.ready.add('camera.front')
        def wait_some(self,timeout): pass
        def stop(self): self.stopped=True
    description=pb.Description(protocol_version='2',capabilities=[pb.CapabilityInstance(
        instance_id='camera.front',capability='rgb',definition=pb.CapabilityDefinition(kind='observation'))])
    device=SimpleNamespace(describe=lambda timeout:description,channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['test'],device_factory=lambda _:device,media_factory=Media)
    service._media_url=lambda *args:'http://camera/whep'
    yield service,image,receivers
    service.close()


def test_model_and_recording_share_decoded_source_and_identity(camera):
    service,image,receivers=camera
    with ThreadPoolExecutor(8) as pool:
        results=list(pool.map(lambda _:service.rgb('test'),range(8)))
    arrays=[r['rgb_arrays']['camera_front'] for r in results]
    assert all(array is arrays[0] for array in arrays)
    assert not arrays[0].flags.writeable
    np.testing.assert_array_equal(arrays[0],image)
    assert len(receivers)==1
    recorder=Frames(service,'test','recording')
    try:
        recorder.wait_some(1)
        batch=recorder.take(0)
        assert batch is not None
        assert batch['frame_id']==results[0]['metadata']['camera_front']['frame_id']
        np.testing.assert_array_equal(batch['frame'].to_ndarray(format='rgb24'),image)
    finally: recorder.stop()
    assert not receivers[0].stopped
    assert service.stats['upstream_reads']==0


def test_task_recorder_starts_after_lease_without_draining_shared_history(camera, tmp_path, monkeypatch):
    from platform_recording import PlatformRecorder

    service, image, receivers = camera
    prior = service.rgb('test')['metadata']['camera_front']['frame_id']
    history = Frames(service, 'test', 'history')
    monkeypatch.setattr(client, 'configured', lambda: True)
    monkeypatch.setattr(client, 'local_service', lambda: service)
    monkeypatch.setattr(PlatformRecorder, '_run', lambda self: self.stop_event.wait(2))
    recorder = PlatformRecorder('start-boundary', 'test', str(tmp_path)).start()
    try:
        history.wait_some(1)
        assert history.take(0)['frame_id'] == prior
        # The pre-existing source is healthy, but its pre-task history is not
        # input to this recording. Do not clear it for another consumer.
        assert recorder.whep.take(.05) is None
        receiver = receivers[0]
        receiver.start()
        fresh = recorder.whep.take(1)
        assert fresh is not None and fresh['frame_id'] != prior
        np.testing.assert_array_equal(fresh['frame'].to_ndarray(format='rgb24'), image)
        assert service.store.sample_by_identity(prior) is not None
        assert recorder.whep.stats()['skipped_before_start'] == 1
        assert recorder.whep.stats()['dropped'] == 0
        assert len(receivers) == 1 and not receiver.stopped
    finally:
        recorder.stop()
        history.stop()


def test_frame_start_boundary_survives_epoch_change_and_preserves_source_clock(camera):
    service, _, _ = camera
    service.rgb('test')
    key, source = next(iter(service.store.sources.items()))
    old = source.samples[-1]
    cutoff = old.received_mono + 1
    recorder = Frames(service, 'test', 'recording', min_received_mono=cutoff)
    try:
        assert recorder.take(.05) is None
        # A reconnect must not reset the task boundary. The first replacement
        # sample arrived before it; the next arrived exactly at admission.
        epoch = service.store.begin(key)
        service.store.clock = lambda: cutoff - .5
        service.store.publish(key, epoch, old.payload, timestamp_ns=1_234_000_000,
                              clock_id='original-source', timestamp_source='sensor')
        assert recorder.take(.05) is None
        service.store.clock = lambda: cutoff
        fresh = service.store.publish(key, epoch, old.payload, timestamp_ns=1_235_000_000,
                                      clock_id='original-source', timestamp_source='sensor')
        item = recorder.take(1)
        assert item['frame_id'] == fresh.identity
        assert item['timestamp_unix_ms'] == 1235
        assert item['clock_id'] == 'original-source'
        assert item['timestamp_source'] == 'sensor'
        assert recorder.stats()['skipped_before_start'] == 2
    finally:
        recorder.stop()


def test_rgb_ipc_preserves_pixels_metadata_and_read_only(camera):
    service,image,_=camera
    server=Server(service).start()
    try:
        client.install_local(None)  # exercise HTTP, not the in-process fast path
        result=client.read_rgb('test')
        np.testing.assert_array_equal(result['rgb_arrays']['camera_front'],image)
        assert result['metadata']['camera_front']['timestamp_source']=='receive_wallclock'
        assert not result['rgb_arrays']['camera_front'].flags.writeable
    finally: server.close()


def test_rgb_wire_rejects_truncation():
    encoded=client.pack_rgb({'rgb_arrays':{'front':np.zeros((2,2,3),dtype=np.uint8)}})
    with pytest.raises(ValueError): client.unpack_rgb(encoded[:-1])
    with pytest.raises(ValueError): client.unpack_rgb(encoded+b'x')


def test_model_pairing_declares_receipt_alignment_for_different_clocks(camera):
    import base64
    from observations.store import SourceKey
    service,_,_=camera
    target=pb.TargetRef(instance_id='arm.left',capability='state')
    service.describe('test').capabilities.append(pb.CapabilityInstance(instance_id=target.instance_id,
        capability='state',definition=pb.CapabilityDefinition(kind='state')))
    key=SourceKey('test','arm.left','state');epoch=service.store.begin(key)
    sample=pb.Sample(target=target,timestamp_unix_ns=time.time_ns(),clock_id='device.clock',timestamp_source='header')
    sample.values.update({'gripper':0.2})
    service.store.publish(key,epoch,sample.SerializeToString(),timestamp_ns=sample.timestamp_unix_ns,
                          clock_id=sample.clock_id,timestamp_source=sample.timestamp_source)
    # A source already owned by the fixture; ensure must not create a second one.
    service.workers[key]=SimpleNamespace(join=lambda timeout:None)
    result=service.rgb('test',state_targets=[target])
    state=pb.DataFrame.FromString(base64.b64decode(result['state_frame'])).samples[0]
    assert state.clock_id=='device.clock'
    assert result['metadata']['camera_front']['clock_id']=='platform.receipt'
    assert result['alignment_quality']=='receipt_only'
    assert state.values['gripper']==0.2


def test_retirement_rejects_late_media_and_queued_old_frames(camera):
    service,_,receivers=camera
    recorder=Frames(service,'test','recording')
    try:
        recorder.wait_some(1)
        receiver=receivers[0]
        service.retire('test')
        assert receiver.stopped
        receiver.start()  # simulate a callback already queued by a retired peer
        assert service.store.status()==[]
        assert recorder.take(0) is None
    finally: recorder.stop()


def test_recording_keeps_camera_alive_then_idle_cleanup_releases_it(camera,monkeypatch):
    import threading
    service,_,receivers=camera
    touched=threading.Event()
    original=service.touch
    def touch(address,keys=()):
        keys=tuple(keys)
        original(address,keys)
        if keys: touched.set()
    monkeypatch.setattr(service,'touch',touch)
    recorder=Frames(service,'test','recording')
    try:
        recorder.wait_some(1)
        key=next(iter(service.workers))
        with service.lock:
            service.source_requested[key]=time.monotonic()-60
            touched.clear()
        assert touched.wait(1)
        service.reconcile()
        assert not receivers[0].stopped
        assert key in service.workers
    finally: recorder.stop()
    with service.lock: service.source_requested[key]=time.monotonic()-60
    service.touch('test')  # other activity on the device is not camera demand
    service.reconcile()
    assert receivers[0].stopped
    assert key not in service.store.sources
    receivers[0].start()  # a late callback cannot recreate the retired source
    assert key not in service.store.sources
    service.rgb('test')
    assert len(receivers)==2


def test_rgb_and_jpeg_share_conversion_and_consumers_own_frame_wrappers(camera,monkeypatch):
    service,_,_=camera
    service.rgb('test')
    sample=next(iter(service.store.sources.values())).samples[-1]
    def unexpected(*args):
        raise AssertionError('consumer converted raw source frame again')
    monkeypatch.setattr(service,'decoded_frame',unexpected)
    with ThreadPoolExecutor(8) as pool:
        images=list(pool.map(lambda _:service.sample_jpeg(sample),range(8)))
    assert all(image is images[0] for image in images)
    first=Frames(service,'test','one');second=Frames(service,'test','two')
    try:
        first.wait_some(1);second.wait_some(1)
        a=first.take(0);b=second.take(0)
        assert a['frame_id']==b['frame_id']==sample.identity
        assert a['frame'] is not b['frame']
        a['frame'].pts=999
        assert b['frame'].pts!=999
    finally:
        first.stop();second.stop()


def test_slow_consumer_bounds_source_bytes_without_decoding_backlog(camera,monkeypatch):
    service,_,receivers=camera
    # Start one source and measure its actual raw allocation including stride.
    service.rgb('test')
    sample=next(iter(service.store.sources.values())).samples[-1]
    calls=[]
    original=service.sample_rgb
    def rgb(value):
        calls.append(value.identity)
        return original(value)
    monkeypatch.setattr(service,'sample_rgb',rgb)
    slow=Frames(service,'test','slow',max_bytes=sample.size*2)
    fast=Frames(service,'test','fast',max_bytes=sample.size*10)
    try:
        for i in range(1,6):
            receivers[0].observer('camera.front',{**sample.payload,
                'timestamp_unix_ms':sample.timestamp_ns//1_000_000+i})
        for consumer in (slow,fast):
            with consumer.condition:
                assert consumer.condition.wait_for(lambda:consumer.received>=6,timeout=2)
        assert calls==[], 'queued frames must not allocate private decoded copies'
        assert slow.stats()['pending']==2
        assert slow.stats()['pending_bytes']==sample.size*2
        assert slow.stats()['dropped']==4
        assert fast.stats()['pending']==6
        assert fast.stats()['dropped']==0
        item=slow.take(0)
        assert item['frame'] is not None
        assert calls==[item['frame_id']]
        assert slow.stats()['pending_bytes']==sample.size
        assert fast.stats()['pending']==6
        slow.discard_pending()
        assert slow.stats()['pending_bytes']==0
        assert len(receivers)==1
    finally:
        slow.stop();fast.stop()
    assert slow.stats()['pending']==fast.stats()['pending_bytes']==0


def test_oversize_consumer_frame_does_not_stop_shared_source(camera):
    service,_,receivers=camera
    consumer=Frames(service,'test','tiny',max_bytes=1)
    try:
        # An oversize drop has no readiness notification, so observe its thread
        # through the condition with a bounded timeout.
        deadline=time.monotonic()+2
        while consumer.stats()['dropped']==0 and time.monotonic()<deadline:
            time.sleep(.01)
        assert consumer.stats()['pending_bytes']==0
        assert consumer.stats()['error']=='consumer_frame_exceeds_capacity'
        assert service.rgb('test')['rgb_arrays']['camera_front'].size>0
        assert len(receivers)==1
    finally:consumer.stop()


def test_queue_budget_released_by_stop_take_and_source_retirement(camera):
    from observations.budget import QueueBudget
    service,_,receivers=camera
    service.rgb('test')
    sample=next(iter(service.store.sources.values())).samples[-1]
    service.consumer_budget=QueueBudget(total_bytes=sample.size,device_bytes=sample.size)
    first=Frames(service,'test','first')
    second=None
    try:
        first.wait_some(1)
        assert service.consumer_budget.status()['used_bytes']==sample.size
        second=Frames(service,'test','second')
        with second.condition:
            assert second.condition.wait_for(lambda:bool(second.error),timeout=2)
        assert second.error=='consumer_queue_budget_exhausted'
        assert len(receivers)==1
        first.stop()
        assert service.consumer_budget.status()['used_bytes']==0
        receivers[0].observer('camera.front',{**sample.payload,
            'timestamp_unix_ms':sample.timestamp_ns//1_000_000+1})
        second.wait_some(1)
        assert second.take(0) is not None
        assert service.consumer_budget.status()['used_bytes']==0
        receivers[0].observer('camera.front',{**sample.payload,
            'timestamp_unix_ms':sample.timestamp_ns//1_000_000+2})
        with second.condition:
            assert second.condition.wait_for(lambda:second.pending_bytes>0,timeout=2)
        service.retire('test')
        with second.condition:
            assert second.condition.wait_for(lambda:second.pending_bytes==0,timeout=2)
        assert service.consumer_budget.status()['used_bytes']==0
    finally:
        first.stop()
        if second:second.stop()


def test_consumer_failure_releases_queued_budget(camera,monkeypatch):
    service,_,_=camera
    consumer=Frames(service,'test','failed-consumer')
    try:
        consumer.wait_some(1)
        assert service.consumer_budget.status()['used_bytes']>0
        def failed_touch(*args):raise RuntimeError('consumer lifecycle failed')
        monkeypatch.setattr(service,'touch',failed_touch)
        with consumer.condition:
            assert consumer.condition.wait_for(lambda:consumer.closed,timeout=2)
        assert consumer.error=='consumer lifecycle failed'
        assert service.consumer_budget.status()['used_bytes']==0
    finally:consumer.stop()


def test_model_judge_and_recorder_share_three_sources_and_state_over_ipc(camera, monkeypatch):
    import base64
    from cerebellum_robot.rap_transport import RapTransport
    from observations.snapshot import paired_observation
    from observations.store import SourceKey

    service, image, receivers = camera
    description = service.describe('test')
    for name in ('left', 'right'):
        description.capabilities.append(pb.CapabilityInstance(instance_id='camera.' + name,
            capability='rgb', definition=pb.CapabilityDefinition(kind='observation')))
    targets = [pb.TargetRef(instance_id='arm.' + side, capability='state') for side in ('left', 'right')]
    for target in targets:
        description.capabilities.append(pb.CapabilityInstance(instance_id=target.instance_id,
            capability='state', definition=pb.CapabilityDefinition(kind='state')))
        key = SourceKey('test', target.instance_id, 'state')
        epoch = service.store.begin(key)
        sample = pb.Sample(target=target, timestamp_unix_ns=time.time_ns(),
                           clock_id='robot.clock', timestamp_source='header')
        sample.values.update({'gripper': .25})
        service.store.publish(key, epoch, sample.SerializeToString(), timestamp_ns=sample.timestamp_unix_ns,
                              clock_id=sample.clock_id, timestamp_source=sample.timestamp_source)
        service.workers[key] = SimpleNamespace(join=lambda timeout: None)
    # Use the actual legacy state conversion, without constructing another device client.
    transport = RapTransport.__new__(RapTransport)
    transport._projected = None
    transport.arm_targets = lambda timeout: targets
    transport._tx_targets = lambda value: value
    monkeypatch.setattr(client, '_LOCAL', None)
    server = Server(service).start()
    recorder = Frames(service, 'test', 'recording')
    try:
        with ThreadPoolExecutor(2) as pool:
            model_job = pool.submit(client.read_rgb, 'test', state_targets=targets)
            judge_job = pool.submit(paired_observation, 'test', transport, 3)
            model = model_job.result(timeout=4)
            obs, state, refs = judge_job.result(timeout=4)
        assert len(receivers) == 3  # one upstream per atomic camera, not per consumer
        assert service.stats['upstream_reads'] == 0  # no image RPC fallback
        recorded = {}
        deadline = time.monotonic() + 1
        while len(recorded) < 3 and time.monotonic() < deadline:
            item = recorder.take(.05)
            if item is not None:
                recorded[item['frame_id']] = item
        assert len(recorded) == 3
        for name, meta in model['metadata'].items():
            assert getattr(obs, name).frame_id == meta['frame_id']
            assert refs['camera_samples'][name]['frame_id'] == meta['frame_id']
            assert meta['frame_id'] in recorded
            np.testing.assert_array_equal(model['rgb_arrays'][name], image)
        model_states = pb.DataFrame.FromString(base64.b64decode(model['state_frame'])).samples
        assert [s.frame_id for s in model_states] == [s['frame_id'] for s in refs['state_samples']]
        assert state.left.gripper == state.right.gripper == .25
        assert refs['alignment_quality'] == 'receipt_only'
        recorder.stop()
        assert not any(receiver.stopped for receiver in receivers)
        assert client.read_rgb('test')['metadata']['camera_front']['frame_id'] == obs.camera_front.frame_id
    finally:
        recorder.stop()
        server.close()


@pytest.mark.parametrize('source_clock', ['platform.receipt', 'desktop:unix'])
def test_preview_pairs_mixed_camera_transports_without_relabeling(camera, source_clock):
    from observations.store import SourceKey
    service, image, receivers = camera
    first = service.rgb('test')
    service.describe('test').capabilities.append(pb.CapabilityInstance(
        instance_id='camera.right', capability='rgb',
        definition=pb.CapabilityDefinition(kind='observation')))
    key = SourceKey('test', 'camera.right', 'rgb')
    epoch = service.store.begin(key)
    stamp = time.time_ns()
    payload = {'frame': av.VideoFrame.from_ndarray(image, format='rgb24')}
    service.store.publish(key, epoch, payload, timestamp_ns=stamp,
                          clock_id=source_clock, timestamp_source='header')
    service.workers[key] = SimpleNamespace(join=lambda timeout: None)
    result = service.rgb('test', timeout=.1)
    assert result['alignment_quality'] == 'receipt_only'
    assert result['metadata']['camera_right']['clock_id'] == source_clock
    assert result['metadata']['camera_right']['timestamp_unix_ms'] == stamp // 1_000_000
    assert result['metadata']['camera_front']['frame_id'] == first['metadata']['camera_front']['frame_id']
    assert len(receivers) == 1  # no new per-consumer capture chain
    np.testing.assert_array_equal(result['rgb_arrays']['camera_right'], image)


def test_model_snapshot_uses_latest_shared_frames_even_when_native_group_exists(camera,monkeypatch):
    import base64,io
    from PIL import Image
    from observations import quality_capture
    service,_,receivers=camera
    description=service.describe('test')
    description.devices.add(instance_id='cameras',type='camera_group')
    cap=description.capabilities.add(instance_id='cameras',capability='capture')
    cap.definition.kind='observation';cap.definition.semantics.update({'payload':'image_collection'})
    monkeypatch.setattr(quality_capture,'acquire',lambda *a,**kw:pytest.fail('model consumer must not recapture through RAP'))
    saved=[];original=Image.Image.save
    def save(image,*args,**kwargs):saved.append(image.size);return original(image,*args,**kwargs)
    monkeypatch.setattr(Image.Image,'save',save)
    first=service.model_snapshot('test',view_sizes={'camera_front':[16,12]},quality=75)
    second=service.model_snapshot('test',view_sizes={'camera_front':[16,12]},quality=75)
    assert first['capture_source']=='shared_cache'
    assert first['metadata']==second['metadata'] and first['timestamp_unix_ms']==second['timestamp_unix_ms']
    assert len(saved)==1 and len(receivers)==1 and service.stats['upstream_reads']==0
    with Image.open(io.BytesIO(base64.b64decode(first['jpeg_views']['camera_front']))) as image:assert image.size==(16,12)


def test_watcher_falls_back_to_existing_camera_stream_when_rap_state_times_out(camera, monkeypatch):
    from observations import quality_capture
    from observations.snapshot import paired_observation
    from observations.store import ObservationError

    service, _, receivers = camera
    description = service.describe('test')
    description.devices.add(instance_id='cameras', type='camera_group')
    cap = description.capabilities.add(instance_id='cameras', capability='capture')
    cap.definition.kind = 'observation'
    cap.definition.semantics.update({'payload': 'image_collection'})
    monkeypatch.setattr(quality_capture, 'acquire',
                        lambda *a, **kw: pytest.fail('Watcher must reuse the camera stream'))

    existing = service.model_snapshot('test', quality=95)
    ensure = service.ensure

    def ensure_source(address, target, timeout):
        if target.capability == 'state':
            raise ObservationError('deadline_exceeded')
        return ensure(address, target, timeout)

    monkeypatch.setattr(service, 'ensure', ensure_source)
    transport = SimpleNamespace(
        arm_targets=lambda _: [pb.TargetRef(instance_id='arm', capability='state')],
        _tx_targets=lambda targets: targets,
    )
    server = Server(service).start()
    monkeypatch.setattr(client, '_LOCAL', None)
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_URL', server.url)
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_TOKEN', server.token)
    try:
        obs, state, refs = paired_observation('test', transport, 3, allow_image_only=True)
        assert obs.camera_front.frame_id == existing['metadata']['camera_front']['frame_id']
        assert state is None and refs['observation_mode'] == 'image_only'
        assert refs['state_error'] == 'deadline_exceeded'
        assert refs['capture_source'] == 'shared_cache'
        assert len(receivers) == 1 and service.stats['upstream_reads'] == 0
    finally:
        server.close()


def test_model_snapshot_ipc_does_not_transfer_raw_rgb_arrays(camera,monkeypatch):
    service,_,_=camera;server=Server(service).start()
    monkeypatch.setattr(client,'_LOCAL',None)
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_URL',server.url)
    monkeypatch.setenv('CEREBELLUM_OBSERVATION_TOKEN',server.token)
    try:
        snapshot=client.read_model_snapshot('test')
        assert snapshot['jpeg_views']['camera_front'] and 'rgb_arrays' not in snapshot
        assert snapshot['capture_timing']['consumer_total_ms']>=0
        assert snapshot['capture_source']=='shared_cache'
    finally:server.close()
