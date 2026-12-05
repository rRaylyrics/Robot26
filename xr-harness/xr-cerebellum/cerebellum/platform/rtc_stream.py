"""Client-side scheduling for a continuously owned motion-service RTC queue.

The service owns the publish clock and atomic handoff. A model reply is only a
candidate until its load ACK is confirmed. This module never drives hardware
directly and can be exercised with a fake RPC client.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from itertools import accumulate
import math
import os
import threading
import time
import uuid
from collections import deque

from cerebellum_robot.robot_rpc import RtcChunkPreparationError


class RtcStreamReset(RuntimeError):
    """Discard this observation/result and restart from a fresh observation."""


class RtcReanchorRequired(RtcStreamReset):
    """The prediction cannot extend the already accepted prefix."""


class RtcLatencyBudgetExceeded(RtcStreamReset):
    """The measured path no longer fits the model's committed-prefix window."""

    def __init__(self, message: str, **budget):
        super().__init__(message)
        self.budget = budget


class RtcLoadTiming:
    """Recent replacement load costs for one task's execution/model binding."""

    SAMPLE_MAX_AGE_S = 30.0

    def __init__(self):
        self._samples = deque(maxlen=3)
        self._lock = threading.Lock()

    def record(self, elapsed_ms: float, before_submit_ms: float, ack_wait_ms: float) -> None:
        # The RAP publish cursor measures consumed trajectory time. Subtract
        # the time before Write and bound the remaining allowance by Write RTT.
        overhead_ms = min(ack_wait_ms, max(0.0, elapsed_ms - before_submit_ms))
        with self._lock:
            self._samples.append((time.monotonic(), overhead_ms))

    def allowance_ms(self) -> float | None:
        # Serial execution cannot measure a replacement load. Age out its old
        # samples so transient RAP overload cannot disable RTC for the entire run.
        now = time.monotonic()
        with self._lock:
            return max((cost for at, cost in self._samples
                        if now - at < self.SAMPLE_MAX_AGE_S), default=None)


class RtcStreamContractError(RtcStreamReset):
    """The negotiated model contract is invalid; end this run and renegotiate."""


class RtcCandidateExpired(RuntimeError):
    """The old chunk is still owned and the candidate was never submitted."""


class RtcInstructionTransition(RuntimeError):
    """A soft instruction change: discard this candidate, keep the session.

    The accepted RTC plan is pinned to the *old* instruction.  A new instruction
    is inferred against that same prefix and can replace only the tail.  This is
    deliberately not an :class:`RtcStreamReset`: the physical queue and its
    ownership must survive a normal step/correction switch.
    """

    def __init__(self, request: dict | None = None):
        self.request = dict(request or {})
        super().__init__(
            "RTC instruction transition pending: "
            f"{self.request.get('reason') or 'instruction_changed'}"
        )


# Fields that make two instructions semantically different.  Plan revision and
# bookkeeping metadata are audited separately: a metadata-only revision must not
# preempt an accepted physical plan.
IDENTITY_FIELDS = (
    "instruction", "mode", "goal_id", "step_id", "correction_episode",
)


def instruction_identity_key(identity: dict | None) -> tuple:
    """Semantic key for an instruction identity (revision excluded)."""
    if not isinstance(identity, dict):
        return ()
    return tuple(
        "" if identity.get(field) is None else str(identity.get(field))
        for field in IDENTITY_FIELDS
    )


_SNAPSHOT_COUNTER = 0
_SNAPSHOT_LOCK = threading.Lock()


def next_identity_snapshot() -> int:
    """Order local snapshot construction; Plan revision orders durable changes.

    Correction injection/clear also increments the durable Plan revision.
    This tie breaker orders repeated reads of one generation, not file writes.
    """
    global _SNAPSHOT_COUNTER
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_COUNTER += 1
        return _SNAPSHOT_COUNTER


def _identity_revision(identity: dict | None) -> int | None:
    if not isinstance(identity, dict):
        return None
    value = identity.get("revision")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _identity_snapshot(identity: dict | None) -> int | None:
    if not isinstance(identity, dict):
        return None
    value = identity.get("snapshot_seq")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def identity_is_older(candidate: dict | None, current: dict | None) -> bool:
    """True only when ``candidate`` is provably an older Plan snapshot.

    Revision is compared first, including correction updates. Equal revisions
    use local snapshot construction order for repeated reads. Missing ordering
    evidence is *not* treated as stale: legacy
    identities without a snapshot sequence keep their historical behaviour.
    """
    if not isinstance(candidate, dict) or not isinstance(current, dict):
        return False
    candidate_revision = _identity_revision(candidate)
    current_revision = _identity_revision(current)
    if candidate_revision is not None and current_revision is not None:
        if candidate_revision < current_revision:
            return True
        if candidate_revision > current_revision:
            return False
    candidate_snapshot = _identity_snapshot(candidate)
    current_snapshot = _identity_snapshot(current)
    if candidate_snapshot is not None and current_snapshot is not None:
        return candidate_snapshot < current_snapshot
    return False


def supports_continuous_rtc(metadata: dict) -> bool:
    from cerebellum_robot.rtc_budget import application_contract

    if metadata.get('application_rtc'):
        return application_contract(metadata) is not None
    cb = metadata.get("cb_rtc") or {}
    signature = {
        "version": 1, "enabled": True, "r_repr": "master", "pin": "row",
        "execution_requires": "dense_rtc_v1",
        "training_d_includes_row_zero": True, "mode": "training_time",
    }
    return isinstance(cb, dict) and all(
        type(cb.get(key)) is type(value) and cb[key] == value
        for key, value in signature.items()
    )


def observation_timestamp_ms(observation: dict) -> int:
    """Prefer the front camera's exposure stamp; retain read-time fallback."""
    front = (observation.get("metadata") or {}).get("camera_front") or {}
    return int(front.get("timestamp_unix_ms") or observation.get("timestamp_unix_ms") or 0)


def inference_request_id_from_result(result):
    """Return the existing VLA inference request id, or None, without inventing one."""
    if not isinstance(result, dict):
        return None
    value = result.get("request_id")
    if isinstance(value, str) and value.strip():
        return value
    return None


