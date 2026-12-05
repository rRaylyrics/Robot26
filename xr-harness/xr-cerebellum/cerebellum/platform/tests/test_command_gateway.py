from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import logging
import threading
import time

import pytest
from google.protobuf.empty_pb2 import Empty
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from execution.gateway import Gateway,ControlError


class Call:
    def __init__(self,device,requests):
        self.device=device;self.requests=requests;self.done=threading.Event();self.cancelled=False
    def __iter__(self):
        self.first=next(self.requests)
        self.device.busy=True;self.device.started.set()
        yield pb.ActionEvent(type='accepted',action=pb.ActionStatus(
            request_id=self.first.request_id,action_id='action-'+self.first.request_id,status='running'))
        self.done.wait(3)
        if self.cancelled: raise RuntimeError('stream cancelled')
        if self.device.drop: return
        self.device.busy=False
        yield pb.ActionEvent(type='completed',action=pb.ActionStatus(
            request_id=self.first.request_id,action_id='action-'+self.first.request_id,status='succeeded'))
    def cancel(self):
        self.cancelled=True;self.done.set()


class Connection:
    def __init__(self):
        self.busy=False;self.drop=False;self.fail_stop=False
        self.started=threading.Event();self.calls=[];self.controls=[]
        self.motion=SimpleNamespace(ExecuteAction=self.execute,Control=self.control)
    def execute(self,requests):
        call=Call(self,requests);self.calls.append(call);return call
    def idle(self,timeout):
        if self.busy: raise ControlError('stop_unconfirmed')
    def control(self,request,timeout):
        self.controls.append(request)
        if request.WhichOneof('command')=='stop':
            if self.fail_stop: raise RuntimeError('device stop failed')
            self.busy=False
            for call in self.calls: call.done.set()
            return pb.ControlResponse(stopped=Empty())
        return pb.ControlResponse(action=pb.ActionStatus(status='running'))
    def close(self):pass


def action(name='one'):
    return [pb.ActionInput(request_id=name,sequence=1,targets=[pb.ActionTarget(instance_id='arm',capability='move')])]


@pytest.fixture
def system():
    connection=Connection();gateway=Gateway(lambda:['robot'],connect=lambda _:connection)
    yield gateway,connection
    gateway.close()


def test_other_owner_cannot_start_or_pause_active_motion(system):
    gateway,connection=system
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','vla',action())))
        assert connection.started.wait(1)
        with pytest.raises(ControlError,match='control_busy'):
            list(gateway.execute('robot','teleop',action('other')))
        with pytest.raises(ControlError,match='owner_mismatch'):
            gateway.control('robot','teleop',pb.ControlRequest(pause=pb.ActionQuery(request_id='one')))
        assert not connection.controls and len(connection.calls)==1
        connection.calls[0].done.set()
        assert running.result(1)[-1].action.status=='succeeded'
    assert gateway.snapshot('robot')['owner'] is None


def render_lease(name='acquire_recording_quality'):
    return [pb.ActionInput(request_id='render',sequence=1,targets=[
        pb.ActionTarget(instance_id='simulation',capability=name)])]


def test_controller_render_lease_preserves_reserved_active_motion(system):
    gateway,connection=system
    gateway.reserve('robot','model')
    active=SimpleNamespace(owner='model',request_id='motion');gateway.devices['robot'].active=active
    connection.recording_quality_source=lambda address,target: {'pin':{'runtime_id':'native'}}
    class RenderCall:
        cancelled=False
        def __iter__(self):
            yield pb.ActionEvent(action=pb.ActionStatus(request_id='render',status='succeeded'))
        def cancel(self): self.cancelled=True
    call=RenderCall();seen=[]
    def execute(requests,**kwargs):
        seen.append((list(requests),kwargs));return call
    connection.motion.ExecuteAction=execute
    assert list(gateway.execute('robot','controller',render_lease(),privileged=True))[-1].action.status=='succeeded'
    assert gateway.devices['robot'].active is active
    assert gateway.snapshot('robot')['reservation']=='model'
    assert seen[0][1]['expected_source']=={'pin':{'runtime_id':'native'}}
    assert call.cancelled and not connection.controls
    gateway.devices['robot'].active=None


def test_worker_render_lease_cannot_bypass_reservation(system):
    gateway,connection=system;gateway.reserve('robot','model')
    with pytest.raises(ControlError,match='control_reserved'):
        list(gateway.execute('robot','worker',render_lease()))
    assert not connection.calls


def test_controller_render_lease_rejects_extra_packets_before_dispatch(system):
    gateway,connection=system
    with pytest.raises(ControlError,match='invalid_render_lease'):
        list(gateway.execute('robot','controller',render_lease()+action(),privileged=True))
    assert not connection.calls


def test_render_lease_requires_native_contract_and_independent_resource():
    from execution.gateway import Connection as NativeConnection
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
    profile='rap://x2real/official/simulation/acquire_recording_quality/v1'
    description=v3.Description(runtime_id='native',capabilities=[v3.CapabilityInstance(
        instance_id='simulation',capability='acquire_recording_quality',binding_digest='digest',
        definition=v3.CapabilityDefinition(profile=profile),contract=v3.ContractRef(uri=profile),
        resources=['x2real:render'])])
    connection=object.__new__(NativeConnection)
    connection.state=SimpleNamespace(Describe=lambda *a,**kw:None,RawDescription=lambda:description)
    target=render_lease()[0].targets[0]
    assert connection.recording_quality_source('robot',target)['pin']['runtime_id']=='native'
    description.capabilities[0].resources.append('arm1')
    with pytest.raises(ControlError,match='invalid_render_lease'):
        connection.recording_quality_source('robot',target)
    del description.capabilities[0].resources[1:]
    description.capabilities[0].contract.uri='unknown'
    with pytest.raises(ControlError,match='invalid_render_lease'):
        connection.recording_quality_source('robot',target)


def test_delayed_stop_cannot_target_new_task_reservation(system):
    gateway,connection=system
    gateway.reserve('robot','old')
    stop=gateway.prepare_stop('robot','old stop',reservation='old',require_reservation=True)
    assert not gateway.revoke_owner('old')
    gateway.reserve('robot','new')
    connection.controls.clear()
    assert stop()['skipped'] is True
    assert not connection.controls
    assert gateway.snapshot('robot')['reservation']=='new'


def test_delayed_idle_stop_cannot_target_new_motion(system):
    gateway,connection=system
    stop=gateway.prepare_stop('robot','idle stop')
    stream=gateway.execute('robot','new',action())
    assert next(stream).action.status=='running'
    assert stop()['skipped'] is True
    assert not connection.controls
    connection.calls[0].done.set()
    list(stream)


def test_observe_stop_finishes_before_idle_cleanup_revocation(system):
    gateway,connection=system
    gateway.reserve('robot','observe')
    stop=gateway.prepare_stop('robot','operator stop',reservation='observe',require_reservation=True)
    assert stop()['ok'] is True
    assert not gateway.revoke_owner('observe')
    assert len(connection.controls)==2  # operator stop + cleanup handoff
    assert gateway.snapshot('robot')['reservation'] is None


def test_missing_task_identity_does_not_fall_back_to_global_stop(system):
    gateway,connection=system
    gateway.reserve('robot','new')
    stop=gateway.prepare_stop('robot','retired task',reservation=None,require_reservation=True)
    assert stop()['skipped'] is True
    assert not connection.controls


def test_scoped_stop_accepts_same_root_after_chunk_boundary(system):
    gateway,connection=system
    gateway.reserve('robot','same')
    stop=gateway.prepare_stop('robot','stop',reservation='same',require_reservation=True)
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','same',action())))
        assert connection.started.wait(1)
        assert stop()['ok'] is True
        assert running.result(1)[-1].action.status=='succeeded'
    assert len(connection.controls)==1


