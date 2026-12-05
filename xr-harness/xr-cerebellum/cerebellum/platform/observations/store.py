"""Bounded, source-aware observations. No device I/O or application globals.

One producer publishes each atomic source. Consumers have independent cursors;
reading never removes a sample another consumer may still need. Receipt freshness
and source-clock alignment are separate checks, never interchangeable.
"""
from __future__ import annotations

from cpu_accounting import cpu_scope

from collections import deque
import collections
from dataclasses import dataclass, field
import math
import threading
import time
import uuid
from typing import Any, Callable


class ObservationError(RuntimeError):
    def __init__(self, code: str, detail: str = '', *, alignment=None):
        self.code = code
        self.alignment = alignment
        super().__init__(detail or code)


@dataclass(frozen=True, order=True)
class SourceKey:
    connection: str
    instance: str
    capability: str
    variant: str = ''


@dataclass(frozen=True)
class Sample:
    source: SourceKey
    epoch: str
    sequence: int
    timestamp_ns: int
    clock_id: str
    timestamp_source: str
    received_mono: float
    payload: Any = field(repr=False, compare=False)
    size: int = 0

    @property
    def identity(self) -> str:
        return f'{self.epoch}:{self.sequence}'


@dataclass(frozen=True)
class ConsumedRef:
    """Exact state a consumer selected, retained independently of history.

    State payloads are tiny (arm values, no pixels), so provenance retains the
    original protobuf bytes as well as the identity. Payload trim/window may
    evict the sample bytes; an archive must still be able to persist the exact
    values the model consumed. ``consumed_mono`` is when a consumer selected it,
    not when the device produced/received it.
    """
    source: SourceKey
    epoch: str
    sequence: int
    timestamp_ns: int
    clock_id: str
    timestamp_source: str
    received_mono: float
    consumed_mono: float
    payload: bytes = field(default=b'', repr=False, compare=False)

    @property
    def identity(self) -> str:
        return f'{self.epoch}:{self.sequence}'


class _Source:
    def __init__(self, epoch: str):
        self.epoch = epoch
        self.sequence = 0
        self.samples = deque()
        self.bytes = 0
        self.error = ''
        # A source failure has both a stable machine code and a short human
        # detail. ``error`` remains the raw producer status for diagnostics.
        self.error_code = ''
        self.error_detail = ''
        self.dropped = 0
        self.derivatives = {}
        self.derivative_sizes = {}
        self.derivative_bytes = 0
        # Bounded identities of samples selected by consumers. Kept independent
        # of ``samples`` so budget trimming cannot erase consumed references
        # before the archiver has acknowledged them.
        self.consumed = collections.OrderedDict()


class _ArchiveLease:
    """One archive consumer's independent consumed-state cursor and payload set.

    The source/store remains shared: leases only fan out the exact state values
    selected while that consumer was active.  Keeping refs per lease is what
    lets one recorder acknowledge its own work without deleting another
    recorder's pending evidence.
    """
    __slots__ = ('token', 'connection', 'consumer', 'legacy', 'refs', 'overflow', 'last_error')

    def __init__(self, token, connection, consumer):
        self.token = token
        self.connection = connection
        self.consumer = consumer
        self.legacy = consumer is None
        self.refs = collections.OrderedDict()
        self.overflow = 0
        self.last_error = ''


