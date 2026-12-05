"""Bounded latest RGB observation cache; capture never holds a control lock."""
from __future__ import annotations

import base64
import math
import threading
import time
from typing import Any, Callable, Mapping


class ObservationStreamCache:
    def __init__(self, capture: Callable[[], Mapping[str, Any]], *, hz=10.0,
                 max_age_s=0.75, enabled=True, source_key=None,
                 idle_timeout_s=2.0):
        if not math.isfinite(float(hz)) or not 0 < float(hz) <= 30:
            raise ValueError("observation hz must be finite and within (0, 30]")
        if not math.isfinite(float(max_age_s)) or float(max_age_s) < 0:
            raise ValueError("max_age_s must be finite and nonnegative")
        if not math.isfinite(float(idle_timeout_s)) or float(idle_timeout_s) <= 0:
            raise ValueError("idle_timeout_s must be finite and positive")
        self._capture = capture
        self._source_key = source_key or (lambda: None)
        self._source = self._source_key()
        self._generation = 0
        self._interval_s = 1 / float(hz)
        self._max_age_s = float(max_age_s)
        self._idle_timeout_s = float(idle_timeout_s)
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._capture_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._payload = None
        self._jpeg = {}
        self._captured_mono = None
        self._sequence = self._attempts = self._hits = self._misses = 0
        self._last_capture_ms = None
        self._last_error = None
        self._last_attempt = None
        self._last_demand_mono = None

    def invalidate(self):
        """Discard old frames and reject captures begun before a target switch."""
        with self._lock:
            self._generation += 1
            self._source = self._source_key()
            self._payload = self._captured_mono = self._last_attempt = None
            self._jpeg = {}
            self._last_error = None

    def _sync_source(self):
        if self._source_key() != self._source:
            self.invalidate()

    @staticmethod
    def _clone(payload):
        result = dict(payload)
        result["images"] = [dict(i) for i in payload.get("images", [])]
        if "cache" in result:
            result["cache"] = dict(result["cache"])
        return result

    @staticmethod
    def _age(payload, received_mono):
        # Sample receipt is not camera exposure. A frozen upstream stream must
        # age even if GetObs successfully returns the same image repeatedly.
        timestamp = payload.get("captured_at_unix_ms")
        timestamps = [i.get("timestamp_unix_ms") for i in payload.get("images", [])]
        known = [float(t) for t in [timestamp, *timestamps]
                 if isinstance(t, (float, int)) and math.isfinite(t) and t > 0]
        receipt_age = max(0., time.monotonic() - received_mono)
        return max(receipt_age, max(0., time.time() - min(known) / 1000) if known else 0.)

    def _annotate(self, payload, received_mono, *, cached, sequence, capture_ms, error=None):
        result = self._clone(payload)
        age = self._age(payload, received_mono)
        loading = payload.get("state") == "loading" and payload.get("code") == "environment_reset"
        stale = bool(loading or error or payload.get("error") or age > self._max_age_s)
        result["cache"] = {
            "source": "stream_cache" if cached else "direct_capture",
            "source_key": self._source,
            "sequence": sequence, "age_ms": round(age * 1000, 3),
            "stale": stale, "max_age_ms": self._max_age_s * 1000,
            "capture_ms": capture_ms, "last_error": error,
        }
        if loading:
            result["error"] = ""
        elif stale:
            result["error"] = error or payload.get("error") or "observation_stale"
        return result

    def _refresh_once(self, *, after_attempt=None):
        # Single flight: concurrent cold readers share the result. Explicit
        # fresh captures are serialized and return THEIR result, including failure.
        with self._capture_lock:
            with self._lock:
                self._sync_source()
                generation, source = self._generation, self._source
                if after_attempt is not None and self._attempts != after_attempt:
                    if self._last_attempt is not None:
                        return self._clone(self._last_attempt)
            started = time.perf_counter()
            jpeg = {}
            try:
                raw = self._capture()
                payload = self._clone(raw)
                loading = payload.get("state") == "loading" and payload.get("code") == "environment_reset"
                if not loading:
                    if not payload.get("observation_id") or not payload.get("images"):
                        raise ValueError(payload.get("error") or "empty observation")
                    if payload.get("error"):
                        raise ValueError(str(payload["error"]))
                    for item in payload["images"]:
                        data = base64.b64decode(item.get("base64", ""), validate=True)
                        if not data or not item.get("stream_id"):
                            raise ValueError("empty camera frame")
                        jpeg[item["stream_id"]] = data
            except Exception as exc:
                payload = {"observation_id": None, "images": [],
                           "error": f"{type(exc).__name__}: {exc}"}
            received = time.monotonic()
            elapsed = round((time.perf_counter() - started) * 1000, 3)
            with self._lock:
                if generation != self._generation or source != self._source_key():
                    return {"observation_id": None, "images": [], "error": "observation_target_changed"}
                self._attempts += 1
                self._last_capture_ms = elapsed
                self._last_error = payload.get("error") or None
                if payload.get("state") == "loading" and payload.get("code") == "environment_reset":
                    self._payload = self._captured_mono = None
                    self._jpeg = {}
                elif not self._last_error:
                    self._sequence += 1
                    self._payload, self._jpeg = payload, jpeg
                    self._captured_mono = received
                result = self._annotate(payload, received, cached=False,
                                        sequence=self._sequence, capture_ms=elapsed,
                                        error=self._last_error)
                self._last_attempt = result
                return result

    def _loop(self, initial_attempt=None):
        while not self._stop.is_set():
            with self._lock:
                last_demand = self._last_demand_mono
                idle = (last_demand is not None
                        and time.monotonic() - last_demand >= self._idle_timeout_s)
            if idle:
                break
            started = time.monotonic()
            with self._lock:
                attempt = self._attempts if initial_attempt is None else initial_attempt
                initial_attempt = None
            # A cold foreground reader may race this first refresh. Whichever
            # side wins publishes the frame; the other reuses that attempt.
            self._refresh_once(after_attempt=attempt)
            elapsed = time.monotonic() - started
            with self._lock:
                last_demand = self._last_demand_mono
                remaining_idle = (self._idle_timeout_s - (time.monotonic() - last_demand)
                                  if last_demand is not None else self._idle_timeout_s)
            self._stop.wait(max(0., min(self._interval_s - elapsed, remaining_idle)))

    def start(self):
        if not self._enabled:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            if (self._last_demand_mono is None
                    or time.monotonic() - self._last_demand_mono >= self._idle_timeout_s):
                self._last_demand_mono = time.monotonic()
            self._stop.clear()
            # Capture the initial generation before scheduling the worker.
            # It may not run until a foreground caller has already refreshed.
            self._thread = threading.Thread(target=self._loop,args=(self._attempts,),
                name="system0-observation-stream", daemon=True)
            self._thread.start()
            return True

    def stop(self, timeout_s=1.0):
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(max(0., float(timeout_s)))
        # Retain a timed-out worker's handle. Restart cannot create a second
        # reader or clear the stop event while that worker is still in RPC.

    def get(self, *, force_fresh=False):
        with self._lock:
            self._sync_source()
        if force_fresh or not self._enabled:
            with self._lock:
                self._misses += 1
            return self._refresh_once()
        with self._lock:
            # Only actual /obs or latest-frame consumers keep the high-rate
            # reader alive. WHEP video does not touch this path.
            self._last_demand_mono = time.monotonic()
            attempt = self._attempts
        self.start()
        with self._lock:
            if self._payload is not None:
                cached = self._annotate(self._payload, self._captured_mono,
                    cached=True, sequence=self._sequence,
                    capture_ms=self._last_capture_ms, error=self._last_error)
                if not cached["cache"]["stale"]:
                    self._hits += 1
                    return cached
            self._misses += 1
        return self._refresh_once(after_attempt=attempt)

    def stats(self):
        with self._lock:
            demand_age_ms = (round((time.monotonic() - self._last_demand_mono) * 1000, 3)
                             if self._last_demand_mono is not None else None)
            return {
                "enabled": self._enabled,
                "running": bool(self._thread and self._thread.is_alive()),
                "hz": 1 / self._interval_s, "max_age_ms": self._max_age_s * 1000,
                "idle_timeout_ms": self._idle_timeout_s * 1000,
                "last_demand_age_ms": demand_age_ms,
                "sequence": self._sequence, "attempts": self._attempts,
                "age_ms": round(self._age(self._payload, self._captured_mono) * 1000, 3)
                    if self._payload else None,
                "hits": self._hits, "misses": self._misses,
                "last_capture_ms": self._last_capture_ms, "last_error": self._last_error,
            }

    def frame_bytes(self, stream_id, *, frame_id=None, force_fresh=False):
        """Return one cached frame.

        ``frame_id`` pins the **exact** observation frame.  Without it the
        historical "latest frame for this stream" behaviour is preserved for
        browser/REST callers.  Exact lookup never falls back to a newer frame:
        a missing identity is reported as ``frame not available`` so the
        attachment layer can return an actionable not_found/expired error
        instead of silently handing back an unrelated picture.
        """
        payload = self.get(force_fresh=force_fresh)
        if payload.get("error") or payload["cache"]["stale"]:
            raise LookupError(payload.get("error") or "observation_stale")
        wanted = str(frame_id) if frame_id is not None else None
        image = None
        for item in payload.get("images") or []:
            if not isinstance(item, dict) or item.get("stream_id") != stream_id:
                continue
            if wanted is None or str(item.get("frame_id") or "") == wanted:
                image = item
                break
        if wanted is not None and image is None:
            raise LookupError(f"frame not available: {stream_id}/{wanted}")
        with self._lock:
            if (payload["cache"]["sequence"] == self._sequence
                    and stream_id in self._jpeg
                    and (wanted is None or image is not None)):
                return self._jpeg[stream_id], payload
        # A publication raced the reader: decode the reader's own snapshot.
        if isinstance(image, dict) and image.get("base64"):
            return base64.b64decode(image["base64"], validate=True), payload
        raise LookupError(f"frame not available: {stream_id}"
                          + (f"/{wanted}" if wanted is not None else ""))
