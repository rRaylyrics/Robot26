from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from pathlib import Path

import grpc
import pytest
from google.protobuf.struct_pb2 import Struct
from cerebellum_robot.rap_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc
from cerebellum_robot import platform_observations as client
from observations import ObservationError
from observations.service import Service
from observations.ipc import Server


class Runtime(rpc.StateServicer):
    def __init__(self):
        self.reads={}
        self.label='fixture'
        self.lock=threading.Lock()
    def Describe(self,request,context):
        return pb.Description(protocol_version='2',runtime_id=self.label,capabilities=[
            pb.CapabilityInstance(instance_id=name,capability='state',
                definition=pb.CapabilityDefinition(kind='state')) for name in ('left','right')])
    def Read(self,request,context):
        key=request.targets[0].instance_id
        with self.lock: self.reads[key]=self.reads.get(key,0)+1
        sequence=0
        while context.is_active():
            sequence+=1
            values=Struct();values.update({'value':sequence})
            yield pb.DataFrame(sequence=sequence,samples=[pb.Sample(target=request.targets[0],
                timestamp_unix_ns=time.time_ns(),timestamp_source='header',clock_id='fixture',values=values)])
            time.sleep(.01)


@pytest.fixture
def system():
    upstream=grpc.server(ThreadPoolExecutor(8));runtime=Runtime()
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    service=Service(allowed=lambda:[address])
    yield service,runtime,address
    service.close();upstream.stop(0).wait()


def request():
    return pb.ReadRequest(targets=[pb.TargetRef(instance_id=n,capability='state') for n in ('left','right')])


def test_concurrent_applications_share_each_atomic_upstream(system):
    service,runtime,address=system
    with ThreadPoolExecutor(8) as pool:
        results=list(pool.map(lambda _:service.snapshot(address,request()),range(16)))
    assert runtime.reads=={'left':1,'right':1}
    assert all([s.target.instance_id for s in result.samples]==['left','right'] for result in results)
    assert all(all(s.frame_id for s in result.samples) for result in results)


def test_unknown_address_never_opens_connection(system):
    service,runtime,address=system
    with pytest.raises(ObservationError,match='unregistered_device'):
        service.snapshot('127.0.0.1:1',request())
    assert runtime.reads=={}


def test_explicit_state_inspection_keeps_old_sample_out_of_fresh_sources():
    old = pb.DataFrame(samples=[pb.Sample(target=pb.TargetRef(instance_id='arm1',capability='state'),
        timestamp_unix_ns=123,clock_id='original',timestamp_source='completed_native_step')])
    calls=[]
    class Call:
        used=False
        def __iter__(self): return self
        def __next__(self):
            if self.used:raise StopIteration
            self.used=True
            return old
        def cancel(self): calls.append('cancel')
    def read(req,timeout):
        calls.append(req)
        return Call()
    class Device:
        state=SimpleNamespace(Read=read)
        channel=SimpleNamespace(close=lambda:None)
        def describe(self,timeout):
            return pb.Description(capabilities=[pb.CapabilityInstance(instance_id='arm1',capability='state',
                definition=pb.CapabilityDefinition(kind='state'))])
        def close(self): pass
    service=Service(allowed=lambda:['test:1'],device_factory=lambda _:Device())
    req=pb.ReadRequest(targets=[pb.TargetRef(instance_id='arm1',capability='state')],max_age_ms=1000)
    try:
        result=service.inspect_state('test:1',req)
        assert result.SerializeToString()==old.SerializeToString()
        assert calls[0].max_age_ms==0 and calls[0].mode==pb.ONCE
        assert calls[-1]=='cancel'
        assert not service.workers and not service.store.status()
        with pytest.raises(ObservationError,match='inspection_once_required'):
            service.inspect_state('test:1',pb.ReadRequest(targets=req.targets,mode=pb.CONTINUOUS))
        with pytest.raises(ObservationError,match='capability_unavailable'):
            service.inspect_state('test:1',pb.ReadRequest(targets=[pb.TargetRef(instance_id='arm1',capability='move_joints')]))
        with pytest.raises(ObservationError,match='unregistered_device'):
            service.inspect_state('other:1',req)
        assert len(calls)==2
    finally:service.close()


