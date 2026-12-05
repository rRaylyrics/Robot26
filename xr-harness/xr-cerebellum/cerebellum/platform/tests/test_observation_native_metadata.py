"""Metadata, environment and option variants use the resident bounded Store."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading
import time

import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
from cerebellum_robot import platform_observations as client
from cerebellum_robot.platform_commands import Env
from observations.service import Service
from observations.ipc import Server
from observations.store import ObservationError


@pytest.fixture
def system():
    description=v3.Description(protocol_version='3',runtime_id='fixture')
    for cap in ('description','state'):
        description.capabilities.add(instance_id='environment',capability=cap,
            binding_digest='binding',definition=v3.CapabilityDefinition(kind='service',access='read'))
    reads=[]
    lock=threading.Lock()
    class Call:
        def __init__(self,req):self.req=req
        def __next__(self):
            with lock:reads.append(self.req)
            time.sleep(.03)
            frame=v3.DataFrame(sequence=7)
            sample=frame.samples.add(target=self.req.targets[0],timestamp_unix_ns=123,
                clock_id='original',timestamp_source='native_sample')
            sample.values.update({'episode_id':'episode','state':{'step_count':1}})
            if self.req.options['include_score']:sample.values.update({'score':{'score':.5}})
            return frame
        def cancel(self):pass
    connection=SimpleNamespace(version='3',description=description,stub=SimpleNamespace(Read=lambda req,**kwargs:Call(req)))
    device=SimpleNamespace(state=SimpleNamespace(c=connection),channel=SimpleNamespace(close=lambda:None),
        describe=lambda timeout:pb.Description(protocol_version='3',runtime_id='fixture'))
    service=Service(allowed=lambda:['fixture:1'],device_factory=lambda _:device)
    yield service,reads
    client.install_local(None)
    service.close()


def request(score=False,age=1000):
    value=v3.ReadRequest(targets=[v3.TargetRef(instance_id='environment',capability='state')],max_age_ms=age)
    value.options.update({'include_score':score})
    return value


def test_concurrent_metadata_reads_coalesce_and_keep_original_headers(system):
    service,reads=system
    with ThreadPoolExecutor(8) as pool:
        frames=list(pool.map(lambda _:service.native_read('fixture:1',request()),range(16)))
    assert len(reads)==1
    assert all(frame.samples[0].timestamp_unix_ns==123 and frame.samples[0].clock_id=='original' for frame in frames)
    assert service.store.status()[0]['variant'].startswith('native:')
    assert service.store.status()[0]['samples']==1
    with pytest.raises(ObservationError,match='source_unavailable'):
        service.source_generations('fixture:1') # metadata never changes camera/arm epochs


def test_options_freshness_retirement_and_fail_closed(system):
    service,reads=system
    plain=service.native_read('fixture:1',request())
    scored=service.native_read('fixture:1',request(True))
    assert 'score' not in plain.samples[0].values and 'score' in scored.samples[0].values
    assert len(reads)==2 and len(service.store.status())==2
    service.native_read('fixture:1',request(age=0)) # explicitly fresh
    assert len(reads)==3
    service.retire('fixture:1')
    assert not service.store.status()
    with pytest.raises(ObservationError,match='unregistered_device'):
        service.native_read('unknown:1',request())
    assert len(reads)==3
    with pytest.raises(ObservationError,match='native_metadata_once_required'):
        service.native_read('fixture:1',v3.ReadRequest(targets=request().targets,mode=v3.CONTINUOUS))


def test_environment_client_and_worker_ipc_share_owner(system,monkeypatch):
    service,reads=system
    server=Server(service).start()
    try:
        # Force the authenticated IPC path even in this process.
        client.install_local(None)
        first=client.native_read('fixture:1',request())
        assert first.samples[0].values['episode_id']=='episode'
        env=Env('fixture:1',None)
        state=env.GetState(pb.EnvStateRequest(),timeout=1)
        assert state.episode_id=='episode' and len(reads)==1
        server.close()
        with pytest.raises(Exception):env.GetState(pb.EnvStateRequest(),timeout=.1)
        assert len(reads)==1
    finally:
        if server.thread.is_alive():server.close()


def test_legacy_environment_compatibility_also_enters_resident_store(system):
    from google.protobuf.struct_pb2 import Struct
    service,reads=system
    device=service.device('fixture:1')
    device.state.c.version='2'
    calls=[]
    def state(request,timeout):
        calls.append(request.include_score)
        result=pb.EnvState(episode_id='legacy-episode')
        result.state.update({'done':False})
        return result
    device.state.c.env=SimpleNamespace(GetState=state,Describe=lambda *a,**k:Struct())
    client.install_local(service)
    env=Env('fixture:1',None)
    assert env.GetState(pb.EnvStateRequest()).episode_id=='legacy-episode'
    assert env.GetState(pb.EnvStateRequest()).episode_id=='legacy-episode'
    assert calls==[False] and not reads
    assert service.store.status()[0]['samples']==1
