"""The audit must decode real media, not trust matching metadata."""
from __future__ import annotations

from fractions import Fraction
import importlib.util
import math
import json
from pathlib import Path

import av
import numpy as np
import pytest


def _load_audit():
    path = Path(__file__).resolve().parents[3] / "cerebellum/tools" / "acceptance" / "audit_video_timeline.py"
    spec = importlib.util.spec_from_file_location("audit_video_timeline_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _encode(path, pts_ms):
    with av.open(str(path), mode="w", format="mp4") as container:
        stream = container.add_stream("libx264", rate=30, width=16, height=12)
        stream.pix_fmt = "yuv420p"
        stream.time_base = Fraction(1, 90000)
        for pts in pts_ms:
            frame = av.VideoFrame.from_ndarray(
                np.zeros((12, 16, 3), dtype=np.uint8), format="rgb24")
            frame.pts = int(pts) * 90
            frame.time_base = stream.time_base
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)


def test_audit_decodes_compressed_and_legacy_wall_axes(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 2033]
    ranges = [{"start_ms": 1100, "end_ms": 2000, "kinds": ["pause"]}]
    # compressed: 0, 33, 2033-1000-(2000-1100)=133
    _encode(tmp_path / "compressed.mp4", [0, 33, 133])
    # legacy VFR without time_axis keeps the wall offset: 0, 33, 1033
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    videos = {}
    for camera in ("front", "left", "right"):
        compressed = camera != "right"
        videos[camera] = {
            "url_name": "compressed.mp4" if compressed else "wall.mp4",
            "frames": 3,
            "fps": 30.0,
            "placement": "vfr",
            "placeholder_frames": 1,
            "t0_unix_ms": stamps[0],
            "frame_sample_ms": stamps,
            "frame_time_ms": [None, None, None],
            **({"time_axis": "compressed"} if compressed else {}),
        }
    (tmp_path / "manifest.json").write_text(json.dumps({
        "videos": videos,
        "video": {"skip": {"ranges": ranges}},
    }))

    result = audit.audit(tmp_path)
    # The legacy wall axis is self-consistent, but it is NOT the compressed
    # sample timeline once a skip range removed 900ms of source time.
    assert result["ok"] is False
    assert result["cameras"]["front"]["time_axis"] == "compressed"
    assert result["cameras"]["right"]["time_axis"] == "wall"
    for entry in result["cameras"].values():
        assert entry["decoded_frames"] == 3
        assert entry["manifest_frames"] == 3
        assert entry["max_pts_error_ms"] <= 1.0
        assert entry["source_missing_frames"] == 3
    for camera in ("front", "left"):
        assert result["cameras"][camera]["declared_axis_ok"] is True
        assert result["cameras"][camera]["sample_timeline_ok"] is True
        assert result["cameras"][camera]["ok"] is True
    right = result["cameras"]["right"]
    assert right["declared_axis_ok"] is True
    assert right["sample_timeline_ok"] is False
    assert right["sample_timeline_max_error_ms"] > 1.0
    assert right["ok"] is False


