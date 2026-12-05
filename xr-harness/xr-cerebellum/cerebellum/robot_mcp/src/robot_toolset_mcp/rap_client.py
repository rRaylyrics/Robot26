"""Capability-driven RAP v2 client. Only generated wire bindings are vendored."""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from jsonschema import Draft202012Validator

from .rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def _json_numbers(value):
    # DSH's lossless JSON contract rejects negative zero (common in camera matrices).
    if isinstance(value, float) and value == 0:
        return 0.0
    if isinstance(value, dict):
        return {key: _json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_numbers(item) for item in value]
    return value


def as_dict(message):
    return _json_numbers(MessageToDict(message, preserving_proto_field_name=True,
                         always_print_fields_with_no_presence=True))


def parse_endpoint(endpoint: str) -> tuple[str, bool]:
    """/describe is a configuration shorthand, not an HTTP gateway."""
    parsed = urlsplit(endpoint if '://' in endpoint else 'grpc://' + endpoint)
    if (parsed.scheme not in {'grpc', 'grpcs'} or not parsed.hostname or
            parsed.username or parsed.password or parsed.query or parsed.fragment or
            parsed.path not in {'', '/', '/describe', '/rap.v2.State/Describe'}):
        raise ValueError('RAP endpoint must be grpc[s]://host:port[/describe]; RAP has no HTTP /describe')
    if parsed.port is None or not 1 <= parsed.port <= 65535:
        raise ValueError('RAP endpoint requires a port in 1..65535')
    return parsed.netloc, parsed.scheme == 'grpcs'


class ActionCall:
    """Cancel the exact gRPC stream when its MCP call is cancelled."""
    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.stream = None

    def bind(self, stream):
        with self.lock:
            self.stream = stream
            if self.cancelled:
                stream.cancel()

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.stream is not None:
                self.stream.cancel()


class _RoutedMotion:
    """Route only state-changing motion RPCs through the platform command gateway.

    Reads/planning stay on the direct RAP channel.  When this client is embedded
    in the platform, ``require_platform_routing`` makes a missing scoped owner a
    hard error instead of silently falling back to a direct device write.  This
    is the fail-closed boundary for current and future robot write tools.
    """

    def __init__(self, client):
        self.client = client
        self._lock = threading.Lock()
        self._wrapped = None
        self._key = None

    def _stub(self):
        routing = dict(self.client.command_routing or {})
        if self.client.require_platform_routing and not (
                routing.get('command_endpoint') and routing.get('control_endpoint')):
            raise RuntimeError(
                'platform command admission is required for every robot write; '
                'refusing a direct RAP motion RPC')
        if not routing:
            return self.client._raw_motion
        key = tuple(sorted((str(k), str(v)) for k, v in routing.items()))
        with self._lock:
            if self._wrapped is None or self._key != key:
                if self._wrapped is not None:
                    self._wrapped.close()
                from cerebellum_robot import platform_commands
                self._wrapped = platform_commands.Motion(
                    self.client.address, self.client._raw_motion, **routing)
                self._key = key
            return self._wrapped

    def ExecuteAction(self, requests, **kwargs):
        return self._stub().ExecuteAction(requests, **kwargs)

    def Control(self, request, **kwargs):
        return self._stub().Control(request, **kwargs)

    def PlanAction(self, request, **kwargs):
        # Planning is a read-only contract probe and never sends an action.
        return self.client._raw_motion.PlanAction(request, **kwargs)

    def close(self):
        with self._lock:
            wrapped, self._wrapped = self._wrapped, None
            self._key = None
        if wrapped is not None:
            wrapped.close()


