"""Negotiate RAP wire versions while retaining the platform's task data model.

The gateway remains the only motion owner. This module translates client calls;
it does not expose another server, executor, task loop or request cache.
"""
import threading
import uuid
import os

import grpc
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct

from .rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def dictionary(value):
    return MessageToDict(value, preserving_proto_field_name=True)


class UnsupportedEnvironment(grpc.RpcError):
    """Optional host interface absent from the endpoint's V3 declaration."""
    def code(self):
        return grpc.StatusCode.UNIMPLEMENTED

    def details(self):
        return 'RAP endpoint does not advertise an environment interface'

    def __str__(self):
        return self.details()


class SourceChanged(ValueError):
    """An admitted source no longer matches; no Write RPC was opened."""


def _source_capabilities(c, expected_source, *, timeout=5):
    """Return the capability map described by the admitted runtime right now."""
    pin = expected_source.get('pin') or {}
    description = c.stub.Describe(c.pb.DescribeRequest(), timeout=timeout)
    if not pin.get('runtime_id') or description.runtime_id != pin['runtime_id']:
        raise SourceChanged('admitted RAP runtime identity changed')
    snapshot = object.__new__(Connection)
    snapshot.pb, snapshot.stub = c.pb, c.stub
    snapshot.update_description(description)
    bindings = {(cap['instance_id'], cap['capability']): cap['binding_digest']
                for cap in expected_source.get('bindings') or ()}
    if not bindings or any(not digest or key not in snapshot.capabilities
            or snapshot.capabilities[key].binding_digest != digest
            for key, digest in bindings.items()):
        raise SourceChanged('admitted RAP capability binding changed')
    return snapshot, bindings


def operation(value):
    result = value.result
    if value.HasField("receipt"):
        result = Struct()
        result.CopyFrom(value.result)
        result["receipt"] = dictionary(value.receipt)
    return pb.ActionStatus(action_id=value.operation_id, request_id=value.request_id,
        status=value.status, pause_requested=value.pause_requested,
        accepted_sequence=value.accepted_sequence, executed_sequence=value.executed_sequence,
        result=result, error=value.error,
        **{name: getattr(value, name) for name in (
            'published_steps', 'published_unix_ms', 'observation_unix_ms',
            'executing_sequence', 'queue_depth', 'accepted_prefix_steps', 'superseded')},
        targets=[pb.TargetRef(instance_id=t.instance_id, capability=t.capability) for t in value.targets])


def native_read_once(stub, request, *, timeout):
    """Keep the declared batch intact and return its original RAP v3 frame."""
    call = stub.Read(request, timeout=timeout)
    try:
        frame = next(call)
        targets = [(item.instance_id, item.capability) for item in request.targets]
        actual = [(s.target.instance_id, s.target.capability) for s in frame.samples]
        if sorted(actual) != sorted(targets):
            raise ValueError("native RAP Read returned a different target batch")
        return frame
    finally:
        call.cancel()


class MappedCall:
    def __init__(self, call, convert):
        self.call, self.convert = call, convert

    def __iter__(self):
        return self

    def __next__(self):
        return self.convert(next(self.call))

    def __getattr__(self, name):
        return getattr(self.call, name)

    def cancel(self):
        cancel = getattr(self.call, 'cancel', None)
        return cancel() if cancel else False


