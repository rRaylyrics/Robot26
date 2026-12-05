"""Bounded state journal and shared HTTP/WebSocket command arbitration.

Socket readers never call hardware or construct snapshots. The platform sampler
commits a JSON projection here; snapshot + cursor are read under the same lock.
"""
from __future__ import annotations

import copy
import hashlib
import json
import queue
import threading
import time
import uuid
from collections import OrderedDict, deque
from concurrent.futures import Future


def unix_ms():
    return time.time_ns() // 1_000_000


class StateEventHub:
    def __init__(self, snapshot=None, *, capacity=512):
        self.boot_id = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._revision = 0
        self._state = {}
        self._events = deque(maxlen=capacity)
        self._listeners = {}
        self._capture = snapshot
        self._capture_lock = threading.Lock()

    @property
    def revision(self):
        with self._lock:
            return self._revision

    def publish(self, event_type, payload=None, *, source="platform"):
        with self._lock:
            self._revision += 1
            event = dict(event_id=f"evt-{self.boot_id}-{self._revision}",
                         revision=self._revision, type=event_type,
                         server_timestamp_ms=unix_ms(), source=source,
                         payload=copy.deepcopy(payload or {}), boot_id=self.boot_id)
            self._events.append(event)
            # Callbacks only wake readers. Delivery always drains the journal,
            # never callback payloads, so concurrent writers cannot reorder it.
            for wake in tuple(self._listeners.values()):
                try:
                    try:
                        wake()
                    except TypeError:
                        # Compatibility for callers of the former callback
                        # shape, which received the event itself.
                        wake(copy.deepcopy(event))
                except (RuntimeError, TypeError):
                    pass
            return copy.deepcopy(event)

    def commit(self, state, *, source="platform"):
        state = copy.deepcopy(state)
        with self._lock:
            changed = {k: v for k, v in state.items() if k not in self._state or self._state[k] != v}
            removed = [k for k in self._state if k not in state]
            if not changed and not removed:
                return None
            self._state = state
            return self.publish("state.patch", {"set": changed, "remove": removed}, source=source)

    def refresh(self):
        # Only the projector calls capture. Never run disk / hardware reads on
        # a socket loop or while holding the journal lock.
        if self._capture is not None:
            with self._capture_lock:
                self.commit(self._capture())

    def snapshot_message(self):
        with self._lock:
            return dict(type="snapshot", revision=self._revision, boot_id=self.boot_id,
                        state=copy.deepcopy(self._state))

    def replay(self, last_revision, boot_id=None):
        with self._lock:
            if ((boot_id is not None and boot_id != self.boot_id)
                    or type(last_revision) is not int or last_revision < 0
                    or last_revision > self._revision
                    or (last_revision < self._revision and
                        (not self._events or last_revision < self._events[0]["revision"] - 1))):
                return [self.snapshot_message()]
            return copy.deepcopy([e for e in self._events if e["revision"] > last_revision])

    def subscribe(self, wake):
        with self._lock:
            token = uuid.uuid4().hex
            self._listeners[token] = wake
            return token

    def unsubscribe(self, token):
        with self._lock:
            self._listeners.pop(token, None)


