"""Reserve CPU for execution by pacing complete recording groups."""
from __future__ import annotations

import os
from contextlib import contextmanager
from threading import Lock, local
from time import monotonic_ns, thread_time_ns


def capture_cpu_percent():
    """Budget in percent of one logical CPU, shared by active recorders."""
    try:
        value = float(os.environ.get("CEREBELLUM_RECORDING_CPU_PERCENT", "50"))
    except ValueError:
        value = 50.0
    return value if 5.0 <= value <= 100.0 else 50.0


class CaptureBudget:
    """Charge actual CPU, including a recorder's compression worker.

    A group is the indivisible unit. There is no catch-up credit after an idle
    interval, and contenders drop or retry outside the execution path.
    """

    def __init__(self, *, clock=monotonic_ns, cpu_clock=thread_time_ns):
        self._clock = clock
        self._cpu_clock = cpu_clock
        self._lock = Lock()
        self._owner = local()
        self._next_ns = 0

    @contextmanager
    def group(self, percent, worker_cpu, charge):
        if getattr(self._owner, "active", False):
            yield True
            return
        if not self._lock.acquire(blocking=False):
            yield False
            return
        try:
            started = self._clock()
            if started < self._next_ns:
                yield False
                return
            # Budget deadlines fall between frames. Carry at most one frame's
            # rounding error while the camera is active. Reset after an idle gap.
            frame_ns = 1_000_000_000 // 30
            budget_start = self._next_ns if self._next_ns and started - self._next_ns <= frame_ns else started
            self._owner.active = True
            worker_before = worker_cpu()
            cpu_before = self._cpu_clock()
            try:
                yield True
            finally:
                used = (self._cpu_clock() - cpu_before
                        + max(0, worker_cpu() - worker_before))
                self._next_ns = budget_start + int(used * 100 / percent)
                self._owner.active = False
                charge(used)
        finally:
            self._lock.release()


capture_budget = CaptureBudget()
