"""Platform recording owns the package and only samples read-only System0 RPCs."""
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import recordings
import pytest
from platform_recording import PlatformRecorder, endpoint_scope, recording_policy
from cerebellum_robot.motion_pb2 import RobotObservation, RobotState


@pytest.fixture(autouse=True)
def local_network(monkeypatch):
    # Policy tests must not depend on workstation hostname/DNS resolution.
    monkeypatch.setattr("platform_recording._local_addresses",
                        lambda: {"127.0.0.1", "::1", "localhost", "10.0.0.5"})


def record_stub():
    from cerebellum_robot.motion_pb2 import RecordOperationResponse
    stub = mock.Mock()
    stub.StartRecord.return_value = RecordOperationResponse(ok=True, recording_token="owned-token", bag_name="bag")
    stub.StopRecord.return_value = RecordOperationResponse(ok=True, recording_token="owned-token")
    return stub


def platform_rpc(method, request, timeout, **kwargs):
    if method == "GetState":
        state = RobotState(timestamp_unix_ms=1000, backend="fake")
        state.left.end_pose.extend([0.0] * 7)
        state.right.end_pose.extend([0.0] * 7)
        return state
    if method == "GetObs":
        obs = RobotObservation(timestamp_unix_ms=1000)
        for camera in (obs.camera_front, obs.camera_left, obs.camera_right):
            camera.data = b"jpeg"
            camera.format = "jpeg"
            camera.timestamp_unix_ms = 1000
        return obs
    raise AssertionError(method)


def test_recording_policy_detects_local_and_remote_and_keeps_whep_fallback_explicit(tmp_path, monkeypatch):
    assert endpoint_scope("127.0.0.1:50054") == "local"
    assert endpoint_scope("10.0.0.5:50054") == "local"
    assert endpoint_scope("192.0.2.42:50054") == "remote"
    local = recording_policy("127.0.0.1:50054")
    remote = recording_policy("192.0.2.42:50054", "http://192.0.2.42:25938")
    monkeypatch.setenv("CEREBELLUM_PLATFORM_RECORD_QUALITY", "low")
    policies = [local, remote] + [
        recording_policy("192.0.2.42:50054", quality=tier,
                         custom={"max_dimension": 480, "jpeg_quality": 30})
        for tier in (None, "auto", "high", "balanced", "low", "custom")
    ]
    for policy in policies:
        assert policy["quality"] == "high"
        assert policy["sample_hz"] == 30.0
        assert policy["max_dimension"] == 0
        assert policy["jpeg_quality"] == 100
    assert remote["preferred_transport"] == "whep"
    assert remote["transport"] == "rpc"
    assert remote["fallback_reason"] == "whep_receiver_unavailable"
    recorder = PlatformRecorder("policy", "192.0.2.42:50054", str(tmp_path),
                                media_stream_base="http://192.0.2.42:25938")
    assert recorder.policy["scope"] == "remote"
    assert recorder.policy["jpeg_quality"] == 100


def test_platform_recording_samples_read_only_rpc_into_local_package(tmp_path, monkeypatch):
    # 这两条测的是「逐拍 GetState+GetObs」旧路径本身：显式关掉推送流。
    monkeypatch.setenv("CEREBELLUM_PLATFORM_RECORD_STREAM", "0")
    stub = record_stub()
    with mock.patch.object(recordings, "RECORDINGS_ROOT", str(tmp_path)), \
         mock.patch.object(recordings, "_stub", return_value=(stub, 1)), \
         mock.patch.object(recordings.motion_client, "call", side_effect=platform_rpc):
        ctx = recordings._recording_start("run-local", "QA", "", "", 1, record_video=True)
        assert not ctx["record_device"]
        assert ctx["platform_capture"]
        assert ctx["recording_policy"]["transport"] == "rpc"
        time.sleep(0.08)
        recordings._recording_freeze(ctx)
        _, errors, samples, _, _ = recordings._recording_collect(
            ctx, "", "", "", 0)
    assert not errors
    assert samples
    assert not stub.StartRecord.called
    assert not stub.StopRecord.called
    assert (Path(ctx["package_dir"]) / "frames" / samples[0]["path"].split("/", 1)[1] / "sample.json").exists()