def test_scoped_stop_sets_barrier_before_releasing_admission_lock(system):
    gateway,connection=system
    stop=gateway.prepare_stop('robot','idle stop')
    original=connection.motion.Control
    def control(request,timeout):
        with pytest.raises(ControlError,match='control_busy'):
            gateway.reserve('robot','new')
        return original(request,timeout)
    connection.motion.Control=control
    assert stop()['ok'] is True
    gateway.reserve('robot','new')


def test_terminal_event_releases_owner_before_stream_unwinds(system):
    gateway,connection=system
    stream=gateway.execute('robot','vla',action())
    assert next(stream).action.status=='running'
    assert gateway.snapshot('robot')['owner']=='vla'
    connection.calls[0].done.set()
    terminal=next(stream)
    assert terminal.action.status=='succeeded'
    # A new RTC submit may follow immediately after observing this terminal;
    # it must not race the generator's unwinding tail.
    assert gateway.snapshot('robot')['owner'] is None
    with pytest.raises(StopIteration): next(stream)


def test_stop_bypasses_action_stream_and_confirms_release(system):
    gateway,connection=system
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','vla',action())))
        assert connection.started.wait(1)
        response=gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()),timeout=1)
        assert response.WhichOneof('result')=='stopped'
        assert running.result(1)[-1].action.status == 'succeeded'
    assert gateway.snapshot('robot')=={'owner':None,'request_id':None,'stopping':False,'blocked':'',
        'reservation':None,'holder':None,'transferring':False,'reservation_revoked':False}


@pytest.mark.parametrize('privileged', [False, True])
def test_explicit_controller_stop_can_release_retired_root_after_reconnect(system, privileged):
    gateway,connection=system
    gateway.reserve('robot','old-task')
    connection.fail_stop=True
    assert gateway.revoke_owner('old-task')
    with pytest.raises(RuntimeError,match='device stop failed'):
        gateway.control('robot','controller',pb.ControlRequest(stop=pb.StopRequest()),privileged=privileged)
    assert gateway.snapshot('robot')['reservation']=='old-task'
    connection.fail_stop=False
    gateway.control('robot','controller',pb.ControlRequest(stop=pb.StopRequest()),privileged=privileged)
    if privileged:
        gateway.reserve('robot','next-task')
        assert gateway.snapshot('robot')['reservation']=='next-task'
    else:
        with pytest.raises(ControlError,match='control_reserved'):
            gateway.reserve('robot','next-task')


@pytest.mark.parametrize('delegated', [False, True])
def test_controller_stop_does_not_release_live_root_or_delegated_executor(system, delegated):
    gateway,connection=system
    gateway.reserve('robot','task')
    if delegated:
        gateway.handoff('robot','task','task','teleop')
        assert gateway.revoke_owner('task',release_delegated=False)
    gateway.control('robot','controller',pb.ControlRequest(stop=pb.StopRequest()),privileged=True)
    assert gateway.snapshot('robot')['reservation']=='task'
    with pytest.raises(ControlError,match='control_reserved'):
        gateway.reserve('robot','next-task')


@pytest.mark.parametrize('stop_fails', [False, True])
def test_inflight_controller_stop_reconciles_run_retired_during_stop(system, stop_fails):
    gateway, connection = system
    gateway.reserve('robot', 'ending-task')
    entered, resume = threading.Event(), threading.Event()
    stop = connection.motion.Control

    def delayed_stop(request, timeout):
        entered.set()
        assert resume.wait(2)
        return stop(request, timeout)

    connection.motion.Control = delayed_stop
    connection.fail_stop = stop_fails
    caller = gateway.prepare_stop('robot', 'run ended', reservation='ending-task',
                                  require_reservation=True)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(caller)
        try:
            assert entered.wait(1)
            assert gateway.revoke_owner('ending-task')['robot'].startswith('stop_in_progress')
            with pytest.raises(ControlError, match='control_busy'):
                gateway.reserve('robot', 'home')
        finally:
            resume.set()
        if stop_fails:
            with pytest.raises(RuntimeError, match='device stop failed'):
                pending.result(1)
        else:
            assert pending.result(1)['ok']
    assert len(connection.controls) == 1
    if stop_fails:
        assert gateway.snapshot('robot')['reservation'] == 'ending-task'
        with pytest.raises(ControlError) as blocked:
            gateway.reserve('robot', 'home')
        assert blocked.value.code == 'stop_unconfirmed'
    else:
        gateway.reserve('robot', 'home')
        assert gateway.snapshot('robot')['reservation'] == 'home'


def test_stream_loss_blocks_new_owner_until_successful_stop(system):
    gateway,connection=system;connection.drop=True
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','vla',action())))
        assert connection.started.wait(1);connection.calls[0].done.set()
        with pytest.raises(ControlError,match='missing_terminal_state'):running.result(1)
    with pytest.raises(ControlError,match='stream ended'):
        list(gateway.execute('robot','teleop',action('two')))
    connection.fail_stop=True
    with pytest.raises(RuntimeError,match='stop failed'):
        gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()),timeout=1)
    assert gateway.snapshot('robot')['blocked']
    connection.fail_stop=False
    gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()),timeout=1)
    assert not gateway.snapshot('robot')['blocked']


def test_fresh_platform_rejects_busy_runtime(system):
    gateway,connection=system;connection.busy=True
    with pytest.raises(ControlError,match='stop_unconfirmed'):
        list(gateway.execute('robot','vla',action()))
    assert not connection.calls
    assert gateway.snapshot('robot')['blocked']


def test_unregistered_endpoint_never_connects():
    def forbidden(address): raise AssertionError('connected to unregistered runtime')
    gateway=Gateway(lambda:[],connect=forbidden)
    with pytest.raises(ControlError,match='unregistered_device'):
        list(gateway.execute('elsewhere','owner',action()))
    gateway.close()


def test_rpc_proxy_routes_stop_separately_and_never_falls_back(system):
    import grpc
    from execution.ipc import Server
    from cerebellum_robot.platform_commands import Motion
    gateway,connection=system
    class Forbidden:
        def __getattr__(self,name): raise AssertionError('private device command')
    server=Server(gateway).start()
    proxy=Motion('robot',Forbidden())
    try:
        call=proxy.ExecuteAction(iter(action()))
        assert next(call).action.status=='running'
        other=Motion('robot',Forbidden())
        with pytest.raises(grpc.RpcError) as denied:
            next(other.ExecuteAction(iter(action('other'))))
        assert denied.value.code()==grpc.StatusCode.RESOURCE_EXHAUSTED
        response=other.Control(pb.ControlRequest(stop=pb.StopRequest()),timeout=2)
        assert response.WhichOneof('result')=='stopped'
        assert next(call).action.status == 'succeeded'
        with pytest.raises(StopIteration): next(call)
        assert not gateway.snapshot('robot')['blocked']
    finally: server.close()
    with pytest.raises(RuntimeError,match='closed'):
        proxy.ExecuteAction(iter(action('after-close')))


def test_explicit_motion_routing_uses_scoped_worker_identity(system):
    """Direct action callers can bind a credential without touching process env."""
    from execution.ipc import Server
    from cerebellum_robot.platform_commands import Motion
    gateway,connection=system
    class Forbidden:
        def __getattr__(self,name): raise AssertionError('private device command')
    server=Server(gateway).start()
    identity=server.worker_environment({'robot'})
    owner=identity['CEREBELLUM_COMMAND_OWNER']
    token=identity['CEREBELLUM_COMMAND_TOKEN']
    try:
        server.reserve_worker(owner)
        proxy=Motion('robot',Forbidden(),owner=owner,token=token,
                     command_endpoint=server.endpoints[0],
                     control_endpoint=server.endpoints[1])
        call=proxy.ExecuteAction(iter(action()))
        assert next(call).action.status=='running'
        response=proxy.Control(pb.ControlRequest(stop=pb.StopRequest()),timeout=2)
        assert response.WhichOneof('result')=='stopped'
        assert next(call).action.status=='succeeded'
        with pytest.raises(StopIteration): next(call)
        assert not gateway.snapshot('robot')['blocked']
    finally:
        server.revoke_worker(owner)
        server.close()


