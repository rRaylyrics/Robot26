"""One bounded, demand-driven sampler for identical snapshot subscriptions.

Bindings opt in only for coalescible snapshots with an ONCE implementation.
Cursor-sensitive recording, audio and event handlers keep their own iterators.
No device, SDK, renderer or machine-specific code belongs here.
"""
import asyncio
from contextlib import aclosing, suppress
from copy import deepcopy
from dataclasses import dataclass, field
import time

import grpc

from .model import RapError
from .protocol import rap_pb2 as pb
from .read_capacity import ByteBudget, MIB


@dataclass
class _Source:
    key: object
    handler: object
    request: object
    generation: int
    rates: dict = field(default_factory=dict)
    waiting: set = field(default_factory=set)
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: object = None
    frame: object = None
    size: int = 0
    version: int = 0
    error: object = None
    closed: bool = False
    stopping: bool = False
    last_sample: float = 0.


class ReadFanout:
    def __init__(self, capacity, *, drain, generation=lambda: 0):
        self.capacity, self.drain, self.generation = capacity, drain, generation
        self.sources = {}
        self.cache = ByteBudget(capacity.buffer_bytes // 2)
        send = ByteBudget(capacity.buffer_bytes - self.cache.limit)
        reserve = min(4 * MIB, capacity.buffer_bytes // 8)
        # Progress queries may borrow idle data-delivery bytes, while ordinary
        # snapshot senders can never consume the reserved progress headroom.
        self.operation_delivery = ByteBudget(send.limit, parent=send)
        self.delivery = ByteBudget(send.limit - reserve, parent=send)
        self.samples = 0
        self.deliveries = 0
        self.closing = False

    @staticmethod
    def key(handler, request, generation, identity):
        value = deepcopy(request)
        value.mode = pb.ONCE
        value.rate_hz = value.max_age_ms = value.max_skew_ms = 0
        function = getattr(handler, '__func__', None)
        owner = ((id(handler.__self__), id(function)) if function is not None else id(handler))
        return owner, generation, identity, value.SerializeToString(deterministic=True)

    async def read(self, handler, request, *, identity=()):
        if self.closing:
            raise RapError(grpc.StatusCode.UNAVAILABLE, 'read service is closing')
        generation = self.generation()
        key = self.key(handler, request, generation, identity)
        source = self.sources.get(key)
        if source is not None and source.closed:
            raise source.error or RapError(grpc.StatusCode.UNAVAILABLE, 'read source is draining; retry after cleanup')
        if source is None:
            if len(self.sources) >= self.capacity.max_sources:
                raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, 'shared read source capacity exceeded', reason='read_source_limit')
            query = deepcopy(request)
            query.mode = pb.ONCE
            query.rate_hz = query.max_age_ms = query.max_skew_ms = 0
            source = _Source(key, handler, query, generation)
            self.sources[key] = source
            source.task = asyncio.create_task(self._produce(source), name='rap-shared-read')
        token = object()
        rate = None if request.mode == pb.ONCE else (request.rate_hz or 5)
        source.rates[token] = rate
        # A new subscription waits for a fresh source read, rather than borrowing
        # an arbitrary old cache entry for its first ONCE or CONTINUOUS response.
        version, sequence, next_due = source.version, 0, 0.
        try:
            while True:
                if next_due > time.monotonic():
                    await asyncio.sleep(next_due - time.monotonic())
                async with source.condition:
                    source.waiting.add(token)
                    source.wake.set()
                    try:
                        await source.condition.wait_for(lambda: source.version > version or source.closed)
                    finally:
                        source.waiting.discard(token)
                    if source.closed or source.generation != self.generation():
                        raise source.error or RapError(grpc.StatusCode.UNAVAILABLE, 'read source replaced')
                    frame, version = source.frame, source.version
                    sequence += 1
                value = pb.DataFrame(sequence=sequence, emitted_at_unix_ns=time.time_ns(),
                                     skew_ms=frame.skew_ms, samples=frame.samples)
                del frame  # Do not pin an old source generation behind a slow sender.
                self.deliveries += 1
                if rate:
                    next_due = (max(next_due + 1 / rate, time.monotonic()) if next_due
                                else time.monotonic() + 1 / rate)
                try:
                    yield value
                finally:
                    del value
                if request.mode == pb.ONCE:
                    return
        finally:
            source.rates.pop(token, None)
            source.waiting.discard(token)
            source.wake.set()
            if not source.rates:
                # Keep the draining source counted until its native call actually
                # finishes. A new reader must not start a competing replacement.
                source.closed = True
                self._cancel(source)
                with suppress(asyncio.CancelledError):
                    await self.drain(source.task, propagate_cancel=False)
                if self.sources.get(key) is source:
                    self.sources.pop(key)
                self.cache.replace(source.size, 0)
                source.size = 0

    async def _produce(self, source):
        try:
            while not source.closed:
                await source.wake.wait()
                source.wake.clear()
                if not source.waiting:
                    continue
                once = any(source.rates.get(token) is None for token in source.waiting)
                rate = max((v for v in source.rates.values() if v is not None), default=5)
                delay = 0 if once else source.last_sample + 1 / rate - time.monotonic()
                if delay > 0:
                    try:
                        await asyncio.wait_for(source.wake.wait(), delay)
                        continue
                    except TimeoutError:
                        pass
                if source.closed:
                    return
                started = time.monotonic()
                async with aclosing(source.handler(source.request)) as frames:
                    try:
                        frame = await anext(frames)
                    except StopAsyncIteration:
                        raise RapError(grpc.StatusCode.UNAVAILABLE, 'snapshot source returned no frame')
                if source.closed or source.generation != self.generation():
                    raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, 'read source generation changed', reason='source_changed')
                if frame.HasField('operation'):
                    raise RapError(grpc.StatusCode.INTERNAL, 'snapshot binding returned an operation')
                size = frame.ByteSize()
                # Existing RAP transport messages are bounded to 16 MiB.
                if size > 16 * 1024 * 1024 - 1024:
                    raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, 'read snapshot exceeds transport message limit', reason='read_frame_too_large')
                async with source.condition:
                    self.cache.replace(source.size, size)
                    try:
                        source.frame = deepcopy(frame)
                    except BaseException:
                        self.cache.replace(size, source.size)
                        raise
                    source.size = size
                    del frame  # Providers may reuse their next output message.
                    source.version += 1
                    source.last_sample = started
                    self.samples += 1
                    source.wake.clear()
                    source.condition.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            async with source.condition:
                source.error, source.closed = exc, True
                source.condition.notify_all()

    async def invalidate(self, reason):
        sources = list(self.sources.values())
        for source in sources:
            async with source.condition:
                source.error, source.closed = reason, True
                self._cancel(source)
                source.condition.notify_all()
        await self.drain(asyncio.gather(*(s.task for s in sources), return_exceptions=True),
                         propagate_cancel=False)

    @staticmethod
    def _cancel(source):
        if not source.stopping and not source.task.done():
            source.stopping = True
            source.task.cancel()

    async def close(self):
        self.closing = True
        await self.invalidate(RapError(grpc.StatusCode.UNAVAILABLE, 'read service is closing'))

    def statistics(self):
        return {'sources': len(self.sources), 'source_samples': self.samples, 'deliveries': self.deliveries,
                'cached_bytes': self.cache.used, 'delivery_bytes': self.delivery.used,
                'operation_delivery_bytes': self.operation_delivery.used,
                'peak_cached_bytes': self.cache.peak, 'peak_delivery_bytes': self.delivery.peak,
                'peak_operation_delivery_bytes': self.operation_delivery.peak}
