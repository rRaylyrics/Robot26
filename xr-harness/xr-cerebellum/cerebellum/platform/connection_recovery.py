"""Read-only connection recovery, independent of robot motion admission.

Each configured connection has at most one probe in flight and its own retry
backoff. Callbacks snapshot configuration and publish results briefly; neither
callback may wait for a network probe. A successful candidate can be retained
until the control layer permits publication, without probing again.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import logging
import threading
import time


@dataclass
class _Attempt:
    connection: dict
    future: object = None
    ready: bool = False
    profile: object = None
    error: str = ""
    failures: int = 0
    retry_at: float = 0.0


class ConnectionRecovery:
    def __init__(self, snapshot, probe, publish, *, workers=4,
                 retry_s=3.0, max_retry_s=30.0, refresh_s=None, clock=time.monotonic):
        self.snapshot, self.probe, self.publish = snapshot, probe, publish
        self.retry_s, self.max_retry_s, self.clock = retry_s, max_retry_s, clock
        self.workers = workers
        self.refresh_s = refresh_s
        self.attempts = {}
        self.pending = set()
        self.executor = ThreadPoolExecutor(max_workers=workers,
                                           thread_name_prefix="connection-probe")
        self.stopped = threading.Event()
        self.thread = None
        self.log = logging.getLogger("xr.connections")

    def tick(self):
        """Poll completed probes; never wait for an offline endpoint."""
        if self.stopped.is_set():
            return
        self.pending = {future for future in self.pending if not future.done()}
        candidates = self.snapshot()
        if candidates is None:  # A config writer owns the snapshot lock.
            return
        for key, attempt in list(self.attempts.items()):
            if candidates.get(key) is not attempt.connection:
                if attempt.future is not None:
                    attempt.future.cancel()
                del self.attempts[key]
        for key, connection in candidates.items():
            attempt = self.attempts.setdefault(key, _Attempt(connection))
            if attempt.future is not None and attempt.future.done():
                try:
                    attempt.profile = attempt.future.result()
                    attempt.error = ""
                except Exception as exc:
                    attempt.profile, attempt.error = None, str(exc) or type(exc).__name__
                attempt.future, attempt.ready = None, True
            if attempt.ready:
                if not self.publish(connection, attempt.profile, attempt.error):
                    continue  # Preserve the candidate while a task owns control.
                attempt.ready = False
                if not attempt.error:
                    if self.refresh_s is None:
                        del self.attempts[key]
                        continue
                    attempt.failures = 0
                    delay = self.refresh_s
                else:
                    attempt.failures += 1
                    delay = min(self.max_retry_s, self.retry_s * 2 ** min(attempt.failures - 1, 10))
                attempt.retry_at = self.clock() + delay
            if (attempt.future is None and self.clock() >= attempt.retry_at
                    and len(self.pending) < self.workers):
                attempt.future = self.executor.submit(self.probe, connection)
                self.pending.add(attempt.future)

    def start(self):
        def run():
            while not self.stopped.wait(0.25):
                try:
                    self.tick()
                except Exception:
                    self.log.exception("connection recovery iteration failed")
        self.thread = threading.Thread(target=run, name="connection-recovery", daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.executor.shutdown(wait=False, cancel_futures=True)
