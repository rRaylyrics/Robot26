"""Bounded client-side telemetry for existing native RAP v3 calls."""

from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass, field
from math import ceil
from statistics import fmean
from threading import Lock
from time import monotonic

import grpc

from .rap_v3_protocol import rap_pb2 as pb

WINDOW_S = 120
TRAFFIC_WINDOW_S = 6
LATENCY_SAMPLES = 240
MAX_PEERS = 128
METHODS = ("Describe", "RuntimeStatus", "Read", "Write")
_NON_ERRORS = (grpc.StatusCode.OK, grpc.StatusCode.CANCELLED)


@dataclass
class _Bucket:
    second: int
    calls: int = 0
    errors: int = 0


class _Method:
    def __init__(self):
        self.buckets = deque(maxlen=WINDOW_S)
        self.latencies = deque(maxlen=LATENCY_SAMPLES)
        self.active = 0


@dataclass
class _TrafficBucket:
    second: int
    rx_bytes: int = 0
    tx_bytes: int = 0


@dataclass
class _Peer:
    methods: dict = field(default_factory=dict)
    traffic: deque = field(default_factory=lambda: deque(maxlen=TRAFFIC_WINDOW_S))


class _Registry:
    def __init__(self):
        self._lock = Lock()
        self._peers = {}

    def _peer(self, peer):
        if peer not in self._peers and len(self._peers) >= MAX_PEERS:
            self._peers.pop(next(iter(self._peers)))
        current = self._peers.get(peer)
        if current is None:
            current = self._peers[peer] = _Peer()
        return current

    def record_payload(self, peer, *, rx_bytes=0, tx_bytes=0):
        if not rx_bytes and not tx_bytes:
            return
        with self._lock:
            second = int(monotonic())
            buckets = self._peer(peer).traffic
            if not buckets or buckets[-1].second != second:
                buckets.append(_TrafficBucket(second))
            buckets[-1].rx_bytes += rx_bytes
            buckets[-1].tx_bytes += tx_bytes

    def traffic_snapshot(self, peer):
        with self._lock:
            cutoff = int(monotonic()) - TRAFFIC_WINDOW_S + 1
            current = self._peers.get(peer)
            buckets = [bucket for bucket in current.traffic if bucket.second >= cutoff] if current else []
            return {
                "rx_bps": round(sum(bucket.rx_bytes for bucket in buckets) / TRAFFIC_WINDOW_S, 1),
                "tx_bps": round(sum(bucket.tx_bytes for bucket in buckets) / TRAFFIC_WINDOW_S, 1),
            }

    def _record(self, peer, method, *, call=0, error=0, latency=None, active_delta=0):
        with self._lock:
            second = int(monotonic())
            methods = self._peer(peer).methods
            stats = methods.get(method)
            if stats is None:
                stats = methods[method] = _Method()
            stats.active = max(0, stats.active + active_delta)
            if call or error:
                if not stats.buckets or stats.buckets[-1].second != second:
                    stats.buckets.append(_Bucket(second))
                stats.buckets[-1].calls += call
                stats.buckets[-1].errors += error
            if latency is not None:
                stats.latencies.append((second, latency))

    def opened(self, peer, method, *, stream=False):
        self._record(peer, method, call=1, active_delta=int(stream))

    def finished(self, peer, method, status, *, stream=False):
        if stream or status not in _NON_ERRORS:
            self._record(peer, method, error=int(status not in _NON_ERRORS),
                         active_delta=-int(stream))

    def responded(self, peer, method, started):
        self._record(peer, method, latency=(monotonic() - started) * 1000)

    def snapshot(self, peer):
        with self._lock:
            cutoff = int(monotonic()) - WINDOW_S + 1
            current = self._peers.get(peer)
            methods = current.methods if current else {}
            samples = {}
            for method, stats in methods.items():
                buckets = [bucket for bucket in stats.buckets if bucket.second >= cutoff]
                samples[method] = (sum(b.calls for b in buckets),
                                   sum(b.errors for b in buckets), stats.active,
                                   [ms for second, ms in stats.latencies if second >= cutoff])
        out = {}
        for method in METHODS:
            calls, errors, active, latencies = samples.get(method, (0, 0, 0, []))
            latencies.sort()
            out[method] = {
                "count": calls,
                "errors": errors,
                "active_streams": active,
                "latency_samples": len(latencies),
                "avg_ms": round(fmean(latencies), 1) if latencies else None,
                "p99_ms": round(latencies[ceil(len(latencies) * .99) - 1], 1) if latencies else None,
            }
        return out


