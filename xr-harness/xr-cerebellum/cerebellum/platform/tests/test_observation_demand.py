import threading
import time
from concurrent.futures import ThreadPoolExecutor

import grpc
import pytest
from observations.demand import Demand
from observations.service import Service
from cerebellum_robot.rap_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc


def test_merge_expiry_limit_and_bounded_rate_churn():
    now=[0.]
    demand=Demand(20,clock=lambda:now[0])
    demand.renew(50)
    assert demand.rate()==20
    now[0]=1
    demand.renew(5)
    assert demand.rate()==20
    now[0]=2.1
    assert demand.rate()==5
    now[0]=3.1
    assert demand.rate()==1
    for rate in range(200,0,-1): demand.renew(rate/10)
    assert len(demand.leases)<=64
    assert demand.rate()==20
    now[0]+=3
    assert demand.rate()==1


@pytest.mark.parametrize('rate',[0,-1,float('nan'),float('inf')])
def test_invalid_rate_never_mutates_demand(rate):
    demand=Demand(20)
    demand.renew(5)
    with pytest.raises(ValueError):demand.renew(rate)
    assert demand.rate()==5


def test_inflight_read_lease_survives_short_heartbeats_then_expires():
    now=[0.]
    demand=Demand(20,clock=lambda:now[0])
    demand.renew(20,ttl=6)
    now[0]=1
    demand.renew(20)  # A normal heartbeat cannot shorten the blocked read.
    now[0]=3.5
    assert demand.rate()==20
    now[0]=6.1
    assert demand.rate()==1


class Runtime(rpc.StateServicer):
    def __init__(self):
        self.condition=threading.Condition()
        self.rates=[]
    def Describe(self,request,context):
        return pb.Description(protocol_version='2',capabilities=[pb.CapabilityInstance(
            instance_id='arm',capability='state',definition=pb.CapabilityDefinition(kind='state'))])
    def Read(self,request,context):
        with self.condition:
            self.rates.append(request.rate_hz)
            self.condition.notify_all()
        closed=threading.Event()
        context.add_callback(closed.set)
        while context.is_active():
            sample=pb.Sample(target=request.targets[0],timestamp_unix_ns=time.time_ns(),
                             clock_id='device',timestamp_source='header')
            yield pb.DataFrame(samples=[sample])
            if request.mode==pb.ONCE:return
            closed.wait(.01)


@pytest.mark.parametrize('bounce',[False,True])
def test_real_stream_renegotiates_merged_rate_without_replacing_source_epoch(monkeypatch,bounce):
    upstream=grpc.server(ThreadPoolExecutor(8));runtime=Runtime()
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}';service=Service(allowed=lambda:[address])
    target=pb.TargetRef(instance_id='arm',capability='state')
    def read(rate):
        return service.snapshot(address,pb.ReadRequest(targets=[target],mode=pb.CONTINUOUS,rate_hz=rate))
    def negotiated(rate):
        with runtime.condition:
            assert runtime.condition.wait_for(lambda:runtime.rates[-1]==rate,timeout=2)
    try:
        first=read(2)
        key=next(iter(service.workers))
        with service.lock:
            now=[time.monotonic()]
            service.demands[key].clock=lambda:now[0]
        read(12);service.reconcile();negotiated(12)
        now[0]+=1
        read(2);service.reconcile()
        assert runtime.rates==[2,12]
        # Source demand lasts through the outstanding read deadline (3s),
        # plus its scheduling margin, rather than expiring mid-selection.
        now[0]+=2.6
        expected=12 if bounce else 2
        if bounce:
            # A new high-rate consumer may arrive after cancellation was
            # scheduled but before the old RPC reports CANCELLED.
            with service.lock: call=service.calls[key]
            cancel=call.cancel
            def cancel_and_renew():
                with service.lock: service.demands[key].renew(12)
                return cancel()
            monkeypatch.setattr(call,'cancel',cancel_and_renew)
        service.reconcile()
        with runtime.condition:
            assert runtime.condition.wait_for(lambda:len(runtime.rates)>=3,timeout=2)
        negotiated(expected)
        last=read(2)
        assert first.samples[0].frame_id.split(':')[0]==last.samples[0].frame_id.split(':')[0]
        assert len(service.workers)==1
        assert runtime.rates==[2,12,expected]
        service.retire(address)
        assert not service.demands and not service.active_rates
    finally:
        service.close();upstream.stop(0).wait()


def test_pending_demand_prevents_idle_source_and_device_retirement():
    from types import SimpleNamespace
    from observations.store import SourceKey
    service=Service(allowed=lambda:['robot'],idle_timeout_s=.01)
    key=SourceKey('robot','arm','state')
    source_stop=threading.Event()
    demand=Demand(20)
    demand.renew(20,ttl=1)
    with service.lock:
        service.devices['robot']=SimpleNamespace(channel=SimpleNamespace(close=lambda:None))
        service.last_requested['robot']=time.monotonic()-1
        service.source_requested[key]=time.monotonic()-1
        service.source_stops[key]=source_stop
        service.demands[key]=demand
        service.store.begin(key)
    try:
        with service._read_lease('robot', [key], 1):
            service.reconcile()
            service.retire_source(key)
            service.retire('robot',only_if_idle=True)
            assert not source_stop.is_set()
            assert key in service.source_stops and 'robot' in service.devices
            # Explicit reset/binding changes override an active request.
            service.retire('robot')
            assert source_stop.is_set()
            assert 'robot' not in service.devices
        assert not service._read_holds
    finally:service.close()
