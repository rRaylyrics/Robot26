"""Optional measured body channels (head / lift / odometry).

The RTC handoff work also wired three optional, read-only body topics into the
same ROS2 state reader.  ``BodyStateCache`` keeps their latest samples separate
from the eight mandatory arm topics: missing or stale body data must never delay
or invalidate arm state, it only surfaces in ``RobotStateData.body`` when the
operator configured body topics.

This module is intentionally dependency-light (no ROS imports at module level)
so offline tests can import :mod:`backend.core` on machines without ROS2.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Mapping


def _stamp_ms(message: Any) -> tuple[int, str]:
    header = getattr(message, "header", None)
    stamp = getattr(header, "stamp", None)
    if stamp is not None:
        sec = int(getattr(stamp, "sec", 0) or 0)
        nanosec = int(getattr(stamp, "nanosec", 0) or 0)
        if sec > 0:
            return sec * 1000 + nanosec // 1_000_000, "header"
    return int(time.time() * 1000), "read"


def _positions(message: Any) -> list[float]:
    values = getattr(message, "position", None)
    if values is None:
        return []
    result: list[float] = []
    for value in values:
        try:
            result.append(float(value))
        except (TypeError, ValueError):
            return []
    return result


class BodyStateCache:
    """Latest values for the optional body topics, with a freshness deadline."""

    def __init__(self, *, max_age_s: float = 1.0,
                 configured: Mapping[str, str] | None = None) -> None:
        self._max_age_s = max(0.0, float(max_age_s or 0.0))
        self._configured = dict(configured or {})
        self._lock = threading.Lock()
        self._values: dict[str, list[float]] = {}
        self._stamps: dict[str, int] = {}
        self._sources: dict[str, str] = {}
        self._errors: dict[str, str] = {}

    def update(self, kind: str, message: Any) -> None:
        """Store one sample; never raises into the ROS callback thread."""
        try:
            key = str(kind)
            if key == "odom" or key.endswith("odom"):
                twist = getattr(getattr(message, "twist", None), "twist", None)
                if twist is None:
                    return
                values = [
                    float(getattr(twist.linear, "x", 0.0)),
                    float(getattr(twist.linear, "y", 0.0)),
                    float(getattr(twist.angular, "z", 0.0)),
                ]
            else:
                values = _positions(message)
            stamp, source = _stamp_ms(message)
            with self._lock:
                self._values[key] = values
                self._stamps[key] = stamp
                self._sources[key] = source
                self._errors.pop(key, None)
        except Exception:  # noqa: BLE001 - optional diagnostics only
            return

    def unavailable(self, key: str, reason: str) -> None:
        with self._lock:
            self._errors[str(key)] = str(reason)

    @staticmethod
    def _vector(values: list[float], width: int) -> list[float]:
        if len(values) < width:
            return []
        return list(values[:width])

    def snapshot(self) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        with self._lock:
            values = {key: list(item) for key, item in self._values.items()}
            stamps = dict(self._stamps)
            sources = dict(self._sources)
            errors = dict(self._errors)
        head_values = []
        for key in ("head", "head_joint", "head_pos"):
            if key in values:
                head_values = self._vector(values[key], 2)
                break
        lift_values = []
        for key in ("lift", "lift_joint", "lift_pos"):
            if key in values:
                lift_values = self._vector(values[key], 1)
                break
        velocity = []
        for key in ("odom", "odometry", "velocity"):
            if key in values:
                velocity = self._vector(values[key], 3)
                break
        missing = []
        if not head_values:
            missing.append("head")
        if not lift_values:
            missing.append("lift")
        if not velocity:
            missing.append("velocity")
        stamps_used = [stamps[key] for key in values if stamps.get(key)]
        stamp = min(stamps_used) if stamps_used else 0
        source = "header" if stamps_used and all(
            sources.get(key) == "header" for key in values if stamps.get(key)) else (
                "read" if stamps_used else "")
        expires = now_ms + int(self._max_age_s * 1000.0)
        if stamp and self._max_age_s > 0:
            expires = min(expires, stamp + int(self._max_age_s * 1000.0))
        error = ""
        if errors:
            error = "; ".join(f"{key}: {reason}" for key, reason in sorted(errors.items()))
        elif missing:
            error = "body channels unavailable: " + ", ".join(missing)
        elif stamps_used and min(stamps_used) + int(self._max_age_s * 1000.0) < now_ms:
            error = "body observation stale"
        return {
            "head_pos": head_values,
            "lift": lift_values,
            "velocity_decomposed": velocity,
            "timestamp_unix_ms": stamp,
            "timestamp_source": source,
            "error": error,
            "expires_at_unix_ms": expires if stamps_used else 0,
        }
