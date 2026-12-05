"""Recording profiles and the durable index for XR-Brain session recordings."""

from hashlib import sha256
from pathlib import Path
import time

from data_sources.json_store import read_dict


def valid_recording_mode(value):
    return value is None or value in ("collection", "log")


def valid_brain_session_id(value):
    return value is None or (isinstance(value, str) and 0 < len(value) <= 256
                             and value.isprintable() and value == value.strip())


def recording_link(ctx):
    fields = {key: ctx[key] for key in ("recording_mode", "brain_session_id") if ctx.get(key)}
    if ctx.get("capture_started_ms"):
        fields["capture_started_at_unix_ms"] = ctx["capture_started_ms"]
    return fields


def session_index(root, session_id):
    return Path(root) / ".brain-sessions" / sha256(session_id.encode("utf-8")).hexdigest()


def session_recordings(root, session_id, valid_task_id):
    """Read only recordings explicitly associated with this session and generation."""
    items = []
    for entry in session_index(root, session_id).glob("*"):
        task_id = entry.name
        if not valid_task_id(task_id):
            continue
        link = read_dict(entry) or {}
        manifest = read_dict(Path(root) / task_id / "manifest.json") or {}
        generation = link.get("record_request_id")
        if (not generation or manifest.get("record_request_id") != generation
                or manifest.get("brain_session_id") != session_id
                or manifest.get("record_video") is not True):
            continue
        start = manifest.get("capture_started_at_unix_ms") or manifest.get("started_at_unix_ms")
        end = manifest.get("ended_at_unix_ms")
        status = manifest.get("status")
        if type(start) is not int or status not in ("recording", "finalizing", "ready", "error"):
            continue
        items.append({
            "task_id": task_id, "record_request_id": generation,
            "mode": manifest.get("recording_mode"), "status": status,
            "started_at_unix_ms": start,
            "ended_at_unix_ms": max(start, end) if type(end) is int else None,
        })
    return {"recordings": sorted(items, key=lambda item: item["started_at_unix_ms"]),
            "as_of_unix_ms": time.time_ns() // 1_000_000}