def test_unknown_capability_is_rejected_before_subscription(system):
    service,runtime,address=system
    req=pb.ReadRequest(targets=[pb.TargetRef(instance_id='third',capability='state')])
    with pytest.raises(ObservationError,match='capability_unavailable'):
        service.snapshot(address,req)
    assert runtime.reads=={}


def test_worker_ipc_shares_parent_source_and_does_not_fallback(system):
    service,runtime,address=system
    server=Server(service).start()
    try:
        service.snapshot(address,request())
        root=Path(__file__).resolve().parents[2]/'robot/src'
        code='''
import sys
from cerebellum_robot.platform_observations import Reader
from cerebellum_robot.rap_protocol import rap_pb2 as pb
class Forbidden:
 def __getattr__(self,name): raise AssertionError('private device read')
r=Reader(sys.argv[1],Forbidden())
assert r.Describe(pb.DescribeRequest()).runtime_id=='fixture'
call=r.Read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='left',capability='state')]),timeout=3)
f=next(call)
assert f.samples[0].frame_id and f.samples[0].values['value']>0
call.cancel()
'''
        env={**os.environ,'PYTHONPATH':str(root)}
        result=subprocess.run([sys.executable,'-c',code,address],env=env,capture_output=True,text=True,timeout=10)
        assert result.returncode==0,result.stderr
        assert runtime.reads=={'left':1,'right':1}
        env['CEREBELLUM_OBSERVATION_TOKEN']='incorrect'
        result=subprocess.run([sys.executable,'-c',code,address],env=env,capture_output=True,text=True,timeout=10)
        assert result.returncode!=0 and '403' in result.stderr
        assert runtime.reads=={'left':1,'right':1}
    finally:
        server.close()


def test_consumer_cancel_does_not_close_shared_source(system):
    service,runtime,address=system
    client.install_local(service)
    try:
        reader=client.Reader(address,None)
        a=reader.Read(request(),timeout=3)
        next(a);a.cancel()
        b=reader.Read(request(),timeout=3)
        assert len(next(b).samples)==2
        assert runtime.reads=={'left':1,'right':1}
    finally: client.install_local(None)


def test_empty_targets_select_all_state_and_preserve_wire_metadata(system):
    service,_,address=system
    frame=service.snapshot(address,pb.ReadRequest())
    assert {s.target.instance_id for s in frame.samples}=={'left','right'}
    assert frame.sequence==1 and frame.emitted_at_unix_ns>0
    assert 0<=frame.skew_ms<=100


def test_subscriber_sequence_is_not_the_source_sequence(system):
    service,_,address=system
    server=Server(service).start()
    try:
        service.snapshot(address,request())
        call=client.Reader(address,None).Read(pb.ReadRequest(targets=request().targets,
                                                    mode=pb.CONTINUOUS,rate_hz=20),timeout=2)
        assert next(call).sequence==1
        assert next(call).sequence==2
        call.cancel()
    finally: server.close()


def test_excessive_subscriber_rate_is_rejected_without_starting_sources(system):
    service,runtime,address=system
    req=request();req.mode=pb.CONTINUOUS;req.rate_hz=100
    with pytest.raises(ValueError,match='rate'):
        service.snapshot(address,req)
    assert runtime.reads=={}


def test_retiring_connection_stops_upstreams_and_invalidates_epochs(system):
    service,runtime,address=system
    before=service.snapshot(address,request())
    workers=list(service.workers.values())
    service.retire(address)
    assert all(not worker.is_alive() for worker in workers)
    assert not service.store.status()
    assert address not in service.devices
    after=service.snapshot(address,request())
    assert runtime.reads=={'left':2,'right':2}
    assert {s.frame_id.split(':')[0] for s in before.samples}.isdisjoint(
           {s.frame_id.split(':')[0] for s in after.samples})


