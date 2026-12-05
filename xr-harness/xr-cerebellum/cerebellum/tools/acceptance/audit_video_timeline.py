#!/usr/bin/env python3
"""Read-only audit of recorded camera PTS against declared *and* sample axes.

The recorder writes a VFR MP4 whose frame PTS is derived from the sample
timestamp, optionally compressed by declared record-skip ranges:

  new packages: time_axis="compressed" -> PTS = sample - anchor - skip overlap
  old packages: placement="vfr", no time_axis -> PTS = sample - anchor (wall)
  CFR fallback: placement="index" -> PTS = frame_index / fps

Decoding the MP4 and checking it against the declared axis is necessary but not
sufficient: an index/CFR fallback is perfectly self-consistent while the camera
frames no longer share the sample/state clock. This tool therefore checks two
independent things for every decoded frame:

1. declared axis: decoded PTS == manifest's declared axis (index/vfr);
2. compressed sample timeline: decoded PTS == frame_sample_ms compressed by the
   declared record-skip ranges, regardless of what the manifest declares.

Both must be <= 1ms for overall alignment success. `frame_sample_ms` is the
source sample clock; `frame_time_ms` (camera header) is reported separately and
is never substituted for the sample axis. A high placeholder ratio is flagged
separately because repeated pixels are a recording-quality defect, not evidence
of a correct timeline.

The tool never modifies the package, never connects to a device, and never
rewrites source timestamps. Exit status: 0 only when every camera passes the
frame-count and both timeline checks; 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

EXPECTED_CAMERAS = ("front", "left", "right")
DEFAULT_MAX_ERROR_MS = 1.0
# A high repeat-frame ratio means the camera was missing for much of the run.
# Healthy packages are near 0; run-e72307eec6f4 has right=1462/1847 (79%).
DEFAULT_MAX_PLACEHOLDER_RATIO = 0.10


def _positive_finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _merge_ranges(block):
    ranges = []
    for item in (block or {}).get("ranges") or []:
        if not isinstance(item, dict):
            continue
        start, end = item.get("start_ms"), item.get("end_ms")
        if _positive_finite(start) and _positive_finite(end) and end > start:
            ranges.append((start, end))
    ranges.sort()
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _skip_block(manifest):
    video = manifest.get("video")
    if isinstance(video, dict) and isinstance(video.get("skip"), dict):
        return video["skip"]
    if isinstance(manifest.get("video_skip"), dict):
        return manifest["video_skip"]
    return {}


def _stamp_list(meta, field, frame_count):
    values = meta.get(field)
    if not isinstance(values, list):
        return None, frame_count
    stamps = []
    missing = 0
    for value in values[:frame_count]:
        if _positive_finite(value):
            stamps.append(value)
        else:
            stamps.append(None)
            missing += 1
    if len(stamps) < frame_count:
        missing += frame_count - len(stamps)
        stamps.extend([None] * (frame_count - len(stamps)))
    return stamps, missing


def _source_stamps(meta, frame_count):
    """Return axis stamps plus header-source missing counts; never mutate values.

    `frame_sample_ms` is the recorded video axis. It is never replaced by the
    camera-header timestamps: a missing axis frame must remain uncheckable, not
    silently borrow a different clock and pass.
    """
    header, header_missing = _stamp_list(meta, "frame_time_ms", frame_count)
    axis, axis_missing = _stamp_list(meta, "frame_sample_ms", frame_count)
    if axis is None:
        axis = [None] * frame_count
        axis_missing = frame_count
    if header is None:
        header_missing = frame_count
    return axis, "frame_sample_ms", axis_missing, header_missing


def _axis_name(meta):
    axis = meta.get("time_axis")
    if axis in ("compressed", "wall"):
        return axis
    if meta.get("placement") == "vfr":
        return "wall"
    return "index"


def _expected_pts(stamps, axis, ranges, t0_ms, fps):
    values = []
    if axis == "index":
        rate = float(fps) if _positive_finite(fps) else 0.0
        for index in range(len(stamps)):
            value = (index * 1000.0 / rate) if rate > 0 else None
            values.append(value if value is not None and math.isfinite(value) else None)
        return values
    anchor = t0_ms if _positive_finite(t0_ms) else next(
        (stamp for stamp in stamps if _positive_finite(stamp)), None)
    if anchor is None:
        return [None] * len(stamps)
    for stamp in stamps:
        if not _positive_finite(stamp):
            values.append(None)
            continue
        value = float(stamp) - float(anchor)
        if axis == "compressed":
            value -= sum(max(0.0, min(float(stamp), float(end)) -
                             max(float(anchor), float(start)))
                         for start, end in ranges)
        values.append(value if math.isfinite(value) else None)
    return values


def _decode_pts(path):
    import av
    pts = []
    missing = 0
    stream_frames = None
    with av.open(str(path)) as container:
        streams = list(container.streams.video)
        if not streams:
            raise RuntimeError("no video stream")
        stream = streams[0]
        try:
            stream_frames = int(stream.frames or 0)
        except Exception:  # noqa: BLE001 - metadata only
            stream_frames = 0
        for frame in container.decode(stream):
            if frame.pts is None:
                missing += 1
                pts.append(None)
                continue
            value = float(frame.pts * frame.time_base) * 1000.0
            if not math.isfinite(value):
                missing += 1
                pts.append(None)
            else:
                pts.append(value)
    return pts, missing, stream_frames


def _compare(pts, expected):
    errors = []
    uncheckable = 0
    for actual, expected_pts in zip(pts, expected):
        if actual is None or expected_pts is None:
            uncheckable += 1
            continue
        if not (math.isfinite(actual) and math.isfinite(expected_pts)):
            uncheckable += 1
            continue
        error = abs(actual - expected_pts)
        if math.isfinite(error):
            errors.append(error)
        else:
            uncheckable += 1
    return errors, uncheckable


def audit(package_dir, max_error_ms=DEFAULT_MAX_ERROR_MS,
          max_placeholder_ratio=DEFAULT_MAX_PLACEHOLDER_RATIO):
    if (not isinstance(max_error_ms, (int, float)) or isinstance(max_error_ms, bool)
            or not math.isfinite(max_error_ms) or max_error_ms <= 0):
        raise ValueError("max_error_ms must be a positive finite number")
    if (not isinstance(max_placeholder_ratio, (int, float))
            or isinstance(max_placeholder_ratio, bool)
            or not math.isfinite(max_placeholder_ratio)
            or max_placeholder_ratio < 0):
        raise ValueError("max_placeholder_ratio must be a finite non-negative number")
    max_error_ms = float(max_error_ms)
    max_placeholder_ratio = float(max_placeholder_ratio)
    package_dir = Path(package_dir)
    manifest_path = package_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    videos = manifest.get("videos")
    if not isinstance(videos, dict):
        raise ValueError("manifest.videos is missing")
    skip = _skip_block(manifest)
    ranges = _merge_ranges(skip)
    result = {
        "schema": "cerebellum-video-timeline-audit-v2",
        "package": str(package_dir),
        "standard_max_error_ms": max_error_ms,
        "max_placeholder_ratio": max_placeholder_ratio,
        "skip_ranges": [{"start_ms": start, "end_ms": end}
                        for start, end in ranges],
        "cameras": {},
        "missing_cameras": [camera for camera in EXPECTED_CAMERAS
                            if not isinstance(videos.get(camera), dict)],
        "placeholder_flagged": [],
        "ok": True,
        "warnings": [],
    }
    if result["missing_cameras"]:
        result["ok"] = False
        result["warnings"].append(
            "missing camera video(s): " + ", ".join(result["missing_cameras"]))
    names = list(EXPECTED_CAMERAS) + sorted(
        name for name in videos if name not in EXPECTED_CAMERAS)
    for camera in names:
        meta = videos.get(camera)
        if not isinstance(meta, dict):
            continue
        path = package_dir / str(meta.get("url_name") or (camera + ".mp4"))
        manifest_frames = int(meta.get("frames") or 0)
        entry = {
            "time_axis": _axis_name(meta),
            "placement": meta.get("placement"),
            "manifest_frames": manifest_frames,
            "decoded_frames": 0,
            "placeholder_frames": int(meta.get("placeholder_frames") or 0),
            "placeholder_ratio": None,
            "placeholder_flagged": False,
            "source_missing_frames": 0,
            "axis_stamp_missing_frames": 0,
            "source_stamp_field": "frame_time_ms",
            "axis_stamp_field": None,
            "invalid_timeline_meta": [],
            # Declared-axis check (kept for compatibility with v1 field names).
            "max_pts_error_ms": None,
            "mean_pts_error_ms": None,
            "declared_axis_ok": False,
            # Independent sample-clock check: decoded PTS vs compressed
            # frame_sample_ms, no matter what the manifest declares.
            "sample_timeline_axis": "compressed_sample",
            "sample_timeline_max_error_ms": None,
            "sample_timeline_mean_error_ms": None,
            "sample_timeline_uncheckable_frames": 0,
            "sample_timeline_ok": False,
            # Diagnostic only: wall-clock sample axis. For a correctly
            # compressed VFR package this necessarily differs by the skip
            # duration; for an index/CFR fallback it exposes the UI drift
            # (run-e72307eec6f4: 39339ms).
            "wall_sample_timeline_max_error_ms": None,
            "wall_sample_timeline_mean_error_ms": None,
            "missing_pts_frames": 0,
            "uncheckable_frames": 0,
            "ok": False,
        }
        try:
            pts, missing_pts, stream_frames = _decode_pts(path)
            stamps, axis_field, axis_missing, header_missing = _source_stamps(
                meta, len(pts) or manifest_frames)
            invalid_meta = []
            t0_ms = meta.get("t0_unix_ms")
            if t0_ms is not None and not _positive_finite(t0_ms):
                invalid_meta.append("t0_unix_ms")
            if entry["time_axis"] == "index" and not _positive_finite(meta.get("fps")):
                invalid_meta.append("fps")
            expected_declared = _expected_pts(
                stamps, entry["time_axis"], ranges, t0_ms, meta.get("fps"))
            expected_sample = _expected_pts(
                stamps, "compressed", ranges, t0_ms, meta.get("fps"))
            expected_wall = _expected_pts(
                stamps, "wall", ranges, t0_ms, meta.get("fps"))
            errors, uncheckable = _compare(pts, expected_declared)
            sample_errors, sample_uncheckable = _compare(pts, expected_sample)
            wall_errors, _wall_uncheckable = _compare(pts, expected_wall)
            max_error = max(errors) if errors else None
            mean_error = (sum(errors) / len(errors)) if errors else None
            sample_max = max(sample_errors) if sample_errors else None
            sample_mean = (sum(sample_errors) / len(sample_errors)
                           if sample_errors else None)
            wall_max = max(wall_errors) if wall_errors else None
            wall_mean = (sum(wall_errors) / len(wall_errors)
                         if wall_errors else None)
            entry.update({
                "decoded_frames": len(pts),
                "stream_frames": stream_frames,
                "source_missing_frames": header_missing,
                "axis_stamp_missing_frames": axis_missing,
                "axis_stamp_field": axis_field,
                "invalid_timeline_meta": invalid_meta,
                "missing_pts_frames": missing_pts,
                "max_pts_error_ms": max_error,
                "mean_pts_error_ms": mean_error,
                "uncheckable_frames": uncheckable,
                "sample_timeline_max_error_ms": sample_max,
                "sample_timeline_mean_error_ms": sample_mean,
                "sample_timeline_uncheckable_frames": sample_uncheckable,
                "wall_sample_timeline_max_error_ms": wall_max,
                "wall_sample_timeline_mean_error_ms": wall_mean,
            })
            entry["declared_axis_ok"] = bool(
                errors
                and len(pts) == manifest_frames
                and len(errors) == len(pts)
                and uncheckable == 0
                and not missing_pts
                and not invalid_meta
                and max_error is not None
                and math.isfinite(max_error)
                and max_error <= max_error_ms)
            # Independent check must cover every decoded frame; otherwise a
            # missing source timestamp could hide an alignment failure.
            entry["sample_timeline_ok"] = bool(
                sample_errors
                and len(pts) == manifest_frames
                and len(sample_errors) == len(pts)
                and sample_uncheckable == 0
                and not missing_pts
                and sample_max is not None
                and math.isfinite(sample_max)
                and sample_max <= max_error_ms)
            entry["ok"] = bool(entry["declared_axis_ok"]
                               and entry["sample_timeline_ok"])
            frames_for_ratio = manifest_frames or len(pts)
            if frames_for_ratio > 0:
                entry["placeholder_ratio"] = (
                    entry["placeholder_frames"] / float(frames_for_ratio))
                entry["placeholder_flagged"] = bool(
                    entry["placeholder_ratio"] > max_placeholder_ratio)
            if entry["source_missing_frames"]:
                result["warnings"].append(
                    f"{camera}: {entry['source_missing_frames']} frame(s) lack a "
                    "camera-header source timestamp; PTS axis still checked")
            if entry["axis_stamp_missing_frames"]:
                result["warnings"].append(
                    f"{camera}: {entry['axis_stamp_missing_frames']} frame(s) lack the "
                    f"axis timestamp ({axis_field})")
            if invalid_meta:
                result["warnings"].append(
                    f"{camera}: invalid timeline metadata: {', '.join(invalid_meta)}")
            if not entry["declared_axis_ok"]:
                result["warnings"].append(
                    f"{camera}: declared axis ({entry['time_axis']}) mismatch "
                    f"(max={entry['max_pts_error_ms']}ms, "
                    f"uncheckable={entry['uncheckable_frames']})")
            if not entry["sample_timeline_ok"]:
                result["warnings"].append(
                    f"{camera}: compressed sample timeline mismatch "
                    f"(max={entry['sample_timeline_max_error_ms']}ms, "
                    f"uncheckable={entry['sample_timeline_uncheckable_frames']})")
            if entry["placeholder_flagged"]:
                result["placeholder_flagged"].append(camera)
                result["warnings"].append(
                    f"{camera}: placeholder ratio "
                    f"{entry['placeholder_ratio']:.1%} "
                    f"({entry['placeholder_frames']}/{frames_for_ratio}) exceeds "
                    f"{max_placeholder_ratio:.1%}; repeated pixels are not "
                    "missing-pixel recovery")
        except Exception as exc:  # noqa: BLE001 - report, never crash the package
            entry["error"] = f"{type(exc).__name__}: {exc}"
            entry["ok"] = False
        result["cameras"][camera] = entry
        if not entry["ok"]:
            result["ok"] = False
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", help="local recording package directory (read-only)")
    parser.add_argument("--max-error-ms", type=float, default=DEFAULT_MAX_ERROR_MS,
                        help="allowed max PTS error on BOTH axes in ms (default 1.0)")
    parser.add_argument("--max-placeholder-ratio", type=float,
                        default=DEFAULT_MAX_PLACEHOLDER_RATIO,
                        help="flag cameras with repeat-frame ratio above this "
                             "(default 0.10; flag only, not an alignment failure)")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = parser.parse_args(argv)
    try:
        result = audit(args.package, args.max_error_ms,
                       args.max_placeholder_ratio)
    except Exception as exc:  # noqa: BLE001 - CLI reports a clear failure
        print(f"audit failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"package: {result['package']}")
        print("skip ranges: " + (", ".join(
            f"{item['start_ms']}..{item['end_ms']}" for item in result["skip_ranges"])
            or "none"))
        for camera, entry in result["cameras"].items():
            err = entry.get("max_pts_error_ms")
            err_text = "n/a" if err is None else f"{err:.3f}ms"
            sample_err = entry.get("sample_timeline_max_error_ms")
            sample_text = ("n/a" if sample_err is None
                           else f"{sample_err:.3f}ms")
            wall_err = entry.get("wall_sample_timeline_max_error_ms")
            wall_text = "n/a" if wall_err is None else f"{wall_err:.3f}ms"
            placeholder = entry.get("placeholder_ratio")
            placeholder_text = ("n/a" if placeholder is None
                                else f"{placeholder:.1%}")
            print(f"{camera}: axis={entry['time_axis']} "
                  f"frames={entry['decoded_frames']}/{entry['manifest_frames']} "
                  f"declared_error={err_text} "
                  f"sample_error={sample_text} "
                  f"wall_error={wall_text} "
                  f"placeholders={entry['placeholder_frames']} "
                  f"({placeholder_text}) "
                  f"source_missing={entry['source_missing_frames']} "
                  f"uncheckable={entry['uncheckable_frames']} "
                  f"ok={entry['ok']}")
        if result["placeholder_flagged"]:
            print("placeholder flagged: " + ", ".join(result["placeholder_flagged"]))
        for warning in result["warnings"]:
            print("warning: " + warning)
        print("ok: " + str(result["ok"]))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
