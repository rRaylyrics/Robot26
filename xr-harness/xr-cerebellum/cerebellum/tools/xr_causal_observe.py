"""Source-bound video history for offline replay.

Only public point ids, frame members, original instruction, source timing, mode
and segment are route inputs. Scorer labels never enter this module.
"""
from __future__ import annotations
import base64
from collections.abc import Mapping
import math


def _time(value, role):
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value)):
        raise ValueError(f"{role} needs a finite source-relative time")
    return float(value)


def prior_observations(rows, current_id, *, goal_mode):
    """Earlier rows of only the same trajectory and original instruction.

    Keep point ids separate from image extraction: current frame maps must not
    be combined with a prior point time. Subtasks additionally match segment.
    Scorer truth/failure labels are neither required nor returned.
    """
    if goal_mode not in {"task", "subtask"}:
        raise ValueError("goal_mode must be task or subtask")
    current = rows.get(current_id)
    if not isinstance(current, Mapping):
        raise KeyError("Current point absent from public release index")
    cutoff = _time(current.get("t"), "current query cutoff")
    instruction = current.get("instruction")
    trajectory = current.get("trajectory_id", current.get("zip"))
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("history requires the original instruction")
    if not isinstance(trajectory, str) or not trajectory:
        raise ValueError("history requires an explicit source trajectory")
    if not isinstance(current.get("frames"), Mapping):
        raise ValueError("current public task row is missing its frame map")
    selected = []
    for point_id, row in rows.items():
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            raise ValueError("each public source point needs a stable id")
        when = _time(row.get("t"), "prior query cutoff")
        if when >= cutoff:
            continue
        if row.get("trajectory_id", row.get("zip")) != trajectory:
            continue
        if row.get("instruction") != instruction:
            continue
        if not isinstance(row.get("frames"), Mapping):
            raise ValueError("prior public task row is missing its frame map")
        if goal_mode == "subtask":
            if row.get("mode") != "subtask" or row.get("seg") != current.get("seg"):
                continue
        selected.append({"id": point_id, "t": when})
    selected.sort(key=lambda row: (row["t"], row["id"]))
    return selected


def snapshot(release, row, *, start_epoch=0, role="previous"):
    """Bind actual camera images to this exact point, never a neighboring point."""
    point_time = _time(row.get("t"), "snapshot")
    if not isinstance(start_epoch, (int, float)) or isinstance(start_epoch, bool):
        raise ValueError("time origin must be numerical, never inferred")
    if not isinstance(row.get("instruction"), str) or not row["instruction"].strip():
        raise ValueError("source snapshot must retain its original instruction")
    if row.get("trajectory_id", row.get("zip")) is None:
        raise ValueError("source snapshot must retain its trajectory")
    frame_map = row["frames"]
    if not isinstance(frame_map, Mapping):
        raise ValueError("source snapshot needs explicit camera members")
    result = {
        "ts": start_epoch + point_time, "point_id": row["id"],
        "source_instruction": row["instruction"],
        "source_trajectory_id": row.get("trajectory_id", row.get("zip")),
        "front_frame_id": frame_map["face"],
        "observation_id": row["id"] + ":" + role,
        "time_origin": "relative_playback",
        "timestamp_caption": f"relative playback t={point_time:.3f}s; no calendar claim",
        "camera_samples": {},
    }
    calls = []
    for camera, view in (("front", "face"), ("left", "left"), ("right", "right")):
        member = frame_map.get(view)
        if not isinstance(member, str) or not member:
            raise ValueError(f"source snapshot has no identified {camera} frame")
        calls.append((camera, view, member, release.frame(row["id"], view)))
    for camera, view, member, image in calls:
        result[camera] = base64.b64encode(image).decode("ascii")
        result[camera + "_frame_id"] = member
        result[camera + "_ts_unix_ms"] = None
        result[camera + "_timestamp_caption"] = (
            f"{role} at recorded query t={point_time:.3f}s; "
            "no wall clock inference or cross-camera sync")
        result["camera_samples"]["camera_" + camera] = {
            "point_id": row["id"], "member": member, "frame_id": member,
            "timestamp_source": "source-relative-playback", "timestamp_unix_ms": None,
        }
    return result