REGISTRY = _Registry()
_cpu_scope = nullcontext


def set_cpu_meter(scope):
    """Enable platform-side thread accounting without a robot SDK dependency on it."""
    global _cpu_scope
    _cpu_scope = scope


class PayloadMeteredChannel:
    """Count the RAP stub's already encoded protobuf messages in both directions."""

    def __init__(self, channel, peer):
        self._channel, self._peer = channel, peer

    def _meter(self, make_call, method, request_serializer, response_deserializer, **kwargs):
        def encode(request):
            payload = request_serializer(request)
            REGISTRY.record_payload(self._peer, tx_bytes=len(payload))
            return payload

        def decode(payload):
            REGISTRY.record_payload(self._peer, rx_bytes=len(payload))
            return response_deserializer(payload)

        return make_call(method, request_serializer=encode, response_deserializer=decode, **kwargs)

    def unary_unary(self, method, **kwargs):
        return self._meter(self._channel.unary_unary, method, **kwargs)

    def unary_stream(self, method, **kwargs):
        return self._meter(self._channel.unary_stream, method, **kwargs)

    def stream_stream(self, method, **kwargs):
        return self._meter(self._channel.stream_stream, method, **kwargs)


class _FirstResponse:
    """Preserve the native gRPC iterator and forward its call controls."""

    def __init__(self, call, peer, method, started, stream):
        self._stream = stream
        self._call, self._peer, self._method, self._started = call, peer, method, started
        call.add_done_callback(self._finished)

    def _finished(self, call):
        REGISTRY.finished(self._peer, self._method, call.code(), stream=self._stream)

    def __iter__(self):
        return self

    def __next__(self):
        with _cpu_scope():
            value = next(self._call)
            if self._started is not None:
                REGISTRY.responded(self._peer, self._method, self._started)
                self._started = None
            return value

    def __getattr__(self, name):
        return getattr(self._call, name)


class MonitoredStub:
    def __init__(self, stub, peer):
        self._stub, self._peer = stub, peer

    def _describe(self, request, purpose, **kwargs):
        started = monotonic()
        REGISTRY.opened(self._peer, purpose)
        try:
            with _cpu_scope():
                response = self._stub.Describe(request, **kwargs)
        except grpc.RpcError as exc:
            REGISTRY.finished(self._peer, purpose, exc.code())
            raise
        REGISTRY.responded(self._peer, purpose, started)
        return response

    def Describe(self, request, **kwargs):
        return self._describe(request, "Describe", **kwargs)

    def describe_for_status(self, request, **kwargs):
        return self._describe(request, "RuntimeStatus", **kwargs)

    def _stream(self, method, request, *, stream, **kwargs):
        started = monotonic()
        REGISTRY.opened(self._peer, method, stream=stream)
        try:
            with _cpu_scope():
                call = getattr(self._stub, method)(request, **kwargs)
        except grpc.RpcError as exc:
            REGISTRY.finished(self._peer, method, exc.code(), stream=stream)
            raise
        return _FirstResponse(call, self._peer, method, started, stream)

    def Read(self, request, **kwargs):
        return self._stream("Read", request, stream=request.mode == pb.CONTINUOUS, **kwargs)

    def Write(self, requests, **kwargs):
        return self._stream("Write", requests, stream=True, **kwargs)
