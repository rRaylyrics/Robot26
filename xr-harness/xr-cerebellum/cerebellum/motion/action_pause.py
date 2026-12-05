"""Request-scoped cooperative pause; the execution worker retains its cursor.

Only the worker touches hardware. The control RPC never takes the action lock,
and stop/cancellation guards run even while paused. ``paused`` acknowledges a
hold command, not a measurement that the physical robot has stopped moving.
"""
import threading
import time


class ActionPause:
    def __init__(self):
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._request_id = ""
        self._requested = False
        self._paused = False
        self._executed = 0

    def begin(self, request_id, *, paused=False):
        with self._lock:
            self._request_id = request_id
            self._requested = bool(paused)
            self._paused = False
            self._executed = 0
            self._wake.clear()
            if paused:
                self._wake.set()

    def end(self):
        with self._lock:
            self._request_id = ""
            self._requested = self._paused = False
            self._wake.set()

    def set_paused(self, request_id, paused):
        with self._lock:
            active = bool(request_id) and request_id == self._request_id
            if active:
                changed = self._requested != bool(paused)
                self._requested = bool(paused)
                if changed:
                    self._wake.set()
            return dict(request_id=request_id, active=active,
                        pause_requested=active and self._requested,
                        paused=active and self._paused,
                        executed_steps=self._executed if active else 0)

    def advance(self, executed):
        with self._lock:
            self._executed = executed

    def sleep(self, seconds):
        # Pause wakes command pacing immediately, even with a large control_dt.
        if seconds > 0:
            self._wake.wait(seconds)

    def checkpoint(self, ensure_active, begin_hold):
        """Return paused seconds; begin_hold returns a fixed-pose resend callback."""
        ensure_active()
        with self._lock:
            requested = self._requested
            self._wake.clear()
        if not requested:
            return 0.0
        started = time.monotonic()
        resend = begin_hold()
        with self._lock:
            self._paused = True
        try:
            while True:
                ensure_active()
                with self._lock:
                    if not self._requested:
                        break
                    self._wake.clear()
                self._wake.wait(0.01)
                ensure_active()
                with self._lock:
                    requested = self._requested
                if requested:
                    resend()
        finally:
            with self._lock:
                self._paused = False
                self._wake.clear()
        ensure_active()
        return time.monotonic() - started