def test_worker_credentials_are_bound_to_owner_device_and_revocation(system):
    import grpc
    from execution.ipc import Server
    from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
    gateway,connection=system
    gateway.allowed=lambda:['robot','second']
    server=Server(gateway).start()
    channel=grpc.insecure_channel(server.endpoints[0]);stub=rpc.MotionStub(channel)
    identity=server.worker_environment(['robot'])
    token=identity['CEREBELLUM_COMMAND_TOKEN'];owner=identity['CEREBELLUM_COMMAND_OWNER']
    def submit(address,claim):
        return stub.ExecuteAction(iter(action()),metadata=(('x-platform-token',token),
            ('x-platform-device',address),('x-platform-owner',claim)))
    try:
        for address,claim in [('robot','forged-owner'),('second',owner)]:
            with pytest.raises(grpc.RpcError) as denied: next(submit(address,claim))
            assert denied.value.code()==grpc.StatusCode.PERMISSION_DENIED
        server.revoke_worker(owner)
        with pytest.raises(grpc.RpcError) as denied:next(submit('robot',owner))
        assert denied.value.code()==grpc.StatusCode.PERMISSION_DENIED
        assert not connection.calls
    finally:channel.close();server.close()


def test_cancel_callback_failure_releases_lease(system):
    gateway,connection=system
    def broken(_): raise RuntimeError('callback registration failed')
    with pytest.raises(RuntimeError,match='registration failed'):
        list(gateway.execute('robot','vla',action(),register_cancel=broken))
    assert gateway.snapshot('robot')['owner'] is None
    assert not connection.calls
    # Idle was not checked, so only a confirmed stop removes the safety barrier.
    assert gateway.snapshot('robot')['blocked']
    gateway.control('robot','controller',pb.ControlRequest(stop=pb.StopRequest()),privileged=True)
    assert not gateway.snapshot('robot')['blocked']


def test_cancel_before_dispatch_after_idle_check_does_not_leave_false_barrier(system):
    gateway,connection=system
    with pytest.raises(ControlError,match='execution_cancelled'):
        list(gateway.execute('robot','vla',action(),register_cancel=lambda _:False))
    assert gateway.snapshot('robot')['owner'] is None
    assert not gateway.snapshot('robot')['blocked']
    assert not connection.calls


def test_revoked_authenticated_stream_cannot_dispatch_late_first_packet(system):
    import grpc
    from execution.ipc import Server
    from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
    gateway,connection=system
    server=Server(gateway).start()
    channel=grpc.insecure_channel(server.endpoints[0]);stub=rpc.MotionStub(channel)
    identity=server.worker_environment(['robot'])
    owner=identity['CEREBELLUM_COMMAND_OWNER']
    metadata=[('x-platform-owner',owner),('x-platform-token',identity['CEREBELLUM_COMMAND_TOKEN']),
              ('x-platform-device','robot')]
    authenticated=threading.Event();release=threading.Event()
    original=gateway.execute
    def entered(*args,**kwargs):
        authenticated.set()  # Handler authenticated; execute still awaits first packet.
        yield from original(*args,**kwargs)
    gateway.execute=entered
    def packets():
        release.wait(2)
        yield from action('late')
    try:
        call=stub.ExecuteAction(packets(),metadata=metadata,timeout=3)
        assert authenticated.wait(1)
        server.revoke_worker(owner)
        release.set()
        with pytest.raises(grpc.RpcError) as error: next(call)
        assert error.value.code()==grpc.StatusCode.PERMISSION_DENIED
        assert not connection.calls
        assert gateway.snapshot('robot')['owner'] is None
    finally:
        release.set();channel.close();server.close()


def test_task_reservation_blocks_motion_during_inference_gap(system):
    gateway,connection=system
    gateway.reserve('robot','task-a')
    gateway.reserve('robot','task-a')
    with pytest.raises(ControlError,match='control_reserved'):
        list(gateway.execute('robot','task-b',action()))
    with pytest.raises(ControlError,match='control_reserved'):
        gateway.reserve('robot','task-b')
    assert not connection.calls and not connection.controls
    assert gateway.snapshot('robot')['holder']=='task-a'
    gateway.handoff('robot','task-a','task-a',None)
    gateway.reserve('robot','task-b')
    assert gateway.snapshot('robot')['holder']=='task-b'


def test_task_handoff_requires_old_stream_exit_and_confirmed_stop(system):
    gateway,connection=system
    gateway.reserve('robot','task')
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','task',action())))
        assert connection.started.wait(1)
        gateway.handoff('robot','task','task','teleop',timeout=2)
        assert running.result(2)[-1].action.status == 'succeeded'
    assert gateway.snapshot('robot')['holder']=='teleop'
    assert gateway.snapshot('robot')['reservation']=='task'
    with pytest.raises(ControlError,match='control_reserved'):
        list(gateway.execute('robot','task',action('late-model')))
    with pytest.raises(ControlError,match='owner_mismatch'):
        gateway.handoff('robot','task','task','another')
    gateway.handoff('robot','task','teleop','task')
    assert gateway.snapshot('robot')['holder']=='task'


def test_failed_handoff_retains_reservation_and_blocks_new_execution(system):
    gateway,connection=system
    gateway.reserve('robot','task');connection.fail_stop=True
    with pytest.raises(RuntimeError,match='stop failed'):
        gateway.handoff('robot','task','task','teleop')
    assert gateway.snapshot('robot')['holder']=='task'
    assert gateway.snapshot('robot')['blocked']
    assert not gateway.snapshot('robot')['transferring']
    with pytest.raises(ControlError): list(gateway.execute('robot','teleop',action()))
    assert not connection.calls
    connection.fail_stop=False
    gateway.handoff('robot','task','task',None)
    assert gateway.snapshot('robot')['reservation'] is None
    assert gateway.snapshot('robot')['blocked'] == ''
    gateway.reserve('robot', 'next-task')


def test_revoke_root_releases_manual_holder_only_after_confirmed_stop(system):
    gateway,connection=system
    gateway.reserve('robot','task')
    gateway.handoff('robot','task','task','teleop')
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','teleop',action())))
        assert connection.started.wait(1)
        assert gateway.revoke_owner('task')=={}
        assert running.result(1)[-1].action.status=='succeeded'
    assert gateway.snapshot('robot')['reservation'] is None
    gateway.reserve('robot','next-task')


def test_revoke_failed_stop_is_retryable_and_never_revives_holder(system):
    gateway,connection=system
    gateway.reserve('robot','task')
    connection.fail_stop=True
    assert 'robot' in gateway.revoke_owner('task')
    assert gateway.snapshot('robot')['reservation_revoked']
    connection.fail_stop=False
    # Even a successful emergency stop must not revive the revoked task.
    gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()))
    with pytest.raises(ControlError,match='owner_revoked'):
        list(gateway.execute('robot','task',action()))
    with pytest.raises(ControlError): gateway.reserve('robot','task')
    with pytest.raises(ControlError,match='owner_revoked'):
        gateway.handoff('robot','task','task','teleop')
    assert gateway.revoke_owner('task')=={}
    assert not gateway.snapshot('robot')['reservation_revoked']
    gateway.reserve('robot','next-task')


