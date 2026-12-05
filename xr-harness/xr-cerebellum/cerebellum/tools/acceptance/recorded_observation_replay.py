#!/usr/bin/env python3
"""Decode existing MP4 + sample metadata into Watcher-style snapshots.

This is OFFLINE evaluation only. It never calls System0, motion or live state.
Timestamps and IDs are preserved separately per camera; no pretend synchronized
capture is inferred from shared pts/frame sequence. Missing media fails closed.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
from bisect import bisect_left

CAMERAS = ("front", "left", "right")


def decode_jpeg(package: Path, camera: str, at_relative_s: float,
                *, ffmpeg="ffmpeg", timeout=15) -> str:
    if camera not in CAMERAS:
        raise ValueError(f"unknown camera {camera!r}")
    if not 0 <= at_relative_s < 24 * 3600:
        raise ValueError("invalid relative playback time")
    file = package / f"{camera}.mp4"
    command = [ffmpeg, "-v", "error", "-ss", str(at_relative_s), "-i",
               str(file), "-frames:v", "1", "-f", "image2pipe",
               "-vcodec", "mjpeg", "-q:v", "2", "-"]
    blob = subprocess.check_output(command, stdin=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=timeout)
    if not blob or blob[:2] != b"\xff\xd8":
        raise RuntimeError(f"unable to decode {camera} at relative {at_relative_s}")
    return base64.b64encode(blob).decode("ascii")


def nested_samples(package: Path):
    rows = []
    for path in sorted((package / "frames").glob("sample-*/sample.json")):
        row = json.loads(path.read_text(encoding="utf-8"))
        images = row.get("images") or {}
        if not all(f"camera_{cam}" in images for cam in CAMERAS):
            continue
        timestamp = row.get("timestamp_unix_ms")
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            rows.append((float(timestamp) / 1000.0, row))
    rows.sort(key=lambda item: item[0])
    return rows


def start_epoch(package: Path) -> float:
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    return float(manifest["started_at_unix_ms"]) / 1000.0


def snapshot_at(package: Path, relative_s: float, *, samples, epoch=0,
                observation_id=None, ffmpeg="ffmpeg") -> dict:
    if not samples:
        raise ValueError("no complete camera/state samples")
    target = epoch + relative_s
    timestamps = [row[0] for row in samples]
    index = min(bisect_left(timestamps, target), len(samples) - 1)
    if index and abs(samples[index - 1][0] - target) < abs(samples[index][0] - target):
        index -= 1
    _, record = samples[index]
    source = record["images"]
    metadata = {camera: source[f"camera_{camera}"] for camera in CAMERAS}
    snapshot = {
        "ts": metadata["front"]["timestamp_unix_ms"] / 1000,
        "ts_source": metadata["front"].get("timestamp_source") or "unknown",
        "observation_id": observation_id or f"artifact-{record['task_id']}:{record['sequence']}",
        "state": record.get("state") or {},
        "state_samples": record.get("state_samples") or [],
        "alignment_quality": record.get("alignment", {}).get("quality") or "source_samples",
        "camera_samples": dict(metadata),
        "source_sample_sequence": record.get("sequence"),
        "camera_age_s_estimate": abs(record["timestamp_unix_ms"] / 1000 - target),
    }
    for camera in CAMERAS:
        meta = metadata[camera]
        snapshot[camera] = decode_jpeg(package, camera, relative_s, ffmpeg=ffmpeg)
        snapshot[f"{camera}_frame_id"] = meta.get("frame_id")
        snapshot[f"{camera}_ts_unix_ms"] = meta.get("timestamp_unix_ms")
        snapshot[f"{camera}_ts_source"] = meta.get("timestamp_source")
    return snapshot


def load_window(package: Path, *, since_s: float, until_s: float, fps=1.0, ffmpeg="ffmpeg"):
    if not until_s > since_s >= 0:
        raise ValueError("playback window must be ordered and nonnegative")
    if not 0 < fps <= 4:
        raise ValueError("offline replay sampling is capped at 4Hz for bounded deterministic runs")
    samples = nested_samples(package)
    epoch = start_epoch(package)
    count = max(1, int((until_s - since_s) * fps) + 1)
    frames = []
    for index in range(count):
        offset = min(since_s + index / fps, until_s)
        frames.append(snapshot_at(package, offset, samples=samples, epoch=epoch,
                                  ffmpeg=ffmpeg))
    return frames
