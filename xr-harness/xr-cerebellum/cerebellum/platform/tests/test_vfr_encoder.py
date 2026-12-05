"""VFR 编码契约（2026-10-26 现场事故回归）。

事故：ffmpeg concat demuxer 的图片流跑 25fps 时基，`duration 0.033` 被量化成
40ms、同 tick 的多帧被丢（实测 30fps 源丢 16%），内容相对播放轴还漂了 ~1s——
回放里「画面机械臂已经在动，波形还没动」。这里锁两件事：

1. mp4 的逐帧 pts **就是**样本时刻（≤0.5ms 量化误差），帧数 = 样本数；
2. 相机晚开（开头若干样本没像素）时用首帧回填，不能让该路内容整体前移。
"""
import json
from pathlib import Path

import pytest

import recordings

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
av = pytest.importorskip("av")


def _write_samples(root: Path, count=40, *, missing_first=0, camera="front",
                   base=1793000000000, step_ms=33):
    frames = root / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    ordered = []
    for index in range(count):
        stamp = base + index * step_ms
        directory = frames / f"sample-{stamp}-{index:06d}"
        directory.mkdir()
        if index >= missing_first:
            image = np.full((48, 64, 3), (index * 7) % 256, dtype=np.uint8)
            cv2.imwrite(str(directory / f"camera_{camera}.jpg"), image)
        ordered.append({"timestamp_unix_ms": stamp,
                        "path": f"frames/{directory.name}"})
    return ordered


def _mp4_pts(path: Path):
    """按**呈现顺序**取逐帧时刻（解码后的 frame.pts；packet 顺序是 DTS）。"""
    container = av.open(str(path))
    try:
        stream = container.streams.video[0]
        points = []
        for frame in container.decode(stream):
            if frame.pts is None:
                continue
            points.append(float(frame.pts * frame.time_base))
        return points
    finally:
        container.close()


def _stream_size(path: Path):
    container = av.open(str(path))
    try:
        stream = container.streams.video[0]
        return (stream.width, stream.height)
    finally:
        container.close()


def test_vfr_pts_equal_sample_times(tmp_path):
    ordered = _write_samples(tmp_path, count=40)
    t0 = ordered[0]["timestamp_unix_ms"]
    meta = recordings._encode_camera_video_vfr_pyav(
        str(tmp_path), "front", ordered, 30.0, t0)
    assert meta, "PyAV VFR 编码应成功"
    assert meta["placement"] == "vfr"
    assert meta["frames"] == len(ordered)
    assert (meta["width"], meta["height"]) == (64, 48)

    points = _mp4_pts(tmp_path / "front.mp4")
    assert len(points) == len(ordered), "不允许丢帧"
    expected = [(item["timestamp_unix_ms"] - t0) / 1000.0 for item in ordered]
    worst = max(abs(a - b) for a, b in zip(points, expected))
    assert worst <= 0.0005, f"逐帧 pts 与样本时刻偏差 {worst * 1000:.2f}ms"
    assert points[0] == 0.0 and points[-1] == pytest.approx(expected[-1], abs=0.0005)


def test_vfr_keeps_1280x720_front_resolution(tmp_path):
    """PyAV 不显式给尺寸会把所有帧缩到 640x480（现场前视被压扁的坑）。"""
    frames = tmp_path / "frames"
    frames.mkdir()
    ordered = []
    for index in range(6):
        stamp = 1793000000000 + index * 33
        directory = frames / f"sample-{stamp}-{index:06d}"
        directory.mkdir()
        cv2.imwrite(str(directory / "camera_front.jpg"),
                    np.full((720, 1280, 3), index, dtype=np.uint8))
        ordered.append({"timestamp_unix_ms": stamp,
                        "path": f"frames/{directory.name}"})
    meta = recordings._encode_camera_video_vfr_pyav(
        str(tmp_path), "front", ordered, 30.0, ordered[0]["timestamp_unix_ms"])
    assert meta and meta["frames"] == len(ordered)
    assert _stream_size(tmp_path / "front.mp4") == (1280, 720)


def test_late_camera_is_backfilled_at_original_timestamps(tmp_path):
    """相机晚 5 个样本才出图：mp4 仍从 0s 起、帧数=样本数、内容是首帧回填。"""
    ordered = _write_samples(tmp_path, count=20, missing_first=5)
    t0 = ordered[0]["timestamp_unix_ms"]
    meta = recordings._encode_camera_video_vfr_pyav(
        str(tmp_path), "front", ordered, 30.0, t0)
    assert meta and meta["frames"] == len(ordered)
    assert meta["placeholder_frames"] >= 5
    points = _mp4_pts(tmp_path / "front.mp4")
    assert len(points) == len(ordered)
    assert points[0] == 0.0
    expected = [(item["timestamp_unix_ms"] - t0) / 1000.0 for item in ordered]
    worst = max(abs(a - b) for a, b in zip(points, expected))
    assert worst <= 0.0005


