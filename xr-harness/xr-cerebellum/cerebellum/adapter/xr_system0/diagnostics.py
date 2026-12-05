"""Read bounded diagnostic metadata on System0, without a shared Client volume."""
import json
import os
from pathlib import Path
import time


def teleop_snapshot(root=None):
    root = Path(root or os.environ.get("CEREBELLUM_MOTION_TELEOP_DIAG_DIR")
                or "/data/cerebellum/teleop-diag")
    result = {"available": True, "recording": False, "file": None,
              "latest_t_ms": None, "summary": None}
    try:
        files = list(root.glob("*-teleopdiag.jsonl"))
        if not files:
            return result
        path = max(files, key=lambda item: item.stat().st_mtime)
        stat = path.stat()
        size = stat.st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 65536))
            lines = handle.read(65536).decode("utf-8", errors="replace").splitlines()
        result["file"] = {"file": path.name, "path": str(path), "bytes": size}
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "summary" and result["summary"] is None:
                result["summary"] = entry
            if "t" in entry and "c" in entry and result["latest_t_ms"] is None:
                result["latest_t_ms"] = entry["t"]
        # A crashed writer may leave an unfinished file. Only recent writes
        # count as recording; an old header or sample must not claim liveness.
        result["recording"] = (result["summary"] is None
                               and result["latest_t_ms"] is not None
                               and time.time() - stat.st_mtime < 5.0)
    except OSError as exc:
        result["error"] = str(exc)
    return result
