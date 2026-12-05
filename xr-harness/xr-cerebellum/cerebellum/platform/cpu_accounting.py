"""Exclusive thread CPU clocks for shared Cerebellum workers."""

from contextlib import contextmanager
from functools import wraps
from threading import Lock, local
from time import thread_time_ns

_lock = Lock()
_local = local()
_totals = {}


def add_cpu_time(kind: str, elapsed_ns: int) -> None:
    if elapsed_ns > 0:
        with _lock:
            _totals[kind] = _totals.get(kind, 0) + elapsed_ns


@contextmanager
def cpu_scope(kind):
    previous = getattr(_local, "kind", None)
    if previous == kind:
        yield
        return
    start = thread_time_ns()
    if previous is not None:
        add_cpu_time(previous, start - _local.started)
    _local.kind, _local.started = kind, start
    try:
        yield
    finally:
        end = thread_time_ns()
        add_cpu_time(kind, end - _local.started)
        _local.kind, _local.started = previous, end


def checkpoint_cpu() -> None:
    """Publish progress from the active scope without ending it."""
    kind = getattr(_local, "kind", None)
    if kind is not None:
        end = thread_time_ns()
        add_cpu_time(kind, end - _local.started)
        _local.started = end


def cpu_stream(kind):
    """Measure synchronous producer work between yields and during cleanup."""
    def decorate(function):
        @wraps(function)
        def run(*args, **kwargs):
            stream = function(*args, **kwargs)
            try:
                while True:
                    with cpu_scope(kind):
                        try:
                            value = next(stream)
                        except StopIteration:
                            return
                    yield value
            finally:
                with cpu_scope(kind):
                    stream.close()
        return run
    return decorate


def snapshot() -> dict[str, int]:
    with _lock:
        return dict(_totals)