def test_revoke_during_handoff_cannot_install_new_holder(system):
    gateway,connection=system
    gateway.reserve('robot','task')
    stopped=threading.Event();release=threading.Event()
    original=connection.motion.Control
    def control(request,timeout):
        stopped.set()
        assert release.wait(2)
        return original(request,timeout)
    connection.motion.Control=control
    with ThreadPoolExecutor(1) as pool:
        transfer=pool.submit(gateway.handoff,'robot','task','task','teleop')
        assert stopped.wait(1)
        assert 'robot' in gateway.revoke_owner('task')
        release.set()
        with pytest.raises(ControlError,match='owner_revoked'): transfer.result(1)
    assert gateway.snapshot('robot')['holder']=='task'
    assert gateway.revoke_owner('task')=={}


def test_shutdown_stops_idle_reserved_device(system):
    gateway,connection=system
    gateway.reserve('robot','task')
    gateway.close()
    assert [r.WhichOneof('command') for r in connection.controls]==['stop']


def test_worker_revocation_retains_failed_release_for_retry(system):
    import grpc
    from execution.ipc import Server
    from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
    gateway,connection=system
    server=Server(gateway).start()
    identity=server.worker_environment(['robot'])
    owner=identity['CEREBELLUM_COMMAND_OWNER']
    gateway.reserve('robot',owner)
    channel=grpc.insecure_channel(server.endpoints[0])
    try:
        connection.fail_stop=True
        assert 'robot' in server.revoke_worker(owner)
        call=rpc.MotionStub(channel).ExecuteAction(iter(action()),metadata=(
            ('x-platform-token',identity['CEREBELLUM_COMMAND_TOKEN']),
            ('x-platform-owner',owner),('x-platform-device','robot')))
        with pytest.raises(grpc.RpcError) as denied: next(call)
        assert denied.value.code()==grpc.StatusCode.PERMISSION_DENIED
        assert not connection.calls
        connection.fail_stop=False
        assert server.revoke_worker(owner)=={}
        assert gateway.snapshot('robot')['reservation'] is None
    finally:
        channel.close();server.close()


@pytest.mark.parametrize('takeover',[False,True])
def test_platform_teleop_keeps_reservation_across_pause_and_rebase(system,monkeypatch,takeover):
    import server
    from unittest.mock import Mock
    gateway,connection=system
    if takeover: gateway.reserve('robot','model-task')
    config={'source':'robot','destination':'robot','same_runtime':True,'guiding':[]}
    sessions=[]
    def session(config):
        value=SimpleNamespace(config=config,source=SimpleNamespace(motion=SimpleNamespace()),
            destination=SimpleNamespace(motion=SimpleNamespace()),start=Mock(),stop=Mock())
        sessions.append(value)
        return value
    monkeypatch.setattr(server,'_command_service',SimpleNamespace(gateway=gateway,task_owner=lambda _: 'model-task' if takeover else None))
    monkeypatch.setattr(server,'_rap_teleop',None)
    monkeypatch.setattr(server,'_teleop_control',None)
    monkeypatch.setattr(server,'_rap_teleop_paused',False)
    monkeypatch.setattr(server,'_teleop_state',{'active':False})
    monkeypatch.setattr(server,'_rap_control_plan',lambda:config)
    monkeypatch.setattr(server,'_rap_teleop_status',lambda:{'ok':True})
    monkeypatch.setattr('cerebellum_robot.rap_control.Teleoperation',session)
    server._teleop_start('manual-task',takeover=takeover)
    owner=gateway.snapshot('robot')['holder']
    assert owner==sessions[0].destination.motion.owner
    server._rap_teleop_pause(True)
    with pytest.raises(ControlError,match='control_reserved'):
        list(gateway.execute('robot','late-vla',action()))
    server._rap_teleop_pause(False)
    assert sessions[1].destination.motion.owner==owner
    assert gateway.snapshot('robot')['holder']==owner
    connection.fail_stop=True
    assert not server._teleop_stop('operator stop')
    assert server._teleop_state['active']
    assert gateway.snapshot('robot')['blocked']
    connection.fail_stop=False
    assert server._teleop_stop('retry stop')
    assert not server._teleop_state['active']
    assert gateway.snapshot('robot')['reservation']==('model-task' if takeover else None)


def test_finished_teleop_retries_after_its_foreground_attempts_fail(monkeypatch):
    from unittest.mock import Mock
    import server

    stop = Mock(side_effect=[TimeoutError(), TimeoutError(), None])
    original = SimpleNamespace(stop=stop)
    callbacks = []
    monkeypatch.setattr(server, "_rap_teleop", original)
    monkeypatch.setattr(server, "_teleop_control", None)
    monkeypatch.setattr(server, "_teleop_state", {"active": True, "task_id": "ended-run"})
    monkeypatch.setattr(server.threading, "Thread", lambda *, target, args, **kwargs:
                        SimpleNamespace(start=lambda: callbacks.append((target, args))))
    monkeypatch.setattr(server.time, "sleep", lambda _: None)

    assert not server._teleop_stop("ended", task_id="ended-run", retry_release=True,
                                   retry_when_finished=True)
    assert server._teleop_state["active"]
    (callback, args), = callbacks
    callback(*args)
    assert not server._teleop_state["active"]
    assert stop.call_count == 3

    # Even an identical task ID cannot authorize a stale cleanup of a new session.
    replacement = SimpleNamespace(stop=Mock())
    monkeypatch.setattr(server, "_rap_teleop", replacement)
    monkeypatch.setattr(server, "_teleop_state", {"active": True, "task_id": "ended-run"})
    callback(*args)
    assert server._teleop_state["active"]
    replacement.stop.assert_not_called()


@pytest.mark.parametrize("rap_recovers", [True, False])
def test_run_end_teleop_retries_release_for_the_same_owner(system, monkeypatch, rap_recovers):
    from unittest.mock import Mock
    import server
    from execution.teleop import TeleopControl

    gateway, connection = system
    control = TeleopControl(gateway, "task-owner")
    gateway.reserve("robot", "task-owner")
    control.acquire({"robot"})
    assert gateway.revoke_owner("task-owner", release_delegated=False)
    session = SimpleNamespace(stop=Mock())
    monkeypatch.setattr(server, "_rap_teleop", session)
    monkeypatch.setattr(server, "_teleop_control", control)
    monkeypatch.setattr(server, "_rap_teleop_paused", False)
    monkeypatch.setattr(server, "_teleop_state", {"active": True, "task_id": "old-task"})

    connection.fail_stop = True

    def after_first_failure(_delay):
        assert server._teleop_state["active"]
        assert gateway.snapshot("robot")["holder"] == control.owner
        if rap_recovers:
            connection.fail_stop = False

    monkeypatch.setattr(server.time, "sleep", after_first_failure)
    assert server._teleop_stop("run ended", task_id="old-task", retry_release=True) == rap_recovers
    assert session.stop.call_count == 2
    assert server._teleop_state["active"] == (not rap_recovers)
    if rap_recovers:
        gateway.reserve("robot", "next-task")
    else:
        assert gateway.snapshot("robot")["holder"] == control.owner
        with pytest.raises(ControlError):
            gateway.reserve("robot", "next-task")


def test_teleop_multi_device_partial_reservation_failure_cleans_only_owned_device(system):
    from execution.teleop import TeleopControl
    gateway,connection=system
    gateway.allowed=lambda:['robot','second']
    gateway.reserve('second','another-task')
    session=SimpleNamespace(config={'source':'robot','destination':'second','guiding':['arm']},
        source=SimpleNamespace(motion=SimpleNamespace()),destination=SimpleNamespace(motion=SimpleNamespace()))
    control=TeleopControl(gateway)
    with pytest.raises(ControlError,match='control_reserved'):control.bind(session)
    assert gateway.snapshot('robot')['holder']==control.owner
    control.close()
    assert gateway.snapshot('robot')['reservation'] is None
    assert gateway.snapshot('second')['holder']=='another-task'


