import base64
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations import SourceKey, Store, ObservationError
from observations.native_recording import Frames


def setup(monkeypatch):
    description=SimpleNamespace(devices=[SimpleNamespace(instance_id='arm1',type='arm',semantics=ParseDict({'side':'left'},Struct())),SimpleNamespace(instance_id='arm2',type='arm',semantics=ParseDict({'side':'right'},Struct()))])
    service=Mock();service.store=Store();service.describe.return_value=description
    service.device.return_value=SimpleNamespace(state=SimpleNamespace(c=SimpleNamespace(aliases={}),RawDescription=lambda:description))
    key=SourceKey('sim','simulation','recording_frame');service.ensure.return_value=key
    monkeypatch.setattr('observations.native_recording.camera_targets',lambda d:{'camera_'+side:pb.TargetRef(instance_id='camera.'+side) for side in ('front','left','right')})
    cap=SimpleNamespace(instance_id='simulation',capability='recording_frame')
    epoch=service.store.begin(key)
    clock=dict(episode_id='native-a',physics_step=120,physics_dt_s=1/120,decimation=4,simulation_time_s=1)
    packet=dict(clock=clock,capture_id='a:1:120',timestamp_unix_ns='123456789000',clock_id='host',
        applied_action=dict(episode_id='native-a',physics_step=120,completed_unix_ns='123400000000',values=[1,2]),
        images=[dict(target=dict(instance_id='camera.'+side),simulation_clock=clock,
                     data=base64.b64encode(b'original-'+side.encode()).decode(),timestamp_unix_ns='123456789000') for side in ('front','left','right')],
        states=[dict(target=dict(instance_id='arm'+str(i+1)),values=dict(simulation_step=120,end_pose=[i,0,0,0,0,0,1])) for i in range(2)])
    def publish(value):
        sample=pb.Sample();ParseDict(value,sample.values)
        return service.store.publish(key,epoch,sample.SerializeToString(),timestamp_ns=123456789000,clock_id='native',size=100)
    return service,cap,packet,publish,key


def test_atomic_source_preserves_original_bytes_step_and_shared_lifetime_without_duplicate_state_leases(monkeypatch):
    service,cap,packet,publish,key=setup(monkeypatch)
    a,b=Frames(service,'sim',cap),Frames(service,'sim',cap)
    token=service.store.acquire_archive_lease('sim',consumer='test')
    publish(packet);sample=a.take()
    assert sample['images']['camera_front.jpg']==b'original-front'
    assert sample['meta']['state']['left']['end_pose'][0]==0
    assert sample['meta']['simulation_clock']['physics_step']==120
    assert sample['source_timestamp_ms']==123400
    assert service.store.sources[key].consumed=={}
    a.close();service.retire_source.assert_not_called()
    assert b.take()['meta']['capture_id']=='a:1:120'
    b.close();b.close();service.retire_source.assert_called_once_with(key)
    service.store.release_archive_lease('sim',token)


@pytest.mark.parametrize('damage',['camera','state','missing_state'])
def test_mismatched_or_missing_native_members_cannot_be_claimed_synchronized(monkeypatch,damage):
    service,cap,packet,publish,key=setup(monkeypatch)
    frame=Frames(service,'sim',cap);packet=deepcopy(packet)
    if damage=='camera':packet['images'][0]['simulation_clock']['physics_step']=116
    elif damage=='state':packet['states'][0]['values']['simulation_step']=116
    else:packet['states'].pop()
    publish(packet)
    with pytest.raises(ObservationError):frame.take()
    frame.close()