class Store:
    def __init__(self, *, max_samples=128, max_bytes=64 * 1024 * 1024,
                 window_s=5.0, total_bytes=256 * 1024 * 1024, device_bytes=128 * 1024 * 1024,
                 max_derivatives=8, max_consumed=1024,
                 max_consumed_bytes=8 * 1024 * 1024,
                 clock: Callable[[], float] = time.monotonic):
        if (any(not isinstance(value,int) or isinstance(value,bool) or value < 1
                for value in (max_samples,max_bytes,total_bytes,device_bytes,
                              max_derivatives,max_consumed,max_consumed_bytes))
                or not math.isfinite(window_s) or window_s <= 0):
            raise ValueError('invalid observation bounds')
        self.max_samples, self.max_bytes, self.window_s = max_samples, max_bytes, window_s
        self.total_bytes, self.device_bytes = total_bytes, device_bytes
        self.max_derivatives = max_derivatives
        self.max_consumed = max_consumed
        self.max_consumed_bytes = max_consumed_bytes
        self._consumed_count = 0
        self._consumed_bytes = 0
        self.clock = clock
        self.condition = threading.Condition(threading.RLock())
        self.sources: dict[SourceKey, _Source] = {}
        # Consumed-state retention is enabled only by an active package archive.
        # Idle preview/read-only tasks never accumulate refs or hit a bound.
        # ``archive_leases`` stays the legacy connection -> newest-token view;
        # the authoritative fanout state is keyed by token below so several
        # recorders can share one physical source without sharing a cursor.
        self.archive_leases: dict[str, object] = {}
        self._active_leases: dict[object, _ArchiveLease] = {}
        self._leases_by_connection: dict[str, dict[object, _ArchiveLease]] = {}
        # Frozen archives retain their exact payloads and budget charge while
        # a new task acquires the active lease. No disk work occurs at handoff.
        self.sealed_archives: dict[object, tuple[str, tuple[ConsumedRef, ...]]] = {}
        # Refs from a replaced/retired epoch. An active archive lease keeps
        # their exact payloads until the recorder acknowledges them; releasing
        # the lease is the explicit point after which they are unrecoverable.
        self.retired_consumed: list[ConsumedRef] = []
        self.closed = False

    def begin(self, key: SourceKey) -> str:
        """Invalidate the old epoch before reconnect or source replacement."""
        with self.condition:
            if self.closed:
                raise ObservationError('closed')
            previous = self.sources.get(key)
            if previous is not None:
                self._retire_consumed(previous)
            epoch = uuid.uuid4().hex
            self.sources[key] = _Source(epoch)
            self.condition.notify_all()
            return epoch

    @cpu_scope("observation")
    def publish(self, key: SourceKey, epoch: str, payload: Any, *, timestamp_ns=0,
                clock_id='', timestamp_source='unknown', size=0) -> Sample | None:
        """Reject late publications from a replaced stream, without blocking I/O."""
        if size < 0:
            raise ValueError('negative sample size')
        now = self.clock()
        with self.condition:
            source = self.sources.get(key)
            if self.closed or source is None or source.epoch != epoch:
                return None
            if size > min(self.max_bytes, self.total_bytes, self.device_bytes):
                source.error = 'sample_exceeds_capacity'
                self.condition.notify_all()
                raise ObservationError(source.error)
            if source.samples and timestamp_ns > 0 and clock_id:
                previous = source.samples[-1]
                if previous.clock_id == clock_id and previous.timestamp_ns == timestamp_ns:
                    return previous
            source.sequence += 1
            sample = Sample(key, epoch, source.sequence, int(timestamp_ns), str(clock_id),
                            str(timestamp_source), now, payload, int(size))
            source.samples.append(sample)
            source.bytes += size
            # A new accepted sample is the only proof of recovery. It clears
            # the failure atomically with publication, so no reader can observe
            # "error cleared" while only the pre-failure sample is present.
            source.error = ''
            source.error_code = ''
            source.error_detail = ''
            while source.samples and (len(source.samples) > self.max_samples or
                    source.bytes > self.max_bytes or
                    now - source.samples[0].received_mono > self.window_s):
                self._drop_sample(source)
            self._trim_budget(key.connection)
            self.condition.notify_all()
            return sample

    @staticmethod
    def _drop_sample(source):
        old = source.samples.popleft()
        source.bytes -= old.size
        source.dropped += 1
        for key in [key for key in source.derivatives if key[0] == old.sequence]:
            source.derivatives.pop(key, None)
            source.derivative_bytes -= source.derivative_sizes.pop(key, 0)

    @staticmethod
    def _retire_consumed(source):
        """Per-lease refs already survive epoch replacement.

        Retained payloads live on the lease, not on the mutable source, so the
        old connection-wide ``retired_consumed`` handoff is no longer needed.
        """
        return None

    def _sync_connection_view(self, connection):
        """Keep the legacy connection -> newest-token view truthful."""
        leases = self._leases_by_connection.get(connection)
        if leases:
            self.archive_leases[connection] = next(reversed(leases))
        else:
            self.archive_leases.pop(connection, None)

    def _drop_active_lease(self, lease):
        self._active_leases.pop(lease.token, None)
        leases = self._leases_by_connection.get(lease.connection)
        if leases is not None:
            leases.pop(lease.token, None)
            if not leases:
                self._leases_by_connection.pop(lease.connection, None)
        self._sync_connection_view(lease.connection)

    def _active_lease_targets(self, *, connection=None, token=None, consumer=None):
        if token is not None:
            lease = self._active_leases.get(token)
            return [lease] if lease is not None else []
        if consumer is not None:
            return [lease for lease in self._active_leases.values()
                    if lease.consumer == consumer
                    and (connection is None or lease.connection == connection)]
        if connection is not None:
            return list(self._leases_by_connection.get(connection, {}).values())
        return list(self._active_leases.values())

    def acquire_archive_lease(self, connection, *, consumer=None):
        """Attach one independent archive consumer to a shared source.

        A ``consumer`` identity enables fanout: several recorders may lease the
        same physical connection concurrently, each with its own token/refs.
        Omitting ``consumer`` keeps the historical call shape but still returns
        an independent lease.  A duplicate named consumer is rejected because
        it would be the same recorder asking for two cursors.
        """
        if not isinstance(connection, str) or not connection:
            raise ValueError('invalid archive lease connection')
        if consumer is not None and (not isinstance(consumer, str) or not consumer):
            raise ValueError('invalid archive consumer')
        with self.condition:
            if self.closed:
                raise ObservationError('closed')
            leases = self._leases_by_connection.get(connection, {})
            if consumer is not None and any(
                    lease.consumer == consumer for lease in leases.values()):
                raise ObservationError(
                    'archive_lease_conflict',
                    f'archive consumer {consumer} already leased for {connection}')
            token = object()
            lease = _ArchiveLease(token, connection, consumer)
            self._active_leases[token] = lease
            self._leases_by_connection.setdefault(connection, {})[token] = lease
            self._sync_connection_view(connection)
            return token

    def seal_archive_lease(self, connection, token):
        """Freeze only this consumer's pending refs, leaving peers active.

        The frozen token keeps its payload/budget charge until release; other
        recorders on the same connection continue accumulating independently.
        """
        with self.condition:
            sealed = self.sealed_archives.get(token)
            if sealed is not None:
                if sealed[0] != connection:
                    raise ObservationError('archive_lease_mismatch')
                return sealed[1]
            lease = self._active_leases.get(token)
            if lease is None or lease.connection != connection:
                raise ObservationError('archive_lease_mismatch')
            if len(self.sealed_archives) >= 64:
                raise ObservationError('archive_seal_capacity',
                                       'too many unfinished frozen archives')
            pending = tuple(lease.refs.values())
            self.sealed_archives[token] = (connection, pending)
            self._drop_active_lease(lease)
            return pending

    def release_archive_lease(self, connection, token):
        """Release only one consumer; peers and the source stay untouched."""
        with self.condition:
            sealed = self.sealed_archives.get(token)
            if sealed is not None:
                if sealed[0] != connection:
                    return False
                self.sealed_archives.pop(token)
                self._consumed_count -= len(sealed[1])
                self._consumed_bytes -= sum(len(ref.payload) for ref in sealed[1])
                return True
            lease = self._active_leases.get(token)
            if lease is None or lease.connection != connection:
                return False
            refs = tuple(lease.refs.values())
            self._drop_active_lease(lease)
            self._consumed_count -= len(refs)
            self._consumed_bytes -= sum(len(ref.payload) for ref in refs)
            return True

    def _consumed_plan(self, lease, samples, now):
        added = []
        add_count = add_bytes = 0
        for sample in samples:
            if sample.source.connection != lease.connection:
                continue
            source = self.sources.get(sample.source)
            if source is None or source.epoch != sample.epoch:
                continue
            if sample.source.capability != 'state':
                continue
            payload = sample.payload
            if not isinstance(payload, (bytes, bytearray, memoryview)):
                raise ObservationError('invalid_state_payload',
                                       'consumed state payload is not bytes')
            payload = bytes(payload)
            key = (sample.source, sample.epoch, sample.sequence)
            old = lease.refs.get(key)
            old_bytes = len(old.payload) if old is not None else 0
            add_count += 0 if old is not None else 1
            add_bytes += len(payload) - old_bytes
            added.append((key, ConsumedRef(
                sample.source, sample.epoch, sample.sequence, sample.timestamp_ns,
                sample.clock_id, sample.timestamp_source, sample.received_mono,
                now, payload)))
        return added, add_count, add_bytes

    def _consumed_fits(self, lease, add_count, add_bytes):
        # A lone legacy owner keeps the historical global bound across a sealed
        # predecessor. Concurrent owners get per-consumer bounds so one slow
        # archive cannot make a healthy peer fail its own read.
        peers = [peer for peer in
                 self._leases_by_connection.get(lease.connection, {}).values()
                 if peer is not lease]
        sealed = any(connection == lease.connection
                     for connection, _refs in self.sealed_archives.values())
        if lease.legacy and not peers and sealed:
            return (self._consumed_count + add_count <= self.max_consumed and
                    self._consumed_bytes + add_bytes <= self.max_consumed_bytes)
        retained = sum(len(ref.payload) for ref in lease.refs.values())
        return (len(lease.refs) + add_count <= self.max_consumed and
                retained + add_bytes <= self.max_consumed_bytes)

    def _commit_consumed(self, lease, plan):
        added, add_count, add_bytes = plan
        self._consumed_count += add_count
        self._consumed_bytes += add_bytes
        for key, ref in added:
            lease.refs[key] = ref

    def _remember_consumed(self, samples, *, token=None, consumer=None):
        """Retain exact state payloads for one or more independent archives.

        Explicit ``token`` (the real recorder path) fails loudly on capacity so
        its own package never claims an unpersisted value.  A multi-consumer
        read without a token fans out best-effort: one saturated lease is
        marked overflowed and skipped, while its peers still retain the value.
        """
        samples = tuple(samples)
        if not samples:
            return
        now = self.clock()
        if token is not None:
            targets = self._active_lease_targets(token=token)
            explicit = True
        elif consumer is not None:
            targets = self._active_lease_targets(consumer=consumer)
            explicit = False
        else:
            connections = {sample.source.connection for sample in samples}
            targets = []
            for connection in connections:
                targets.extend(self._active_lease_targets(connection=connection))
            explicit = False
        if not targets:
            return
        applied = 0
        failure = None
        for lease in targets:
            plan = self._consumed_plan(lease, samples, now)
            if not plan[0]:
                continue
            if not self._consumed_fits(lease, plan[1], plan[2]):
                lease.overflow += 1
                lease.last_error = 'consumed_archive_capacity'
                detail = (f'consumed state refs exceed {self.max_consumed} refs / '
                          f'{self.max_consumed_bytes} bytes'
                          if lease.legacy else
                          f'consumer {lease.consumer} exceeded '
                          f'{self.max_consumed} refs / {self.max_consumed_bytes} bytes')
                failure = ObservationError('consumed_archive_capacity', detail)
                if explicit or len(targets) == 1:
                    raise failure
                continue
            self._commit_consumed(lease, plan)
            applied += 1
        if failure is not None and applied == 0:
            raise failure

    def consumed_refs(self, keys, *, since_mono=0.0, connection=None,
                      token=None, consumer=None):
        """Exact consumed state refs for one consumer (or the shared view).

        ``token``/``consumer`` select a single fanout lease.  Without either,
        the historical connection/all-lease union is returned for compatibility.
        """
        keys = None if keys is None else set(keys)
        with self.condition:
            targets = self._active_lease_targets(
                connection=connection, token=token, consumer=consumer)
            refs = []
            for lease in targets:
                if connection is not None and lease.connection != connection:
                    continue
                refs.extend(ref for ref in lease.refs.values()
                            if ref.consumed_mono >= since_mono
                            and (keys is None or ref.source in keys))
            refs.sort(key=lambda ref: (ref.consumed_mono, ref.source, ref.sequence))
            return tuple(refs)

    def ack_consumed(self, refs, *, token=None):
        """Acknowledge only the exact refs owned by this consumer.

        The identity check is deliberate: a newer selection of the same
        physical frame (even with equal timestamps) is a different object and
        must survive an older archive's late ack.
        """
        with self.condition:
            targets = self._active_lease_targets(token=token) if token is not None \
                else list(self._active_leases.values())
            for ref in refs:
                for lease in targets:
                    current = lease.refs.get((ref.source, ref.epoch, ref.sequence))
                    if current is ref:
                        lease.refs.pop((ref.source, ref.epoch, ref.sequence), None)
                        self._consumed_count -= 1
                        self._consumed_bytes -= len(current.payload)
                        break

    def archive_status(self):
        """Visible per-consumer retention/overflow state for diagnostics."""
        with self.condition:
            active = [{
                'connection': lease.connection,
                'consumer': lease.consumer,
                'legacy': lease.legacy,
                'refs': len(lease.refs),
                'bytes': sum(len(ref.payload) for ref in lease.refs.values()),
                'overflow': lease.overflow,
                'last_error': lease.last_error,
            } for lease in self._active_leases.values()]
            sealed = [{
                'connection': connection,
                'refs': len(refs),
                'bytes': sum(len(ref.payload) for ref in refs),
            } for connection, refs in self.sealed_archives.values()]
            return {'active': active, 'sealed': sealed,
                    'consumed_refs': self._consumed_count,
                    'consumed_bytes': self._consumed_bytes,
                    'max_consumed': self.max_consumed,
                    'max_consumed_bytes': self.max_consumed_bytes}

    def _trim_budget(self, connection):
        """Bound retained payloads; callers and codecs own their in-flight memory.

        Discard history before latest samples, so a fast camera does not evict
        the only state sample while older camera frames are still retained.
        """
        def trim(items, limit):
            while sum(s.bytes+s.derivative_bytes for _,s in items) > limit:
                histories=[s for _,s in items if len(s.samples)>1]
                if histories:
                    self._drop_sample(min(histories,key=lambda s:s.samples[0].received_mono))
                    continue
                cached=[(s,k) for _,s in items for k in s.derivative_sizes]
                if cached:
                    source,key=cached[0]
                    source.derivatives.pop(key,None)
                    source.derivative_bytes-=source.derivative_sizes.pop(key)
                    continue
                samples=[s for _,s in items if s.samples]
                if not samples: break
                self._drop_sample(min(samples,key=lambda s:s.samples[0].received_mono))
        trim([(k,s) for k,s in self.sources.items() if k.connection==connection],self.device_bytes)
        trim(list(self.sources.items()),self.total_bytes)

    def fail(self, key: SourceKey, epoch: str, error: str, *,
             code: str = 'source_unavailable', detail: str = ''):
        """Record a source failure without replacing identifiable live data.

        ``error`` is producer diagnostics; ``code``/``detail`` are the stable
        contract returned to a consumer. Existing callers get the historical
        generic ``source_unavailable`` code, while an upstream quota can travel
        as its own code and fixed short detail.
        """
        with self.condition:
            source = self.sources.get(key)
            if source is not None and source.epoch == epoch:
                source.error = str(error)
                source.error_code = str(code or 'source_unavailable')
                source.error_detail = str(detail or '')
                self.condition.notify_all()

    @staticmethod
    def _after(sample, cursor):
        if not cursor:
            return True
        try:
            epoch, sequence = cursor.rsplit(':', 1)
            return sample.epoch != epoch or sample.sequence > int(sequence)
        except (ValueError, AttributeError):
            raise ValueError('invalid observation cursor') from None

    def snapshot(self, keys, *, max_age_s=.5, max_skew_s=None, timeout_s=3.0,
                 after: dict[SourceKey, str] | None = None, align_by="source",
                 archive_lease=None, max_source_age_s=None, retain_consumed=True) -> tuple[Sample, ...]:
        """Choose time-near samples, preserving caller order and explicit clocks.

        max_skew_s=None means the caller accepts unaligned data. It does not
        manufacture capture synchronization. prefer_source explicitly permits receipt
        pairing when source clocks differ or are platform receipt clocks.
        `after` requires newer identities
        for each specified source, without causing a fresh device read.
        max_source_age_s optionally requires a recent positive Unix source
        timestamp. Receipt age stays independent; rejected history is neither
        returned nor recorded as consumed while waiting for a newer sample.
        """
        if align_by not in ("source","receipt","prefer_source"):
            raise ValueError("unknown alignment policy")
        keys = tuple(keys)
        if not keys or len(set(keys)) != len(keys):
            raise ValueError('snapshot requires unique sources')
        for value in (max_age_s, timeout_s):
            if not math.isfinite(value) or value < 0:
                raise ValueError('invalid observation deadline')
        if max_skew_s is not None and (not math.isfinite(max_skew_s) or max_skew_s < 0):
            raise ValueError('invalid alignment tolerance')
        if max_source_age_s is not None and (not math.isfinite(max_source_age_s) or max_source_age_s < 0):
            raise ValueError('invalid source age')
        deadline = self.clock() + timeout_s
        with self.condition:
            while True:
                if self.closed:
                    raise ObservationError('closed')
                now = self.clock()
                error = 'missing_source'
                failure = None
                candidates = []
                for key in keys:
                    source = self.sources.get(key)
                    if source is None:
                        break
                    if source.error:
                        # A known failure is not a timeout. Check it even before
                        # the source has any sample: a source rejected from its
                        # very first read still owes the caller that reason.
                        # A specific upstream failure (quota) is surfaced
                        # immediately with its stable code. Generic failures
                        # keep the historical bounded wait, so a transient
                        # camera/source error can still recover inside this
                        # call. No old sample is returned while failed.
                        code = source.error_code or 'source_unavailable'
                        if code != 'source_unavailable':
                            failure = ObservationError(
                                code, source.error_detail or code)
                            break
                        error = 'source_unavailable'
                        break
                    if not source.samples:
                        break
                    frames = [s for s in source.samples
                              if now - s.received_mono <= min(max_age_s, self.window_s)
                              and self._after(s, (after or {}).get(key))]
                    if not frames:
                        error = 'stale_or_no_new_sample'
                        break
                    if max_source_age_s is not None:
                        wall_now = time.time_ns()
                        latest_clock = frames[-1].clock_id
                        frames = [s for s in frames if s.timestamp_ns > 0
                                  and wall_now - s.timestamp_ns <= max_source_age_s * 1e9
                                  and (align_by != 'prefer_source' or s.clock_id == latest_clock)]
                        if not frames:
                            error = 'stale_source_timestamp'
                            break
                    candidates.append(frames)
                if failure is not None:
                    raise failure
                if len(candidates) == len(keys):
                    if max_skew_s is None:
                        selected = tuple(frames[-1] for frames in candidates)
                        if retain_consumed:
                            self._remember_consumed(selected, token=archive_lease)
                        return selected
                    if align_by == 'prefer_source':
                        # Do not select an older transport clock after choosing
                        # the current clock policy (including equal receipt times).
                        candidates = [[s for s in frames if s.clock_id == frames[-1].clock_id]
                                      for frames in candidates]
                    clocks = {frames[-1].clock_id for frames in candidates}
                    by_source = align_by == 'source' or (align_by == 'prefer_source'
                        and len(clocks) == 1 and '' not in clocks and 'platform.receipt' not in clocks)
                    if by_source and (len(clocks) != 1 or '' in clocks):
                        error = 'clock_unaligned'
                    elif by_source and any(frames[-1].timestamp_ns <= 0 for frames in candidates):
                        error = 'timestamp_unknown'
                    else:
                        # Try newest possible anchors first. Histories are bounded.
                        stamp=lambda s: s.timestamp_ns if by_source else s.received_mono*1e9
                        anchors = sorted({stamp(s) for frames in candidates for s in frames}, reverse=True)
                        for anchor in anchors:
                            selected = tuple(min(frames, key=lambda s: abs(stamp(s)-anchor))
                                             for frames in candidates)
                            if by_source and ({s.clock_id for s in selected} != clocks):
                                continue
                            stamps = [stamp(s) for s in selected]
                            if max(stamps)-min(stamps) <= max_skew_s * 1e9:
                                if retain_consumed:
                                    self._remember_consumed(selected, token=archive_lease)
                                return selected
                        error = 'alignment_unavailable'
                remaining = deadline - now
                if remaining <= 0:
                    raise ObservationError(error)
                self.condition.wait(min(remaining, .1))

    def align_history(self, anchors, keys, *, max_skew_s=.1, archive_lease=None):
        """Pair recorded frames with retained state; never fetch or relabel data.

        Source time is usable only under one declared clock. Otherwise explicitly
        compare platform receipt times, which do not prove capture synchronization.
        """
        anchors,keys=tuple(anchors),tuple(keys)
        if not anchors or not keys or not math.isfinite(max_skew_s) or max_skew_s<0:
            raise ValueError('invalid historical alignment request')
        with self.condition:
            if self.closed: raise ObservationError('closed')
            now=self.clock()
            for anchor in anchors:
                source=self.sources.get(anchor.source)
                if source is None or source.epoch!=anchor.epoch:
                    raise ObservationError('source_replaced')
                if now-anchor.received_mono>self.window_s:
                    raise ObservationError('history_expired')
            candidates=[]
            for key in keys:
                source=self.sources.get(key)
                frames=[s for s in source.samples if now-s.received_mono<=self.window_s] if source else []
                if not frames: raise ObservationError('state_history_unavailable')
                candidates.append(frames)
            clocks={s.clock_id for s in anchors}
            clock=next(iter(clocks)) if len(clocks)==1 else ''
            by_source=bool(clock and clock!='platform.receipt' and all(s.timestamp_ns>0 for s in anchors))
            if by_source:
                same=[[s for s in frames if s.clock_id==clock and s.timestamp_ns>0] for frames in candidates]
                if all(same): candidates=same
                else: by_source=False
            stamp=(lambda s:s.timestamp_ns/1e9) if by_source else (lambda s:s.received_mono)
            camera_stamps = [stamp(sample) for sample in anchors]
            center = sum(camera_stamps) / len(camera_stamps)
            selected=tuple(min(frames,key=lambda s:abs(stamp(s)-center)) for frames in candidates)
            state_stamps = [stamp(sample) for sample in selected]
            stamps = camera_stamps + state_stamps
            skew=max(stamps)-min(stamps)
            if skew > max_skew_s:
                camera_span = max(camera_stamps) - min(camera_stamps)
                raise ObservationError('alignment_unavailable', alignment={
                    'cause': 'camera_span' if camera_span > max_skew_s else 'state_offset',
                    'time_basis': 'source_clock' if by_source else 'receipt_only',
                    'camera_span_ms': camera_span * 1000,
                    'state_oldest_offset_ms': (min(state_stamps) - center) * 1000,
                    'state_newest_offset_ms': (max(state_stamps) - center) * 1000,
                    'skew_ms': skew * 1000,
                    'max_skew_ms': max_skew_s * 1000,
                })
            self._remember_consumed(selected, token=archive_lease)
            return selected,{'quality':'source_clock' if by_source else 'receipt_only',
                             'skew_ms':skew*1000,'max_skew_ms':max_skew_s*1000}

    @staticmethod
    def _cancelled(cancel):
        if cancel is None:return False
        if callable(cancel):return bool(cancel())
        is_set=getattr(cancel,'is_set',None)
        return bool(is_set()) if callable(is_set) else bool(cancel)

    def derive(self, sample: Sample, variant: tuple, convert: Callable[[Any], Any], *,
               wait_s=0.0, cancel=None):
        """Single-flight conversion per frame/variant, outside the source lock.

        A Future prevents concurrent model/recorder requests encoding one frame
        twice. Failed conversions are evicted and may be retried. The per-source
        in-flight bound is kept, but a caller may wait ``wait_s`` for a slot
        instead of failing on the first transient burst; the wait is bounded and
        cancellable so source retirement and shutdown never strand a thread.
        """
        from concurrent.futures import Future
        if (not isinstance(wait_s,(int,float)) or isinstance(wait_s,bool)
                or not math.isfinite(wait_s) or wait_s<0):
            raise ValueError('invalid conversion wait')
        deadline=time.monotonic()+wait_s
        owner=False
        while True:
            with self.condition:
                source = self.sources.get(sample.source)
                if source is None or source.epoch != sample.epoch:
                    raise ObservationError('source_replaced')
                if not any(s.sequence == sample.sequence for s in source.samples):
                    raise ObservationError('sample_evicted')
                key = (sample.sequence, variant)
                future = source.derivatives.get(key)
                if future is not None:
                    break
                # Bound in-flight work too; slow conversions cannot accumulate.
                if sum(not f.done() for f in source.derivatives.values()) < self.max_derivatives:
                    future = Future()
                    source.derivatives[key] = future
                    owner = True
                    break
                if wait_s <= 0:
                    raise ObservationError('conversion_capacity',
                                           'conversion_capacity_derive_wait')
                if self._cancelled(cancel):
                    if self.closed:
                        raise ObservationError('closed')
                    current = self.sources.get(sample.source)
                    if current is None or current.epoch != sample.epoch:
                        raise ObservationError('source_replaced')
                    if not any(item.sequence == sample.sequence
                               for item in current.samples):
                        raise ObservationError('sample_evicted')
                    raise ObservationError('conversion_capacity',
                                           'conversion_capacity_derive_wait')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ObservationError('conversion_capacity',
                                           'conversion_capacity_derive_timeout')
                self.condition.wait(min(remaining, .1))
        if owner:
            try:
                value=convert(sample.payload)
                if isinstance(value,(bytes,bytearray,memoryview)):
                    size=len(value)
                elif hasattr(value,'nbytes'):
                    size=int(value.nbytes)
                elif hasattr(value,'planes'):
                    size=sum(plane.buffer_size for plane in value.planes)
                else:
                    import sys
                    size=sys.getsizeof(value)
                if size > min(self.max_bytes, self.total_bytes, self.device_bytes):
                    raise ObservationError('derivative_exceeds_capacity')
                with self.condition:
                    if source.derivatives.get(key) is future:
                        source.derivative_sizes[key]=size
                        source.derivative_bytes+=size
                        for old in list(source.derivatives):
                            if source.derivative_bytes<=self.max_bytes and len(source.derivatives)<=128:
                                break
                            if old!=key and source.derivatives[old].done():
                                source.derivatives.pop(old)
                                source.derivative_bytes-=source.derivative_sizes.pop(old,0)
                        # The result remains valid for callers even if evicted.
                        if source.derivative_bytes>self.max_bytes:
                            source.derivatives.pop(key,None)
                            source.derivative_bytes-=source.derivative_sizes.pop(key,0)
                    self._trim_budget(sample.source.connection)
                future.set_result(value)
                with self.condition: self.condition.notify_all()
            except BaseException as exc:
                future.set_exception(exc)
                with self.condition:
                    if source.derivatives.get(key) is future:
                        source.derivatives.pop(key, None)
                    self.condition.notify_all()
                raise
        value=future.result()
        # Conversion may finish after disconnect/replacement. Eviction within
        # the same source is fine, but an old generation must not escape merely
        # because its expensive conversion had already started.
        with self.condition:
            if self.closed: raise ObservationError('closed')
            if self.sources.get(sample.source) is not source:
                raise ObservationError('source_replaced')
        return value

    def sample_by_identity(self, identity, *, key: SourceKey | None = None):
        """Find an exact retained sample by platform identity (``epoch:seq``).

        This is a read-only lookup in the existing bounded history; it never
        waits for or publishes a new sample.  Callers use it to round-trip a
        frame reference without silently substituting a newer frame.
        """
        identity = str(identity or "")
        if not identity:
            return None
        with self.condition:
            sources = ([self.sources.get(key)] if key is not None
                       else list(self.sources.values()))
            for source in sources:
                if source is None:
                    continue
                for sample in reversed(source.samples):
                    if sample.identity == identity:
                        return sample
        return None

    def sample_state(self, sample: Sample) -> str:
        """active/evicted/replaced for a caller that may have waited."""
        with self.condition:
            source=self.sources.get(sample.source)
            if source is None or source.epoch!=sample.epoch:return 'replaced'
            if not any(item.sequence==sample.sequence for item in source.samples):
                return 'evicted'
            return 'active'

    def status(self, *, include_rate=False):
        with self.condition:
            now = self.clock()
            rows = []
            for key, source in self.sources.items():
                latest = source.samples[-1] if source.samples else None
                age = now - latest.received_mono if latest is not None else None
                row = {
                    'connection': key.connection, 'instance': key.instance, 'capability': key.capability,
                    'variant': key.variant, 'epoch': source.epoch, 'sequence': source.sequence,
                    'samples': len(source.samples), 'bytes': source.bytes,
                    'derived_bytes': source.derivative_bytes, 'dropped': source.dropped,
                    'age_ms': round(age * 1000, 1) if age is not None else None,
                    'error': source.error, 'error_code': source.error_code,
                    'error_detail': source.error_detail,
                }
                if include_rate:
                    row['received_hz'] = None
                    row['retained_ms'] = None
                    if latest is not None:
                        elapsed = latest.received_mono - source.samples[0].received_mono
                        row['retained_ms'] = round(elapsed * 1000, 1)
                        if elapsed > 0 and age <= 2 and not source.error:
                            row['received_hz'] = round((len(source.samples) - 1) / elapsed, 1)
                rows.append(row)
            return rows

    def remove_source(self, key):
        with self.condition:
            source = self.sources.pop(key, None)
            if source is not None:
                self._retire_consumed(source)
            self.condition.notify_all()

    def remove_connection(self, connection):
        """Invalidate every epoch before an upstream connection is retired."""
        with self.condition:
            for key in list(self.sources):
                if key.connection == connection:
                    source = self.sources.pop(key)
                    self._retire_consumed(source)
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self._active_leases.clear()
            self._leases_by_connection.clear()
            self.archive_leases.clear()
            self.sealed_archives.clear()
            self.retired_consumed.clear()
            self._consumed_count = 0
            self._consumed_bytes = 0
            self.sources.clear()
            self.condition.notify_all()
