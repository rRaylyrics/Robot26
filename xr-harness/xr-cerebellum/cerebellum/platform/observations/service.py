"""One platform owner of RAP observation sources, shared by all consumers.

Sources are keyed by connection/instance/capability, rather than the application
that happens to request them. A consumer never opens an upstream connection.
"""
from __future__ import annotations

from cpu_accounting import cpu_scope
import base64

from contextlib import contextmanager, nullcontext
import io
import math
import threading
import time
from urllib.parse import urljoin, urlsplit

import grpc
from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_connection import Connection as RapConnection
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from .store import Store, SourceKey, ObservationError
from .whep import _WhepStreams
from .admission import Admission
from .demand import Demand
from .budget import QueueBudget, ConversionBudget


RAP_QUOTA_CODE = 'rap_resource_exhausted'
# Fixed, short, and attributable: the upstream detail is known, but arbitrary
# gRPC text must not become the platform's status contract.
RAP_QUOTA_DETAIL = 'RAP State.Read stream quota exhausted'
_RAP_QUOTA_MARKERS = (
    'at most eight data streams', 'at most sixteen Read streams',
    'data Read subscription capacity exceeded', 'shared read source capacity exceeded',
    'read buffer byte budget exceeded',
)
_RAP_QUOTA_REASONS = frozenset({'data_read_limit', 'read_source_limit', 'read_buffer_limit'})


def _rgb_array(frame):
    # PyAV 17 retains a swscale context on each VideoFrame. Its automatic
    # scaling pool otherwise creates one CPU-sized pool per cached frame.
    # Source/consumer concurrency already belongs to our conversion budget.
    try:
        return frame.to_ndarray(format='rgb24', threads=1)
    except TypeError as exc:
        if "unexpected keyword argument 'threads'" not in str(exc):
            raise
        # Older supported PyAV releases do not expose this scaling option.
        return frame.to_ndarray(format='rgb24')


def _is_quota_rejection(exc):
    """Identify resource limits that can clear after bounded backoff."""
    if exc.code() != grpc.StatusCode.RESOURCE_EXHAUSTED:
        return False
    trailers = getattr(exc, 'trailing_metadata', None)
    reason = next((value for key, value in (trailers() or ()) if key == 'rap-error-reason'), None) if callable(trailers) else None
    if reason is not None:
        return reason in _RAP_QUOTA_REASONS
    details = getattr(exc, 'details', None)
    return any(str(details() if callable(details) else '').startswith(marker) for marker in _RAP_QUOTA_MARKERS)


class Device:
    def __init__(self, address, channel_factory=grpc.insecure_channel):
        self.channel = channel_factory(address)
        self.connection = RapConnection(self.channel, metrics_peer=address)
        self.state = self.connection.state
        self.lock = threading.Lock()
        self.description = None

    def describe(self, timeout=3):
        with self.lock:
            if self.description is None:
                description = self.state.Describe(pb.DescribeRequest(), timeout=timeout)
                if description.protocol_version not in ('2','3'):
                    raise ValueError('unsupported RAP protocol')
                self.description = description
            return self.description