class Connection:
    def __init__(self, channel, *, required_version=None, metrics_peer=None):
        self.channel = channel
        self.metrics_peer = metrics_peer
        self.required_version = required_version or os.environ.get('CEREBELLUM_RAP_PROTOCOL', 'auto')
        if self.required_version not in ('auto', '3'):
            raise ValueError('CEREBELLUM_RAP_PROTOCOL must be auto or 3')
        self.lock = threading.Lock()
        self.version = None
        self.legacy = (rpc.StateStub(channel), rpc.MotionStub(channel), rpc.EnvStub(channel))
        self.state, self.motion, self.env = State(self), Motion(self), Environment(self)

    def negotiate(self, timeout=5):
        if self.version is not None:
            return
        with self.lock:
            if self.version is not None:
                return
            from .rap_v3_protocol import rap_pb2 as v3, rap_pb2_grpc as v3rpc
            self.pb = v3
            if self.metrics_peer:
                from .rap_rpc_metrics import MonitoredStub, PayloadMeteredChannel
                channel = PayloadMeteredChannel(self.channel, self.metrics_peer)
                self.stub = MonitoredStub(v3rpc.RAPStub(channel), self.metrics_peer)
            else:
                self.stub = v3rpc.RAPStub(self.channel)
            try:
                self.description = self.stub.Describe(v3.DescribeRequest(), timeout=timeout)
            except grpc.RpcError as exc:
                if exc.code() != grpc.StatusCode.UNIMPLEMENTED or self.required_version == '3':
                    raise
                self.version = '2'
                return
            self.update_description(self.description)
            self.version = '3'
            return self.description

    def update_description(self, description):
        from .rap_arm_mapping import role_caps
        raw = dictionary(description)
        descriptor = {'protocol_version': description.protocol_version,
                      'rap_devices': raw.get('devices') or [],
                      'rap_capabilities': raw.get('capabilities') or []}
        aliases = {}
        for role in ('master', 'slave'):
            for side, cap in role_caps(descriptor, role).get(('state', 'state'), {}).items():
                if cap:
                    aliases[f'{role}_{side}'] = cap['instance_id']
                    if role == 'slave':
                        aliases[side] = cap['instance_id']
        self.description = description
        self.capabilities = {(c.instance_id, c.capability): c for c in description.capabilities}
        device_ids = {device.instance_id for device in description.devices}
        self.aliases = {alias: ident for alias, ident in aliases.items()
                        if alias not in device_ids}

    @property
    def robot(self):
        return next(d.instance_id for d in self.description.devices if d.type == 'robot')

    def target(self, device, capability, values):
        device = self.aliases.get(device, device)
        cap = self.capabilities[(device, capability)]
        # Caller semantics are part of the request. Unsupported values must
        # produce a real rejection; picking the first enum changes the action.
        return self.pb.WriteTarget(instance_id=device, capability=capability,
            values=ParseDict(values, Struct()), expected_binding_digest=cap.binding_digest,
            expected_contract=cap.contract)

    def unary_write(self, device, capability, values, request_id=None, **kwargs):
        if capability != 'stop':
            self.state.Describe(pb.DescribeRequest(), timeout=kwargs.get('timeout', 5))
        request = self.pb.WriteInput(request_id=request_id or uuid.uuid4().hex, sequence=1,
            targets=[self.target(device, capability, values)])
        call = self.stub.Write(iter([request]), **kwargs)
        try:
            terminal = None
            for event in call:
                terminal = event.operation
            if terminal is None or terminal.status != 'succeeded':
                raise RuntimeError(terminal.error if terminal is not None else 'RAP Write returned no result')
            return terminal.result
        finally:
            call.cancel()

    def read_value(self, device, capability, options=None, **kwargs):
        request = self.pb.ReadRequest(targets=[self.pb.TargetRef(instance_id=device, capability=capability)],
            options=ParseDict(options or {}, Struct()))
        call = self.stub.Read(request, **kwargs)
        try:
            return next(call).samples[0].values
        finally:
            call.cancel()


