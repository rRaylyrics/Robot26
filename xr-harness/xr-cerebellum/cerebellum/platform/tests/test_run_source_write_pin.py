"""Real loopback RAP + command IPC: admitted sources cannot silently rebind."""
import copy
from concurrent.futures import ThreadPoolExecutor

import grpc
import pytest
from google.protobuf.json_format import ParseDict

from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3, rap_pb2_grpc as v3rpc
from execution.gateway import Gateway
from execution.ipc import Server


class Runtime(v3rpc.RAPServicer):
    def __init__(self):
        self.description = ParseDict({
            'protocol_version': '3', 'runtime_id': 'original',
            'devices': [{'instance_id': 'arm1', 'type': 'arm'},
                        {'instance_id': 'environment', 'type': 'environment'}],
            'capabilities': [{'instance_id': 'arm1', 'capability': 'move',
                              'binding_digest': 'original-binding',
                              'definition': {'kind': 'action'}},
                             {'instance_id': 'environment', 'capability': 'reset',
                              'binding_digest': 'original-reset-binding',
                              'definition': {'kind': 'management', 'access': 'write'}}]},
            v3.Description())
        self.writes = []
        self.description.status.healthy = True

    def Describe(self, request, context):
        return copy.deepcopy(self.description)

    def Write(self, requests, context):
        for request in requests:
            self.writes.append(request)
            operation = v3.OperationStatus(
                request_id=request.request_id, operation_id='op', status='succeeded')
            if request.targets[0].capability == 'reset':
                operation.result.update({'episode_id': 'new-episode'})
            yield v3.WriteEvent(type='completed', operation=operation)


@pytest.fixture
def system(request):
    runtime = Runtime()
    pool = ThreadPoolExecutor(4)
    endpoint = grpc.server(pool)
    v3rpc.add_RAPServicer_to_server(runtime, endpoint)
    address = f'127.0.0.1:{endpoint.add_insecure_port("127.0.0.1:0")}'
    endpoint.start()
    gateway = Gateway(lambda: [address])
    reset_events = []
    gateway.on_reset_begin = lambda target: reset_events.append(('begin', target))
    gateway.on_reset_end = lambda target, confirmed: reset_events.append(('end', target, confirmed))
    service = Server(gateway).start()
    source = {'pin': {'runtime_id': 'original', 'rap_addr': address}, 'bindings': [
        {'instance_id': 'arm1', 'capability': 'move', 'binding_digest': 'original-binding'},
        {'instance_id': 'environment', 'capability': 'reset',
         'binding_digest': 'original-reset-binding'}]}
    if getattr(request, 'param', None) == 'projected':
        from google.protobuf.json_format import MessageToDict
        from data_sources.run_source import RunSource
        native = MessageToDict(runtime.description, preserving_proto_field_name=True)
        projected = copy.deepcopy(native['capabilities'])
        for cap in projected:
            cap.pop('binding_digest', None)
        source = RunSource.capture(task_id='task', machine_id='desktop',
            motion_addr=address, media_stream_base='', profile={'descriptor': {
                'rpc_service': 'rap.v3.RAP', 'runtime_id': 'original',
                'rap_capabilities': projected, 'native_view': native}}).operation_record()
    identity = service.worker_environment([address], task_id='task', expected_sources={address: source})
    service.reserve_worker(identity['CEREBELLUM_COMMAND_OWNER'])
    channel = grpc.insecure_channel(service.endpoints[0])
    env_channel = grpc.insecure_channel(service.endpoints[2])
    metadata = [('x-platform-device', address), ('x-platform-owner', identity['CEREBELLUM_COMMAND_OWNER']),
                ('x-platform-token', identity['CEREBELLUM_COMMAND_TOKEN'])]
    yield (runtime, service, rpc.MotionStub(channel), metadata, address, source,
           identity, rpc.EnvStub(env_channel), reset_events)
    env_channel.close()
    channel.close()
    service.close()
    endpoint.stop(0).wait(3)
    pool.shutdown()


