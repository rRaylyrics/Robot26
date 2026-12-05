"""Env mutations use the same ownership gate as motion, over real local RPC."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading
import time

import grpc
import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.struct_pb2 import Struct
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport
from execution.gateway import Gateway
from execution.ipc import Server
from observations.service import Service
from observations.store import SourceKey,ObservationError


class Runtime(rpc.EnvServicer,rpc.StateServicer,rpc.MotionServicer):
    def __init__(self):
        self.reset_started=threading.Event();self.reset_release=threading.Event()
        self.record_started=threading.Event();self.record_release=threading.Event();self.record_release.set()
        self.reset_busy=False;self.fail_reset=False
        self.resets=0;self.actions=0;self.stops=0;self.recordings=0;self.results={}
    def GetStatus(self,request,context):
        yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True,busy=self.reset_busy))
    def Reset(self,request,context):
        if request.request_id in self.results:return self.results[request.request_id]
        self.resets+=1;self.reset_busy=True;self.reset_started.set()
        try:
            if not self.reset_release.wait(3):context.abort(grpc.StatusCode.DEADLINE_EXCEEDED,'fixture reset timed out')
            if self.fail_reset:context.abort(grpc.StatusCode.INTERNAL,'environment initialization failed')
            result=pb.EnvState(episode_id=f'episode-{self.resets}')
            self.results[request.request_id]=result
            return result
        finally:self.reset_busy=False
    def SetRecording(self,request,context):
        self.recordings+=1;self.record_started.set()
        if not self.record_release.wait(3):context.abort(grpc.StatusCode.DEADLINE_EXCEEDED,'fixture recording timed out')
        result=Struct();result.update({'status':'recording' if request.enabled else 'saved'})
        return result
    def ExecuteAction(self,requests,context):
        request=next(requests);self.actions+=1
        yield pb.ActionEvent(type='completed',action=pb.ActionStatus(request_id=request.request_id,status='succeeded'))
    def Control(self,request,context):
        self.stops+=1
        if self.reset_busy:context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,'reset active')
        return pb.ControlResponse(stopped=Empty())


@pytest.fixture
def system():
    native=Runtime();pool=ThreadPoolExecutor(8);upstream=grpc.server(pool)
    rpc.add_EnvServicer_to_server(native,upstream);rpc.add_StateServicer_to_server(native,upstream)
    rpc.add_MotionServicer_to_server(native,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    observations=Service(allowed=lambda:[address])
    source=SourceKey(address,'camera.front','rgb');epoch=observations.store.begin(source)
    observations.store.publish(source,epoch,b'old-episode')
    gateway=Gateway(lambda:[address],on_reset_begin=observations.suspend,
                    on_reset_end=observations.reset_finished)
    server=Server(gateway).start();channel=grpc.insecure_channel(address)
    transport=RapTransport(channel,address=address)
    yield SimpleNamespace(native=native,address=address,gateway=gateway,server=server,
                          observations=observations,transport=transport)
    native.reset_release.set();native.record_release.set()
    transport.close();channel.close();server.close();observations.close()
    upstream.stop(0).wait();pool.shutdown(wait=True)


def action():
    return iter([pb.ActionInput(request_id='move',sequence=1,
        targets=[pb.ActionTarget(instance_id='arm',capability='move')])])


def test_reset_excludes_motion_and_stop_and_discards_previous_episode(system):
    s=system
    with ThreadPoolExecutor(1) as pool:
        result=pool.submit(s.transport.env.Reset,pb.EnvResetRequest(request_id='reset',seed=0),timeout=3)
        assert s.native.reset_started.wait(1)
        assert s.observations.store.status()==[]
        with pytest.raises(ObservationError,match='environment reset'):s.observations.device(s.address)
        with pytest.raises(grpc.RpcError) as busy:next(s.transport.motion.ExecuteAction(action()))
        assert busy.value.code()==grpc.StatusCode.RESOURCE_EXHAUSTED
        with pytest.raises(grpc.RpcError) as busy:s.transport.motion.Control(pb.ControlRequest(stop=pb.StopRequest()))
        assert busy.value.code()==grpc.StatusCode.RESOURCE_EXHAUSTED
        with pytest.raises(grpc.RpcError):s.transport.env.SetRecording(pb.RecordingRequest(enabled=False))
        assert s.native.actions==s.native.stops==s.native.recordings==0
        s.native.reset_release.set()
        assert result.result(2).episode_id=='episode-1'
    assert s.address not in s.observations.suspended
    assert s.transport.env.Reset(pb.EnvResetRequest(request_id='reset',seed=0)).episode_id=='episode-1'
    assert s.native.resets==1  # request identity reaches the runtime unchanged
    assert list(s.transport.motion.ExecuteAction(action()))[-1].action.status=='succeeded'


def test_failed_reset_keeps_motion_and_observations_blocked_until_confirmed_stop(system):
    s=system;s.native.fail_reset=True;s.native.reset_release.set()
    with pytest.raises(grpc.RpcError):s.transport.env.Reset(pb.EnvResetRequest(request_id='reset'))
    assert s.gateway.snapshot(s.address)['blocked']
    with pytest.raises(ObservationError):s.observations.device(s.address)
    with pytest.raises(grpc.RpcError):next(s.transport.motion.ExecuteAction(action()))
    assert s.native.actions==0
    s.transport.motion.Control(pb.ControlRequest(stop=pb.StopRequest()))
    assert s.address not in s.observations.suspended
    assert not s.gateway.snapshot(s.address)['blocked']


def test_recording_flush_does_not_occupy_stop_or_motion_pool(system):
    s=system;s.native.record_release.clear()
    with ThreadPoolExecutor(1) as pool:
        recording=pool.submit(s.transport.env.SetRecording,pb.RecordingRequest(enabled=False),timeout=3)
        assert s.native.record_started.wait(1)
        assert list(s.transport.motion.ExecuteAction(action()))[-1].action.status=='succeeded'
        s.transport.motion.Control(pb.ControlRequest(stop=pb.StopRequest()),timeout=1)
        assert not recording.done()
        with pytest.raises(grpc.RpcError):s.transport.env.Reset(pb.EnvResetRequest(request_id='reset'))
        assert s.native.resets==0
        s.native.record_release.set()
        assert recording.result(1)['status']=='saved'
    with pytest.raises(grpc.RpcError) as invalid:s.transport.env.SetRecording(pb.RecordingRequest())
    assert invalid.value.code()==grpc.StatusCode.INVALID_ARGUMENT


def test_disconnected_reset_caller_does_not_release_control_early(system):
    s=system;channel=grpc.insecure_channel(s.server.endpoints[2]);stub=rpc.EnvStub(channel)
    try:
        call=stub.Reset.future(pb.EnvResetRequest(request_id='disconnected'),timeout=3,metadata=(
            ('x-platform-token',s.server.controller_token),('x-platform-owner','operator'),
            ('x-platform-device',s.address)))
        assert s.native.reset_started.wait(1)
        call.cancel()
        assert s.gateway.snapshot(s.address)['owner']=='operator'
        with pytest.raises(grpc.RpcError):next(s.transport.motion.ExecuteAction(action()))
        s.native.reset_release.set()
        deadline=time.monotonic()+2
        while s.gateway.snapshot(s.address)['owner'] is not None and time.monotonic()<deadline:time.sleep(.01)
        assert s.gateway.snapshot(s.address)['owner'] is None
        assert not s.gateway.snapshot(s.address)['blocked']
        assert s.address not in s.observations.suspended
    finally:channel.close()


@pytest.mark.parametrize('method,payload',[
    ('Reset',pb.EnvResetRequest(request_id='never-dispatched')),
    ('SetRecording',pb.RecordingRequest(enabled=True)),
])
def test_callback_registration_failure_releases_environment_lease(system,method,payload):
    s=system
    def broken(_): raise RuntimeError('callback registration failed')
    with pytest.raises(RuntimeError,match='registration failed'):
        s.gateway.env_write(s.address,'owner',method,payload,register_cancel=broken)
    device=s.gateway.devices[s.address]
    assert device.active is None and device.recording is None
    assert s.native.resets==0 and s.native.recordings==0
    assert s.address not in s.observations.suspended


def test_native_open_failure_keeps_reset_unconfirmed_barrier(system):
    s = system
    connection = s.gateway._device(s.address).connection
    connection.idle = lambda timeout: None

    def fail_open(*args, **kwargs):
        raise RuntimeError('native Write open failed')

    connection.env.Reset.future = fail_open
    with pytest.raises(RuntimeError, match='native Write open failed'):
        s.gateway.env_write(s.address, 'owner', 'Reset',
                            pb.EnvResetRequest(request_id='failed-open'), timeout=1)
    assert s.native.resets == 0
    assert s.gateway.snapshot(s.address)['blocked'] == 'environment reset result unconfirmed'
    assert s.address in s.observations.suspended


def test_platform_recording_can_coexist_with_reserved_teleop_but_reset_cannot(system):
    s=system
    s.gateway.reserve(s.address,'teleop-session')
    assert s.transport.env.SetRecording(pb.RecordingRequest(enabled=True))['status']=='recording'
    with pytest.raises(grpc.RpcError) as denied:
        s.transport.env.Reset(pb.EnvResetRequest(request_id='late-reset'),timeout=1)
    assert denied.value.code()==grpc.StatusCode.RESOURCE_EXHAUSTED
    assert s.native.recordings==1 and s.native.resets==0
    assert s.gateway.snapshot(s.address)['holder']=='teleop-session'
    assert s.transport.env.SetRecording(pb.RecordingRequest(enabled=False))['status']=='saved'


def test_direct_env_reset_fallback_rejects_address_drift_before_write(monkeypatch):
    """Skeptic defect: the no-gateway direct fallback bypassed the rap_addr pin.

    Env._write's direct branch (no command gateway) must reject an admitted
    source whose rap_addr differs from the Env's own address, before any
    native Write is opened.
    """
    from cerebellum_robot import platform_commands as pc
    from cerebellum_robot.rap_connection import SourceChanged

    # Force the direct (no-gateway) path.
    monkeypatch.delenv('CEREBELLUM_COMMAND_ENDPOINT', raising=False)
    monkeypatch.delenv('CEREBELLUM_ENV_ENDPOINT', raising=False)

    calls = []

    class Upstream:
        def Reset(self, request, **kwargs):
            calls.append(request)
            return object()

    env = pc.Env('original-device:50055', Upstream())
    # No endpoint -> _stub returns (None, []) -> direct fallback.
    monkeypatch.setattr(pc.Env, '_endpoint', lambda self, control: '')
    source = {'pin': {'runtime_id': 'original', 'rap_addr': 'different-device:50055'}}
    with pytest.raises(SourceChanged, match='endpoint changed'):
        env._write('Reset', pb.EnvResetRequest(request_id='drift'),
                   {'expected_source': source})
    assert calls == [], "direct fallback dispatched a write to a rebound device"

    # Matching address proceeds to the upstream write.
    good = {'pin': {'runtime_id': 'original', 'rap_addr': 'original-device:50055'}}
    env._write('Reset', pb.EnvResetRequest(request_id='ok'),
               {'expected_source': good})
    assert len(calls) == 1


def test_failed_reset_is_distinct_from_inflight_and_stays_fenced(system):
    s=system
    s.observations.suspend(s.address)
    s.observations.reset_finished(s.address, False)
    with pytest.raises(ObservationError) as error:
        s.observations.device(s.address)
    assert error.value.code == 'device_reset_failed'
    s.observations.reset_finished(s.address, True)
    assert s.address not in s.observations.suspended