def test_task_logs_without_recording_do_not_start_device_recording(tmp_path):
    stub = record_stub()
    with mock.patch.object(recordings, "RECORDINGS_ROOT", str(tmp_path)), \
         mock.patch.object(recordings, "_stub", return_value=(stub, 1)):
        ctx = recordings._recording_start("run-logs", "QA", "", "", 1, record_video=False)
        assert not ctx["record_device"]
    stub.StartRecord.assert_not_called()
    assert not ctx["platform_capture"]


def test_freeze_uses_original_device_recording_address():
    original = mock.Mock()
    original.StopRecord.return_value = SimpleNamespace(ok=True, bag_name="bag", compression_observed=True,
        record_failed_topics=[], recorder_error="", status=SimpleNamespace(status_name="idle"))
    ctx = {"task_id": "run-original", "motion_addr": "original:50054", "recording_token": "token"}
    with mock.patch.object(recordings, "_stub", side_effect=AssertionError("selected a different backend")), \
         mock.patch.object(recordings.motion_client, "stub", return_value=original) as connect:
        recordings._recording_freeze(ctx)
        ctx["_vendor_stop_thread"].join(2)
    connect.assert_called_once_with("original:50054")
    original.StopRecord.assert_called_once()
    original.StopReplay.assert_not_called()


def test_recovery_reconnects_to_captured_address():
    class Timeout(Exception):
        def code(self): return SimpleNamespace(name="DEADLINE_EXCEEDED")
    original, fresh = mock.Mock(), mock.Mock()
    original.StartRecord.side_effect = Timeout()
    fresh.StartRecord.return_value = "ok"
    with mock.patch.object(recordings, "_MOTION_ADDR_PROVIDER", return_value="new:50057"), \
         mock.patch.object(recordings.motion_client, "reset") as reset, \
         mock.patch.object(recordings.motion_client, "stub", return_value=fresh) as connect:
        result = recordings._motion_rpc_with_recovery(original, "StartRecord", object(), 1,
            label="original", address="original:50054")
    assert result == "ok"
    reset.assert_called_once_with("original:50054")
    connect.assert_called_once_with("original:50054")


def test_queued_finalize_restores_original_adapter_after_restart(tmp_path):
    package = tmp_path / "run-original"
    package.mkdir()
    (package / "manifest.json").write_text(json.dumps({
        "task_id": "run-original", "record_video": True, "status": "finalizing"}))
    ctx = {"task_id": "run-original", "motion_addr": "original:50054",
           "record_vendor": False, "capture_replay": True, "auto_upload": True,
           "device_recording": {"recording_id": "record-original", "sample_count": 3}}
    recordings._write_finalize_tail(str(package), ctx, loop_rc=0, ended_ms=1234, stop_errors=[])
    with mock.patch.object(recordings, "_MOTION_ADDR_PROVIDER", return_value="new:50057"):
        restored = recordings._finalize_rebuild_ctx(str(package))
        assert restored["motion_addr"] == "original:50054"
        assert restored["device_recording"] == ctx["device_recording"]


def test_failed_record_start_retains_token_for_cleanup(tmp_path):
    stub = record_stub()
    stub.StartRecord.return_value.ok = False
    stub.StartRecord.return_value.error = "sensor export failed after native start"
    with mock.patch.object(recordings, "RECORDINGS_ROOT", str(tmp_path)), \
         mock.patch.object(recordings, "_stub", return_value=(stub, 1)):
        ctx = recordings._recording_start("run-failure", "QA", "", "", 1, record_video=True)
        recordings._recording_freeze(ctx)
        # Freeze is intentionally non-joining; finish the retained recorder so
        # this test does not leave a daemon worker behind.
        ctx["platform_recorder"].finish()
    stub.StartRecord.assert_not_called()
    stub.StopRecord.assert_not_called()