def action(instance='arm1'):
    return pb.ActionInput(request_id='req', sequence=1, targets=[
        pb.ActionTarget(instance_id=instance, capability='move')])


def test_admitted_binding_reaches_native_write_and_cannot_be_mutated_by_caller(system):
    runtime, service, stub, metadata, address, source, identity, _ = system[:-1]
    source['pin']['runtime_id'] = 'mutated-outside'
    source['bindings'][0]['binding_digest'] = 'mutated-outside'
    events = list(stub.ExecuteAction(iter([action()]), metadata=metadata, timeout=3))
    assert events[-1].action.status == 'succeeded'
    assert runtime.writes[0].targets[0].expected_binding_digest == 'original-binding'
    service.revoke_worker(identity['CEREBELLUM_COMMAND_OWNER'])
    assert identity['CEREBELLUM_COMMAND_OWNER'] not in service.expected_sources


@pytest.mark.parametrize('system', ['projected'], indirect=True)
def test_projected_desktop_admission_pins_original_native_bindings_through_gateway(system):
    runtime, service, stub, metadata, address, record, identity, _ = system[:-1]
    assert {'instance_id': 'arm1', 'capability': 'move',
            'binding_digest': 'original-binding'} in record['bindings']
    events = list(stub.ExecuteAction(iter([action()]), metadata=metadata, timeout=3))
    assert events[-1].action.status == 'succeeded'
    assert runtime.writes[0].targets[0].expected_binding_digest == 'original-binding'


def test_native_view_runtime_mismatch_is_rejected_before_command_registration():
    from data_sources.run_source import RunSource
    source = RunSource.capture(task_id='task', machine_id='desktop',
        motion_addr='original:1', media_stream_base='', profile={'descriptor': {
            'rpc_service': 'rap.v3.RAP', 'runtime_id': 'original',
            'native_view': {'protocol_version': '3', 'runtime_id': 'replacement'}}})
    with pytest.raises(ValueError, match='native descriptor runtime'):
        source.operation_record()


@pytest.mark.parametrize('change', ['runtime', 'binding', 'missing', 'outside'])
def test_drift_or_out_of_scope_target_is_rejected_before_any_native_write(system, change):
    runtime, service, stub, metadata, address, source, identity, _ = system[:-1]
    if change == 'runtime':
        runtime.description.runtime_id = 'replacement'
    elif change == 'binding':
        runtime.description.capabilities[0].binding_digest = 'replacement'
    elif change == 'missing':
        del runtime.description.capabilities[:]
    with pytest.raises(grpc.RpcError) as error:
        list(stub.ExecuteAction(iter([action('arm2' if change == 'outside' else 'arm1')]),
                                metadata=metadata, timeout=3))
    assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert runtime.writes == []
    assert not service.gateway.snapshot(address)['blocked']


def test_reset_with_admitted_runtime_and_binding_reaches_native_write(system):
    runtime, service, _, metadata, address, source, _, env, reset_events = system
    from data_sources.run_source import RunSource
    from google.protobuf.json_format import MessageToDict
    native = MessageToDict(runtime.description, preserving_proto_field_name=True)
    source = RunSource.capture(task_id='task', machine_id='sim',
        motion_addr=address, media_stream_base='', profile={'descriptor': {
            'rpc_service': 'rap.v3.RAP', 'runtime_id': 'original',
            'native_view': native}}
        ).operation_record()
    service.clear_owner_sources(metadata[1][1])
    service.pin_owner_sources(metadata[1][1], {address: source})
    state = env.Reset(pb.EnvResetRequest(request_id='reset-pinned',
        expected_episode_id='original-episode'), metadata=metadata, timeout=3)
    assert state.episode_id == 'new-episode'
    target = runtime.writes[0].targets[0]
    assert (target.instance_id, target.capability) == ('environment', 'reset')
    assert target.expected_binding_digest == 'original-reset-binding'
    assert target.values['expected_episode_id'] == 'original-episode'
    assert reset_events == [('begin', address), ('end', address, True)]