def test_legacy_wall_axis_without_skip_passes_both_checks(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 1033 + 1000]
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    videos = {camera: {
        "url_name": "wall.mp4", "frames": 3, "fps": 30.0, "placement": "vfr",
        "placeholder_frames": 0, "t0_unix_ms": 1000,
        "frame_sample_ms": stamps, "frame_time_ms": [None, None, None],
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({"videos": videos}))

    result = audit.audit(tmp_path)
    assert result["ok"] is True
    for entry in result["cameras"].values():
        assert entry["declared_axis_ok"] is True
        assert entry["sample_timeline_ok"] is True


def test_index_cfr_matching_its_own_fps_axis_still_fails_sample_timeline(tmp_path):
    audit = _load_audit()
    # Index frames are exactly 1/30s apart: declared-axis error is <1ms. The
    # source sample clock has a 900ms pause removed, so the independent
    # compressed-sample check must reject the package.
    stamps = [1000, 1033, 2033]
    _encode(tmp_path / "index.mp4", [0, 33, 67])
    videos = {camera: {
        "url_name": "index.mp4", "frames": 3, "fps": 30.0,
        "placement": "index", "placeholder_frames": 0,
        "t0_unix_ms": 1000, "frame_sample_ms": stamps,
        "frame_time_ms": [None, None, None],
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({
        "videos": videos,
        "video": {"skip": {"ranges": [
            {"start_ms": 1100, "end_ms": 2000, "kinds": ["pause"]}]}},
    }))

    result = audit.audit(tmp_path)
    assert result["ok"] is False
    for entry in result["cameras"].values():
        assert entry["declared_axis_ok"] is True, entry
        assert entry["max_pts_error_ms"] <= 1.0
        assert entry["sample_timeline_ok"] is False
        assert entry["sample_timeline_max_error_ms"] > 1.0
        assert entry["ok"] is False


def test_high_placeholder_ratio_is_flagged_separately(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 1066, 1099]
    _encode(tmp_path / "vfr.mp4", [0, 33, 66, 99])
    videos = {camera: {
        "url_name": "vfr.mp4", "frames": 4, "fps": 30.0, "placement": "vfr",
        "time_axis": "compressed", "placeholder_frames": 3,
        "t0_unix_ms": 1000, "frame_sample_ms": stamps,
        "frame_time_ms": [None, None, None, None],
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({"videos": videos}))

    result = audit.audit(tmp_path)
    # Timeline is correct, so alignment still passes; repeat pixels are a
    # separate quality flag (run-e72307eec6f4 right=1462/1847).
    assert result["ok"] is True
    assert result["placeholder_flagged"] == ["front", "left", "right"]
    for entry in result["cameras"].values():
        assert entry["placeholder_ratio"] == 0.75
        assert entry["placeholder_flagged"] is True


def test_audit_reports_axis_mismatch_instead_of_passing_metadata(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 2033]
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    videos = {camera: {
        "url_name": "wall.mp4", "frames": 3, "fps": 30.0, "placement": "vfr",
        "time_axis": "compressed", "placeholder_frames": 0,
        "t0_unix_ms": 1000, "frame_sample_ms": stamps,
        "frame_time_ms": [None, None, None],
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({
        "videos": videos,
        "video": {"skip": {"ranges": [
            {"start_ms": 1100, "end_ms": 2000, "kinds": ["pause"]}]}},
    }))
    result = audit.audit(tmp_path)
    assert result["ok"] is False
    assert result["cameras"]["front"]["max_pts_error_ms"] > 1.0


def test_incomplete_axis_fails_while_missing_header_with_complete_axis_passes(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 2033]
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    base = {
        "url_name": "wall.mp4", "frames": 3, "fps": 30.0, "placement": "vfr",
        "placeholder_frames": 0, "t0_unix_ms": 1000,
    }
    videos = {
        "front": {**base, "frame_sample_ms": stamps,
                  "frame_time_ms": [None, None, None]},
        "left": {**base, "frame_sample_ms": stamps,
                 "frame_time_ms": [None, None, None]},
        # A complete header cannot rescue an incomplete video axis.
        "right": {**base, "frame_sample_ms": [1000, None, 2033],
                  "frame_time_ms": stamps},
    }
    (tmp_path / "manifest.json").write_text(json.dumps({"videos": videos}))

    result = audit.audit(tmp_path)
    front = result["cameras"]["front"]
    right = result["cameras"]["right"]
    # Missing header is allowed when the axis itself is complete.
    assert front["ok"] is True
    assert front["source_missing_frames"] == 3
    assert front["axis_stamp_missing_frames"] == 0
    assert front["uncheckable_frames"] == 0
    # One missing axis stamp must fail even though the checked frames agree.
    assert right["ok"] is False
    assert right["source_missing_frames"] == 0
    assert right["axis_stamp_missing_frames"] == 1
    assert right["uncheckable_frames"] == 1
    assert right["max_pts_error_ms"] <= 1.0
    assert result["ok"] is False


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"),
                                 0, -1, True])
def test_audit_rejects_non_finite_or_non_positive_tolerance(tmp_path, bad):
    audit = _load_audit()
    with pytest.raises(ValueError, match="positive finite"):
        audit.audit(tmp_path, bad)


def test_audit_nan_axis_timestamp_is_uncheckable_not_pass(tmp_path):
    audit = _load_audit()
    stamps = [1000, float("nan"), 2033]
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    videos = {camera: {
        "url_name": "wall.mp4", "frames": 3, "fps": 30.0, "placement": "vfr",
        "placeholder_frames": 0, "t0_unix_ms": 1000,
        "frame_sample_ms": stamps, "frame_time_ms": [1000, 1033, 2033],
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({"videos": videos}))

    result = audit.audit(tmp_path)
    entry = result["cameras"]["front"]
    assert entry["ok"] is False
    assert entry["axis_stamp_missing_frames"] == 1
    assert entry["uncheckable_frames"] == 1
    assert math.isfinite(entry["max_pts_error_ms"])
    assert entry["max_pts_error_ms"] <= 1.0
    assert result["ok"] is False


def test_audit_nan_t0_metadata_does_not_pass(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 2033]
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    videos = {camera: {
        "url_name": "wall.mp4", "frames": 3, "fps": 30.0, "placement": "vfr",
        "placeholder_frames": 0, "t0_unix_ms": float("nan"),
        "frame_sample_ms": stamps, "frame_time_ms": stamps,
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({"videos": videos}))

    result = audit.audit(tmp_path)
    entry = result["cameras"]["front"]
    assert entry["ok"] is False
    assert entry["invalid_timeline_meta"] == ["t0_unix_ms"]
    assert result["ok"] is False


def test_audit_missing_axis_is_not_replaced_by_complete_header(tmp_path):
    audit = _load_audit()
    stamps = [1000, 1033, 2033]
    _encode(tmp_path / "wall.mp4", [0, 33, 1033])
    videos = {camera: {
        "url_name": "wall.mp4", "frames": 3, "fps": 30.0, "placement": "vfr",
        "placeholder_frames": 0, "t0_unix_ms": 1000,
        "frame_sample_ms": [], "frame_time_ms": stamps,
    } for camera in ("front", "left", "right")}
    (tmp_path / "manifest.json").write_text(json.dumps({"videos": videos}))

    result = audit.audit(tmp_path)
    entry = result["cameras"]["front"]
    assert entry["ok"] is False
    assert entry["source_missing_frames"] == 0
    assert entry["axis_stamp_missing_frames"] == 3
    assert entry["uncheckable_frames"] == 3
    assert result["ok"] is False
