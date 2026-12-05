"""Canonical human-watcher interaction primitives.

The platform has two input surfaces (the browser and the physical joystick) and
two modes (normal judgment and an input dialog).  This module deliberately
contains no HTTP or filesystem code: callers use the same mapping and streak
rules regardless of where an action originated.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Mapping


HUMAN_STREAK_WINDOW_S = 1.0
NORMAL_ACTIONS = ("complete", "error", "mistake")

# 「覆盖理由必填」矩阵四行（完成/失败/纠偏/接管）的服务端缺省。矩阵统一后
# 四行共用同一语义：关 = 不弹窗、按空理由/空指令直接生效；开 = 弹窗且非空
# 必填。纠偏是唯一缺省 true 的行（弹窗收集的是下发给模型的指令，历史上恒
# 必填）。缺省只在这里与 param_registry 声明——store 不写死入库。
REASON_DEFAULTS = {
    "takeover": False,
    "error": False,
    "complete": False,
    "correction": True,
}


def reason_required(snapshot: Mapping[str, Any] | None, category: str) -> bool:
    """Read one row of the reason-required matrix from a /snapshot-style dict.

    Accepts either the effective-run form (``active_<category>_reason_required``)
    or the raw settings form (``<category>_reason_required``); both land as
    booleans when the platform writes them.  Unknown keys or absent values fall
    back to REASON_DEFAULTS so legacy snapshots (pre-matrix runs) resolve the
    same way a fresh run would.
    """
    key = str(category or "").strip().lower()
    if key not in REASON_DEFAULTS:
        return False
    for name in (f"active_{key}_reason_required", f"{key}_reason_required"):
        value = (snapshot or {}).get(name) if isinstance(snapshot, Mapping) else None
        if isinstance(value, bool):
            return value
    return REASON_DEFAULTS[key]


@dataclass(frozen=True)
class StreakResult:
    action: str
    scope: tuple[Any, ...]
    streak: int
    need: int
    confirmed: bool
    expires_at: float
    reset: bool


def target_scope(step: Any = None, correction_episode: Any = None,
                 target: str = "base") -> tuple[Any, ...]:
    """Return the stable identity used to keep clicks from crossing targets."""
    return (str(target or "base"), step, correction_episode)


def next_streak(previous: Mapping[str, Any] | None, action: str,
                scope: tuple[Any, ...], need: int, *, now: float | None = None,
                window_s: float = HUMAN_STREAK_WINDOW_S) -> StreakResult:
    """Advance a persisted streak, resetting on direction/target/timeout.

    ``previous`` is the last JSON drop written by a caller.  Keeping this
    function pure makes the browser/API/physical-button paths agree exactly and
    makes timeout tests deterministic.
    """
    now = time.time() if now is None else float(now)
    action = str(action or "").strip().lower()
    need = max(1, int(need or 1))
    prior_at = previous.get("at") if isinstance(previous, Mapping) else None
    try:
        prior_at = float(prior_at)
    except (TypeError, ValueError):
        prior_at = None
    prior_scope = tuple(previous.get("scope") or ()) if isinstance(previous, Mapping) else ()
    prior_action = str(previous.get("action") or previous.get("verdict") or "").strip().lower() \
        if isinstance(previous, Mapping) else ""
    try:
        prior_streak = max(0, int(previous.get("streak") or 0)) if isinstance(previous, Mapping) else 0
    except (TypeError, ValueError):
        prior_streak = 0
    same = (prior_action == action and prior_scope == tuple(scope)
            and prior_at is not None and now - prior_at <= max(0.0, float(window_s)))
    streak = prior_streak + 1 if same else 1
    return StreakResult(
        action=action,
        scope=tuple(scope),
        streak=streak,
        need=need,
        confirmed=streak >= need,
        expires_at=now + max(0.0, float(window_s)),
        reset=not same and prior_streak > 0,
    )


def normal_button_map(complete_field: str = "sw2", error_field: str = "sw1",
                      mistake_field: str = "sw3") -> dict[str, str]:
    """Map physical fields to semantic actions when no dialog is visible."""
    return {
        str(complete_field or "").strip(): "complete",
        str(error_field or "").strip(): "error",
        str(mistake_field or "").strip(): "mistake",
    }


def dialog_button_map(confirm_field: str = "sw2",
                      cancel_field: str = "sw1") -> dict[str, str]:
    """Map physical fields to dialog-local actions only."""
    return {
        str(confirm_field or "").strip(): "confirm",
        str(cancel_field or "").strip(): "cancel",
    }


def action_for_button(field: str, *, dialog_open: bool,
                      normal: Mapping[str, str],
                      dialog: Mapping[str, str]) -> str | None:
    """Resolve exactly one action; dialog mode never falls through to normal."""
    table = dialog if dialog_open else normal
    return table.get(str(field or "").strip())


def joystick_dialog_swallows(modal_open, modal_kind=None) -> bool:
    """True when the open modal owns ALL joystick input (dialog map only).

    Unified semantics: every modal — 纠偏 / 失败原因 / 完成原因 / 接管理由
    (takeover modal) — swallows the normal map, the physical takeover key, and
    the replay axis while open; only SW2=confirm / SW1=cancel reach the
    platform.  ``modal_kind`` is accepted (not yet discriminated) so callers
    read uniformly; the replay axis only acts in the replay phase and the
    takeover modal opens in the requested phase, so swallowing it is a no-op.
    Browser/keyboard paths are unaffected.
    """
    return bool(modal_open)