def test_follow_configuration_extends_only_current_worker_scope(system,monkeypatch,tmp_path):
    import json
    import grpc
    import server as platform
    from execution.ipc import Server
    from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
    gateway,connection=system
    gateway.allowed=lambda:['robot','follower','unrelated']
    server=Server(gateway).start()
    identity=server.worker_environment(['robot'],task_id='task')
    channel=grpc.insecure_channel(server.endpoints[0])
    def submit(address,name):
        return rpc.MotionStub(channel).ExecuteAction(iter(action(name)),metadata=(
            ('x-platform-token',identity['CEREBELLUM_COMMAND_TOKEN']),
            ('x-platform-owner',identity['CEREBELLUM_COMMAND_OWNER']),('x-platform-device',address)))
    monkeypatch.setattr(platform,'_command_service',server)
    monkeypatch.setattr(platform,'_run_file',lambda task,name:str(tmp_path/name))
    try:
        with pytest.raises(grpc.RpcError) as denied:next(submit('follower','before-config'))
        assert denied.value.code()==grpc.StatusCode.PERMISSION_DENIED
        config={'source':'robot','destination':'follower'}
        path=platform._write_follow_config('task',config)
        assert json.loads(open(path).read())==config
        call=submit('follower','after-config')
        assert next(call).action.status=='running'
        connection.calls[-1].done.set()
        assert list(call)[-1].action.status=='succeeded'
        with pytest.raises(grpc.RpcError) as denied:next(submit('unrelated','outside-pair'))
        assert denied.value.code()==grpc.StatusCode.PERMISSION_DENIED
        with pytest.raises(ValueError):
            platform._write_follow_config('task',{'source':'robot','destination':'not-registered'})
        assert json.loads(open(path).read())==config
        server.revoke_worker(identity['CEREBELLUM_COMMAND_OWNER'])
        assert 'task' not in server.tasks
        assert not server.allow_task_devices('task',['robot','follower'])
        with pytest.raises(grpc.RpcError) as denied:next(submit('follower','revoked'))
        assert denied.value.code()==grpc.StatusCode.PERMISSION_DENIED
    finally:channel.close();server.close()


def test_initial_paired_worker_scope_and_task_identity_uniqueness(system):
    from execution.ipc import Server
    gateway,_=system
    gateway.allowed=lambda:['robot','follower']
    server=Server(gateway)
    try:
        identity=server.worker_environment(['robot','follower'],task_id='paired')
        token=identity['CEREBELLUM_COMMAND_TOKEN']
        assert server.credentials[token][1]=={'robot','follower'}
        with pytest.raises(RuntimeError,match='active command identity'):
            server.worker_environment(['robot'],task_id='paired')
        assert len(server.credentials)==1
        server.revoke_worker(identity['CEREBELLUM_COMMAND_OWNER'])
        server.worker_environment(['robot'],task_id='paired')
    finally:server.close()


def test_teleop_borrows_task_reservation_and_returns_same_root(system):
    from execution.teleop import TeleopControl
    gateway,connection=system
    gateway.reserve('robot','model-task')
    session=SimpleNamespace(config={'source':'robot','destination':'robot','same_runtime':True},
        source=SimpleNamespace(motion=SimpleNamespace()),destination=SimpleNamespace(motion=SimpleNamespace()))
    control=TeleopControl(gateway,'model-task')
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','model-task',action())))
        assert connection.started.wait(1)
        control.bind(session)
        assert running.result(1)[-1].action.status == 'succeeded'
    assert gateway.snapshot('robot')['reservation']=='model-task'
    assert gateway.snapshot('robot')['holder']==control.owner
    with pytest.raises(ControlError,match='control_reserved'):
        list(gateway.execute('robot','model-task',action('late-model')))
    control.bind(session)  # pause/rebase doesn't transfer the reservation again
    connection.fail_stop=True
    with pytest.raises(RuntimeError,match='release unconfirmed'):control.close()
    assert gateway.snapshot('robot')['holder']==control.owner
    connection.fail_stop=False
    control.close()
    assert gateway.snapshot('robot')['holder']=='model-task'
    assert gateway.snapshot('robot')['reservation']=='model-task'


def test_teleop_return_does_not_restore_revoked_root_or_stop_next_task(system):
    from execution.teleop import TeleopControl
    gateway,connection=system
    session=SimpleNamespace(config={'source':'robot','destination':'robot','same_runtime':True},
        source=SimpleNamespace(motion=SimpleNamespace()),destination=SimpleNamespace(motion=SimpleNamespace()))
    for failed_stop in (False,True):
        gateway.reserve('robot','model-task')
        control=TeleopControl(gateway,'model-task');control.bind(session)
        connection.fail_stop=failed_stop
        gateway.revoke_owner('model-task')
        connection.fail_stop=False
        if not failed_stop:
            gateway.reserve('robot','next-task')
            before=len(connection.controls)
            control.close()
            assert len(connection.controls)==before
            assert gateway.snapshot('robot')['holder']=='next-task'
            gateway.revoke_owner('next-task')
        else:
            control.close()
            assert gateway.snapshot('robot')['reservation'] is None


def test_worker_reservation_holds_inference_gap_and_reserves_new_follow_device(system):
    from execution.ipc import Server
    gateway,connection=system
    gateway.allowed=lambda:['robot','follower']
    server=Server(gateway)
    identity=server.worker_environment(['robot'],task_id='task')
    owner=identity['CEREBELLUM_COMMAND_OWNER']
    try:
        server.reserve_worker(owner)
        with pytest.raises(ControlError,match='control_reserved'):
            list(gateway.execute('robot','another-task',action()))
        server.allow_task_devices('task',['robot','follower'])
        assert gateway.snapshot('follower')['holder']==owner
        assert server.revoke_worker(owner)=={}
        assert gateway.snapshot('robot')['reservation'] is None
        assert gateway.snapshot('follower')['reservation'] is None
    finally:server.close()