class State:
    def __init__(self, connection):
        self.c = connection

    def Describe(self, request, **kwargs):
        c = self.c
        negotiated = c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[0].Describe(request, **kwargs)
        native = c.pb.DescribeRequest.FromString(request.SerializeToString())
        if negotiated is not None and not native.ListFields():
            value = negotiated
        else:
            value = c.stub.Describe(native, **kwargs)
            c.update_description(value)
        cached = any('accept_cached' in dictionary(cap.definition.read_options).get('properties', {}) for cap in value.capabilities)
        result = pb.Description(protocol_version='3', runtime_id=value.runtime_id,
            read_cache_policy='explicit_accept_cached' if cached else '')
        for device in value.devices:
            if device.instance_id == 'environment':
                continue
            result.devices.add(instance_id=device.instance_id, type=device.type, parent_id=device.parent_id)
        for cap in value.capabilities:
            if cap.definition.kind in ('action', 'state', 'observation'):
                result.capabilities.add().ParseFromString(cap.SerializeToString())
        return result

    def RawDescription(self):
        """Read-only clone of the last raw v3 Describe response.

        The legacy projection above keeps only action/state/observation
        capabilities.  Callers that need the complete native tree (service,
        management and environment declarations, unknown fields) read this
        snapshot instead: it is copied on every call, the cached body is never
        mutated, and no extra RPC is issued.  Legacy v2 has no v3 raw cache and
        returns None.
        """
        c = self.c
        if c.version == '2':
            return None
        value = getattr(c, 'description', None)
        if value is None:
            return None
        return type(value).FromString(value.SerializeToString())

    def Read(self, request, **kwargs):
        c = self.c
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[0].Read(request, **kwargs)
        value = c.pb.ReadRequest(mode=request.mode, rate_hz=request.rate_hz,
            max_age_ms=request.max_age_ms, max_skew_ms=request.max_skew_ms,
            targets=[c.pb.TargetRef(instance_id=t.instance_id, capability=t.capability) for t in request.targets])
        if getattr(request, 'accept_cached', False):
            value.options.update({'accept_cached':True})
        return MappedCall(c.stub.Read(value, **kwargs), lambda frame: pb.DataFrame.FromString(frame.SerializeToString()))

    def GetStatus(self, request, *, summary=False, **kwargs):
        c = self.c
        negotiated = c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[0].GetStatus(request, **kwargs)
        if request.WhichOneof('query') == 'action':
            query = request.action
            key = query.WhichOneof('identifier')
            value = c.pb.OperationQuery(**{'operation_id' if key == 'action_id' else key: getattr(query, key)})
            return MappedCall(c.stub.Read(c.pb.ReadRequest(operation=value,
                mode=c.pb.CONTINUOUS if request.mode == pb.WATCH else c.pb.ONCE), **kwargs),
                lambda frame: pb.StatusResponse(action=operation(frame.operation)))
        if negotiated is None:
            native = c.pb.DescribeRequest()
            if summary:
                # An exact profile filter for global status only. Empty
                # matches are valid and still carry unfiltered busy/health.
                native.profile = 'rap://platform/runtime-status-summary'
            describe = getattr(c.stub, 'describe_for_status', c.stub.Describe)
            negotiated = describe(native, **kwargs)
        value = pb.RuntimeStatus.FromString(negotiated.status.SerializeToString())
        return MappedCall(iter([pb.StatusResponse(runtime=value)]), lambda response: response)