@pytest.mark.parametrize('change', ['runtime', 'binding', 'address'])
def test_reset_with_changed_admitted_source_is_rejected_before_native_write(system, change):
    runtime, service, _, metadata, address, source, _, env, reset_events = system
    from data_sources.run_source import RunSource
    from google.protobuf.json_format import MessageToDict
    native = MessageToDict(runtime.description, preserving_proto_field_name=True)
    source = RunSource.capture(task_id='task', machine_id='sim',
        motion_addr=address, media_stream_base='', profile={'descriptor': {
            'rpc_service': 'rap.v3.RAP', 'runtime_id': 'original',
            'native_view': native}}
        ).operation_record()
    service.clear_owner_sources(metadata[1][1])
    service.pin_owner_sources(metadata[1][1], {address: source})
    if change == 'runtime':
        runtime.description.runtime_id = 'replacement'
    elif change == 'binding':
        next(cap for cap in runtime.description.capabilities
             if cap.capability == 'reset').binding_digest = 'replacement'
    else:
        source['pin']['rap_addr'] = 'different-device:50055'
        service.clear_owner_sources(metadata[1][1])
        service.pin_owner_sources(metadata[1][1], {address: source})
    with pytest.raises(grpc.RpcError) as error:
        env.Reset(pb.EnvResetRequest(request_id='reset-drift-' + change,
            expected_episode_id='original-episode'), metadata=metadata, timeout=3)
    assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert not runtime.writes
    snapshot = service.gateway.snapshot(address)
    assert not snapshot['blocked']
    assert snapshot['owner'] is None
    expected_events = [] if change == 'address' else [('begin', address), ('end', address, True)]
    assert reset_events == expected_events


def test_task_pin_cannot_be_replaced_by_follow_configuration(system):
    runtime, service, stub, metadata, address, source, identity, _ = system[:-1]
    replacement = copy.deepcopy(source)
    replacement['pin']['runtime_id'] = 'next'
    with pytest.raises(ValueError, match='cannot be rebound'):
        service.allow_task_devices('task', [address], expected_sources={address: replacement})
    assert service.expected_sources[identity['CEREBELLUM_COMMAND_OWNER']][address] == source


def test_privileged_teleop_identity_uses_its_source_pin_on_same_ipc_path(system):
    runtime, service, stub, metadata, address, source, identity, _ = system[:-1]
    service.pin_owner_sources(identity['CEREBELLUM_COMMAND_OWNER'], {address: source})
    controller_metadata = [(key, service.controller_token if key == 'x-platform-token' else value)
                           for key, value in metadata]
    runtime.description.runtime_id = 'replacement'
    with pytest.raises(grpc.RpcError) as error:
        list(stub.ExecuteAction(iter([action()]), metadata=controller_metadata, timeout=3))
    assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert not runtime.writes


def test_teleop_reservation_keeps_source_pin_until_confirmed_release():
    from types import SimpleNamespace
    from unittest import mock
    from execution.teleop import TeleopControl
    gateway = mock.Mock()
    gateway.snapshot.return_value = {'reservation': None}
    gateway.revoke_owner.return_value = {}
    service = mock.Mock()
    source = {'pin': {'runtime_id': 'original'}, 'bindings': []}
    session = SimpleNamespace(config={'source': 'input', 'destination': 'output',
                                     'expected_sources': {'output': source}},
        source=SimpleNamespace(motion=SimpleNamespace()),
        destination=SimpleNamespace(motion=SimpleNamespace()))
    control = TeleopControl(gateway, command_service=service)
    control.bind(session)
    service.pin_owner_sources.assert_called_once_with(control.owner, {'output': source})
    gateway.revoke_owner.return_value = {'output': 'stop unconfirmed'}
    with pytest.raises(RuntimeError, match='release unconfirmed'):
        control.close()
    service.clear_owner_sources.assert_not_called()
    gateway.revoke_owner.return_value = {}
    control.close()
    service.clear_owner_sources.assert_called_once_with(control.owner)