class StateProjector:
    """One shared projection, independent of browser count.

    Domain notifications wake it immediately. A bounded cadence also observes
    legacy worker processes that commit state through atomic files.
    """
    def __init__(self, hub, interval_s=0.025, *, idle_interval_s=0.5,
                 is_active=None):
        self.hub = hub
        self.interval_s = max(0.001, float(interval_s))
        # A full snapshot is intentionally not built once per browser.  When
        # no run is active, however, there is also no reason to rebuild the
        # same disk-backed snapshot 40 times per second.  Domain writes call
        # request_refresh() and wake the projector immediately; this cadence
        # is only the compatibility poll for legacy workers which still write
        # their state through files.
        self.idle_interval_s = max(self.interval_s, float(idle_interval_s))
        self.is_active = is_active or (lambda: True)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self.last_error = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self.hub.refresh()
        self._stop.clear()
        def run():
            while not self._stop.is_set():
                try:
                    active = bool(self.is_active())
                except Exception:
                    # A diagnostic callback must never stop the state stream.
                    active = True
                self._wake.wait(self.interval_s if active else self.idle_interval_s)
                self._wake.clear()
                if self._stop.is_set():
                    break
                try:
                    self.hub.refresh()
                    self.last_error = None
                except Exception as exc:
                    self.last_error = str(exc)
        self._thread = threading.Thread(target=run, name="state-projector", daemon=True)
        self._thread.start()

    def request_refresh(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(2)


class CommandArbiter:
    """FIFO admission shared by both transports, with bounded idempotency cache.

    Safety stop has its own lane. Its submission invalidates queued commands
    admitted earlier. State-changing handlers still own the physical gate.
    """
    def __init__(self, dispatch, *, hub=None, context=lambda: {}, max_pending=128,
                 capacity=4096, ttl_s=300, on_complete=None):
        self.hub = hub or StateEventHub()
        self._dispatch, self._context = dispatch, context
        self._queue = queue.Queue(max_pending)
        self._safety = queue.Queue(16)
        self._lock = threading.RLock()
        self._dispatch_lock = threading.RLock()
        self._entries = OrderedDict()
        self._seq = self._cancel_before = 0
        self._capacity, self._ttl = capacity, ttl_s
        self._on_complete = on_complete
        for name, lane in (("control-arbiter", self._queue), ("control-safety", self._safety)):
            threading.Thread(target=self._run, args=(lane,), name=name, daemon=True).start()

    def _emit(self, kind, command, **data):
        payload = {k: command.get(k) for k in ("command_id", "client_id", "operator_id",
                   "button_seq", "server_sequence", "source_epoch", "task_id",
                   "client_timestamp_ms", "path", "action")}
        payload.update(data)
        return self.hub.publish(kind, payload, source=command.get("client_id") or "operator")

    def submit(self, command):
        command = copy.deepcopy(command)
        if not command.get("path"):
            command["path"] = {"stop": "/stop", "pause": "/pause", "resume": "/resume",
                "terminate": "/terminate", "complete": "/human-assist",
                "takeover": "/takeover", "cancel_takeover": "/takeover"}.get(command.get("action"), "")
        command["body"] = command.get("body") or {}
        if not isinstance(command["body"], dict):
            raise ValueError("command body must be an object")
        cid = str(command.get("command_id") or "")
        if not cid or len(cid) > 160:
            raise ValueError("command_id is required (maximum 160 characters)")
        key = cid
        # Transport metadata is excluded: HTTPS and WebSocket retries carry the
        # same intent even when their request IDs / receive timestamps differ.
        intent = {k: command.get(k) for k in ("path", "body", "action",
                  "source_epoch", "task_id", "boot_id", "button_seq", "client_timestamp_ms")}
        fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True, default=str).encode()).hexdigest()
        with self._lock:
            now = time.monotonic()
            for k, item in list(self._entries.items()):
                if item["future"].done() and now - item["created"] > self._ttl:
                    del self._entries[k]
            old = self._entries.get(key)
            if old:
                if old["fingerprint"] != fingerprint:
                    future = Future()
                    future.set_result({"status": 409, "body": {"ok": False, "error": "command_id reused with different content"}})
                    return future
                return old["future"]
            self._seq += 1
            command["server_sequence"] = self._seq
            command["received_at"] = unix_ms()
            # Stamp unstamped legacy HTTP requests at admission, not execution.
            # Idempotency fingerprint deliberately uses the original intent.
            context = self._context()
            for field in ("task_id", "source_epoch", "boot_id"):
                if field not in command and field in context:
                    command[field] = context[field]
            future = Future()
            if len(self._entries) >= self._capacity:
                future.set_result({"status": 503, "body": {"ok": False, "error": "command cache full; retry later"}})
                return future
            lane = self._safety if command.get("path") == "/stop" else self._queue
            if lane.full():
                future.set_result({"status": 429, "body": {"ok": False, "error": "command queue full"}})
                return future
            self._entries[key] = dict(future=future, fingerprint=fingerprint, created=now)
            if lane is self._safety:
                self._cancel_before = command["server_sequence"]
            self._emit("command.received", command, received_at=command["received_at"], queue_depth=lane.qsize())
            # Enqueue under the same admission lock that assigned the sequence.
            lane.put_nowait((command, future))
            return future

    def _run(self, lane):
        while True:
            item = lane.get()
            if item is None:
                lane.task_done()
                return
            command, future = item
            started = time.monotonic()
            try:
                # Admission is FIFO per lane; dispatch itself is one writer so
                # stop cannot race a model or human command already in flight.
                with self._dispatch_lock:
                    # Browser snapshots are display state, not command leases.
                    # A click acts on the current server state even if a run or
                    # gate changed before the next snapshot reached the page.
                    # Motion-writer epochs remain enforced by the runtime.
                    stale = command.get("path") != "/stop" and (
                        command["server_sequence"] < self._cancel_before
                        or (command.get("boot_id") is not None
                            and command["boot_id"] != self.hub.boot_id)
                        or (command.get("expires_at_ms") is not None
                            and unix_ms() > command["expires_at_ms"]))
                    if stale:
                        result = {"status": 409, "body": {"ok": False, "stale": True,
                                  "error": "命令已过期，或已被安全停止/服务重启取消"}}
                    else:
                        self._emit("command.accepted", command,
                                   received_at=command["received_at"], accepted_at=unix_ms())
                        result = self._dispatch(command)
                    if "body" not in result:
                        result = {"status": 200, "body": result}
            except Exception as exc:
                result = {"status": getattr(exc, "status", 500),
                          "body": exc.payload() if callable(getattr(exc, "payload", None)) else
                          {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}
            result["command_id"] = command["command_id"]
            result["server_sequence"] = command["server_sequence"]
            result["received_at"] = command["received_at"]
            result["processing_ms"] = round((time.monotonic() - started) * 1000, 3)
            success = result["status"] < 400 and result["body"].get("ok", True)
            self._emit("command.completed" if success else "command.rejected", command,
                       result=result, completed_at=unix_ms())
            future.set_result(result)
            if self._on_complete:
                try:
                    self._on_complete(result)
                except Exception:
                    pass
            lane.task_done()

    def status(self):
        return {"queue_depth": self._queue.qsize() + self._safety.qsize(), "last_sequence": self._seq}

    def stop(self):
        for lane in (self._queue, self._safety):
            try:
                lane.put_nowait(None)
            except queue.Full:
                pass
