# -*- coding: utf-8 -*-
"""Declarative, host-validated launch variants.

A trusted variant package never receives the host's ``WatcherLaunchContext``
(which carries sentinels, run paths, device addresses and per-run VLM keys) and
never supplies executable code.  It declares a :class:`DelegatedProvider`: the
existing built-in runner to delegate to plus a small closed set of safe
behaviour overrides.  The host validates keys, types and ranges here, then
builds the effective context and renders argv through the built-in adapter.

This keeps the security boundary identical to a run with no variant:

* no new path, file, environment, permission or credential field is settable;
* no arbitrary command/argv/script is accepted;
* the runner identity is still one of the shipped providers;
* the host still owns admission, sentinels, locks, stop and process lifecycle;
* host safety fields are never delegated.  Stop enforcement, motion/home
  judging, judge states, confirmation thresholds, mode and device bindings all
  come from the admitted run context.  A declaration that names any of them is
  rejected with a value-free diagnostic instead of being applied.

Only non-write-permission tuning is delegated for a watcher: the judge cadence
(``judge_interval_s``).  Monitor declarations may also tune monitor cadence and
presentation (window/layout/details/etc.); they remain observation-only.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from . import BUILTIN_PROVIDER_CATALOG, LaunchProvider

MONITOR_LAYOUTS = frozenset({"grid", "panels"})

#: Fields the admitted run owns.  A delegated declaration may never change
#: them, even to the value the host already chose: a package must not be able
#: to downgrade stop/judge/confirmation behaviour behind the host's back.
_HOST_SAFETY_FIELDS = frozenset({
    "watcher_states",
    "enforce_stop",
    "thinking",
    "thinking_judge",
    "motion_judge_enabled",
    "motion_judge_timeout_s",
    "home_judge_enabled",
    "home_judge_tolerance_deg",
    "home_judge_settle_s",
    "home_judge_pos_tol_m",
    "eff_link_confirm_n",
    "eff_link_confirm_window",
    "eff_human_confirm_n",
    "mistake_confirm_n",
    "correction_cycles",
    "max_corrections_per_step",
    # Mode / device bindings are selected by the host, not by a package.
    "watcher_scheme",
    "watcher_type",
    "execution_scheme",
    "motion_addr",
})

#: Which legacy wire facet each built-in watcher head expects.  A variant that
#: delegates to a *different* head must not smuggle the old head's type through.
_WATCHER_TYPES = {
    "link": "vlm",
    "rules": "rules",
    "human": "human",
}

_MONITOR_PARAM_KEYS = frozenset({
    "interval_s", "window_s", "layout", "details", "report_level",
    "alert_level", "alert_cooldown_s", "history_continuity", "thinking",
    "thinking_mid", "thinking_long", "watch_rules", "mid_frames",
})


class VariantError(ValueError):
    """A variant declaration that the host refuses to execute."""


@dataclass(frozen=True)
class DelegatedProvider:
    """A trusted declaration: delegate ``kind/id`` to an existing runner.

    ``overrides`` uses a closed allowlist (see :func:`delegated_launch_provider`).
    It is data only; the host validates it and calls the shipped builder.  Host
    safety fields are never accepted, even when the value matches the host's.
    """

    kind: str
    id: str
    base: str
    overrides: Mapping[str, Any] = field(default_factory=dict)
    source: str = "variant"


def _number(value, label: str, low: float, high: float, *,
            integer: bool = False):
    if isinstance(value, bool):
        raise VariantError(f"{label} must be a number")
    if integer:
        if type(value) is not int:
            raise VariantError(f"{label} must be an integer")
    elif not isinstance(value, (int, float)):
        raise VariantError(f"{label} must be a number")
    number = float(value)
    if number != number or not (low <= number <= high):
        raise VariantError(f"{label} must be in [{low:g}, {high:g}]")
    return int(number) if integer else number


def _boolean(value, label: str, *, optional: bool = False):
    if optional and value is None:
        return None
    if type(value) is not bool:
        raise VariantError(f"{label} must be a boolean")
    return value


def _key_label(key) -> str:
    """A short, value-free label safe to include in diagnostics."""
    try:
        raw = str(key)
    except Exception:  # noqa: BLE001 - diagnostics are best effort
        return "<unprintable key>"
    label = "".join(ch for ch in raw if ch.isalnum() or ch in "_.-")[:64]
    return label or "<unnamed key>"


def _normalize_watcher_overrides(overrides: Mapping[str, Any]) -> dict:
    clean: dict[str, Any] = {}
    for key, value in overrides.items():
        if key == "judge_interval_s":
            clean[key] = _number(value, key, 0.1, 10.0)
        elif key in _HOST_SAFETY_FIELDS:
            # Never echo the declared value: it can be a path, secret or
            # another package's data.  The key name alone is actionable.
            raise VariantError(
                "host safety field " + repr(_key_label(key))
                + " cannot be overridden by a delegated provider")
        else:
            raise VariantError(
                f"unsupported watcher override {_key_label(key)!r}")
    return clean


def _normalize_monitor_params(raw: Mapping[str, Any]) -> dict:
    clean: dict[str, Any] = {}
    for key, value in raw.items():
        if key in ("interval_s", "window_s", "alert_cooldown_s"):
            clean[key] = _number(value, "monitor_params." + key, 1.0, 3600.0)
        elif key == "mid_frames":
            clean[key] = _number(
                value, "monitor_params.mid_frames", 1, 3600, integer=True)
        elif key == "layout":
            layout = str(value or "").strip().lower()
            if layout not in MONITOR_LAYOUTS:
                raise VariantError(
                    "monitor_params.layout must be grid or panels")
            clean[key] = layout
        elif key in ("details",):
            clean[key] = _number(
                value, "monitor_params." + key, 1, 12, integer=True)
        elif key in ("report_level", "alert_level"):
            clean[key] = _number(
                value, "monitor_params." + key, 1, 5, integer=True)
        elif key in ("history_continuity", "thinking", "thinking_mid",
                     "thinking_long"):
            clean[key] = _boolean(value, "monitor_params." + key)
        elif key == "watch_rules":
            text = str(value or "")
            if len(text) > 500:
                raise VariantError(
                    "monitor_params.watch_rules is too long (max 500)")
            clean[key] = text
        else:
            raise VariantError(
                f"unsupported monitor_params key {_key_label(key)!r}")
    return clean


def _normalize_monitor_overrides(overrides: Mapping[str, Any]):
    mid_term_s = None
    long_term_midterms = None
    params = None
    for key, value in overrides.items():
        if key == "mid_term_s":
            mid_term_s = _number(value, key, 1.0, 3600.0)
        elif key == "long_term_midterms":
            long_term_midterms = _number(value, key, 1, 20, integer=True)
        elif key == "monitor_params":
            if not isinstance(value, Mapping):
                raise VariantError("monitor_params must be an object")
            params = _normalize_monitor_params(value)
        else:
            raise VariantError(
                f"unsupported monitor override {_key_label(key)!r}")
    return mid_term_s, long_term_midterms, params


def delegated_launch_provider(declaration: DelegatedProvider) -> LaunchProvider:
    """Validate a declaration and bind it to the shipped runner."""
    if not isinstance(declaration, DelegatedProvider):
        raise VariantError("variant is not a DelegatedProvider")
    kind = str(declaration.kind or "").strip().lower()
    provider_id = str(declaration.id or "").strip().lower()
    base = str(declaration.base or "").strip().lower()
    if kind not in ("watcher", "monitor"):
        raise VariantError(f"unsupported variant kind {kind!r}")
    if not provider_id:
        raise VariantError("variant id must not be empty")
    if base not in BUILTIN_PROVIDER_CATALOG[kind]:
        raise VariantError(
            f"unknown {kind} base provider {base!r}")
    if base in ("agent", "none"):
        raise VariantError(
            "a variant cannot wrap a no-process base provider")
    overrides = declaration.overrides or {}
    if not isinstance(overrides, Mapping):
        raise VariantError("variant overrides must be an object")

    if kind == "watcher":
        clean = _normalize_watcher_overrides(overrides)
        expected_type = _WATCHER_TYPES.get(base)

        def target(context):
            effective = replace(context, **clean)
            if str(getattr(context, "watcher_scheme", "") or "") != base:
                effective = replace(effective, watcher_scheme=base)
            if expected_type and getattr(context, "watcher_type", None) != expected_type:
                effective = replace(effective, watcher_type=expected_type)
            return BUILTIN_PROVIDER_CATALOG[kind][base].target(effective)
    else:
        mid_term_s, long_term_midterms, params = _normalize_monitor_overrides(
            overrides)

        def target(context):
            changes = {}
            if mid_term_s is not None:
                changes["mid_term_s"] = mid_term_s
            if long_term_midterms is not None:
                changes["long_term_midterms"] = long_term_midterms
            if params is not None:
                merged = dict(getattr(context, "monitor_params", {}) or {})
                merged.update(params)
                changes["monitor_params"] = merged
            effective = replace(context, **changes) if changes else context
            return BUILTIN_PROVIDER_CATALOG[kind][base].target(effective)

    return LaunchProvider(kind=kind, id=provider_id, target=target,
                          source=str(declaration.source or "variant"))


__all__ = [
    "DelegatedProvider", "VariantError", "delegated_launch_provider",
]
