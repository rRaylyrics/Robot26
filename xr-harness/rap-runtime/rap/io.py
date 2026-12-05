"""Device capability routing for Describe/Write/Read, independent of payload domain.

The existing actuator Runtime remains the batch execution backend. Other providers
register bounded async write/read handlers; no Motion/State/Env RPC is exposed.
"""
import asyncio
from collections import OrderedDict
from contextlib import aclosing, contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import math
import time
import uuid

import grpc
from jsonschema import Draft202012Validator

from .declarations import register_capabilities, validate_action_declarations
from .model import RapError, capability_key, dictionary, struct, validate_devices
from .protocol import rap_pb2 as pb
from .capability import NativeMotion, NativeRead
from .public_model import PublicModel
from .verification import assess
from .read_fanout import ReadFanout


def error(code, message, *, reason=""):
    return RapError(getattr(grpc.StatusCode, code), message, reason=reason)


def object_schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required),
            "additionalProperties": False}


@dataclass
class Binding:
    capability: pb.CapabilityInstance
    read: object = None  # async generator (ReadRequest) -> DataFrame
    write: object = None  # async (list[WriteTarget], OperationStatus) -> dict
    finish: object = None  # async (OperationStatus, Cancellation) -> None; bool(token) is live
    unary: bool = False  # Validate half-close before invoking a single request.
    detached: bool = False  # Reset/record finalization outlives the caller.
    motion: bool = False  # Reuse the established synchronous-batch executor.
    provider: object = None  # Actual implementation owner behind a shared routing handler.
    shared_snapshot: bool = False  # ONCE supports coalescing; never use for consumptive streams.


class Cancellation:
    """Live stop intent: cancellation can arrive while a provider is draining."""
    def __init__(self, context):
        self.context, self.task = context, asyncio.current_task()
        self.requested = True

    def __bool__(self):
        return (self.requested or self.task.cancelling() > 0
                or bool(self.context and self.context.cancelled()))


async def joined(awaitable, *, propagate_cancel=True):
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
            # gRPC shutdown may cancel the caller more than once. Never forward
            # those cancellations into the actual device cleanup.
    if cancelled and propagate_cancel:
        raise asyncio.CancelledError
    return result