def test_rerun_uses_new_recording_identity_but_keeps_task_id(tmp_path):
    stub = record_stub()
    with mock.patch.object(recordings, 'RECORDINGS_ROOT', str(tmp_path)), \
         mock.patch.object(recordings, '_stub', return_value=(stub, 1)):
        first = recordings._recording_start('rerun', '', '', '', 1, record_video=True)
        recordings._recording_freeze(first)
        # A same-task rerun cannot replace the package before the previous
        # generation's collect/finalizer has concluded.  Complete that lifecycle
        # (the real finalizer writes the terminal manifest).
        recordings._recording_collect(first, "", "", "", 0)
        manifest_path = Path(first["package_dir"]) / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["status"] = "ready"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        recordings._recording_generation_finalize_end(
            first["task_id"], first["recording_generation"])
        second = recordings._recording_start('rerun', '', '', '', 1, record_video=True)
        recordings._recording_freeze(second)
        second["platform_recorder"].finish()
    assert first["task_id"] == second["task_id"] == 'rerun'
    assert not stub.StartRecord.called


def test_collect_keeps_device_samples_when_clocks_differ(tmp_path):
    from cerebellum.platform.tests.test_device_recording import exported
    stub, info = exported(task='task-a')
    record = record_stub()
    stub.StopRecord.return_value = record.StopRecord.return_value
    ctx = {'task_id': 'task-a', 'package_dir': str(tmp_path),
           'record_device': True, 'record_video': True, 'recording_token': 'token',
           'vendor_stop': {'ok': True}, 'motion_addr': 'original',
           'started_ms': 999999999999, 'mail_start': 0}
    with mock.patch.object(recordings, '_context_stub', return_value=(stub, 1)), \
         mock.patch.object(recordings, '_archive_task_files'):
        _, errors, samples, _, _ = recordings._recording_collect(ctx, '', '', '', 0)
    assert not errors
    assert len(samples) == 1
    assert samples[0]['timestamp_unix_ms'] == 100
    assert ctx['device_recording']['clock_id'] == 'robot:clock'


def test_platform_recording_reports_measured_cadence(tmp_path, monkeypatch):
    """节拍实测（2026-10 现场归因）：远端往返把标称 30Hz 拖成十几赫兹时，
    metadata 必须如实给出实际赫兹与间隔分布，而不是只回目标值。"""
    monkeypatch.setenv("CEREBELLUM_PLATFORM_RECORD_STREAM", "0")
    calls = {"n": 0}

    def slow_rpc(method, request, timeout, **kwargs):
        calls["n"] += 1
        value = platform_rpc(method, request, timeout, **kwargs)
        # 每轮往返 ~40ms（GetState/GetObs 并发，合计一轮 40ms 级）。
        time.sleep(0.04)
        return value

    with mock.patch.object(recordings, "RECORDINGS_ROOT", str(tmp_path)), \
         mock.patch.object(recordings, "_stub", return_value=(record_stub(), 1)), \
         mock.patch.object(recordings.motion_client, "call", side_effect=slow_rpc):
        ctx = recordings._recording_start("run-cadence", "QA", "", "", 1, record_video=True)
        time.sleep(0.4)
        metadata = ctx["platform_recorder"].stop()
    assert metadata["sample_count"] >= 3
    assert calls["n"] >= 6
    # 标称仍是 30Hz；实测必低于标称（往返成本摆在那）。
    assert metadata["sample_hz_target"] == 30.0
    assert 0 < metadata["actual_hz"] <= 30.0
    gap = metadata["sample_gap_ms"]
    assert gap["median"] > 0 and gap["p95"] >= gap["median"] and gap["max"] >= gap["p95"]
    assert metadata["read_roundtrip_ms"]["median"] >= 30


