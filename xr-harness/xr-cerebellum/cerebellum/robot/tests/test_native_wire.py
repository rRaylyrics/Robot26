"""Focused regression for the additive ActionEvent.native_wire IPC envelope."""
import base64
import threading
import time
from pathlib import Path

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct

from cerebellum_robot import rap_connection
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3

ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT = ROOT / 'cerebellum/robot/src/cerebellum_robot/rap_protocol/rap.proto'


def capability():
    return v3.CapabilityInstance(
        instance_id='arm', capability='pick', binding_digest='binding-1',
        definition=v3.CapabilityDefinition(
            profile='rap://profiles/pick',
            semantics=ParseDict({'dense_rtc': {
                'version': 1, 'prefix_unit': 'control_ticks',
                'load_ack': 'chunk_loaded'}}, Struct())),
        contract=v3.ContractRef(uri='rap://contracts/pick@1', digest='contract-1'),
        identity=v3.Identity(scope='robot', local_id='arm-1'))


class _State:
    def Describe(self, request, **kwargs):
        return None


class _Stub:
    def __init__(self, events):
        self.events = events
        self.inputs = None

    def Write(self, inputs, **kwargs):
        self.inputs = list(inputs)
        return iter(self.events)


class _Connection:
    version = '3'

    def __init__(self, events, stub=None):
        self.pb = v3
        self.capabilities = {('arm', 'pick'): capability()}
        self.description = v3.Description(protocol_version='3', runtime_id='runtime-1')
        self.state = _State()
        self.stub = stub if stub is not None else _Stub(events)

    def negotiate(self, timeout=5):
        return None

    def target(self, device, capability, values):
        return v3.WriteTarget(instance_id=device, capability=capability,
            values=ParseDict(values, Struct()))


def request(request_id='req-1', sequence=2, stream='stream-1', chunk=True):
    value = pb.ActionInput(request_id=request_id, sequence=sequence, input_timeout_ms=500,
        targets=[pb.ActionTarget(instance_id='arm', capability='pick',
            action=ParseDict({'x': 1}, Struct()))])
    if chunk:
        value.chunk.stream_id = stream
        value.chunk.origin_published_steps = 123
        value.chunk.prefix_steps = 4
        value.chunk.control_dt_s = 0.02
        value.chunk.interpolation = 1
    return value


def rich_event():
    event = v3.WriteEvent(type='chunk_loaded')
    op = event.operation
    op.operation_id = 'op-1'
    op.request_id = 'req-1'
    op.status = 'running'
    op.accepted_sequence = 2
    op.executed_sequence = 2
    op.published_steps = 2 ** 53 + 7
    op.accepted_origin_published_steps = 2 ** 53 + 9
    op.queue_depth = 1
    op.result.update({'admitted': True, 'loaded': True, 'skip_steps': 3})
    op.targets.add(instance_id='arm', capability='pick')
    return event


def mapped(requests, events):
    connection = _Connection(events)
    result = list(rap_connection.Motion(connection).ExecuteAction(iter(requests), timeout=1))
    return connection, result


def envelope_of(event):
    _, result = mapped([request()], [event])
    return MessageToDict(result[0].native_wire, preserving_proto_field_name=True)


def test_client_source_and_wire_keep_additive_ipc_field():
    assert 'google.protobuf.Struct native_wire = 3;' in SNAPSHOT.read_text()
    assert pb.ActionEvent.DESCRIPTOR.fields_by_name['native_wire'].number == 3
    service = v3.DESCRIPTOR.services_by_name.get('RAP') or next(iter(v3.DESCRIPTOR.services_by_name.values()))
    assert {'Describe', 'Write', 'Read'} <= set(service.methods_by_name)


def test_v3_rich_event_preserves_fields_presence_context_and_raw_bytes():
    event = rich_event()
    wire = mapped([request()], [event])[1][0]
    data = MessageToDict(wire.native_wire, preserving_proto_field_name=True)
    assert data['version'] == 'rap.native_wire/1'
    assert data['source'] == 'rap.v3.WriteEvent'
    assert data['event']['operation']['published_steps'] == str(2 ** 53 + 7)
    assert data['event']['operation']['accepted_origin_published_steps'] == str(2 ** 53 + 9)
    assert data['event']['operation']['result'] == {'admitted': True, 'loaded': True, 'skip_steps': 3}
    assert {'published_steps', 'accepted_origin_published_steps', 'queue_depth'} <= set(data['presence']['operation'])
    context = data['correlation']['input']
    target = context['targets'][0]
    assert target['profile'] == 'rap://profiles/pick'
    assert target['contract_uri'] == 'rap://contracts/pick@1'
    assert target['origin'] == {'scope': 'robot', 'local_id': 'arm-1'}
    assert context['input']['chunk']['origin_published_steps'] == '123'
    assert context['input']['request_id'] == 'req-1'
    assert v3.WriteEvent.FromString(base64.b64decode(data['raw']['event_b64'])) == event
    # Vendor result and ActionStatus mapping are untouched.
    assert wire.action.published_steps == 2 ** 53 + 7
    assert MessageToDict(wire.action.result, preserving_proto_field_name=True) == {
        'admitted': True, 'loaded': True, 'skip_steps': 3}