class Motion:
    def __init__(self, connection):
        self.c = connection

    def ExecuteAction(self, requests, **kwargs):
        c = self.c
        expected_source = kwargs.pop('expected_source', None)
        capture_wire = kwargs.pop('capture_native_wire', True)
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            if expected_source is not None:
                raise SourceChanged('admitted RAP v3 source became a legacy endpoint')
            return c.legacy[1].ExecuteAction(requests, **kwargs)
        # Deployment changes can replace capability bindings at the same address.
        if expected_source is None:
            c.state.Describe(pb.DescribeRequest(), timeout=kwargs.get('timeout', 5))
        else:
            # Keep a stream-local description: another reader may refresh the
            # shared Connection while this request iterator is still publishing.
            c, bindings = _source_capabilities(
                c, expected_source, timeout=kwargs.get('timeout', 5))
            import itertools
            requests = iter(requests)
            first = next(requests)
            for target in first.targets:
                key = (c.aliases.get(target.instance_id, target.instance_id), target.capability)
                if key not in bindings:
                    raise SourceChanged('action target is outside admitted capability bindings')
            requests = itertools.chain((first,), requests)

        def action_target(target):
            value = c.target(target.instance_id, target.capability, dictionary(target.action))
            if expected_source is not None:
                key = (value.instance_id, value.capability)
                if key not in bindings:
                    raise ValueError('action target is outside admitted capability bindings')
                # Preserve admission's digest on the wire. Runtime validation
                # detects a rebind after Describe and before Write admission.
                value.expected_binding_digest = bindings[key]
            return value

        import base64
        import hashlib

        def scalar(field, value):
            if field.type in (field.TYPE_INT64, field.TYPE_UINT64,
                    field.TYPE_FIXED64, field.TYPE_SFIXED64, field.TYPE_SINT64):
                # Struct stores numbers as double; keep 64-bit identity exact.
                return str(value)
            if field.type == field.TYPE_BYTES:
                return base64.b64encode(value).decode('ascii')
            if field.type == field.TYPE_ENUM:
                return field.enum_type.values_by_number[value].name
            return value

        def value_of(message):
            if message.DESCRIPTOR.full_name == 'google.protobuf.Struct':
                return MessageToDict(message, preserving_proto_field_name=True)
            result = {}
            for field, value in message.ListFields():
                if field.label == field.LABEL_REPEATED:
                    if field.message_type is not None and field.message_type.GetOptions().map_entry:
                        entry_value = field.message_type.fields_by_name['value']
                        if entry_value.type == entry_value.TYPE_MESSAGE:
                            result[field.name] = {key: value_of(item) for key, item in value.items()}
                        else:
                            result[field.name] = {key: scalar(entry_value, item) for key, item in value.items()}
                    elif field.type == field.TYPE_MESSAGE:
                        result[field.name] = [value_of(item) for item in value]
                    else:
                        result[field.name] = [scalar(field, item) for item in value]
                elif field.type == field.TYPE_MESSAGE:
                    result[field.name] = value_of(value)
                else:
                    result[field.name] = scalar(field, value)
            return result

        def present(message):
            return [field.name for field, _ in message.ListFields()]

        def input_context(value):
            context = {'input': value_of(value), 'presence': {'input': present(value)}}
            targets = []
            for target in value.targets:
                item = {'instance_id': target.instance_id, 'capability': target.capability}
                capability = getattr(c, 'capabilities', {}).get((target.instance_id, target.capability))
                if capability is not None:
                    if capability.definition.profile:
                        item['profile'] = capability.definition.profile
                    if capability.HasField('contract'):
                        if capability.contract.uri:
                            item['contract_uri'] = capability.contract.uri
                        if capability.contract.digest:
                            item['contract_digest'] = capability.contract.digest
                    if capability.binding_digest:
                        item['binding_digest'] = capability.binding_digest
                    if capability.HasField('identity'):
                        item['origin'] = {'scope': capability.identity.scope,
                            'local_id': capability.identity.local_id}
                if target.expected_binding_digest:
                    item['expected_binding_digest'] = target.expected_binding_digest
                if target.HasField('expected_contract') and target.expected_contract.uri:
                    item['expected_contract_uri'] = target.expected_contract.uri
                targets.append(item)
            context['targets'] = targets
            description = getattr(c, 'description', None)
            if description is not None:
                context['runtime'] = {'runtime_id': description.runtime_id,
                    'protocol_version': description.protocol_version}
            return context

        # Envelope v1 is provisional (unpublished). Documented shape:
        #   version/source/event/presence/raw plus "correlation".
        # correlation.roles.{accepted,executing} carries a role only when the
        # event actually references a positive sequence. "input" is present
        # only for an exact (request_id, sequence) cache hit; otherwise the
        # role is state="unknown". There is no newest/prefix/stream fallback.
        def envelope(event, encoded_correlation):
            payload = {
                'version': 'rap.native_wire/1',
                'source': 'rap.v3.WriteEvent',
                'event': value_of(event),
                'presence': {'event': present(event), 'operation': present(event.operation)},
                'raw': {'event_b64': base64.b64encode(event.SerializeToString()).decode('ascii')},
            }
            result = ParseDict(payload, Struct())
            result.fields["correlation"].struct_value.CopyFrom(encoded_correlation)
            return result

        # Short critical sections only; the gRPC request iterator and the
        # response converter may run on different threads. No RPC or heavy
        # JSON work is done while holding this lock.
        contexts = {}
        contexts_lock = threading.Lock()
        context_revision = 0
        cached_key = cached_correlation = None

        def inputs():
            nonlocal context_revision
            for request in requests:
                value = c.pb.WriteInput(request_id=request.request_id, sequence=request.sequence,
                    input_timeout_ms=request.input_timeout_ms,
                    targets=[action_target(t) for t in request.targets])
                if 'chunk' in request.DESCRIPTOR.fields_by_name and request.HasField('chunk'):
                    for target in value.targets:
                        dense = dictionary(c.capabilities[target.instance_id, target.capability].definition.semantics).get('dense_rtc', {})
                        if (dense.get('version') != 1 or dense.get('prefix_unit') != 'control_ticks'
                                or dense.get('load_ack') != 'chunk_loaded'):
                            raise ValueError('RAP v3 target does not advertise dense RTC load acknowledgements')
                    # V3 preserves upstream ActionChunk field numbers. The
                    # internal task model uses different field numbers: map by
                    # name and explicitly opt into negotiated prefix trimming.
                    value.chunk.CopyFrom(c.pb.ActionChunk(dense_rtc=True,
                        **{name: getattr(request.chunk, name) for name in (
                            'stream_id', 'replace_pending', 'prefix_steps',
                            'origin_published_steps', 'control_dt_s', 'interpolation')}))
                if not capture_wire:
                    yield value
                    continue
                try:
                    fingerprint = hashlib.sha256(
                        value.SerializeToString(deterministic=True)).hexdigest()
                    captured = input_context(value)
                except Exception as exc:
                    # Diagnostic capture failure must never abort the Write.
                    fingerprint = None
                    captured = {'state': 'capture_error',
                        'capture_error': '%s: %s' % (type(exc).__name__, exc)}
                    try:
                        captured['raw_input_b64'] = base64.b64encode(
                            value.SerializeToString()).decode('ascii')
                    except Exception:
                        pass
                key = (value.request_id, value.sequence)
                with contexts_lock:
                    context_revision += 1
                    prior = contexts.get(key)
                    if prior is None:
                        contexts[key] = (fingerprint, captured, False)
                    elif prior[2]:
                        contexts[key] = prior
                    elif (prior[0] is not None and fingerprint is not None
                            and prior[0] != fingerprint):
                        contexts[key] = (prior[0], None, True)
                    elif prior[0] == fingerprint:
                        contexts[key] = (fingerprint, captured, False)
                    while len(contexts) > 64:
                        contexts.pop(next(iter(contexts)))
                yield value

        def convert(event):
            nonlocal cached_key, cached_correlation
            mapped = pb.ActionEvent(type=event.type, action=operation(event.operation))
            if not capture_wire:
                return mapped
            status = event.operation
            present_names = {field.name for field, _ in status.ListFields()}
            with contexts_lock:
                key = (context_revision, status.request_id, status.accepted_sequence, status.executing_sequence)
            if key == cached_key:
                try:
                    mapped.native_wire.CopyFrom(envelope(event, cached_correlation))
                    return mapped
                except Exception:
                    pass  # Rebuild below, including the raw fallback on capture failure.
            roles = {}
            unknown = []
            for role, field in (('accepted', 'accepted_sequence'),
                    ('executing', 'executing_sequence')):
                sequence = getattr(status, field)
                if field not in present_names or not sequence:
                    continue
                with contexts_lock:
                    entry = contexts.get((status.request_id, sequence))
                if entry is None:
                    unknown.append(role)
                    roles[role] = {'sequence': str(sequence), 'state': 'unknown'}
                elif entry[2]:
                    unknown.append(role)
                    roles[role] = {'sequence': str(sequence), 'state': 'unknown',
                        'reason': 'sequence_reused_with_different_input'}
                else:
                    roles[role] = {'sequence': str(sequence), 'state': 'exact',
                        'input': entry[1]}
            if not status.request_id:
                correlation = {'state': 'unknown', 'reason': 'missing_request_id'}
            elif not roles:
                correlation = {'state': 'unknown', 'reason': 'no_referenced_sequence'}
            else:
                correlation = {'request_id': status.request_id, 'roles': roles,
                    'state': 'partial_unknown' if unknown else 'exact'}
                found = [role['input'] for role in roles.values() if 'input' in role]
                if len(roles) == 1 and len(found) == 1:
                    correlation['input'] = found[0]
                elif len(found) == 2 and found[0] is found[1]:
                    correlation['input'] = found[0]
            try:
                # Tick events usually refer to the same admitted inputs. Encode
                # their full evidence once per revision and preserve it on every event.
                encoded = ParseDict(correlation, Struct())
                mapped.native_wire.CopyFrom(envelope(event, encoded))
                cached_key, cached_correlation = key, encoded
            except Exception as exc:
                # Metadata is diagnostic only: never disturb control/terminal/cancel.
                try:
                    mapped.native_wire.CopyFrom(ParseDict({
                        'version': 'rap.native_wire/1',
                        'source': 'rap.v3.WriteEvent',
                        'correlation': correlation,
                        'error': '%s: %s' % (type(exc).__name__, exc),
                        'raw': {'event_b64': base64.b64encode(event.SerializeToString()).decode('ascii')},
                    }, Struct()))
                except Exception:
                    pass
            return mapped

        return MappedCall(c.stub.Write(inputs(), **kwargs), convert)

    def PlanAction(self, request, **kwargs):
        c = self.c
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[1].PlanAction(request, **kwargs)
        return c.unary_write(c.robot, 'plan', {'expected_episode_id':request.expected_episode_id,
            'targets':[dictionary(c.target(t.instance_id,t.capability,dictionary(t.action))) for t in request.targets]}, **kwargs)

    def Control(self, request, **kwargs):
        c = self.c
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[1].Control(request, **kwargs)
        command = request.WhichOneof('command')
        if command == 'stop':
            try:
                result = c.unary_write(c.robot, 'stop', dictionary(request.stop), **kwargs)
            except grpc.RpcError as exc:
                if (exc.code() != grpc.StatusCode.FAILED_PRECONDITION
                        or 'binding changed; refresh Describe' not in (exc.details() or '')):
                    raise
                c.state.Describe(pb.DescribeRequest(), timeout=kwargs.get('timeout', 5))
                result = c.unary_write(c.robot, 'stop', dictionary(request.stop), **kwargs)
            return ParseDict(dictionary(result), pb.ControlResponse())
        query = getattr(request, command)
        key = query.WhichOneof('identifier')
        op = c.pb.OperationQuery(**{'operation_id' if key == 'action_id' else key:getattr(query,key)})
        value = c.pb.WriteInput(request_id=uuid.uuid4().hex, sequence=1,
            control=c.pb.OperationControl(**{command:op}))
        call = c.stub.Write(iter([value]), **kwargs)
        try:
            last = None
            for event in call:
                last = event.operation
            if last is None or last.status != 'succeeded':
                raise RuntimeError(last.error if last else 'RAP control returned no result')
            return pb.ControlResponse(action=operation(last.control.operation))
        finally:
            call.cancel()


