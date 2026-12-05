#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Action-window evidence + bounded in-memory frame buffer (recording core).

The gateway observer enqueues compact events only; the recorder thread applies
them and drains proven frames to the sink.  A slow sink or file write therefore
cannot block the motion gateway.

Evidence rules
--------------
* ``published_cursor``: a ``progress`` event whose ``published_steps``
  increased.  Only the bounded interval between the previous receipt and the
  current receipt is claimed; repeated progress never extends an interval.
* ``chunk_window``: the runtime's own ``first_command_unix_ms`` /
  ``last_command_unix_ms``.  Same-clock frames can match the source range
  directly.  Mapping to the platform receipt clock requires an explicit
  ``register_clock_offset``; without one, an unresolved window remains bounded
  and is reported as degraded, never silently shifted.
* explicit ``first_receipt_unix_ms`` / ``last_receipt_unix_ms`` are already on
  the receipt clock.
* Outbound ActionInput (``publish``), accepted/chunk_accepted ACKs, stream
  lifetime and RPC leases are never motion evidence.  A publish only creates a
  bounded *uncertain attempt* so a failed/transport-lost action is auditable;
  it never commits frames.  Successful no-publish actions still record zero.

Clock discipline
----------------
Every frame keeps its source timestamp/clock plus the platform receipt time.
Output records carry both and the match mode.  No remote/local offset is
guessed.  A calibrated source window whose frame has no matching source clock
may fall back to the already-mapped receipt interval, explicitly marked
``source_calibrated_receipt_fallback``.

Sink contract
-------------
The sink is called only from the recorder path, never from the gateway
observer.  Delivery is **at-least-once**: when the sink raises, the frame stays
buffered for retry and is offered again with the same stable ``record_id``
(equal to ``frame_id``).  The sink owns idempotency for that ``record_id``
(upsert/dedup key); this core cannot guarantee exactly-once when a sink
performs a side effect and then raises.  Committed ranges are recorded only
after the sink returns normally, so a failed sink is never reported as
committed.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import base64
import math
import threading

EVIDENCE_CHUNK_WINDOW = "chunk_window"
EVIDENCE_PUBLISHED_CURSOR = "published_cursor"
EVIDENCE_RECEIPT_WINDOW = "receipt_window"
EVIDENCE_UNCERTAIN = "command_attempt_uncertain"
EVIDENCE_NONE = "none"

_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
_ACK_EVENTS = frozenset({"accepted", "chunk_accepted"})
_WINDOW_EPSILON_MS = 1
_ARCHIVED_MAPPING_LIMIT = 512
_UNCERTAIN_HISTORY_LIMIT = 64
_TERMINAL_PROGRESS = object()
_EVIDENCE_RANK = {
    EVIDENCE_CHUNK_WINDOW: 5,
    EVIDENCE_RECEIPT_WINDOW: 4,
    EVIDENCE_PUBLISHED_CURSOR: 3,
    EVIDENCE_UNCERTAIN: 1,
}


