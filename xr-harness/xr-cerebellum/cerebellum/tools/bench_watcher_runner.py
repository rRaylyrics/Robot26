#!/usr/bin/env python3
"""Run local Link on official watcher-v2 inputs with no live robotics I/O."""
from __future__ import annotations
import argparse
import base64
import concurrent.futures
import json
import math
import os
from pathlib import Path
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class LockedRelease:
    """Own the archive reader across threads: ZipFile header/seek state isn't shared concurrently.
    Every returned frame must match the original ZIP member CRC.
    """
    def __init__(self, release_root):
        from watcher_bench.dataset import Release
        self._release = Release(release_root)
        self._lock = threading.RLock()

    def index(self):
        return self._release.index()

    def frame(self, point_id, view="face"):
        import zipfile
        import zlib
        with self._lock:
            try:
                raw = self._release.frame(point_id, view)
            except (KeyError, zipfile.BadZipFile):
                raise
            except Exception as exc:
                raise RuntimeError(
                    f"Archived frame decode failed: {point_id}/{view}") from exc
            task = self.index()[point_id]
            archive = self._release._zips[task["zip"]]
            info = archive.getinfo(task["frames"][view])
            actual = zlib.crc32(raw) & 0xffffffff
            if not 0 < len(raw) == info.file_size or actual != info.CRC:
                raise RuntimeError(
                    f"Frame integrity error {point_id}:{view}; "
                    f"expected={info.CRC:08x},actual={actual:08x}")
            return raw

    def close(self):
        with self._lock:
            self._release.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def prior_query_index(release_root, rows):
    """Bind query time and all three cameras to the same public task row.

    ``points.json`` is the scorer index, but its timing/mode/segment are the
    only permitted observation-routing fields. Select these explicitly
    allow-listed values; truth, fail_group and event_type never enter a row.
    """
    points = json.loads((Path(release_root) / "points.json").read_text())["points"]
    timing = {point["id"]: {field: point.get(field)
                           for field in ("t", "mode", "seg")}
              for point in points}
    rows = {point_id: {**row, **timing.get(point_id, {})}
            for point_id, row in rows.items()}
    index = {}
    for point_id, row in rows.items():
        when = row.get("t")
        trajectory = row.get("trajectory_id", row.get("zip"))
        if (trajectory is None
                or (when is not None
                    and (not isinstance(when, (int, float)) or isinstance(when, bool)
                         or not math.isfinite(when)))):
            raise ValueError("Public row needs a source trajectory and finite time")
        if when is None or (isinstance(when, (int, float)) and not isinstance(when, bool)):
            index.setdefault(trajectory, {})[point_id] = dict(row)
    return index


def prior_snapshot(release, row, query_index=None):
    trajectory = row.get("trajectory_id", row.get("zip"))
    if not row.get("id") or row["id"] not in query_index.get(trajectory, {}):
        return None
    from xr_causal_observe import prior_observations, snapshot
    group = query_index[trajectory]
    candidates = prior_observations(group, row["id"], goal_mode=row.get("mode", "subtask"))
    if not candidates:
        return None
    last = candidates[-1]
    # Declare reconstructed metadata only; image bytes remain the original frozen member.
    entry = dict(group[last["id"]])
    return snapshot(release, entry, role="previous query point")


def _one(release, row, settings, source_root, query_index=None):

    import watcher
    from tests.test_judge_states import _bare_watcher
    w = _bare_watcher(None)
    token = f"bench-{row['id']}"
    w.args.task_id = token
    w.args.vlm_base_url = settings["vlm_base_url"]
    w.args.vlm_model = settings["vlm_model"]
    w.args.vlm_api_key = settings["vlm_api_key"]
    w.args.instruction = row["instruction"]
    w.args.judge_frame_dir = ""
    w._judged_text = lambda: row["instruction"]
    w._monitor_inbox = None
    w.memory.mid_term_snapshot = lambda _limit: []

    encoded = {}
    for camera, view in (("front", "face"), ("left", "left"), ("right", "right")):
        encoded[camera] = base64.b64encode(release.frame(row["id"], view)).decode("ascii")
    initial = {
        "ts": 0.0,
        "front_frame_id": row["frames"]["initial"],
        "observation_id": token + "-initial",
        "timestamp_caption": "archived at instruction start; no exposure timestamp",
    }
    raw = release.frame(row["id"], "initial")
    initial["front"] = base64.b64encode(raw).decode("ascii")
    w._initial_snapshot = initial
    if os.environ.get("INITIAL_FRAME") in ("1", "instruction", "task"):
        w.args.judge_initial_frame = os.environ.get("INITIAL_FRAME", "instruction")
    current = {
        "ts": 0.0, **encoded,
        "timestamp_caption": "archived benchmark observation; exposure timestamp unavailable",
        "observation_id": token,
        "front_frame_id": row["frames"]["face"],
        "front_ts_unix_ms": None,
        "left_ts_unix_ms": None,
        "right_ts_unix_ms": None,
            "state": {"archived": True},
        "camera_samples": {
            "camera_front": {
                "frame_id": row["frames"]["face"],
                "timestamp_source": "unknown",
            },
        },
        "robot_state_text": json.dumps(
            {"archived_only": True, "telemetry": row.get("telemetry") or None}
        ),
        "stream_scope": ("bench" if os.environ.get("RELATION_POLICY") == "1" else None),
        "alignment_quality": "archive_only",
        "state_samples": [],
    }
    previous = prior_snapshot(release, row, query_index) if query_index else None
    with patch.object(watcher, "_fetch_robot_state",
                      side_effect=AssertionError("offline benchmark cannot contact robot")):
        start = time.monotonic()
        current["source_instruction"] = row["instruction"]
        current["source_trajectory_id"] = row.get("trajectory_id", row["zip"])
        current["camera_samples"].update({
            "camera_left": {"frame_id": row["frames"]["left"],
                            "timestamp_source": "unknown", "timestamp_unix_ms": None},
            "camera_right": {"frame_id": row["frames"]["right"],
                             "timestamp_source": "unknown", "timestamp_unix_ms": None},
        })
        if previous is not None:
            current_ts = query_index[row["zip"]][row["id"]]["t"]
            current["ts"] = current_ts
            current["timestamp_caption"] = (f"CURRENT query playback t={current_ts:.3f}s; "
                                            "actual capture wall clock unavailable")
            for camera in ("front", "left", "right"):
                current[camera + "_timestamp_caption"] = (
                    f"CURRENT query at relative t={current_ts:.3f}s; "
                    "camera exposure wall clock unavailable")
            current["time_origin"] = "relative_playback"
        goal_doctor = os.environ.get("GOAL_CLAUSE_CHECK") == "1"
        if goal_doctor:
            from goal_response_consistency import add_goal_evidence, guarded_response_text
            from unittest import mock as _mock
            real_model = watcher.core.k3_call
            def conditional_k3(*args, **kwargs):
                args = list(args)
                args[3] = add_goal_evidence(args[3], enabled=True)
                reply = real_model(*args, **kwargs)
                text, seconds, finish = reply
                return guarded_response_text(text, enabled=True), seconds, finish
            with _mock.patch.object(watcher.core, "k3_call", side_effect=conditional_k3):
                result = w._judge_one(1, current, current["ts"],
                                     initial_snapshot=initial,
                                     target_instruction=row["instruction"],
                                     prev_snapshot=previous)
        else:
            result = w._judge_one(1, current, current["ts"],
                                 initial_snapshot=initial,
                                 target_instruction=row["instruction"],
                                 prev_snapshot=previous)
    result = {key: result.get(key) for key in (
        "state", "reason", "infer_s", "judge_failed", "snap_ts",
        "snap_frame_id", "snap_left_frame_id", "snap_right_frame_id",
        "initial_frame_id", "prev_ts", "prev_frame_id",
        "prev_camera_sample", "target_instruction", "correction_episode",
    )}
    return {"id": row["id"], **result}


