import pytest
import json
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import bag_export_queue
import platform_recording
import recordings
from finalize_queue import FinalizeQueue
from recording_cpu import CaptureBudget


def test_capture_cpu_budget_counts_encoder_and_is_shared():
    wall, cpu, archive = [0], [0], [0]
    used = []
    budget = CaptureBudget(clock=lambda: wall[0], cpu_clock=lambda: cpu[0])

    def enter():
        return budget.group(50, lambda: archive[0], used.append)

    competitor = []
    with enter() as allowed:
        assert allowed
        with enter() as nested:
            assert nested
        def contend():
            with enter() as admitted:
                competitor.append(admitted)
        other = threading.Thread(target=contend)
        other.start()
        other.join()
        cpu[0], archive[0], wall[0] = 10, 20, 35
    assert competitor == [False]
    assert used == [30]
    wall[0] = 59
    with enter() as allowed:
        assert not allowed
    wall[0] = 60
    with enter() as allowed:
        assert allowed


def test_frame_clock_keeps_fractional_budget_after_a_skipped_frame():
    wall, cpu = [0], [0]
    budget = CaptureBudget(clock=lambda: wall[0], cpu_clock=lambda: cpu[0])
    admitted = []
    for frame in range(120):
        wall[0] = frame * 33_333_333
        with budget.group(50, lambda: 0, lambda used: None) as allowed:
            if allowed:
                cpu[0] += 20_000_000
                admitted.append(frame)
    # At 20 ms of CPU per group, half a core can sustain 25 Hz.
    assert 98 <= len(admitted) <= 101


def test_cpu_limited_cohort_is_counted_without_writing(tmp_path, monkeypatch):
    monkeypatch.setenv("CEREBELLUM_RECORDING_CPU_PERCENT", "35")
    budget = CaptureBudget(clock=lambda: 0, cpu_clock=iter([0, 12]).__next__)
    monkeypatch.setattr(platform_recording, "capture_budget", budget)
    recorder = platform_recording.PlatformRecorder(
        "run-test-budget", "127.0.0.1:50055", str(tmp_path))
    with recorder._capture_cpu(3) as allowed:
        assert allowed
    with recorder._capture_cpu(3) as allowed:
        assert not allowed
    meta = recorder.metadata()
    assert meta["recording_policy"]["cpu_limit_percent_of_one_core"] == 35
    assert meta["capture_phases"]["active"]["cpu_budget_skipped_frames"] == 3
    assert list(recorder.samples_root.iterdir()) == []


def test_source_cohort_waits_for_budget_without_counting_drop(tmp_path, monkeypatch):
    wall, cpu = [0], [0]
    budget = CaptureBudget(clock=lambda: wall[0], cpu_clock=lambda: cpu[0])
    monkeypatch.setattr(platform_recording, "capture_budget", budget)
    recorder = platform_recording.PlatformRecorder(
        "run-test-source", "127.0.0.1:50055", str(tmp_path))
    with recorder._capture_cpu(3) as allowed:
        assert allowed
        cpu[0] = 10
    def advance(_interval):
        wall[0] = 100
        return False
    monkeypatch.setattr(recorder.stop_event, "wait", advance)
    with recorder._capture_cpu(3, wait=True) as allowed:
        assert allowed
    active = recorder.metadata()["capture_phases"]["active"]
    assert active["cpu_budget_delayed_groups"] == 1
    assert "cpu_budget_skipped_groups" not in active


def test_pause_keyframe_budget_and_resume_boundary(tmp_path, monkeypatch):
    held = False
    clock = [5.0]
    monkeypatch.setattr(platform_recording, "time", SimpleNamespace(
        monotonic=lambda: clock[0], time=lambda: clock[0] + 1000))
    recorder = platform_recording.PlatformRecorder(
        "run-pause", "127.0.0.1:50055", str(tmp_path),
        pause_probe=lambda: held, sparse_pause=True)
    assert recorder._capture_phase() == (False, False)
    held = True
    clock[0] = 6.0
    assert recorder._capture_phase() == (True, False)
    recorder._capture_committed({"capture_phase": "paused", "images": {}})
    clock[0] = 7.9
    assert recorder._capture_phase() == (False, True)
    clock[0] = 8.1
    assert recorder._capture_phase() == (False, False)
    held = False
    clock[0] = 8.2
    assert recorder._capture_phase() == (True, False)
    assert recorder._pause_boundary_mono == 8.2
    assert recorder.metadata()["capture_phases"]["paused"]["samples"] == 1