def test_scoped_concurrent_cleanup_keeps_retry_credential_until_stop_finishes(system):
    """Two finalizers must not delete the owner before the winning stop exits."""
    from execution.ipc import Server
    gateway, connection = system
    original_stop = gateway._stop
    entered = threading.Event()
    release = threading.Event()

    def slow_stop(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original_stop(*args, **kwargs)

    gateway._stop = slow_stop
    server = Server(gateway)
    owner = server.worker_environment(['robot'], task_id='task')['CEREBELLUM_COMMAND_OWNER']
    token = server.reserve_worker(owner, with_tokens=True)['robot']
    failures = []

    def finalizer():
        failures.append(server.revoke_worker(owner, reservation_token=token))

    thread = threading.Thread(target=finalizer)
    thread.start()
    assert entered.wait(2)
    second = server.revoke_worker(owner, reservation_token=token)
    assert second['stop_in_progress']
    assert server.task_owner('task') is None
    before = len(connection.controls)  # the second finalizer must not add another stop
    release.set()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert failures == [{}]
    assert len(connection.controls) == before + 1
    assert gateway.snapshot('robot')['reservation'] is None
    assert server.task_owner('task') is None
    server.close()


def test_scoped_cleanup_cannot_claim_newer_reservation_terminal(system):
    from execution.ipc import Server
    gateway, connection = system
    server = Server(gateway)
    first = server.worker_environment(['robot'], task_id='first')['CEREBELLUM_COMMAND_OWNER']
    token = server.reserve_worker(first, with_tokens=True)['robot']
    assert server.revoke_worker(first, reservation_token=token) == {}
    second = server.worker_environment(['robot'], task_id='second')['CEREBELLUM_COMMAND_OWNER']
    gateway.reserve('robot', second)
    assert server.revoke_worker(first, reservation_token=token) == {}
    assert gateway.snapshot('robot')['reservation'] == second
    gateway.revoke_owner(second)
    server.close()


def test_group_reservation_conflict_rolls_back_before_worker_dispatch(system):
    from execution.ipc import Server
    gateway,connection=system
    gateway.allowed=lambda:['robot','second']
    gateway.reserve('second','existing-task')
    server=Server(gateway)
    identity=server.worker_environment(['robot','second'],task_id='task')
    try:
        with pytest.raises(ControlError,match='control_reserved'):
            server.reserve_worker(identity['CEREBELLUM_COMMAND_OWNER'])
        assert gateway.snapshot('robot')['reservation'] is None
        assert gateway.snapshot('second')['holder']=='existing-task'
        assert not connection.calls and not connection.controls
        assert not server.credentials and server.task_owner('task') is None
    finally:server.close()


def test_task_revocation_keeps_delegated_executor_blocked_until_it_exits(system):
    from execution.ipc import Server
    from execution.ownership import ControlReservation
    gateway,connection=system
    server=Server(gateway)
    identity=server.worker_environment(['robot'],task_id='task')
    owner=identity['CEREBELLUM_COMMAND_OWNER']
    try:
        server.reserve_worker(owner)
        replay=ControlReservation(gateway,owner,owner='replay')
        replay.acquire(['robot'])
        assert 'robot' in server.revoke_worker(owner)
        assert gateway.snapshot('robot')['reservation_revoked']
        for late_owner in ('replay',owner,'next-task'):
            with pytest.raises(ControlError):list(gateway.execute('robot',late_owner,action()))
        with pytest.raises(ControlError):gateway.reserve('robot','next-task')
        # Outer executor has joined; only now may it acknowledge release.
        replay.close()
        gateway.reserve('robot','next-task')
        assert gateway.snapshot('robot')['holder']=='next-task'
    finally:server.close()


@pytest.mark.parametrize('command',['pause','resume'])
def test_revoked_task_cannot_be_resumed_even_by_parent_controller(system,command):
    gateway,connection=system
    gateway.reserve('robot','task')
    connection.fail_stop=True
    assert gateway.revoke_owner('task')
    before=len(connection.controls)
    with pytest.raises(ControlError,match='owner_revoked'):
        gateway.control('robot','controller',pb.ControlRequest(**{
            command:pb.ActionQuery(request_id='old-action')}),privileged=True)
    assert len(connection.controls)==before
    connection.fail_stop=False
    gateway.revoke_owner('task')


class GatedCall:
    """ExecuteAction stream whose terminal event is held independently.

    The real runtime answers Control(stop) only after backend cleanup, while
    the terminal ActionEvent remains queued on the feedback stream.
    """

    def __init__(self,device,requests):
        self.device=device;self.requests=requests;self.cancelled=False
    def __iter__(self):
        self.first=next(self.requests)
        self.device.busy=True;self.device.started.set()
        yield pb.ActionEvent(type='accepted',action=pb.ActionStatus(
            request_id=self.first.request_id,action_id='action-'+self.first.request_id,status='running'))
        self.device.terminal_waiting.set()
        self.device.terminal_gate.wait(5)
        if self.cancelled: raise RuntimeError('stream cancelled')
        if self.device.drop_terminal: return
        self.device.busy=False;self.device.terminal_sent.set()
        yield pb.ActionEvent(type='completed',action=pb.ActionStatus(
            request_id=self.first.request_id,action_id='action-'+self.first.request_id,status='succeeded'))
    def cancel(self):
        self.cancelled=True;self.device.terminal_gate.set()


class GatedConnection:
    def __init__(self):
        self.busy=False;self.fail_stop=False;self.drop_terminal=False
        self.started=threading.Event();self.terminal_waiting=threading.Event()
        self.terminal_gate=threading.Event();self.terminal_sent=threading.Event()
        self.early_idle_done=threading.Event()
        self.idle_calls=[];self.fail_idle_at=set();self.calls=[];self.controls=[]
        self.motion=SimpleNamespace(ExecuteAction=self.execute,Control=self.control)
    def execute(self,requests):
        call=GatedCall(self,requests);self.calls.append(call);return call
    def idle(self,timeout):
        self.idle_calls.append(time.monotonic())
        call_number=len(self.idle_calls)
        try:
            if call_number in self.fail_idle_at or self.busy:
                raise ControlError('stop_unconfirmed','runtime remains busy')
        finally:
            # Call 1 is execute's preflight; call 2 is _stop's early check.
            if call_number==2: self.early_idle_done.set()
    def control(self,request,timeout):
        self.controls.append(request)
        if request.WhichOneof('command')=='stop':
            if self.fail_stop: raise RuntimeError('device stop failed')
            self.busy=False
            # Deliberately leave terminal_gate closed: delivery of the terminal
            # event is independent of the successful StopResponse.
            return pb.ControlResponse(stopped=Empty())
        # Cleanup cancel must not fabricate a terminal status in these tests.
        return pb.ControlResponse(action=pb.ActionStatus(status='running'))
    def close(self):pass


@pytest.fixture
def gated_system():
    connection=GatedConnection();gateway=Gateway(lambda:['robot'],connect=lambda _:connection)
    yield gateway,connection
    connection.terminal_gate.set()
    gateway.close()


def _run_control(gateway,result,errors,timeout=2):
    try:
        result.update(gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()),timeout=timeout))
    except BaseException as exc:
        errors.append(exc)


def _run_stop(stop,result,errors):
    try:
        result.update(stop())
    except BaseException as exc:
        errors.append(exc)


def _consume(stream,events,errors):
    try: events.extend(stream)
    except BaseException as exc: errors.append(exc)


def test_stop_checks_idle_while_terminal_stream_is_blocked(gated_system):
    gateway,connection=gated_system
    events=[];stream_errors=[]
    consumer=threading.Thread(target=_consume,args=(gateway.execute('robot','vla',action()),events,stream_errors),daemon=True)
    consumer.start()
    assert connection.started.wait(1)
    assert connection.terminal_waiting.wait(1)
    assert len(connection.idle_calls)==1  # execute preflight only
    stop=gateway.prepare_stop('robot','operator stop')
    result={};errors=[]
    worker=threading.Thread(target=_run_stop,args=(stop,result,errors),daemon=True)
    worker.start()
    # The idle check completes while the terminal event is still withheld.
    assert connection.early_idle_done.wait(1)
    assert not connection.terminal_sent.is_set()
    assert not connection.terminal_gate.is_set()
    assert worker.is_alive() and not errors
    # Admission stays closed on the idle proof alone.
    assert gateway.snapshot('robot')['stopping'] is True
    with pytest.raises(ControlError,match='control_busy'):
        gateway.reserve('robot','new')
    with pytest.raises(ControlError,match='control_busy'):
        list(gateway.execute('robot','new',action('new')))
    connection.terminal_gate.set()
    worker.join(2);consumer.join(2)
    assert not worker.is_alive() and not consumer.is_alive()
    assert not errors and not stream_errors
    assert events[-1].action.status=='succeeded'
    assert result['ok'] is True
    phases=result['phases_ms']
    assert phases['runtime_idle_check']>=0
    assert phases['terminal_stream_wait']>=0
    assert phases['terminal_proof_total']>=phases['terminal_stream_wait']
    assert gateway.snapshot('robot')['stopping'] is False
    assert gateway.snapshot('robot')['blocked']==''
    gateway.reserve('robot','new')


def test_stop_keeps_failure_recorded_after_early_idle(gated_system):
    gateway,connection=gated_system
    events=[];stream_errors=[]
    consumer=threading.Thread(target=_consume,args=(gateway.execute('robot','vla',action()),events,stream_errors),daemon=True)
    consumer.start()
    assert connection.started.wait(1)
    assert connection.terminal_waiting.wait(1)
    # _stop's early idle succeeds; the feedback thread's post-terminal idle
    # then fails and must not be erased by that earlier proof.
    connection.fail_idle_at={3}
    result={};errors=[]
    worker=threading.Thread(target=_run_control,args=(gateway,result,errors),daemon=True)
    worker.start()
    assert connection.early_idle_done.wait(1)
    connection.terminal_gate.set()
    worker.join(2);consumer.join(2)
    assert not worker.is_alive() and not consumer.is_alive()
    assert result=={}
    assert len(errors)==1 and isinstance(errors[0],ControlError)
    assert 'runtime idle was not confirmed' in str(errors[0])
    assert stream_errors and isinstance(stream_errors[0],ControlError)
    blocked=gateway.snapshot('robot')['blocked']
    assert 'runtime idle was not confirmed' in blocked


