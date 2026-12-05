import base64
import io
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import av
import numpy as np
import pytest
from PIL import Image
from google.protobuf.struct_pb2 import Struct
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.service import Service
from observations.consumer import Frames


@pytest.mark.parametrize('quality_control', [True, False])
def test_model_uses_one_high_quality_collection_while_preview_stays_low(quality_control):
    description = pb.Description(protocol_version='2', devices=[
        pb.Device(instance_id='camera.front', type='camera'), pb.Device(instance_id='cam', type='camera_group')],
        capabilities=[pb.CapabilityInstance(instance_id='camera.front', capability='rgb',
            definition=pb.CapabilityDefinition(kind='observation')),
            pb.CapabilityInstance(instance_id='cam', capability='rgb', definition=pb.CapabilityDefinition(
                kind='observation', semantics=Struct(fields={}))),
            pb.CapabilityInstance(instance_id='simulation', capability='set_render_quality',
                definition=pb.CapabilityDefinition(kind='action'))])
    description.capabilities[1].definition.semantics.update({'payload': 'image_collection'})
    if not quality_control:
        # Physical Desktop offers grouped images without simulation controls.
        del description.capabilities[2:]
    output = io.BytesIO(); Image.new('RGB', (64, 36), 'red').save(output, 'JPEG')
    calls = []
    class Call:
        def __next__(self):
            time.sleep(.05)
            stamp = time.time_ns()
            values = Struct();values.update({'images': [dict(target=dict(instance_id='camera.front', capability='rgb'),
                data=base64.b64encode(output.getvalue()).decode(), encoding='jpeg', frame_id='optical',
                timestamp_unix_ns=str(stamp), clock_id='host:simulation:unix', timestamp_source='native_render_sensor_read_completed')]})
            return pb.DataFrame(samples=[pb.Sample(target=pb.TargetRef(instance_id='cam', capability='rgb'),
                values=values, timestamp_unix_ns=stamp, clock_id='host:simulation:unix', timestamp_source='computed')])
        def cancel(self): pass
    def read(request, **kwargs):
        calls.append(request)
        assert [(t.instance_id, t.capability) for t in request.targets] == [('cam', 'rgb')]
        return Call()
    device = SimpleNamespace(describe=lambda timeout: description, state=SimpleNamespace(Read=read),
        channel=SimpleNamespace(close=lambda: None))
    class Media:
        def __init__(self, urls, frame_observer): self.observer=frame_observer;self.ready=set(urls)
        def start(self):
            self.observer('camera.front', dict(frame=av.VideoFrame.from_ndarray(np.zeros((18, 24, 3), dtype=np.uint8), format='rgb24'),
                timestamp_unix_ms=int(time.time()*1000), clock_id='platform.receipt', timestamp_source='receive_wallclock'))
        def wait_some(self, timeout): pass
        def stop(self): pass
    service = Service(allowed=lambda:['test'], device_factory=lambda _:device, media_factory=Media)
    service._media_url = lambda key, cap: 'http://preview/whep'
    preview = Frames(service, 'test', 'preview')
    try:
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: service.rgb('test'), range(8)))
        assert len(calls) == 1
        arrays = [r['rgb_arrays']['camera_front'] for r in results]
        assert all(a is arrays[0] for a in arrays)
        assert arrays[0].shape == (36, 64, 3) and not arrays[0].flags.writeable
        assert results[0]['metadata']['camera_front']['capture_consumer'] == 'observation'
        preview.wait_some(1)
        assert preview.take(1)['frame'].width == 24
        assert service.stats['media_sources'] == 1
        assert service.stats['upstream_reads'] == 1
    finally:
        preview.stop();service.close()