class Service:
    def __init__(self, *, allowed, device_factory=Device, media_factory=None,
                 store=None, consumer_budget=None, conversion_budget=None, max_frame_bytes=32*1024*1024, conversion_wait_s=1.0, sample_hz=30, idle_timeout_s=30, source_limit=256, device_source_limit=64, quota_backoff_s=(.2,.4,.8,1.6,2.0), media_retry_s=30):
        if not math.isfinite(idle_timeout_s) or idle_timeout_s <= 0:
            raise ValueError("invalid idle timeout")
        if (not isinstance(conversion_wait_s,(int,float)) or isinstance(conversion_wait_s,bool)
                or not math.isfinite(conversion_wait_s) or conversion_wait_s < 0):
            raise ValueError("invalid conversion wait")
        if any(not isinstance(value,int) or value<1 for value in (source_limit,device_source_limit)):
            raise ValueError("invalid source limit")
        if (not isinstance(quota_backoff_s,(tuple,list)) or not quota_backoff_s
                or any(not isinstance(value,(int,float)) or isinstance(value,bool)
                       or not math.isfinite(value) or value <= 0
                       for value in quota_backoff_s)):
            raise ValueError("invalid quota backoff")
        self.quota_backoff_s=tuple(float(value) for value in quota_backoff_s)
        if (not isinstance(media_retry_s,(int,float)) or isinstance(media_retry_s,bool)
                or not math.isfinite(media_retry_s) or media_retry_s <= 0):
            raise ValueError('invalid media retry interval')
        self.media_retry_s=float(media_retry_s)
        self.source_limit,self.device_source_limit=source_limit,device_source_limit
        self.idle_timeout_s=idle_timeout_s
        self.last_requested={}
        self.source_requested={}
        self.retiring_sources=set()
        self.allowed = allowed
        self.device_factory = device_factory
        self.media_factory = media_factory or (lambda urls,frame_observer:
            _WhepStreams(urls,frame_observer=frame_observer,retain_frames=False))
        self.store = store or Store()
        self.consumer_budget = consumer_budget or QueueBudget()
        self.conversion_budget = conversion_budget or ConversionBudget()
        if not isinstance(max_frame_bytes,int) or isinstance(max_frame_bytes,bool) or max_frame_bytes<1:
            raise ValueError('invalid frame byte limit')
        self.max_frame_bytes=max_frame_bytes
        self.conversion_wait_s=float(conversion_wait_s)
        self.sample_hz = sample_hz
        self.lock = threading.RLock()
        self.devices = {}
        self.admissions = {}
        self.workers = {}
        self.source_stops = {}
        self.demands = {}
        self._read_holds = {}
        self.active_rates = {}
        self.continuous_reads = set()
        self.rate_restarts = {}
        self.retiring = set()
        self.suspended = {}
        self.calls = {}
        self.quality_captures = {}
        self.status_pending = {}
        self.display_status = {}
        self.native_pending = {}
        self.media = {}
        self.histories = {}
        self.history_tokens = {}
        self.history_rings = {}
        self.stop_event = threading.Event()
        self.stats = {'upstream_reads': 0, 'media_sources': 0, 'fallbacks': 0,
                      'fallback_reason': '', 'fallback_detail': '', 'fallback_reasons': {},
                      'capacity_polls': 0, 'quota_exhausted': 0, 'quota_backoff_s': 0.0}
        self.maintenance=threading.Thread(target=self._maintain,daemon=True,name='observation-lifecycle')
        self.maintenance.start()

    def device(self, address):
        if address not in set(self.allowed()):
            raise ObservationError('unregistered_device')
        with self.lock:
            if self.stop_event.is_set():
                raise ObservationError('closed')
            if address in self.suspended:
                raise ObservationError('device_reset_failed' if self.suspended[address] == 'environment reset failed' else 'device_suspended',self.suspended[address])
            if address in self.retiring:
                raise ObservationError('device_refreshing')
            if address not in self.devices:
                self.devices[address] = self.device_factory(address)
                self.admissions[address] = Admission()
                self.last_requested[address]=time.monotonic()
            return self.devices[address]

    def source_generations(self, address, *, targets=None):
        """Read resident epochs without connecting to the robot."""
        target_set = frozenset(targets) if targets is not None else None
        if address not in set(self.allowed()):
            raise ObservationError('unregistered_device')
        with self.lock:
            if self.stop_event.is_set():
                raise ObservationError('closed')
            if address in self.suspended:
                raise ObservationError('device_reset_failed' if self.suspended[address] == 'environment reset failed' else 'device_suspended', self.suspended[address])
            if address in self.retiring:
                raise ObservationError('device_refreshing')
            sources = [s for s in self.store.status()
                       if s['connection'] == address and not s.get('variant')
                       and (target_set is None or (s['instance'], s['capability']) in target_set)]
            if not sources:
                raise ObservationError('source_unavailable')
            failed = next((s for s in sources if s['error']), None)
            if failed is not None:
                code = failed.get('error_code') or 'source_unavailable'
                if code == 'source_unavailable':
                    raise ObservationError('source_unavailable')
                raise ObservationError(code, failed.get('error_detail') or code)
            return sorted([[s['instance'], s['capability'], s['epoch']] for s in sources])

    def describe(self, address, timeout=3):
        device=self.device(address)
        self.touch(address)
        description = device.describe(timeout)
        if description.protocol_version == '2':
            with self.lock:
                if self.devices.get(address) is device:
                    self.admissions[address].use_legacy_read_limit()
        return description

    def raw_description(self, address, timeout=3):
        device=self.device(address)
        self.describe(address,timeout)
        value=device.state.RawDescription()
        return value.SerializeToString() if value is not None else b''

    @cpu_scope("observation")
    def native_read(self, address, request, *, timeout=3, exact=False):
        """Bounded, option-aware native metadata reads through the shared Store.

        Only the resident owner opens RAP Read. Original sample headers/values
        survive caching; receipt freshness never invents a sensor timestamp.
        State/observation subscriptions retain their existing shared producers.
        """
        import hashlib
        from concurrent.futures import Future
        from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
        if request.mode != v3.ONCE or request.HasField('operation') or not 1 <= len(request.targets) <= 32:
            raise ObservationError('native_metadata_once_required')
        deadline = time.monotonic() + timeout
        device = self.device(address)
        self.describe(address, timeout)
        connection = device.state.c
        legacy=connection.version=='2'
        if exact and legacy:
            raise ObservationError('read_options_unsupported', 'RAP v3 is required for Read.options')
        if legacy:
            # Compatibility is owned by this same resident connection. A v2
            # Env header has no source clock; keep that absence explicit.
            caps={('environment',name):v3.CapabilityInstance(instance_id='environment',capability=name,
                definition=v3.CapabilityDefinition(kind='service',access='read')) for name in ('state','description')}
        else:
            caps = {(c.instance_id,c.capability):c for c in connection.description.capabilities}
        targets = [(t.instance_id,t.capability) for t in request.targets]
        if len(set(targets)) != len(targets): raise ObservationError('duplicate_native_target')
        for target in targets:
            cap = caps.get(target)
            if cap is None or cap.definition.access != 'read':
                raise ObservationError('capability_unavailable')
            if legacy and request.options.fields:
                # v2 can only translate the documented environment-state flag.
                if (target != ('environment', 'state') or set(request.options) != {'include_score'}
                        or not isinstance(request.options['include_score'], bool)):
                    raise ObservationError('read_options_unsupported')
        result = v3.DataFrame()
        sensors = [t for t in request.targets if t.instance_id != 'environment'
                   and caps[(t.instance_id,t.capability)].definition.kind in ('state','observation')]
        if exact:
            # Run the original MCP query on the resident connection. The native
            # provider applies options, sample age and cross-target skew together
            # and coalesces identical reads when its binding allows sharing.
            from cerebellum_robot.rap_connection import native_read_once
            self.touch(address)
            with self.lock:
                if self.devices.get(address) is not device:
                    raise ObservationError('source_replaced')
                admission = self.admissions[address]
            with admission.poll(self.stop_event):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('native read deadline exceeded')
                frame = native_read_once(connection.stub, request, timeout=remaining)
            with self.lock:
                if self.devices.get(address) is not device:
                    raise ObservationError('source_replaced')
            return frame
        if sensors:
            if request.options.fields:
                raise ObservationError('sensor_options_require_observation_contract')
            frame=self.snapshot(address,pb.ReadRequest(mode=pb.ONCE,
                targets=[pb.TargetRef(instance_id=t.instance_id,capability=t.capability) for t in sensors],
                max_age_ms=request.max_age_ms,max_skew_ms=request.max_skew_ms),timeout=timeout)
            result.samples.extend(v3.DataFrame.FromString(frame.SerializeToString()).samples)
        for target in request.targets:
            if target in sensors: continue
            remaining=deadline-time.monotonic()
            if remaining <= 0: raise TimeoutError('native metadata deadline exceeded')
            query = v3.ReadRequest.FromString(request.SerializeToString())
            del query.targets[:]
            query.targets.add().CopyFrom(target)
            # Max age is a consumer budget, not a distinct producer identity.
            age = min(1., max(0., request.max_age_ms / 1000.))
            query.max_age_ms = 0
            variant = 'native:' + hashlib.sha256(query.SerializeToString(deterministic=True) +
                caps[(target.instance_id,target.capability)].binding_digest.encode()).hexdigest()
            key = SourceKey(address,target.instance_id,target.capability,variant)
            self.touch(address)
            with self.lock:
                if self.devices.get(address) is not device: raise ObservationError('source_replaced')
                now = time.monotonic()
                self.source_requested[key] = now
                epoch = self.store.sources.get(key)
                if epoch is None:
                    if len(self.source_stops) >= self.source_limit or sum(k.connection == address for k in self.source_stops) >= self.device_source_limit:
                        raise ObservationError('source_capacity')
                    epoch_id = self.store.begin(key)
                    self.source_stops[key] = threading.Event()
                else:
                    epoch_id = epoch.epoch
                try:
                    cached = self.store.snapshot([key],max_age_s=age,timeout_s=0)[0] if age else None
                except ObservationError:
                    cached = None
                if cached is not None:
                    frame = v3.DataFrame.FromString(cached.payload)
                    if len(request.targets)==1: return frame
                    result.samples.extend(frame.samples)
                    continue
                pending_key = (id(device),key,epoch_id)
                future = self.native_pending.get(pending_key)
                owner = future is None
                if owner:
                    if len(self.native_pending) >= 64: raise ObservationError('native_read_capacity')
                    future = Future()
                    self.native_pending[pending_key] = future
                admission = self.admissions[address]
            if owner:
                call = None
                try:
                    with admission.poll(self.stop_event):
                        remaining=max(.001,deadline-time.monotonic())
                        if legacy:
                            from google.protobuf.empty_pb2 import Empty
                            from google.protobuf.json_format import ParseDict
                            frame=v3.DataFrame()
                            sample=frame.samples.add(target=target,timestamp_source='legacy_environment_metadata')
                            if target.capability=='description':
                                value=connection.env.Describe(Empty(),timeout=remaining)
                                sample.values.CopyFrom(value)
                            else:
                                value=connection.env.GetState(pb.EnvStateRequest(include_score=(
                                    query.options['include_score'] if 'include_score' in query.options else False)),timeout=remaining)
                                ParseDict(MessageToDict(value,preserving_proto_field_name=True),sample.values)
                        else:
                            call = connection.stub.Read(query,timeout=remaining)
                            frame = next(call)
                    if len(frame.samples) != 1 or (frame.samples[0].target.instance_id,frame.samples[0].target.capability) != (target.instance_id,target.capability):
                        raise ObservationError('native_target_mismatch')
                    data = frame.SerializeToString()
                    sample = frame.samples[0]
                    with self.lock:
                        if self.devices.get(address) is not device: raise ObservationError('source_replaced')
                        published = self.store.publish(key,epoch_id,data,size=len(data),
                            timestamp_ns=sample.timestamp_unix_ns,clock_id=sample.clock_id,
                            timestamp_source=sample.timestamp_source)
                        if published is None: raise ObservationError('source_replaced')
                    future.set_result(data)
                except BaseException as exc:
                    self.store.fail(key,epoch_id,str(exc))
                    future.set_exception(exc)
                finally:
                    if call is not None: call.cancel()
                    with self.lock: self.native_pending.pop(pending_key,None)
            data = future.result(timeout=max(.001,deadline-time.monotonic()))
            with self.lock:
                current = self.store.sources.get(key)
                if self.devices.get(address) is not device or current is None or current.epoch != epoch_id:
                    raise ObservationError('source_replaced')
            frame=v3.DataFrame.FromString(data)
            if len(request.targets)==1: return frame
            result.samples.extend(frame.samples)
        ordered={(s.target.instance_id,s.target.capability):s for s in result.samples}
        del result.samples[:]
        result.samples.extend(ordered[target] for target in targets)
        return result

    def inspect_state(self,address,request,*,timeout=3):
        """Explicit inspector snapshot, kept outside fresh observation storage.

        A completed-step simulator may have an old but meaningful last state.
        This bounded ONCE read uses the resident connection, preserves every
        source timestamp and never seeds model/recorder subscriptions.
        """
        if request.mode!=pb.ONCE or not 1<=len(request.targets)<=32:
            raise ObservationError('inspection_once_required')
        keys=[(t.instance_id,t.capability) for t in request.targets]
        if len(set(keys))!=len(keys):raise ObservationError('duplicate_inspection_target')
        device=self.device(address)
        for target in request.targets:
            cap=self._capability(address,target,timeout)
            if cap.definition.kind!='state':raise ObservationError('inspection_state_required')
        query=pb.ReadRequest.FromString(request.SerializeToString())
        query.max_age_ms=0
        self.touch(address)
        with self.lock:admission=self.admissions[address]
        call=None
        try:
            with admission.poll(self.stop_event):
                call=device.state.Read(query,timeout=timeout)
                frame=next(call)
            actual=[(s.target.instance_id,s.target.capability) for s in frame.samples]
            if len(actual)!=len(keys) or set(actual)!=set(keys):
                raise ObservationError('inspection_target_mismatch')
            if self.device(address) is not device:raise ObservationError('source_replaced')
            return frame
        finally:
            if call is not None:call.cancel()

    def touch(self,address,keys=(),*,rate_hz=None):
        """Consumers, not reconnecting upstreams, keep a device subscription live."""
        with self.lock:
            if address in self.devices:
                self.last_requested[address]=time.monotonic()
                for key in keys:
                    if key in self.workers:
                        self.source_requested[key]=time.monotonic()
                        if key in self.demands:
                            self.demands[key].renew(self.sample_hz if rate_hz is None else rate_hz)

    def resource_snapshot(self):
        """Read local accounting without acquiring a source or touching its lease."""
        with self.lock:
            admissions = dict(self.admissions)
            media = set(self.media)
            read_rates = {key: self.active_rates[key] for key in self.continuous_reads}
            counters = dict(self.stats)
            history_rings = dict(self.history_rings)
        queues = self.consumer_budget.status()
        conversion = self.conversion_budget.status()
        sources = self.store.status(include_rate=True)
        for row in sources:
            key = SourceKey(row["connection"], row["instance"], row["capability"], row["variant"])
            row["transport"] = "WHEP" if key in media else "RAP"
            row["subscription_hz"] = read_rates.get(key)
        return {
            "sources": sources, "source_limit": self.source_limit,
            "store_limit_bytes": self.store.total_bytes, "device_limit_bytes": self.store.device_bytes,
            "source_window_s": self.store.window_s,
            "history": {address: ring.stats() for address, ring in history_rings.items()},
            "queues": queues, "conversion": conversion,
            "admission": {addr: state.status() for addr, state in admissions.items()},
            "fallbacks": counters.get("fallbacks", 0), "quota_exhausted": counters.get("quota_exhausted", 0),
        }

    def status(self,address,request,timeout=3,*,display_max_age_s=0):
        """Coalesce status reads. Only UI occupancy can reuse a recent result.

        Full runtime and operation status stay fresh for control consumers.
        Stop confirmation remains a fresh read owned by the command gateway.
        """
        from concurrent.futures import Future
        if request.mode not in (pb.STATUS_ONCE,pb.WATCH):
            raise ValueError('invalid status mode')
        query=pb.StatusRequest.FromString(request.SerializeToString())
        query.mode=pb.STATUS_ONCE
        if query.WhichOneof('query') is None: query.runtime.SetInParent()
        device=self.device(address)
        self.touch(address)
        summary = display_max_age_s > 0 and query.WhichOneof('query') == 'runtime'
        key=(address,id(device),query.SerializeToString(deterministic=True),summary)
        with self.lock:
            if self.devices.get(address) is not device: raise ObservationError('device_refreshing')
            cached = self.display_status.get(address) if summary else None
            if cached and time.monotonic() - cached[0] < display_max_age_s:
                return pb.StatusResponse.FromString(cached[1])
            future=self.status_pending.get(key)
            owner=future is None
            if owner:
                if len(self.status_pending)>=64 or sum(k[0]==address for k in self.status_pending)>=16:
                    raise ObservationError('status_capacity')
                future=Future()
                self.status_pending[key]=future
        if owner:
            call=None
            try:
                kwargs = {"summary": True} if summary else {}
                call=device.state.GetStatus(query,timeout=timeout,**kwargs)
                result=next(call)
                expected=query.WhichOneof('query')
                if result.WhichOneof('result')!=expected:
                    raise ObservationError('invalid_status_response')
                with self.lock:
                    if self.devices.get(address) is not device or self.stop_event.is_set():
                        raise ObservationError('source_replaced')
                    encoded = result.SerializeToString()
                    if summary:
                        self.display_status[address] = (time.monotonic(), encoded)
                    future.set_result(encoded)
            except StopIteration:
                future.set_exception(ObservationError('missing_status_response'))
            except grpc.RpcError as exc:
                future.set_exception(ObservationError('status_'+exc.code().name.lower(),str(exc)))
            except Exception as exc:
                future.set_exception(exc)
            finally:
                if call is not None: call.cancel()
                with self.lock:
                    if self.status_pending.get(key) is future: self.status_pending.pop(key,None)
        return pb.StatusResponse.FromString(future.result(timeout=timeout))

    def _capability(self, address, target, timeout):
        description = self.describe(address, timeout)
        cap = next((c for c in description.capabilities
                    if (c.instance_id,c.capability)==(target.instance_id,target.capability)),None)
        if cap is None or cap.definition.kind not in ('state','observation'):
            raise ObservationError('capability_unavailable:'+target.instance_id+'.'+target.capability)
        return cap

    def ensure(self, address, target, timeout=3, *, rate_hz=None):
        device=self.device(address)
        cap = self._capability(address,target,timeout)
        from . import quality_capture
        group = quality_capture.collection(self.describe(address, timeout))
        if group is not None and (group.instance_id, group.capability) == (target.instance_id, target.capability):
            sample = quality_capture.acquire(self, address, group, timeout)
            return sample.source
        key = SourceKey(address,target.instance_id,target.capability)
        with self.lock:
            if self.devices.get(address) is not device:
                raise ObservationError('device_refreshing')
            if key not in self.workers and (len(self.source_stops)>=self.source_limit or
                    sum(k.connection==address for k in self.source_stops)>=self.device_source_limit):
                raise ObservationError("source_capacity")
            if key in self.retiring_sources:
                raise ObservationError("source_refreshing")
            self.source_requested[key]=time.monotonic()
            if key not in self.demands:
                limit=min(self.sample_hz,float(MessageToDict(cap.definition.semantics).get('max_rate_hz',20)))
                self.demands[key]=Demand(limit)
            self.demands[key].renew(self.sample_hz if rate_hz is None else rate_hz,
                ttl=max(self.demands[key].ttl, float(timeout) + .5))
            if key in self.workers:
                return key
            if self.stop_event.is_set() or address in self.retiring:
                raise ObservationError('device_refreshing')
            epoch = self.store.begin(key)
            source_stop=threading.Event()
            self.source_stops[key]=source_stop
            worker = threading.Thread(target=self._source, args=(key,epoch,cap,source_stop),
                                      daemon=True,name='observation-source')
            self.workers[key]=worker
            worker.start()
        return key

    def prepare_media(self, address, dimensions, *, timeout=10):
        """Wait for confirmed render dimensions in the shared camera sources.

        Called after a declared render-quality action acknowledges its capture.
        Only a mismatched media owner is nudged; state and other cameras keep
        their epochs. A changed decoded format starts a new source generation;
        reconnecting the same transport format does not replace the camera.
        """
        if (not isinstance(dimensions, dict) or not 1 <= len(dimensions) <= 16
                or not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or not math.isfinite(timeout) or not 0 < timeout <= 10):
            raise ValueError('invalid media readiness request')
        for instance, size in dimensions.items():
            if (not isinstance(instance, str) or not instance or not isinstance(size, dict)
                    or set(size) != {'width', 'height'} or any(isinstance(v, bool)
                    or not isinstance(v, (int, float)) or not math.isfinite(v)
                    or v != int(v) or not 0 < v <= 8192 for v in size.values())):
                raise ValueError('invalid media dimensions')
        deadline = time.monotonic() + timeout
        keys = {self.ensure(address, pb.TargetRef(instance_id=instance, capability='rgb'),
                            timeout=max(.001, deadline-time.monotonic())): size
                for instance, size in dimensions.items()}
        pending = dict(keys)
        nudged = set()
        while pending:
            self.device(address)  # fail closed on reset/retirement/shutdown
            for key, size in list(pending.items()):
                self.touch(address, [key])
                with self.lock:
                    if key in self.retiring_sources or key not in self.source_stops:
                        raise ObservationError('source_replaced')
                    media = self.media.get(key)
                try:
                    sample = self.store.snapshot([key], max_age_s=.5, timeout_s=0)[0]
                except ObservationError:
                    sample = None
                if sample is not None:
                    actual = sample.payload
                    if isinstance(actual, bytes):
                        from PIL import Image
                        item = pb.Sample.FromString(actual)
                        with Image.open(io.BytesIO(item.data)) as image:
                            actual = {'width': image.width, 'height': image.height}
                    if isinstance(actual, dict) and all(actual.get(k) == v for k, v in size.items()):
                        del pending[key]
                        continue
                # A stale old-format sample cannot release readiness, but the
                # already-running owner can still be told about the confirmed
                # native format change without waiting out its stall watchdog.
                reconnect = getattr(media, 'request_reconnect', None)
                if callable(reconnect) and key not in nudged:
                    reconnect(key.instance)
                    nudged.add(key)
            if not pending:
                return {'ready': True, 'cameras': sorted(dimensions)}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ObservationError('media_configuration_not_ready')
            self.stop_event.wait(min(.025, remaining))

    def _media_url(self,key,cap):
        if cap.definition.kind != 'observation':
            return None
        for channel in cap.channels:
            if channel.transport == 'whep':
                host=urlsplit('//'+key.connection).hostname
                host=f'[{host}]' if ':' in host else host
                return urljoin(f'http://{host}:{channel.port}/',channel.endpoint)
        # Some devices declare the media URI as a separate readable capability.
        description=self.describe(key.connection)
        stream_cap=next((c for c in description.capabilities
                         if c.instance_id==key.instance and c.capability=='rgb_stream'),None)
        if stream_cap and cap.capability=='rgb' and not MessageToDict(cap.definition.semantics).get('lossless',False):
            for channel in stream_cap.channels:
                if channel.transport=='whep':
                    host=urlsplit('//'+key.connection).hostname
                    host=f'[{host}]' if ':' in host else host
                    return urljoin(f'http://{host}:{channel.port}/',channel.endpoint)
            request=pb.ReadRequest(targets=[pb.TargetRef(instance_id=key.instance,capability='rgb_stream')])
            device=self.device(key.connection)
            with self.lock: admission=self.admissions[key.connection]
            with self.lock:
                stopped=self.source_stops.get(key,self.stop_event)
            deadline=time.monotonic()+10.
            while not stopped.is_set() and not self.stop_event.is_set():
                remaining=deadline-time.monotonic()
                if remaining<=0: return None
                try:
                    with admission.poll(stopped):
                        call=device.state.Read(request,timeout=min(3.,remaining))
                        try: frame=next(call)
                        finally: call.cancel()
                    break
                except grpc.RpcError as exc:
                    # A declared stream may be UNAVAILABLE while the new
                    # episode's encoder starts. Retry this read-only discovery,
                    # with one source owner and a cancellable, bounded budget.
                    if _is_quota_rejection(exc): return None
                    if exc.code()!=grpc.StatusCode.UNAVAILABLE: raise
                    stopped.wait(min(.25,max(0.,deadline-time.monotonic())))
            else:
                return None
            if frame.samples:
                value=MessageToDict(frame.samples[0].values)
                # The URI is a startup destination, not readiness proof. A
                # scene rebuild can return ready before its encoder warms up.
                # Let the single WHEP owner perform its bounded retry and wait
                # for actual frames; choosing RAP here would persist forever.
                url=value.get('endpoint',value.get('url',''))
                if isinstance(url,str) and url.startswith('/') and not url.startswith('//'):
                    port=value.get('port')
                    if (isinstance(port,(int,float)) and not isinstance(port,bool)
                            and port==int(port) and 0<port<65536 and '..' not in url.split('/')):
                        host=urlsplit('//'+key.connection).hostname
                        host=f'[{host}]' if ':' in host else host
                        url=urljoin(f'http://{host}:{int(port)}/',url)
                parsed=urlsplit(url)
                if (value.get('transport')=='whep' and parsed.scheme in ('http','https')
                        and parsed.hostname and not parsed.username and not parsed.password and not parsed.fragment):
                    return url
        return None

    def _startup_budget(self,media):
        """Read the transport's own bounded retry window, with a safe default."""
        budget=getattr(media,'startup_budget_s',None)
        if callable(budget):
            try: value=float(budget())
            except (TypeError,ValueError): value=0.0
            if math.isfinite(value) and value>0: return value
        return _WhepStreams.startup_budget_s()

    def _wait_media_ready(self,media,source_stop,timeout):
        """Wait for media readiness; retirement/close cancels the wait."""
        deadline=time.monotonic()+max(0.0,float(timeout))
        while not source_stop.is_set() and not self.stop_event.is_set():
            if getattr(media,'ready',None): return True
            remaining=deadline-time.monotonic()
            if remaining<=0: return bool(getattr(media,'ready',None))
            # Small slices keep a retired source from waiting on a receiver
            # that does not wake its own waiters. The receiver is still the
            # only WHEP owner until this method returns.
            waited=media.wait_some(min(remaining,.2))
            if getattr(media,'ready',None): return True
            stop=getattr(media,'stop_event',None)
            if stop is not None and stop.is_set(): return False
            if not isinstance(waited,(int,float)) or waited<1.0:
                source_stop.wait(.01)
        return bool(getattr(media,'ready',None))

    def _record_fallback(self,key,epoch,reason,detail=''):
        with self.lock:
            self.stats['fallbacks']+=1
            self.stats['fallback_reason']=reason
            self.stats['fallback_detail']=str(detail)
            reasons=self.stats.setdefault('fallback_reasons',{})
            reasons[reason]=reasons.get(reason,0)+1
        if epoch is not None:
            self.store.fail(key,epoch,reason)

    @staticmethod
    def _media_stop_confirmed(media):
        """Did the transport owner prove that it released its upstream session?

        A plain ``stop()`` return is not enough: the WHEP receiver joins its
        thread with a timeout and can still be inside ``pc.close()``/WHEP
        DELETE. Starting RAP at that point would leave two upstream owners for
        one capability. Prefer the transport's explicit stopped event, then a
        joined thread, then the legacy stop token (fake transports in tests).
        """
        stopped=getattr(media,'stopped_event',None)
        if stopped is not None:
            return bool(stopped.is_set())
        thread=getattr(media,'thread',None)
        if thread is not None:
            return not thread.is_alive()
        stop_event=getattr(media,'stop_event',None)
        return bool(stop_event is not None and stop_event.is_set())

    def _release_media(self,key,media):
        """Stop the WHEP owner and report whether ownership was relinquished.

        The media object stays registered when confirmation fails so a later
        retire/close can retry the stop. It is never replaced by a second WHEP
        instance for the same source while it may still be running.
        """
        try:
            result=media.stop()
        except Exception as exc:
            return False,f'stop raised {type(exc).__name__}: {exc}'
        confirmed=(result is True) or (result is not False and
                                        self._media_stop_confirmed(media))
        if confirmed:
            with self.lock:
                if self.media.get(key) is media: self.media.pop(key,None)
        return confirmed,''

    def _source(self,key,epoch,cap,source_stop):
        while not source_stop.is_set() and not self.stop_event.is_set():
            if not self._source_attempt(key,epoch,cap,source_stop):
                return
            # _source_attempt cancels/releases its RAP call before returning.
            # A format/clock change needs a new camera generation, but never a
            # second upstream owner or a receipt restamp of the old images.
            epoch=self._renew(key,source_stop)
            if epoch is None:
                return

    def _source_attempt(self,key,epoch,cap,source_stop):
        # Transport selection belongs here, not to the recorder or model worker.
        media=None
        url=None
        media_active=True
        try:
            url=self._media_url(key,cap)
            if url:
                media_epoch=epoch
                last_format=None
                last_media_frame=[time.monotonic()]
                def observe(camera,payload):
                    nonlocal media_epoch,last_format
                    if not media_active or source_stop.is_set(): return
                    frame=payload.get('frame')
                    if frame is not None:
                        # A new WebRTC peer is only a transport recovery. Keep
                        # the resident camera epoch so downstream viewers and
                        # recorders can resume without negotiating another peer.
                        # Actual format changes still invalidate negotiated
                        # tracks; binding/reset retirement is fenced separately
                        # by source_stop. Keep stream_epoch in the sample for
                        # provenance rather than treating it as camera identity.
                        format_=(payload.get('width'),payload.get('height'))
                        if last_format is not None and format_!=last_format:
                            media_epoch=self._renew(key,source_stop)
                        last_format=format_
                        last_media_frame[0]=time.monotonic()
                        encoded = payload.get('h264_source')
                        self.store.publish(key,media_epoch,payload,
                            timestamp_ns=int(payload.get('timestamp_unix_ms',0))*1_000_000,
                            clock_id=str(payload.get('clock_id') or 'platform.receipt'),
                            timestamp_source=str(payload.get('timestamp_source') or 'receive_wallclock'),
                            size=sum(plane.buffer_size for plane in frame.planes) + (len(encoded.data) if encoded else 0))
                media=self.media_factory({key.instance:url},frame_observer=observe)
                with self.lock:
                    if source_stop.is_set(): return
                    self.media[key]=media
                    self.stats['media_sources']+=1
                media.start()
                fallback_reason='whep_startup_timeout'
                if self._wait_media_ready(media,source_stop,self._startup_budget(media)):
                    while not source_stop.wait(.2):
                        if time.monotonic()-last_media_frame[0]>=5:
                            fallback_reason='whep_stream_stalled'
                            break
                    if source_stop.is_set() or self.stop_event.is_set(): return
                if source_stop.is_set() or self.stop_event.is_set():
                    return
                # Startup or sustained receive progress failed. Stop the WHEP
                # owner before the RAP source starts, so ownership never overlaps.
                detail=getattr(media,'last_error','')
                media_active=False
                stopped,stop_detail=self._release_media(key,media)
                if not stopped:
                    # Do not start RAP while the old WHEP thread still owns the
                    # transport. The media stays registered for later cleanup.
                    self._record_fallback(key,epoch,'whep_stop_unconfirmed',
                        '; '.join(part for part in (detail,stop_detail) if part))
                    return
                if source_stop.is_set() or self.stop_event.is_set(): return
                self._record_fallback(key,epoch,fallback_reason,detail)
                epoch=self._renew(key,source_stop)
        except Exception as exc:
            media_active=False
            stopped=True
            stop_detail=''
            if media is not None:
                stopped,stop_detail=self._release_media(key,media)
            if source_stop.is_set() or self.stop_event.is_set(): return
            if not stopped:
                self._record_fallback(key,epoch,'whep_stop_unconfirmed',
                    '; '.join(part for part in (f'{type(exc).__name__}: {exc}',
                                                stop_detail) if part))
                return
            self._record_fallback(key,epoch,'whep_startup_error',
                                  f'{type(exc).__name__}: {exc}')
            epoch=self._renew(key,source_stop)
        # RAP continuous read is one upstream subscription per atomic capability.
        # Excess demand uses fair, bounded ONCE reads; unsupported streams also poll.
        continuous_supported=True
        media_retry_at=time.monotonic()+self.media_retry_s if url else None
        with self.lock:
            admission=self.admissions.get(key.connection)
        if admission is None or source_stop.is_set(): return
        # Consecutive quota rejections use a bounded exponential backoff. The
        # counter resets only when a fresh sample is accepted, so a stream that
        # keeps getting rejected cannot return to the 0.2 s retry storm.
        quota_attempt=0
        while not source_stop.is_set():
            if media_retry_at is not None and time.monotonic() >= media_retry_at:
                return True
            rate=self._source_rate(key)
            call=None
            continuous=continuous_supported and admission.acquire_stream()
            try:
                with (nullcontext() if continuous else admission.poll(source_stop)):
                    request=pb.ReadRequest(targets=[pb.TargetRef(instance_id=key.instance,capability=key.capability)],
                        mode=pb.CONTINUOUS if continuous else pb.ONCE,rate_hz=rate)
                    # allowed() may acquire the host's System0 lock. Discovery
                    # holds that lock while retiring this service, so never
                    # resolve a device while holding the observation lock.
                    device=self.device(key.connection)
                    with self.lock:
                        if source_stop.is_set() or self.devices.get(key.connection) is not device: break
                        remaining=None if media_retry_at is None else max(.001,media_retry_at-time.monotonic())
                        # Bound even a continuous call that receives no frames,
                        # so a recovered preferred video source is tried again.
                        call=device.state.Read(request,timeout=remaining if continuous else min(3,remaining or 3))
                        self.calls[key]=call
                        self.active_rates[key]=rate
                        if continuous:
                            self.continuous_reads.add(key)
                        self.stats['upstream_reads']+=1
                        if not continuous and continuous_supported: self.stats['capacity_polls']+=1
                    try:
                        for frame in call:
                            if source_stop.is_set(): break
                            if media_retry_at is not None and time.monotonic() >= media_retry_at:
                                return True
                            for item in frame.samples:
                                if (item.target.instance_id,item.target.capability)!=(key.instance,key.capability):
                                    raise ObservationError('unexpected_source')
                                encoded=item.SerializeToString()
                                # Preserve source acquisition time and clock. A cached
                                # simulation sample stays old until the runtime produces
                                # a new source sample; receipt time cannot make it fresh.
                                self.store.publish(key,epoch,encoded,timestamp_ns=item.timestamp_unix_ns,
                                    clock_id=item.clock_id,timestamp_source=item.timestamp_source,size=len(encoded))
                                quota_attempt=0
                        if continuous and not source_stop.is_set() and not self._rate_restart(key,call) and self._source_rate(key)==rate:
                            raise ObservationError('source_ended')
                    finally: call.cancel()
                if self._source_rate(key)!=rate: continue
                source_stop.wait(1/rate)
            except grpc.RpcError as exc:
                if media_retry_at is not None and time.monotonic() >= media_retry_at:
                    return True
                if not source_stop.is_set() and (self._rate_restart(key,call) or self._source_rate(key)!=rate):
                    continue  # deliberate rate renegotiation, same source epoch
                if continuous and exc.code()==grpc.StatusCode.UNIMPLEMENTED:
                    continuous_supported=False
                quota=_is_quota_rejection(exc)
                if quota:
                    # Keep the source epoch and its stable quota failure visible
                    # throughout the backoff. A different RESOURCE_EXHAUSTED
                    # (for example an environment reset) stays generic, and a
                    # fresh accepted sample clears this failure atomically.
                    self.store.fail(key,epoch,RAP_QUOTA_DETAIL,
                                    code=RAP_QUOTA_CODE,detail=RAP_QUOTA_DETAIL)
                    delay=self.quota_backoff_s[min(quota_attempt,len(self.quota_backoff_s)-1)]
                    quota_attempt+=1
                    with self.lock:
                        self.stats['quota_exhausted']+=1
                        self.stats['quota_backoff_s']=delay
                    if source_stop.wait(delay): return
                    continue
                self.store.fail(key,epoch,str(exc))
                if not source_stop.wait(.2): epoch=self._renew(key,source_stop)
            except Exception as exc:
                self.store.fail(key,epoch,str(exc))
                if not source_stop.wait(.2): epoch=self._renew(key,source_stop)
            finally:
                if call is not None: call.cancel()
                if continuous: admission.release_stream()
                with self.lock:
                    if self.calls.get(key) is call:
                        self.calls.pop(key,None)
                        self.active_rates.pop(key,None)
                        self.continuous_reads.discard(key)
                    if self.rate_restarts.get(key) is call: self.rate_restarts.pop(key,None)

    def _rate_restart(self,key,call):
        with self.lock: return call is not None and self.rate_restarts.get(key) is call

    def _source_rate(self,key):
        with self.lock:
            demand=self.demands.get(key)
            return demand.rate() if demand is not None else 1.

    @cpu_scope("observation")
    def snapshot(self,address,request,*,timeout=3,after=None):
        request=pb.ReadRequest.FromString(request.SerializeToString())
        if not request.targets:
            request.targets.extend(pb.TargetRef(instance_id=c.instance_id,capability=c.capability)
                for c in self.describe(address,timeout).capabilities if c.definition.kind=='state')
        if not 0 < len(request.targets) <= 64:
            raise ValueError('one to 64 observation targets required')
        if request.mode not in (pb.ONCE,pb.CONTINUOUS):
            raise ValueError('invalid read mode')
        if request.mode==pb.CONTINUOUS:
            rate=request.rate_hz or 5
            limits=[float(MessageToDict(self._capability(address,t,timeout).definition.semantics)
                          .get('max_rate_hz',20)) for t in request.targets]
            if not math.isfinite(rate) or not 0<rate<=min(limits):
                raise ValueError('requested rate exceeds capability limit')
        began=time.monotonic()
        requested_rate=(request.rate_hz or 5) if request.mode==pb.CONTINUOUS else self.sample_hz
        keys=[self.ensure(address,target,timeout,rate_hz=requested_rate) for target in request.targets]
        with self._read_lease(address, keys, timeout):
            samples=self.store.snapshot(keys,max_age_s=(request.max_age_ms or 500)/1000,
                max_source_age_s=(request.max_age_ms or 500)/1000,
                max_skew_s=(request.max_skew_ms or 100)/1000,
                timeout_s=max(0,timeout-(time.monotonic()-began)),
                after={key:cursor for key,cursor in zip(keys,after or [])})
            stamps=[s.timestamp_ns for s in samples]
            if any(t <= 0 or time.time_ns()-t > (request.max_age_ms or 500)*1_000_000 for t in stamps):
                raise ObservationError("stale_source_timestamp")
            result=pb.DataFrame(sequence=1, emitted_at_unix_ns=time.time_ns(),
                                skew_ms=(max(stamps)-min(stamps))/1_000_000)
            for sample in samples:
                if isinstance(sample.payload,bytes):
                    item=pb.Sample.FromString(sample.payload)
                else:
                    item=pb.Sample(target=pb.TargetRef(instance_id=sample.source.instance,
                        capability=sample.source.capability),data=self.sample_jpeg(sample),
                        encoding='jpeg',timestamp_unix_ns=sample.timestamp_ns,
                        timestamp_source=sample.timestamp_source,clock_id=sample.clock_id)
                # Preserve the device frame id in its payload upstream; the platform
                # reference is unique across reconnects and shared by all consumers.
                item.frame_id=sample.identity
                result.samples.append(item)
            return result

    def _conversion_cancelled(self,sample):
        return self.stop_event.is_set() or self.store.sample_state(sample)!='active'

    @contextmanager
    def _conversion(self,sample,width,height,*,copies=2):
        # Account for padded RGB rows before allocating pixel buffers. Header
        # inspection is safe to perform before decoding a compressed image.
        width,height=int(width),int(height)
        size=((width*3+63)//64)*64*height
        if width<=0 or height<=0 or size>self.max_frame_bytes:
            raise ObservationError('frame_dimensions_exceed_capacity')
        cost=size*copies
        address=sample.source.connection
        # A single conversion whose cost can never fit is a permanent budget
        # violation; fail immediately instead of waiting for an impossible slot.
        max_job=getattr(self.conversion_budget,'max_job_bytes',None)
        if max_job is not None and cost>max_job:
            raise ObservationError('conversion_capacity',
                                   'conversion_capacity_exceeds_budget')
        cancelled=lambda: self._conversion_cancelled(sample)
        if not self.conversion_budget.enter(address,cost,wait_s=self.conversion_wait_s,
                                            cancel=cancelled):
            if self.stop_event.is_set():
                raise ObservationError('closed')
            state=self.store.sample_state(sample)
            if state=='replaced':raise ObservationError('source_replaced')
            if state=='evicted':raise ObservationError('sample_evicted')
            raise ObservationError('conversion_capacity',
                                   'conversion_capacity_budget_wait')
        try:yield
        finally:self.conversion_budget.leave(address,cost)

    def decoded_frame(self,sample):
        if not isinstance(sample.payload,bytes):
            return sample.payload['frame']
        @cpu_scope("camera_decode")
        def decode(payload):
            import av
            from PIL import Image
            item=pb.Sample.FromString(payload)
            with Image.open(io.BytesIO(item.data)) as image:
                with self._conversion(sample,image.width,image.height,copies=4):
                    return av.VideoFrame.from_image(image.convert('RGB'))
        return self.store.derive(sample,('decoded',),decode,
                    wait_s=self.conversion_wait_s,cancel=lambda: self._conversion_cancelled(sample))

    def sample_rgb(self, sample):
        """One immutable RGB conversion per source frame across all consumers."""
        @cpu_scope("shared_image")
        def decode(_):
            frame=self.decoded_frame(sample)
            with self._conversion(sample,frame.width,frame.height):
                array=_rgb_array(frame)
                array.setflags(write=False)
                return array
        return self.store.derive(sample,('rgb24',),decode,
                    wait_s=self.conversion_wait_s,cancel=lambda: self._conversion_cancelled(sample))

    def sample_jpeg(self, sample, *, quality=95, max_dimension=0):
        """Archive/preview derivation uses the common RGB pixels, never recapture."""
        quality=int(quality); max_dimension=int(max_dimension)
        @cpu_scope("shared_image")
        def encode(_):
            from PIL import Image
            array=self.sample_rgb(sample)
            with self._conversion(sample,array.shape[1],array.shape[0],copies=3):
                image=Image.fromarray(array)
                if max_dimension and max(image.size)>max_dimension:
                    image.thumbnail((max_dimension,max_dimension),Image.Resampling.LANCZOS)
                output=io.BytesIO()
                image.save(output,format='JPEG',quality=quality)
                return output.getvalue()
        variant=('jpeg',quality) if not max_dimension else ('jpeg',quality,max_dimension)
        return self.store.derive(sample,variant,encode,
                    wait_s=self.conversion_wait_s,cancel=lambda: self._conversion_cancelled(sample))

    def rgb(self,address,*,timeout=3,state_targets=(),prefer_cache=False,_samples=False):
        """RGB arrays for model adapters; no JPEG encode or temporary artifact."""
        from .consumer import camera_sources
        from . import quality_capture
        group = quality_capture.collection(self.describe(address, timeout))
        if group is not None and not prefer_cache:
            return quality_capture.rgb(self, address, group, timeout=timeout, state_targets=state_targets)
        sources=camera_sources(self,address,timeout=timeout)
        if not sources:
            if group is not None:
                result=quality_capture.rgb(self,address,group,timeout=timeout,state_targets=state_targets)
                result['capture_source']='native_collection_fallback'
                return result
            raise ObservationError('missing_camera_sources')
        state_keys=[self.ensure(address,target,timeout) for target in state_targets]
        keys=list(sources.values())+state_keys
        # Mixed WHEP receipt and device source clocks cannot prove exposure
        # synchronization. Model compatibility explicitly accepts receipt-only
        # pairing, and receives that limitation alongside exact source references.
        with self._read_lease(address, keys, timeout):
            samples=self.store.snapshot(keys,max_age_s=.5,max_skew_s=.1,timeout_s=timeout,
                                        max_source_age_s=.5,
                                        align_by='receipt' if state_keys else 'prefer_source')
            clocks={sample.clock_id for sample in samples}
            receipt_only=bool(state_keys) or len(clocks)!=1 or '' in clocks or 'platform.receipt' in clocks
            views={};metadata={}
            for name,sample in zip(sources,samples):
                if time.time_ns()-sample.timestamp_ns > 500_000_000:
                    raise ObservationError('stale_source_timestamp')
                slot='camera_'+name
                views[slot]=self.sample_rgb(sample)
                metadata[slot]={'frame_id':sample.identity,'instance':sample.source.instance,
                    'capability':sample.source.capability,'clock_id':sample.clock_id,
                    'timestamp_source':sample.timestamp_source,
                    'timestamp_unix_ms':sample.timestamp_ns//1_000_000}
            result={'rgb_arrays':views,'metadata':metadata,
                    'alignment_quality':'receipt_only' if receipt_only else 'source',
                    'timestamp_unix_ms':min(s.timestamp_ns for s in samples)//1_000_000}
            if state_keys:
                import base64
                states=samples[len(sources):]
                frame=pb.DataFrame(sequence=1,emitted_at_unix_ns=time.time_ns())
                for sample in states:
                    if not isinstance(sample.payload,bytes): raise ObservationError('invalid_state_payload')
                    if time.time_ns()-sample.timestamp_ns > 500_000_000:
                        raise ObservationError('stale_source_timestamp')
                    item=pb.Sample.FromString(sample.payload);item.frame_id=sample.identity
                    frame.samples.append(item)
                result['state_frame']=base64.b64encode(frame.SerializeToString()).decode('ascii')
            if _samples:result['_model_samples']={'camera_'+name:sample for name,sample in zip(sources,samples)}
            result['capture_source']='shared_cache'
            return result

    def model_snapshot(self,address,*,timeout=3,state_targets=(),view_sizes=None,quality=90,image_width=None):
        """Latest valid cached evidence, encoded once per source frame for model consumers."""
        started=time.monotonic()
        sizes=view_sizes or {}
        if (not isinstance(sizes,dict) or len(sizes)>4 or not isinstance(quality,int) or isinstance(quality,bool) or not 1<=quality<=100
                or any(not isinstance(v,(list,tuple)) or len(v)!=2 or any(type(n)is not int or not 1<=n<=4096 for n in v) for v in sizes.values())):
            raise ValueError('invalid model image policy')
        if image_width is not None:
            if type(image_width) is not int or not 0<=image_width<=4096 or sizes:
                raise ValueError('invalid model image width')
            if state_targets:
                from . import quality_capture
                result = quality_capture.paired_jpeg(self, address, timeout=timeout,
                    state_targets=state_targets, width=image_width, quality=quality)
                if result is not None:
                    result['capture_timing']['resident_total_ms'] = (time.monotonic()-started)*1000
                    return result
        remaining = max(.001, started + timeout - time.monotonic())
        result=self.rgb(address,timeout=remaining,state_targets=state_targets,prefer_cache=True,_samples=True)
        selected=time.monotonic();samples=result.pop('_model_samples',{})
        arrays=result.pop('rgb_arrays');images={}
        for name,array in arrays.items():
            target=(image_width,max(1,round(array.shape[0]*image_width/array.shape[1]))) if image_width else tuple(sizes[name]) if name in sizes else None
            def encode(_,array=array,target=target,sample=samples.get(name)):
                from PIL import Image
                width,height=array.shape[1],array.shape[0]
                manager=self._conversion(sample,width,height,copies=3) if sample is not None else nullcontext()
                with manager:
                    image=Image.fromarray(array)
                    if target and (image_width and image.size != target or width>target[0] or height>target[1]):
                        image=image.resize(target,Image.Resampling.BICUBIC)
                    output=io.BytesIO();image.save(output,format='JPEG',quality=quality)
                    return output.getvalue()
            sample=samples.get(name)
            data=self.store.derive(sample,('model_jpeg',quality,target),encode,wait_s=self.conversion_wait_s,
                cancel=lambda sample=sample:self._conversion_cancelled(sample)) if sample is not None else encode(None)
            images[name]=base64.b64encode(data).decode('ascii')
        finished=time.monotonic()
        result['jpeg_views']=images
        result['capture_timing']={'cache_select_ms':(selected-started)*1000,'jpeg_prepare_ms':(finished-selected)*1000,
            'resident_total_ms':(finished-started)*1000}
        return result

    def _renew(self,key,source_stop):
        with self.lock:
            if source_stop.is_set() or self.stop_event.is_set(): return None
            return self.store.begin(key)

    def _maintain(self):
        while not self.stop_event.wait(.5):
            try: self.reconcile()
            except Exception as exc:
                self.stats['lifecycle_error']=str(exc)
                # Registry changes may race a snapshot; retry without killing
                # the lifecycle supervisor or affecting active consumers.
                continue

    @contextmanager
    def _read_lease(self, address, keys, timeout):
        """Keep pending reads alive without extending completed callers' idle TTL."""
        token = object()
        with self.lock:
            if len(self._read_holds) >= 128:
                raise ObservationError('observation_read_capacity')
            self._read_holds[token] = (address, frozenset(keys), time.monotonic() + timeout + .5)
        try:
            yield
        finally:
            with self.lock:
                self._read_holds.pop(token, None)

    def _pending_source_read(self, key):
        now = time.monotonic()
        return any(key in keys and until > now for _, keys, until in self._read_holds.values())

    def _pending_device_read(self, address):
        now = time.monotonic()
        return any(owner == address and until > now for owner, _, until in self._read_holds.values())

    def reconcile(self):
        allowed=set(self.allowed())
        with self.lock:
            removed=set(self.devices)-allowed
            idle=[address for address in self.devices if address not in removed and
                  time.monotonic()-self.last_requested.get(address,0)>self.idle_timeout_s
                  and not self._pending_device_read(address)]
        for address in removed: self.retire(address)
        for address in idle: self.retire(address,only_if_idle=True)
        with self.lock:
            unused=[key for key,last in self.source_requested.items()
                    if time.monotonic()-last>self.idle_timeout_s and not self._pending_source_read(key)]
        for key in unused: self.retire_source(key)
        # Cancel outside the service lock. The existing single worker reopens
        # with the merged rate without invalidating frame IDs or cache history.
        with self.lock:
            changed={key:call for key,call in self.calls.items()
                     if key in self.active_rates and key in self.demands
                     and self.active_rates[key]!=self.demands[key].rate()}
            self.rate_restarts.update(changed)
        for call in changed.values(): call.cancel()

    def retire_source(self,key):
        """Release an unused capability without disturbing other device sources."""
        with self.lock:
            if key in self.retiring_sources or key.connection in self.retiring:
                return
            if (time.monotonic()-self.source_requested.get(key,0)<=self.idle_timeout_s
                    or self._pending_source_read(key)):
                return
            stop=self.source_stops.pop(key,None)
            if stop is None: return
            self.retiring_sources.add(key)
            stop.set()
            worker=self.workers.pop(key,None)
            call=self.calls.pop(key,None)
            media=self.media.pop(key,None)
            self.source_requested.pop(key,None)
            self.demands.pop(key,None);self.active_rates.pop(key,None);self.rate_restarts.pop(key,None)
            self.continuous_reads.discard(key)
            self.store.remove_source(key)
        try:
            if call is not None: call.cancel()
            if media is not None: media.stop()
            if worker is not None: worker.join(3)
        finally:
            with self.lock: self.retiring_sources.discard(key)

    def suspend(self,address,reason='environment reset'):
        with self.lock: self.suspended[address]=reason
        self.retire(address)

    def reset_finished(self, address, confirmed):
        if confirmed:
            self.resume(address)
        else:
            # Keep the data plane fenced, but never describe a failed reset as
            # an initialization that is still making progress.
            with self.lock:
                self.suspended[address] = 'environment reset failed'

    def resume(self,address):
        with self.lock: self.suspended.pop(address,None)

    def retire(self,address,*,only_if_idle=False):
        """Stop one device and invalidate cached data before a refresh/removal.

        Reject new reads while cleanup runs. Old producers retain their stop
        token and epoch, so they cannot remove or publish into a new source.
        """
        with self.lock:
            if address in self.retiring: return
            if only_if_idle and (time.monotonic()-self.last_requested.get(address,0)<=self.idle_timeout_s
                                 or self._pending_device_read(address)):
                return
            self.retiring.add(address)
            keys=[key for key in self.source_stops if key.connection==address]
            for key in keys:
                self.source_stops.pop(key).set()
                self.source_requested.pop(key,None)
                self.demands.pop(key,None);self.active_rates.pop(key,None);self.rate_restarts.pop(key,None)
                self.continuous_reads.discard(key)
            workers=[self.workers.pop(key) for key in keys if key in self.workers]
            calls=[self.calls.pop(key) for key in keys if key in self.calls]
            streams=[self.media.pop(key) for key in keys if key in self.media]
            for key in list(self.quality_captures):
                if key.connection == address: self.quality_captures.pop(key, None)
            device=self.devices.pop(address,None)
            self.admissions.pop(address,None)
            self.display_status.pop(address,None)
            self.last_requested.pop(address,None)
            history=self.histories.pop(address,None)
            self.history_tokens.pop(address,None)
            ring=self.history_rings.pop(address,None)
            self.store.remove_connection(address)
        try:
            for call in calls: call.cancel()
            if device is not None: device.channel.close()
            for stream in streams: stream.stop()
            if history is not None: history.close()
            if ring is not None: ring.close()
            deadline=time.monotonic()+3
            for worker in workers: worker.join(max(0,deadline-time.monotonic()))
        finally:
            with self.lock: self.retiring.discard(address)

    def history_ring(self,address):
        self.device(address)  # never create a pool for an unregistered device
        import h264_ring
        with self.lock:
            if self.stop_event.is_set():raise ObservationError('closed')
            if address in self.retiring:raise ObservationError('device_refreshing')
            if address not in self.history_rings:
                self.history_rings[address]=h264_ring.H264Ring()
            return self.history_rings[address]

    def start_history(self,address,ring):
        # Do not wait for an offline robot while starting the platform.
        with self.lock:
            if self.stop_event.is_set():raise ObservationError('closed')
            if address in self.retiring:raise ObservationError('device_refreshing')
            if address in self.histories:
                return {'ok': True, 'transport': 'platform_shared', 'already': True}
            previous=[history for key,history in self.histories.items() if key!=address and history is not None]
            for key in list(self.histories):
                if key!=address:
                    self.histories.pop(key,None)
                    self.history_tokens.pop(key,None)
            self.histories[address] = None
            token=object()
            self.history_tokens[address]=token
        for history in previous: history.close()
        def start():
            from .consumer import History
            try:
                with self.lock:
                    if self.history_tokens.get(address) is not token: return
                history = History(self,address,ring)
                with self.lock:
                    obsolete=self.stop_event.is_set() or self.history_tokens.get(address) is not token
                    if not obsolete: self.histories[address] = history
                if obsolete: history.close()
            except Exception:
                with self.lock:
                    if self.history_tokens.get(address) is token:
                        self.histories.pop(address,None)
                        self.history_tokens.pop(address,None)
        threading.Thread(target=start,daemon=True,name='observation-history-start').start()
        return {'ok': True, 'transport': 'platform_shared', 'starting': True}

    def close(self):
        self.stop_event.set()
        with self.lock:
            for stop in self.source_stops.values(): stop.set()
        self.store.close()
        self.maintenance.join(3)
        with self.lock:
            calls=list(self.calls.values());media=list(self.media.values())
            devices=list(self.devices.values());workers=list(self.workers.values())
        for history in list(self.histories.values()):
            if history is not None: history.close()
        with self.lock:
            rings=list(self.history_rings.values());self.history_rings.clear()
        for ring in rings:ring.close()
        for call in calls: call.cancel()
        for stream in media: stream.stop()
        for device in devices: device.channel.close()
        deadline=time.monotonic()+3
        for worker in workers: worker.join(max(0,deadline-time.monotonic()))
