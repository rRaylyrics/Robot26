#!/usr/bin/env python3
"""Minimal shadow-watcher evaluator: read-only System0 state -> evidence summary.

Input is a bounded JSON document on stdin (no device handle, no command path).
Output is a bounded JSON document on stdout.  The service, not this child,
owns the observed timestamp, run id and source label.
"""
from __future__ import annotations

import json
import sys


def main() -> int:
    try:
        request = json.load(sys.stdin)
    except (ValueError, OSError) as exc:
        print(json.dumps({"schema": 1, "ok": False,
                          "error": f"invalid input: {type(exc).__name__}"}))
        return 0
    if not isinstance(request, dict) or request.get("schema") != 1:
        print(json.dumps({"schema": 1, "ok": False,
                          "error": "unsupported input schema"}))
        return 0
    state = request.get("state")
    if not isinstance(state, dict):
        print(json.dumps({"schema": 1, "ok": False, "error": "missing state"}))
        return 0
    try:
        observed = int(request.get("observed_at_ms") or 0)
        state_ts = int(state.get("timestamp_unix_ms") or 0)
    except (TypeError, ValueError):
        print(json.dumps({"schema": 1, "ok": False, "error": "invalid timestamps"}))
        return 0
    if observed <= 0 or state_ts <= 0:
        print(json.dumps({"schema": 1, "ok": False, "error": "missing fresh state"}))
        return 0
    age_ms = max(0, observed - state_ts)
    left, right = int(state.get("left_joints") or 0), int(state.get("right_joints") or 0)
    if left <= 0 and right <= 0:
        print(json.dumps({"schema": 1, "ok": False,
                          "error": "no arm state in System0 sample"}))
        return 0
    summary = (
        f"System0 状态新鲜（{age_ms} ms）· "
        f"{'忙碌' if state.get('busy') else '空闲'} · "
        f"左 {left} 关节 / 右 {right} 关节"
    )
    print(json.dumps({"schema": 1, "ok": True, "summary": summary},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