def test_accepted_and_executing_use_distinct_exact_inputs():
    event = rich_event()
    event.operation.executing_sequence = 1
    event.operation.executed_sequence = 1
    _, result = mapped([request(sequence=1, stream='stream-1'),
        request(sequence=2, stream='stream-2')], [event])
    data = MessageToDict(result[0].native_wire, preserving_proto_field_name=True)
    roles = data['correlation']['roles']
    assert roles['accepted']['input']['input']['chunk']['stream_id'] == 'stream-2'
    assert roles['executing']['input']['input']['chunk']['stream_id'] == 'stream-1'
    assert data['correlation']['state'] == 'exact'
    assert 'input' not in data['correlation']


def test_evicted_old_sequence_is_unknown_not_newest():
    requests = [request(sequence=i, stream='s%d' % i) for i in range(1, 66)]
    event = rich_event()
    event.operation.accepted_sequence = 1
    event.operation.executing_sequence = 65
    event.operation.executed_sequence = 65
    _, result = mapped(requests, [event])
    data = MessageToDict(result[0].native_wire, preserving_proto_field_name=True)
    roles = data['correlation']['roles']
    assert roles['accepted'] == {'sequence': '1', 'state': 'unknown'}
    assert roles['executing']['input']['input']['sequence'] == '65'
    assert data['correlation']['state'] == 'partial_unknown'
    assert 'input' not in data['correlation']


class _ConcurrentStub:
    def __init__(self, events):
        self.events = events
        self.inputs = []
        self.thread = None

    def Write(self, inputs, **kwargs):
        def produce():
            for item in inputs:
                self.inputs.append(item)
                time.sleep(0.002)
        self.thread = threading.Thread(target=produce)
        self.thread.start()

        def stream():
            for index, event in enumerate(self.events):
                if index == len(self.events) - 1:
                    self.thread.join()
                yield event
        return stream()


def test_concurrent_producer_and_converter_never_attach_wrong_input():
    requests = [request(sequence=i, stream='c%d' % i) for i in range(1, 21)]
    events = []
    for i in range(1, 21):
        event = v3.WriteEvent(type='progress')
        event.operation.request_id = 'req-1'
        event.operation.status = 'running'
        event.operation.accepted_sequence = i
        event.operation.executed_sequence = i
        events.append(event)
    stub = _ConcurrentStub(events)
    connection = _Connection(events, stub=stub)
    result = list(rap_connection.Motion(connection).ExecuteAction(iter(requests), timeout=1))
    assert len(stub.inputs) == 20
    for index, wire in enumerate(result, 1):
        data = MessageToDict(wire.native_wire, preserving_proto_field_name=True)
        role = data['correlation']['roles']['accepted']
        if 'input' in role:
            assert role['input']['input']['sequence'] == str(index)
        else:
            assert role['state'] == 'unknown'
    last = MessageToDict(result[-1].native_wire, preserving_proto_field_name=True)
    assert last['correlation']['roles']['accepted']['input']['input']['sequence'] == '20'


class _BadCaps(dict):
    def get(self, key, default=None):
        raise RuntimeError('capability metadata unavailable')


def test_input_capture_error_keeps_write_and_terminal_mapping():
    event = v3.WriteEvent(type='cancelled')
    event.operation.request_id = 'req-1'
    event.operation.status = 'cancelled'
    event.operation.accepted_sequence = 1
    event.operation.executed_sequence = 1
    event.operation.error = 'cancelled'
    connection = _Connection([event])
    connection.capabilities = _BadCaps()
    result = list(rap_connection.Motion(connection).ExecuteAction(
        iter([request(sequence=1, chunk=False)]), timeout=1))
    assert len(connection.stub.inputs) == 1
    sent = connection.stub.inputs[0]
    assert (sent.request_id, sent.sequence, sent.targets[0].capability) == (
        'req-1', 1, 'pick')
    data = MessageToDict(result[0].native_wire, preserving_proto_field_name=True)
    context = data['correlation']['roles']['accepted']['input']
    assert context['state'] == 'capture_error'
    assert v3.WriteInput.FromString(base64.b64decode(context['raw_input_b64'])) == sent
    assert result[0].type == 'cancelled'
    assert result[0].action.status == 'cancelled'