class CapabilityIO:
    def __init__(self, runtime, providers=()):
        self.runtime = runtime
        self.providers = list(providers)
        self.devices = [deepcopy(d) for d in runtime.devices.values()]
        self.bindings = {}
        self.history = OrderedDict()
        self.active_tasks = {}
        self.claims, self.resource_errors = {}, {}
        self.read_count = 0
        self.data_read_count = self.operation_read_count = 0
        self.snapshots = ReadFanout(runtime.read_capacity, drain=joined,
                                    generation=lambda: runtime.read_generation)
        self.closing = False

        for cap in runtime.capabilities.values():
            implementation = NativeMotion(cap) if cap.definition.access == "write" else NativeRead(cap, runtime)
            self.add(implementation.binding())
        # Imported lazily: transport/router contains no environment or control dispatch switch.
        from .management import install
        install(self)
        for provider in self.providers:
            self.devices.extend(provider.devices)
            for binding in provider.bindings:
                self.add(binding)
        validate_devices(self.devices, [b.capability for b in self.bindings.values()])
        self.public_model = PublicModel(runtime.runtime_id, self.devices, self.bindings,
                                        sources=[runtime.motion, *self.providers], registry=runtime.contract_registry)
        self.capabilities = register_capabilities({d.instance_id: d for d in self.devices},
            [b.capability for b in self.bindings.values()], resources=self.public_model.resources,
            resolve_bindings=True)
        if runtime.verification_reports:
            from .conformance.core import import_report
            for path in runtime.verification_reports:
                import_report(path, self.capabilities, self.public_model.catalogue.contracts)
        # A single effective declaration is authoritative for admission and the
        # native executor; do not retain pre-catalogue pins in Runtime.
        runtime.capabilities = {k: self.capabilities[k] for k in runtime.capabilities if k in self.capabilities}
        unknown = self.runtime.describe_channels_managed.difference(self.capabilities)
        if unknown:
            raise ValueError(f"unknown dynamic channel capability: {sorted(unknown)[0]}")
        for key, cap in self.capabilities.items():
            if cap.definition.access not in ("read", "write"):
                raise ValueError(f"{key}: access must be read or write")
            for schema in (cap.definition.input, cap.definition.output, cap.definition.read_options):
                Draft202012Validator.check_schema(dictionary(schema))
            binding = self.bindings[key]
            if cap.definition.access == "read" and binding.read is None:
                raise ValueError(f"{key}: missing read handler")
            if cap.definition.access == "write" and not (binding.motion or binding.write):
                raise ValueError(f"{key}: missing write handler")
            if (cap.definition.access == "write" and cap.resources
                    and not binding.motion and not binding.unary and binding.finish is None):
                raise ValueError(f"{key}: resource-owning stream requires a finish handler")

    def add(self, binding):
        if self.runtime.read_only and binding.capability.definition.access == 'write':
            return
        key = capability_key(binding.capability)
        if key in self.bindings:
            raise ValueError(f"duplicate capability: {key}")
        self.bindings[key] = binding

    def select(self, targets, access=None, exact=True):
        selected = []
        for target in targets:
            if not target.instance_id or (exact and not target.capability):
                raise error("INVALID_ARGUMENT", "device and capability are required")
            found = [k for k, c in self.capabilities.items()
                     if c.instance_id == target.instance_id and (not target.capability or c.capability == target.capability)]
            if not found:
                raise error("NOT_FOUND", f"unknown capability: {capability_key(target)}")
            if set(found).intersection(selected):
                raise error("INVALID_ARGUMENT", "duplicate or overlapping targets")
            if access and any(self.capabilities[k].definition.access != access for k in found):
                raise error("INVALID_ARGUMENT", f"target does not support {access}")
            selected.extend(found)
        return selected

    async def describe(self, request):
        keys = self.select(request.targets, exact=False) if request.targets else list(self.capabilities)
        selected = [k for k in keys if not request.profile or self.capabilities[k].definition.profile == request.profile]
        try:
            status = await self.runtime.status()
        except RapError as exc:
            # Discovery remains usable when the backend is disconnected.
            status = pb.RuntimeStatus(healthy=False, control_error=str(exc),
                busy=bool(self.runtime.active or self.runtime.stopping or self.runtime.env_busy or self.runtime.closing), capabilities=[
                pb.CapabilityStatus(instance_id=c.instance_id, capability=c.capability,
                    availability="unavailable", reason=str(exc)) for c in self.runtime.capabilities.values()])
        status.busy = status.busy or self.closing or any(r[1].status == "running" for r in self.history.values())
        status.healthy = status.healthy and not self.closing and not self.resource_errors
        if self.resource_errors:
            status.control_error = "; ".join(filter(None, [status.control_error, *self.resource_errors.values()]))
        native = {capability_key(s): s for s in status.capabilities}
        del status.capabilities[:]
        snapshot, _ = self.runtime.describe_channel_snapshot()
        managed = self.runtime.describe_channels_managed
        selected_keys = set(selected)
        # Count all capabilities even when the caller filters details.
        status.health.SetInParent()
        for key in self.capabilities:
            cap = self.capabilities[key]
            state = deepcopy(native.get(key, pb.CapabilityStatus(instance_id=cap.instance_id,
                capability=cap.capability, availability="available")))
            failures = [self.resource_errors[r] for r in cap.resources if r in self.resource_errors]
            if self.closing or failures:
                state.availability = "unavailable"
                state.reason = "service closing" if self.closing else "; ".join(failures)
            if key in selected_keys:
                status.capabilities.append(state)
            if self.bindings[key].motion or (cap.definition.access == "write" and cap.definition.kind == "action"):
                field = "control"
                if status.control_error and self.bindings[key].motion:
                    state.availability = "unavailable"
            elif cap.capability == "rgb_stream":
                field = "media"
            elif cap.definition.kind in ("state", "observation"):
                field = cap.definition.kind
            else:
                continue
            counts = getattr(status.health, field)
            level = state.availability if state.availability in ("available", "degraded") else "unavailable"
            setattr(counts, level, getattr(counts, level) + 1)
            # Backends may expose a preview channel on RGB without a separate
            # stream descriptor. Availability here describes the channel only.
            if field == "observation" and f"{cap.instance_id}.rgb_stream" not in self.capabilities:
                channels = snapshot.get(key, ()) if snapshot is not None and key in managed else cap.channels
                if any(channel.transport in ("whep", "mjpeg") for channel in channels):
                    media_level = level if snapshot is None or key not in managed else "available"
                    setattr(status.health.media, media_level, getattr(status.health.media, media_level) + 1)
                elif key in managed:
                    status.health.media.unavailable += 1
        capabilities = []
        for key in selected:
            cap = deepcopy(self.capabilities[key])
            if snapshot is not None and key in managed:
                del cap.channels[:]
                for channel in snapshot.get(key, ()):
                    cap.channels.add().CopyFrom(channel)
            cap.verification_status.CopyFrom(assess(cap, self.public_model.catalogue.contracts[cap.contract.uri]))
            capabilities.append(cap)
        return pb.Description(protocol_version="3", runtime_id=self.runtime.runtime_id,
            devices=self.devices, capabilities=capabilities, status=status,
            boot_id=self.runtime.boot_id,
            execution=pb.ExecutionManagement(query=True, control=not self.runtime.read_only,
                                             native_write_receipts=self.runtime.journal is not None),
            **self.public_model.fields())

    def validate(self, item, first, sequence):
        if item.HasField("control"):
            raise error("INVALID_ARGUMENT", "control cannot be mixed with capability batches")
        if not 1 <= len(item.request_id) <= 128 or not item.targets:
            raise error("INVALID_ARGUMENT", "request_id (1..128 chars) and targets are required")
        timeout = (item.input_timeout_ms or 2000) / 1000
        if not .1 <= timeout <= 60:
            raise error("INVALID_ARGUMENT", "input_timeout_ms must be 100..60000")
        identity = lambda v: (v.request_id, v.input_timeout_ms,
            v.HasField('chunk'),
            [(t.instance_id, t.capability, t.expected_binding_digest, t.encoding,
              t.expected_contract.SerializeToString(deterministic=True), t.require_current_evidence) for t in v.targets])
        if item.sequence != sequence:
            raise error("INVALID_ARGUMENT", f"expected sequence {sequence}")
        if identity(item) != identity(first):
            raise error("INVALID_ARGUMENT", "stream identity changed")
        keys = self.select(item.targets, "write")
        if item.HasField('chunk'):
            for key, target in zip(keys, item.targets):
                semantics = dictionary(self.capabilities[key].definition.semantics)
                if not self.bindings[key].motion or not semantics.get('rtc'):
                    raise error('INVALID_ARGUMENT', f'{key}: RTC chunks not supported')
                if dictionary(target.values).get('completion', 'commands_sent') != 'commands_sent':
                    raise error('INVALID_ARGUMENT', 'RTC requires commands_sent completion')
        validate_action_declarations(self.capabilities, item.targets)
        for key, target in zip(keys, item.targets):
            cap = self.capabilities[key]
            if target.require_current_evidence:
                verification = assess(cap, self.public_model.catalogue.contracts[cap.contract.uri])
                if verification.status != 'current':
                    raise error('FAILED_PRECONDITION', f'{key}: current declared-suite evidence required: {verification.reason}')
            schema = dictionary(self.capabilities[key].definition.input)
            semantics = dictionary(self.capabilities[key].definition.semantics)
            if target.WhichOneof("payload") == "data":
                if schema.get("contentEncoding") != "binary":
                    raise error("INVALID_ARGUMENT", "capability does not accept binary input")
                if target.encoding not in semantics["encodings"]:
                    raise error("INVALID_ARGUMENT", "binary encoding is not declared")
                if len(target.data) > semantics["max_chunk_bytes"]:
                    raise error("RESOURCE_EXHAUSTED", "binary chunk exceeds capability limit")
            elif target.WhichOneof("payload") == "values":
                if schema.get("contentEncoding") == "binary":
                    raise error("INVALID_ARGUMENT", "binary payload required")
                try:
                    value = dictionary(target.values)
                except ValueError as exc:
                    raise error("INVALID_ARGUMENT", str(exc)) from exc
                problem = next(Draft202012Validator(schema).iter_errors(value), None)
                if problem:
                    raise error("INVALID_ARGUMENT", f"{key}: {problem.message}")
            else:
                raise error("INVALID_ARGUMENT", "explicit values or data payload required")
        return keys

    def reserve(self, keys, owner):
        resources = {r for k in keys for r in self.capabilities[k].resources}
        # Native actuator operations share one worker and may hold omitted arms.
        if any(self.bindings[k].motion for k in keys):
            resources.update(self.runtime.devices)
            resources.update(r for c in self.runtime.capabilities.values() for r in c.resources)
        for resource in resources:
            if resource in self.resource_errors:
                raise error("FAILED_PRECONDITION", self.resource_errors[resource])
            if resource in self.claims:
                raise error("RESOURCE_EXHAUSTED", f"resource busy: {resource}")
        self.claims.update({r: owner for r in resources})
        return resources

    def release(self, owner):
        self.claims = {r: v for r, v in self.claims.items() if v != owner}

    @staticmethod
    def event(kind, status):
        return pb.WriteEvent(type=kind, operation=status)

    async def write(self, requests, context=None):
        if self.closing or self.runtime.closing:
            raise error("RESOURCE_EXHAUSTED", "runtime closing")
        iterator = requests.__aiter__()
        try:
            first = await asyncio.wait_for(anext(iterator), 5)
        except StopAsyncIteration:
            raise error("INVALID_ARGUMENT", "write input is required")
        except TimeoutError:
            raise error("DEADLINE_EXCEEDED", "no first write input")
        if first.HasField("control"):
            from .execution import control_write
            async with aclosing(control_write(self, first, iterator)) as events:
                async for event in events:
                    yield event
            return
        keys = self.validate(first, first, 1)
        bindings = [self.bindings[k] for k in keys]
        native = all(b.motion for b in bindings)
        if first.HasField('chunk') and not native:
            raise error('INVALID_ARGUMENT', 'RTC metadata requires native actuator capabilities')
        if not native and len(keys) != 1:
            raise error("INVALID_ARGUMENT", "only native actuator capabilities support synchronized multi-target batches")
        if native:
            if first.request_id in self.history:
                raise error("ALREADY_EXISTS", "request_id belongs to another write capability")
            async def batches():
                yield first
                sequence = 2
                async for item in iterator:
                    self.validate(item, first, sequence)
                    yield item
                    sequence += 1
            replay = first.request_id in self.runtime.actions
            owner = uuid.uuid4().hex
            if not replay:
                self.reserve(keys, owner)
            try:
                async with aclosing(self.runtime.execute(batches(), rpc_context=context)) as events:
                    async for event in events:
                        yield event
            finally:
                if not replay:
                    self.release(owner)
            return
        if first.request_id in self.runtime.actions:
            raise error("ALREADY_EXISTS", "request_id belongs to an actuator operation")
        binding = bindings[0]
        if binding.unary:
            async def invoke(status):
                result = await binding.write(list(first.targets), status)
                status.result.CopyFrom(struct(result))
            async with aclosing(self.unary_write(first, iterator, invoke, keys=keys, detached=binding.detached)) as events:
                async for event in events:
                    yield event
            return
        timeout = (first.input_timeout_ms or 2000) / 1000
        digest = hashlib.sha256(first.SerializeToString(deterministic=True)).digest()
        await self.reject_journal_id(first.request_id)
        if first.request_id in self.history:
            raise error("ALREADY_EXISTS", "stream replay unsupported")
        status = pb.OperationStatus(operation_id=uuid.uuid4().hex, request_id=first.request_id,
            status="running", targets=[pb.TargetRef(instance_id=t.instance_id, capability=t.capability) for t in first.targets])
        self.make_history_room()
        resources = self.reserve(keys, status.operation_id)
        self.remember(first.request_id, (digest, status, None))
        self.active_tasks[status.operation_id] = asyncio.current_task()
        cancelled = Cancellation(context)
        outcome, failure = "succeeded", ""
        try:
            yield self.event("accepted", status)
            item, sequence = first, 1
            while True:
                if sequence > 1:
                    self.validate(item, first, sequence)
                status.accepted_sequence = sequence
                result = await binding.write(list(item.targets), status)
                status.result.CopyFrom(struct(result))
                status.executed_sequence = sequence
                yield self.event("progress", status)
                try:
                    item = await asyncio.wait_for(anext(iterator), timeout)
                except StopAsyncIteration:
                    cancelled.requested = False
                    break
                except TimeoutError:
                    raise error("DEADLINE_EXCEEDED", "write input timed out")
                sequence += 1
        except BaseException as exc:
            outcome = "cancelled" if isinstance(exc, (asyncio.CancelledError, GeneratorExit)) else "failed"
            failure = str(exc)
            raise
        finally:
            try:
                if binding.finish:
                    await joined(binding.finish(status, cancelled), propagate_cancel=False)
                status.status = "cancelled" if cancelled and outcome == "succeeded" else outcome
                status.error = failure
            except BaseException as exc:
                status.status, status.error = "failed", f"write cleanup failed: {exc}"
                for resource in resources:
                    self.resource_errors[resource] = status.error
                raise
            finally:
                self.release(status.operation_id)
                self.active_tasks.pop(status.operation_id, None)
        yield self.event("cancelled" if cancelled else "completed", status)

    async def unary_write(self, first, iterator, invoke, *, keys=(), detached=False):
        """One half-closed message, sharing bounded identity/replay with all Writes."""
        timeout = (first.input_timeout_ms or 2000) / 1000
        try:
            await asyncio.wait_for(anext(iterator), timeout)
        except StopAsyncIteration:
            pass
        except TimeoutError:
            raise error("DEADLINE_EXCEEDED", "single-request Write requires input half-close")
        else:
            raise error("INVALID_ARGUMENT", "single-request Write accepts exactly one batch")
        await self.reject_journal_id(first.request_id)
        if first.request_id in self.runtime.actions:
            raise error("ALREADY_EXISTS", "request_id belongs to an actuator operation")
        digest = hashlib.sha256(first.SerializeToString(deterministic=True)).digest()
        old = self.history.get(first.request_id)
        if old:
            if old[0] != digest or old[2] is None:
                raise error("ALREADY_EXISTS", "request_id has different input")
            status, task = old[1:]
            await asyncio.shield(task)
            yield self.event("completed", status)
            return
        status = pb.OperationStatus(operation_id=uuid.uuid4().hex, request_id=first.request_id,
            status="running", targets=[pb.TargetRef(instance_id=t.instance_id, capability=t.capability) for t in first.targets])
        self.make_history_room()
        self.reserve(keys, status.operation_id)
        async def perform():
            try:
                await invoke(status)
                status.accepted_sequence = status.executed_sequence = 1
                status.status = "succeeded"
            except BaseException as exc:
                status.status, status.error = "failed", str(exc)
                raise
            finally:
                self.release(status.operation_id)
        task = asyncio.create_task(perform())
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        self.remember(first.request_id, (digest, status, task))
        try:
            await asyncio.shield(task) if detached else await joined(task)
        except BaseException as exc:
            if isinstance(exc, RapError) and exc.code == grpc.StatusCode.RESOURCE_EXHAUSTED:
                self.history.pop(first.request_id, None)
            raise
        yield self.event("completed", status)

    async def reject_journal_id(self, request_id):
        if self.runtime.journal is not None:
            if await asyncio.to_thread(self.runtime.journal.contains, request_id):
                raise error("ALREADY_EXISTS", "request_id belongs to a recorded actuator operation")
            if request_id in self.runtime.actions or (self.runtime.active is not None
                    and self.runtime.active.status.request_id == request_id):
                raise error("ALREADY_EXISTS", "request_id belongs to an actuator operation")

    def make_history_room(self):
        # Never evict live operations or pending finalization.
        if len(self.history) >= self.runtime.history_limit:
            for old_key, (_, status, task) in list(self.history.items()):
                if (status.status != "running" and status.operation_id not in self.active_tasks
                        and (task is None or task.done())):
                    self.history.pop(old_key)
                    break
            else:
                raise error("RESOURCE_EXHAUSTED", "operation history is full of active writes")
    def remember(self, key, record):
        self.history[key] = record

    @contextmanager
    def admit_read(self, *, operation=False):
        if self.closing:
            raise error('UNAVAILABLE', 'read service is closing')
        count = self.operation_read_count if operation else self.data_read_count
        capacity = self.runtime.read_capacity
        limit = capacity.operation_reserve if operation else capacity.max_subscribers
        if count >= limit:
            kind = 'operation' if operation else 'data'
            raise error('RESOURCE_EXHAUSTED', f'{kind} Read subscription capacity exceeded ({limit})',
                        reason=f'{kind}_read_limit')
        self.read_count += 1
        if operation:
            self.operation_read_count += 1
        else:
            self.data_read_count += 1
        try:
            yield
        finally:
            self.read_count -= 1
            if operation:
                self.operation_read_count -= 1
            else:
                self.data_read_count -= 1

    async def read(self, request):
        if request.mode not in (pb.ONCE, pb.CONTINUOUS):
            raise error("INVALID_ARGUMENT", "unknown read mode")
        if request.HasField("operation"):
            from .execution import operation_read
            async with aclosing(operation_read(self, request)) as frames:
                async for frame in frames:
                    yield frame
            return
        # Empty selection preserves a useful snapshot of the primary device's state.
        if not request.targets:
            keys = [k for k, c in self.runtime.capabilities.items() if c.definition.kind == "state"]
        else:
            keys = self.select(request.targets, "read")
        if not keys:
            raise error("NOT_FOUND", "no matching readable capabilities")
        for key in keys:
            schema = dictionary(self.capabilities[key].definition.read_options) or object_schema()
            problem = next(Draft202012Validator(schema).iter_errors(dictionary(request.options)), None)
            if problem:
                raise error("INVALID_ARGUMENT", f"{key} read options: {problem.message}")
            if request.mode == pb.CONTINUOUS:
                maximum = dictionary(self.capabilities[key].definition.semantics).get("max_rate_hz", 20)
                rate = request.rate_hz or 5
                if not math.isfinite(rate) or not 0 < rate <= maximum:
                    raise error("INVALID_ARGUMENT", f"rate_hz must be in (0, {maximum}]")
        request = deepcopy(request)
        del request.targets[:]
        request.targets.extend(pb.TargetRef(instance_id=self.capabilities[k].instance_id,
            capability=self.capabilities[k].capability) for k in keys)
        handlers = [self.bindings[k].read for k in keys]
        if len(keys) > 1 and any(h != handlers[0] for h in handlers):
            raise error("INVALID_ARGUMENT", "mixed provider reads cannot promise a synchronized snapshot; subscribe separately")
        shared = all(self.bindings[k].shared_snapshot for k in keys)
        with self.admit_read():
            reader = (self.snapshots.read(handlers[0], request,
                identity=tuple(self.capabilities[k].binding_digest for k in keys))
                if shared else handlers[0](request))
            async with aclosing(reader) as frames:
                async for frame in frames:
                    if {capability_key(s.target) for s in frame.samples} != set(keys) or len(frame.samples) != len(keys):
                        raise error("UNAVAILABLE", "read handler returned incomplete targets")
                    stamps = [s.timestamp_unix_ns for s in frame.samples]
                    now = time.time_ns()
                    if any(s.timestamp_unix_ns <= 0 or not s.clock_id or not s.timestamp_source for s in frame.samples):
                        raise error("UNAVAILABLE", "source timestamp metadata missing")
                    if len({s.clock_id for s in frame.samples}) != 1:
                        raise error("FAILED_PRECONDITION", "source clocks are not comparable")
                    if any((now-stamp)/1e6 < -50 or (request.max_age_ms and (now-stamp)/1e6 > request.max_age_ms) for stamp in stamps):
                        raise error("UNAVAILABLE", "source sample is stale or in the future", reason="sample_freshness")
                    if (max(stamps)-min(stamps))/1e6 > (request.max_skew_ms or 100):
                        raise error("UNAVAILABLE", "source sample skew exceeds limit")
                    frame.skew_ms = (max(stamps) - min(stamps)) / 1e6
                    with self.snapshots.delivery.hold(frame.ByteSize() + 16):
                        try:
                            yield frame
                        finally:
                            del frame
                    if request.mode == pb.ONCE:
                        return

    async def close(self):
        self.closing = True
        await self.snapshots.close()
        tasks = list(self.active_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for _, _, task in list(self.history.values()):
            if task:
                with suppress(Exception):
                    await asyncio.shield(task)
        for provider in self.providers:
            await provider.close()