def test_vfr_falls_back_to_cfr_when_pyav_unavailable(tmp_path, monkeypatch):
    """没装 PyAV 时不能谎报 vfr：默认退回 CFR 序号摆位（placement=index）。"""
    ordered = _write_samples(tmp_path, count=8)
    monkeypatch.setattr(recordings, "_encode_camera_video_vfr_pyav",
                        lambda *a, **k: None)
    encoded = recordings._encode_one_camera_video(
        str(tmp_path), "front", ordered, 30.0, ordered[0]["timestamp_unix_ms"])
    assert encoded is not None
    assert encoded["placement"] == "index"


def test_duplicate_sample_timestamps_keep_vfr_and_strict_pts(tmp_path):
    """run-e72307eec6f4 根因：同毫秒两帧 → 重复 PTS → libx264 EINVAL。

    修复只顺延重复的呈现 PTS（1/90000s），源样本时间戳与 frame_sample_ms
    必须原样保留，不能为了编码去重/丢帧。
    """
    ordered = _write_samples(tmp_path, count=20)
    duplicate = ordered[6]["timestamp_unix_ms"]
    ordered[7]["timestamp_unix_ms"] = duplicate
    t0 = ordered[0]["timestamp_unix_ms"]
    diagnostics = {}
    meta = recordings._encode_camera_video_vfr_pyav(
        str(tmp_path), "front", ordered, 30.0, t0, diagnostics=diagnostics)
    assert meta, diagnostics
    assert meta["placement"] == "vfr"
    assert meta["frames"] == len(ordered)
    assert meta["frame_sample_ms"] == [s["timestamp_unix_ms"] for s in ordered]
    assert meta["pts_adjusted_frames"] == 1
    assert meta["pts_adjust_max_ms"] <= 1.0
    assert diagnostics["vfr_ok"] is True

    points = _mp4_pts(tmp_path / "front.mp4")
    assert len(points) == len(ordered)
    assert all(second > first for first, second in zip(points, points[1:])), \
        "重复/回退的 PTS 必须被顺延成严格递增"
    expected = [(item["timestamp_unix_ms"] - t0) / 1000.0 for item in ordered]
    worst = max(abs(a - b) for a, b in zip(points, expected))
    assert worst <= 0.0005, f"PTS 顺延不得超过 0.5ms，实测 {worst * 1000:.3f}ms"


def test_pyav_failure_records_reason_and_logs_instead_of_silent_none(
        tmp_path, monkeypatch, caplog):
    ordered = _write_samples(tmp_path, count=8)

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic mux failure")

    monkeypatch.setattr(av, "open", boom)
    diagnostics = {}
    with caplog.at_level("WARNING", logger=recordings.__name__):
        meta = recordings._encode_camera_video_vfr_pyav(
            str(tmp_path), "front", ordered, 30.0,
            ordered[0]["timestamp_unix_ms"], diagnostics=diagnostics)
    assert meta is None
    assert diagnostics["vfr_ok"] is False
    assert "synthetic mux failure" in diagnostics["vfr_error"]
    assert any("synthetic mux failure" in record.getMessage()
               for record in caplog.records), "失败原因必须进日志，不能吞掉"


def test_vfr_identity_proof_excludes_missing_and_clipped_pixels(tmp_path):
    rows = _write_samples(tmp_path, count=5, missing_first=1)
    for i, row in enumerate(rows):
        (tmp_path / row['path'] / 'sample.json').write_text(json.dumps({
            'images': {'camera_front': {'frame_id': f'camera:{i}',
                        'timestamp_unix_ms': rows[0]['timestamp_unix_ms']}}}))
    kept = rows[:3] + rows[4:]
    meta = recordings._encode_camera_video_vfr_pyav(
        str(tmp_path), 'front', kept, 30, rows[0]['timestamp_unix_ms'])
    assert meta and len(_mp4_pts(tmp_path / 'front.mp4')) == 4
    assert {k:v for k,v in meta['source_frames'].items() if k.startswith('id:')} == {
        'id:camera:1': 1, 'id:camera:2': 2, 'id:camera:4': 3}
    recordings._strip_encoded_camera_jpegs(str(tmp_path), {'front': meta})
    assert (tmp_path / rows[3]['path'] / 'camera_front.jpg').exists()
    assert not (tmp_path / rows[1]['path'] / 'camera_front.jpg').exists()
