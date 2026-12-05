import base64
import io
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path[:0] = [str(Path(__file__).resolve().parents[1]),
                str(Path(__file__).resolve().parents[3] / "cerebellum/platform")]
from monitor_frames import (GRID_CELL, GRID_COLUMNS, _camera_time_label,
                            _stamp_note, clock, grid_image, timestamp_label)
from xr_causal_observe import prior_observations, snapshot
from bench_watcher_runner import prior_snapshot


def _row(point_id, when, segment=1, instruction="move cup", trajectory="one", mode="subtask"):
    return {
        "id": point_id, "t": when, "seg": segment, "mode": mode,
        "instruction": instruction, "trajectory_id": trajectory,
        "frames": {"face": point_id + "-front",
                   "left": point_id + "-left",
                   "right": point_id + "-right"},
    }


def _rows(*rows):
    return {row["id"]: row for row in rows}


def test_scope_same_trajectory_instruction_and_subtask_segment():
    rows = _rows(
        _row("old", 3.0),
        _row("here", 4.0, segment=2),
        _row("future", 4.1, segment=2),
        _row("other-segment", 3.9, segment=1),
        _row("other-trajectory", 3.9, segment=2, trajectory="two"),
        _row("other-goal", 3.9, segment=2, instruction="place cup"),
        _row("task-view", 3.9, segment=2, mode="task"),
    )
    assert prior_observations(rows, "here", goal_mode="subtask") == []
    assert prior_observations(rows, "future", goal_mode="task") == [
        {"id": "old", "t": 3.0}, {"id": "other-segment", "t": 3.9},
        {"id": "task-view", "t": 3.9}, {"id": "here", "t": 4.0},
    ]
    assert prior_observations(rows, "future", goal_mode="subtask") == [
        {"id": "here", "t": 4.0},
    ]


def test_incomplete_public_metadata_does_not_become_an_observation():
    for field in ("instruction", "trajectory_id", "frames", "t"):
        damaged = _rows(_row("current", 2.0), _row("past", 1.0))
        damaged["current"][field] = None
        with pytest.raises(ValueError):
            prior_observations(damaged, "current", goal_mode="task")
    with pytest.raises(ValueError):
        prior_observations({"current": {}, "past": {"t": 1.0}},
                           "current", goal_mode="task")
    with pytest.raises(ValueError):
        prior_observations(_rows(_row("current", 2.0)),
                           "current", goal_mode="episode")


class RecordingRelease:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def frame(self, point_id, view):
        row = self.rows[point_id]
        self.calls.append(point_id)
        camera = "front" if view == "face" else view
        assert row["frames"][view] == point_id + "-" + camera
        return ("JPEG:" + point_id + ":" + view).encode("ascii")


def test_history_and_current_use_their_own_original_three_camera_ids():
    rows = _rows(_row("old", 1.0), _row("current", 3.0))
    release = RecordingRelease(rows)
    previous_id = prior_observations(rows, "current", goal_mode="task")[-1]["id"]
    previous = snapshot(release, rows[previous_id], role="previous")
    current = snapshot(release, rows["current"], role="current")
    assert release.calls == ["old", "old", "old", "current", "current", "current"]
    for camera in ("front", "left", "right"):
        assert previous[camera + "_frame_id"] == "old-" + camera
        assert current[camera + "_frame_id"] == "current-" + camera
        assert base64.b64decode(previous[camera]).startswith(b"JPEG:old:")
        assert previous["camera_samples"]["camera_" + camera]["point_id"] == "old"
        assert previous["camera_samples"]["camera_" + camera]["timestamp_unix_ms"] is None
    selected = prior_snapshot(release, rows["current"], {"one": rows})
    assert [selected[camera + "_frame_id"] for camera in ("front", "left", "right")] == [
        "old-front", "old-left", "old-right"]
    assert previous["source_instruction"] == current["source_instruction"]
    assert previous["source_trajectory_id"] == current["source_trajectory_id"]
    assert previous["time_origin"] == current["time_origin"] == "relative_playback"


def test_timestamp_labels_never_substitute_front_time_for_a_wrist():
    frame = {"front_ts_unix_ms": 1787576400123,
             "left_timestamp_caption": "left at t=1.23s",
             "right_ts_unix_ms": None, "ts": 9999.0}
    assert timestamp_label(frame, "front") == clock(1787576400.123)
    assert timestamp_label(frame, "left") == "left at t=1.23s"
    assert "not supplied" in timestamp_label(frame, "right")
    assert "time unknown" in _camera_time_label(frame)
    original = "t=2.34s relative capture"
    replay = {"time_origin": "relative_playback",
              "timestamp_caption": original,
              "right_ts_unix_ms": True}
    assert timestamp_label(replay, "right") == original
    assert "历史回放" in _stamp_note([replay], "grid")
    assert "not supplied" in timestamp_label({"right_ts_unix_ms": True}, "right")


def test_composed_grid_uses_declared_relative_source_not_read_clock():
    row = _row("old", 1.0)
    raw = io.BytesIO()
    Image.new("RGB", (32, 32), (160, 70, 0)).save(raw, format="JPEG")

    class ImageRelease:
        def frame(self, point_id, view):
            assert point_id == "old"
            return raw.getvalue()

    frame = snapshot(ImageRelease(), row)
    grid = grid_image([frame])
    assert grid.size == (GRID_CELL[0] * GRID_COLUMNS, GRID_CELL[1])
    assert timestamp_label(frame, "left").startswith("previous at recorded query")
