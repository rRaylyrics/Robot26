"""The two adapter contracts and their small shared data types."""
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import hashlib
import threading
from typing import Protocol

import grpc
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message
from google.protobuf.struct_pb2 import Struct

from .protocol import rap_pb2 as pb

GRPC_OPTIONS = [("grpc.max_send_message_length", 16 * 1024 * 1024),
                ("grpc.max_receive_message_length", 16 * 1024 * 1024)]


class RapError(Exception):
    def __init__(self, code: grpc.StatusCode, message: str, *, reason: str = ""):
        super().__init__(message)
        self.code = code
        self.reason = reason


class ActionCancelled(Exception):
    """A cancelled execution that may still carry a measured partial result."""
    def __init__(self, message: str = "", result: dict = None):
        super().__init__(message)
        self.result = result


class ActionSuperseded(Exception):
    """A validated RTC successor replaced this chunk at a control-tick boundary."""


class ActionFailed(Exception):
    """A failed execution that still has measured feedback to return."""
    def __init__(self, message: str, result: dict):
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class AckRecord:
    """One actual completed native-control ACK, correlated by RAP.

    ``request_id`` is the public WriteInput.request_id (empty if the caller
    supplied an empty one); ``chunk_id`` is the internal action:sequence
    correlation and is never substituted for the public request id.  One ACK
    reply may carry N actual confirmed SDK control steps via ``control_steps``;
    the reply count is tracked separately.  Times and the command clock are
    optional measurements: an ACK with a known control count still counts when
    its clock/timestamp is absent.
    """
    action_id: str
    request_id: str
    chunk_id: str
    chunk_sequence: int
    ack_sequence: int
    ack_id: str
    dispatch_unix_ns: int | None
    step_completed_ns: int | None
    state_capture_ns: int | None
    command_clock_id: str | None
    command_time_source: str | None
    runtime_id: str | None
    control_steps: int = 1
    physics_steps: int | None = None
    episode_id: str | None = None
    simulation_step: int | None = None
    ack_id_source: str = "rap_correlated_native_reply"
    scope: str = "action"
    units: str = "acknowledged_control_steps"
    source: str = "native_control_ack"