class Environment:
    def __init__(self, connection):
        self.c = connection
        self.Reset = EnvironmentWrite(connection, 'Reset', 'reset', pb.EnvState)
        self.SetRecording = EnvironmentWrite(connection, 'SetRecording', 'recording', Struct)

    def Describe(self, request, **kwargs):
        c = self.c
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[2].Describe(request, **kwargs)
        if ('environment', 'description') not in c.capabilities:
            raise UnsupportedEnvironment()
        return c.read_value('environment','description',**kwargs)

    def GetState(self, request, **kwargs):
        c = self.c
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            return c.legacy[2].GetState(request, **kwargs)
        if ('environment', 'state') not in c.capabilities:
            raise UnsupportedEnvironment()
        return ParseDict(dictionary(c.read_value('environment','state',{'include_score':request.include_score},**kwargs)),pb.EnvState())


class WriteResult:
    def __init__(self, call, result_type):
        self.call, self.result_type = call, result_type

    def cancel(self):
        return self.call.cancel()

    def result(self):
        terminal = None
        for event in self.call:
            terminal = event.operation
        if terminal is None or terminal.status != 'succeeded':
            raise RuntimeError(terminal.error if terminal is not None else 'RAP Write returned no result')
        return ParseDict(dictionary(terminal.result), self.result_type())