def resume(path):
    if not path.exists():
        return set()
    result = set()
    for line in path.read_text().splitlines():
        try: result.add(json.loads(line)["id"])
        except (ValueError, TypeError, KeyError): pass
    return result


def evaluate_all(input_root, release_root, out_dir, limit=0, goal="both", workers=8, ids=None, causal_previous=False):
    import sys
    sys.path[:0] = [str(ROOT / "cerebellum/platform"),
                    "/tmp/cerebellum-watcher-bench-v2/src"]
    from watcher_bench.dataset import Release
    from data_sources.settings_store import _settings_snapshot
    config = _settings_snapshot()
    rows = [row for row in Release(release_root).index().values()
            if goal == "both" or row.get("mode") == goal]
    if ids:
        chosen = set(ids)
        rows = [r for r in rows if r["id"] in chosen]
        missing = chosen - {r["id"] for r in rows}
        if missing:
            raise ValueError("Unknown requested replay ids: " + repr(sorted(missing)))
    if limit:
        rows = rows[:limit]
    out_dir.mkdir(parents=True, exist_ok=True)
    index = prior_query_index(release_root, Release(release_root).index()) if causal_previous else None
    pred_path = out_dir / "predictions.jsonl"
    fail_path = out_dir / "errors.jsonl"
    done = resume(pred_path)
    pending = [row for row in rows if row["id"] not in done]
    print(json.dumps({"event": "start", "dataset_total": len(rows), "pending": len(pending),
                      "workers": workers}), flush=True)
    started = time.monotonic()
    last_count = [0]
    with LockedRelease(release_root) as release, concurrent.futures.ThreadPoolExecutor(
            max_workers=workers) as pool, pred_path.open("a", encoding="utf-8") as out, fail_path.open("a", encoding="utf-8") as errors:
        lock = threading.Lock()
        def perform(row):
            try:
                result = _one(release, row, config, source_root=input_root, query_index=index)
            except Exception as exc:
                result = {"id": row["id"], "error": type(exc).__name__,
                          "detail": str(exc)[:600]}
            with lock:
                line = json.dumps(result, ensure_ascii=False)
                if "state" in result:
                    out.write(line + "\n")
                    out.flush()
                else:
                    errors.write(line + "\n")
                    errors.flush()
                last_count[0] += 1
                if last_count[0] % 25 == 0:
                    print(json.dumps({"completed": last_count[0],
                                      "elapsed_s": round(time.monotonic() - started, 1)}), flush=True)
                return result
        results = list(pool.map(perform, pending))
    print(json.dumps({"event": "complete", "attempted": last_count[0],
                      "dataset_total": len(rows), "outputs": str(pred_path),
                      "errors": str(fail_path), "elapsed_s": round(time.monotonic()-started, 2)}), flush=True)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-root", default=str(ROOT))
    parser.add_argument("--release", default="/tmp/watcher-bench-data/releases/watcher-v2")
    parser.add_argument("--out", required=True)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--goal", choices=("both", "task", "subtask"), default="both")
    parser.add_argument("--ids", default="", help="Optional explicit source point IDs for regression (not final scoring)")
    parser.add_argument("--causal-previous", action="store_true", help="Read only a prior input in the same goal/step scope, never future observations")
    args = parser.parse_args(argv)
    return evaluate_all(Path(args.package_root), args.release, Path(args.out), args.limit,
                        args.goal, args.workers, [x for x in args.ids.split(",") if x],
                        causal_previous=args.causal_previous)


if __name__ == "__main__":
    main()