class _RoutedEnv:
    """Route Env reset/recording writes; keep Describe/GetState as direct reads."""

    def __init__(self, client):
        self.client = client
        self._lock = threading.Lock()
        self._wrapped = None
        self._key = None

    def _stub(self):
        routing = dict(self.client.command_routing or {})
        if self.client.require_platform_routing and not routing.get('env_endpoint'):
            raise RuntimeError(
                'platform command admission is required for every robot Env write; '
                'refusing a direct RAP environment RPC')
        if not routing:
            return self.client._raw_env
        key = tuple(sorted((str(k), str(v)) for k, v in routing.items()))
        with self._lock:
            if self._wrapped is None or self._key != key:
                if self._wrapped is not None:
                    self._wrapped.close()
                from cerebellum_robot import platform_commands
                self._wrapped = platform_commands.Env(
                    self.client.address, self.client._raw_env, **routing)
                self._key = key
            return self._wrapped

    def Describe(self, request, **kwargs):
        return self.client._raw_env.Describe(request, **kwargs)

    def GetState(self, request, **kwargs):
        return self.client._raw_env.GetState(request, **kwargs)

    def Reset(self, request, **kwargs):
        return self._stub().Reset(request, **kwargs)

    def SetRecording(self, request, **kwargs):
        return self._stub().SetRecording(request, **kwargs)

    def close(self):
        with self._lock:
            wrapped, self._wrapped = self._wrapped, None
            self._key = None
        if wrapped is not None:
            wrapped.close()