class ContinuousRtcSession:
    def __init__(self, rpc, log, *, trigger_steps: int = 8, max_delay: int = 8,
                 initial_delay: int = 7, capture_offset_ticks: int = 0, pacing=None,
                 load_timing: RtcLoadTiming | None = None):
        self.rpc = rpc
        self.pacing = pacing
        self.load_timing = load_timing
        self.log = log
        self.trigger_steps = max(1, int(trigger_steps))
        self.max_delay = max(1, int(max_delay))
        self.initial_delay = max(1, int(initial_delay))
        self.capture_offset_ticks = max(0, int(capture_offset_ticks))
        self.enabled = False
        self._application_contract = None
        self.row_tick_limit = 0
        self.control_dt_s = 0.0
        self.interpolation = 0
        self._session_id = ""
        self._plan = None
        self._preempt_check = None
        self._transition_check = None
        # Desired (latest plan) is tracked separately from the physically
        # applied identity.  Only an accepted load ACK changes the latter.
        self._transition: dict | None = None
        self._transition_deadline: float | None = None
        self._applied_identity: dict | None = None
        # Keep the latest observed generation even when no handoff is pending
        # (metadata update or A->B->A). Otherwise a delayed B can resurrect it.
        self._desired_identity: dict | None = None
        self._last_remaining_steps: int | None = None
        self._preempt_reason = ""
        self._failure = ""
        self._delay_history = deque(maxlen=8)
        self._tick_history = deque(maxlen=32)

        # RTC chunk request_id → VLA cycle; the runtime's chunk_window event
        # arrives after the chunk ends, so we retain the mapping until drained.
        self._chunk_cycles: dict[int, int] = {}
        # The measured window belongs to the identity that was physically
        # committed.  Keep it beside the cycle mapping so an early cadence
        # break can never relabel an old window with a newer instruction.
        self._chunk_identities: dict[int, dict] = {}
        self._lock = threading.RLock()
        self._stop_lock = threading.Lock()
        self._shutdown = threading.Event()
        self._monitor = threading.Thread(target=self._watch, name="rtc-stop-watch", daemon=True)
        self._monitor.start()

    def wall_duration(self, simulation_s):
        scale = getattr(self.pacing, 'current', None)
        if isinstance(scale, (int, float)) and not isinstance(scale, bool) and scale > 0:
            return simulation_s / scale
        return simulation_s

    def configure(self, result: dict, *, control_dt_s: float, interpolation: int) -> None:
        from cerebellum_robot.rtc_budget import application_contract

        metadata = result.get("metadata") or {}
        if not supports_continuous_rtc(metadata):
            if self.enabled:
                raise RtcStreamContractError("RTC model contract changed inside a session")
            return
        app = application_contract(metadata)
        protocol = app['protocol'] if app is not None else 'cb_rtc_v1'
        action_dt_s = (app if app is not None else metadata['cb_rtc']).get('action_dt_s')
        if (isinstance(action_dt_s, bool) or not isinstance(action_dt_s, (int, float))
                or not math.isfinite(action_dt_s) or action_dt_s <= 0):
            raise RtcStreamContractError("dense RTC requires a positive finite action_dt_s")
        if (type(interpolation) is not int or interpolation < 1
                or isinstance(control_dt_s, bool) or not isinstance(control_dt_s, (int, float))
                or not math.isfinite(control_dt_s) or control_dt_s <= 0
                or not math.isclose(action_dt_s, control_dt_s * interpolation, abs_tol=1e-9)):
            raise RtcStreamContractError("RTC model period disagrees with the command clock")
        if self.enabled and (
            self.protocol != protocol or self._application_contract != app
            or self.interpolation != interpolation
            or not math.isclose(self.control_dt_s, control_dt_s, abs_tol=1e-9)
        ):
            raise RtcStreamContractError("RTC command timing changed inside a session")
        if not self.enabled:
            self.protocol = protocol
            self._application_contract = app
            if app is not None:
                self.max_delay = min(self.max_delay, app['max_inference_delay'])
                self.initial_delay = min(self.initial_delay, self.max_delay)
                self.trigger_steps = app['trigger_steps']
            self.control_dt_s = float(control_dt_s)
            self.interpolation = int(interpolation)
            from cerebellum_robot.rtc_budget import playback_limit
            self.row_tick_limit = playback_limit(interpolation, getattr(self.rpc, "rtc_row_tick_limit", 0))
            self.enabled = True
            self.log("rtc_continuous_enabled", control_dt_s=control_dt_s,
                     interpolation=interpolation, model_dt_s=control_dt_s * interpolation,
                     clock="ros_command_publish", max_inference_delay=self.max_delay)

    def watch_preemption(self, check, transition_check=None) -> None:
        """Register hard-stop and soft-transition callbacks.

        ``check`` keeps its historical meaning: any truthy string is a mandatory
        stop.  ``transition_check`` is optional and returns an instruction
        request dict; a normal step/correction change must never call ``stop``.
        """
        with self._lock:
            self._preempt_check = check
            self._transition_check = transition_check
            self._preempt_reason = ""

    def session_id(self) -> str:
        with self._lock:
            return self._session_id

    def applied_identity(self) -> dict | None:
        with self._lock:
            return dict(self._applied_identity) if self._applied_identity else None

    def desired_identity(self) -> dict | None:
        with self._lock:
            if self._desired_identity is not None:
                return dict(self._desired_identity)
            if self._transition is not None:
                return dict(self._transition.get("identity") or {})
            return dict(self._applied_identity) if self._applied_identity else None

    def pending_transition(self) -> dict | None:
        return self._pending_transition()

    def _pending_transition(self) -> dict | None:
        with self._lock:
            if self._transition is None:
                return None
            pending = dict(self._transition)
            pending["identity"] = dict(self._transition.get("identity") or {})
            if self._transition.get("baseline"):
                pending["baseline"] = dict(self._transition["baseline"])
            return pending

    def request_transition(self, identity: dict, *, reason: str,
                           source: str = "monitor",
                           baseline: dict | None = None) -> dict | None:
        """Record the latest desired instruction without touching the device.

        Requests are coalesced by semantic identity: revisions that do not change
        instruction/goal/mode/episode are ignored, and repeated monitor polls do
        not re-log or re-arm the watchdog.  A revert to the applied identity
        cancels an outstanding request.  Delayed snapshots are ordered by Plan
        revision plus a local snapshot sequence; a provably older callback never
        replaces a newer request or cancels it by impersonating a revert.
        """
        if not isinstance(identity, dict):
            return None
        new_key = instruction_identity_key(identity)
        cancelled = None
        ignored = None
        event = None
        with self._lock:
            if not self._session_id or self._failure:
                return None
            session_id = self._session_id
            base = self._applied_identity if self._applied_identity is not None else baseline
            base_key = instruction_identity_key(base) if base is not None else None
            pending = self._transition
            applied = dict(self._applied_identity) if self._applied_identity else None
            now = time.monotonic()
            remaining = self._last_remaining_steps
            if remaining is None:
                candidate_deadline = now + 2.0
            else:
                candidate_deadline = now + max(
                    1.5, self.wall_duration(float(remaining) * float(self.control_dt_s)) + 1.0
                )
            # Callbacks are delivered asynchronously: the monitor can hand over
            # a snapshot it read before a newer foreground request.  Never let
            # that delayed snapshot replace a newer desired identity or cancel
            # a newer pending request by pretending to be a revert.
            if applied is not None and identity_is_older(identity, applied):
                stale_reason = "older_than_applied"
            elif pending is not None and identity_is_older(
                    identity, pending.get("identity")):
                stale_reason = "older_than_pending"
            elif identity_is_older(identity, self._desired_identity):
                stale_reason = "older_than_desired"
            else:
                stale_reason = None
                self._desired_identity = dict(identity)
            if stale_reason is not None:
                ignored = {
                    "session_id": self._session_id,
                    "reason": stale_reason,
                    "source": str(source),
                    "new": dict(identity),
                    "applied": applied,
                    "pending": (
                        dict(pending.get("identity") or {})
                        if pending is not None else None
                    ),
                }
            elif base_key is not None and new_key == base_key:
                # A genuine revert to the physically applied identity cancels
                # the obsolete request, but only after the causal check above.
                if pending is not None:
                    cancelled = dict(pending)
                    self._transition = None
                    self._transition_deadline = None
            elif (pending is not None
                    and instruction_identity_key(pending.get("identity")) == new_key):
                # Same instruction, newer revision/metadata: refresh the audit
                # identity but do not emit another request or extend the bound.
                pending["identity"] = dict(identity)
                pending["remaining_steps"] = remaining
                if self._transition_deadline is not None:
                    self._transition_deadline = min(
                        self._transition_deadline, candidate_deadline)
            else:
                # Rapid A->B->C edits must not indefinitely extend the old
                # plan's physical lifetime: the first request arms the bound and
                # later requests may only tighten it.
                if pending is not None and self._transition_deadline is not None:
                    deadline = min(self._transition_deadline, candidate_deadline)
                else:
                    deadline = candidate_deadline
                requested_wall = time.time()
                self._transition = {
                    "identity": dict(identity),
                    "baseline": dict(base) if isinstance(base, dict) else None,
                    "reason": str(reason),
                    "source": str(source),
                    "requested_monotonic": now,
                    "requested_wall": requested_wall,
                    "requested_at_unix_ms": int(round(requested_wall * 1000.0)),
                    "remaining_steps": remaining,
                }
                # No physical plan yet means no old instruction is executing;
                # the request can wait for the first commit without a stop
                # countdown.
                self._transition_deadline = deadline if self._plan is not None else None
                event = {
                    "session_id": self._session_id,
                    "reason": str(reason),
                    "source": str(source),
                    "old": dict(base) if isinstance(base, dict) else None,
                    "new": dict(identity),
                    "applied": applied,
                    "remaining_steps": remaining,
                    "requested_at_unix_ms": self._transition["requested_at_unix_ms"],
                    "watchdog_s": (
                        round(deadline - now, 3)
                        if self._transition_deadline is not None else None
                    ),
                }
        if cancelled is not None:
            cancelled_at_ms = int(round(time.time() * 1000.0))
            self.log(
                "rtc_instruction_transition_cancelled",
                session_id=session_id,
                reason="reverted_to_applied_identity",
                old=dict(cancelled.get("identity") or {}),
                new=dict(identity),
                requested_at_unix_ms=cancelled.get("requested_at_unix_ms"),
                cancelled_at_unix_ms=cancelled_at_ms,
            )
        if ignored is not None:
            ignored["observed_at_unix_ms"] = int(round(time.time() * 1000.0))
            self.log("rtc_instruction_transition_ignored", **ignored)
        if event is not None:
            self.log("rtc_instruction_transition_requested", **event)
        with self._lock:
            return dict(self._transition) if self._transition else None

    def _poll_transition(self) -> dict | None:
        """Evaluate the soft callback once; safe to call from foreground/monitor."""
        with self._lock:
            check = self._transition_check
            active = bool(self._session_id)
        if active and check is not None:
            try:
                request = check()
            except Exception as exc:  # noqa: BLE001 - fail safe, never guess
                failure = f"RTC instruction monitor failed: {exc}"
                try:
                    self.stop("instruction_monitor_failed")
                except Exception as stop_exc:
                    failure += f"; stop failed: {stop_exc}"
                with self._lock:
                    self._failure = failure
                raise RtcStreamReset(failure) from exc
            if isinstance(request, dict) and isinstance(request.get("identity"), dict):
                self.request_transition(
                    request["identity"],
                    reason=str(request.get("reason") or "instruction_changed"),
                    source=str(request.get("source") or "monitor"),
                    baseline=request.get("baseline"),
                )
        return self._pending_transition()

    def _watch(self) -> None:
        while not self._shutdown.wait(0.01):
            with self._lock:
                check = self._preempt_check
                transition_check = self._transition_check
                active = bool(self._session_id)
                pending = dict(self._transition) if self._transition else None
                deadline = self._transition_deadline
            if not active:
                continue
            # Mandatory stops keep priority over a soft transition deadline.
            if check is not None:
                try:
                    reason = check()
                except Exception as exc:
                    self._monitor_failure(f"RTC stop monitor failed: {exc}",
                                          "preemption_monitor_failed")
                    continue
                if reason:
                    with self._lock:
                        self._preempt_reason = str(reason)
                    try:
                        self.stop(str(reason))
                    except Exception as exc:
                        with self._lock:
                            self._failure = f"RTC stop monitor failed: {exc}"
                    continue
            if pending is not None and deadline is not None and time.monotonic() >= deadline:
                self._degrade_transition(pending)
                continue
            if transition_check is not None:
                try:
                    request = transition_check()
                except Exception as exc:
                    self._monitor_failure(f"RTC instruction monitor failed: {exc}",
                                          "instruction_monitor_failed")
                    continue
                if isinstance(request, dict) and isinstance(request.get("identity"), dict):
                    self.request_transition(
                        request["identity"],
                        reason=str(request.get("reason") or "instruction_changed"),
                        source=str(request.get("source") or "monitor"),
                        baseline=request.get("baseline"),
                    )

    def _monitor_failure(self, failure: str, reason: str) -> None:
        try:
            self.stop(reason)
        except Exception as stop_exc:
            failure += f"; stop failed: {stop_exc}"
        with self._lock:
            self._failure = failure

    def _degrade_transition(self, pending: dict) -> None:
        """Stop when a desired instruction cannot be committed in bounded time."""
        failure = "RTC instruction transition timed out before a new chunk was committed"
        with self._lock:
            # The foreground may have committed and cleared the request after
            # the monitor snapshotted it.  Never stop a just-applied instruction
            # from a stale deadline snapshot.
            if (self._failure or self._transition is None
                    or self._transition_deadline is None
                    or time.monotonic() < self._transition_deadline
                    or instruction_identity_key(self._transition.get("identity"))
                    != instruction_identity_key(pending.get("identity"))
                    or float(self._transition.get("requested_monotonic") or 0)
                    != float(pending.get("requested_monotonic") or 0)):
                return
            # Claim the terminal outcome under the same lock that publishes an
            # accepted ACK.  Otherwise a load ACK could commit after this check
            # but before stop() and then be cancelled by this stale snapshot.
            # An ACK that enters after the claim refuses to apply the chunk;
            # one that already committed has cleared/changed _transition above.
            self._failure = failure
            applied = dict(self._applied_identity) if self._applied_identity else None
            remaining = self._last_remaining_steps
            session_id = self._session_id
            requested = float(pending.get("requested_monotonic") or time.monotonic())
        degraded_at_ms = int(round(time.time() * 1000.0))
        self.log(
            "rtc_instruction_transition_degraded",
            reason="instruction_transition_timeout",
            session_id=session_id,
            old=applied,
            new=dict(pending.get("identity") or {}),
            remaining_steps=remaining,
            requested_at_unix_ms=pending.get("requested_at_unix_ms"),
            degraded_at_unix_ms=degraded_at_ms,
            requested_age_s=round(time.monotonic() - requested, 3),
        )
        try:
            self.stop("instruction_transition_timeout")
        except Exception as exc:  # noqa: BLE001 - keep ownership if stop failed
            failure += f"; stop failed: {exc}"
        with self._lock:
            self._failure = failure

    def _check(self) -> None:
        with self._lock:
            failure = self._failure
            reason = self._preempt_reason
            check = self._preempt_check
        if failure:
            raise RtcStreamReset(failure)
        if reason:
            raise RtcStreamReset(f"RTC preempted: {reason}")
        if check is not None:
            reason = check()
            if reason:
                self.stop(str(reason))
                raise RtcStreamReset(f"RTC preempted: {reason}")

    def _prepare_submission(self, identity: dict | None, revalidate):
        """Recheck identity/version immediately before the load RPC.

        Returns the latest readable plan revision (for audit).  A semantic
        mismatch aborts the candidate with :class:`RtcInstructionTransition`;
        a metadata-only revision is accepted and recorded.
        """
        current = None
        if revalidate is not None:
            current = revalidate()
        if current is not None and identity is not None:
            current_key = instruction_identity_key(current)
            candidate_key = instruction_identity_key(identity)
            if current_key != candidate_key:
                self.request_transition(
                    current,
                    reason="instruction_changed",
                    source="submit_revalidate",
                    baseline=identity,
                )
                pending = self._pending_transition() or {
                    "reason": "instruction_changed",
                    "identity": dict(current),
                    "baseline": dict(identity),
                    "source": "submit_revalidate",
                }
                raise RtcInstructionTransition(pending)
            current_revision = int(current.get("revision") or 0)
            candidate_revision = int(identity.get("revision") or 0)
            if current_revision != candidate_revision:
                self.log(
                    "rtc_instruction_revision_advanced",
                    old_revision=candidate_revision,
                    new_revision=current_revision,
                    instruction=identity.get("instruction"),
                    note="metadata-only revision; candidate instruction unchanged",
                )
        pending = self._pending_transition()
        if current is not None:
            # A foreground retry may still carry the pre-revert candidate while
            # the monitor queued an intermediate edit.  Reconcile the pending
            # desire with the latest readable snapshot: request_transition
            # cancels it when the Plan has genuinely reverted (A->B->A), or
            # replaces it when a newer instruction has landed.  The causal
            # ordering inside request_transition ignores delayed old callbacks.
            self.request_transition(
                current,
                reason="instruction_changed",
                source="submit_reconcile",
                baseline=identity,
            )
            pending = self._pending_transition()
        if pending is not None:
            if (identity is None
                    or instruction_identity_key(pending.get("identity")) != instruction_identity_key(identity)):
                raise RtcInstructionTransition(pending)
        return current

    def _abort_empty_session(self, session_id: str) -> None:
        """Close a cold session allocated just before an aborted first submit."""
        try:
            receipt = self.rpc.finish_rtc_stream(session_id, drain=False)
        except Exception as exc:
            with self._lock:
                self._failure = f"RTC aborted submission could not be closed: {exc}"
            raise RtcStreamReset(self._failure) from exc
        if receipt.get("active"):
            with self._lock:
                self._failure = "RTC aborted submission remains active"
            raise RtcStreamReset(self._failure)
        with self._lock:
            if self._session_id == session_id and self._plan is None:
                self._session_id = ""

    def stop(self, reason: str, *, drain: bool = False):
        if drain:
            # Normal completion can wait for the entire tail and endpoint
            # settling. The monitor must remain able to send a concurrent
            # drain=False cancellation while that RPC is blocked.
            with self._lock:
                session_id = self._session_id
            if session_id:
                return self._finish_session(session_id, reason, drain=True)
            return None
        with self._stop_lock:
            with self._lock:
                session_id = self._session_id
            if not session_id:
                return None
            return self._finish_session(session_id, reason, drain=False)

    def _drain_chunk_windows(self) -> None:
        """Write measured RTC chunk command windows into vla.log as they arrive."""
        with self._lock:
            session_id = self._session_id
        drain = getattr(self.rpc, "drain_rtc_chunk_windows", None)
        if not session_id or not callable(drain):
            return
        try:
            windows = drain(session_id) or []
        except Exception:
            return
        for window in windows:
            if not isinstance(window, dict):
                continue
            sequence = int(window.get("sequence") or 0)
            with self._lock:
                cycle = self._chunk_cycles.pop(sequence, None)
                identity = self._chunk_identities.pop(sequence, None)
            if cycle is None:
                continue
            request_id = str(window.get("request_id") or "")
            first = int(window.get("first_command_unix_ms") or 0)
            last = int(window.get("last_command_unix_ms") or 0)
            if first <= 0 or last < first:
                continue
            identity = identity or {}
            self.log(
                "rtc_chunk_window",
                cycle=int(cycle),
                request_id=request_id,
                session_id=identity.get("session_id"),
                load_request_id=identity.get("load_request_id"),
                inference_request_id=identity.get("inference_request_id"),
                vla_uri=identity.get("vla_uri"),
                # Measured commands belong to the identity that was committed
                # when they were loaded, even if cadence was preempted later.
                instruction=identity.get("instruction"),
                instruction_mode=identity.get("mode"),
                goal_id=identity.get("goal_id"),
                step_id=identity.get("step_id"),
                correction_episode=identity.get("correction_episode"),
                plan_revision=identity.get("revision"),
                commit_plan_revision=identity.get("commit_revision"),
                exec_first_unix_ms=first,
                exec_last_unix_ms=last,
                executed_steps=int(window.get("executed_steps") or 0) or None,
            )

    def _finish_session(self, session_id: str, reason: str, *, drain: bool) -> None:
        self._drain_chunk_windows()
        receipt = self.rpc.finish_rtc_stream(session_id, drain=drain)
        # A terminal chunk_window can arrive while finish is waiting for the
        # gateway terminal event. The SDK retains windows past its tombstone;
        # drain once more before clearing the session identity.
        self._drain_chunk_windows()
        # A failed/unknown session can still acknowledge that no commands
        # remain active. The server closes that id against late submits.
        if receipt.get("session_id") != session_id or receipt.get("active"):
            raise RtcStreamReset(f"RTC stop not confirmed: {receipt.get('error')}")
        with self._lock:
            # A cancellation may finish before an older drain ACK arrives.
            # Never let the older reply erase a newly accepted session.
            if self._session_id == session_id:
                self._session_id = ""
                self._plan = None
                self._failure = ""
                # Drop stale foreground callbacks and any instruction request
                # that belonged to the closed physical session.
                self._preempt_check = None
                self._transition_check = None
                self._transition = None
                self._transition_deadline = None
                self._applied_identity = None
                self._desired_identity = None
                self._last_remaining_steps = None
        self.log("rtc_stream_stopped", reason=reason, session_id=session_id,
                 recording=receipt.get("recording"),
                 published_steps=receipt.get("published_steps"), drain=drain,
                 ok=bool(receipt.get("ok")), error=receipt.get("error") or "")
        if drain and not receipt.get("ok"):
            raise RtcStreamReset(f"RTC final drain failed: {receipt.get('error') or 'failed ACK'}")
        return receipt

    def close(self, *, drain: bool = False) -> None:
        try:
            self.stop("loop_exit", drain=drain)
        finally:
            self._shutdown.set()
            self._monitor.join(timeout=0.1)

    def check_queue(self) -> None:
        """Called before capture; drained plans require a new image after stop."""
        self._check()
        with self._lock:
            session_id = self._session_id
        if not session_id:
            return
        status = self.rpc.get_rtc_state(session_id)
        if not status.get("ok") or not status.get("active") or status.get("queue_drained"):
            self.stop("queue_drained")
            if self.pacing is not None:
                self.pacing.recover(force=True)
            self.log("rtc_stream_reanchor", reason="queue_drained_before_capture")

    def request_spec(self, *, observation_timestamp_unix_ms: int = 0) -> dict:
        self._check()
        with self._lock:
            plan = self._plan
            session_id = self._session_id
        if not plan:
            return {"use_rtc": False, "rtc": None}
        status = self.rpc.get_rtc_state(
            session_id, observation_timestamp_unix_ms=observation_timestamp_unix_ms,
        )
        if (not status.get("ok") or not status.get("active") or status.get("queue_drained")
                or status.get("request_id") != plan["request_id"]):
            raise RtcStreamReset("RTC queue changed or drained during observation")
        published = int(status["published_steps"])
        if observation_timestamp_unix_ms:
            if not status.get("observation_clock_valid"):
                raise RtcStreamReset("observation is outside the command clock history")
            observed = int(status["observation_published_steps"])
        else:
            observed = published
        if observed < plan["origin"]:
            raise RtcStreamReset("observation predates the accepted RTC plan")
        anchor_step = (
            published
            if (
                0 < published - observed <= self.interpolation * 2
                or (
                    observation_timestamp_unix_ms > 1_000_000_000
                    and published > observed
                )
            )
            else observed
        )
        grid = plan.get("boundaries")
        if grid:
            shift = max(0, bisect_right(grid, anchor_step) - 1)
            if (anchor_step == published and published > plan["origin"] and shift + 1 < len(grid)
                    and grid[shift + 1] - published <= self.capture_offset_ticks):
                shift += 1
        else:
            if (
                self.capture_offset_ticks > 0
                and anchor_step == published
                and published > plan["origin"]
            ):
                rem = (published - plan["origin"]) % self.interpolation
                if rem >= self.interpolation - self.capture_offset_ticks:
                    anchor_step += self.interpolation - rem
            shift = (anchor_step - plan["origin"]) // self.interpolation
        remaining = len(plan["pred"]) - 1 - shift
        # Prefix is committed into the inference request, never expanded after
        # the model returns. Budget for the recent tail, not the 75th percentile:
        # real device traces showed a 33/34-tick load after a 32-tick prefix.
        # A two-tick margin (~12ms) did not cover gateway/scheduler jitter.
        # Keep 32 samples so one slow reply is not forgotten after a few chunks.
        app = self._application_contract
        minimum_ticks = 1 if app is not None else self.interpolation
        margin_s = app['latency_margin_ms'] / 1000 if app is not None else .1
        margin_ticks = max(0, int(os.environ.get(
            "CEREBELLUM_RTC_MARGIN_TICKS",
            str(max(minimum_ticks, math.ceil(margin_s / self.wall_duration(self.control_dt_s)))),
        )))
        tail_ticks = max(self._tick_history, default=0)
        self._check_playback_budget(tail_ticks)
        if not self._delay_history:
            estimate = self.initial_delay
        elif self._tick_history:
            estimate = max(min(4, self.max_delay), math.ceil((tail_ticks + margin_ticks) / self.interpolation))
        else:
            estimate = max(self._delay_history) + 1
        if grid:
            # Prefix length is counted in model rows. Its duration comes from
            # the previously loaded grid, including any slowdown already sent.
            available = grid[shift + 1:shift + self.max_delay + 1]
            if remaining <= 0 or not available:
                raise RtcStreamReset("accepted trajectory has insufficient real prefix rows")
            estimate = (min(len(available), self.initial_delay) if not self._tick_history
                        else min(len(available), 1 + bisect_left(available, grid[shift] + tail_ticks + margin_ticks)))
        if app is not None and estimate > self.max_delay:
            raise RtcLatencyBudgetExceeded('Action model RTC latency exceeds its declared prefix budget')
        delay = min(self.max_delay, max(1, estimate))
        prefix_steps = (grid[shift + delay] - grid[shift]) if grid else delay * self.interpolation
        prefix_window_ms = round(prefix_steps * self.control_dt_s * 1000.0, 2)
        self.log("rtc_prefix_budget", session_id=session_id,
                 tail_ticks=tail_ticks, margin_ticks=margin_ticks,
                 samples=len(self._tick_history),
                 interpolation=self.interpolation,
                 control_dt_s=self.control_dt_s,
                 requested_rows=estimate, max_delay=self.max_delay,
                 inference_delay=delay, prefix_steps=prefix_steps,
                 prefix_window_ms=prefix_window_ms,
                 remaining_rows=max(0, remaining),
                 budget_capped=estimate > self.max_delay)
        if remaining < delay:
            # The old plan cannot supply the conservative budget including
            # margin.  If its unexecuted horizon still covers the measured
            # tail, use exactly that committed horizon instead of throwing
            # away a usable prefix.  Never shorten below measured latency and
            # never invent rows; otherwise re-anchor from a fresh observation.
            tail_rows = max(1, math.ceil(tail_ticks / self.interpolation))
            if self._tick_history and remaining >= tail_rows:
                requested_delay = delay
                delay = max(1, remaining)
                prefix_steps = delay * self.interpolation
                prefix_window_ms = round(
                    prefix_steps * self.control_dt_s * 1000.0, 2)
                self.log("rtc_prefix_budget_truncated", session_id=session_id,
                         reason="remaining_horizon", requested_rows=requested_delay,
                         inference_delay=delay, prefix_steps=prefix_steps,
                         prefix_window_ms=prefix_window_ms,
                         remaining_rows=max(0, remaining),
                         tail_ticks=tail_ticks, tail_rows=tail_rows,
                         margin_dropped_ticks=margin_ticks)
            else:
                self.log("rtc_prefix_insufficient", session_id=session_id,
                         origin_published_steps=plan["origin"],
                         published_steps=published, anchor_published_steps=anchor_step,
                         shift_rows=shift, remaining_rows=max(0, remaining),
                         inference_delay=delay, prefix_steps=prefix_steps,
                         prefix_window_ms=prefix_window_ms,
                         tail_ticks=tail_ticks, margin_ticks=margin_ticks)
                raise RtcStreamReset(
                    "accepted trajectory has insufficient real prefix rows")
        origin = grid[shift] if grid else plan["origin"] + shift * self.interpolation
        return {
            "use_rtc": True,
            "rtc": {
                "mode": "training_time", "prev_action_chunk": plan["pred"],
                "s_model": shift, "inference_delay": delay,
                "execute_horizon": self.trigger_steps, "num_flow_steps": 10,
                "predict_action_offset": 0, "max_inference_delay": self.max_delay,
            },
            "stream": {"session_id": session_id, "source_request_id": plan["request_id"],
                       "origin": origin, "observation_published_steps": observed,
                       "request_published_steps": published, "prefix_steps": prefix_steps,
                       **({"pinned_ticks": [b-a for a,b in zip(grid[shift:shift+delay],
                                                              grid[shift+1:shift+delay+1])]} if grid else {}),
                       "requested_at_monotonic": time.monotonic()},
        }

    def _check_playback_budget(self, ticks: int) -> None:
        if self._application_contract is None or not self.row_tick_limit:
            return
        tick_ms = self.wall_duration(self.control_dt_s) * 1000
        limit_ms = self.max_delay * self.row_tick_limit * tick_ms
        margin_ms = self._application_contract["latency_margin_ms"]
        if ticks * tick_ms + margin_ms > limit_ms:
            raise RtcLatencyBudgetExceeded(
                "latency_exceeds_playback_budget", protocol=self.protocol,
                measured_total_ms=ticks * tick_ms, margin_ms=margin_ms,
                effective_limit_ms=limit_ms - margin_ms, actual_overlap_steps=ticks,
            )

    def _playback_grid(self, rows, pinned, result):
        """Keep committed intervals exact, ramp the uncommitted path to cover latency."""
        from cerebellum_robot.rtc_budget import measured_latency

        latency = measured_latency(result)
        margin_ms = (self._application_contract or {}).get("latency_margin_ms", 100)
        tick_ms = self.wall_duration(self.control_dt_s) * 1000
        needed = max(self._tick_history, default=0)
        load_ms = self.load_timing.allowance_ms() if self.load_timing is not None else None
        if self._application_contract is not None and self.load_timing is not None:
            if math.isfinite(latency):
                latency += load_ms or 0.0
                admission_ms = (result.get("rtc_adaptation") or {}).get("measured_total_ms")
                if admission_ms is not None:
                    latency = max(latency, admission_ms)
        if math.isfinite(latency):
            needed = max(needed, math.ceil(latency / tick_ms))
        target = min(self.row_tick_limit, max(self.interpolation,
                     math.ceil((needed + margin_ms / tick_ms) / self.max_delay)))
        if self._application_contract is not None and self.load_timing is not None and not pinned:
            # Until a measured replacement is available, seed the first chunk
            # with the full legal window. Later grids use the measured cost.
            if load_ms is None and not self._tick_history:
                target = self.row_tick_limit
            self.log("rtc_playback_seed", rap_load_ms=load_ms,
                     estimated_handoff_ms=latency if math.isfinite(latency) else None,
                     row_ticks=target, max_row_ticks=self.row_tick_limit)
        # Reserve extra time along the uncommitted tail at the normal playback
        # pace. Exceed that pace only by the amount the measured latency needs.
        reserve_limit = min(self.row_tick_limit, max(target, math.floor(80 / tick_ms + 1e-9)))
        ticks = list(pinned)
        current = ticks[-1] if ticks else target
        for row in range(len(ticks), rows):
            # The old trajectory is still playing while a late reply is in
            # flight. Extend its future intervals progressively after prefetch.
            reserve = max(0, row - self.trigger_steps)
            desired = min(reserve_limit, target + reserve)
            current += max(-1, min(1, desired - current))
            ticks.append(current)
        return ticks

    def submit_and_wait(self, result: dict, instruction: str, *, cycle: int | None = None,
                        identity: dict | None = None, revalidate=None) -> dict:
        # Includes the pre-submit identity fence and candidate validation; the
        # existing submit_ms starts only at the provider RPC below.
        handoff_started = time.monotonic()
        self._check()
        self._drain_chunk_windows()
        if not self.enabled:
            raise RtcStreamContractError("continuous RTC has no negotiated model contract")
        inference_request_id = inference_request_id_from_result(result)
        pred = result.get("action_pred")
        if not isinstance(pred, list) or len(pred) < 2:
            raise RtcStreamReset("continuous RTC requires row zero and future model rows")
        context = result.get("rtc_stream_context") or {}
        validation = result.get("rtc_validation")
        if (not isinstance(validation, dict) or validation.get("checked") is not True
                or validation.get("ok") is not True or validation.get("protocol") != getattr(self,"protocol","cb_rtc_v1")):
            raise RtcStreamContractError("RTC candidate lacks a verified response for the negotiated adapter protocol")
        if (type(validation.get("source_phase_ns")) is not int
                or validation["source_phase_ns"] != 0):
            raise RtcStreamContractError("RTC candidate is not verified on the model grid")
        pinned = context.get("pinned_ticks", [])
        if self.row_tick_limit and (not isinstance(pinned, list) or any(
                type(t) is not int or not self.interpolation <= t <= self.row_tick_limit for t in pinned)):
            raise RtcStreamContractError("RTC candidate has an invalid pinned row grid")
        if context:
            delay = result.get("rtc_inference_delay")
            if (result.get("rtc_sent") is not True or result.get("rtc_mode") != "training_time"
                    or type(delay) is not int or not 1 <= delay <= self.max_delay
                    or type(context.get("prefix_steps")) is not int
                    or context["prefix_steps"] != (sum(pinned) if self.row_tick_limit
                                                     else delay * self.interpolation)):
                raise RtcStreamContractError("RTC guided response disagrees with the requested prefix")
        else:
            delay = 0
            if result.get("rtc_sent") is True:
                raise RtcStreamContractError("RTC guided response has no accepted source context")
        if (type(validation.get("effective_delay")) is not int
                or validation["effective_delay"] != delay
                or type(validation.get("prefix_rows")) is not int
                or validation["prefix_rows"] != (delay + 1 if context else 0)):
            raise RtcStreamContractError("RTC validated prefix length disagrees with the candidate")
        # Revalidate after the candidate exists but before creating a new cold
        # session.  A semantic instruction change discards the candidate without
        # touching the accepted plan; a metadata-only revision is audited only.
        self._prepare_submission(identity, revalidate)
        with self._lock:
            if context:
                if context["session_id"] != self._session_id or not self._plan:
                    raise RtcStreamReset("RTC reply belongs to a closed session")
                if context["source_request_id"] != self._plan["request_id"]:
                    raise RtcStreamReset("RTC reply belongs to an obsolete plan")
                first = False
                session_id = self._session_id
            else:
                if self._session_id:
                    raise RtcStreamReset("cannot cold-start over an active RTC queue")
                first = True
                session_id = uuid.uuid4().hex
        if first:
            with self._lock:
                self._session_id = session_id
            try:
                # Close the race between the check above and the load RPC.  The
                # physical commit point is the validated submit_rtc_chunk ACK;
                # a plan edit that lands after this recheck but before that ACK
                # cannot retroactively change what the device accepted.
                commit_identity = self._prepare_submission(identity, revalidate)
            except Exception:
                self._abort_empty_session(session_id)
                raise
        else:
            commit_identity = self._prepare_submission(identity, revalidate)
        cursor_for = getattr(self.rpc, "rtc_published_cursor", None)
        if not first and callable(cursor_for):
            cursor = cursor_for(session_id, context["source_request_id"])
            if type(cursor) is int and cursor > context["origin"] + context["prefix_steps"]:
                elapsed_ticks = cursor - context["origin"]
                self._tick_history.append(elapsed_ticks)
                self._delay_history.append(math.ceil(elapsed_ticks / self.interpolation))
                self.log("rtc_candidate_expired", session_id=session_id, published_steps=cursor,
                         origin_published_steps=context["origin"], prefix_steps=context["prefix_steps"],
                         source_request_id=context["source_request_id"])
                self._check_playback_budget(elapsed_ticks)
                raise RtcCandidateExpired("device passed the candidate prefix before submission")
        row_ticks = None
        if self.row_tick_limit:
            if len(pinned) != delay or len(pinned) > len(pred) - 1:
                raise RtcStreamContractError("RTC candidate does not preserve its pinned row grid")
            row_ticks = self._playback_grid(len(pred) - 1, pinned, result)
        request_id = uuid.uuid4().hex
        started = time.monotonic()
        sent_at_unix_ms = int(round(time.time() * 1000.0))
        platform_prepare_ms = round(
            (started - handoff_started) * 1000.0, 3)
        try:
            ack = self.rpc.submit_rtc_chunk(
                pred[1:], session_id=session_id, request_id=request_id,
                instruction=instruction, anchor=pred[0],
                control_dt_s=self.control_dt_s, interpolation=self.interpolation,
                first_chunk=first, source_request_id=context.get("source_request_id", ""),
                origin_published_steps=context.get("origin", 0),
                prefix_steps=context.get("prefix_steps", 0),
                **({"row_ticks": row_ticks} if row_ticks is not None else {}),
            )
        except RtcChunkPreparationError as exc:
            if first:
                # The provider has never seen this locally allocated session.
                with self._lock:
                    if self._session_id == session_id and self._plan is None:
                        self._session_id = ""
            raise RtcStreamContractError(f"RTC chunk failed local validation: {exc}") from exc
        except Exception:
            # Timeout does not establish rejection: recover an ACK by identity,
            # never resend the candidate with a different request id.
            ack = self.rpc.get_rtc_state(session_id)
            if ack.get("request_id") != request_id:
                raise RtcStreamReset("RTC load ACK unknown; stopping before recovery")
        # This is the explicit physical ACK receipt time, not the later
        # validation/first-command time.  Keep it in wall-clock milliseconds so
        # replay can distinguish request -> ACK -> first measured command.
        ack_received_at_unix_ms = int(round(time.time() * 1000.0))
        ack_wait_ms = round((time.monotonic() - started) * 1000.0, 3)
        observation_to_load_ms = None
        pipeline_to_load_ms = None
        if context and context.get('requested_at_monotonic'):
            observation_to_load_ms = (time.monotonic() - context['requested_at_monotonic']) * 1000
            pipeline_to_load_ms = (time.monotonic() - context.get('pipeline_started_at_monotonic',
                                                                context['requested_at_monotonic'])) * 1000
            if self.pacing is not None:
                self.pacing.observe(pipeline_to_load_ms / 1000,
                    rejected=not bool(ack.get('ok')) and 'prefix expired' in str(ack.get('error')),
                    accepted=bool(ack.get('ok')))
        with self._lock:
            cancelled_during_submit = self._session_id != session_id
        if cancelled_during_submit:
            # Finish may have reached the server before this first Submit.
            # Close the captured id again; never depend on the cleared local
            # owner or blindly assume cancellation meant admission failed.
            receipt = self.rpc.finish_rtc_stream(session_id, drain=False)
            if receipt.get("active"):
                raise RtcStreamReset("cancelled RTC submission remains active")
            raise RtcStreamReset("RTC session stopped while submission was in flight")
        load_cursor = ack.get("load_published_steps") if ack.get("ok") else ack.get("published_steps")
        prefix_expired = not ack.get("ok") and "prefix expired" in str(ack.get("error") or "")
        receipt_matches = ack.get("session_id") == session_id and ack.get("request_id") == request_id
        if (context and receipt_matches
                and type(load_cursor) is int and load_cursor >= context["origin"]
                and (ack.get("ok") or (ack.get("published_authoritative") is True
                                       and ack.get("published_steps_known") is not False
                                       and ack.get("terminal_event") is not False))):
            # The explicit load cursor is the physical boundary of a successful
            # handoff. A terminal rejection can only prove a lower bound.
            ticks = load_cursor - context["origin"]
            self._delay_history.append(math.ceil(ticks / self.interpolation))
            self._tick_history.append(ticks)
            if (self.load_timing is not None and self.row_tick_limit
                    and (ack.get("ok") or prefix_expired) and context.get("requested_at_monotonic")):
                # Anchor rows can predate the request by part of a row. Use
                # the request cursor for stage timing and the anchor for safety.
                request_cursor = context.get("request_published_steps", context["origin"])
                elapsed_ms = self.wall_duration(max(0, load_cursor - request_cursor) * self.control_dt_s) * 1000
                before_submit_ms = (started - context["requested_at_monotonic"]) * 1000
                self.load_timing.record(elapsed_ms, before_submit_ms, ack_wait_ms)
        self._check()
        if (not ack.get("ok") or not ack.get("active") or not receipt_matches
                or not math.isclose(float(ack.get("control_dt_s", 0)), self.control_dt_s, abs_tol=1e-9)):
            reject_context = context or {}
            reject_origin = reject_context.get("origin")
            reject_prefix = reject_context.get("prefix_steps")
            reject_published = ack.get("published_steps")
            known_flag = ack.get("published_steps_known")
            # V3 receipts carry explicit evidence flags.  Explicit unknown, a
            # non-authoritative fallback cursor, or a first-chunk default zero
            # never become a proven lower bound.  Legacy V2 receipts have no
            # flag and keep their historical replacement-chunk inference.
            progress_evidence = (
                ack.get("session_id") == session_id
                and context
                and type(reject_published) is int
                and type(reject_origin) is int
                and reject_published >= reject_origin
            )
            if known_flag is False:
                published_known = False
            elif known_flag is True:
                published_known = bool(
                    progress_evidence
                    and ack.get("published_authoritative") is True
                    and ack.get("terminal_event") is not False
                )
            else:
                published_known = bool(progress_evidence)
            actual_overlap_steps = (
                int(reject_published) - int(reject_origin)
                if published_known and context else None
            )
            preload_rejected = ack.get("preload_rejected") is True
            pending = self._pending_transition()
            if pending is not None:
                self.log(
                    "rtc_instruction_transition_degraded",
                    reason="instruction_transition_load_rejected",
                    session_id=session_id,
                    old=self._applied_identity,
                    new=dict(pending.get("identity") or {}),
                    error=ack.get("error") or "invalid ACK",
                    load_published_steps=ack.get("published_steps"),
                    requested_at_unix_ms=pending.get("requested_at_unix_ms"),
                    ack_received_at_unix_ms=ack_received_at_unix_ms,
                )
                try:
                    self.stop("instruction_transition_load_rejected")
                except Exception as stop_exc:  # noqa: BLE001 - preserve the ACK error
                    self.log("rtc_stream_stop_failed",
                             reason="instruction_transition_load_rejected",
                             error=f"{type(stop_exc).__name__}: {stop_exc}")
            self.log("rtc_stream_rejected", session_id=session_id,
                     observation_to_load_ms=observation_to_load_ms,
                     pipeline_to_load_ms=pipeline_to_load_ms,
                     request_id=request_id,
                     inference_request_id=inference_request_id,
                     source_request_id=reject_context.get("source_request_id"),
                     first_chunk=first,
                     platform_prepare_ms=platform_prepare_ms,
                     provider_timings_ms=ack.get("timings_ms") or {},
                     sent_at_unix_ms=sent_at_unix_ms,
                     ack_received_at_unix_ms=ack_received_at_unix_ms,
                     ack_wait_ms=ack_wait_ms,
                     reason=ack.get("error") or "invalid ACK",
                     load_result=("rejected" if preload_rejected else "unknown"),
                     published_steps=reject_published,
                     published_steps_known=published_known,
                     published_authoritative=ack.get("published_authoritative"),
                     terminal_event=ack.get("terminal_event"),
                     preload_rejected=preload_rejected,
                     origin_published_steps=reject_origin,
                     prefix_steps=reject_prefix,
                     prefix_model_rows=delay if type(reject_prefix) is int else None,
                     prefix_window_ms=(
                         round(reject_prefix * self.control_dt_s * 1000.0, 2)
                         if type(reject_prefix) is int and self.control_dt_s else None),
                     actual_overlap_steps=actual_overlap_steps,
                     # Only a pre-write local rejection proves the candidate
                     # suffix never reached the device.  A timeout, socket loss
                     # or terminal failure without that proof may already have
                     # executed the suffix, so keep it unknown.
                     candidate_suffix_executed_steps=(
                         0 if preload_rejected else None),
                     executed_lower_steps=(
                         actual_overlap_steps if published_known else None),
                     executed_lower_source=(
                         "published_steps_minus_origin"
                         if published_known else "unknown"),
                     actual_execution_window="unknown",
                     next_action="stop_and_reanchor_from_fresh_observation")
            if prefix_expired and receipt_matches and not first and published_known:
                self._check_playback_budget(actual_overlap_steps)
            raise RtcStreamReset(f"RTC load rejected: {ack.get('error') or 'invalid ACK'}")
        start, end = int(ack["accepted_start"]), int(ack["accepted_end"])
        load = int(ack["load_published_steps"])
        origin = int(context.get("origin", 0))
        expected_end = 1 + (sum(row_ticks) if row_ticks is not None else (len(pred) - 1) * self.interpolation)
        if (not (0 <= start < end == expected_end)
                or (first and (start != 1 or load != 0))
                or (not first and start != load - origin + 1)):
            raise RtcStreamReset("RTC accepted control window does not match submitted plan")
        applied = dict(identity) if isinstance(identity, dict) else {
            "instruction": str(instruction or ""), "mode": "",
            "goal_id": None, "step_id": None, "correction_episode": None,
            "revision": None,
        }
        commit_revision = (
            int(commit_identity.get("revision"))
            if isinstance(commit_identity, dict) and commit_identity.get("revision") is not None
            else applied.get("revision")
        )
        window_identity = {
            **applied, "commit_revision": commit_revision,
            "session_id": session_id, "load_request_id": request_id,
            "inference_request_id": inference_request_id, "vla_uri": result.get("uri"),
        }
        transition_applied = None
        transition_race = None
        with self._lock:
            # A watchdog snapshot claimed the terminal outcome while this ACK
            # was in flight.  Refuse to publish it as a freshly applied
            # transition; stop() is already closing the device session.
            if self._failure:
                raise RtcStreamReset(self._failure)
            if self._session_id != session_id:
                raise RtcStreamReset("RTC session stopped while load ACK was in flight")
            previous = dict(self._applied_identity) if self._applied_identity else None
            pending_before = dict(self._transition) if self._transition else None
            boundaries = list(accumulate(row_ticks, initial=origin)) if row_ticks else None
            self._plan = {"boundaries": boundaries, "pred": pred, "request_id": request_id, "origin": origin,
                          "identity": dict(applied)}
            self._applied_identity = dict(applied)
            desired_at_commit = commit_identity if isinstance(commit_identity, dict) else applied
            if not identity_is_older(desired_at_commit, self._desired_identity):
                self._desired_identity = dict(desired_at_commit)
            self._last_remaining_steps = int(ack.get("remaining_steps") or 0)
            pending_key = (
                instruction_identity_key(pending_before.get("identity"))
                if pending_before is not None else None
            )
            applied_key = instruction_identity_key(applied)
            if pending_before is not None and pending_key == applied_key:
                transition_applied = dict(pending_before)
                self._transition = None
                self._transition_deadline = None
            elif pending_before is not None:
                # A newer edit landed while this load was in flight.  The chunk
                # that the device accepted stays labelled with its own identity;
                # the newer request remains pending for the next inference.
                transition_race = dict(pending_before)
                self._transition_deadline = time.monotonic() + max(
                    1.5, self.wall_duration(float(self._last_remaining_steps) * float(self.control_dt_s)) + 1.0
                )
            elif previous is not None and instruction_identity_key(previous) != applied_key:
                transition_applied = {
                    "identity": dict(applied),
                    "baseline": previous,
                    "reason": "instruction_changed",
                    "source": "handoff",
                }
            if cycle is not None and ack.get("sequence") is not None:
                self._chunk_cycles[int(ack["sequence"])] = int(cycle)
                self._chunk_identities[int(ack["sequence"])] = dict(window_identity)
        transition_requested_at = (
            (transition_applied or {}).get("requested_at_unix_ms")
            or (transition_race or {}).get("requested_at_unix_ms")
        )
        self.log("rtc_stream_handoff", session_id=session_id, request_id=request_id,
                 row_ticks=row_ticks,
                 command_period_ms=self.wall_duration(self.control_dt_s) * 1000,
                 observation_to_load_ms=observation_to_load_ms,
                 pipeline_to_load_ms=pipeline_to_load_ms,
                 inference_request_id=inference_request_id,
                 source_request_id=context.get("source_request_id"),
                 cycle=cycle,
                 first_chunk=first,
                 platform_prepare_ms=platform_prepare_ms,
                 provider_timings_ms=ack.get("timings_ms") or {},
                 sent_at_unix_ms=sent_at_unix_ms,
                 ack_received_at_unix_ms=ack_received_at_unix_ms,
                 ack_wait_ms=ack_wait_ms,
                 requested_at_unix_ms=transition_requested_at,
                 origin_published_steps=origin, load_published_steps=load,
                 accepted_start=start, accepted_end=end, prefix_steps=context.get("prefix_steps", 0),
                 prefix_model_rows=delay,
                 prefix_window_ms=(
                     round(int(context.get("prefix_steps", 0))
                           * self.control_dt_s * 1000.0, 2)
                     if context else 0.0),
                 actual_overlap_steps=(load - origin if context else 0),
                 actual_execution_window="unknown",
                 load_result="accepted",
                 queue_remaining=ack.get("remaining_steps"),
                 submit_ms=round((time.monotonic() - started) * 1000, 2),
                 instruction=applied.get("instruction"),
                 instruction_mode=applied.get("mode"),
                 goal_id=applied.get("goal_id"),
                 step_id=applied.get("step_id"),
                 correction_episode=applied.get("correction_episode"),
                 plan_revision=applied.get("revision"),
                 commit_plan_revision=commit_revision,
                 physical_commit="submit_rtc_chunk_ack",
                 rtc_validation=result.get("rtc_validation"))
        if transition_applied is not None:
            old = transition_applied.get("baseline") or transition_applied.get("old")
            self.log(
                "rtc_instruction_transition_applied",
                session_id=session_id,
                request_id=request_id,
                source_request_id=context.get("source_request_id") or "",
                source=transition_applied.get("source") or "handoff",
                reason=transition_applied.get("reason") or "instruction_changed",
                old=old,
                new=dict(transition_applied.get("identity") or applied),
                load_published_steps=load,
                accepted_start=start,
                accepted_end=end,
                queue_remaining=ack.get("remaining_steps"),
                cycle=cycle,
                requested_at_unix_ms=transition_applied.get("requested_at_unix_ms"),
                ack_received_at_unix_ms=ack_received_at_unix_ms,
                requested_age_ms=(
                    round((time.monotonic() - float(transition_applied["requested_monotonic"])) * 1000, 1)
                    if transition_applied.get("requested_monotonic") is not None else None
                ),
            )
        if transition_race is not None:
            self.log(
                "rtc_instruction_transition_superseded",
                session_id=session_id,
                request_id=request_id,
                source_request_id=context.get("source_request_id") or "",
                committed=dict(applied),
                desired=dict(transition_race.get("identity") or {}),
                reason="newer_instruction_landed_during_submit",
                load_published_steps=load,
                accepted_start=start,
                accepted_end=end,
                queue_remaining=ack.get("remaining_steps"),
                cycle=cycle,
                requested_at_unix_ms=transition_race.get("requested_at_unix_ms"),
                ack_received_at_unix_ms=ack_received_at_unix_ms,
            )
        # This is a request cadence, not a playback cap. The complete accepted
        # queue keeps playing through capture and inference in the next cycle.
        reserve = (self.max_delay + 2) * self.interpolation
        step_grid = max(
            self.trigger_steps,
            math.ceil(
                (load + 1 + self.capture_offset_ticks - origin)
                / self.interpolation
            ),
        )
        desired = (
            origin
            + step_grid * self.interpolation
            - self.capture_offset_ticks
        ) - load
        period = min(
            max(1, desired),
            max(self.interpolation, int(ack["remaining_steps"]) - reserve),
        )
        if boundaries:
            # Begin capture at the configured model row on the accepted grid.
            # An early switch may land beyond that row; request promptly then.
            next_row = bisect_left(boundaries, load + 1 + self.capture_offset_ticks)
            last_prefetch_row = max(0, len(boundaries) - 1 - self.max_delay)
            trigger_row = min(max(self.trigger_steps, next_row), last_prefetch_row)
            period = max(1, boundaries[trigger_row] - self.capture_offset_ticks - load)
        target = load + period
        stall_window = max(2.0, self.wall_duration(period * self.control_dt_s) + 1.0)
        # A cold start is not a stopped publish clock: RAP begin_control can
        # block for seconds before the first command. Device evidence from
        # run-e72307eec6f4 cycle 0 is action_start 5.352 s after admission with
        # 0 commands. Only the first chunk after a fresh observation gets this
        # separate startup budget; replacement chunks keep the tight watchdog.
        try:
            cold_start_grace = float(os.environ.get(
                "CEREBELLUM_RTC_COLD_START_GRACE_S", "6.0"))
        except ValueError:
            cold_start_grace = 6.0
        if not math.isfinite(cold_start_grace):
            cold_start_grace = 6.0
        cold_start_grace = min(30.0, max(0.0, cold_start_grace)) if first else 0.0
        startup_budget = max(stall_window, cold_start_grace)
        now0 = time.monotonic()
        startup_deadline = now0 + startup_budget
        last_published = load
        last_progress = now0
        start_published = None
        submitted_sequence = ack.get("sequence")
        if type(submitted_sequence) is not int:
            submitted_sequence = None

        def fail_progress(reason: str, status: dict, **extra) -> None:
            now = time.monotonic()
            diagnosed = {
                "published_steps": int(status.get("published_steps") or 0),
                "target_published_steps": target,
                "load_published_steps": load,
                "origin_published_steps": origin,
                "accepted_start": status.get("accepted_start", start),
                "accepted_end": status.get("accepted_end", end),
                "remaining_steps": status.get("remaining_steps"),
                "accepted_sequence": status.get("accepted_sequence"),
                "executed_sequence": status.get("executed_sequence"),
                "executing_sequence": status.get("executing_sequence"),
                "queue_depth": status.get("queue_depth"),
                "stream_status": status.get("stream_status"),
                "period_steps": period,
                "elapsed_s": round(now - started, 3),
                "last_progress_age_s": round(now - last_progress, 3),
                "first_chunk": bool(first),
                **extra,
            }
            self.log("rtc_progress_stall", reason=reason, **diagnosed)
            receipt = None
            try:
                # Stop now so a terminal action failure (for example a
                # controller safety rejection) is reported instead of only the
                # stale publish cursor. The outer loop's stop is then a no-op.
                receipt = self.stop("rtc_progress_stall")
            except Exception as stop_exc:  # noqa: BLE001 - preserve the stall
                diagnosed["stop_error"] = f"{type(stop_exc).__name__}: {stop_exc}"
            error = str((receipt or {}).get("error") or "")
            detail = f"{reason}"
            if error:
                detail = f"{reason} (action {error})"
            raise RtcStreamReset(f"{detail}: {diagnosed}")

        fresh_observation_required = False
        retried_read = False
        wait_progress = getattr(self.rpc, "wait_rtc_progress", None)
        while True:
            self._check()
            if callable(wait_progress) and submitted_sequence is not None:
                status = wait_progress(session_id, submitted_sequence, last_published)
            else:
                status = self.rpc.get_rtc_state(session_id)
            if (status.get("progress_read_timeout") and not status.get("ok")
                    and status.get("active") and not status.get("queue_drained")
                    and status.get("session_id") == session_id and status.get("request_id") == request_id):
                # The short status Read expired without terminal evidence. Poll the
                # accepted chunk once more, without sending or advancing any action.
                if retried_read:
                    raise RtcStreamReset(f"RTC progress read timed out twice: {status.get('error')}")
                retried_read = True
                self.log("rtc_progress_read_retry", session_id=session_id, request_id=request_id,
                         sequence=submitted_sequence, last_published_steps=last_published)
                continue
            retried_read = False
            if (not status.get("ok") or not status.get("active")
                    or status.get("queue_drained") or status.get("request_id") != request_id
                    or (status.get("accepted_sequence") is not None
                        and submitted_sequence is not None
                        and int(status["accepted_sequence"]) < submitted_sequence)):
                pending = self._pending_transition()
                if pending is None:
                    pending = self._poll_transition()
                if pending is not None:
                    degradation = (
                        "queue_drained_before_transition"
                        if status.get("queue_drained")
                        else "queue_ended_before_transition"
                    )
                    self.log(
                        "rtc_instruction_transition_degraded",
                        reason=degradation,
                        session_id=session_id,
                        old=self._applied_identity,
                        new=dict(pending.get("identity") or {}),
                        published_steps=status.get("published_steps"),
                        remaining_steps=status.get("remaining_steps"),
                        error=status.get("error") or "",
                    )
                    try:
                        self.stop("instruction_transition_queue_drained")
                    except Exception as stop_exc:  # noqa: BLE001 - preserve the drain error
                        self.log("rtc_stream_stop_failed",
                                 reason="instruction_transition_queue_drained",
                                 error=f"{type(stop_exc).__name__}: {stop_exc}")
                if (pending is None and status.get("ok") and not status.get("error")
                        and status.get("stream_status") in ("running", "succeeded")
                        and status.get("queue_drained") and status.get("queue_depth") == 0
                        and status.get("remaining_steps") == 0
                        and status.get("session_id") == session_id and status.get("request_id") == request_id
                        and submitted_sequence is not None
                        and status.get("accepted_sequence") == status.get("executed_sequence") == submitted_sequence
                        and status.get("published_steps") == load + (end - start)):
                    self._check()
                    receipt = self.stop("accepted_chunk_fully_played")
                    if not receipt or not receipt.get("ok") or receipt.get("error"):
                        raise RtcStreamReset(f"RTC drained stream closure failed: {receipt}")
                    self.log("rtc_stream_reanchor", reason="accepted_chunk_fully_played",
                             session_id=session_id, request_id=request_id, cycle=cycle,
                             published_steps=status["published_steps"], target_published_steps=target)
                    fresh_observation_required = True
                    break
                detail = status.get("error") or (
                    f"status={status.get('stream_status')} drained={status.get('queue_drained')} "
                    f"sequence={status.get('executed_sequence')}/{submitted_sequence} "
                    f"published={status.get('published_steps')} target={target}")
                raise RtcStreamReset(f"RTC queue ended before next observation: {detail}")
            with self._lock:
                self._last_remaining_steps = int(status.get("remaining_steps") or 0)
            # A normal step/correction edit breaks the cadence wait so the next
            # inference starts now.  The accepted plan and this session stay
            # alive; only a candidate for the old instruction is discarded.
            pending = self._poll_transition()
            if pending is not None:
                self._drain_chunk_windows()
                with self._lock:
                    applied = dict(self._applied_identity) if self._applied_identity else None
                self.log(
                    "rtc_instruction_transition_deferred",
                    session_id=session_id,
                    request_id=request_id,
                    source_request_id=context.get("source_request_id") or "",
                    reason="instruction_changed_during_cadence",
                    old=applied,
                    new=dict(pending.get("identity") or {}),
                    published_steps=int(status.get("published_steps") or 0),
                    load_published_steps=load,
                    remaining_steps=status.get("remaining_steps"),
                    accepted_end=end,
                )
                return {
                    "ok": True, "request_id": request_id, "preempted": False,
                    "instruction_transition": pending,
                    "elapsed_ms": (time.monotonic() - started) * 1000,
                    "executed_steps": int(status.get("published_steps") or 0) - load,
                    "delivered_steps": int(status.get("published_steps") or 0) - load,
                    "superseded_steps": 0, "rtc_continuous": True,
                    "published_steps": status.get("published_steps"),
                    "remaining_steps": status.get("remaining_steps"),
                    "endpoint_hold_elapsed_ms": 0,
                    "applied_identity": applied,
                }
            published = int(status["published_steps"])
            if published >= target:
                break
            now = time.monotonic()
            executing = status.get("executing_sequence")
            chunk_started = (
                submitted_sequence is None
                or type(executing) is not int
                or executing >= submitted_sequence
                or published > load
            )
            if chunk_started:
                if start_published is None:
                    # The submitted chunk is now the runtime's current chunk.
                    # Only progress from here proves this chunk is publishing.
                    start_published = published
                    last_progress = now
                if published > last_published:
                    last_published = published
                    last_progress = now
                # The cold-start budget only covers the wait for the first
                # publication of a fresh session. Once any tick is published
                # the normal tight stall window applies.
                budget = startup_budget if (first and published <= start_published) else stall_window
                if now - last_progress > budget:
                    fail_progress("RTC publish clock stopped advancing", status)
            elif now > startup_deadline:
                fail_progress("RTC submitted chunk did not start", status,
                              startup_budget_s=round(startup_budget, 3))
            time.sleep(0.002)
        self._drain_chunk_windows()
        with self._lock:
            if self._applied_identity:
                applied = dict(self._applied_identity)
        return {
            "ok": True, "request_id": request_id, "preempted": False,
            "fresh_observation_required": fresh_observation_required,
            "elapsed_ms": (time.monotonic() - started) * 1000,
            "executed_steps": int(status["published_steps"]) - load,
            "delivered_steps": int(status["published_steps"]) - load,
            "superseded_steps": 0, "rtc_continuous": True,
            "published_steps": status["published_steps"],
            "remaining_steps": status["remaining_steps"],
            "endpoint_hold_elapsed_ms": 0,
            "applied_identity": applied,
        }
