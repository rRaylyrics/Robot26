"""Direct development regression for the shared cached-JPEG WHEP bridge.

These tests use fake processes/API payloads by default. They do not start
MediaMTX, open a network socket, or establish browser/native acceptance. One
optional test runs a local CPU ffmpeg encoder against a real acquired JPEG
selected by ``RAP_WHEP_REAL_JPEG``; it is skipped unless explicitly requested.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from rap.media import whep as media_whep
from rap.media.whep import (
    BrowserObservationError,
    ConfigurationError,
    FrameValidationError,
    WhepBridge,
    build_ffmpeg_argv,
)

JPEG = b"\xff\xd8\xff\xd9"


def bridge(**overrides):
    kwargs = dict(
        cameras={"cam": lambda: None},
        runtime_id="rt-1",
        rtsp_base_url="rtsp://127.0.0.1:19520",
        whep_base_url="http://127.0.0.1:19580",
        api_url="http://127.0.0.1:19620",
        ffmpeg_path="ffmpeg",
        fps=15,
        write_timeout_s=0.1,
        close_timeout_s=0.01,
    )
    kwargs.update(overrides)
    return WhepBridge(**kwargs)


def frame(**overrides):
    value = {
        "data": JPEG,
        "encoding": "jpeg",
        "timestamp_unix_ns": 1_760_000_000_000_000_000,
        "width": 640,
        "height": 480,
        "clock_id": "host:capture-host:unix",
        "time_source": "cached_snapshot",
        "source_id": "src-front",
        "runtime_id": "rt-1",
        "capture_sequence": 7,
        "frame_id": "cam_front_optical",
    }
    value.update(overrides)
    return value


def browser_observation(state, **overrides):
    value = {
        "kind": "whep_browser_observation",
        "runtime_id": "rt-1",
        "camera_id": state.camera_id,
        "endpoint": state.endpoint,
        "publisher_generation": state.generation,
        "video_track": True,
        "decoded_frames": 30,
        "fps": 14.8,
        "observed_at_unix_ns": 1_760_000_000_500_000_000,
        "clock_id": "host:browser-host:unix",
        "time_source": "browser_decoded_video_track",
    }
    value.update(overrides)
    return value


class FakeStdin:
    def __init__(self):
        self.closed = False
        self.close_calls = 0

    def close(self):
        self.closed = True
        self.close_calls += 1

    def fileno(self):
        raise AssertionError("test must not touch a real fd")


class FakeProcess:
    def __init__(self, *, reaps=True, graceful=False, pid=1234):
        self.stdin = FakeStdin()
        self.stderr = None
        self.returncode = None
        self.reaps = reaps
        self.graceful = graceful
        self.pid = pid
        self.terminated = 0
        self.killed = 0
        self.waits = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if not self.reaps:
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
        if self.graceful:
            self.returncode = 0
        elif self.terminated:
            self.returncode = -15
        else:
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
        return self.returncode


class PipeProcess:
    """Fake process whose stdin is a real OS pipe and terminate closes the reader."""

    def __init__(self, stdin, read_fd):
        self.stdin = stdin
        self.stderr = None
        self.read_fd = read_fd
        self.returncode = None
        self.pid = 4321
        self.terminated = 0
        self.killed = 0
        self.waits = []

    def poll(self):
        return self.returncode

    def _close_reader(self):
        if self.read_fd is not None:
            try:
                os.close(self.read_fd)
            except OSError:
                pass
            self.read_fd = None

    def terminate(self):
        self.terminated += 1
        self._close_reader()

    def kill(self):
        self.killed += 1
        self._close_reader()

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if self.terminated or self.killed:
            self.returncode = -15
            return self.returncode
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)


def mark_publisher_ready(state, generation="gen-1"):
    state.process = FakeProcess()
    state.generation = generation
    state.generation_published_count = 1
    state.published_count = 1
    state.source_ok = True
    state.api_ready = True
    state.api_video_ready = True
    state.api_tracks = ("H264",)
    return state


def test_ffmpeg_command_is_cpu_libx264_jpeg_pipe_to_tcp_rtsp():
    argv = build_ffmpeg_argv("/usr/bin/ffmpeg", "rtsp://127.0.0.1:19520/rap/rt/cam", 15)
    assert argv[0] == "/usr/bin/ffmpeg"
    assert ["-f", "image2pipe"] == argv[argv.index("-f") : argv.index("-f") + 2]
    assert "mjpeg" in argv
    assert "libx264" in argv
    assert "ultrafast" in argv
    assert "zerolatency" in argv
    timestamp_index = argv.index("-use_wallclock_as_timestamps")
    assert ["-use_wallclock_as_timestamps", "1"] == argv[
        timestamp_index : timestamp_index + 2
    ]
    assert timestamp_index < argv.index("-i")
    vsync_index = argv.index("-vsync")
    assert ["-vsync", "vfr"] == argv[vsync_index : vsync_index + 2]
    assert vsync_index < argv.index("-f", vsync_index)
    assert ["-f", "rtsp"] == argv[-5:-3]
    assert ["-rtsp_transport", "tcp"] == argv[-3:-1]
    assert argv[-1].startswith("rtsp://")
    assert "shell" not in " ".join(argv)
    assert '-x264-params' not in argv  # Other adapters retain their defaults.


@pytest.mark.parametrize('value', [0, -1, True, float('nan'), float('inf'), 3])
def test_keyframe_recovery_budget_is_bounded(value):
    with pytest.raises(ConfigurationError, match='keyframe_interval_s'):
        bridge(keyframe_interval_s=value)
    with pytest.raises(ConfigurationError, match='keyframe_interval_s'):
        build_ffmpeg_argv('ffmpeg', 'rtsp://127.0.0.1/a', 30, keyframe_interval_s=value)


def test_actual_encoder_emits_recovery_frames_within_x2real_budget(tmp_path):
    """CPU codec proof using a synthetic image; no camera/hardware claim."""
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        pytest.skip('ffmpeg and ffprobe required')
    import io
    from PIL import Image
    image = io.BytesIO()
    Image.new('RGB', (64, 48), (50, 180, 50)).save(image, format='JPEG')
    path = str(tmp_path/'keyframes.mkv')
    argv = build_ffmpeg_argv(ffmpeg, 'rtsp://127.0.0.1/a', 30,
                             keyframe_interval_s=1, repeat_headers=True)
    argv = argv[:-5] + ['-f', 'matroska', path]
    # Feed a regular input clock so this checks the actual encoded GOP rather
    # than machine-dependent pipe receipt timing or duplicated output frames.
    index = argv.index('-use_wallclock_as_timestamps')
    del argv[index:index+2]
    subprocess.run(argv, input=image.getvalue()*95, capture_output=True, check=True, timeout=15)
    result = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'frame=key_frame,pts_time', '-of', 'json', path],
        capture_output=True, text=True, check=True, timeout=15)
    frames = json.loads(result.stdout)['frames']
    keys = [i for i, frame in enumerate(frames) if frame['key_frame']]
    assert len(frames) == 95 and keys[0] == 0
    assert len(keys) >= 4 and max(b-a for a,b in zip(keys, keys[1:])) <= 30
    # Each later recovery frame must decode on its own with no initial SDP
    # parameter sets or previous reference pictures available to the decoder.
    av = pytest.importorskip('av')
    with av.open(path) as container:
        recovered = 0
        for packet in container.demux(video=0):
            if not packet.is_keyframe or not packet.size:
                continue
            data = bytes(packet); annexb = b''; nals = []
            while data:
                size = int.from_bytes(data[:4], 'big')
                nal, data = data[4:4+size], data[4+size:]
                assert size and len(nal) == size
                nals.append(nal[0] & 31)
                annexb += b'\x00\x00\x00\x01' + nal
            assert {7,8,5}.issubset(nals)
            decoded = av.CodecContext.create('h264','r').decode(av.Packet(annexb))
            assert decoded and (decoded[0].width,decoded[0].height) == (64,48)
            recovered += 1
        assert recovered >= 4


def test_configuration_validation_rejects_unsafe_ids_and_urls():
    with pytest.raises(ConfigurationError):
        bridge(cameras={"../cam": lambda: None})
    with pytest.raises(ConfigurationError):
        bridge(runtime_id="..")
    with pytest.raises(ConfigurationError):
        bridge(whep_base_url="ftp://127.0.0.1:19580")
    with pytest.raises(ConfigurationError):
        bridge(rtsp_base_url="http://127.0.0.1:19520")
    with pytest.raises(ConfigurationError):
        bridge(fps=0)
    with pytest.raises(ConfigurationError):
        bridge(cameras={"cam": None})


def test_jpeg_validation_preserves_capture_metadata_on_repeated_idle_frame():
    b = bridge()
    state = b._cameras["cam"]
    first, duplicate = b._observe_frame(state, frame())
    assert not duplicate
    assert state.capture_count == 1
    assert first.timestamp_unix_ns == 1_760_000_000_000_000_000

    repeated, duplicate = b._observe_frame(
        state, frame(timestamp_unix_ns=1_760_000_009_999_999_999)
    )
    assert duplicate
    assert repeated.timestamp_unix_ns == 1_760_000_000_000_000_000
    assert repeated.width == 640
    assert state.capture_count == 1
    assert state.duplicate_count == 1
    assert state.last_capture_timestamp_unix_ns == 1_760_000_000_000_000_000

    b._observe_frame(state, frame(capture_sequence=8))
    assert state.capture_count == 2


def test_geometry_and_frame_change_is_reconfiguration_not_a_capture_sequence():
    b = bridge()
    state = b._cameras["cam"]
    b._observe_frame(state, frame())
    with pytest.raises(media_whep._SourceReconfigured):
        b._observe_frame(state, frame(capture_sequence=9, width=320))
    with pytest.raises(media_whep._SourceReconfigured):
        b._observe_frame(
            state,
            frame(capture_sequence=9, frame_id="cam_front_optical_v2"),
        )
    assert state.capture_count == 1


def test_invalid_jpeg_is_rejected():
    b = bridge()
    state = b._cameras["cam"]
    with pytest.raises(FrameValidationError):
        b._observe_frame(state, frame(data=b"\xff\xd8not-jpeg"))
    with pytest.raises(FrameValidationError):
        b._observe_frame(state, frame(encoding="png"))
    with pytest.raises(FrameValidationError):
        b._observe_frame(state, frame(timestamp_unix_ns=0))
    assert state.capture_count == 0


def test_public_availability_needs_no_browser_observation():
    b = bridge()
    state = mark_publisher_ready(b._cameras["cam"], generation="gen-1")
    assert b.diagnostics()["cameras"]["cam"]["browser_observation"] is None
    available, reason = b._availability(state)
    assert available and reason == "available"
    candidate = b.candidate_descriptors()[0]
    assert candidate["endpoint"].endswith("/rap/rt-1/cam/whep")
    assert candidate["publisher_generation"] == "gen-1"
    assert candidate["verification"] == "untested"

    ready_streams = b.stream_descriptors()
    assert len(ready_streams) == 1
    descriptor = ready_streams[0]
    assert descriptor["ready"] is True
    assert descriptor["verification"] == "untested"
    assert descriptor["transport"] == "whep"
    assert descriptor["encoding"] == "h264"
    assert descriptor["port"] == 19580

    accepted = b.record_browser_observation(browser_observation(state))
    assert accepted["accepted"] is True
    assert accepted["availability_changed"] is False
    assert b._availability(state) == (True, "available")
    assert b.diagnostics()["cameras"]["cam"]["browser_observation"] is not None
    assert b.stream_descriptors()[0]["ready"] is True


def test_availability_withdraws_on_source_encoder_or_api_failure():
    b = bridge()
    state = mark_publisher_ready(b._cameras["cam"])
    assert b._availability(state) == (True, "available")

    state.source_ok = False
    assert b._availability(state)[0] is False
    state.source_ok = True
    state.api_ready = False
    assert b._availability(state)[0] is False
    state.api_ready = True
    state.api_video_ready = False
    assert b._availability(state)[0] is False
    state.api_video_ready = True
    state.generation_published_count = 0
    assert b._availability(state)[1] == "no_frame_published"
    state.generation_published_count = 1
    state.process.returncode = -15
    assert b._availability(state)[1] == "encoder_not_running"


def test_browser_observation_is_optional_evidence_and_is_validated():
    b = bridge()
    state = mark_publisher_ready(b._cameras["cam"])
    bad = browser_observation(state, endpoint="http://127.0.0.1:19580/wrong/whep")
    with pytest.raises(BrowserObservationError):
        b.record_browser_observation(bad)
    bad = browser_observation(state, decoded_frames=0)
    with pytest.raises(BrowserObservationError):
        b.record_browser_observation(bad)
    bad = browser_observation(state, time_source="wall_receipt_time")
    with pytest.raises(BrowserObservationError):
        b.record_browser_observation(bad)
    bad = browser_observation(state, clock_id="browser:unix")
    with pytest.raises(BrowserObservationError):
        b.record_browser_observation(bad)

    state.api_ready = False
    accepted = b.record_browser_observation(browser_observation(state))
    assert accepted["accepted"] is True
    assert b._availability(state)[0] is False

    state.generation = "gen-2"
    with pytest.raises(BrowserObservationError):
        b.record_browser_observation(browser_observation(state, publisher_generation="gen-1"))


def test_no_socket_or_ffmpeg_from_construction_and_health_getters(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("getter must not start I/O")

    monkeypatch.setattr(media_whep.subprocess, "Popen", forbidden)
    monkeypatch.setattr(media_whep.urllib.request, "urlopen", forbidden)
    b = bridge()
    assert b.diagnostics()["cameras"]["cam"]["state"] == "not_started"
    assert b.health()["started"] is False
    assert b.candidate_descriptors()[0]["ready"] is False
    assert b.stream_descriptors() == []
    assert calls == []


def test_api_probe_requires_ready_path_with_video_track(monkeypatch):
    b = bridge()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(
                {
                    "items": [
                        {
                            "name": "rap/rt-1/cam",
                            "ready": True,
                            "tracks": ["H264"],
                        }
                    ]
                }
            ).encode()

    monkeypatch.setattr(
        media_whep.urllib.request, "urlopen", lambda *args, **kwargs: Response()
    )
    b._probe_api()
    state = b._cameras["cam"]
    assert state.api_ready is True
    assert state.api_video_ready is True
    assert state.api_tracks == ("H264",)

    class AudioOnly(Response):
        def read(self):
            return json.dumps(
                {"items": [{"name": "rap/rt-1/cam", "ready": True, "tracks": ["Opus"]}]}
            ).encode()

    monkeypatch.setattr(
        media_whep.urllib.request, "urlopen", lambda *args, **kwargs: AudioOnly()
    )
    b._probe_api()
    assert state.api_ready is True
    assert state.api_video_ready is False
    state.process = FakeProcess()
    state.generation = "gen-1"
    state.generation_published_count = 1
    state.source_ok = True
    assert b._availability(state) == (False, "mediamtx_path_has_no_video_track")



def test_start_encoder_uses_argv_without_shell_and_owned_process(monkeypatch):
    b = bridge()
    state = b._cameras["cam"]
    calls = {}

    class WithFd(FakeStdin):
        def fileno(self):
            return 999

    process = FakeProcess()
    process.stdin = WithFd()

    def fake_popen(argv, **kwargs):
        calls["argv"] = argv
        calls["kwargs"] = kwargs
        return process

    monkeypatch.setattr(media_whep.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media_whep.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(media_whep.os, "set_blocking", lambda fd, flag: None)

    assert b._start_encoder(state) is True
    assert calls["kwargs"]["shell"] is False
    assert calls["kwargs"]["stdin"] is subprocess.PIPE
    assert calls["argv"][0] == "/usr/bin/ffmpeg"
    assert "libx264" in calls["argv"]
    assert state.generation.startswith(b._bridge_generation + ":cam:")
    assert state.process is process
    assert b._stop_encoder(state) is True
    assert state.process is None

def test_stop_encoder_closes_stdin_terminates_waits_and_reaps():
    b = bridge()
    state = b._cameras["cam"]
    process = FakeProcess()
    state.process = process

    assert b._stop_encoder(state) is True
    assert process.stdin.close_calls == 1
    assert process.terminated == 1
    assert process.waits
    assert state.process is None
    assert state.reaped is True
    assert state.barrier is False


def test_unreaped_encoder_blocks_replacement_and_close_reports_failure(monkeypatch):
    b = bridge()
    state = b._cameras["cam"]
    process = FakeProcess(reaps=False)
    state.process = process

    assert b._stop_encoder(state) is False
    assert state.process is process
    assert state.barrier is True
    assert "replacement blocked" in state.last_error

    monkeypatch.setattr(media_whep.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        media_whep.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not replace an unreaped encoder")
        ),
    )
    assert b._start_encoder(state) is False

    report = b.close()
    assert report["closed"] is False
    assert report["unreaped"] == ["cam"]
    assert state.process is process


def test_write_and_close_are_serialized_without_reusing_the_write_fd():
    b = bridge(write_timeout_s=30.0, close_timeout_s=0.5)
    state = b._cameras["cam"]
    read_fd, write_fd = os.pipe()
    stdin = os.fdopen(write_fd, "wb", buffering=0)
    os.set_blocking(write_fd, False)
    process = PipeProcess(stdin, read_fd)
    state.process = process
    errors = []

    def writer():
        try:
            b._write_all(state, process, b"j" * (1 << 20))
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    deadline = time.monotonic() + 2.0
    while thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert thread.is_alive(), "writer should be blocked on the unread pipe"

    started = time.monotonic()
    assert b._stop_encoder(state) is True
    assert time.monotonic() - started < 1.0
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], (BrokenPipeError, TimeoutError))
    assert stdin.closed
    assert state.process is None

    # If the closed fd number is reused for another pipe, the stale writer must
    # never write JPEG bytes into it. The generation/closed-stdin guard raises
    # before fileno() is touched.
    new_read, new_write = os.pipe()
    state.process = process
    with pytest.raises(BrokenPipeError):
        b._write_all(state, process, b"stale-jpeg")
    os.set_blocking(new_read, False)
    try:
        leaked = os.read(new_read, 64)
    except BlockingIOError:
        leaked = b""
    assert leaked == b""
    os.close(new_read)
    os.close(new_write)


def test_blocked_writer_defers_unsafe_close_and_keeps_reaping_barrier():
    b = bridge(write_timeout_s=30.0, close_timeout_s=0.05)
    state = b._cameras["cam"]
    read_fd, write_fd = os.pipe()
    stdin = os.fdopen(write_fd, "wb", buffering=0)
    os.set_blocking(write_fd, False)
    process = PipeProcess(stdin, read_fd)
    process.terminate = lambda: None  # does not wake the pipe writer
    state.process = process
    errors = []

    def writer():
        try:
            b._write_all(state, process, b"j" * (1 << 20))
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    deadline = time.monotonic() + 2.0
    while thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert thread.is_alive()

    started = time.monotonic()
    assert b._stop_encoder(state) is False
    assert time.monotonic() - started < 0.5
    assert state.barrier is True
    assert state.process is process
    assert not stdin.closed, "stdin must stay open while the writer owns it"
    assert "writer did not stop" in state.last_error

    os.close(read_fd)
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert errors
    stdin.close()


def test_write_timeout_reports_wait_and_total_duration_without_hiding_failure():
    b = bridge(write_timeout_s=0.01)
    state = b._cameras["cam"]
    read_fd, write_fd = os.pipe()
    stdin = os.fdopen(write_fd, "wb", buffering=0)
    os.set_blocking(write_fd, False)
    process = PipeProcess(stdin, read_fd)
    state.process = process
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        b._write_all(state, process, b"j" * (1 << 20))
    elapsed = time.monotonic() - started
    assert 0.007 <= elapsed < 1.0
    row = b.diagnostics()["cameras"]["cam"]
    assert row["last_write_backpressure_ms"] >= 5
    assert row["last_write_duration_ms"] >= row["last_write_backpressure_ms"]
    assert row["max_backpressure_wait_ms"] >= 5
    assert row["backpressure_wait_count"] == 1
    assert row["write_timeout_s"] == 0.01
    assert row["stop_count"] == 0
    stdin.close()
    os.close(read_fd)


def test_publish_thread_writes_successive_real_frames_without_dying(monkeypatch):
    stamp = time.time_ns()
    source = [frame(timestamp_unix_ns=stamp), frame(timestamp_unix_ns=stamp + 1)]
    b = bridge(fps=240)
    state = b._cameras["cam"]
    state.getter = lambda: source[min(state.capture_count, 1)]
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    process = PipeProcess(os.fdopen(write_fd, "wb", buffering=0), read_fd)
    state.process = process
    state.generation = "generation-one"
    thread = threading.Thread(target=b._publish_loop, args=("cam",))
    thread.start()
    deadline = time.monotonic() + 2
    while state.published_count < 2 and time.monotonic() < deadline:
        assert thread.is_alive(), "publisher must survive more than its first frame"
        time.sleep(.002)
    b._stop_event.set()
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert state.published_count == 2
    assert state.last_write_backpressure_ms is not None
    assert state.source_ok is True
    process.stdin.close()
    os.close(read_fd)


def test_encoder_stderr_tail_is_bounded_drained_and_sanitized():
    raw = (
        b"rtsp://user:pass@127.0.0.1:19520/rap/rt/cam: 404 Not Found\n"
        b"password=hunter2\n" + b"x" * 10000 + b"\nlast relevant cause\n"
    )
    tail = media_whep._sanitize_stderr(raw)
    assert "404 Not Found" in tail
    assert "last relevant cause" in tail
    assert "rtsp://" not in tail
    assert "hunter2" not in tail
    assert len(tail) <= 2048

    b = bridge()
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb", buffering=0)
    capture = media_whep._StderrCapture(process=object(), generation="gen-1")
    thread = threading.Thread(target=b._drain_stderr, args=(stream, capture))
    thread.start()
    os.write(write_fd, b"a" * 5000 + b"\nrtsp://user:pass@host/x: deny\n")
    os.close(write_fd)
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    drained = capture.snapshot()
    assert "deny" in drained
    assert "rtsp://" not in drained
    assert len(capture.tail) <= media_whep._STDERR_TAIL_BYTES
    stream.close()


def _local_ffmpeg_argv(ffmpeg, out, *, wallclock):
    argv = build_ffmpeg_argv(
        ffmpeg, "rtsp://127.0.0.1:1/rap/rt/cam", 15
    )
    assert argv[-5:-3] == ["-f", "rtsp"]
    argv = argv[:-5]
    if not wallclock:
        for flag, value in (
            ("-use_wallclock_as_timestamps", "1"),
            ("-vsync", "vfr"),
        ):
            index = argv.index(flag)
            assert argv[index : index + 2] == [flag, value]
            del argv[index : index + 2]
    return argv + ["-f", "matroska", out]


def _probe_packet_span(ffprobe, path):
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    packets = json.loads(result.stdout).get("packets", [])
    pts = [float(packet["pts_time"]) for packet in packets if "pts_time" in packet]
    assert len(pts) >= 2
    return pts[-1] - pts[0]


def _run_pipe_timeline(ffmpeg, jpeg, out, *, wallclock, count=12, interval=0.2):
    argv = _local_ffmpeg_argv(ffmpeg, str(out), wallclock=wallclock)
    process = subprocess.Popen(argv, stdin=subprocess.PIPE)
    start = time.monotonic()
    write_times = []
    try:
        for index in range(count):
            target = start + index * interval
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            write_times.append(time.monotonic() - start)
            process.stdin.write(jpeg)
            process.stdin.flush()
    finally:
        process.stdin.close()
    assert process.wait(timeout=30) == 0
    return write_times[-1] - write_times[0]


@pytest.mark.skipif(
    not os.environ.get("RAP_WHEP_REAL_JPEG"),
    reason="set RAP_WHEP_REAL_JPEG to an actual acquired JPEG to run CPU ffmpeg",
)
def test_actual_ffmpeg_wallclock_preserves_wall_intervals_for_real_jpeg(tmp_path):
    ffmpeg = os.environ.get("RAP_WHEP_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    ffprobe = os.environ.get("RAP_WHEP_FFPROBE") or shutil.which("ffprobe")
    if not ffprobe:
        candidate = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
        ffprobe = candidate if os.path.exists(candidate) else None
    if not ffprobe:
        pytest.skip("ffprobe is not installed")

    jpeg = Path(os.environ["RAP_WHEP_REAL_JPEG"]).read_bytes()
    media_whep._jpeg_bytes(jpeg)
    baseline_write_span = _run_pipe_timeline(
        ffmpeg, jpeg, tmp_path / "baseline.mkv", wallclock=False
    )
    fixed_write_span = _run_pipe_timeline(
        ffmpeg, jpeg, tmp_path / "wallclock.mkv", wallclock=True
    )
    regular_write_span = _run_pipe_timeline(
        ffmpeg,
        jpeg,
        tmp_path / "regular.mkv",
        wallclock=True,
        interval=1 / 15,
    )
    baseline_pts = _probe_packet_span(ffprobe, tmp_path / "baseline.mkv")
    fixed_pts = _probe_packet_span(ffprobe, tmp_path / "wallclock.mkv")
    regular_pts = _probe_packet_span(ffprobe, tmp_path / "regular.mkv")
    assert baseline_write_span > 1.5
    assert fixed_write_span > 1.5
    assert baseline_pts < baseline_write_span * 0.6
    assert fixed_pts > baseline_pts * 2.5
    assert abs(fixed_pts - fixed_write_span) <= 0.4
    assert abs(regular_pts - regular_write_span) <= 0.3


def test_public_descriptor_and_diagnostics_sanitize_encoder_stderr():
    b = bridge()
    state = mark_publisher_ready(b._cameras["cam"], generation="gen-1")
    state.encoder_stderr_generation = "gen-1"
    state.encoder_stderr_tail = (
        "rtsp://user:pass@127.0.0.1:19520/rap/rt/cam: 404 Not Found\n"
        "password=hunter2\ncodec not found"
    )
    descriptor = b.candidate_descriptors()[0]
    view = descriptor["encoder_stderr"]
    assert view["generation"] == "gen-1"
    assert "404 Not Found" in view["tail"]
    assert "codec not found" in view["tail"]
    assert "rtsp://" not in view["tail"]
    assert "hunter2" not in view["tail"]
    diagnostics = b.diagnostics()["cameras"]["cam"]
    assert diagnostics["encoder_stderr_generation"] == "gen-1"
    assert "rtsp://" not in diagnostics["encoder_stderr_tail"]


def test_source_paced_publisher_writes_each_capture_once(monkeypatch):
    frames = iter([7, 7, 7, 8])
    b = bridge(source_paced=True)
    state = b._cameras["cam"]
    def latest():
        sequence = next(frames, None)
        if sequence is None:
            b._stop_event.set()
            return frame(capture_sequence=8)
        return frame(capture_sequence=sequence)
    state.getter = latest
    state.process = FakeProcess()
    monkeypatch.setattr(b, "_write_all", lambda *_: None)
    monkeypatch.setattr(b._stop_event, "wait", lambda *_: None)
    b._publish_loop("cam")
    assert state.published_count == 2
    assert state.duplicate_count >= 2