def test_removed_registration_retires_without_a_consumer_request(system):
    service,runtime,address=system
    service.snapshot(address,request())
    workers=list(service.workers.values())
    service.allowed=lambda:[]
    deadline=time.monotonic()+3
    while any(worker.is_alive() for worker in workers) and time.monotonic()<deadline:
        time.sleep(.01)
    assert all(not worker.is_alive() for worker in workers)
    assert not service.store.status()
    with pytest.raises(ObservationError,match='unregistered_device'):
        service.snapshot(address,request())


def test_unused_connection_is_released_and_next_reader_reconnects(system):
    service,runtime,address=system
    service.idle_timeout_s=.08
    service.snapshot(address,request())
    workers=list(service.workers.values())
    deadline=time.monotonic()+3
    # A dead worker is not retirement completion: retire() pops the device and
    # worker state first, joins the worker, then clears `retiring` under lock.
    # Reconnecting in that window is rejected with device_refreshing.
    while time.monotonic()<deadline:
        with service.lock:
            settled=(all(not worker.is_alive() for worker in workers)
                     and address not in service.retiring)
        if settled:
            break
        time.sleep(.01)
    with service.lock:
        assert all(not worker.is_alive() for worker in workers)
        assert address not in service.retiring
    assert address not in service.devices
    assert service.store.status()==[]
    service.snapshot(address,request())
    assert runtime.reads=={'left':2,'right':2}


def test_retirement_refreshes_cached_description(system):
    service,runtime,address=system
    assert service.describe(address).runtime_id=='fixture'
    runtime.label='reconfigured'
    assert service.describe(address).runtime_id=='fixture'
    service.retire(address)
    assert service.describe(address).runtime_id=='reconfigured'


def test_unused_capability_retires_while_other_source_stays_live(system):
    service,runtime,address=system
    before=service.snapshot(address,request())
    keys={key.instance:key for key in service.workers}
    left_worker=service.workers[keys['left']]
    right_worker=service.workers[keys['right']]
    with service.lock:
        service.source_requested[keys['left']]=time.monotonic()-60
    service.touch(address,[keys['right']])
    service.reconcile()
    assert not left_worker.is_alive()
    assert right_worker.is_alive()
    assert address in service.devices
    assert keys['left'] not in service.store.sources
    assert keys['right'] in service.store.sources
    after=service.snapshot(address,request())
    assert runtime.reads=={'left':2,'right':1}
    old={s.target.instance_id:s.frame_id.split(':')[0] for s in before.samples}
    new={s.target.instance_id:s.frame_id.split(':')[0] for s in after.samples}
    assert old['left']!=new['left']
    assert old['right']==new['right']


def test_source_consumer_touch_prevents_retirement(system):
    service,_,address=system
    service.snapshot(address,request())
    keys=list(service.workers)
    with service.lock:
        for key in keys: service.source_requested[key]=time.monotonic()-60
    service.touch(address,keys)
    for key in keys: service.retire_source(key)
    assert all(key in service.workers for key in keys)


def test_managed_reader_never_reverts_to_device_after_platform_shutdown(system,monkeypatch):
    from unittest.mock import Mock
    service,_,address=system
    upstream=Mock()
    client.install_local(service)
    reader=client.Reader(address,upstream)
    try:
        assert reader.Describe(pb.DescribeRequest()).protocol_version=='2'
        assert len(next(reader.Read(request(),timeout=1)).samples)==2
    finally: client.install_local(None)
    monkeypatch.delenv('CEREBELLUM_OBSERVATION_URL',raising=False)
    with pytest.raises(RuntimeError,match='not configured'):
        reader.Describe(pb.DescribeRequest())
    with pytest.raises(RuntimeError,match='not configured'):
        next(reader.Read(request(),timeout=1))
    upstream.Describe.assert_not_called()
    upstream.Read.assert_not_called()


