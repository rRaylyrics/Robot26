"""Deterministic tests for the timestamp-aware camera cache."""

from __future__ import annotations

import sys
import time
from pathlib import Path


RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

from camera_hub import CameraCache  # noqa: E402


def _push(
    cache: CameraCache,
    name: str,
    timestamp_unix_ms: int,
    *,
    received_monotonic: float | None = None,
) -> None:
    cache.push(
        name,
        data=f"{name}-{timestamp_unix_ms}".encode(),
        format="jpeg" if name != "depth" else "16UC1; compressedDepth png",
        frame_id=f"{name}_frame",
        timestamp_unix_ms=timestamp_unix_ms,
        received_monotonic=received_monotonic,
    )


def main() -> None:
    cache = CameraCache(
        max_age_s=0.5,
        rgb_sync_tolerance_ms=40,
        depth_sync_tolerance_ms=80,
    )
    now = time.monotonic()
    _push(cache, "camera_front", 1_000, received_monotonic=now)
    _push(cache, "camera_left", 1_012, received_monotonic=now)
    _push(cache, "camera_right", 990, received_monotonic=now)
    _push(cache, "depth", 1_055, received_monotonic=now)

    full = cache.snapshot(include_depth=True, timeout_s=0.0)
    assert list(full) == [
        "camera_front",
        "camera_left",
        "camera_right",
        "depth",
    ]
    assert full["camera_left"].timestamp_unix_ms == 1_012
    assert full["depth"].timestamp_unix_ms == 1_055

    _push(cache, "camera_front", 2_000)
    _push(cache, "camera_left", 2_010)
    _push(cache, "camera_right", 1_990)
    _push(cache, "depth", 2_030)
    newest = cache.snapshot(include_depth=True, timeout_s=0.0)
    assert newest["camera_front"].timestamp_unix_ms == 2_000
    assert newest["camera_left"].sequence == 2

    rgb_only = CameraCache(max_age_s=0.5)
    for name, stamp in (
        ("camera_front", 3_000),
        ("camera_left", 3_005),
        ("camera_right", 2_995),
    ):
        _push(rgb_only, name, stamp)
    assert set(rgb_only.snapshot(include_depth=False, timeout_s=0.0)) == {
        "camera_front",
        "camera_left",
        "camera_right",
    }

    unsynchronized = CameraCache(
        max_age_s=0.5,
        rgb_sync_tolerance_ms=5,
    )
    _push(unsynchronized, "camera_front", 4_000)
    _push(unsynchronized, "camera_left", 4_020)
    _push(unsynchronized, "camera_right", 4_000)
    try:
        unsynchronized.snapshot(include_depth=False, timeout_s=0.0)
        raise AssertionError("unsynchronized camera snapshot unexpectedly worked")
    except TimeoutError as exc:
        assert "camera_left" in str(exc)

    stale = CameraCache(max_age_s=0.05)
    old = time.monotonic() - 1.0
    for name in ("camera_front", "camera_left", "camera_right"):
        _push(stale, name, 5_000, received_monotonic=old)
    try:
        stale.snapshot(include_depth=False, timeout_s=0.0)
        raise AssertionError("stale camera snapshot unexpectedly worked")
    except TimeoutError as exc:
        assert "age:" in str(exc)

    failed = CameraCache()
    failed.fail("executor stopped")
    try:
        failed.snapshot(include_depth=False, timeout_s=0.0)
        raise AssertionError("failed camera cache unexpectedly worked")
    except RuntimeError as exc:
        assert "executor stopped" in str(exc)

    status = cache.status()
    assert status["healthy"]
    assert status["streams"]["camera_front"]["sequence"] == 2
    cache.close()

    print("camera hub cache tests passed")


if __name__ == "__main__":
    main()