def test_stop_stream_loss_keeps_barrier_after_idle_proof(gated_system):
    gateway,connection=gated_system
    events=[];stream_errors=[]
    consumer=threading.Thread(target=_consume,args=(gateway.execute('robot','vla',action()),events,stream_errors),daemon=True)
    consumer.start()
    assert connection.started.wait(1)
    assert connection.terminal_waiting.wait(1)
    # The stream disappears without a terminal while the stop is in flight.
    # The stop's successful idle must not clear the missing-terminal barrier.
    connection.drop_terminal=True
    result={};errors=[]
    worker=threading.Thread(target=_run_control,args=(gateway,result,errors),daemon=True)
    worker.start()
    assert connection.early_idle_done.wait(1)
    connection.terminal_gate.set()
    worker.join(2);consumer.join(2)
    assert not worker.is_alive() and not consumer.is_alive()
    assert result=={}
    assert len(errors)==1 and isinstance(errors[0],ControlError)
    assert 'stream ended without confirmed stop' in str(errors[0])
    assert gateway.snapshot('robot')['blocked']=='stream ended without confirmed stop'


def test_stop_early_idle_error_keeps_barrier_without_retry(gated_system):
    gateway,connection=gated_system
    events=[];stream_errors=[]
    consumer=threading.Thread(target=_consume,args=(gateway.execute('robot','vla',action()),events,stream_errors),daemon=True)
    consumer.start()
    assert connection.started.wait(1)
    assert connection.terminal_waiting.wait(1)
    connection.fail_idle_at={2}
    with pytest.raises(ControlError,match='runtime remains busy'):
        gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()),timeout=1)
    # One early check only; a busy/error idle must fail closed, not retry and
    # not start waiting for the terminal stream.
    assert len(connection.idle_calls)==2
    assert len(connection.controls)==1
    assert gateway.snapshot('robot')['stopping'] is False
    assert gateway.snapshot('robot')['blocked']
    time.sleep(0.05)
    assert len(connection.idle_calls)==2
    connection.terminal_gate.set()
    consumer.join(2)
    assert not consumer.is_alive() and not stream_errors
    assert events[-1].action.status=='succeeded'
    assert gateway.snapshot('robot')['blocked']


def test_stop_terminal_timeout_keeps_barrier_after_idle_proof(gated_system):
    gateway,connection=gated_system
    events=[];stream_errors=[]
    consumer=threading.Thread(target=_consume,args=(gateway.execute('robot','vla',action()),events,stream_errors),daemon=True)
    consumer.start()
    assert connection.started.wait(1)
    assert connection.terminal_waiting.wait(1)
    with pytest.raises(ControlError,match='previous command stream has not exited'):
        gateway.control('robot','operator',pb.ControlRequest(stop=pb.StopRequest()),timeout=.2)
    assert connection.early_idle_done.is_set()
    assert gateway.snapshot('robot')['stopping'] is False
    assert gateway.snapshot('robot')['blocked']
    connection.terminal_gate.set()
    consumer.join(2)
    assert not consumer.is_alive() and not stream_errors
    assert events[-1].action.status=='succeeded'
    # A later terminal arrival does not erase the timeout barrier.
    assert gateway.snapshot('robot')['blocked']


def test_delayed_scoped_stop_cannot_stop_new_execution_owner(system):
    gateway,connection=system
    gateway.reserve('robot','old')
    stop=gateway.prepare_stop('robot','old stop',reservation='old',require_reservation=True)
    gateway.handoff('robot','old','old',None)
    gateway.reserve('robot','new')
    stream=gateway.execute('robot','new',action('new'))
    assert next(stream).action.status=='running'
    controls=len(connection.controls)
    result=stop()
    assert result['skipped'] is True and result['error']=='stop_scope_expired'
    assert len(connection.controls)==controls
    assert gateway.snapshot('robot')['owner']=='new'
    connection.calls[-1].done.set()
    assert list(stream)[-1].action.status=='succeeded'