def test_collect_moves_committed_tree_and_reads_each_sample_once(tmp_path, monkeypatch):
    source = tmp_path / ".capture" / "samples"
    sample = source / "sample-1000-000001"
    sample.mkdir(parents=True)
    arm = {"end_pose": [1, 2, 3, 0, 0, 0, 1], "gripper": 0.5}
    (sample / "sample.json").write_text(json.dumps({
        "state": {"timestamp_unix_ms": 1000, "left": arm, "right": arm}}))
    inode = source.stat().st_ino
    read = recordings.json_store.read_dict
    opened = []

    def counted(path):
        opened.append(path)
        return read(path)

    monkeypatch.setattr(recordings.json_store, "read_dict", counted)
    ctx = {"package_dir": str(tmp_path), "started_ms": 1000, "sample_root": str(source),
           "platform_recording": {"committed_samples": [sample.name], "worker_stopped": True}}
    rows = recordings._copy_task_frames(ctx, 1100, trajectory_source="platform_observation_state")
    assert opened == [str(tmp_path / rows[0]["path"] / "sample.json")]
    assert not source.exists()
    assert (tmp_path / "frames").stat().st_ino == inode
    assert json.loads((tmp_path / "measured_trajectory.jsonl").read_text())["left_pose"] == arm["end_pose"]


@pytest.mark.parametrize("existing_raw_bag", [False, True])
def test_requested_bag_survives_queue_reload_and_exports_once(tmp_path, monkeypatch, existing_raw_bag):
    package = tmp_path / "run-deferred"
    sample = package / "frames" / "sample-1000-000001"
    sample.mkdir(parents=True)
    for camera in ("front", "left", "right"):
        (sample / f"camera_{camera}.jpg").write_bytes(b"jpeg-test-data")
    (sample / "sample.json").write_text('{"timestamp_unix_ms":1000}')
    manifest = {
        "status": "ready", "task_id": package.name, "record_video": True,
        "record_request_id": "generation-a", "instruction": "fixture",
        "started_at_unix_ms": 1000, "ended_at_unix_ms": 1001,
        "bag_export": {"mode": "on_demand"},
    }
    original = package / f"cerebellum_{package.name}.tar"
    if existing_raw_bag:
        original.write_bytes(b"published original artifact")
        manifest["standard_bag"] = {
            "ok": True, "file": original.name, "size_bytes": original.stat().st_size,
            "topics": {"/cerebellum/source/camera_front/image_raw": 1},
        }
        assert bag_export_queue.ready_file(package, manifest, include_legacy=True) == str(original)
        assert bag_export_queue.ready_file(package, manifest) is None
    path = package / "manifest.json"
    path.write_text(json.dumps(manifest))
    (package / "state.json").write_text(json.dumps({
        "samples": [{"path": str(sample.relative_to(package)), "timestamp_unix_ms": 1000}]}))
    queue_dir = tmp_path / "queue"
    monkeypatch.setattr(recordings, "_watermark_check_async", lambda: None)
    monkeypatch.setattr(bag_export_queue, "_idle_probe", None)
    monkeypatch.setattr(bag_export_queue, "_queue",
                        bag_export_queue._ExportQueue(queue_dir, worker=bag_export_queue._export))
    code, payload = bag_export_queue.request(package.name, str(package), manifest)
    assert (code, payload["state"]) == (202, "pending")
    assert list(package.glob("*.tar")) == ([original] if existing_raw_bag else [])
    queue = bag_export_queue._ExportQueue(queue_dir, worker=bag_export_queue._export)
    monkeypatch.setattr(bag_export_queue, "_queue", queue)
    assert queue.drain_once() == 1
    written = json.loads(path.read_text())
    assert written["status"] == "ready"
    target = Path(bag_export_queue.ready_file(package, written))
    if existing_raw_bag:
        assert target.name.endswith("-compact.tar")
        assert original.read_bytes() == b"published original artifact"
    first_stat = target.stat()
    with tarfile.open(target) as archive:
        assert any(name.endswith("/metadata.yaml") for name in archive.getnames())
    assert bag_export_queue.request(package.name, str(package), written)[0] == 200
    assert queue.drain_once() == 0
    assert target.stat().st_mtime_ns == first_stat.st_mtime_ns


def test_single_task_drain_preserves_paused_backlog(tmp_path):
    handled = []
    queue = FinalizeQueue(tmp_path / "queue",
                          worker=lambda task, _path: handled.append(task) or {"ok": True})
    queue.enqueue("run-old", tmp_path / "old")
    queue.enqueue("run-new", tmp_path / "new")
    queue.pause()
    assert queue.drain_once() == 0
    assert queue.drain_once(task_id="run-new") == 1
    assert handled == ["run-new"]
    assert queue.item("run-old")["state"] == "pending"
    assert queue.status()["paused"]


def test_historical_hold_persists_and_new_recordings_finalize(tmp_path):
    handled = []

    def work(task_id, _path):
        handled.append(task_id)
        return {"ok": True}

    queue_path = tmp_path / "queue"
    queue = FinalizeQueue(queue_path, worker=work)
    queue.enqueue("run-old", tmp_path / "old")
    queue.set_held(["run-old"], True)
    queue = FinalizeQueue(queue_path, worker=work)
    queue.enqueue("run-new", tmp_path / "new")
    assert queue.drain_once(limit=1) == 1
    assert handled == ["run-new"]
    assert queue.item("run-old")["held"]
    assert queue.drain_once(task_id="run-old") == 1
    assert handled == ["run-new", "run-old"]