class ActionAckLedger:
    """Explicit opt-in bounded ACK ledger for one action, across its chunks.

    Only explicit new ACK deltas are added.  Confirmed control count is
    independent of whether timing/clock metadata is present.  Physics count is
    summed only from ACKs that actually reported it; an absent count stays
    None, never 0.  Windows follow actual ACK observation order, not min/max
    or cross-clock maxima.  The public terminal view is a compact operation
    and retained-chunk summary (no full ACK arrays).

    Replay protection is ordered, not probabilistic: a higher chunk_sequence
    seals older chunks, and each chunk tracks an ack_sequence high-water mark.
    Sealed/stale ACKs are ignored even after their payload fingerprint leaves
    the bounded recent cache.  A bounded cache of 16-byte payload digests and
    a bounded ack_id index distinguish recent exact repeats from recent
    changed-payload conflicts.  An ACK older than that cache cannot be
    verified; it is ignored and reported as truncated replay coverage, never
    as a verified global conflict and never re-counted.  Operation totals,
    order and window aggregates are scalars, independent of retained chunks.
    """
    SCHEMA = "rap.internal.action_ack_ledger.v1"
    SCOPE = "action"
    UNITS = "acknowledged_control_steps"
    SOURCE = "native_control_ack"
    CHUNK_HISTORY_LIMIT = 64
    DEDUPE_LIMIT = 1024
    ACK_ID_LIMIT = 1024
    CHUNK_REQUEST_ID_MAX = 128

    def __init__(self, action_id: str, request_id: str = "", *,
                 chunk_history_limit: int = CHUNK_HISTORY_LIMIT,
                 dedupe_limit: int = DEDUPE_LIMIT,
                 id_index_limit: int = ACK_ID_LIMIT):
        for name, value in (("chunk_history_limit", chunk_history_limit),
                            ("dedupe_limit", dedupe_limit),
                            ("id_index_limit", id_index_limit)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.action_id = str(action_id)
        self.request_id = str(request_id)
        self._lock = threading.Lock()
        self._chunk_history_limit = chunk_history_limit
        self._dedupe_limit = dedupe_limit
        self._id_index_limit = id_index_limit
        # Bounded containers: compact chunk summaries, recent payload digests,
        # and a recent ack_id index.  No full AckRecord is retained.
        self._chunks = OrderedDict()
        self._fingerprints = OrderedDict()
        self._ack_ids = OrderedDict()
        self._chunk_highwater = 0
        self._chunks_total = 0
        self._chunks_dropped = 0
        self._chunks_truncated = False
        self._chunk_sequence_first = None
        self._chunk_sequence_last = None
        self._chunk_sequence_gap = False
        self._ack_sequence_gap = False
        self._stale_acks_ignored = 0
        self._dedupe_evictions = 0
        self._dedupe_coverage_truncated = False
        self._id_index_evictions = 0
        self._id_index_coverage_truncated = False
        self._replay_verification_truncated = False
        # Whole-operation aggregates; these are never rebuilt from retained
        # chunks, so evicted chunks cannot shrink the operation totals/window.
        self._control_total = 0
        self._ack_count = 0
        self._physics_total = 0
        self._physics_reported = 0
        self._physics_missing = 0
        self._first_dispatch_seen = False
        self._first_observed_dispatch_ns = None
        self._last_observed_dispatch_ns = None
        self._dispatch_missing = False
        self._identity_missing = False
        self._identity_mismatch = False
        self._first_identity = None
        self._order_invalid = False
        self._last_ack_completed_ns = None
        self._last_ack_capture_ns = None
        self._last_ack_simulation_step = None
        self._ack_id_source_first = None
        self._ack_id_source_mixed = False
        self._incomplete = False
        self._unknown = False
        self._incomplete_reason = ""
        self._unknown_reason = ""
        self._succeeded = None

    @staticmethod
    def _time(value):
        # Unix ns zero/negative is the absent sentinel, never an epoch window.
        return value if (isinstance(value, int) and not isinstance(value, bool)
                         and value > 0) else None

    @staticmethod
    def _text(value):
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _fingerprint(ack):
        """Canonical meaningful-payload identity; only the digest is retained."""
        payload = (
            ack.action_id, ack.request_id, ack.chunk_id, ack.chunk_sequence,
            ack.ack_sequence, ack.ack_id, ack.dispatch_unix_ns,
            ack.step_completed_ns, ack.state_capture_ns, ack.command_clock_id,
            ack.command_time_source, ack.runtime_id, ack.control_steps,
            ack.physics_steps, ack.episode_id, ack.simulation_step,
            ack.ack_id_source, ack.scope, ack.units, ack.source,
        )
        return hashlib.blake2b(repr(payload).encode("utf-8"), digest_size=16).digest()

    def _remember_fingerprint(self, key, digest):
        self._fingerprints[key] = digest
        self._fingerprints.move_to_end(key)
        if len(self._fingerprints) > self._dedupe_limit:
            self._fingerprints.popitem(last=False)
            self._dedupe_evictions += 1
            self._dedupe_coverage_truncated = True
            self._replay_verification_truncated = True

    def _remember_ack_id(self, ack_id, key):
        self._ack_ids[ack_id] = key
        self._ack_ids.move_to_end(ack_id)
        if len(self._ack_ids) > self._id_index_limit:
            self._ack_ids.popitem(last=False)
            self._id_index_evictions += 1
            self._id_index_coverage_truncated = True

    def _mark_unknown_locked(self, reason):
        self._unknown = True
        self._incomplete = True
        if not self._unknown_reason:
            self._unknown_reason = str(reason)
        if not self._incomplete_reason:
            self._incomplete_reason = str(reason)

    def _invalid_correlation(self, reason):
        self._mark_unknown_locked(reason)
        return False

    def _chunk(self, ack):
        chunk = self._chunks.get(ack.chunk_sequence)
        if chunk is not None:
            return chunk
        chunk = {
            "sequence": ack.chunk_sequence,
            "chunk_id": ack.chunk_id,
            "ack_sequence_highwater": 0,
            "control_steps": 0,
            "physics_steps": None,
            "physics_missing": 0,
            "ack_count": 0,
            "first_dispatch_ns": None,
            "last_dispatch_ns": None,
            "previous_dispatch_ns": None,
            "dispatch_missing": False,
            "identity_missing": False,
            "order_invalid": False,
            "last_ack_completed_ns": None,
            "last_ack_capture_ns": None,
            "last_ack_simulation_step": None,
            "first_clock": None,
            "clock_mismatch": False,
            "first_source": None,
            "source_mismatch": False,
            "first_runtime": None,
            "runtime_mismatch": False,
            "first_episode": None,
            "episode_mismatch": False,
        }
        self._chunks[ack.chunk_sequence] = chunk
        self._chunks_total += 1
        if self._chunk_sequence_first is None:
            self._chunk_sequence_first = ack.chunk_sequence
        self._chunk_sequence_last = ack.chunk_sequence
        if len(self._chunks) > self._chunk_history_limit:
            self._chunks.popitem(last=False)
            self._chunks_dropped += 1
            self._chunks_truncated = True
        return chunk

    def record(self, ack: AckRecord) -> bool:
        """Add one explicit ACK delta; return True only when it was new.

        Exact recent repeats are ignored.  A recent same-identity changed
        payload is a conflict.  The ordered chunk/ACK high-water floor ignores
        any sealed or stale ACK even when its fingerprint has expired; such an
        ACK is never re-counted and never guessed.  Invalid public-request/
        chunk/sequence correlation marks the ledger unknown/incomplete while
        preserving the previous confirmed lower bound.
        """
        if not isinstance(ack, AckRecord):
            raise TypeError("ack_ledger.record requires AckRecord")
        with self._lock:
            if ack.action_id != self.action_id:
                raise ValueError("ACK belongs to a different action")
            if ack.scope != self.SCOPE or ack.units != self.UNITS or ack.source != self.SOURCE:
                raise ValueError("ACK scope/units/source do not match the internal ACK contract")
            if not isinstance(ack.ack_id, str) or not ack.ack_id.strip():
                raise ValueError("ACK requires a non-empty correlated ack_id")
            if (isinstance(ack.control_steps, bool) or not isinstance(ack.control_steps, int)
                    or ack.control_steps <= 0):
                raise ValueError("ACK control_steps must be a positive integer")
            if ack.physics_steps is not None and (
                    isinstance(ack.physics_steps, bool) or not isinstance(ack.physics_steps, int)
                    or ack.physics_steps < 0):
                raise ValueError("ACK physics_steps must be a non-negative integer or None")
            if not isinstance(ack.request_id, str) or ack.request_id != self.request_id:
                return self._invalid_correlation(
                    "ACK request_id does not match the action's public request id")
            if (isinstance(ack.chunk_sequence, bool)
                    or not isinstance(ack.chunk_sequence, int) or ack.chunk_sequence <= 0):
                return self._invalid_correlation(
                    "ACK chunk_sequence must be a positive integer")
            if (isinstance(ack.ack_sequence, bool)
                    or not isinstance(ack.ack_sequence, int) or ack.ack_sequence <= 0):
                return self._invalid_correlation(
                    "ACK ack_sequence must be a positive integer")
            expected_chunk_id = f"{self.action_id}:{ack.chunk_sequence}"
            if not isinstance(ack.chunk_id, str) or ack.chunk_id != expected_chunk_id:
                return self._invalid_correlation(
                    "ACK chunk_id does not match the canonical action:sequence correlation")

            key = (ack.action_id, ack.request_id, ack.chunk_sequence,
                   ack.source, ack.ack_id)
            digest = self._fingerprint(ack)
            previous_digest = self._fingerprints.get(key)
            if previous_digest is not None:
                if previous_digest == digest:
                    return False
                self._mark_unknown_locked(
                    "conflicting ACK payload for the same action/request/sequence/ack identity")
                return False
            other_key = self._ack_ids.get(ack.ack_id)
            if other_key is not None and other_key != key:
                self._mark_unknown_locked(
                    "ACK identity reused under different request/sequence correlation")
                return False

            chunk_sequence = ack.chunk_sequence
            chunk = self._chunks.get(chunk_sequence)
            if self._chunk_highwater and chunk_sequence < self._chunk_highwater:
                # Sealed older chunk.  A newer ACK cannot legally belong here;
                # a lower sequence is a replay/duplicate and is never counted.
                if chunk is not None and ack.ack_sequence > chunk["ack_sequence_highwater"]:
                    self._stale_acks_ignored += 1
                    self._mark_unknown_locked(
                        "new ACK for a sealed older chunk is outside the ordered contract; "
                        "ignored, not counted")
                    return False
                self._stale_acks_ignored += 1
                self._replay_verification_truncated = True
                return False
            if chunk is not None:
                if ack.ack_sequence <= chunk["ack_sequence_highwater"]:
                    self._stale_acks_ignored += 1
                    self._replay_verification_truncated = True
                    self._mark_unknown_locked(
                        "stale/replayed ACK sequence at or below the current chunk high-water "
                        "mark is outside the bounded fingerprint window; ignored, not counted")
                    return False
                if ack.ack_sequence > chunk["ack_sequence_highwater"] + 1:
                    self._ack_sequence_gap = True
                    self._mark_unknown_locked(
                        "ACK sequence gap in the current chunk; missing ACK deltas are not guessed")
            else:
                if (self._chunk_highwater
                        and chunk_sequence > self._chunk_highwater + 1):
                    self._chunk_sequence_gap = True
                    self._mark_unknown_locked(
                        "chunk sequence gap; missing chunk ACKs are not guessed")
                chunk = self._chunk(ack)
                self._chunk_highwater = chunk_sequence
                if ack.ack_sequence != 1:
                    self._ack_sequence_gap = True
                    self._mark_unknown_locked(
                        "first ACK sequence in a new chunk is not 1; missing ACK deltas are not guessed")

            dispatch = self._time(ack.dispatch_unix_ns)
            completed = self._time(ack.step_completed_ns)
            capture = self._time(ack.state_capture_ns)
            first_ack = chunk["ack_count"] == 0
            chunk["ack_sequence_highwater"] = ack.ack_sequence
            chunk["control_steps"] += ack.control_steps
            chunk["ack_count"] += 1
            self._ack_count += 1
            self._control_total += ack.control_steps
            if ack.physics_steps is None:
                chunk["physics_missing"] += 1
                self._physics_missing += 1
            else:
                if chunk["physics_steps"] is None:
                    chunk["physics_steps"] = 0
                chunk["physics_steps"] += ack.physics_steps
                self._physics_total += ack.physics_steps
                self._physics_reported += 1

            if first_ack:
                chunk["first_dispatch_ns"] = dispatch
            if not self._first_dispatch_seen:
                self._first_observed_dispatch_ns = dispatch
                self._first_dispatch_seen = True
            if dispatch is None:
                chunk["dispatch_missing"] = True
                self._dispatch_missing = True
            else:
                if (chunk["previous_dispatch_ns"] is not None
                        and dispatch < chunk["previous_dispatch_ns"]):
                    chunk["order_invalid"] = True
                    self._order_invalid = True
                chunk["previous_dispatch_ns"] = dispatch
                chunk["last_dispatch_ns"] = dispatch
                if (self._last_observed_dispatch_ns is not None
                        and dispatch < self._last_observed_dispatch_ns):
                    self._order_invalid = True
                    chunk["order_invalid"] = True
                self._last_observed_dispatch_ns = dispatch
            if dispatch is not None and completed is not None and completed < dispatch:
                chunk["order_invalid"] = True
                self._order_invalid = True
            if completed is not None and capture is not None and capture < completed:
                chunk["order_invalid"] = True
                self._order_invalid = True
            if completed is not None and dispatch is not None and capture is not None:
                if capture < dispatch:
                    chunk["order_invalid"] = True
                    self._order_invalid = True
            chunk["last_ack_completed_ns"] = completed
            chunk["last_ack_capture_ns"] = capture
            chunk["last_ack_simulation_step"] = ack.simulation_step
            self._last_ack_completed_ns = completed
            self._last_ack_capture_ns = capture
            self._last_ack_simulation_step = ack.simulation_step

            clock = self._text(ack.command_clock_id)
            source = self._text(ack.command_time_source)
            runtime = self._text(ack.runtime_id)
            if clock is None or source is None or runtime is None:
                chunk["identity_missing"] = True
                self._identity_missing = True
            else:
                if chunk["first_clock"] is None:
                    chunk["first_clock"] = clock
                    chunk["first_source"] = source
                    chunk["first_runtime"] = runtime
                else:
                    if clock != chunk["first_clock"]:
                        chunk["clock_mismatch"] = True
                    if source != chunk["first_source"]:
                        chunk["source_mismatch"] = True
                    if runtime != chunk["first_runtime"]:
                        chunk["runtime_mismatch"] = True
                if self._first_identity is None:
                    self._first_identity = (clock, source, runtime)
                elif self._first_identity != (clock, source, runtime):
                    self._identity_mismatch = True
            episode = self._text(ack.episode_id)
            if episode is not None:
                if chunk["first_episode"] is None:
                    chunk["first_episode"] = episode
                elif episode != chunk["first_episode"]:
                    chunk["episode_mismatch"] = True
            if self._ack_id_source_first is None:
                self._ack_id_source_first = ack.ack_id_source
            elif ack.ack_id_source != self._ack_id_source_first:
                self._ack_id_source_mixed = True
            self._remember_fingerprint(key, digest)
            self._remember_ack_id(ack.ack_id, key)
            return True

    def mark_incomplete(self, reason: str) -> None:
        with self._lock:
            self._incomplete = True
            if not self._incomplete_reason:
                self._incomplete_reason = str(reason)

    def mark_unknown(self, reason: str) -> None:
        with self._lock:
            self._mark_unknown_locked(reason)

    def finish(self, *, succeeded: bool) -> None:
        with self._lock:
            self._succeeded = bool(succeeded)
            if not succeeded:
                self._incomplete = True
                if not self._incomplete_reason:
                    self._incomplete_reason = "operation ended without full success"

    def _chunk_snapshot(self, chunk):
        first = None if chunk["dispatch_missing"] else chunk["first_dispatch_ns"]
        last = None if chunk["dispatch_missing"] else chunk["last_dispatch_ns"]
        comparable = bool(
            chunk["ack_count"] and not chunk["dispatch_missing"]
            and not chunk["identity_missing"] and not chunk["order_invalid"]
            and first is not None and last is not None
            and chunk["first_clock"] is not None and not chunk["clock_mismatch"]
            and chunk["first_source"] is not None and not chunk["source_mismatch"]
            and chunk["first_runtime"] is not None and not chunk["runtime_mismatch"])
        physics_complete = chunk["physics_missing"] == 0
        semantics = ("unavailable" if chunk["physics_steps"] is None
                     else "partial_lower_bound" if not physics_complete
                     else "confirmed_lower_bound")
        completed = chunk["last_ack_completed_ns"]
        capture = chunk["last_ack_capture_ns"]
        result = {
            "sequence": chunk["sequence"],
            "chunk_id": chunk["chunk_id"],
            "acknowledged_control_steps": chunk["control_steps"],
            "confirmed_executed_steps": chunk["control_steps"],
            "acknowledged_physics_steps": chunk["physics_steps"],
            "confirmed_physics_steps": chunk["physics_steps"],
            "physics_steps_complete": physics_complete,
            "physics_steps_semantics": semantics,
            "first_command_unix_ms": (None if first is None else first // 1_000_000),
            "last_command_unix_ms": (None if last is None else last // 1_000_000),
            "last_step_completed_unix_ms": (None if completed is None
                                            else completed // 1_000_000),
            "last_observation_unix_ms": (None if capture is None
                                         else capture // 1_000_000),
            "command_clock_id": chunk["first_clock"] if comparable else None,
            "command_time_source": chunk["first_source"] if comparable else None,
            "runtime_id": chunk["first_runtime"] if comparable else None,
            "episode_id": (chunk["first_episode"]
                           if not chunk["episode_mismatch"] else None),
            "window_comparable": comparable,
            "acknowledgement_count": chunk["ack_count"],
            "last_simulation_step": chunk["last_ack_simulation_step"],
            "ack_sequence_highwater": chunk["ack_sequence_highwater"],
        }
        if len(self.request_id) <= self.CHUNK_REQUEST_ID_MAX:
            result["request_id"] = self.request_id
        else:
            # Do not duplicate a very long public request id in every chunk.
            # The operation-level field remains the actual id; this is only a
            # compact reference plus a digest for trace correlation.
            result["request_id_ref"] = "operation"
            result["request_id_digest"] = hashlib.blake2b(
                self.request_id.encode("utf-8"), digest_size=16).hexdigest()
        return result

    def snapshot(self) -> dict:
        with self._lock:
            chunks = [self._chunk_snapshot(chunk) for chunk in self._chunks.values()]
            physics = self._physics_total if self._physics_reported else None
            physics_complete = bool(self._ack_count and not self._physics_missing)
            physics_semantics = ("unavailable" if physics is None
                                 else "partial_lower_bound" if not physics_complete
                                 else "confirmed_lower_bound")
            comparable = bool(
                self._ack_count and not self._dispatch_missing
                and not self._identity_missing and not self._identity_mismatch
                and not self._order_invalid and self._first_identity is not None
                and self._first_observed_dispatch_ns is not None
                and self._last_observed_dispatch_ns is not None)
            clock = source = runtime = None
            first = last = None
            if comparable:
                clock, source, runtime = self._first_identity
                first = self._first_observed_dispatch_ns // 1_000_000
                last = self._last_observed_dispatch_ns // 1_000_000
                if last < first:
                    comparable = False
            if not comparable:
                clock = source = runtime = None
                first = last = None
            last_completed = (
                self._last_ack_completed_ns // 1_000_000
                if comparable and self._last_ack_completed_ns is not None else None)
            last_observation = (
                self._last_ack_capture_ns // 1_000_000
                if comparable and self._last_ack_capture_ns is not None else None)
            ack_source = self._ack_id_source_first or "rap_correlated_native_reply"
            if self._ack_id_source_mixed:
                ack_source = "mixed"
            complete = bool(self._succeeded is True and not self._incomplete
                            and not self._unknown and physics_complete)
            coverage = {
                "chunks_total": self._chunks_total,
                "chunks_retained": len(chunks),
                "chunks_truncated": self._chunks_truncated,
                "chunks_dropped": self._chunks_dropped,
                "chunk_sequence_first": self._chunk_sequence_first,
                "chunk_sequence_last": self._chunk_sequence_last,
                "chunk_sequence_gap": self._chunk_sequence_gap,
                "ack_sequence_gap": self._ack_sequence_gap,
                "dedupe_window_size": self._dedupe_limit,
                "dedupe_entries": len(self._fingerprints),
                "dedupe_evictions": self._dedupe_evictions,
                "dedupe_coverage_truncated": self._dedupe_coverage_truncated,
                "ack_id_index_size": self._id_index_limit,
                "ack_id_index_entries": len(self._ack_ids),
                "ack_id_index_evictions": self._id_index_evictions,
                "ack_id_index_truncated": self._id_index_coverage_truncated,
                "stale_acks_ignored": self._stale_acks_ignored,
                "replay_verification_truncated": self._replay_verification_truncated,
            }
            return {
                "schema": self.SCHEMA,
                "scope": self.SCOPE,
                "units": self.UNITS,
                "source": self.SOURCE,
                "action_id": self.action_id,
                "request_id": self.request_id,
                "ack_id_source": ack_source,
                "acknowledged_control_steps": self._control_total,
                "confirmed_executed_steps": self._control_total,
                "acknowledged_physics_steps": physics,
                "confirmed_physics_steps": physics,
                "physics_steps_complete": physics_complete,
                "physics_steps_missing": self._physics_missing,
                "physics_steps_semantics": physics_semantics,
                "acknowledgement_count": self._ack_count,
                "ack_reply_count": self._ack_count,
                "first_command_unix_ms": first,
                "last_command_unix_ms": last,
                "last_step_completed_unix_ms": last_completed,
                "last_observation_unix_ms": last_observation,
                "command_clock_id": clock,
                "command_time_source": source,
                "runtime_id": runtime,
                "window_comparable": comparable,
                "window_order_invalid": self._order_invalid,
                "window_identity_mismatch": self._identity_mismatch,
                "window_dispatch_missing": self._dispatch_missing,
                "complete": complete,
                "incomplete": bool(self._incomplete or self._succeeded is False),
                "unknown": self._unknown,
                "incomplete_reason": self._incomplete_reason,
                "unknown_reason": self._unknown_reason,
                "chunk_count": self._chunks_total,
                "chunks": chunks,
                "last_simulation_step": self._last_ack_simulation_step,
                **coverage,
            }


def struct(value: dict) -> Struct:
    result = Struct()
    result.update(value)
    return result


def dictionary(value: Message) -> dict:
    return MessageToDict(value, preserving_proto_field_name=True)


def validate_devices(devices, capabilities):
    """Require an explicit forest and valid capability owners; never infer nodes."""
    by_id = {d.instance_id: d for d in devices}
    if len(by_id) != len(devices):
        raise ValueError("duplicate device instance_id")
    if any(not d.instance_id.strip() or not d.type.strip() for d in devices):
        raise ValueError("device instance_id and type are required")
    if not any(not d.parent_id for d in devices):
        raise ValueError("devices must have at least one root")
    for device in devices:
        if device.parent_id and device.parent_id not in by_id:
            raise ValueError(f"unknown parent: {device.parent_id}")
    connected = set()
    for device in devices:
        path, current = set(), device.instance_id
        while current and current not in connected:
            if current in path:
                raise ValueError(f"device tree cycle: {current}")
            path.add(current)
            current = by_id[current].parent_id
        connected.update(path)
    for capability in capabilities:
        if capability.instance_id not in by_id:
            raise ValueError(f"unknown capability device: {capability.instance_id}")
    return by_id


def capability_key(value) -> str:
    return f"{value.instance_id}.{value.capability}"


def target_refs(targets):
    return [pb.TargetRef(instance_id=t.instance_id, capability=t.capability) for t in targets]


@dataclass
class ActionContext:
    action_id: str
    sequence: int = 0
    completed: bool = False
    # Actual public WriteInput.request_id; never substituted by chunk_id.
    # New fields are keyword-only so the historical positional constructor
    # order (including the caller's cancelled Event) is preserved.
    request_id: str = field(default="", kw_only=True)
    cancelled: threading.Event = field(default_factory=threading.Event)
    paused: threading.Event = field(default_factory=threading.Event)
    # A newer RTC chunk wants the tail of the executing chunk replaced at the
    # next control tick.  Backends must observe this and stop publishing.
    superseded: threading.Event = field(default_factory=threading.Event)
    # Per-chunk progress published by the backend (reset by the runtime before
    # each chunk; cumulative published steps are computed by the runtime).
    published_steps: int = 0
    published_unix_ms: int = 0
    observation_unix_ms: int = 0
    # First/last command actually handed to the vendor backend for this chunk.
    # The runtime exposes them as a chunk_window event so continuous RTC can be
    # recorded with measured (not estimated) execution windows.
    first_command_unix_ms: int = 0
    last_command_unix_ms: int = 0
    # Process-local diagnostics for finite trajectories. Only durations cross RAP.
    first_command_monotonic: float | None = field(default=None, kw_only=True)
    last_command_monotonic: float | None = field(default=None, kw_only=True)
    published_history: deque = field(default_factory=lambda: deque(maxlen=512))
    # Opt-in: publish this chunk's measured per-tick cursor/window when the
    # operation terminates by cancellation or failure.  Only a backend that
    # reports real per-control-step progress may set this; RPC receipts or
    # synthetic ACKs must not be converted into executed steps here.
    publish_terminal_window: bool = field(default=False, kw_only=True)
    # Explicit opt-in only.  The private ACK ledger spans chunks; it is never
    # populated by an adapter that has not declared the internal ACK contract.
    ack_ledger: ActionAckLedger | None = field(default=None, kw_only=True)
    # Continuous RTC dense handoff.  All values are control ticks, never model
    # rows.  origin* is the global published tick index of the chunk's local
    # command 0 (zero is a valid dense origin, not "unspecified"); loaded* is
    # the cursor after the old chunk has quiesced.  skip = loaded - origin is
    # the exact number of already-published commands to drop.
    rtc_prepared_tail: object = None
    rtc_skip_steps: int = 0
    rtc_prefix_steps: int = 0
    rtc_origin_published_steps: int = 0
    rtc_loaded_published_steps: int = 0
    # The motion backend reports the authoritative load window once it has
    # sliced its command list.  The runtime converts it into chunk_loaded.
    rtc_load_required: bool = False
    rtc_loaded: threading.Event = field(default_factory=threading.Event)
    rtc_load_evidence: dict = field(default_factory=dict)
    rtc_load_callback: object = None

    @property
    def chunk_id(self) -> str:
        return f"{self.action_id}:{self.sequence}"

    def report_rtc_load(self, evidence: dict) -> None:
        """Publish the device-computed load window for this chunk.

        Called by the motion backend after the command list is sliced but
        before the first command is sent.  The callback wakes the runtime
        event loop without the runtime having to poll a worker thread.
        """
        self.rtc_load_evidence = dict(evidence)
        self.rtc_loaded.set()
        callback = self.rtc_load_callback
        if callback is not None:
            callback(self.rtc_load_evidence)

    def enable_ack_ledger(self) -> ActionAckLedger:
        """Opt in to the explicit internal ACK ledger for this action."""
        if self.ack_ledger is None:
            self.ack_ledger = ActionAckLedger(self.action_id, request_id=self.request_id)
        return self.ack_ledger

    def report_published(self, steps: int, unix_ms: int | None,
                         observation_unix_ms: int | None = 0) -> None:
        """Record one published control tick (called from the playback thread).

        Count and timing are independent: a known ACK count is recorded even
        when optional timing metadata is absent, and absent times are not
        replaced with a fabricated zero.
        """
        self.published_steps = int(steps)
        if unix_ms is not None:
            self.published_unix_ms = int(unix_ms)
        if observation_unix_ms is not None:
            self.observation_unix_ms = int(observation_unix_ms)
        self.published_history.append(
            (self.published_steps, self.published_unix_ms, self.observation_unix_ms))

    def check_interrupt(self) -> None:
        if self.cancelled.is_set():
            raise ActionCancelled()
        if self.superseded.is_set():
            raise ActionSuperseded()

    def checkpoint(self) -> None:
        self.check_interrupt()
        while self.paused.is_set():
            if self.cancelled.wait(0.01):
                raise ActionCancelled()
            if self.superseded.is_set():
                raise ActionSuperseded()
        if self.cancelled.is_set():
            raise ActionCancelled()


class MotionBackend(Protocol):
    # Optional finish_action(context) -> dict: finalize per-stream artifacts and
    # return terminal result metadata. Called once before control is released,
    # even if no batch ran; never called again for request_id replay.
    def validate(self, targets: list[dict]) -> None: ...
    def execute(self, targets: list[dict], context: ActionContext) -> dict: ...
    def set_paused(self, context: ActionContext, paused: bool) -> None: ...
    def stop(self, reason: str) -> None: ...
    def close(self) -> None: ...


class StateBackend(Protocol):
    def read(self, targets: list[pb.TargetRef]) -> list[pb.Sample]: ...
    def status(self) -> dict[str, tuple[str, str]]: ...


class EnvBackend(Protocol):
    """Optional environment API; reads must not advance physics or scoring."""
    # Recording is optional; advertise recording.supported in describe_env.
    # Serialize recording with engine access; finalize on reset and close.
    def start_recording(self) -> dict: ...
    def stop_recording(self) -> dict: ...
    def describe_env(self) -> dict: ...
    def get_env_state(self, include_score: bool = False) -> dict: ...
    def reset_env(self, *, seed: int | None, task: str,
                  expected_episode_id: str, options: dict) -> dict: ...