def test_rtc_first_chunk_logs_platform_idle_and_stream_startup(gated_system, caplog):
    gateway, connection = gated_system
    connection.terminal_gate.set()
    packet = pb.ActionInput(
        request_id='rtc-one', sequence=1,
        chunk=pb.ActionChunk(stream_id='stream-one'))
    with caplog.at_level(logging.INFO, logger='xr.gateway'):
        events = list(gateway.execute('robot', 'vla', [packet]))
    assert events[-1].type == 'completed'
    # One admission stream and the original preflight + post-terminal idle
    # checks; attribution adds no RPC.
    assert len(connection.calls) == 1
    assert len(connection.idle_calls) == 2
    records = [record for record in caplog.records
               if record.name == 'xr.gateway'
               and 'rtc_gateway_start' in record.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert 'request_id=rtc-one' in message
    assert 'stream_id=stream-one' in message
    assert 'idle_ms=' in message
    assert 'open_ms=' in message
    assert 'first_event_ms=' in message
    assert 'first_event_type=accepted' in message


def test_serial_action_does_not_emit_rtc_start_attribution(system, caplog):
    gateway, connection = system
    with caplog.at_level(logging.INFO, logger='xr.gateway'):
        list(gateway.execute('robot', 'vla', action()))
    assert not [record for record in caplog.records
                if record.name == 'xr.gateway'
                and 'rtc_gateway_start' in record.getMessage()]


def test_terminal_release_uses_current_generation_without_stop(system):
    gateway,connection=system
    token=gateway.reserve('robot','vla')
    stream=gateway.execute('robot','vla',action())
    assert next(stream).action.status=='running'
    connection.calls[0].done.set()
    assert next(stream).action.status=='succeeded'
    with pytest.raises(StopIteration): next(stream)
    assert gateway.revoke_owner('vla',reservation_token={'robot':token})=={}
    assert connection.controls==[]
    assert gateway.snapshot('robot')['reservation'] is None


def test_stale_release_token_cannot_touch_same_owner_new_lease(system):
    gateway,connection=system
    old=gateway.reserve('robot','vla')
    new=gateway.reserve('robot','vla')
    assert old!=new
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','vla',action())))
        assert connection.started.wait(1)
        assert gateway.revoke_owner('vla',reservation_token={'robot':old})=={}
        assert connection.controls==[]
        assert gateway.snapshot('robot')['owner']=='vla'
        connection.calls[0].done.set()
        assert running.result(1)[-1].action.status=='succeeded'
    assert gateway.revoke_owner('vla',reservation_token={'robot':new})=={}
    assert connection.controls==[]
    assert gateway.snapshot('robot')['reservation'] is None


def test_active_release_still_stops_once(system):
    gateway,connection=system
    token=gateway.reserve('robot','vla')
    with ThreadPoolExecutor(1) as pool:
        running=pool.submit(lambda:list(gateway.execute('robot','vla',action())))
        assert connection.started.wait(1)
        assert gateway.revoke_owner('vla',reservation_token={'robot':token})=={}
        assert running.result(1)[-1].action.status=='succeeded'
    assert len(connection.controls)==1
    assert gateway.snapshot('robot')['reservation'] is None


def test_stale_scoped_worker_revoke_leaves_new_credentials_and_lease(system):
    import grpc
    from execution.ipc import Server
    from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
    gateway,connection=system
    server=Server(gateway).start()
    channel=grpc.insecure_channel(server.endpoints[0])
    try:
        identity=server.worker_environment(['robot'],task_id='task-scoped')
        owner=identity['CEREBELLUM_COMMAND_OWNER']
        credential=identity['CEREBELLUM_COMMAND_TOKEN']
        old=server.reserve_worker(owner,with_tokens=True)
        new=server.reserve_worker(owner,with_tokens=True)
        assert old!=new
        call=rpc.MotionStub(channel).ExecuteAction(iter(action()),metadata=(
            ('x-platform-token',credential),('x-platform-owner',owner),
            ('x-platform-device','robot')))
        with ThreadPoolExecutor(1) as pool:
            running=pool.submit(lambda:list(call))
            assert connection.started.wait(1)
            # Stale old generation must not revoke new credentials/tasks or stop
            # the new active lease.
            assert server.revoke_worker(owner,reservation_token=old)=={}
            assert owner in server.reserved_workers
            assert server.tasks.get('task-scoped')==owner
            assert credential in server.credentials
            assert gateway.snapshot('robot')['owner']==owner
            assert connection.controls==[]
            connection.calls[0].done.set()
            assert running.result(1)[-1].action.status=='succeeded'
        # The current generation still releases normally, with no extra stop.
        assert server.revoke_worker(owner,reservation_token=new)=={}
        assert owner not in server.reserved_workers
        assert 'task-scoped' not in server.tasks
        assert credential not in server.credentials
        assert gateway.snapshot('robot')['reservation'] is None
        assert connection.controls==[]
    finally:
        channel.close();server.close()


def test_expanded_scope_stale_token_is_noop_and_legacy_teardown_releases_both():
    import grpc
    from execution.ipc import Server
    from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
    connections={'robot':Connection(),'second':Connection()}
    gateway=Gateway(lambda:['robot','second'],
                    connect=lambda address:connections[address])
    server=Server(gateway).start()
    channel=grpc.insecure_channel(server.endpoints[0])
    try:
        identity=server.worker_environment(['robot'],task_id='task-expand')
        owner=identity['CEREBELLUM_COMMAND_OWNER']
        credential=identity['CEREBELLUM_COMMAND_TOKEN']
        old=server.reserve_worker(owner,with_tokens=True)
        call=rpc.MotionStub(channel).ExecuteAction(iter(action()),metadata=(
            ('x-platform-token',credential),('x-platform-owner',owner),
            ('x-platform-device','robot')))
        with ThreadPoolExecutor(1) as pool:
            running=pool.submit(lambda:list(call))
            assert connections['robot'].started.wait(1)
            assert server.allow_task_devices('task-expand',['second']) is True
            assert gateway.snapshot('second')['reservation']==owner
            connections['robot'].calls[0].done.set()
            assert running.result(1)[-1].action.status=='succeeded'
        # The old A-only token no longer exactly covers A+B.  It must be a
        # complete no-op, including for A.
        assert server.revoke_worker(owner,reservation_token=old)=={}
        assert owner in server.reserved_workers
        assert server.tasks.get('task-expand')==owner
        assert credential in server.credentials
        assert gateway.snapshot('robot')['reservation']==owner
        assert gateway.snapshot('second')['reservation']==owner
        assert connections['robot'].controls==[]
        assert connections['second'].controls==[]
        # Explicit legacy task teardown releases the whole expanded scope.
        assert server.revoke_worker(owner)=={}
        assert owner not in server.reserved_workers
        assert 'task-expand' not in server.tasks
        assert credential not in server.credentials
        assert gateway.snapshot('robot')['reservation'] is None
        assert gateway.snapshot('second')['reservation'] is None
    finally:
        channel.close();server.close()


def test_teleop_handoff_keeps_owner_until_explicit_stop_clears_the_barrier(system):
    gateway, connection = system
    gateway.reserve('robot', 'model')
    gateway.handoff('robot', 'model', 'model', 'teleop')
    connection.drop = True
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(lambda: list(gateway.execute('robot', 'teleop', action())))
        assert connection.started.wait(1)
        connection.calls[-1].done.set()
        with pytest.raises(ControlError, match='missing_terminal_state'):
            running.result(1)
    prior_controls = list(connection.controls)

    with pytest.raises(ControlError, match='stream ended without confirmed stop'):
        gateway.handoff('robot', 'model', 'teleop', 'model')
    assert gateway.snapshot('robot')['holder'] == 'teleop'
    assert connection.controls == prior_controls

    gateway.control('robot', 'operator', pb.ControlRequest(stop=pb.StopRequest()), privileged=True)
    gateway.handoff('robot', 'model', 'teleop', 'model')
    assert gateway.snapshot('robot')['holder'] == 'model'
    assert not gateway.snapshot('robot')['blocked']



@pytest.mark.parametrize("stop_confirms_idle", [False, True])
def test_cancel_takeover_rechecks_lost_terminal_before_returning_to_model(
        system, monkeypatch, stop_confirms_idle):
    from unittest.mock import Mock
    import server
    from execution.teleop import TeleopControl

    gateway, connection = system
    gateway.reserve("robot", "model")
    control = TeleopControl(gateway, "model")
    control.acquire({"robot"})
    connection.drop = True
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(lambda: list(gateway.execute("robot", control.owner, action())))
        assert connection.started.wait(1)
        connection.calls[-1].done.set()
        with pytest.raises(ControlError, match="missing_terminal_state"):
            running.result(1)
    assert gateway.snapshot("robot")["blocked"] == "stream ended without confirmed stop"

    stop = Mock()
    monkeypatch.setattr(server, "_rap_teleop", SimpleNamespace(stop=stop))
    monkeypatch.setattr(server, "_teleop_control", control)
    monkeypatch.setattr(server, "_rap_teleop_paused", False)
    monkeypatch.setattr(server, "_teleop_state", {"active": True, "task_id": "active-run"})
    connection.controls.clear()
    original_idle = connection.idle

    def idle(timeout):
        if not stop_confirms_idle:
            raise ControlError("stop_unconfirmed", "runtime remains busy")
        return original_idle(timeout)

    connection.idle = idle
    assert server._teleop_stop("cancel takeover", task_id="active-run",
                               retry_release=True) == stop_confirms_idle
    assert all(call.WhichOneof("command") == "stop" for call in connection.controls)
    assert len(connection.controls) == (1 if stop_confirms_idle else 2)
    snapshot = gateway.snapshot("robot")
    assert snapshot["reservation"] == "model"
    if stop_confirms_idle:
        assert snapshot["holder"] == "model"
        assert not snapshot["blocked"]
        assert not server._teleop_state["active"]
    else:
        assert snapshot["holder"] == control.owner
        assert snapshot["blocked"]
        assert server._teleop_state["active"]
        with pytest.raises(ControlError):
            list(gateway.execute("robot", "model", action("too-early")))



@pytest.mark.parametrize(("finished_request", "needs_stop"), [
    ("teleop-current", False),
    ("teleop-other", True),
])
def test_teleop_return_reuses_only_the_exact_terminal_and_idle_proof(
        system, finished_request, needs_stop):
    from execution.teleop import TeleopControl

    gateway, connection = system
    gateway.reserve("robot", "model")
    control = TeleopControl(gateway, "model")
    transport = SimpleNamespace(motion=SimpleNamespace())
    control.bind(SimpleNamespace(
        config={"source": "robot", "destination": "robot", "same_runtime": True},
        source=transport, destination=transport, request_id="teleop-current"))

    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(lambda: list(gateway.execute(
            "robot", control.owner, action(finished_request))))
        assert connection.started.wait(1)
        connection.calls[-1].done.set()
        assert running.result(1)[-1].action.status == "succeeded"
    connection.controls.clear()

    control.close()

    assert [r.WhichOneof("command") for r in connection.controls] == (["stop"] if needs_stop else [])
    assert gateway.snapshot("robot")["holder"] == "model"
    assert gateway.devices["robot"].release_proof is None
