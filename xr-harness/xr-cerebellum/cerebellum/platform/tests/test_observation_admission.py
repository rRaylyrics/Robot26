from concurrent.futures import ThreadPoolExecutor
import threading
import time

import grpc
from cerebellum_robot.rap_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc
from observations.service import Service
from observations.admission import Admission
from observations.store import ObservationError
import pytest


class Runtime(rpc.StateServicer):
    protocol_version = '2'
    capacity = 8
    def __init__(self):
        self.lock=threading.Lock()
        self.active=0;self.peak=0;self.rejected=0
        self.reads={};self.modes={}
    def Describe(self,request,context):
        return pb.Description(protocol_version=self.protocol_version,capabilities=[pb.CapabilityInstance(
            instance_id=f'state-{i}',capability='state',definition=pb.CapabilityDefinition(kind='state'))
            for i in range(12)])
    def Read(self,request,context):
        key=request.targets[0].instance_id
        with self.lock:
            if self.active>=self.capacity:
                self.rejected+=1
                context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,'eight stream limit')
            self.active+=1;self.peak=max(self.peak,self.active)
            self.reads[key]=self.reads.get(key,0)+1
            self.modes.setdefault(key,set()).add(request.mode)
        try:
            while context.is_active():
                time.sleep(.01)
                sample=pb.Sample(target=request.targets[0],timestamp_unix_ns=time.time_ns(),
                                 clock_id='device',timestamp_source='header')
                sample.values.update({'value':1})
                yield pb.DataFrame(samples=[sample])
                if request.mode==pb.ONCE: return
        finally:
            with self.lock: self.active-=1


def test_twelve_atomic_sources_respect_eight_stream_limit_and_all_make_progress():
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(20))
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}';service=Service(allowed=lambda:[address])
    try:
        request=pb.ReadRequest(targets=[pb.TargetRef(instance_id=f'state-{i}',capability='state') for i in range(12)])
        first=service.snapshot(address,request,timeout=3)
        second=service.snapshot(address,request,timeout=3,after=[s.frame_id for s in first.samples])
        assert len(first.samples)==len(second.samples)==12
        assert all(a.frame_id!=b.frame_id for a,b in zip(first.samples,second.samples))
        assert runtime.peak<=8 and runtime.rejected==0
        assert len(runtime.reads)==12
        assert sum(pb.CONTINUOUS in modes for modes in runtime.modes.values())==6
        assert service.stats['capacity_polls']>0
        admission=service.admissions[address]
        service.retire(address)
        deadline=time.monotonic()+2
        while runtime.active and time.monotonic()<deadline: time.sleep(.01)
        assert runtime.active==0
        assert admission.active_streams==admission.active_polls==0
        assert not admission.queue
    finally:
        service.close();upstream.stop(0).wait()


def test_v3_uses_continuous_reads_for_all_twelve_sources():
    from types import SimpleNamespace
    runtime = Runtime()
    runtime.protocol_version = '3'
    runtime.capacity = 12
    upstream = grpc.server(ThreadPoolExecutor(20))
    rpc.add_StateServicer_to_server(runtime, upstream)
    port = upstream.add_insecure_port('127.0.0.1:0')
    upstream.start()
    address = f'127.0.0.1:{port}'
    channel = grpc.insecure_channel(address)
    state = rpc.StateStub(channel)
    # Device exposes the normalized result of v3 discovery to Service.
    device = SimpleNamespace(channel=channel, state=state,
                             describe=lambda timeout: state.Describe(pb.DescribeRequest(), timeout=timeout))
    service = Service(allowed=lambda: [address], device_factory=lambda _: device)
    try:
        targets = [pb.TargetRef(instance_id=f'state-{i}',capability='state') for i in range(12)]
        assert len(service.snapshot(address, pb.ReadRequest(targets=targets),timeout=3).samples) == 12
        assert runtime.peak == 12 and runtime.rejected == 0
        assert all(modes == {pb.CONTINUOUS} for modes in runtime.modes.values())
        assert service.admissions[address].status()['stream_limit'] is None
    finally:
        service.close()
        upstream.stop(0).wait()


def test_poll_queue_cancellation_does_not_leak_admission():
    admission=Admission(streams=0,polls=1)
    stop=threading.Event()
    with admission.poll(threading.Event()):
        def waiting():
            with admission.poll(stop): raise AssertionError('cancelled request admitted')
        with ThreadPoolExecutor(1) as pool:
            waiter=pool.submit(waiting)
            deadline=time.monotonic()+1
            while not admission.queue and time.monotonic()<deadline: time.sleep(.001)
            assert admission.queue
            stop.set()
            with pytest.raises(ObservationError,match='source_stopped'): waiter.result(1)
    assert not admission.queue and admission.active_polls==0


def test_source_does_not_resolve_host_selection_under_observation_lock():
    """System0 discovery may hold its lock while retiring this source."""
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(8))
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}';holder={};violations=[]
    def allowed():
        service=holder.get('service')
        if service is not None and service.lock._is_owned():
            violations.append(threading.current_thread().name)
        return [address]
    service=Service(allowed=allowed);holder['service']=service
    try:
        request=pb.ReadRequest(targets=[pb.TargetRef(instance_id='state-0',capability='state')])
        assert len(service.snapshot(address,request,timeout=3).samples)==1
        with ThreadPoolExecutor(1) as pool:
            pool.submit(service.retire,address).result(timeout=3)
        assert not violations, f'Lock order inversion: {violations}'
    finally:
        service.close();upstream.stop(0).wait()


def test_source_budget_refuses_excess_demand_without_starting_another_read():
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(8))
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}';service=Service(allowed=lambda:[address],source_limit=2)
    try:
        targets=[pb.TargetRef(instance_id=f'state-{i}',capability='state') for i in range(3)]
        service.snapshot(address,pb.ReadRequest(targets=targets[:2]))
        with pytest.raises(ObservationError,match='source_capacity'):
            service.ensure(address,targets[2])
        assert set(runtime.reads)=={'state-0','state-1'}
        assert len(service.snapshot(address,pb.ReadRequest(targets=targets[:2])).samples)==2
    finally:
        service.close();upstream.stop(0).wait()
