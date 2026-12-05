"""Canonical runtime authority and decision reducer for the XR control plane.

The platform has two *roles* that may produce data: ``ai`` and ``human``.  They
are not two different execution implementations.  Both submit an Action to the
same physical motion writer and both submit a Watcher decision to the same
state reducer.  Human input has priority and fences in-flight AI work with a
monotonic ``authority_epoch``.

This module deliberately has no HTTP, ROS, grpc, filesystem, or model imports.
It is the small, deterministic contract that server.py, watcher.py,
human_watcher.py, CLI, and MCP adapters can share.  Legacy endpoints can remain
at the edge during migration, but they must translate into these operations
instead of maintaining another state machine.

Important invariants:

* exactly one authority (AI or HUMAN) owns Action writes; an external Agent is
  an attributable AI-role source, not a third authority;
* taking over increments an epoch and requests an immediate physical stop;
* an AI event from an old epoch can be recorded as stale, but can never mutate
  the current run or advance a step;
* ``ongoing``, ``complete``, ``error`` and ``mistake`` are the Watcher states;
  correction is an intent/event associated with ``mistake``, not a fifth state;
* human confirmation clicks have their own ledger and never satisfy an AI vote
  counter;
* complete/error from either source use the same transition/effect reducer;
* observe is read-only and never acquires the motion writer.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import threading
import time
from typing import Any, Callable, Mapping


class Authority(str, Enum):
    AI = "ai"
    HUMAN = "human"
    #: An externally connected Agent acting under the AI authority.  It is a
    #: distinct event source for attribution, not a second authority: it uses
    #: the same coordinator locks, epoch and effect reducer as AI/Human.
    AGENT = "agent"


class RuntimePhase(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PREEMPTING = "preempting"
    HUMAN_PENDING = "human_pending"
    HUMAN_ACTIVE = "human_active"
    CORRECTION_PENDING = "correction_pending"
    PAUSED = "paused"
    STOPPED = "stopped"
    TERMINATED = "terminated"


class WatcherState(str, Enum):
    ONGOING = "ongoing"
    COMPLETE = "complete"
    ERROR = "error"
    MISTAKE = "mistake"


class EventKind(str, Enum):
    RUN_STARTED = "run_started"
    AUTHORITY_CHANGED = "authority_changed"
    ACTION_ACCEPTED = "action_accepted"
    ACTION_REJECTED = "action_rejected"
    SAFE_STOP_REQUESTED = "safe_stop_requested"
    WATCHER_STATE = "watcher_state"
    STEP_ADVANCED = "step_advanced"
    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"
    CORRECTION_REQUESTED = "correction_requested"
    CORRECTION_APPLIED = "correction_applied"
    CORRECTION_COMPLETED = "correction_completed"
    PAUSED = "paused"
    RESUMED = "resumed"
    STOPPED = "stopped"
    TERMINATED = "terminated"
    STALE_EVENT = "stale_event"


VALID_WATCHER_STATES = frozenset(item.value for item in WatcherState)
WATCHER_STATE_ALIASES = {
    # ``error`` is the historical wire value; ``failed`` is accepted as the
    # human-facing spelling and normalized before it reaches the reducer.
    "failed": WatcherState.ERROR.value,
}
AUTHORITY_ALIASES = {
    "model": Authority.AI.value,
    "autonomous": Authority.AI.value,
    # "agent" is deliberately NOT aliased to AI: external-Agent decisions keep
    # an attributable event source and are fenced by the same AI rules below.
    "operator": Authority.HUMAN.value,
    "manual": Authority.HUMAN.value,
    "person": Authority.HUMAN.value,
}


def _authority_value(value: Authority | str) -> str:
    """Accept either the enum or its wire value (``ai``/``human``)."""
    if isinstance(value, Authority):
        return value.value
    raw = str(value).strip().lower()
    if raw in AUTHORITY_ALIASES:
        return AUTHORITY_ALIASES[raw]
    return Authority(raw).value


def _watcher_state_value(value: str) -> str:
    raw = str(value or "").strip().lower()
    return WATCHER_STATE_ALIASES.get(raw, raw)


@dataclass(frozen=True)
class RuntimeEvent:
    """Immutable event emitted by :class:`RuntimeCoordinator`.

    ``authority_epoch`` is the fence token.  A consumer may safely discard an
    event when it is lower than the current snapshot epoch.  ``event_seq`` is
    local ordering only; it is never used as an authority fence.
    """

    event_seq: int
    run_id: str
    kind: str
    source: str
    authority_epoch: int
    revision: int
    step: int | None = None
    execution_id: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    # Monotonic clock for latency analysis.  It is intentionally in addition
    # to wall-clock ``created_at`` so NTP/host clock changes cannot distort the
    # measured handoff or watcher-to-step timings.
    monotonic_ns: int = field(default_factory=time.perf_counter_ns)
    accepted: bool = True

    def as_dict(self) -> dict[str, Any]:
        kind = str(self.kind)
        if kind == EventKind.STALE_EVENT.value:
            category = "stale"
        elif kind in {EventKind.ACTION_ACCEPTED.value, EventKind.ACTION_REJECTED.value}:
            category = "action"
        elif kind in {EventKind.WATCHER_STATE.value}:
            category = "watcher"
        elif kind.startswith("correction"):
            category = "correction"
        elif kind in {EventKind.AUTHORITY_CHANGED.value, EventKind.SAFE_STOP_REQUESTED.value}:
            category = "authority"
        else:
            category = "lifecycle"
        return {
            "event_seq": self.event_seq,
            "run_id": self.run_id,
            "kind": self.kind,
            "category": category,
            "source": self.source,
            "authority_epoch": self.authority_epoch,
            "revision": self.revision,
            "step": self.step,
            "execution_id": self.execution_id,
            "payload": dict(self.payload),
            "created_at": self.created_at,
            "monotonic_ns": self.monotonic_ns,
            "accepted": self.accepted,
        }


@dataclass(frozen=True)
class RuntimeSnapshot:
    run_id: str
    revision: int
    authority: str
    authority_epoch: int
    phase: str
    watcher_state: str
    current_step: int
    total_steps: int
    execution_id: str | None
    pending_confirmation: bool
    pending_correction: bool
    mistake_confirm_count: int
    mistake_confirm_required: int
    correction_cycles: int
    correction_budget: int
    last_source: str | None
    last_reason: str | None
    event_seq: int

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass(frozen=True)
class HumanDecision:
    source: str
    state: str
    step: int
    count: int
    required: int
    confirmed: bool


class HumanDecisionLedger:
    """A click ledger scoped to human input only.

    It intentionally has no API for AI votes.  A change of state or step starts
    a new streak; this makes a double-click self-contained and prevents the
    second click of a completed step from becoming the first vote of the next
    step.
    """

    def __init__(self, required: int = 1):
        self.required = max(1, int(required))
        self._state: str | None = None
        self._step: int | None = None
        self._count = 0

    def reset(self) -> None:
        self._state = None
        self._step = None
        self._count = 0

    def set_required(self, required: int) -> None:
        required = max(1, int(required))
        if required != self.required:
            self.required = required
            self.reset()

    def submit(self, state: str, step: int) -> HumanDecision:
        state = _watcher_state_value(state)
        if state not in VALID_WATCHER_STATES - {WatcherState.ONGOING.value}:
            raise ValueError("human decision must be complete, error, or mistake")
        step = int(step)
        if state != self._state or step != self._step:
            self._state, self._step, self._count = state, step, 0
        self._count += 1
        return HumanDecision("human", state, step, self._count, self.required,
                             self._count >= self.required)


class RuntimeCoordinator:
    """Thread-safe single reducer for one logical run.

    The optional ``event_sink`` is called after the state transition while the
    coordinator lock is still held.  Sinks should only append/publish an event
    and must not call back into the coordinator.
    """

    def __init__(self, run_id: str, *, total_steps: int = 1,
                 authority: Authority | str = Authority.AI,
                 takeover_on_error: bool = False,
                 mistake_confirm_n: int = 1,
                 correction_budget: int = 3,
                 event_sink: Callable[[RuntimeEvent], None] | None = None):
        run_id = str(run_id or "").strip()
        if not run_id:
            raise ValueError("run_id is required")
        self._run_id = run_id
        total_steps = max(1, int(total_steps))
        authority = authority if isinstance(authority, Authority) else Authority(str(authority).lower())
        self._lock = threading.RLock()
        self._sink = event_sink
        self._revision = 1
        self._authority = authority
        self._authority_epoch = 0
        self._phase = RuntimePhase.RUNNING
        self._watcher_state = WatcherState.ONGOING
        self._current_step = 1
        self._total_steps = total_steps
        self._execution_id: str | None = None
        self._pending_confirmation = False
        self._pending_correction = False
        self._mistake_confirm_required = max(1, int(mistake_confirm_n))
        self._mistake_confirm_count = 0
        self._correction_cycles = 0
        self._correction_budget = max(1, int(correction_budget))
        self._corrections_per_step: dict[str, int] = {}
        self._takeover_on_error = bool(takeover_on_error)
        self._last_source: str | None = None
        self._last_reason: str | None = None
        self._event_seq = 0
        self._events: list[RuntimeEvent] = []
        self._action_idempotency: set[str] = set()
        # External-Agent decisions carry a caller-supplied stable id.  Replaying
        # one id is a no-op even when it omitted the step; this closes the
        # duplicate-complete-advances-next-step hole.
        self._watcher_decisions: set[str] = set()
        self._human_ledger = HumanDecisionLedger()
        self._mistake_ledger = HumanDecisionLedger(self._mistake_confirm_required)
        self._emit(EventKind.RUN_STARTED, source=authority.value)

    @classmethod
    def from_document(cls, document: Mapping[str, Any], *,
                      event_sink: Callable[[RuntimeEvent], None] | None = None) -> "RuntimeCoordinator":
        """Restore a coordinator from a previously persisted snapshot.

        Recovery intentionally does not emit a second ``run_started`` event.  A
        malformed or incomplete document is rejected so callers can fail closed
        instead of silently creating a new authority epoch.
        """
        if not isinstance(document, Mapping):
            raise ValueError("runtime document must be an object")
        run_id = str(document.get("run_id") or "").strip()
        if not run_id:
            raise ValueError("runtime document has no run_id")
        obj = cls.__new__(cls)
        obj._run_id = run_id
        obj._lock = threading.RLock()
        obj._sink = event_sink
        obj._revision = max(1, int(document.get("revision") or 1))
        obj._authority = Authority(str(document.get("authority") or "ai").lower())
        obj._authority_epoch = max(0, int(document.get("authority_epoch") or 0))
        obj._phase = RuntimePhase(str(document.get("phase") or RuntimePhase.RUNNING.value))
        obj._watcher_state = WatcherState(str(document.get("watcher_state") or WatcherState.ONGOING.value))
        obj._current_step = max(1, int(document.get("current_step") or 1))
        obj._total_steps = max(obj._current_step, int(document.get("total_steps") or obj._current_step))
        obj._execution_id = document.get("execution_id")
        obj._pending_confirmation = bool(document.get("pending_confirmation"))
        obj._pending_correction = bool(document.get("pending_correction"))
        obj._mistake_confirm_required = max(1, int(document.get("mistake_confirm_required") or 1))
        obj._mistake_confirm_count = max(0, int(document.get("mistake_confirm_count") or 0))
        obj._correction_cycles = max(0, int(document.get("correction_cycles") or 0))
        obj._correction_budget = max(1, int(document.get("correction_budget") or 3))
        raw_counts = document.get("corrections_per_step")
        obj._corrections_per_step = {
            str(key): max(0, int(value))
            for key, value in (raw_counts.items() if isinstance(raw_counts, Mapping) else [])
            if str(key).strip()
        }
        obj._takeover_on_error = bool(document.get("takeover_on_error", False))
        obj._last_source = document.get("last_source")
        obj._last_reason = document.get("last_reason")
        obj._event_seq = max(0, int(document.get("event_seq") or 0))
        obj._events = []
        obj._action_idempotency = set(str(item) for item in (document.get("action_idempotency") or []) if str(item).strip())
        obj._watcher_decisions = set(
            str(item) for item in (document.get("watcher_decisions") or [])
            if str(item).strip())
        obj._human_ledger = HumanDecisionLedger()
        obj._mistake_ledger = HumanDecisionLedger(obj._mistake_confirm_required)
        return obj

    def snapshot(self) -> RuntimeSnapshot:
        with self._lock:
            return RuntimeSnapshot(
                run_id=self.run_id,
                revision=self._revision,
                authority=self._authority.value,
                authority_epoch=self._authority_epoch,
                phase=self._phase.value,
                watcher_state=self._watcher_state.value,
                current_step=self._current_step,
                total_steps=self._total_steps,
                execution_id=self._execution_id,
                pending_confirmation=self._pending_confirmation,
                pending_correction=self._pending_correction,
                mistake_confirm_count=self._mistake_confirm_count,
                mistake_confirm_required=self._mistake_confirm_required,
                correction_cycles=self._correction_cycles,
                correction_budget=self._correction_budget,
                last_source=self._last_source,
                last_reason=self._last_reason,
                event_seq=self._event_seq,
            )

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def events(self) -> tuple[RuntimeEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def document(self) -> dict[str, Any]:
        """Return the durable run-state projection.

        Events remain append-only in the caller's journal; this document is the
        compact latest snapshot used for restart recovery and API reads.
        """
        doc = self.snapshot().as_dict()
        doc["takeover_on_error"] = self._takeover_on_error
        doc["corrections_per_step"] = dict(self._corrections_per_step)
        doc["action_idempotency"] = sorted(self._action_idempotency)[-1000:]
        doc["watcher_decisions"] = sorted(self._watcher_decisions)[-1000:]
        return doc

    def _emit(self, kind: EventKind | str, *, source: str,
              payload: Mapping[str, Any] | None = None,
              step: int | None = None, execution_id: str | None = None,
              accepted: bool = True) -> RuntimeEvent:
        self._event_seq += 1
        event = RuntimeEvent(
            event_seq=self._event_seq,
            run_id=self._run_id,
            kind=str(kind.value if isinstance(kind, Enum) else kind),
            source=str(source),
            authority_epoch=self._authority_epoch,
            revision=self._revision,
            step=self._current_step if step is None else step,
            execution_id=execution_id or self._execution_id,
            payload=dict(payload or {}),
            accepted=accepted,
        )
        self._events.append(event)
        if self._sink is not None:
            self._sink(event)
        return event

    def _bump(self) -> None:
        self._revision += 1

    def _fence_ai(self, source: str, epoch: int | None) -> RuntimeEvent | None:
        # Agent is an AI-role source (attributable but not a second authority),
        # so it shares the exact same epoch fence as the native AI watcher.
        if source not in (Authority.AI.value, Authority.AGENT.value):
            return None
        # Before any human intervention (epoch 0), keep accepting legacy AI
        # producers that predate the epoch field.  Once a human has claimed
        # the run, an epoch-less result is ambiguous: it may be an in-flight
        # response captured before the human snapshot was locked.  Treat it as
        # stale instead of allowing it to mutate a run after the human
        # decision has already completed and authority has been released.
        if epoch is None and self._authority_epoch > 0:
            return self._emit(
                EventKind.STALE_EVENT,
                source=source,
                payload={
                    "reason": "authority_epoch_required",
                    "current_epoch": self._authority_epoch,
                },
                accepted=False,
            )
        if epoch is not None and int(epoch) != self._authority_epoch:
            return self._emit(EventKind.STALE_EVENT, source=source,
                               payload={"reason": "authority_epoch_mismatch",
                                        "event_epoch": int(epoch),
                                        "current_epoch": self._authority_epoch},
                               accepted=False)
        if self._authority is Authority.HUMAN:
            return self._emit(EventKind.STALE_EVENT, source=source,
                               payload={"reason": "human_has_priority",
                                        "current_epoch": self._authority_epoch},
                               accepted=False)
        return None

    def _claim_human(self, *, reason: str) -> None:
        if self._authority is Authority.HUMAN:
            return
        self._authority = Authority.HUMAN
        self._authority_epoch += 1
        self._pending_confirmation = False
        if self._phase is not RuntimePhase.CORRECTION_PENDING:
            self._phase = RuntimePhase.PREEMPTING
        self._bump()
        self._emit(EventKind.AUTHORITY_CHANGED, source=Authority.HUMAN.value,
                   payload={"reason": reason, "from": Authority.AI.value,
                            "to": Authority.HUMAN.value})
        # This is the physical fast path.  Adapters map it to the motion
        # client's safe-stop/cancel-current-chunk call, not to process deletion.
        self._emit(EventKind.SAFE_STOP_REQUESTED, source=Authority.HUMAN.value,
                   payload={"reason": reason, "immediate": True})

    def takeover(self, *, require_confirmation: bool = False,
                 reason: str = "human_takeover") -> RuntimeSnapshot:
        with self._lock:
            prior_authority, prior_phase = self._authority, self._phase
            self._claim_human(reason=reason)
            if require_confirmation:
                self._phase = RuntimePhase.HUMAN_PENDING
                self._pending_confirmation = True
            else:
                self._phase = RuntimePhase.HUMAN_ACTIVE
            # _claim_human already accounts for the authority transition.  A
            # repeated takeover by an already-human owner still changes phase
            # and therefore gets one revision, but a single request never
            # increments the revision twice.
            if prior_authority is Authority.HUMAN and prior_phase != self._phase:
                self._bump()
            return self.snapshot()

    def confirm_takeover(self) -> RuntimeSnapshot:
        with self._lock:
            if self._authority is not Authority.HUMAN:
                raise RuntimeError("human does not own this run")
            if self._phase is RuntimePhase.HUMAN_PENDING:
                self._phase = RuntimePhase.HUMAN_ACTIVE
                self._pending_confirmation = False
                self._bump()
            return self.snapshot()

    def release_takeover(self, *, reason: str = "human_release") -> RuntimeSnapshot:
        with self._lock:
            if self._authority is Authority.HUMAN:
                self._authority = Authority.AI
                self._authority_epoch += 1
                self._phase = RuntimePhase.RUNNING
                self._pending_confirmation = False
                self._bump()
                self._emit(EventKind.AUTHORITY_CHANGED, source=Authority.HUMAN.value,
                           payload={"reason": reason, "from": Authority.HUMAN.value,
                                    "to": Authority.AI.value})
            return self.snapshot()

    def submit_action(self, source: Authority | str, action: Mapping[str, Any], *,
                      authority_epoch: int | None = None,
                      execution_id: str | None = None) -> tuple[bool, RuntimeEvent]:
        """Submit an Action to the one physical writer.

        Human actions automatically claim authority so takeover and the first
        teleoperation chunk are one atomic logical handoff.  AI actions from a
        fenced epoch are rejected without touching motion.
        """
        with self._lock:
            source = _authority_value(source)
            if source == Authority.HUMAN.value:
                self._claim_human(reason="human_action")
                if self._pending_confirmation:
                    event = self._emit(
                        EventKind.ACTION_REJECTED, source=source,
                        execution_id=execution_id,
                        payload={"reason": "human_confirmation_required"},
                        accepted=False,
                    )
                    return False, event
                if self._phase is RuntimePhase.PREEMPTING:
                    self._phase = RuntimePhase.HUMAN_ACTIVE
            else:
                stale = self._fence_ai(source, authority_epoch)
                if stale is not None:
                    return False, stale
            if self._phase in (RuntimePhase.STOPPED, RuntimePhase.TERMINATED):
                event = self._emit(EventKind.ACTION_REJECTED, source=source,
                                   execution_id=execution_id,
                                   payload={"reason": "run_not_active"}, accepted=False)
                return False, event
            idempotency_key = str(action.get("idempotency_key") or "").strip() if isinstance(action, Mapping) else ""
            if idempotency_key and idempotency_key in self._action_idempotency:
                event = self._emit(EventKind.ACTION_REJECTED, source=source,
                                   execution_id=execution_id,
                                   payload={"reason": "duplicate_idempotency_key",
                                            "idempotency_key": idempotency_key}, accepted=False)
                return False, event
            if idempotency_key:
                self._action_idempotency.add(idempotency_key)
            if execution_id:
                self._execution_id = execution_id
            elif self._execution_id is None:
                self._execution_id = f"{self._run_id}-exec-1"
            self._last_source = source
            self._bump()
            return True, self._emit(EventKind.ACTION_ACCEPTED, source=source,
                                    execution_id=execution_id,
                                    payload={"action": dict(action)})

    def submit_watcher(self, source: Authority | str, state: str, *,
                       authority_epoch: int | None = None,
                       reason: str = "", step: int | None = None,
                       review_event_id: str | None = None,
                       execution_id: str | None = None,
                       decision_id: str | None = None,
                       actor: str = "") -> tuple[bool, tuple[RuntimeEvent, ...]]:
        """Submit a Watcher state through the common reducer.

        ``complete`` and ``error`` are reduced identically regardless of source;
        the source only controls authority fencing and audit metadata.

        ``decision_id`` is an optional caller-stable idempotency key.  It is
        required by the external-Agent adapter and may also be supplied by any
        other source; replaying an accepted id never mutates the run again.
        """
        with self._lock:
            source = _authority_value(source)
            state = _watcher_state_value(state)
            if state not in VALID_WATCHER_STATES:
                raise ValueError("watcher state must be ongoing, complete, error, or mistake")
            decision_id = str(decision_id or "").strip()
            if decision_id and decision_id in self._watcher_decisions:
                event = self._emit(
                    EventKind.STALE_EVENT, source=source,
                    payload={"reason": "duplicate_decision", "state": state,
                             "decision_id": decision_id},
                    accepted=False,
                )
                return False, (event,)
            if source == Authority.HUMAN.value:
                self._claim_human(reason="human_watcher")
                if self._pending_confirmation:
                    event = self._emit(
                        EventKind.STALE_EVENT, source=source,
                        payload={"reason": "human_confirmation_required", "state": state},
                        accepted=False,
                    )
                    return False, (event,)
                if self._phase is RuntimePhase.PREEMPTING:
                    self._phase = RuntimePhase.HUMAN_ACTIVE
            else:
                stale = self._fence_ai(source, authority_epoch)
                if stale is not None:
                    return False, (stale,)
            if self._phase in (RuntimePhase.STOPPED, RuntimePhase.TERMINATED):
                event = self._emit(EventKind.STALE_EVENT, source=source,
                                   payload={"reason": "run_not_active", "state": state},
                                   accepted=False)
                return False, (event,)
            if step is not None and int(step) != self._current_step:
                event = self._emit(EventKind.STALE_EVENT, source=source,
                                   payload={"reason": "step_mismatch", "event_step": int(step),
                                            "current_step": self._current_step},
                                   accepted=False)
                return False, (event,)
            if decision_id:
                self._watcher_decisions.add(decision_id)
            self._watcher_state = WatcherState(state)
            receipt_source = ({"review_event_id": review_event_id}
                              if review_event_id is not None else {})
            if decision_id:
                receipt_source["decision_id"] = decision_id
            if actor:
                receipt_source["actor"] = actor
            self._last_source, self._last_reason = source, str(reason or "")
            self._bump()
            emitted = [self._emit(EventKind.WATCHER_STATE, source=source,
                                  execution_id=execution_id,
                                  payload={"state": state, "reason": self._last_reason, **receipt_source})]
            if state == WatcherState.COMPLETE.value:
                self._pending_correction = False
                self._mistake_confirm_count = 0
                self._correction_cycles = 0
                self._corrections_per_step.pop(str(self._current_step), None)
                if self._current_step < self._total_steps:
                    completed = self._current_step
                    self._current_step += 1
                    self._watcher_state = WatcherState.ONGOING
                    self._human_ledger.reset()
                    self._bump()
                    emitted.append(self._emit(EventKind.STEP_ADVANCED, source=source,
                                              execution_id=execution_id,
                                              payload={"completed_step": completed,
                                                       "next_step": self._current_step,
                                                       "reason": self._last_reason, **receipt_source}))
                else:
                    self._phase = RuntimePhase.STOPPED
                    self._bump()
                    emitted.append(self._emit(EventKind.RUN_COMPLETED, source=source,
                                              execution_id=execution_id,
                                              payload={"reason": self._last_reason,
                                                       "completed_step": self._current_step, **receipt_source}))
            elif state == WatcherState.ERROR.value:
                self._pending_correction = False
                if self._takeover_on_error:
                    self._claim_human(reason="error_takeover")
                    self._phase = RuntimePhase.HUMAN_PENDING
                    self._pending_confirmation = True
                    self._bump()
                else:
                    self._phase = RuntimePhase.STOPPED
                    self._bump()
                    emitted.append(self._emit(EventKind.RUN_FAILED, source=source,
                                              execution_id=execution_id,
                                              payload={"reason": self._last_reason,
                                                       "completed_step": self._current_step, **receipt_source}))
            elif state == WatcherState.MISTAKE.value:
                if source == Authority.AGENT.value:
                    # An external Agent has no correction authority and no
                    # built-in writer to clear a correction hold.  Record the
                    # advisory state without pausing the run or fabricating a
                    # correction; the Agent may follow with complete/error.
                    return True, tuple(emitted)
                if self._correction_cycles >= self._correction_budget:
                    self._phase = RuntimePhase.STOPPED
                    self._pending_correction = False
                    self._bump()
                    emitted.append(self._emit(EventKind.RUN_FAILED, source=source,
                                              execution_id=execution_id,
                                              payload={"reason": "correction_budget_exceeded",
                                                       "completed_step": self._current_step, **receipt_source}))
                    return True, tuple(emitted)
                self._phase = RuntimePhase.CORRECTION_PENDING
                self._pending_correction = True
                self._bump()
                emitted.append(self._emit(EventKind.SAFE_STOP_REQUESTED, source=source,
                                          execution_id=execution_id,
                                          payload={"reason": self._last_reason,
                                                   "immediate": True,
                                                   "for": "correction"}))
                emitted.append(self._emit(EventKind.CORRECTION_REQUESTED, source=source,
                                          execution_id=execution_id,
                                          payload={"reason": self._last_reason}))
            return True, tuple(emitted)

    def submit_human_decision(self, state: str, *, step: int | None = None,
                              required: int = 1, reason: str = "",
                              auto_release: bool = True) -> HumanDecision:
        """Record a human confirmation without sharing an AI vote counter.

        Only a confirmed human decision is sent to the common Watcher reducer.
        The reducer is still the sole owner of step advancement and terminal
        effects.
        """
        with self._lock:
            self._claim_human(reason="human_decision")
            if self._pending_confirmation:
                raise PermissionError("human takeover requires confirmation before a decision")
            state = _watcher_state_value(state)
            ledger = self._mistake_ledger if state == WatcherState.MISTAKE.value else self._human_ledger
            ledger.set_required(self._mistake_confirm_required if state == WatcherState.MISTAKE.value else required)
            decision = ledger.submit(
                state, self._current_step if step is None else int(step))
            if decision.confirmed:
                if state == WatcherState.MISTAKE.value:
                    self._mistake_confirm_count = 0
                self.submit_watcher(Authority.HUMAN, state, reason=reason,
                                    step=decision.step)
                if auto_release and state in (WatcherState.COMPLETE.value,
                                              WatcherState.ERROR.value):
                    snap = self.snapshot()
                    if snap.phase not in (RuntimePhase.STOPPED.value,
                                          RuntimePhase.TERMINATED.value,
                                          RuntimePhase.HUMAN_PENDING.value):
                        self.release_takeover(reason="human_judgment_complete")
            return decision

    def apply_reconciled_plan(self, current_step, total_steps, *, finished, change):
        """Project a committed Plan while paused; never restart old goal execution."""
        with self._lock:
            if self._phase is not RuntimePhase.PAUSED or self._authority is not Authority.AI:
                raise ValueError("reconciliation requires paused AI execution")
            self._current_step, self._total_steps = current_step, total_steps
            self._pending_correction = False
            self._mistake_confirm_count = 0
            self._correction_cycles = 0
            counts = {s["goal_id"]: self._corrections_per_step.get(str(s["id"]), 0) for s in change["before"]}
            self._corrections_per_step = {str(s["id"]): counts.get(s["goal_id"], 0) for s in change["steps"] if s["status"] != "complete"}
            self._correction_cycles = self._corrections_per_step.get(str(current_step), 0)
            self._watcher_state = WatcherState.COMPLETE if finished else WatcherState.ONGOING
            self._phase = RuntimePhase.STOPPED if finished else RuntimePhase.PAUSED
            self._bump()
            self._emit("plan_reconciled", source="ai", payload=change)
            if finished:
                self._emit(EventKind.RUN_COMPLETED, source="ai", payload={"reason": change["reason"]})

    def align_plan(self, current_step: int, total_steps: int) -> None:
        """Align an explicitly edited queue without asserting step completion."""
        with self._lock:
            if not 1 <= current_step <= total_steps:
                raise ValueError("invalid Plan position")
            self._current_step = current_step
            self._total_steps = total_steps
            self._bump()

    def request_correction(self, source: Authority | str, instruction: str = "",
                           *, reason: str = "", authority_epoch: int | None = None) -> tuple[bool, RuntimeEvent]:
        """Record a correction intent; it never becomes a Watcher terminal state."""
        with self._lock:
            source = _authority_value(source)
            if source == Authority.HUMAN.value:
                self._claim_human(reason="human_correction")
            else:
                stale = self._fence_ai(source, authority_epoch)
                if stale is not None:
                    return False, stale
            if self._phase is not RuntimePhase.CORRECTION_PENDING:
                event = self._emit(EventKind.STALE_EVENT, source=source,
                                   payload={"reason": "no_correction_pending"},
                                   accepted=False)
                return False, event
            step_key = str(self._current_step)
            if self._correction_cycles >= self._correction_budget \
                    or self._corrections_per_step.get(step_key, 0) >= self._correction_budget:
                self._phase = RuntimePhase.STOPPED
                self._pending_correction = False
                self._bump()
                event = self._emit(EventKind.RUN_FAILED, source=source,
                                   payload={"reason": "correction_budget_exceeded"})
                return False, event
            self._correction_cycles += 1
            self._corrections_per_step[step_key] = self._corrections_per_step.get(step_key, 0) + 1
            self._pending_correction = False
            self._phase = RuntimePhase.HUMAN_ACTIVE if source == Authority.HUMAN.value else RuntimePhase.RUNNING
            self._bump()
            event = self._emit(EventKind.CORRECTION_REQUESTED, source=source,
                               payload={"instruction": str(instruction or "")[:500],
                                        "reason": str(reason or "")})
            return True, event

    def complete_correction(self, source: Authority | str, *, reason: str = "correction_complete",
                            authority_epoch: int | None = None, allow_paused: bool = False) -> tuple[bool, RuntimeEvent]:
        """Finish a correction Action and return the Watcher to ongoing."""
        with self._lock:
            source = _authority_value(source)
            if source == Authority.HUMAN.value:
                self._claim_human(reason="human_correction_complete")
            else:
                stale = self._fence_ai(source, authority_epoch)
                if stale is not None:
                    return False, stale
            if self._watcher_state is not WatcherState.MISTAKE or self._phase not in (
                    RuntimePhase.CORRECTION_PENDING, RuntimePhase.HUMAN_ACTIVE,
                    RuntimePhase.RUNNING, RuntimePhase.PAUSED) or (self._phase is RuntimePhase.PAUSED and not allow_paused):
                event = self._emit(EventKind.STALE_EVENT, source=source,
                                   payload={"reason": "no_active_correction"},
                                   accepted=False)
                return False, event
            self._watcher_state = WatcherState.ONGOING
            self._pending_correction = False
            if self._phase is not RuntimePhase.PAUSED:
                self._phase = RuntimePhase.HUMAN_ACTIVE if self._authority is Authority.HUMAN else RuntimePhase.RUNNING
            self._bump()
            event = self._emit(EventKind.CORRECTION_COMPLETED, source=source,
                               payload={"reason": reason})
            if source == Authority.HUMAN.value:
                self.release_takeover(reason="correction_complete")
            return True, event

    def pause(self, *, source: Authority | str = Authority.HUMAN.value,
              reason: str = "pause", authority_epoch: int | None = None) -> RuntimeSnapshot:
        with self._lock:
            source = _authority_value(source)
            if source in (Authority.AI.value, Authority.AGENT.value) and self._fence_ai(source, authority_epoch) is not None:
                raise PermissionError("stale AI authority epoch")
            if source == Authority.HUMAN.value:
                self._claim_human(reason=reason)
            self._phase = RuntimePhase.PAUSED
            self._bump()
            self._emit(EventKind.PAUSED, source=source, payload={"reason": reason})
            return self.snapshot()

    def resume(self, *, source: Authority | str = Authority.HUMAN.value,
               reason: str = "resume", authority_epoch: int | None = None) -> RuntimeSnapshot:
        with self._lock:
            source = _authority_value(source)
            if source in (Authority.AI.value, Authority.AGENT.value) and self._fence_ai(source, authority_epoch) is not None:
                raise PermissionError("stale AI authority epoch")
            if source in (Authority.AI.value, Authority.AGENT.value) and self._authority is Authority.HUMAN:
                raise PermissionError("human authority is active")
            self._phase = RuntimePhase.RUNNING if self._authority is Authority.AI else RuntimePhase.HUMAN_ACTIVE
            self._bump()
            self._emit(EventKind.RESUMED, source=source, payload={"reason": reason})
            return self.snapshot()

    def stop(self, *, source: Authority | str = Authority.HUMAN.value,
             reason: str = "stop", authority_epoch: int | None = None) -> RuntimeSnapshot:
        with self._lock:
            source = _authority_value(source)
            if source in (Authority.AI.value, Authority.AGENT.value) and self._fence_ai(source, authority_epoch) is not None:
                raise PermissionError("stale AI authority epoch")
            if source == Authority.HUMAN.value:
                self._claim_human(reason=reason)
            self._phase = RuntimePhase.STOPPED
            self._bump()
            self._emit(EventKind.STOPPED, source=source, payload={"reason": reason})
            return self.snapshot()

    def terminate(self, *, source: Authority | str = Authority.HUMAN.value,
                  reason: str = "terminate", authority_epoch: int | None = None) -> RuntimeSnapshot:
        with self._lock:
            source = _authority_value(source)
            if source in (Authority.AI.value, Authority.AGENT.value) and self._fence_ai(source, authority_epoch) is not None:
                raise PermissionError("stale AI authority epoch")
            if source == Authority.HUMAN.value:
                self._claim_human(reason=reason)
            self._phase = RuntimePhase.TERMINATED
            self._bump()
            self._emit(EventKind.TERMINATED, source=source, payload={"reason": reason})
            return self.snapshot()