class RapClient:
    def __init__(self, endpoint: str, *, artifact_dir: Path, timeout_s=5.0,
                 observation_timeout_s=15.0, motion_timeout_s=120.0, connection_factory=None):
        self.address, secure = parse_endpoint(endpoint)
        self.timeout_s = timeout_s
        self.observation_timeout_s = observation_timeout_s
        self.motion_timeout_s = motion_timeout_s
        self.artifact_dir = Path(artifact_dir)
        # Set by platform_bridge once this client is embedded in the platform.
        self.require_platform_routing = False
        self.command_routing = None
        self._action_reference_lock = threading.Lock()
        options = [('grpc.max_receive_message_length', 16 * 1024 * 1024),
                   ('grpc.max_send_message_length', 16 * 1024 * 1024)]
        self.channel = (grpc.secure_channel(self.address, grpc.ssl_channel_credentials(), options=options)
                        if secure else grpc.insecure_channel(self.address, options=options))
        if connection_factory is None:
            self.state = rpc.StateStub(self.channel)
            self._raw_motion = rpc.MotionStub(self.channel)
            self._raw_env = rpc.EnvStub(self.channel)
        else:
            backend = connection_factory(self.channel)
            self.state, self._raw_motion, self._raw_env = backend.state, backend.motion, backend.env
        self.motion = _RoutedMotion(self)
        self.env = _RoutedEnv(self)
        try:
            self.description = as_dict(self.state.Describe(pb.DescribeRequest(), timeout=timeout_s))
            if self.description['protocol_version'] not in ('2','3'):
                raise ValueError('unsupported RAP protocol version: ' + self.description['protocol_version'])
            # MCP exposes RGB and calibration, not depth observations.
            # Filtering discovery also excludes default reads and explicit targets.
            self.description['capabilities'] = [cap for cap in self.description['capabilities']
                                                if cap['capability'] != 'depth']
            self.backend_description = copy.deepcopy(self.description)
            from .agent_contract import agent_capability
            self.action_defaults = {}
            views = []
            for advertised in self.description['capabilities']:
                view, defaults = agent_capability(advertised)
                views.append(view)
                if defaults:
                    self.action_defaults[(view['instance_id'], view['capability'])] = defaults
            self.description['capabilities'] = views
            self.capabilities = {}
            self.validators = {}
            for cap in self.description['capabilities']:
                key = (cap['instance_id'], cap['capability'])
                definition = cap['definition']
                if cap['capability'] == 'rgb_stream':
                    semantics = definition.get('semantics', {})
                    if isinstance(semantics.get('synchronization'), str):
                        semantics['synchronization'] = semantics['synchronization'].replace('RGBD', 'RGB')
                if not all(key) or key in self.capabilities or definition['kind'] not in {'action', 'state', 'observation'}:
                    raise ValueError(f'invalid or duplicate RAP capability: {key}')
                schema = definition['input']
                # Schemas are self-contained protocol data; never fetch external refs.
                self._check_refs(schema)
                Draft202012Validator.check_schema(schema)
                self.capabilities[key] = cap
                self.validators[key] = Draft202012Validator(schema)
            try:
                self.environment = as_dict(self.env.Describe(Empty(), timeout=timeout_s))
            except grpc.RpcError as exc:
                if exc.code() != grpc.StatusCode.UNIMPLEMENTED:
                    raise
                self.environment = None
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _check_refs(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {'$ref', '$dynamicRef'} and (not isinstance(item, str) or not item.startswith('#')):
                    raise ValueError('RAP schemas must use local references')
                RapClient._check_refs(item)
        elif isinstance(value, list):
            for item in value:
                RapClient._check_refs(item)

    def close(self):
        self.motion.close()
        self.env.close()
        self.channel.close()

    def set_command_routing(self, routing):
        """Install/replace the scoped platform worker credential for writes."""
        self.command_routing = dict(routing or {}) or None

    def describe(self):
        return copy.deepcopy({**self.description, 'endpoint': self.address, 'environment': self.environment})

    def status(self):
        result = self._status(pb.StatusRequest(), 'runtime')
        # A lost HTTP reply must not also lose the request ID needed by RAP's
        # existing action-status API. This is a pointer, never an outcome cache.
        with self._action_reference_lock:
            try:
                reference = json.loads((self.artifact_dir / 'last-action-reference.json').read_text())
            except (OSError, ValueError):
                reference = None
        if isinstance(reference, dict) and reference.get('rap_endpoint') == self.address:
            result['last_action_reference'] = reference
        return result

    def _save_action_reference(self, request_id, episode_id):
        reference = {'rap_endpoint': self.address, 'request_id': request_id,
                     'episode_id': episode_id, 'submitted_at_unix_ms': int(time.time() * 1000),
                     'note': 'Last submitted request on this gateway, not a completion result. '
                             'Check episode_id and query robot_get_action_status with request_id; '
                             'do not resubmit motion to recover a lost reply.'}
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        target = self.artifact_dir / 'last-action-reference.json'
        temporary = target.with_name('.action-reference-' + uuid.uuid4().hex + '.tmp')
        with self._action_reference_lock:
            try:
                temporary.write_text(json.dumps(reference))
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)

    def _status(self, request, kind):
        stream = self.state.GetStatus(request, timeout=self.timeout_s)
        try:
            response = next(stream)
            if response.WhichOneof('result') != kind:
                raise RuntimeError(f'RAP returned no {kind} status')
            return self._action_result(getattr(response, kind)) if kind == 'action' else as_dict(getattr(response, kind))
        except StopIteration as exc:
            raise RuntimeError('RAP returned no status snapshot') from exc
        finally:
            stream.cancel()

    def _control(self, request, kind, timeout):
        response = self.motion.Control(request, timeout=timeout)
        if response.WhichOneof('result') != kind:
            raise RuntimeError(f'RAP returned no {kind} control result')
        return self._action_result(getattr(response, kind)) if kind == 'action' else as_dict(getattr(response, kind))

    def health(self):
        return self.status()

    def _refs(self, targets, kinds):
        if targets is None or targets == []:
            targets = [{'instance_id': i, 'capability': c} for (i, c), cap in self.capabilities.items()
                       if cap['definition']['kind'] in kinds]
        if not isinstance(targets, list) or not targets:
            raise ValueError('no readable targets')
        refs, seen = [], set()
        for item in targets:
            if not isinstance(item, dict) or set(item) != {'instance_id', 'capability'}:
                raise ValueError('each target requires only instance_id and capability')
            key = (item['instance_id'], item['capability'])
            if key[1] == 'depth':
                raise ValueError('Depth is not exposed by this MCP. Use advertised RGB/state targets; camera_geometry provides calibration, not per-pixel depth.')
            if key in seen or key not in self.capabilities or self.capabilities[key]['definition']['kind'] not in kinds:
                raise ValueError(f'unsupported or duplicate read target: {key}')
            seen.add(key)
            refs.append(pb.TargetRef(**item))
        return refs

    def read(self, *, observation=False, targets=None, max_age_ms=500, max_skew_ms=100):
        refs = self._refs(targets, {'state', 'observation'} if observation and targets else
                          {'observation'} if observation else {'state'})
        accept_cached = (max_age_ms == 0 and
            self.description.get('read_cache_policy') == 'explicit_accept_cached' and
            (self.environment or {}).get('backend') == 'robodojo')
        stream = self.state.Read(pb.ReadRequest(targets=refs, mode=pb.ONCE,
                                       accept_cached=accept_cached,
                                       max_age_ms=max_age_ms, max_skew_ms=max_skew_ms),
                        timeout=self.observation_timeout_s)
        try:
            frame = next(stream)
        except StopIteration as exc:
            raise RuntimeError('RAP returned no data frame') from exc
        finally:
            stream.cancel()
        expected = {(r.instance_id, r.capability) for r in refs}
        actual = [(s.target.instance_id, s.target.capability) for s in frame.samples]
        if len(actual) != len(expected) or set(actual) != expected:
            raise RuntimeError('RAP returned incomplete or duplicate samples')
        result = as_dict(frame)
        result['cache_policy'] = 'accept_cached' if accept_cached else ('backend_default' if max_age_ms == 0 else 'bounded_age')
        # Preserve all source timestamps, clock IDs, encoding and frame IDs.
        for sample, out in zip(frame.samples, result['samples']):
            cap = self.capabilities[(sample.target.instance_id, sample.target.capability)]
            out['profile'] = cap['definition']['profile']
            out['semantics'] = copy.deepcopy(cap['definition']['semantics'])
            if sample.WhichOneof('payload') == 'data':
                out.pop('data', None)  # keep binary image payloads out of JSON/base64 tool results
                suffix = {'jpeg': '.jpg', 'jpg': '.jpg', 'png': '.png'}.get(sample.encoding.lower(), '.bin')
                self.artifact_dir.mkdir(parents=True, exist_ok=True)
                path = self.artifact_dir / (uuid.uuid4().hex + suffix)
                path.write_bytes(sample.data)
                out.update(path=str(path.resolve()), byte_length=len(sample.data))
        return result

    def video_streams(self):
        host = urlsplit('grpc://' + self.address).hostname
        if ':' in host:
            host = '[' + host + ']'
        streams = []
        for cap in self.capabilities.values():
            for channel in cap.get('channels', []):
                item = {**channel, 'instance_id': cap['instance_id'], 'capability': cap['capability']}
                endpoint = channel['endpoint']
                if not urlsplit(endpoint).scheme:
                    # RAP WHEP channels declare an HTTP port; never infer readiness.
                    if channel['transport'].lower() != 'whep' or not channel['port']:
                        streams.append(item)
                        continue
                    endpoint = urlunsplit(('http', f'{host}:{channel["port"]}', '/' + endpoint.lstrip('/'), '', ''))
                item['url'] = endpoint
                streams.append(item)
        return {'streams': streams, 'status': self.status()}

    def validate_targets(self, targets):
        if not isinstance(targets, list) or not targets:
            raise ValueError('targets must be a non-empty list')
        # Reject NaN/Inf even where a permissive remote schema would accept them.
        json.dumps(targets, allow_nan=False)
        instances, selected = set(), {}
        for item in targets:
            if not isinstance(item, dict) or set(item) != {'instance_id', 'capability', 'action'}:
                raise ValueError('each action target requires instance_id, capability and action')
            key = (item['instance_id'], item['capability'])
            cap = self.capabilities.get(key)
            if cap is None or cap['definition']['kind'] != 'action':
                raise ValueError(f'action capability not advertised: {key}')
            if item['instance_id'] in instances:
                raise ValueError('action targets must have distinct device instances')
            instances.add(item['instance_id'])
            self.validators[key].validate(item['action'])
            selected.setdefault(item['capability'], set()).add(item['instance_id'])
        for item in targets:
            cap = self.capabilities[(item['instance_id'], item['capability'])]
            semantics = cap['definition']['semantics']
            chosen = selected[item['capability']]
            required = semantics.get('required_instances')
            groups = semantics.get('target_groups')
            if required and chosen != set(required):
                raise ValueError(f'{item["capability"]} requires synchronized instances {required}')
            if groups and chosen not in [set(g) for g in groups]:
                raise ValueError(f'{item["capability"]} requires a declared target group: {groups}')

    def execute(self, targets, *, confirm_motion=False, request_id='', call=None):
        return self.execute_batches([targets], confirm_motion=confirm_motion, request_id=request_id, call=call)

    def execute_batches(self, batches, *, confirm_motion=False, request_id='', call=None, expected_episode_id=''):
        if not batches:
            raise ValueError('at least one action batch is required')
        batches = copy.deepcopy(batches)
        for batch in batches:
            for item in batch:
                defaults = self.action_defaults.get((item.get('instance_id'), item.get('capability')), {})
                for key, value in defaults.items():
                    item['action'].setdefault(key, value)
        identity = None
        for targets in batches:
            self.validate_targets(targets)
            current = [(t['instance_id'], t['capability']) for t in targets]
            if identity is not None and current != identity:
                raise ValueError('target identities and order must remain fixed within an action stream; use separate execute_action calls (optionally in execute_policy) when changing capability or target')
            identity = current
        episode_id = expected_episode_id
        if expected_episode_id:
            if self.environment is None:
                raise ValueError('expected_episode_id requires RAP Env')
            state = self.env_state()
            if state.get('episode_id') != expected_episode_id:
                raise ValueError('stale episode; infer again before executing')
            if state.get('state', state).get('done'):
                raise ValueError('episode is done; reset and infer again')
        request_id = request_id or str(uuid.uuid4())
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128 or not request_id.strip():
            raise ValueError('request_id must contain 1..128 characters')
        def messages(targets):
            return [pb.ActionTarget(instance_id=item['instance_id'], capability=item['capability'],
                                    action=item['action']) for item in targets]

        if not confirm_motion:
            try:
                planning = as_dict(self.motion.PlanAction(pb.PlanRequest(
                    targets=messages(batches[0]), expected_episode_id=expected_episode_id),
                    timeout=self.motion_timeout_s))
                validation = 'device plan from current measured state'
            except grpc.RpcError as exc:
                if exc.code() != grpc.StatusCode.UNIMPLEMENTED:
                    raise
                planning = {'ok': None, 'required_steps': None, 'remaining_steps': None,
                            'reason': 'RAP backend does not implement PlanAction'}
                validation = 'schema and target groups only'
            return {'executed': False, 'requires_confirmation': True, 'request_id': request_id,
                    'targets': copy.deepcopy(batches[0]), 'batch_count': len(batches),
                    'batches': copy.deepcopy(batches), 'validation': validation,
                    'planning': {**planning, 'batch_index': 0, 'unplanned_batches': len(batches) - 1}}

        def inputs():
            for sequence, targets in enumerate(batches, 1):
                yield pb.ActionInput(request_id=request_id, targets=messages(targets), sequence=sequence,
                                     input_timeout_ms=2000)
        if not episode_id and self.environment is not None:
            episode_id = self.env_state().get('episode_id', '')
        # Persist before dispatch, including when RAP never returns an accepted
        # event. Reuse RAP State.GetStatus for recovery; never replay ExecuteAction.
        self._save_action_reference(request_id, episode_id)
        stream = None
        terminal = None
        feedback = []
        try:
            stream = self.motion.ExecuteAction(inputs(), timeout=self.motion_timeout_s)
            if call is not None:
                call.bind(stream)
            for event in stream:
                if event.type == 'progress':
                    feedback.append(as_dict(event.action))
                if event.action.status in {'succeeded', 'failed', 'cancelled'}:
                    terminal = self._action_result(event.action)
            if terminal is None:
                raise RuntimeError(f'RAP action stream ended without terminal status; query request_id={request_id}')
            return {'executed': True, 'ok': terminal['status'] == 'succeeded', **terminal, 'feedback': feedback}
        except grpc.RpcError as exc:
            raise RuntimeError(f'RAP action transport failed; outcome may be uncertain; query request_id={request_id}: {exc.code().name}') from exc
        finally:
            if stream is not None:
                stream.cancel()

    @staticmethod
    def query(action_id='', request_id=''):
        if bool(action_id) == bool(request_id):
            raise ValueError('supply exactly one of action_id and request_id; '
                             'recover a lost request_id from robot_status.last_action_reference '
                             'and check its episode_id before querying')
        return pb.ActionQuery(**({'action_id': action_id} if action_id else {'request_id': request_id}))

    def _action_result(self, status):
        result = as_dict(status)
        recording = result.get('result', {}).get('recording')
        if recording is not None:
            # Paths belong to this RAP worker, not the MCP/DSH filesystem.
            recording['rap_endpoint'] = self.address
            recording['storage'] = 'rap_server'
        return result

    def action_status(self, action_id='', request_id=''):
        return self._status(pb.StatusRequest(action=self.query(action_id, request_id)), 'action')

    def cancel(self, action_id='', request_id=''):
        return self._control(pb.ControlRequest(cancel=self.query(action_id, request_id)), 'action', self.motion_timeout_s)

    def pause(self, action_id, paused):
        return self._control(pb.ControlRequest(**{'pause' if paused else 'resume': self.query(action_id)}),
                             'action', self.timeout_s)

    def stop(self, reason='mcp_safe_stop'):
        self._control(pb.ControlRequest(stop=pb.StopRequest(reason=reason)), 'stopped', self.motion_timeout_s)
        return {'ok': True}

    def env_state(self, include_score=False):
        snapshot = self.env.GetState(pb.EnvStateRequest(include_score=include_score), timeout=self.timeout_s)
        if include_score and not snapshot.HasField('score'):
            raise RuntimeError('RAP returned no requested environment score')
        return as_dict(snapshot)

    def start_recording(self):
        return as_dict(self.env.SetRecording(pb.RecordingRequest(enabled=True), timeout=self.motion_timeout_s))

    def stop_recording(self):
        return as_dict(self.env.SetRecording(pb.RecordingRequest(enabled=False), timeout=self.motion_timeout_s))

    def env_score(self):
        return self.env_state(include_score=True)['score']

    def reset(self, *, confirm_motion=False, request_id='', seed=None, task='', expected_episode_id='', options=None):
        if self.environment is None:
            raise ValueError('backend does not implement RAP Env')
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2**63 - 1):
            raise ValueError('seed must be a nonnegative int64')
        request_id = request_id or str(uuid.uuid4())
        if not 1 <= len(request_id) <= 128 or not request_id.strip():
            raise ValueError('request_id must contain 1..128 characters')
        options = {} if options is None else copy.deepcopy(options)
        schema = self.environment.get('reset_options', {'type': 'object', 'additionalProperties': False})
        self._check_refs(schema)
        Draft202012Validator.check_schema(schema)
        json.dumps(options, allow_nan=False)
        error = next(Draft202012Validator(schema).iter_errors(options), None)
        if error:
            raise ValueError(f'reset options: {error.message}')
        values = dict(request_id=request_id, task=task, expected_episode_id=expected_episode_id, options=options)
        if seed is not None:
            values['seed'] = seed
        if not confirm_motion:
            return {'executed': False, 'requires_confirmation': True, **values}
        # Reset is not undone by RPC cancellation; retain its ID for retry/reconciliation.
        try:
            result = as_dict(self.env.Reset(pb.EnvResetRequest(**values), timeout=self.motion_timeout_s))
        except grpc.RpcError as exc:
            raise RuntimeError(f'RAP reset failed or outcome uncertain; retain request_id={request_id}: {exc.code().name}') from exc
        return {'executed': True, 'request_id': request_id, 'environment': result}