def test_standalone_reader_can_join_platform_but_cannot_silently_leave(system,monkeypatch):
    from unittest.mock import Mock
    service,_,address=system
    client.install_local(None)
    monkeypatch.delenv('CEREBELLUM_OBSERVATION_URL',raising=False)
    upstream=Mock()
    reader=client.Reader(address,upstream)
    reader.Describe(pb.DescribeRequest())
    upstream.Describe.assert_called_once()
    client.install_local(service)
    try:
        assert reader.Describe(pb.DescribeRequest()).protocol_version=='2'
    finally: client.install_local(None)
    with pytest.raises(RuntimeError,match='not configured'):
        reader.Describe(pb.DescribeRequest())
    upstream.Describe.assert_called_once()


def test_history_pool_cannot_reappear_during_shutdown(system,monkeypatch):
    service,_,address=system
    original=service.device
    def checked_then_closed(value):
        result=original(value)
        service.stop_event.set()
        return result
    monkeypatch.setattr(service,'device',checked_then_closed)
    with pytest.raises(ObservationError,match='closed'):
        service.history_ring(address)
    with pytest.raises(ObservationError,match='closed'):
        service.start_history(address,object())
    assert service.history_rings=={}
    assert service.histories=={}


@pytest.mark.parametrize('over_http', [False, True])
def test_generation_probe_tracks_resident_epochs_without_robot_calls(over_http):
    from observations.store import SourceKey
    def forbidden(address):
        raise AssertionError('generation query opened a robot connection')
    service = Service(allowed=lambda: ['robot'], device_factory=forbidden)
    server = Server(service).start()
    try:
        if over_http:
            client.install_local(None)
        key = SourceKey('robot', 'front', 'camera')
        epoch = service.store.begin(key)
        assert client.source_generations('robot') == [['front', 'camera', epoch]]
        next_epoch = service.store.begin(key)
        assert next_epoch != epoch
        assert client.source_generations('robot') == [['front', 'camera', next_epoch]]
        service.store.fail(key, next_epoch, 'camera disconnected')
        with pytest.raises(Exception, match='source_unavailable'):
            client.source_generations('robot')
        service.store.begin(key)
        with service.lock:
            service.suspended['robot'] = 'maintenance'
        with pytest.raises(Exception):
            client.source_generations('robot')
        with pytest.raises(Exception):
            client.source_generations('unknown')
        assert not service.devices
    finally:
        server.close()


def test_continuous_upstream_is_the_default_even_for_x2real(system):
    service, runtime, address = system
    runtime.label = 'x2real-fixture'
    modes = []
    original = runtime.Read
    def read(req, context):
        modes.append(req.mode)
        yield from original(req, context)
    runtime.Read = read
    # The registered servicer captured its original bound method; inspect the
    # platform's client-side request instead, using an actual loopback channel.
    device = service.device(address)
    read_call = device.state.Read
    def capture(req, **kwargs):
        modes.append(req.mode)
        return read_call(req, **kwargs)
    device.state.Read = capture
    service.snapshot(address, request())
    assert modes and all(mode == pb.CONTINUOUS for mode in modes)


def test_old_source_timestamps_are_never_restamped_as_fresh(system):
    service, runtime, address = system
    old = time.time_ns()-10_000_000_000
    device = service.device(address)
    read_call = device.state.Read
    class OldSamples:
        def __init__(self, call): self.call = call
        def __iter__(self):
            for frame in self.call:
                for sample in frame.samples: sample.timestamp_unix_ns = old
                yield frame
        def cancel(self): return self.call.cancel()
    device.state.Read = lambda req, **kwargs: OldSamples(read_call(req, **kwargs))
    # Snapshot must reject truly stale data. The resident cache's timestamp
    # must still be the timestamp supplied by the upstream runtime.
    with pytest.raises(ObservationError):
        service.snapshot(address, request())
    with service.store.condition:
        records = [sample for source in service.store.sources.values() for sample in source.samples]
    assert records and all(r.timestamp_ns == old for r in records if r.payload)
