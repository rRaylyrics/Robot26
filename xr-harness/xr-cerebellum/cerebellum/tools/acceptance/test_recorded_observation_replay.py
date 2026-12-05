import base64
from pathlib import Path
from unittest.mock import patch
import pytest
import types
from recorded_observation_replay import decode_jpeg, snapshot_at, load_window


def props(task="run-test"):
    return {"frame_id": task, "timestamp_unix_ms": 1700000000123,
            "timestamp_source": "receive_wallclock"}


def snapshot(state_gripper=1.2):
    return {"task_id": "run-test", "sequence": 6, "timestamp_unix_ms": 1700000000010,
            "images": {f"camera_{camera}": props(f"{camera}:6") for camera in ("front", "left", "right")},
            "state": {"right": {"gripper": state_gripper}}}


def test_decode_only_reads_named_video_at_requested_time(tmp_path):
    commands = []
    def check_output(command, **kwargs):
        assert kwargs["stdin"] is not None
        commands.append(command)
        return b"\xff\xd8jpeg"
    with patch("subprocess.check_output", side_effect=check_output):
        assert decode_jpeg(tmp_path, "right", 11.25) == base64.b64encode(b"\xff\xd8jpeg").decode("ascii")
    assert str(tmp_path / "right.mp4") in commands[-1]
    assert commands[-1][-1] == "-"


@pytest.mark.parametrize("camera", ["depth", "audio"])
def test_no_unknown_channels(camera, tmp_path):
    with pytest.raises(ValueError, match="unknown"):
        decode_jpeg(tmp_path, camera, 0)


def test_every_camera_keeps_its_own_timestamp_and_identity(tmp_path):
    samples = [(1700000000.010, snapshot(0.91))]
    with patch("recorded_observation_replay.decode_jpeg", return_value="jpeg"):
        snap = snapshot_at(tmp_path, 7.0, samples=samples, epoch=1700000000.0)
    assert snap["observation_id"] == "artifact-run-test:6"
    assert snap["front_ts_unix_ms"] == snap["left_ts_unix_ms"] == snap["right_ts_unix_ms"]
    for camera in ("front", "left", "right"):
        assert snap[camera + "_frame_id"] == f"{camera}:6"


def test_missing_media_fails_closed_not_copy_another_path(tmp_path):
    with pytest.raises(RuntimeError, match="unable to decode"):
        with patch("subprocess.check_output", return_value=b""):
            decode_jpeg(tmp_path, "left", 5)


def test_parse_bad_media_or_fps_rejects_not_run(tmp_path):
    with pytest.raises(ValueError):
        load_window(tmp_path, since_s=3, until_s=1)
    with pytest.raises(ValueError):
        load_window(tmp_path, since_s=0, until_s=1, fps=8)


def test_state_data_never_becomes_live_telemetry(tmp_path):
    with patch("recorded_observation_replay.decode_jpeg", return_value="jpeg"):
        snap = snapshot_at(tmp_path, 1.0,
                          samples=[(1.0, snapshot())], epoch=0,
                          observation_id="offline-run-A")
    assert snap["observation_id"] == "offline-run-A"
    assert snap["state"]["right"]["gripper"] == 1.2