def test_empty_ack_published_zero_stays_absent_not_synthesized():
    event = v3.WriteEvent(type='chunk_accepted')
    event.operation.request_id = 'req-1'
    event.operation.status = 'running'
    event.operation.result.update({'admitted': True, 'loaded': False})
    data = envelope_of(event)
    assert 'published_steps' not in data['event']['operation']
    assert 'published_steps' not in data['presence']['operation']
    assert 'accepted_origin_published_steps' not in data['event']['operation']
    assert data['event']['operation']['result'] == {'admitted': True, 'loaded': False}
    assert data['correlation'] == {'state': 'unknown', 'reason': 'no_referenced_sequence'}


def test_v2_events_have_no_native_wire():
    event = pb.ActionEvent(type='completed', action=pb.ActionStatus(status='succeeded'))
    assert not event.HasField('native_wire')
    parsed = pb.ActionEvent.FromString(event.SerializeToString())
    assert not parsed.HasField('native_wire')

    class _Legacy:
        def ExecuteAction(self, requests, **kwargs):
            return iter([event])

    class _V2:
        version = '2'
        legacy = [None, _Legacy(), None]

        def negotiate(self, timeout=5):
            return None

    result = list(rap_connection.Motion(_V2()).ExecuteAction(iter([])))
    assert result == [event]
    assert not result[0].HasField('native_wire')


def _old_action_event_class():
    file = descriptor_pb2.FileDescriptorProto(name='old_rap.proto', package='old', syntax='proto3')
    message = file.message_type.add(name='ActionEvent')
    message.field.add(name='type', number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL)
    message.field.add(name='action', number=2,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_BYTES,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName('old.ActionEvent'))


def test_old_client_ignores_additive_field_and_new_client_reads_old_bytes():
    new = pb.ActionEvent(type='completed', action=pb.ActionStatus(status='succeeded'),
        native_wire=ParseDict({'version': 'rap.native_wire/1'}, Struct()))
    old = _old_action_event_class().FromString(new.SerializeToString())
    assert old.type == 'completed'
    assert pb.ActionStatus.FromString(old.action).status == 'succeeded'

    legacy_bytes = pb.ActionEvent(type='failed').SerializeToString()
    assert pb.ActionEvent.FromString(legacy_bytes).type == 'failed'
    assert not pb.ActionEvent.FromString(legacy_bytes).HasField('native_wire')


def test_ipc_optional_struct_roundtrip():
    payload = {'version': 'rap.native_wire/1',
        'correlation': {'state': 'exact', 'roles': {'accepted': {'sequence': '1',
            'state': 'exact', 'input': {'targets': [{'profile': 'rap://profiles/pick'}]}}}},
        'presence': {'event': ['type']}}
    event = pb.ActionEvent(type='progress', native_wire=ParseDict(payload, Struct()))
    parsed = pb.ActionEvent.FromString(event.SerializeToString())
    assert parsed.HasField('native_wire')
    assert MessageToDict(parsed.native_wire, preserving_proto_field_name=True)['correlation'] == payload['correlation']


def test_same_sequence_different_input_is_ambiguous_not_newest():
    first = request(sequence=1, stream='first')
    second = request(sequence=1, stream='second')
    second.targets[0].action.update({'y': 2})
    event = v3.WriteEvent(type='progress')
    event.operation.request_id = 'req-1'
    event.operation.status = 'running'
    event.operation.accepted_sequence = 1
    event.operation.executed_sequence = 1
    _, result = mapped([first, second], [event])
    data = MessageToDict(result[0].native_wire, preserving_proto_field_name=True)
    assert data['correlation']['roles']['accepted'] == {
        'sequence': '1', 'state': 'unknown',
        'reason': 'sequence_reused_with_different_input'}
    assert 'input' not in data['correlation']


def test_same_sequence_same_body_remains_exact():
    first = request(sequence=1, stream='same')
    same = request(sequence=1, stream='same')
    event = v3.WriteEvent(type='progress')
    event.operation.request_id = 'req-1'
    event.operation.status = 'running'
    event.operation.accepted_sequence = 1
    event.operation.executed_sequence = 1
    _, result = mapped([first, same], [event])
    data = MessageToDict(result[0].native_wire, preserving_proto_field_name=True)
    role = data['correlation']['roles']['accepted']
    assert role['state'] == 'exact'
    assert role['input']['input']['chunk']['stream_id'] == 'same'
    assert data['correlation']['state'] == 'exact'