def test_platform_recording_uses_push_observation_stream(tmp_path, monkeypatch):
    """推送式观测流（2026-10-26）：样本由相机帧驱动，不再被 GetObs 往返限速。

    用假流冒充 RAP 的 30fps 相机：每 33ms 一帧，录制器必须几乎全收（旧路径
    每拍一次同步 GetObs，远端 49ms 往返只能到 13–20Hz）。同时状态仍按
    sample_hz 轮询并绑进样本。
    """
    import platform_recording as pr
    from cerebellum_robot.rap_protocol import rap_pb2 as rap_pb

    monkeypatch.setenv("CEREBELLUM_PLATFORM_RECORD_STREAM", "1")

    class FakeStream:
        def __init__(self, *args, **kwargs):
            self.sent = 0
            self.policy = None

        def start(self):
            return self

        def take(self, timeout):
            # 30fps：等 33ms 来一帧，最多 90 帧。
            time.sleep(0.033)
            if self.sent >= 90:
                time.sleep(0.2)
                return None
            self.sent += 1
            stamp_ns = time.time_ns()
            return {
                "camera.front": rap_pb.Sample(
                    target=rap_pb.TargetRef(instance_id="camera.front", capability="rgb"),
                    timestamp_unix_ns=stamp_ns, data=b"jpeg-front",
                    encoding="jpeg", clock_id="test:unix",
                    timestamp_source="header", frame_id="camera_front"),
                "camera.left_wrist": rap_pb.Sample(
                    target=rap_pb.TargetRef(instance_id="camera.left_wrist", capability="rgb"),
                    timestamp_unix_ns=stamp_ns, data=b"jpeg-left",
                    encoding="jpeg", clock_id="test:unix",
                    timestamp_source="header", frame_id="camera_left"),
                "camera.right_wrist": rap_pb.Sample(
                    target=rap_pb.TargetRef(instance_id="camera.right_wrist", capability="rgb"),
                    timestamp_unix_ns=stamp_ns, data=b"jpeg-right",
                    encoding="jpeg", clock_id="test:unix",
                    timestamp_source="header", frame_id="camera_right"),
            }

        def stop(self):
            return None

        def stats(self):
            return {"received": self.sent, "pending": 0, "dropped": 0,
                    "reconnects": 0, "rate_hz": 30.0, "last_error": ""}

    with mock.patch.object(pr, "_ObservationStream", FakeStream), \
         mock.patch.object(recordings, "RECORDINGS_ROOT", str(tmp_path)), \
         mock.patch.object(recordings, "_stub", return_value=(record_stub(), 1)), \
         mock.patch.object(recordings.motion_client, "call", side_effect=platform_rpc):
        ctx = recordings._recording_start("run-stream", "QA", "", "", 1, record_video=True)
        recorder = ctx["platform_recorder"]
        assert ctx["recording_policy"]["transport"] == "rap_obs_stream"
        time.sleep(1.4)
        metadata = recorder.stop()
    # 1.4s 里 30fps 约 42 帧；取宽松下界，关键是明显高于 RPC 往返限速（~20Hz）。
    # 每条样本要写 3 张图+meta，CI 机器上单帧成本更高，下界放宽到 10。
    assert metadata["sample_count"] >= 10, metadata
    # 这条测试用假流 + 真写盘：CI 磁盘慢时写盘是瓶颈（真机实测 25–30Hz）。
    # 这里只钉「流确实在被消费、样本带状态、帧来自流」，不钉绝对帧率。
    assert metadata["observation_stream"]["received"] >= 10
    assert metadata["actual_hz"] > 0
    # 样本里带上了状态（轮询线程），且帧时间戳来自相机帧。
    # 采集期样本写在 .platform_capture/samples/ 下（收尾才搬进 frames/）。
    frames_dir = Path(ctx["package_dir"]) / ".platform_capture" / "samples"
    samples = sorted(frames_dir.glob("sample-*/sample.json"))
    assert samples
    first = json.loads(samples[0].read_text())
    assert first["state"] is not None
    assert first["frame_source"] == "observation_stream"
    assert first["images"]["camera_front"]["timestamp_unix_ms"] > 0


def _fake_video_frame(width=64, height=48, value=128):
    """最小 av.VideoFrame 替身：只要 to_ndarray(bgr24) 能出真像素即可。"""
    import numpy as np

    class _Frame:
        def __init__(self):
            self.width = width
            self.height = height

        def to_ndarray(self, format="bgr24"):
            assert format == "bgr24"
            return np.full((height, width, 3), value, dtype=np.uint8)

    return _Frame()


