"""Metadata-only task packages do not promise camera data.

An explicit false flag cannot hide a camera capture that was attempted, or
disable the independent state/bag validators. Image bytes are counting fixtures.
"""
import json

import pytest

import validators


CAMERA_CHECKS = ("camera_frame_count", "camera_consistency", "camera_duplicate_frames",
                 "camera_sync_skew", "static_frames")


def package(root, manifest, samples=()):
    (root / "manifest.json").write_text(json.dumps(manifest))
    (root / "state.json").write_text(json.dumps({"samples": list(samples)}))


def test_metadata_only_package_marks_camera_checks_not_applicable(tmp_path):
    package(tmp_path, {"record_video": False, "duration_s": 12})
    report = validators.validate_package(tmp_path)
    assert report["ok"], report["warnings"]
    for name in CAMERA_CHECKS:
        check = report["validators"][name]
        assert check["applicable"] is False
        assert check["skipped"] is True
        assert check["skip_reason"] == "video_recording_disabled"


@pytest.mark.parametrize("name", ["camera_frame_count", "camera_consistency"])
def test_direct_camera_checks_use_persisted_recording_flag(tmp_path, name):
    package(tmp_path, {"record_video": False, "duration_s": 1})
    assert getattr(validators, name)(tmp_path)["applicable"] is False


@pytest.mark.parametrize("manifest", [
    {"record_video": True}, {}, {"record_video": None},
    {"record_video": 0}, {"record_video": "false"},
])
def test_missing_or_invalid_opt_out_does_not_hide_missing_cameras(tmp_path, manifest):
    package(tmp_path, {**manifest, "duration_s": 1})
    for name in ("camera_frame_count", "camera_consistency"):
        check = getattr(validators, name)(tmp_path)
        assert not check["ok"]
        assert check.get("applicable") is not False


def test_opt_out_does_not_hide_failed_encoded_capture(tmp_path):
    package(tmp_path, {"record_video": False, "duration_s": 1, "videos": {
        cam: {"frames": 30, "placeholder_frames": 30 if cam == "right" else 0}
        for cam in validators.RECORD_CAMERA_NAMES}})
    check = validators.camera_frame_count(tmp_path)
    assert not check["ok"]
    assert check["failures"] == ["right"]
    assert check.get("applicable") is not False


def test_opt_out_does_not_hide_incomplete_raw_capture(tmp_path):
    package(tmp_path, {"record_video": False}, [{"timestamp_unix_ms": 1000, "path": "frames/1"}])
    frame = tmp_path / "frames" / "1"
    frame.mkdir(parents=True)
    (frame / "camera_front.jpg").write_bytes(b"counting-fixture")
    check = validators.camera_consistency(tmp_path)
    assert not check["ok"]
    assert check["missing"] == ["left", "right"]
    assert check.get("applicable") is not False


def test_camera_opt_out_keeps_state_and_bag_failures(tmp_path):
    package(tmp_path, {"record_video": False, "standard_bag": {"ok": False, "error": "export failed"}},
            [{"timestamp_unix_ms": 1000, "path": "frames/1"}])
    report = validators.validate_package(tmp_path)
    assert not report["ok"]
    assert report["validators"]["camera_frame_count"]["applicable"] is False
    assert not report["validators"]["topic_semantic"]["ok"]
    assert not report["validators"]["standard_bag"]["ok"]


def test_camera_opt_out_does_not_hide_missing_package(tmp_path):
    report = validators.validate_package(tmp_path / "missing", manifest={"record_video": False})
    assert not report["ok"]
    assert not report["validators"]["camera_frame_count"]["ok"]
