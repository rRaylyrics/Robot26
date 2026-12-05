"""Reuse model routing decisions for an immutable active run."""
from copy import deepcopy
from threading import Lock
from time import perf_counter_ns, thread_time_ns

from cerebellum_robot.action_catalog import same_connection


class ConnectionResolver:
    def __init__(self, active_source, select):
        self._active_source = active_source
        self._select = select
        self._lock = Lock()
        self._source = None
        self._options = None
        self._choices = {}

    def __call__(self, group, option, registry):
        started = perf_counter_ns()
        cpu_started = thread_time_ns()
        source = self._active_source()
        timing = {"source_lookup_ms": (perf_counter_ns() - started) / 1e6}
        requested = option["id"]
        if source is None:
            # Interactive/read-only requests follow the current selection and
            # discovery state every time. Only a frozen task can reuse a decision.
            with self._lock:
                self._source = self._options = None
                self._choices.clear()
            compatibility_started = perf_counter_ns()
            selected = self._select(None, requested, registry=registry)
            timing.update(cache="live",
                          compatibility_ms=(perf_counter_ns() - compatibility_started) / 1e6)
        else:
            lookup_started = perf_counter_ns()
            options = registry["options"]
            with self._lock:
                if self._source is not source or self._options != options:
                    self._source = source
                    self._options = deepcopy(options)
                    self._choices.clear()
                timing["cache_lookup_ms"] = (perf_counter_ns() - lookup_started) / 1e6
                if requested in self._choices:
                    selected = self._choices[requested]
                    timing["cache"] = "hit"
                else:
                    copy_started = perf_counter_ns()
                    profile = source.profile_copy()
                    compatibility_started = perf_counter_ns()
                    selected = self._select(source.machine_id, requested, profile=profile,
                                            registry=registry)
                    timing.update(cache="miss",
                                  profile_copy_ms=(compatibility_started - copy_started) / 1e6,
                                  compatibility_ms=(perf_counter_ns() - compatibility_started) / 1e6)
                    if len(self._choices) >= 32:
                        self._choices.pop(next(iter(self._choices)))
                    self._choices[requested] = selected
        selected_variant = selected if isinstance(selected, dict) else next(
            (v for v in group["variants"] if v["id"] == selected), None)
        resolved = selected_variant if selected_variant and same_connection(option, selected_variant) else option
        timing["cpu_ms"] = (thread_time_ns() - cpu_started) / 1e6
        return resolved, timing