def test_whep_transport_uses_absolute_capture_time(tmp_path, monkeypatch):
    """WHEP 传输（2026-10-26）：每帧样本的时间戳必须来自**机器绝对采集时刻**。

    RAP 的 MediaMTX 已开 useAbsoluteTimestamp，WHEP 帧带绝对 UTC 时间；运动/轨迹
    带同一台机的墙钟——两边按机器时间直接对齐，网络抖动不影响映射。这里用假
    流验证：样本 timestamp 原样取自帧、状态绑得上、三路能合进同一份样本。
    """
    import platform_recording as pr
    from recording_cpu import CaptureBudget

    monkeypatch.setattr(pr, "capture_budget", CaptureBudget(cpu_clock=lambda: 0))
    monkeypatch.setenv("CEREBELLUM_PLATFORM_RECORD_TRANSPORT", "whep")
    monkeypatch.setattr(pr, "_whep_enabled", lambda: True)

    base_ms = int(time.time() * 1000)

    class FakeWhep:
        def __init__(self, urls):
            self.urls = urls
            self.sent = 0
            self.ready = set(urls)

        def start(self):
            return self

        def wait_some(self, timeout):
            return 0.0

        def wait_ready(self, timeout):
            return 0.0

        def discard_pending(self):
            return 0

        def take(self, timeout):
            if self.sent >= 90:
                time.sleep(0.05)
                return None
            self.sent += 1
            stamp = base_ms + self.sent * 33
            camera = ("front", "left", "right")[(self.sent - 1) % 3]
            return {"camera": camera, "timestamp_unix_ms": stamp,
                    "timestamp_source": "whep_abs_capture_time",
                    "pts": self.sent * 3000, "width": 1280, "height": 720,
                    # H.264 解码帧：录制线程把它压成归档 JPEG（像素不再缺档）。
                    "frame": _fake_video_frame()}

        def stop(self):
            return None

        def stats(self):
            return {"received": self.sent, "pending": 0, "dropped": 0,
                    "errors": 0, "transport": "whep",
                    "timescale": "absolute_unix_ms", "last_error": ""}

    with mock.patch.object(pr, "_WhepStreams", FakeWhep), \
         mock.patch.object(recordings, "RECORDINGS_ROOT", str(tmp_path)), \
         mock.patch.object(recordings, "_stub", return_value=(record_stub(), 1)), \
         mock.patch.object(recordings.motion_client, "call", side_effect=platform_rpc):
        ctx = recordings._recording_start(
            "run-whep", "QA", "", "", 1, record_video=True,
            media_stream_base="http://192.0.2.133:25938")
        recorder = ctx["platform_recorder"]
        assert ctx["recording_policy"]["transport"] == "whep"
        time.sleep(1.2)
        metadata = recorder.stop()

    assert metadata["sample_count"] >= 5, metadata
    assert metadata["whep_streams"]["transport"] == "whep"
    # 像素确实落盘：每份样本的相机帧都写成了归档 JPEG（不是只有元数据）。
    assert metadata["whep_pixels"]["written"] >= metadata["sample_count"]
    assert metadata["whep_pixels"]["failed"] == 0
    samples = sorted((Path(ctx["package_dir"]) / ".platform_capture" / "samples")
                     .glob("sample-*/sample.json"))
    assert samples
    stamps = []
    pixels = 0
    for path in samples[:10]:
        meta = json.loads(path.read_text())
        assert meta["frame_source"] == "whep"
        assert meta["pixel_source"] == "whep_h264"
        stamps.append(meta["timestamp_unix_ms"])
        for name, image in meta["images"].items():
            # 绝对采集时刻必须原样保留（不是接收墙钟）。
            assert image["timestamp_source"] == "whep_abs_capture_time"
            if image.get("file"):
                target = path.parent / image["file"]
                assert target.exists()
                raw = target.read_bytes()
                assert raw[:2] == b"\xff\xd8"  # 真 JPEG
                assert image["byte_length"] == len(raw)
                pixels += 1
    assert pixels >= len(samples[:10])
    # 时间戳必须落在基准之后（绝对钟，而不是从 0 开始的相对时间）。
    assert all(stamp >= base_ms for stamp in stamps), stamps


