"""Training artifacts and asynchronous Brain recording references."""

import hashlib
import io
import json
from pathlib import Path
import tarfile

import pytest

import recordings
from data_sources.json_store import write_json
from recording_profile import session_index, session_recordings
import standard_bag


def _samples(package):
    image = pytest.importorskip("PIL.Image")
    jpg = io.BytesIO()
    image.new("RGB", (32, 32), (128, 16, 32)).save(jpg, format="JPEG")
    jpeg = jpg.getvalue()
    source = pytest.importorskip("lz4.frame").compress(bytes((128, 16, 32)) * 32 * 32)
    samples = []
    arm = {"joints_pos": [0.1] * 7, "end_pose": [0, 0, 0, 0, 0, 0, 1], "gripper": 0.5}
    for i in range(6):
        stamp = 1_700_000_000_000 + 50 * i
        relative = f"frames/sample-{stamp}-{i:06d}"
        sample = package / relative
        sample.mkdir(parents=True)
        images = {}
        for camera in ("front", "left", "right"):
            name = f"camera_{camera}"
            jpeg_name = f"{name}.jpg"
            (sample / jpeg_name).write_bytes(jpeg)
            images[name] = {
                "frame_id": f"{camera}-{i}",
                "file": jpeg_name, "timestamp_unix_ms": stamp,
            }
        if i == 0:
            source_file = "source_camera_front.rgb.lz4"
            (sample / source_file).write_bytes(source)
            images["camera_front"].update(
                source_file=source_file, source_format="rgb8+lz4",
                source_file_sha256=hashlib.sha256(source).hexdigest(),
                source_width=32, source_height=32,
                source_timestamp_unix_ns=stamp * 1_000_000 + 123,
            )
        write_json(sample / "sample.json", {
            "timestamp_unix_ms": stamp,
            "state": {"timestamp_unix_ms": stamp, "left": arm, "right": arm},
            "images": images,
        })
        samples.append(recordings._sample_frame_meta(str(sample), stamp) | {"path": relative})
    return samples, source


def test_collection_bag_contains_the_original_source_and_state(tmp_path, monkeypatch):
    rosbag2 = pytest.importorskip("rosbags.rosbag2")
    typesys = pytest.importorskip("rosbags.typesys")
    monkeypatch.setenv("CEREBELLUM_FINALIZE_ARCHIVE_DUTY_CYCLE", "1")
    samples, source = _samples(tmp_path)
    result = standard_bag.build_standard_bag(
        tmp_path, "run-training", "test instruction", samples[0]["timestamp_unix_ms"],
        samples, include_source=True, keep_dir=True)
    assert result["ok"], result
    with tarfile.open(tmp_path / result["file"]) as archive:
        assert any(path.endswith("/metadata.yaml") for path in archive.getnames())
    typestore = typesys.get_typestore(typesys.Stores.ROS2_HUMBLE)
    topic = "/cerebellum/source/camera_front/encoded"
    with rosbag2.Reader(tmp_path / result["bag_name"]) as reader:
        assert {"/left_arm/state/joint", "/right_arm/state/joint", topic} <= reader.topics.keys()
        for connection, stamp, data in reader.messages(
                connections=[item for item in reader.connections if item.topic == topic]):
            message = typestore.deserialize_cdr(data, connection.msgtype)
            assert stamp == samples[0]["timestamp_unix_ms"] * 1_000_000 + 123
            assert message.data.tobytes() == source
            assert message.format == "rgb8+lz4"
    broken = Path(tmp_path, samples[0]["path"], "source_camera_front.rgb.lz4")
    broken.write_bytes(b"corrupted")
    result = standard_bag.build_standard_bag(
        tmp_path, "run-corrupted", samples=samples, include_source=True)
    assert not result["ok"]
    assert "checksum mismatch" in result["error"]


def test_log_finalization_writes_three_videos_and_drops_image_files(tmp_path, monkeypatch):
    cv2 = pytest.importorskip("cv2")
    monkeypatch.setenv("CEREBELLUM_RECORD_VIDEO_MODE", "defer")
    monkeypatch.setenv("CEREBELLUM_RECORD_ENCODER", "cv2")
    monkeypatch.setenv("CEREBELLUM_VIDEO_VFR", "0")
    samples, _ = _samples(tmp_path)
    ctx = {
        "task_id": "rec-log", "recording_mode": "log", "record_video": True,
        "package_dir": str(tmp_path), "samples": samples,
        "started_ms": samples[0]["timestamp_unix_ms"],
        "ended_ms": samples[-1]["timestamp_unix_ms"],
    }
    manifest = recordings._finalize_package(ctx, lambda _: {})
    assert manifest["status"] == "ready", manifest["errors"]
    videos = sorted(tmp_path.glob("*.mp4"))
    assert [path.name for path in videos] == ["front.mp4", "left.mp4", "right.mp4"]
    for video in videos:
        reader = cv2.VideoCapture(str(video))
        try:
            assert reader.read()[0], video
        finally:
            reader.release()
    assert not list(tmp_path.rglob("*.jpg"))
    assert not list(tmp_path.rglob("*.lz4"))
    assert not list(tmp_path.glob("*.tar"))
    assert (tmp_path / samples[0]["path"] / "sample.json").is_file()


def test_brain_timeline_keeps_the_stop_time_while_finalization_runs(tmp_path):
    manifest = {
        "record_request_id": "generation-a", "brain_session_id": "session-a",
        "record_video": True, "recording_mode": "log", "started_at_unix_ms": 950,
        "capture_started_at_unix_ms": 1_000, "status": "recording",
    }
    package = tmp_path / "run-test"
    package.mkdir()
    write_json(package / "manifest.json", manifest)
    index = session_index(tmp_path, "session-a")
    index.mkdir(parents=True)
    write_json(index / "run-test", {"record_request_id": "generation-a"})
    query = lambda session: session_recordings(tmp_path, session, recordings._valid_task_id)["recordings"]
    assert query("session-b") == []
    assert query("session-a")[0]["started_at_unix_ms"] == 1_000
    assert query("session-a")[0]["ended_at_unix_ms"] is None
    recordings._manifest_mark_finalizing(package, ended_ms=2_500)
    assert query("session-a")[0]["ended_at_unix_ms"] == 2_500
    assert query("session-a")[0]["status"] == "finalizing"
    manifest = json.loads((package / "manifest.json").read_text())
    write_json(package / "manifest.json", manifest | {"record_request_id": "generation-b"})
    assert query("session-a") == []
