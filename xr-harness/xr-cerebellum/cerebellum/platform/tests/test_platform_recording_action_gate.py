"""PlatformRecorder real write path with an evidence-gated action buffer."""
import json
import sys
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import action_recording  # noqa: E402
from platform_recording import PlatformRecorder  # noqa: E402


class _Value:
    def __init__(self, number=None, text=None):
        self.number_value = number if number is not None else 0
        self.string_value = text or ""
        self.kind = "number_value" if number is not None else "string_value"

    def WhichOneof(self, _name):
        return self.kind


class _Struct:
    def __init__(self, **fields):
        self.fields = fields


class _Action:
    def __init__(self, request_id, result):
        self.request_id = request_id
        self.action_id = ""
        self.status = "running"
        self.published_steps = 0
        self.result = result


class _Event:
    def __init__(self, result):
        self.type = "chunk_window"
        self.action = _Action("req-1", result)


class _Image:
    def __init__(self, timestamp):
        self.data = b"fake-jpeg-bytes"
        self.frame_id = "frame-1"
        self.timestamp_unix_ms = timestamp
        self.timestamp_source = "obs"


class _Obs:
    def __init__(self, timestamp):
        self.timestamp_unix_ms = timestamp
        self.camera_front = _Image(timestamp)
        self.camera_left = _Image(timestamp)
        self.camera_right = _Image(timestamp)


class _Input:
    def __init__(self, request_id):
        self.request_id = request_id
        self.chunk = type("Chunk", (), {"stream_id": ""})()


class _FailedEvent:
    def __init__(self, clock="obs", timestamp=2_000_000):
        self.type = "failed"
        self.action = _Action("req-u", _Struct(
            first_command_unix_ms=_Value(number=timestamp),
            last_command_unix_ms=_Value(number=timestamp),
            clock_id=_Value(text=clock)))
        self.action.status = "failed"


def test_failed_with_source_bounds_commits_uncertain_sample(tmp_path):
    buffer = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 3000, pre_roll_ms=0, post_roll_ms=0)
    recorder = PlatformRecorder(
        "rec-uncertain", "127.0.0.1:1", str(tmp_path),
        action_buffer=buffer)
    buffer.observe("ep", "publish", _Input("req-u"))
    assert recorder._write_sample(0, _Obs(2_000_000), None, started_s=0.0,
                                  frames_in_payload=0) is True
    buffer.observe("ep", "event", _FailedEvent())
    buffer.drain()
    sample_dirs = list((tmp_path / ".platform_capture" / "samples").glob("sample-*"))
    assert len(sample_dirs) == 1
    meta = json.loads((sample_dirs[0] / "sample.json").read_text())
    assert meta["action"]["uncertain"] is True
    assert meta["action"]["confirmed"] is False
    assert meta["action"]["proof_level"] == "source_clock_uncertain"
    assert meta["action"]["coverage"] == "source"


def test_idle_draft_is_not_written_and_proven_draft_is_committed(tmp_path):
    buffer = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 9000, pre_roll_ms=0, post_roll_ms=0)
    recorder = PlatformRecorder(
        "rec-test", "127.0.0.1:1", str(tmp_path), action_buffer=buffer)
    obs = _Obs(1_000_000)
    # No action evidence yet: the frame is only a bounded draft.
    assert recorder._write_sample(0, obs, None, started_s=0.0,
                                  frames_in_payload=0) is True
    sample_dirs = list((tmp_path / ".platform_capture" / "samples").glob("sample-*"))
    assert sample_dirs == []
    assert buffer.report()["stats"]["committed_frames"] == 0

    # A same-clock chunk_window proves this source timestamp directly.
    result = _Struct(
        first_command_unix_ms=_Value(number=1_000_000),
        last_command_unix_ms=_Value(number=1_000_000),
        clock_id=_Value(text="obs"))
    buffer.observe("ep", "event", _Event(result))
    buffer.drain()
    sample_dirs = list((tmp_path / ".platform_capture" / "samples").glob("sample-*"))
    assert len(sample_dirs) == 1
    meta = json.loads((sample_dirs[0] / "sample.json").read_text())
    assert meta["action"]["physical"] is False
    assert meta["action"]["source_timestamp_ms"] == 1_000_000
    assert meta["action"]["match"] == "source_clock_same"

    # A new unproven draft is discarded at freeze, never written.
    assert recorder._write_sample(1, _Obs(1_100_000), None, started_s=0.0,
                                  frames_in_payload=0) is True
    recorder.freeze()
    sample_dirs = list((tmp_path / ".platform_capture" / "samples").glob("sample-*"))
    assert len(sample_dirs) == 1
    report = recorder.action_report()
    assert report["physical_motion_detected"] is False
    assert report["evidence_scope"] == "action_execution_command"
    assert report["stats"]["discarded_frames"] == 1