class EnvironmentWrite:
    def __init__(self, connection, method, capability, result_type):
        self.c, self.method, self.capability, self.result_type = connection, method, capability, result_type

    def __call__(self, request, **kwargs):
        return self.future(request, **kwargs).result()

    def future(self, request, **kwargs):
        c = self.c
        expected_source = kwargs.pop('expected_source', None)
        c.negotiate(kwargs.get('timeout', 5))
        if c.version == '2':
            if expected_source is not None:
                raise SourceChanged('admitted RAP v3 source became a legacy endpoint')
            return getattr(c.legacy[2],self.method).future(request,**kwargs)
        if expected_source is not None:
            c, bindings = _source_capabilities(
                c, expected_source, timeout=kwargs.get('timeout', 5))
        values = dictionary(request)
        if self.method == 'Reset' and request.HasField('seed'):
            values['seed'] = request.seed
        request_id = values.pop('request_id', None) or uuid.uuid4().hex
        value = c.pb.WriteInput(request_id=request_id,sequence=1,
            targets=[c.target('environment',self.capability,values)])
        if expected_source is not None:
            digest = bindings.get(('environment', self.capability))
            if not digest:
                raise SourceChanged('environment write is outside admitted capability bindings')
            value.targets[0].expected_binding_digest = digest
        return WriteResult(c.stub.Write(iter([value]),**kwargs),self.result_type)