def test_collection_and_state_are_read_atomically_without_waiting_for_independent_polling():
    import pytest
    from observations import quality_capture
    from observations.store import SourceKey
    description=pb.Description(protocol_version='2',devices=[pb.Device(instance_id='cam',type='camera_group'),pb.Device(instance_id='camera1',type='camera')],capabilities=[
        pb.CapabilityInstance(instance_id='cam',capability='rgb',definition=pb.CapabilityDefinition(kind='observation')),
        pb.CapabilityInstance(instance_id='camera1',capability='rgb',definition=pb.CapabilityDefinition(kind='observation')),
        pb.CapabilityInstance(instance_id='arm1',capability='state',definition=pb.CapabilityDefinition(kind='state'))])
    output=io.BytesIO();Image.new('RGB',(16,12),'green').save(output,'JPEG')
    seen=[]
    class Call:
        def __next__(self):
            stamp=time.time_ns();values=Struct();values.update({'images':[dict(target=dict(instance_id='camera1',capability='rgb'),data=base64.b64encode(output.getvalue()).decode(),frame_id='real-exposure',timestamp_unix_ns=str(stamp),clock_id='native-clock',timestamp_source='native_render_sensor_read_completed')]})
            state=Struct();state.update({'joint':1.2})
            return pb.DataFrame(samples=[pb.Sample(target=pb.TargetRef(instance_id='cam',capability='rgb'),values=values,timestamp_unix_ns=stamp,clock_id='native-clock'),pb.Sample(target=pb.TargetRef(instance_id='arm1',capability='state'),values=state,timestamp_unix_ns=stamp+1,clock_id='native-clock')])
        def cancel(self):pass
    def read(request,**kwargs):seen.append(request);return Call()
    device=SimpleNamespace(describe=lambda timeout:description,state=SimpleNamespace(Read=read),channel=SimpleNamespace(close=lambda:None))
    service=Service(allowed=lambda:['sim'],device_factory=lambda _:device)
    token=service.store.acquire_archive_lease('sim',consumer='record:test')
    try:
        result=quality_capture.rgb(service,'sim',description.capabilities[0],timeout=1,state_targets=[pb.TargetRef(instance_id='arm1',capability='state')])
        assert len(seen)==1 and len(seen[0].targets)==2
        assert result['alignment_quality']=='source_clock'
        frame=pb.DataFrame.FromString(base64.b64decode(result['state_frame']))
        assert frame.samples[0].values.fields['joint'].number_value==1.2
        assert SourceKey('sim','arm1','state') not in service.workers
        refs=service.store.consumed_refs(None,token=token)
        assert len(refs)==1 and pb.Sample.FromString(refs[0].payload).values.fields['joint'].number_value==1.2
    finally:service.close()


def test_delayed_collection_is_reacquired_within_original_deadline(monkeypatch):
    import pytest
    from observations import quality_capture
    from observations.store import ObservationError
    deadlines=[]
    def capture(*args, timeout, **kwargs):
        deadlines.append(time.monotonic()+timeout)
        if len(deadlines)==1:
            time.sleep(.01)
            raise ObservationError('stale_source_timestamp')
        return {'fresh':True}
    monkeypatch.setattr(quality_capture,'_rgb',capture)
    assert quality_capture.rgb(None,None,None,timeout=.1,state_targets=())=={'fresh':True}
    assert len(deadlines)==2 and abs(deadlines[0]-deadlines[1])<.001
    def fail(*args,**kwargs):raise ObservationError('alignment_unavailable')
    monkeypatch.setattr(quality_capture,'_rgb',fail)
    with pytest.raises(ObservationError,match='alignment_unavailable'):
        quality_capture.rgb(None,None,None,timeout=.1,state_targets=())
    attempts=[]
    def always_old(*args,**kwargs):
        attempts.append(1);time.sleep(.01);raise ObservationError('stale_source_timestamp')
    monkeypatch.setattr(quality_capture,'_rgb',always_old)
    with pytest.raises(ObservationError,match='stale_source_timestamp'):
        quality_capture.rgb(None,None,None,timeout=.025,state_targets=())
    assert len(attempts)<=3