def _int_or_none(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(round(value))
    return None


def _struct_number(struct, name):
    """Strict protobuf Struct numeric read.

    ``pb.Value`` may carry a string/bool/null kind whose ``number_value``
    defaults to 0.  Treating that default as a timestamp is forbidden.
    """
    fields = getattr(struct, "fields", None)
    if fields is None:
        return None
    value = fields.get(name) if hasattr(fields, "get") else None
    if value is None:
        return None
    which = getattr(value, "WhichOneof", None)
    if callable(which):
        try:
            if which("kind") != "number_value":
                return None
        except Exception:  # noqa: BLE001 - foreign mock/protobuf object
            return None
    number = getattr(value, "number_value", None)
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return None
    return _int_or_none(number)


def _struct_text(struct, name):
    fields = getattr(struct, "fields", None)
    if fields is None:
        return ""
    value = fields.get(name) if hasattr(fields, "get") else None
    if value is None:
        return ""
    which = getattr(value, "WhichOneof", None)
    if callable(which):
        try:
            if which("kind") != "string_value":
                return ""
        except Exception:  # noqa: BLE001
            return ""
    text = getattr(value, "string_value", "")
    return text if isinstance(text, str) else ""


def _struct_field(struct, name):
    fields = getattr(struct, "fields", None)
    if fields is None:
        return None
    value = fields.get(name) if hasattr(fields, "get") else None
    return getattr(value, "struct_value", None) if value is not None else None


def _struct_string_list(struct, name):
    fields = getattr(struct, "fields", None)
    if fields is None:
        return []
    value = fields.get(name) if hasattr(fields, "get") else None
    items = getattr(value, "list_value", None) if value is not None else None
    if items is None:
        return []
    return [getattr(item, "string_value", "") for item in items.values
            if getattr(item, "string_value", "")]


def _struct_list(struct, name):
    fields = getattr(struct, "fields", None)
    if fields is None:
        return []
    value = fields.get(name) if hasattr(fields, "get") else None
    items = getattr(value, "list_value", None) if value is not None else None
    if items is None:
        return []
    return [getattr(item, "struct_value", None) for item in items.values
            if getattr(item, "struct_value", None) is not None]


def _struct_has(struct, name):
    fields = getattr(struct, "fields", None)
    return bool(fields is not None and hasattr(fields, "get")
                and name in fields)


def _struct_bool(struct, name):
    fields = getattr(struct, "fields", None)
    if fields is None:
        return None
    value = fields.get(name) if hasattr(fields, "get") else None
    if value is None:
        return None
    which = getattr(value, "WhichOneof", None)
    if callable(which):
        try:
            if which("kind") != "bool_value":
                return None
        except Exception:  # noqa: BLE001
            return None
    return bool(getattr(value, "bool_value", False))


def _native_role(roles, name):
    role = _struct_field(roles, name)
    if role is None:
        return None
    sequence = _struct_number(role, "sequence")
    if sequence is None:
        raw = _struct_text(role, "sequence")
        sequence = _int_or_none(raw)
    context = _struct_field(role, "input")
    inner = _struct_field(context, "input") if context is not None else None
    request_id = (_struct_text(inner, "request_id")
                  if inner is not None else "")
    chunk = _struct_field(inner, "chunk") if inner is not None else None
    targets = []
    target_list = _struct_field(context, "targets") if context is not None else None
    fields = getattr(target_list, "fields", None) if target_list is not None else None
    if fields:
        for item in fields.values():
            target = getattr(item, "struct_value", None)
            if target is not None:
                targets.append({
                    "instance_id": _struct_text(target, "instance_id"),
                    "capability": _struct_text(target, "capability"),
                })
    return {
        "sequence": sequence,
        "state": _struct_text(role, "state") or "unknown",
        "reason": _struct_text(role, "reason"),
        "request_id": request_id,
        "stream_id": _struct_text(chunk, "stream_id") if chunk is not None else "",
        "origin_published_steps": (
            _struct_number(chunk, "origin_published_steps")
            if chunk is not None else None),
        "prefix_steps": (_struct_number(chunk, "prefix_steps")
                         if chunk is not None else None),
        "targets": targets,
    }


def _parse_native_wire(message):
    """Parse SDK 84f ``ActionEvent.native_wire`` v1 without inventing fields.

    Returns a compact dict or ``{}`` when the event has no native envelope.
    Unknown versions / bad base64 / missing association are explicit errors;
    correlation roles are kept separate so an accepted new chunk is never
    treated as the executing old chunk.
    """
    wire = getattr(message, "native_wire", None)
    if wire is None:
        return {}
    has_field = getattr(message, "HasField", None)
    if callable(has_field):
        try:
            if not has_field("native_wire"):
                return {}
        except Exception:  # noqa: BLE001 - non-proto fixture
            pass
    version = _struct_text(wire, "version")
    source = _struct_text(wire, "source")
    result = {
        "native_wire_version": version,
        "native_wire_source": source,
        "native_wire_state": "unknown",
        "native_wire_error": "",
        "native_wire": {},
    }
    if version != "rap.native_wire/1":
        result["native_wire_error"] = "unsupported_version"
        return result
    correlation = _struct_field(wire, "correlation")
    roles = _struct_field(correlation, "roles") if correlation is not None else None
    accepted = _native_role(roles, "accepted") if roles is not None else None
    executing = _native_role(roles, "executing") if roles is not None else None
    corr_state = _struct_text(correlation, "state") if correlation is not None else ""
    corr_reason = _struct_text(correlation, "reason") if correlation is not None else ""
    raw_event = None
    raw_b64 = ""
    raw = _struct_field(wire, "raw")
    if raw is not None:
        raw_b64 = _struct_text(raw, "event_b64")
        if raw_b64:
            try:
                from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
                raw_event = v3.WriteEvent.FromString(base64.b64decode(raw_b64))
            except Exception as exc:  # noqa: BLE001 - diagnostic, never fatal
                result["native_wire_error"] = (
                    f"raw_event_decode_failed:{type(exc).__name__}")
        else:
            result["native_wire_error"] = "missing_raw_event"
    else:
        result["native_wire_error"] = "missing_raw_event"

    published = confirmed_steps = executed_sequence = None
    command_clock = ""
    first_command = last_command = None
    first_receipt = last_receipt = None
    finite_window = False
    operation_id = ""
    request_id = (executing or {}).get("request_id") or ""
    if raw_event is not None:
        op = raw_event.operation
        present = {field.name for field, _ in op.ListFields()}
        operation_id = op.operation_id
        request_id = request_id or op.request_id
        if "published_steps" in present:
            published = int(op.published_steps)
        if "executed_sequence" in present:
            executed_sequence = int(op.executed_sequence)
        if _struct_has(op.result, "confirmed_executed_steps"):
            confirmed_steps = _struct_number(
                op.result, "confirmed_executed_steps")
        fields = op.result.fields if op.result is not None else {}
        command_clock = (_struct_text(op.result, "command_clock_id")
                         or _struct_text(op.result, "command_time_source")
                         or _struct_text(op.result, "clock_id")
                         or _struct_text(op.result, "time_source"))
        first_command = _struct_number(op.result, "first_command_unix_ms")
        last_command = _struct_number(op.result, "last_command_unix_ms")
        first_receipt = _struct_number(op.result, "first_receipt_unix_ms")
        last_receipt = _struct_number(op.result, "last_receipt_unix_ms")
        finite_window = (op.status == 'succeeded' and not _struct_has(op.result, 'ack_ledger')
                         and first_command is not None and last_command is not None
                         and 0 < first_command <= last_command and bool(command_clock)
                         and (_struct_number(op.result, 'executed_steps') or 0) > 0)
        if finite_window and confirmed_steps is None:
            confirmed_steps = _struct_number(op.result, 'executed_steps')
        ledger = _struct_field(op.result, "ack_ledger")
        if ledger is not None:
            result["native_ledger_present"] = True
            coverage_fields = ("chunks_total", "chunks_retained",
                               "chunks_dropped", "chunks_truncated",
                               "chunk_sequence_gap")
            result["native_ledger_coverage"] = {
                "chunk_count": _struct_number(ledger, "chunk_count"),
                "chunks_total": _struct_number(ledger, "chunks_total"),
                "chunks_retained": _struct_number(ledger, "chunks_retained"),
                "chunks_dropped": _struct_number(ledger, "chunks_dropped"),
                "chunks_truncated": _struct_bool(ledger, "chunks_truncated"),
                "chunk_sequence_gap": _struct_bool(ledger, "chunk_sequence_gap"),
                "coverage_declared": any(_struct_has(ledger, name)
                                         for name in coverage_fields),
                "unknown": _struct_bool(ledger, "unknown"),
                "incomplete": _struct_bool(ledger, "incomplete"),
                "complete": _struct_bool(ledger, "complete"),
            }
            chunks = []
            for chunk in _struct_list(ledger, "chunks"):
                chunks.append({
                    "sequence": _struct_number(chunk, "sequence"),
                    "chunk_id": _struct_text(chunk, "chunk_id"),
                    "first_command_unix_ms": _struct_number(
                        chunk, "first_command_unix_ms"),
                    "last_command_unix_ms": _struct_number(
                        chunk, "last_command_unix_ms"),
                    "command_clock_id": _struct_text(chunk, "command_clock_id"),
                    "command_time_source": _struct_text(
                        chunk, "command_time_source"),
                    "runtime_id": _struct_text(chunk, "runtime_id"),
                    "episode_id": _struct_text(chunk, "episode_id"),
                    "confirmed_executed_steps": _struct_number(
                        chunk, "confirmed_executed_steps"),
                    "window_comparable": _struct_bool(chunk, "window_comparable"),
                    "request_id": _struct_text(chunk, "request_id"),
                })
            result["native_chunk_windows"] = chunks
            # The operation-level first/last spans inter-chunk thinking gaps.
            # Clear before the final result.update too; the compact merge
            # below also clears them so no SDK Action.result fallback survives.
            first_command = last_command = None
    accepted_only = bool(accepted and not executing and published is None
                         and confirmed_steps is None)
    state = "exact" if corr_state == "exact" else (
        "partial_unknown" if corr_state == "partial_unknown" else "unknown")
    result.update({
        "native_wire_state": state if raw_event is not None else "unknown",
        "native_wire_error": result["native_wire_error"],
        "native_wire": {
            "correlation_state": corr_state,
            "correlation_reason": corr_reason,
            "accepted": accepted,
            "executing": executing,
            "raw_event_b64": raw_b64,
            "operation_id": operation_id,
            "request_id": request_id,
            "published_steps_present": published is not None,
            "executed_steps_present": confirmed_steps is not None,
            "executed_sequence_present": executed_sequence is not None,
            "accepted_only": accepted_only,
        },
        "native_request_id": request_id,
        "native_operation_id": operation_id,
        "native_accepted": accepted,
        "native_executing": executing,
        "native_accepted_only": accepted_only,
        "native_published_steps": published,
        "native_confirmed_executed_steps": confirmed_steps,
        "native_executed_sequence": executed_sequence,
        "native_clock_id": command_clock,
        "native_first_command_ms": first_command,
        "native_last_command_ms": last_command,
        "native_first_receipt_ms": first_receipt,
        "native_last_receipt_ms": last_receipt,
        "native_finite_window": finite_window,
    })
    return result


@dataclass(frozen=True)
class BufferedFrame:
    """One captured frame kept until a trusted window proves it."""

    frame_id: str
    receipt_ms: int
    source_timestamp_ms: int | None = None
    clock_id: str = ""
    payload: object = None
    size_bytes: int = 0


class ActionWindowBuffer:
    """Bounded, evidence-driven frame buffer with a non-blocking observer."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        endpoint: str = "",
        session_id: str = "",
        now_ms=None,
        sink=None,
        started_ms=None,
        max_frames: int = 300,
        max_bytes: int = 32 * 1024 * 1024,
        pre_roll_ms: int = 200,
        post_roll_ms: int = 300,
        max_progress_window_ms: int = 1000,
        max_clock_skew_ms: int = 5000,
        max_window_ms: int = 10 * 60 * 1000,
        max_uncertain_ms: int = 5000,
        max_pending_windows: int = 128,
        max_state_entries: int = 256,
        max_active_windows: int = 64,
        window_retention_ms: int = 60_000,
        event_queue_size: int = 256,
    ) -> None:
        self.enabled = bool(enabled)
        self.endpoint = str(endpoint or "")
        self.session_id = str(session_id or "")
        self._now = now_ms or (lambda: 0)
        self._sink = sink or (lambda frame: None)
        self.started_ms = _int_or_none(started_ms)
        self.max_frames = max(1, int(max_frames))
        self.max_bytes = max(1, int(max_bytes))
        self.pre_roll_ms = max(0, min(5000, int(pre_roll_ms)))
        self.post_roll_ms = max(0, min(5000, int(post_roll_ms)))
        self.max_progress_window_ms = max(1, min(60_000,
                                                  int(max_progress_window_ms)))
        self.max_clock_skew_ms = max(0, int(max_clock_skew_ms))
        self.max_window_ms = max(1, min(24 * 60 * 60 * 1000,
                                         int(max_window_ms)))
        self.max_uncertain_ms = max(1, min(60_000, int(max_uncertain_ms)))
        self.max_pending_windows = max(1, int(max_pending_windows))
        self.max_state_entries = max(1, int(max_state_entries))
        self.max_active_windows = max(1, min(512, int(max_active_windows)))
        self.window_retention_ms = max(1000, int(window_retention_ms))
        self.event_queue_size = max(1, int(event_queue_size))

        self._lock = threading.RLock()
        self._event_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        # Serialises drain cycles without holding ``_lock`` across the sink.
        self._drain_lock = threading.RLock()
        self._events = deque()
        self._closed = False

        self._frames = deque()
        self._buffered_bytes = 0
        self._buffered_ids = set()
        self._dedupe_limit = max(4096, self.max_frames * 2 + 64)
        self._seen_frame_ids = deque(maxlen=self._dedupe_limit)
        self._seen_frame_id_set = set()
        self._last_committed_frame_id = ""

        self._windows = []
        self._archived_window_ranges = []
        self._archived_mappings = []
        self._pending_windows = []
        self._clock_offsets = {}
        self._progress = {}
        self._last_receipt = {}
        self._terminals = {}
        self._attempts = {}
        self._uncertain_attempts = []
        self._uncertain_ranges = []
        self._uncertain_windows = []
        self._uncertain_committed_receipt_ranges = []
        self._uncertain_committed_source_ranges = []
        self._lost_source_ranges = []
        self._terminal_handled = {}
        self._uncertain_window_overflow = 0
        self._native_evidence = []
        self._ledger_window_keys = deque()
        self._ledger_window_key_set = set()

        self._lost_receipt_ranges = []
        self._committed_receipt_ranges = []
        self._committed_source_ranges = []
        self._late_window_ranges = []
        self._clamped_window_ranges = []
        self._event_drop_ranges = []

        self._stats = {
            "received_frames": 0,
            "committed_frames": 0,
            "buffered_frames": 0,
            "evicted_frames": 0,
            "duplicate_frames": 0,
            "ignored_events": 0,
            "publish_packets": 0,
            "ack_events": 0,
            "repeated_progress": 0,
            "post_terminal_progress": 0,
            "unresolved_windows": 0,
            "chunk_windows": 0,
            "late_windows": 0,
            "invalid_windows": 0,
            "clamped_windows": 0,
            "discarded_frames": 0,
            "after_close_events": 0,
            "event_dropped": 0,
            "sink_errors": 0,
            "uncertain_attempts": 0,
            "uncertain_committed_frames": 0,
            "native_wire_events": 0,
            "native_wire_invalid": 0,
            "native_wire_blocked": 0,
            "ledger_chunks": 0,
            "ledger_unknown_chunks": 0,
            "ledger_window_duplicates": 0,
            "ledger_window_truncated": 0,
            "ledger_coverage_unknown": 0,
            "truncated": False,
        }
        self._window_overflow = 0
        self._range_overflow = 0
        self._pending_overflow = 0
        self._state_overflow = 0
        self._archived_overflow = 0
        self._archived_mapping_overflow = 0
        self._uncertain_overflow = 0

    # ------------------------------------------------------------- stats ---
    def _bump_stat(self, name, amount=1):
        with self._stats_lock:
            self._stats[name] = int(self._stats.get(name, 0)) + int(amount)

    def _set_stat(self, name, value):
        with self._stats_lock:
            self._stats[name] = value

    def _set_truncated(self):
        with self._stats_lock:
            self._stats["truncated"] = True

    def _stats_snapshot(self):
        with self._stats_lock:
            return dict(self._stats)

    def set_sink(self, sink):
        """Attach the writer sink before sampling starts (recorder thread)."""
        with self._lock:
            self._sink = sink or (lambda frame: None)

    # ------------------------------------------------------------ clocks ---
    def register_clock_offset(self, clock_id, offset_ms, *, provenance=""):
        """Explicitly calibrate ``receipt = source + offset`` for one clock."""
        if self._closed:
            return {}
        clock_id = str(clock_id or "")
        offset_ms = _int_or_none(offset_ms)
        if not clock_id or offset_ms is None:
            raise ValueError("clock_id and numeric offset_ms are required")
        self.drain_events()
        with self._lock:
            self._clock_offsets[clock_id] = {
                "offset_ms": offset_ms,
                "provenance": str(provenance or "explicit"),
            }
            self._bound_state_locked(self._clock_offsets)
            self._promote_pending_windows_locked()
            result = dict(self._clock_offsets[clock_id])
        self._drain()
        return result

    def _map_source_locked(self, clock_id, source_ms):
        item = self._clock_offsets.get(str(clock_id or ""))
        if item is None or source_ms is None:
            return None
        return int(source_ms) + int(item["offset_ms"])

    # ---------------------------------------------------------- observers ---
    def observe(self, endpoint, direction, message):
        """Non-blocking gateway observer: enqueue a compact event only.

        No frame lock, sink, encoding, file I/O, or deep copy.  A full queue
        drops its oldest entry and records ``event_dropped``.  Never raises
        into the motion path.
        """
        if self._closed:
            with self._event_lock:
                self._bump_stat("after_close_events")
            return
        try:
            event = self._compact_event(endpoint, direction, message)
        except Exception:  # noqa: BLE001 - recording is additive
            event = None
        if event is None:
            with self._event_lock:
                self._bump_stat("ignored_events")
            return
        with self._event_lock:
            if self._closed:
                self._bump_stat("after_close_events")
                return
            if len(self._events) >= self.event_queue_size:
                dropped = self._events.popleft()
                self._bump_stat("event_dropped")
                self._set_truncated()
                self._event_drop_ranges.append(
                    [int(dropped.get("receipt_ms") or 0),
                     int(dropped.get("receipt_ms") or 0) + 1])
                self._merge_ranges(self._event_drop_ranges)
                self._bound_range_list(self._event_drop_ranges)
            self._events.append(event)

    def _compact_event(self, endpoint, direction, message):
        if self.endpoint and str(endpoint or "") != self.endpoint:
            return None
        if direction == "publish":
            if not self._session_matches(message):
                return None
            chunk = getattr(message, "chunk", None)
            request_id = (str(getattr(message, "request_id", "") or "")
                          or str(getattr(chunk, "stream_id", "") or ""))
            return {
                "direction": "publish",
                "receipt_ms": int(self._now()),
                "request_id": request_id,
                "stream_id": str(getattr(chunk, "stream_id", "") or ""),
                "kind": "",
                "status": "",
            }
        if direction != "event":
            return None
        if not self._session_matches(message):
            return None
        action = getattr(message, "action", None)
        result = getattr(action, "result", None)
        native = _parse_native_wire(message)
        event = {
            "direction": "event",
            "receipt_ms": int(self._now()),
            "request_id": str(getattr(action, "request_id", "") or ""),
            "action_id": str(getattr(action, "action_id", "") or ""),
            "stream_id": "",
            "kind": str(getattr(message, "type", "") or ""),
            "status": str(getattr(action, "status", "") or ""),
            "steps": _int_or_none(getattr(action, "published_steps", None)),
            "executed_steps": _struct_number(result, "confirmed_executed_steps"),
            "first_command_ms": _struct_number(result, "first_command_unix_ms"),
            "last_command_ms": _struct_number(result, "last_command_unix_ms"),
            "first_receipt_ms": _struct_number(result, "first_receipt_unix_ms"),
            "last_receipt_ms": _struct_number(result, "last_receipt_unix_ms"),
            "clock_id": (_struct_text(result, "command_clock_id")
                         or _struct_text(result, "clock_id")
                         or _struct_text(result, "command_time_source")
                         or _struct_text(result, "time_source")),
        }
        if native:
            event.update(native)
            error = native.get("native_wire_error") or ""
            event["native_wire_blocked"] = bool(error)
            if native.get("native_request_id"):
                event["request_id"] = native["native_request_id"]
            if "native_published_steps" in native:
                event["steps"] = native.get("native_published_steps")
            if "native_confirmed_executed_steps" in native:
                event["executed_steps"] = native.get(
                    "native_confirmed_executed_steps")
            if native.get("native_accepted_only"):
                event["steps"] = None
                event["executed_steps"] = None
            if native.get("native_clock_id"):
                event["clock_id"] = native["native_clock_id"]
            for source_key, native_key in (
                    ("first_command_ms", "native_first_command_ms"),
                    ("last_command_ms", "native_last_command_ms"),
                    ("first_receipt_ms", "native_first_receipt_ms"),
                    ("last_receipt_ms", "native_last_receipt_ms")):
                if native.get(native_key) is not None:
                    event[source_key] = native[native_key]
            if native.get("native_ledger_present"):
                # Ledger chunk windows are authoritative.  The SDK Action.result
                # whole-operation span must never become a continuous window,
                # even for a chunk_window event.
                event["first_command_ms"] = None
                event["last_command_ms"] = None
        return event

    def _session_matches(self, message):
        if not self.session_id:
            return True
        action = getattr(message, "action", None)
        chunk = getattr(message, "chunk", None)
        values = {
            str(getattr(message, "request_id", "") or ""),
            str(getattr(action, "request_id", "") or ""),
            str(getattr(action, "action_id", "") or ""),
            str(getattr(chunk, "stream_id", "") or ""),
        }
        return self.session_id in values

    def drain_events(self):
        """Apply queued evidence in the recorder thread.  Never called by the
        gateway observer."""
        with self._event_lock:
            events = list(self._events)
            self._events.clear()
        if not events:
            return 0
        with self._lock:
            for event in events:
                self._apply_event_locked(event)
            self._prune_windows_locked(int(self._now()))
        return len(events)

    def _apply_event_locked(self, event):
        if event["direction"] == "publish":
            self._bump_stat("publish_packets")
            self._note_attempt_locked(event)
            return
        kind = event["kind"]
        status = event["status"]
        request_id = event["request_id"]
        receipt_ms = int(event["receipt_ms"])
        if event.get("native_wire_version"):
            self._bump_stat("native_wire_events")
            self._native_evidence.append({
                "version": event.get("native_wire_version"),
                "source": event.get("native_wire_source"),
                "state": event.get("native_wire_state"),
                "error": event.get("native_wire_error"),
                "request_id": event.get("native_request_id"),
                "operation_id": event.get("native_operation_id"),
                "accepted": event.get("native_accepted"),
                "executing": event.get("native_executing"),
                "raw_event_b64": (event.get("native_wire") or {}).get(
                    "raw_event_b64", ""),
                "ledger_coverage": event.get("native_ledger_coverage"),
                "chunk_windows": event.get("native_chunk_windows"),
            })
            if len(self._native_evidence) > 16:
                del self._native_evidence[:-16]
        if event.get("native_wire_error"):
            self._bump_stat("native_wire_invalid")
        if event.get("native_wire_blocked") and kind in {
                "progress", "chunk_window"}:
            self._bump_stat("native_wire_blocked")
            return
        if event.get("native_ledger_present") and not event.get(
                "native_wire_blocked"):
            self._note_ledger_windows_locked(request_id, event, receipt_ms)
        if kind in _ACK_EVENTS:
            self._bump_stat("ack_events")
            return
        if kind == "progress":
            steps = event["steps"]
            if steps is None:
                steps = event.get("executed_steps")
            self._note_progress_locked(request_id, steps, receipt_ms)
            return
        if kind == "chunk_window":
            self._note_chunk_window_locked(request_id, event, receipt_ms)
            return
        if status in _TERMINAL or kind in _TERMINAL:
            key = request_id or kind
            if key in self._terminal_handled:
                self._bump_stat("repeated_terminal")
                return
            self._terminal_handled[key] = status or kind
            self._bound_state_locked(self._terminal_handled)
            self._terminals[key] = status or kind
            self._bound_state_locked(self._terminals)
            if event.get('native_finite_window') and not event.get('native_wire_blocked'):
                self._note_chunk_window_locked(request_id, event, receipt_ms)
            if status in {"failed", "cancelled"}:
                self._note_uncertain_from_terminal_locked(
                    request_id, status, receipt_ms, event)
            # A terminal request is not live again.  Replace its progress
            # cursor with a bounded tombstone so an evicted ``_terminals``
            # entry cannot let a late progress pair start a new idle window.
            # Requests that never progressed need no extra state, so terminal
            # churn cannot evict a live tombstone for free.
            if request_id:
                if request_id in self._progress:
                    self._progress[request_id] = _TERMINAL_PROGRESS
                else:
                    self._progress.pop(request_id, None)
                # The progress tombstone is the sole late-progress guard; a
                # stale receipt cursor must not survive its eviction.
                self._last_receipt.pop(request_id, None)
                self._bound_state_locked(self._progress)
            return
        # accepted/chunk_loaded/etc only prove stream liveness.
        self._bump_stat("ignored_events")

    def _note_attempt_locked(self, event):
        request_id = event["request_id"]
        if not request_id:
            return
        existing = self._attempts.get(request_id)
        if existing is None:
            existing = {
                "request_id": request_id,
                "first_receipt_ms": int(event["receipt_ms"]),
                "last_receipt_ms": int(event["receipt_ms"]),
                "publish_count": 0,
                "terminal": False,
            }
            self._attempts[request_id] = existing
            self._bound_state_locked(self._attempts)
        existing["last_receipt_ms"] = int(event["receipt_ms"])
        existing["publish_count"] += 1

    def _note_progress_locked(self, request_id, steps, receipt_ms):
        if request_id in self._terminals:
            self._bump_stat("post_terminal_progress")
            return
        if steps is None:
            self._bump_stat("ignored_events")
            return
        previous_steps = self._progress.get(request_id)
        if previous_steps is _TERMINAL_PROGRESS:
            self._bump_stat("post_terminal_progress")
            return
        previous_receipt = self._last_receipt.get(request_id)
        if previous_steps is not None and steps <= previous_steps:
            self._bump_stat("repeated_progress")
            return
        if previous_receipt is None:
            self._progress[request_id] = steps
            self._last_receipt[request_id] = receipt_ms
            self._bound_state_locked(self._progress)
            self._bound_state_locked(self._last_receipt)
            return
        start = max(previous_receipt, receipt_ms - self.max_progress_window_ms)
        end = receipt_ms
        self._progress[request_id] = steps
        self._last_receipt[request_id] = receipt_ms
        self._bound_state_locked(self._progress)
        self._bound_state_locked(self._last_receipt)
        if start >= end:
            return
        self._add_window_locked({
            "evidence_kind": EVIDENCE_PUBLISHED_CURSOR,
            "time_basis": "receipt",
            "request_id": request_id,
            "start_ms": max(0, start - self.pre_roll_ms),
            "end_ms": end + self.post_roll_ms + _WINDOW_EPSILON_MS,
            "physical": False,
            "degraded": False,
        })

    def _remember_ledger_key_locked(self, key):
        if key in self._ledger_window_key_set:
            self._bump_stat("ledger_window_duplicates")
            return False
        self._ledger_window_keys.append(key)
        self._ledger_window_key_set.add(key)
        if len(self._ledger_window_keys) > 512:
            old = self._ledger_window_keys.popleft()
            self._ledger_window_key_set.discard(old)
        return True

    def _note_ledger_windows_locked(self, request_id, event, receipt_ms):
        chunks = event.get("native_chunk_windows") or []
        coverage = event.get("native_ledger_coverage") or {}
        terminal = (event.get("status") in {"failed", "cancelled"}
                    or event.get("kind") in {"failed", "cancelled"})
        if coverage.get("coverage_declared") is False:
            # Legacy ledger has chunk_count but no coverage flags.  Keep the
            # real chunk windows and mark the coverage as explicitly unknown.
            self._bump_stat("ledger_coverage_unknown")
        if any(coverage.get(key) for key in (
                "chunks_dropped", "chunks_truncated", "chunk_sequence_gap",
                "unknown", "incomplete")):
            self._set_truncated()
        for chunk in chunks:
            first = chunk.get("first_command_unix_ms")
            last = chunk.get("last_command_unix_ms")
            clock = str(chunk.get("command_clock_id") or "")
            sequence = chunk.get("sequence")
            key = (request_id, sequence, chunk.get("chunk_id", ""),
                   first, last, clock)
            if not self._remember_ledger_key_locked(key):
                continue
            self._bump_stat("ledger_chunks")
            if (not chunk.get("window_comparable") or not clock
                    or not _valid_bounded_span(first, last, self.max_window_ms)):
                self._bump_stat("ledger_unknown_chunks")
                self._set_truncated()
                continue
            if terminal:
                if int(last) - int(first) > self.max_uncertain_ms:
                    self._bump_stat("ledger_window_truncated")
                    self._set_truncated()
                self._record_uncertain_locked(
                    request_id, receipt_ms, receipt_ms + 1,
                    reason=f"terminal_ledger_{event.get('status') or event.get('kind')}",
                    source_start=first, source_end=last, clock_id=clock,
                    status=event.get("status") or event.get("kind") or "")
            else:
                self._note_chunk_window_locked(request_id, {
                    "first_command_ms": first,
                    "last_command_ms": last,
                    "first_receipt_ms": None,
                    "last_receipt_ms": None,
                    "clock_id": clock,
                }, receipt_ms)

    def _note_chunk_window_locked(self, request_id, event, receipt_ms):
        first = event["first_command_ms"]
        last = event["last_command_ms"]
        first_receipt = event["first_receipt_ms"]
        last_receipt = event["last_receipt_ms"]
        clock_id = event["clock_id"]
        self._bump_stat("chunk_windows")
        if first_receipt is not None and last_receipt is not None:
            # Explicit receipt evidence is authoritative.  Validate it on its
            # own and never fall through to unrelated source fields: an invalid
            # receipt pair must not be counted invalid and then become a
            # trusted window through the source path.
            if (not _valid_bounded_span(first_receipt, last_receipt,
                                        self.max_window_ms)
                    or last_receipt > receipt_ms + self.max_clock_skew_ms):
                self._bump_stat("invalid_windows")
                return
            self._add_window_locked({
                "evidence_kind": EVIDENCE_RECEIPT_WINDOW,
                "time_basis": "receipt",
                "request_id": request_id,
                "start_ms": max(0, first_receipt - self.pre_roll_ms),
                "end_ms": last_receipt + self.post_roll_ms + _WINDOW_EPSILON_MS,
                "source_receipt_start_ms": first_receipt,
                "source_receipt_end_ms": last_receipt,
                "physical": False,
                "degraded": False,
            })
            return
        # The source route is independent: both values must be real positive
        # timestamps and the span must stay inside the bounded window budget,
        # even while the window is still pending (no clock offset is guessed).
        if not _valid_bounded_span(first, last, self.max_window_ms):
            self._bump_stat("invalid_windows")
            return
        window = {
            "evidence_kind": EVIDENCE_CHUNK_WINDOW,
            "request_id": request_id,
            "physical": False,
            "degraded": False,
            "observed_at_ms": receipt_ms,
            "time_basis": "source",
            "clock_id": clock_id,
            "source_start_ms": first,
            "source_end_ms": last,
        }
        mapped = self._map_source_locked(clock_id, first)
        mapped_end = self._map_source_locked(clock_id, last)
        if mapped is not None and mapped_end is not None:
            window.update(
                time_basis="source_calibrated",
                start_ms=max(0, mapped - self.pre_roll_ms),
                end_ms=mapped_end + self.post_roll_ms + _WINDOW_EPSILON_MS,
            )
            self._add_window_locked(window)
            return
        # Same-clock frames can still match the source range directly at drain
        # time; no receipt offset is invented.  Keep the pending window bounded.
        self._bump_stat("unresolved_windows")
        self._pending_windows.append(window)
        if len(self._pending_windows) > self.max_pending_windows:
            dropped = len(self._pending_windows) - self.max_pending_windows
            self._pending_overflow += dropped
            self._set_truncated()
            del self._pending_windows[:dropped]

    def _note_uncertain_from_terminal_locked(self, request_id, status,
                                             receipt_ms, event):
        if not request_id:
            return
        attempt = self._attempts.get(request_id)
        if attempt is None:
            return
        existing_end = max(
            [int(window["end_ms"]) for window in self._windows
             if window.get("request_id") == request_id
             and window.get("end_ms") is not None] or [0])
        start = max(existing_end, int(attempt["first_receipt_ms"]),
                    receipt_ms - self.max_uncertain_ms)
        end = max(int(attempt["last_receipt_ms"]), receipt_ms)
        end = min(end, start + self.max_uncertain_ms)
        source_start = event.get("first_command_ms")
        source_end = event.get("last_command_ms")
        clock_id = str(event.get("clock_id") or "")
        if event.get("native_wire_blocked") or event.get("native_ledger_present"):
            source_start = source_end = None
            clock_id = ""
        if not (_valid_span(source_start, source_end)):
            source_start = source_end = None
        if not event.get("native_ledger_present") and (
                source_start is None or source_end is None or not clock_id):
            # No trusted source interval: keep the audit attempt only.  Do not
            # map local receipt time onto a remote unix clock.
            source_start = source_end = None
            for window in reversed(self._windows + self._pending_windows):
                if window.get("request_id") != request_id:
                    continue
                if window.get("source_start_ms") is not None:
                    source_start = window.get("source_start_ms")
                    source_end = window.get("source_end_ms")
                    clock_id = str(window.get("clock_id") or "")
                    break
        if source_start is not None and clock_id and end <= start:
            # A same-receipt terminal still carries a real source interval;
            # keep a minimal audit range so the source window is not lost.
            end = start + 1
        if end > start:
            self._record_uncertain_locked(
                request_id, start, end, reason=f"terminal_{status}",
                source_start=source_start, source_end=source_end,
                clock_id=clock_id, status=status)
        attempt["terminal"] = True

    def note_transport_loss(self, request_id="", *, reason="transport_loss",
                            receipt_ms=None, source_start_ms=None,
                            source_end_ms=None, clock_id=""):
        """Record and commit recent *uncertain* frames when a stream dies.

        Source bounds are required for frame commit; otherwise this is audit
        only.  It never creates a confirmed window and never claims physical
        motion.
        """
        now = _int_or_none(receipt_ms)
        if now is None:
            now = int(self._now())
        if self._closed:
            return self.report_locked_snapshot()
        self.drain_events()
        with self._lock:
            attempt = self._attempts.get(str(request_id or ""))
            start = (int(attempt["first_receipt_ms"]) if attempt
                     else max(0, now - self.max_uncertain_ms))
            end = min(max(int(attempt["last_receipt_ms"]) if attempt else now,
                          now), start + self.max_uncertain_ms)
            self._record_uncertain_locked(
                str(request_id or ""), start, end, reason=reason,
                source_start=_int_or_none(source_start_ms),
                source_end=_int_or_none(source_end_ms),
                clock_id=str(clock_id or ""), status="transport_loss")
        self._drain()
        with self._lock:
            return self._report_locked(ended_ms=now, buffered=len(self._frames))

    def _record_uncertain_locked(self, request_id, start, end, *, reason,
                                 source_start=None, source_end=None,
                                 clock_id="", status=""):
        if end <= start:
            return
        item = {
            "request_id": request_id,
            "start_ms": int(start),
            "end_ms": int(end),
            "reason": str(reason or "unknown"),
            "evidence_kind": EVIDENCE_UNCERTAIN,
            "physical": False,
            "uncertain": True,
            "proof_level": ("source_clock_uncertain"
                            if source_start is not None and clock_id
                            else "unknown_no_source_window"),
            "coverage": "source" if source_start is not None and clock_id else "none",
        }
        self._uncertain_attempts.append(item)
        self._uncertain_ranges.append([int(start), int(end)])
        self._merge_ranges(self._uncertain_ranges)
        self._bound_range_list(self._uncertain_ranges)
        if source_start is not None and source_end is not None and clock_id:
            source_start, source_end = int(source_start), int(source_end)
            if source_end < source_start:
                source_start, source_end = source_end, source_start
            source_end = min(source_end, source_start + self.max_uncertain_ms)
            self._uncertain_windows.append({
                "evidence_kind": EVIDENCE_UNCERTAIN,
                "time_basis": "source_uncertain",
                "clock_id": clock_id,
                "request_id": request_id,
                "source_start_ms": source_start,
                "source_end_ms": source_end,
                "reason": str(reason or "unknown"),
                "proof_level": "source_clock_uncertain",
                "physical": False,
                "uncertain": True,
            })
            if len(self._uncertain_windows) > 64:
                dropped = len(self._uncertain_windows) - 64
                del self._uncertain_windows[:dropped]
                self._uncertain_window_overflow += dropped
                self._set_truncated()
        if len(self._uncertain_attempts) > _UNCERTAIN_HISTORY_LIMIT:
            dropped = (len(self._uncertain_attempts)
                       - _UNCERTAIN_HISTORY_LIMIT)
            del self._uncertain_attempts[:dropped]
            self._uncertain_overflow += dropped
            self._set_truncated()
        self._bump_stat("uncertain_attempts")

    # ------------------------------------------------------------- windows ---
    def _promote_pending_windows_locked(self):
        keep = []
        for window in self._pending_windows:
            start = self._map_source_locked(window.get("clock_id"),
                                            window.get("source_start_ms"))
            end = self._map_source_locked(window.get("clock_id"),
                                          window.get("source_end_ms"))
            if start is None or end is None:
                keep.append(window)
                continue
            promoted = dict(window, time_basis="source_calibrated",
                            start_ms=max(0, start - self.pre_roll_ms),
                            end_ms=end + self.post_roll_ms + _WINDOW_EPSILON_MS)
            self._add_window_locked(promoted)
        self._pending_windows = keep

    def _add_window_locked(self, window):
        start = _int_or_none(window.get("start_ms"))
        end = _int_or_none(window.get("end_ms"))
        if start is None or end is None or start < 0 or end <= start:
            self._bump_stat("invalid_windows")
            return
        now = int(self._now())
        if start > now + self.max_clock_skew_ms:
            self._bump_stat("invalid_windows")
            return
        max_end = min(now + self.max_clock_skew_ms, start + self.max_window_ms)
        if end > max_end:
            end = max_end
            if window.get("source_end_ms") is not None:
                delta = max(0, int(window["end_ms"]) - end)
                window["source_end_ms"] = max(
                    int(window.get("source_start_ms") or 0),
                    int(window["source_end_ms"]) - delta)
            self._bump_stat("clamped_windows")
            self._set_truncated()
            self._clamped_window_ranges.append([start, end])
            self._merge_ranges(self._clamped_window_ranges)
            self._bound_range_list(self._clamped_window_ranges)
            if end <= start:
                self._bump_stat("invalid_windows")
                return
        if self._lost_receipt_ranges and self._window_overlaps_lost_locked(
                window, start, end):
            self._set_truncated()
        observed_at = window.get("observed_at_ms")
        if observed_at is not None and end <= int(observed_at):
            self._bump_stat("late_windows")
            self._late_window_ranges.append([start, end])
            self._merge_ranges(self._late_window_ranges)
            self._bound_range_list(self._late_window_ranges)
        incoming = dict(window, start_ms=start, end_ms=end)
        merged = []
        for existing in self._windows:
            compatible = (
                existing.get("time_basis") == incoming.get("time_basis")
                and existing.get("clock_id", "") == incoming.get("clock_id", ""))
            if (compatible
                    and int(existing["start_ms"]) <= int(incoming["end_ms"])
                    and int(incoming["start_ms"]) <= int(existing["end_ms"])):
                incoming["start_ms"] = min(int(existing["start_ms"]),
                                           int(incoming["start_ms"]))
                incoming["end_ms"] = max(int(existing["end_ms"]),
                                         int(incoming["end_ms"]))
                incoming["evidence_kind"] = _stronger_evidence(
                    existing.get("evidence_kind"),
                    incoming.get("evidence_kind"))
                incoming["observed_at_ms"] = max(
                    int(existing.get("observed_at_ms") or 0),
                    int(incoming.get("observed_at_ms") or 0))
            else:
                merged.append(existing)
        merged.append(incoming)
        self._windows = merged
        self._prune_windows_locked(now)

    def _archive_window_locked(self, window):
        self._archived_window_ranges.append(
            [int(window["start_ms"]), int(window["end_ms"])])
        if "source_start_ms" in window:
            self._archived_mappings.append({
                "source_start_ms": int(window["source_start_ms"]),
                "source_end_ms": int(window["source_end_ms"]),
                "output_start_ms": int(window["start_ms"]),
                "output_end_ms": int(window["end_ms"]),
                "time_basis": window.get("time_basis"),
                "evidence_kind": window.get("evidence_kind"),
            })
            if len(self._archived_mappings) > _ARCHIVED_MAPPING_LIMIT:
                dropped = (len(self._archived_mappings)
                           - _ARCHIVED_MAPPING_LIMIT)
                del self._archived_mappings[:dropped]
                self._archived_mapping_overflow += dropped
                self._set_truncated()
        self._merge_ranges(self._archived_window_ranges)
        if len(self._archived_window_ranges) > 512:
            dropped = len(self._archived_window_ranges) - 512
            self._archived_overflow += dropped
            del self._archived_window_ranges[:dropped]
            self._set_truncated()

    def _bound_range_list(self, ranges, limit=256):
        if len(ranges) > limit:
            self._range_overflow += len(ranges) - limit
            del ranges[:-limit]
            self._set_truncated()

    def _window_overlaps_lost_locked(self, window, start, end):
        return any(start < lost_end and end > lost_start
                   for lost_start, lost_end in self._lost_receipt_ranges)

    def _bound_state_locked(self, store):
        dropped = 0
        while len(store) > self.max_state_entries:
            try:
                store.pop(next(iter(store)))
            except (StopIteration, KeyError):
                break
            dropped += 1
        if dropped:
            self._state_overflow += dropped
            # Bounded eviction loses lifecycle knowledge: never present the
            # unaffected-looking remainder as complete evidence.
            self._set_truncated()

    # ------------------------------------------------------------- frames ---
    def add_frame(self, frame: BufferedFrame):
        """Admit one frame; returns True only if this frame was committed now."""
        if not self.enabled:
            with self._drain_lock:
                with self._lock:
                    if self._closed:
                        self._bump_stat("after_close_events")
                        return False
                    self._bump_stat("received_frames")
                committed = self._emit(
                    frame, output_ts_ms=frame.receipt_ms,
                    time_basis="receipt", evidence_kind="skip_disabled")
                with self._lock:
                    if committed:
                        self._bump_stat("committed_frames")
                    else:
                        self._bump_stat("discarded_frames")
                return committed
        with self._drain_lock:
            self.drain_events()
            with self._lock:
                if self._closed:
                    self._bump_stat("after_close_events")
                    return False
                if (frame.frame_id in self._buffered_ids
                        or frame.frame_id in self._seen_frame_id_set):
                    self._bump_stat("duplicate_frames")
                    return False
                self._remember_frame_id_locked(frame.frame_id)
                self._bump_stat("received_frames")
                self._frames.append(frame)
                self._buffered_ids.add(frame.frame_id)
                self._buffered_bytes += max(0, int(frame.size_bytes))
                self._enforce_bounds_locked()
                self._prune_windows_locked(int(self._now()))
            self._drain()
            with self._lock:
                self._set_stat("buffered_frames", len(self._frames))
                return self._last_committed_frame_id == frame.frame_id

    def _remember_frame_id_locked(self, frame_id):
        # Finite dedup contract: remember exactly the last ``_dedupe_limit``
        # admitted distinct frame ids.  Evict explicitly before appending so a
        # deque(maxlen=...) auto-drop can never desynchronise the set, and a
        # redelivery beyond that horizon is a known limitation, not a silent
        # stale rejection; the sink's ``record_id`` idempotency covers it.
        if len(self._seen_frame_ids) >= self._dedupe_limit:
            old = self._seen_frame_ids.popleft()
            self._seen_frame_id_set.discard(old)
        self._seen_frame_ids.append(frame_id)
        self._seen_frame_id_set.add(frame_id)

    def _enforce_bounds_locked(self):
        while self._frames and (
                len(self._frames) > self.max_frames
                or self._buffered_bytes > self.max_bytes):
            lost = self._frames.popleft()
            self._buffered_ids.discard(lost.frame_id)
            self._buffered_bytes -= max(0, int(lost.size_bytes))
            self._bump_stat("evicted_frames")
            self._set_truncated()
            self._lost_receipt_ranges.append(
                [int(lost.receipt_ms), int(lost.receipt_ms) + 1])
            self._merge_ranges(self._lost_receipt_ranges)
            self._bound_range_list(self._lost_receipt_ranges)
            if lost.source_timestamp_ms is not None:
                self._lost_source_ranges.append(
                    [int(lost.source_timestamp_ms),
                     int(lost.source_timestamp_ms) + 1])
                self._merge_ranges(self._lost_source_ranges)
                self._bound_range_list(self._lost_source_ranges)
        self._set_stat("buffered_frames", len(self._frames))

    @staticmethod
    def _merge_ranges(ranges):
        ranges.sort(key=lambda item: (item[0], item[1]))
        merged = []
        for start, end in ranges:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        ranges[:] = merged

    def _frame_covered_locked(self, frame):
        for window in self._windows:
            basis = window.get("time_basis")
            if basis == "receipt":
                if int(window["start_ms"]) <= frame.receipt_ms < int(window["end_ms"]):
                    return window, frame.receipt_ms, "receipt", False
                continue
            if basis != "source_calibrated":
                continue
            # Explicit calibration: compare the mapped receipt time.
            mapped = self._map_source_locked(frame.clock_id,
                                             frame.source_timestamp_ms)
            if mapped is not None and int(window["start_ms"]) <= mapped < int(window["end_ms"]):
                return window, mapped, "source_calibrated", False
            # Same source clock without calibration: direct source comparison.
            if (frame.source_timestamp_ms is not None
                    and window.get("clock_id")
                    and frame.clock_id == window.get("clock_id")
                    and int(window["source_start_ms"]) <= frame.source_timestamp_ms
                    <= int(window["source_end_ms"])):
                return window, frame.receipt_ms, "source_clock_same", False
            # Calibrated window start/end are already receipt-clock values.
            if int(window["start_ms"]) <= frame.receipt_ms < int(window["end_ms"]):
                return window, frame.receipt_ms, "source_calibrated_receipt_fallback", False
        for window in self._pending_windows:
            if (frame.source_timestamp_ms is not None
                    and window.get("clock_id")
                    and frame.clock_id == window.get("clock_id")
                    and int(window["source_start_ms"]) <= frame.source_timestamp_ms
                    <= int(window["source_end_ms"])):
                return window, frame.receipt_ms, "source_clock_same", False
        for window in self._uncertain_windows:
            if not window.get("clock_id") or frame.source_timestamp_ms is None:
                continue
            if frame.clock_id == window.get("clock_id"):
                if (int(window["source_start_ms"]) <= frame.source_timestamp_ms
                        <= int(window["source_end_ms"])):
                    return window, frame.receipt_ms, "uncertain_source_clock", True
            mapped = self._map_source_locked(frame.clock_id,
                                             frame.source_timestamp_ms)
            mapped_start = self._map_source_locked(
                window.get("clock_id"), window.get("source_start_ms"))
            mapped_end = self._map_source_locked(
                window.get("clock_id"), window.get("source_end_ms"))
            if (mapped is not None and mapped_start is not None
                    and mapped_end is not None
                    and mapped_start <= mapped < mapped_end):
                return window, mapped, "uncertain_source_calibrated", True
        return None

    def _drain(self):
        """Commit proven frames without holding ``_lock`` across the sink.

        The drain lock serialises delivery; candidate frames stay referenced in
        ``_frames`` until their sink call returns, so a failed sink loses
        nothing.  A concurrent ``add_frame`` waits on the drain lock before it
        can evict these inflight frames.
        """
        with self._drain_lock:
            with self._lock:
                if (not self._windows and not self._pending_windows
                        and not self._uncertain_windows):
                    return 0
                if not self._frames:
                    return 0
                candidates = []
                for frame in self._frames:
                    covered = self._frame_covered_locked(frame)
                    if covered is None:
                        continue
                    window, output_ts, match, uncertain = covered
                    candidates.append((frame, output_ts, window, match, uncertain))
            if not candidates:
                return 0
            committed = []
            for frame, output_ts, window, match, uncertain in candidates:
                ok = self._emit(
                    frame, output_ts_ms=output_ts, time_basis=match,
                    evidence_kind=window.get("evidence_kind", EVIDENCE_NONE),
                    window=window, match=match, uncertain=uncertain)
                if not ok:
                    # This and all later frame references stay buffered.
                    break
                committed.append(frame)
            if committed:
                committed_ids = {id(frame) for frame in committed}
                with self._lock:
                    self._frames = deque(
                        frame for frame in self._frames
                        if id(frame) not in committed_ids)
                    for frame in committed:
                        self._buffered_ids.discard(frame.frame_id)
                        self._buffered_bytes -= max(
                            0, int(frame.size_bytes))
                        self._bump_stat("committed_frames")
                    self._set_stat("buffered_frames", len(self._frames))
            return len(committed)

    def _emit(self, frame, *, output_ts_ms, time_basis, evidence_kind,
              window=None, match="", uncertain=False):
        record = {
            "frame_id": frame.frame_id,
            # Stable retry identity; the sink must dedupe/upsert on this key.
            "record_id": frame.frame_id,
            "payload": frame.payload,
            "source_timestamp_ms": frame.source_timestamp_ms,
            "clock_id": frame.clock_id,
            "receipt_ms": frame.receipt_ms,
            "output_ts_ms": int(output_ts_ms),
            "time_basis": time_basis,
            "match": match or time_basis,
            "evidence_kind": evidence_kind,
            "physical": False,
            "confirmed": not uncertain,
            "uncertain": bool(uncertain),
            "proof_level": (window or {}).get("proof_level") if uncertain else "confirmed",
            "reason": (window or {}).get("reason", "") if uncertain else "",
        }
        if window is not None:
            record["window"] = {
                "start_ms": (int(window["start_ms"])
                             if window.get("start_ms") is not None else None),
                "end_ms": (int(window["end_ms"])
                           if window.get("end_ms") is not None else None),
                "source_start_ms": window.get("source_start_ms"),
                "source_end_ms": window.get("source_end_ms"),
                "clock_id": window.get("clock_id", ""),
                "evidence_kind": window.get("evidence_kind"),
                "time_basis": window.get("time_basis"),
                "request_id": window.get("request_id", ""),
            }
        try:
            self._sink(record)
        except Exception:  # noqa: BLE001 - writer failure must stay auditable
            self._bump_stat("sink_errors")
            self._set_truncated()
            return False
        # Only a successful sink may claim the window ranges.  A sink that has
        # a side effect and then raises is retried with the same record_id;
        # exactly-once is the sink's contract, not this core's promise.
        with self._lock:
            if window is not None:
                target_receipt = (self._uncertain_committed_receipt_ranges
                                  if uncertain else self._committed_receipt_ranges)
                target_receipt.append(
                    [int(frame.receipt_ms), int(frame.receipt_ms) + 1])
                self._merge_ranges(target_receipt)
                self._bound_range_list(target_receipt)
                if (frame.source_timestamp_ms is not None
                        and match in {"source_calibrated", "source_clock_same",
                                      "uncertain_source_clock",
                                      "uncertain_source_calibrated"}):
                    target_source = (self._uncertain_committed_source_ranges
                                     if uncertain else self._committed_source_ranges)
                    target_source.append(
                        [int(frame.source_timestamp_ms),
                         int(frame.source_timestamp_ms) + 1])
                    self._merge_ranges(target_source)
                    self._bound_range_list(target_source)
                if uncertain:
                    self._bump_stat("uncertain_committed_frames")
            self._last_committed_frame_id = frame.frame_id
        return True

    def _prune_windows_locked(self, now):
        if not self._windows:
            return
        oldest = (min(int(frame.receipt_ms) for frame in self._frames)
                  if self._frames else now)
        cutoff = min(now - self.window_retention_ms,
                     oldest - self.pre_roll_ms - self.max_clock_skew_ms)
        keep = []
        for window in self._windows:
            if int(window.get("end_ms") or 0) < cutoff:
                self._archive_window_locked(window)
            else:
                keep.append(window)
        self._windows = keep
        if len(self._windows) > self.max_active_windows:
            ordered = sorted(self._windows, key=lambda item: int(item["start_ms"]))
            excess = len(ordered) - self.max_active_windows
            for window in ordered[:excess]:
                self._archive_window_locked(window)
            self._windows = ordered[excess:]
            self._window_overflow += excess

    def drain(self):
        """Apply queued evidence, then commit proven frames (recorder thread)."""
        if self._closed:
            return 0
        self.drain_events()
        return self._drain()

    def flush_pending(self):
        """Retry unresolved windows after an explicit calibration."""
        if self._closed:
            return 0
        self.drain_events()
        with self._lock:
            self._promote_pending_windows_locked()
        return self._drain()

    def close(self, ended_ms=None):
        """Freeze evidence, drain proven frames, return auditable report."""
        with self._event_lock:
            already = self._closed
            self._closed = True
            events = list(self._events)
            self._events.clear()
        with self._lock:
            for event in events:
                self._apply_event_locked(event)
            if already:
                return self.report_locked_snapshot(ended_ms=ended_ms)
            self._promote_pending_windows_locked()
        self._drain()
        with self._lock:
            discarded = len(self._frames)
            self._bump_stat("discarded_frames", discarded)
            self._set_stat("buffered_frames", 0)
            self._set_stat("buffered_bytes", 0)
            self._frames.clear()
            self._buffered_ids.clear()
            self._buffered_bytes = 0
            locked = self._report_locked(ended_ms=ended_ms, buffered=0)
            locked["discarded_frames"] = discarded
            locked["stats"] = self._stats_snapshot()
            return locked

    def report(self, ended_ms=None):
        """Non-destructive status snapshot (no sink, no frame commit)."""
        self.drain_events()
        with self._lock:
            return self.report_locked_snapshot(ended_ms=ended_ms)

    def report_locked_snapshot(self, ended_ms=None):
        """Caller must hold ``_lock`` (or use ``report``)."""
        locked = self._report_locked(ended_ms=ended_ms,
                                     buffered=len(self._frames))
        locked["stats"] = self._stats_snapshot()
        locked["stats"]["buffered_frames"] = len(self._frames)
        locked["stats"]["buffered_bytes"] = self._buffered_bytes
        return locked

    def _report_locked(self, *, ended_ms, buffered):
        stats = self._stats_snapshot()
        windows = list(self._windows)
        windows += [dict(item, time_basis="source_unresolved")
                    for item in self._pending_windows]
        windows += [{"start_ms": start, "end_ms": end, "archived": True,
                     "time_basis": "receipt", "evidence_kind": EVIDENCE_NONE}
                    for start, end in self._archived_window_ranges]
        evidence_kind = EVIDENCE_NONE
        for item in windows:
            if _EVIDENCE_RANK.get(item.get("evidence_kind"), 0) > \
                    _EVIDENCE_RANK.get(evidence_kind, 0):
                evidence_kind = item.get("evidence_kind")
        kept = _merge_intervals(
            [[int(w["start_ms"]), int(w["end_ms"])] for w in windows
             if "start_ms" in w and "end_ms" in w]
            + [list(r) for r in self._uncertain_committed_receipt_ranges])
        started = self.started_ms
        if started is None:
            starts = [int(w["start_ms"]) for w in windows if "start_ms" in w]
            if starts:
                started = min(starts)
        if ended_ms is not None:
            kept = _clip_intervals(kept, started, int(ended_ms))
        removed = (_complement_intervals(kept, started, int(ended_ms))
                   if started is not None and ended_ms is not None else [])
        mappings = list(self._archived_mappings)
        for item in windows:
            if "source_start_ms" in item and "start_ms" in item:
                mappings.append({
                    "source_start_ms": int(item["source_start_ms"]),
                    "source_end_ms": int(item["source_end_ms"]),
                    "output_start_ms": int(item["start_ms"]),
                    "output_end_ms": int(item["end_ms"]),
                    "time_basis": item.get("time_basis"),
                    "evidence_kind": item.get("evidence_kind"),
                })
        state = ("full" if not self.enabled else
                 "committed" if evidence_kind in {
                     EVIDENCE_CHUNK_WINDOW, EVIDENCE_RECEIPT_WINDOW,
                     EVIDENCE_PUBLISHED_CURSOR}
                 else "uncertain_committed"
                 if stats["uncertain_committed_frames"]
                 else "uncertain_attempts" if self._uncertain_attempts
                 else "waiting_for_action_evidence")
        return {
            "enabled": self.enabled,
            "endpoint": self.endpoint,
            "session_id": self.session_id,
            "state": state,
            "evidence_kind": evidence_kind,
            "time_basis": self._window_time_basis(),
            "physical": False,
            "physical_motion_detected": False,
            "evidence_scope": "action_execution_command",
            "degraded": bool(self._pending_windows or self._uncertain_attempts
                             or self._uncertain_windows
                             or stats["uncertain_committed_frames"]
                             or stats.get("ledger_coverage_unknown")
                             or stats["truncated"]),
            "degraded_reasons": (
                (["unresolved_source_clock"] if self._pending_windows else [])
                + (["uncertain_attempt"] if self._uncertain_attempts else [])
                + (["uncertain_frames"]
                   if stats["uncertain_committed_frames"] else [])
                + (["bounded_truncation"] if stats["truncated"] else [])),
            "windows": windows,
            "pending_windows": list(self._pending_windows),
            "archived_window_ranges": [list(r) for r in self._archived_window_ranges],
            "committed_receipt_ranges": [list(r) for r in self._committed_receipt_ranges],
            "committed_source_ranges": [list(r) for r in self._committed_source_ranges],
            "lost_receipt_ranges": [list(r) for r in self._lost_receipt_ranges],
            "late_window_ranges": [list(r) for r in self._late_window_ranges],
            "clamped_window_ranges": [list(r) for r in self._clamped_window_ranges],
            "event_drop_ranges": [list(r) for r in self._event_drop_ranges],
            "uncertain_attempts": list(self._uncertain_attempts),
            "uncertain_windows": list(self._uncertain_windows),
            "uncertain_committed_frames": stats["uncertain_committed_frames"],
            "uncertain_committed_receipt_ranges": [
                list(r) for r in self._uncertain_committed_receipt_ranges],
            "uncertain_committed_source_ranges": [
                list(r) for r in self._uncertain_committed_source_ranges],
            "uncertain_lost_source_ranges": [
                list(r) for r in self._lost_source_ranges],
            "uncertain_overflow": self._uncertain_overflow,
            "native_wire_evidence": list(self._native_evidence),
            "uncertain_window_overflow": self._uncertain_window_overflow,
            "uncertain_coverage": {
                "committed_frames": stats["uncertain_committed_frames"],
                "source_ranges": [list(r) for r in self._uncertain_committed_source_ranges],
                "truncated": bool(self._uncertain_window_overflow
                                  or self._lost_source_ranges),
                "unknown": not bool(self._uncertain_windows),
            },
            "uncertain_receipt_ranges": [list(r) for r in self._uncertain_ranges],
            "output_timeline": {
                "started_ms": started,
                "ended_ms": ended_ms,
                "kept_ranges": [{"start_ms": s, "end_ms": e} for s, e in kept],
                "removed_ranges": [{"start_ms": s, "end_ms": e}
                                   for s, e in removed],
                "source_output_mappings": mappings,
                "time_basis": self._window_time_basis(),
            },
            "window_overflow": self._window_overflow,
            "range_overflow": self._range_overflow,
            "pending_overflow": self._pending_overflow,
            "state_overflow": self._state_overflow,
            "archived_overflow": self._archived_overflow,
            "archived_mapping_overflow": self._archived_mapping_overflow,
            "event_queue_depth": len(self._events),
            "buffered_frames": buffered,
            "truncated": bool(stats["truncated"]),
            "ended_ms": ended_ms,
        }

    def _window_time_basis(self):
        bases = {item.get("time_basis") for item in self._windows}
        if "source_calibrated" in bases:
            return "source_calibrated"
        if "receipt" in bases:
            return "receipt"
        if self._pending_windows:
            return "source_unresolved"
        return "none"


def _valid_span(first, last):
    # Unix-ms timestamps must be positive; a protobuf default 0 is not a time.
    return (first is not None and last is not None
            and first > 0 and last > 0 and last >= first)


def _valid_bounded_span(first, last, max_span_ms):
    """A route is trusted only when its span is finite and bounded."""
    return (_valid_span(first, last)
            and int(last) - int(first) <= int(max_span_ms))


def _stronger_evidence(left, right):
    return (right if _EVIDENCE_RANK.get(right, 0) > _EVIDENCE_RANK.get(left, 0)
            else left)


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _clip_intervals(intervals, started, ended):
    if ended is None or ended <= (started or 0):
        return intervals
    clipped = []
    for start, end in intervals:
        start = max(start, started if started is not None else start)
        end = min(end, ended)
        if end > start:
            clipped.append([start, end])
    return clipped


def _complement_intervals(kept, started, ended):
    if started is None or ended is None or ended <= started:
        return []
    cursor = started
    removed = []
    for start, end in kept:
        start, end = max(start, started), min(end, ended)
        if end <= start:
            continue
        if start > cursor:
            removed.append([cursor, start])
        cursor = max(cursor, end)
    if cursor < ended:
        removed.append([cursor, ended])
    return removed


__all__ = [
    "ActionWindowBuffer",
    "BufferedFrame",
    "EVIDENCE_CHUNK_WINDOW",
    "EVIDENCE_NONE",
    "EVIDENCE_PUBLISHED_CURSOR",
    "EVIDENCE_RECEIPT_WINDOW",
    "EVIDENCE_UNCERTAIN",
]