def test_whep_frame_jpeg_applies_recording_quality_policy():
    """WHEP 像素复用同一份质量档：缩到 max_dimension，JPEG 质量可配。"""
    import platform_recording as pr
    import cv2
    import numpy as np

    raw = pr._whep_frame_jpeg(_fake_video_frame(), {"max_dimension": 0,
                                                    "jpeg_quality": 95})
    assert raw and raw[:2] == b"\xff\xd8"
    high = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    assert high.shape[:2] == (48, 64)  # 不设上限时保持原始分辨率

    small = pr._whep_frame_jpeg(_fake_video_frame(), {"max_dimension": 32,
                                                      "jpeg_quality": 50})
    scaled = cv2.imdecode(np.frombuffer(small, np.uint8), cv2.IMREAD_COLOR)
    assert max(scaled.shape[:2]) == 32  # 长边被压到上限
    assert min(scaled.shape[:2]) == 24  # 等比，不变形

    # 缺帧/解不出来的帧不抛，交由调用方记 failed。
    assert pr._whep_frame_jpeg(None, {}) is None

    class Broken:
        def to_ndarray(self, format="bgr24"):
            raise RuntimeError("decode failed")

    assert pr._whep_frame_jpeg(Broken(), {}) is None


def test_frame_stamps_accept_whep_absolute_capture_time(tmp_path):
    """frame_time_ms 契约对 WHEP 绝对采集时刻同样成立（与 header 同权）。

    WHEP 包没有 camera JPEG 之外的绑定材料，回放/对齐的唯一真值就是每帧的机器
    绝对时刻；_read_camera_frame_stamps 必须认这两个来源，否则 WHEP 包会退化
    成「帧时刻=样本时刻」的近似档。
    """
    ordered = []
    whep_ms = [1793000000100, 1793000000133]
    for index, stamp in enumerate(whep_ms):
        name = f"sample-{stamp}-{index:06d}"
        directory = tmp_path / "frames" / name
        directory.mkdir(parents=True)
        (directory / "sample.json").write_text(json.dumps({
            "timestamp_unix_ms": stamp + 40,  # 采样落盘晚于采集
            "images": {
                "camera_front": {"timestamp_unix_ms": stamp,
                                 "timestamp_source": "whep_abs_capture_time"},
                "camera_left": {"timestamp_unix_ms": None,
                                "timestamp_source": "receive_wallclock"},
                "camera_right": {"timestamp_unix_ms": stamp,
                                 "timestamp_source": "native_render_sensor_read_completed"},
            },
        }), encoding="utf-8")
        ordered.append({"timestamp_unix_ms": stamp + 40,
                        "path": f"frames/{name}"})

    stamps = recordings._read_camera_frame_stamps(str(tmp_path), ordered)
    assert stamps["front"].resolve(0, len(ordered)) == whep_ms
    assert stamps["right"].resolve(0, len(ordered)) == whep_ms
    assert stamps["left"].resolve(0, len(ordered)) == [None, None]


def test_sample_frame_meta_skips_md5_for_whep_pixels(tmp_path):
    """WHEP 重压像素不写 front_md5（字节不同源，写了只会误导绑定）。"""
    import base64
    directory = tmp_path / "sample-1793000000100-000000"
    directory.mkdir()
    (directory / "camera_front.jpg").write_bytes(b"\xff\xd8jpeg-bytes")
    (directory / "sample.json").write_text(json.dumps({
        "pixel_source": "whep_h264",
        "images": {"camera_front": {"timestamp_unix_ms": 1793000000100,
                                    "timestamp_source": "whep_abs_capture_time"}},
    }), encoding="utf-8")
    whep = recordings._sample_frame_meta(str(directory), 1793000000140)
    assert "front_md5" not in whep
    assert whep["front_ts_unix_ms"] == 1793000000100
    assert whep["front_ts_source"] == "whep_abs_capture_time"

    # gRPC 包（无 pixel_source）照旧算 md5——旧口径不变。
    directory2 = tmp_path / "sample-1793000000200-000001"
    directory2.mkdir()
    (directory2 / "camera_front.jpg").write_bytes(b"\xff\xd8jpeg-bytes")
    (directory2 / "sample.json").write_text(json.dumps({
        "images": {"camera_front": {"timestamp_unix_ms": 1793000000200,
                                    "timestamp_source": "header"}},
    }), encoding="utf-8")
    grpc = recordings._sample_frame_meta(str(directory2), 1793000000240)
    import hashlib
    assert grpc["front_md5"] == hashlib.md5(
        base64.b64encode(b"\xff\xd8jpeg-bytes")).hexdigest()[:8]
