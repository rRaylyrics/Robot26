"""Read only completed server-owned recordings; validate the prefix before resetting."""
import gzip
import json
import re
from pathlib import Path


def load_prefix(root, recording_id, frame_index, revision, simulator):
    chunks, seen = [], set()
    target = None
    child_start = None
    while True:
        if not isinstance(recording_id, str) or not re.fullmatch(r"[0-9a-f]{32}", recording_id):
            raise ValueError("invalid recording_id")
        if recording_id in seen:
            raise ValueError("cycle in recording history")
        seen.add(recording_id)
        if type(frame_index) not in (int, float) or not (0 <= frame_index < 2**53 and int(frame_index) == frame_index):
            raise ValueError("frame_index must be a nonnegative integer")
        folder = Path(root) / "recordings" / recording_id
        try:
            manifest = json.loads((folder / "recording.json").read_text())
            trace = manifest["state_trace"]
            if trace["status"] != "saved" or frame_index >= trace["frames"]:
                raise ValueError("frame unavailable in completed state trace")
            with gzip.open(folder / "states.jsonl.gz", "rt") as stream:
                header = json.loads(next(stream))
                if header.get("schema_version") != 2:
                    raise ValueError("recording has no replay controls; record a new action")
                if (header["recording_id"] != recording_id or header["upstream_revision"] != revision
                        or header["simulator_version"] != simulator):
                    raise ValueError("recording identity or simulator version mismatch")
                env = header["env"]
                controls = []
                for index in range(int(frame_index) + 1):
                    row = json.loads(next(stream))
                    if (row["frame_index"] != index or row["env"]["episode_id"] != env["episode_id"]
                            or row["env"]["steps"] != env["steps"] + index + 1 or not row.get("drive")):
                        raise ValueError("missing or discontinuous recorded controls")
                    controls.append(row["drive"])
            if child_start is not None and (row["env"]["steps"],env["task"],env["seed"]) != child_start:
                raise ValueError("recording prefix does not match child")
            chunks.append(controls)
            if target is None:
                target = row
                if target["env"]["done"]:
                    raise ValueError("cannot continue a terminal frame")
            if env["steps"] == 0:
                break
            parent = header.get("parent")
            if not parent:
                raise ValueError("earlier action recording required to restore this frame")
            child_start = env["steps"], env["task"], env["seed"]
            recording_id, frame_index = parent["recording_id"], parent["frame_index"]
        except (OSError, KeyError, StopIteration, EOFError) as exc:
            raise ValueError(f"unreadable recording prefix: {exc}") from exc
    return target, (drive for chunk in reversed(chunks) for drive in chunk)
