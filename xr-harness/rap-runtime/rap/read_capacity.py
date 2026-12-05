"""Process-wide read budgets, sized from effective CPU and memory limits.

Auto sizing is a bounded starting policy, not a claim about SDK, GPU or network
throughput. Deployment overrides and an actual workload test remain authoritative.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
from pathlib import Path

import grpc

from .model import RapError

MIB = 1024 * 1024


def _number(path):
    try:
        value = Path(path).read_text().strip()
        return int(value) if value != 'max' else None
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class HostCapacity:
    cpus: int
    memory_bytes: int

    @classmethod
    def detect(cls):
        cpus = os.cpu_count() or 1
        if hasattr(os, 'sched_getaffinity'):
            try:
                cpus = min(cpus, len(os.sched_getaffinity(0)))
            except OSError:
                pass
        try:
            quota, period = Path('/sys/fs/cgroup/cpu.max').read_text().split()
            if quota != 'max':
                cpus = min(cpus, max(1, math.ceil(int(quota) / int(period))))
        except (OSError, ValueError, ZeroDivisionError):
            quota = _number('/sys/fs/cgroup/cpu/cpu.cfs_quota_us')
            period = _number('/sys/fs/cgroup/cpu/cpu.cfs_period_us')
            if quota and quota > 0 and period and period > 0:
                cpus = min(cpus, max(1, math.ceil(quota / period)))
        try:
            memory = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
        except (OSError, ValueError, AttributeError):
            memory = 512 * MIB
        for path in ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory/memory.limit_in_bytes'):
            value = _number(path)
            if value is not None and value > 0:
                memory = min(memory, value)
        return cls(max(1, cpus), max(1, memory))


def auto_or_positive(value):
    if value == 'auto' or value is None:
        return None
    if isinstance(value, bool):
        raise ValueError('expected auto or a positive integer')
    result = int(value)
    if result <= 0 or str(result) != str(value):
        raise ValueError('expected auto or a positive integer')
    return result


@dataclass(frozen=True)
class ReadCapacity:
    max_subscribers: int
    max_sources: int
    buffer_bytes: int
    native_workers: int = 4
    operation_reserve: int = 32
    rpc_reserve: int = 32
    send_timeout_s: float = 10.

    def __post_init__(self):
        for name in ('max_subscribers', 'max_sources', 'buffer_bytes', 'native_workers',
                     'operation_reserve', 'rpc_reserve'):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f'{name} must be a positive integer')
        if not math.isfinite(self.send_timeout_s) or self.send_timeout_s <= 0:
            raise ValueError('send_timeout_s must be positive and finite')

    @classmethod
    def resolve(cls, *, max_subscribers=None, max_sources=None, buffer_mib=None,
                native_workers=None, operation_reserve=32, send_timeout_s=10., host=None):
        host = host or HostCapacity.detect()
        max_subscribers, max_sources, buffer_mib, native_workers = (
            auto_or_positive(v) for v in (max_subscribers, max_sources, buffer_mib, native_workers))
        # Memory bounds the CPU-derived profile too. Explicit values are never
        # silently clamped; operators can run their own measured deployment profile.
        subscribers = min(512, max(32, host.cpus * 32), max(32, host.memory_bytes // (8 * MIB)))
        sources = min(128, max(16, host.cpus * 4), max(16, host.memory_bytes // (16 * MIB)))
        buffer = min(256 * MIB, max(8 * MIB, host.memory_bytes // 32))
        return cls(max_subscribers or subscribers, max_sources or sources,
                   buffer_mib * MIB if buffer_mib is not None else buffer,
                   native_workers or min(4, host.cpus), operation_reserve,
                   send_timeout_s=send_timeout_s)

    @property
    def maximum_concurrent_rpcs(self):
        return self.max_subscribers + self.operation_reserve + self.rpc_reserve


class ByteBudget:
    def __init__(self, limit, *, parent=None):
        self.limit, self.used, self.peak = limit, 0, 0
        self.parent = parent

    def replace(self, old, new):
        if new > self.limit or self.used - old + new > self.limit:
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, 'read buffer byte budget exceeded', reason='read_buffer_limit')
        if self.parent is not None:
            self.parent.replace(old, new)
        self.used += new - old
        self.peak = max(self.peak, self.used)

    @contextmanager
    def hold(self, size):
        self.replace(0, size)
        try:
            yield
        finally:
            self.replace(size, 0)
