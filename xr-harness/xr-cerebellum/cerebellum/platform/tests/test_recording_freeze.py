"""Fast recording freeze vs blocking recorder finish/stop.

These tests deliberately use controllable blocked acquisition/write gates.  A
freeze must return while the sampler is still stuck; the later finish() owns
joins, the consumed-state flush and the committed-sample snapshot.  The commit
lock is the only linearization point: committed pre-freeze samples survive, and
anything that loses the race (RPC in flight, queue pop, slow JPEG write) is
excluded.
"""
from __future__ import annotations

import collections
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import platform_recording as rec
import recordings
from cerebellum_robot.motion_pb2 import RobotObservation, RobotState
from observations.whep import _WhepConsumer
from observations.store import SourceKey, Store


def _state(stamp=1000):
    state = RobotState(timestamp_unix_ms=stamp, backend="fake")
    state.left.end_pose.extend([0.0] * 7)
    state.right.end_pose.extend([0.0] * 7)
    return state


def _observation(stamp=1000):
    obs = RobotObservation(timestamp_unix_ms=stamp)
    for camera in (obs.camera_front, obs.camera_left, obs.camera_right):
        camera.data = b"jpeg"
        camera.format = "jpeg"
        camera.timestamp_unix_ms = stamp
    return obs


def _whep_frame(camera, stamp):
    return {
        "camera": camera,
        "timestamp_unix_ms": stamp,
        "timestamp_source": "test",
        "clock_id": "test:clock",
        "frame_id": f"{camera}-{stamp}",
        "pts": stamp,
        "width": 16,
        "height": 12,
        "frame": object(),  # replaced by the patched JPEG encoder
    }


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    result = rec.PlatformRecorder("freeze-test", "127.0.0.1:1", str(tmp_path))
    result.whep = SimpleNamespace(
        whep_urls={"front": "u", "left": "u", "right": "u"},
        stats=lambda: {"transport": "test"},
        stop=lambda: None,
    )
    monkeypatch.setattr(rec, "_whep_frame_jpeg", lambda frame, policy: b"jpeg")
    return result


def test_freeze_is_fast_while_rpc_acquisition_is_blocked_and_finish_joins(
        tmp_path, monkeypatch):
    recorder = rec.PlatformRecorder("blocked-rpc", "127.0.0.1:1", str(tmp_path))
    entered = threading.Event()
    release = threading.Event()

    def read_state():
        entered.set()
        assert release.wait(5.0)
        return _state()

    def read_obs():
        assert release.wait(5.0)
        return _observation()

    monkeypatch.setattr(rec, "_whep_enabled", lambda: False)
    monkeypatch.setattr(rec, "_stream_enabled", lambda: False)
    monkeypatch.setattr(recorder, "_read_state", read_state)
    monkeypatch.setattr(recorder, "_read_obs", read_obs)

    recorder.start()
    try:
        assert entered.wait(2.0)
        started = time.monotonic()
        frozen = recorder.freeze()
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, elapsed
        assert frozen["frozen"] is True
        assert frozen["freeze_ms"] == recorder.metadata()["freeze_ms"]
        assert recorder.stop_event.is_set()
        # The worker is still inside the blocked RPC: freeze must not join it.
        assert recorder.worker.is_alive()
    finally:
        release.set()

    result = recorder.finish()
    assert result["worker_stopped"] is True
    assert result["sample_count"] == 0
    assert result["committed_samples"] == []
    assert result["ended_at_unix_ms"] == result["freeze_ms"]
    assert not list(recorder.samples_root.glob("*/sample.json"))


def test_freeze_is_fast_while_slow_write_is_in_flight_and_late_sample_is_excluded(
        recorder, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original_write = Path.write_bytes

    def blocked_write(path, data):
        if path.name == "camera_front.jpg":
            entered.set()
            assert release.wait(5.0)
        return original_write(path, data)

    monkeypatch.setattr(Path, "write_bytes", blocked_write)
    outcome = {}

    def flush():
        outcome["sequence"] = recorder._flush_whep_batch(
            0, [_whep_frame("front", 1000)])

    thread = threading.Thread(target=flush)
    thread.start()
    try:
        assert entered.wait(2.0)
        started = time.monotonic()
        recorder.freeze()
        elapsed = time.monotonic() - started
        # The slow JPEG write is not under _freeze_lock.
        assert elapsed < 0.5, elapsed
    finally:
        release.set()
        thread.join(5.0)
    assert not thread.is_alive()
    assert outcome["sequence"] == 0
    assert recorder.samples == 0
    assert not list(recorder.samples_root.glob("*/sample.json"))

    result = recorder.finish()
    assert result["sample_count"] == 0
    assert result["committed_samples"] == []


def test_committed_pre_freeze_sample_is_kept_and_late_batch_is_rejected(recorder):
    assert recorder._flush_whep_batch(0, [_whep_frame("front", 1000)]) == 1
    committed = [path.parent.name for path in
                 recorder.samples_root.glob("*/sample.json")]
    assert len(committed) == 1
    assert json.loads(
        next(recorder.samples_root.glob("*/sample.json")).read_text()
    )["frame_source"] == "whep"

    recorder.freeze()
    # This is a pending frame popped after freeze (or an in-flight batch that
    # lost the commit race).  It must not create a second sample.
    assert recorder._flush_whep_batch(1, [_whep_frame("left", 2000)]) == 1
    assert recorder.samples == 1

    result = recorder.finish()
    assert result["sample_count"] == 1
    assert result["committed_samples"] == committed
    assert len(list(recorder.samples_root.glob("*/sample.json"))) == 1


def test_freeze_unsubscribes_shared_consumer_so_old_callback_is_isolated(tmp_path):
    class Producer:
        def __init__(self):
            self.whep_urls = {"front": "u", "left": "u", "right": "u"}
            self.unsubscribed = []

        def _unsubscribe(self, name):
            self.unsubscribed.append(name)

    producer = Producer()
    old = _WhepConsumer(producer, "record:old", maxlen=4)
    recorder = rec.PlatformRecorder("old", "127.0.0.1:1", str(tmp_path))
    recorder.whep = old

    recorder.freeze()
    assert old.closed is True
    assert producer.unsubscribed == ["record:old"]

    # A producer that already copied the consumer into its fan-out list still
    # hits `closed` and drops the frame.  A new task's consumer is unaffected.
    existing = list(old.frames)
    old._push({"camera": "front", "timestamp_unix_ms": 1})
    assert old.received == 0
    assert list(old.frames) == existing

    new = _WhepConsumer(producer, "record:new", maxlen=4)
    old._push({"camera": "front", "timestamp_unix_ms": 2})
    assert new.received == 0
    assert not new.frames


def test_freeze_does_not_join_self_built_whep_receiver(tmp_path):
    class Source:
        def __init__(self):
            self.whep_urls = {"front": "u", "left": "u", "right": "u"}
            self.stop_event = threading.Event()
            self.condition = threading.Condition()
            self.frames = collections.deque([{"camera": "front"}])
            self._consumer_lock = threading.Lock()
            self._consumers = {}
            self.stop_calls = 0

        def stop(self):
            # The blocking join belongs to finish(), not freeze().
            self.stop_calls += 1

        def stats(self):
            return {"transport": "whep"}

    source = Source()
    recorder = rec.PlatformRecorder("self-built", "127.0.0.1:1", str(tmp_path))
    recorder.whep = source

    recorder.freeze()
    assert source.stop_event.is_set()
    assert not source.frames
    assert source.stop_calls == 0

    recorder.finish()
    assert source.stop_calls == 1


def test_state_sampler_stops_after_freeze_and_does_not_loop(recorder, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocked_read():
        calls["n"] += 1
        entered.set()
        assert release.wait(5.0)
        return _state()

    monkeypatch.setattr(recorder, "_read_state", blocked_read)
    thread = threading.Thread(target=recorder._poll_state)
    thread.start()
    try:
        assert entered.wait(2.0)
        recorder.freeze()
    finally:
        release.set()
        thread.join(2.0)
    assert not thread.is_alive()
    # The in-flight read may finish, but stop_event prevents another poll.
    assert calls["n"] == 1


def test_repeated_finish_flushes_and_releases_lease_exactly_once(recorder):
    class Store:
        def __init__(self):
            self.releases = []

        def consumed_refs(self, *args, **kwargs):
            return []

        def release_archive_lease(self, address, token):
            self.releases.append(token)

    store = Store()
    recorder._shared_service = SimpleNamespace(store=store)
    recorder._archive_lease = "lease-once"

    first = recorder.finish()
    second = recorder.finish()

    assert store.releases == ["lease-once"]
    assert first["freeze_ms"] == second["freeze_ms"]
    assert first["ended_at_unix_ms"] == second["ended_at_unix_ms"]
    assert first["committed_samples"] == second["committed_samples"]
    assert first["worker_stopped"] is True


def test_repeated_finish_reports_same_stuck_worker_error_once(recorder):
    class StuckWorker:
        def join(self, timeout=None):
            return None

        def is_alive(self):
            return True

    recorder.worker = StuckWorker()
    first = recorder.finish()
    second = recorder.finish()

    assert first["worker_stopped"] is False
    assert second["worker_stopped"] is False
    assert first["error_count"] == second["error_count"]
    assert first["last_failure"]["stage"] == "worker_stop"
    assert second["last_failure"]["stage"] == "worker_stop"


def test_recording_freeze_keeps_recorder_for_finish_and_is_idempotent():
    class ModernRecorder:
        def __init__(self):
            self.freezes = 0
            self.finishes = 0
            self.stops = 0

        def freeze(self):
            self.freezes += 1
            return {"frozen": True, "freeze_ms": 12345, "sample_root": "root"}

        def finish(self):
            self.finishes += 1
            return {"sample_root": "root", "sample_count": 0,
                    "committed_samples": [], "worker_stopped": True}

        def stop(self):
            self.stops += 1
            return {}

    recorder = ModernRecorder()
    ctx = {"task_id": "freeze-ctx", "platform_recorder": recorder}
    assert recordings._recording_freeze(ctx) == 12345
    assert ctx["platform_recorder"] is recorder
    assert recorder.freezes == 1 and recorder.stops == 0
    assert recordings._recording_freeze(ctx) == 12345
    assert recorder.freezes == 1


def test_recording_freeze_legacy_recorder_keeps_blocking_fallback():
    class LegacyRecorder:
        def __init__(self):
            self.stops = 0

        def stop(self):
            self.stops += 1
            return {"sample_root": "legacy", "sample_count": 0}

    recorder = LegacyRecorder()
    ctx = {"task_id": "legacy-ctx", "platform_recorder": recorder}
    assert recordings._recording_freeze(ctx) is not None
    assert recorder.stops == 1
    assert "platform_recorder" not in ctx
    assert ctx["platform_recording"]["sample_root"] == "legacy"


def _store_with_consumed(payload=b"pose-old"):
    store = Store(clock=lambda: 0.0)
    key = SourceKey("robot-a", "slave_left", "state")
    epoch = store.begin(key)
    sample = store.publish(key, epoch, payload, timestamp_ns=1, clock_id="robot")
    token = store.acquire_archive_lease("robot-a")
    assert store.snapshot([key], timeout_s=0) == (sample,)
    return store, key, epoch, sample, token


def _recorder_with_store(tmp_path, name, store, token, *, address="robot-a"):
    recorder = rec.PlatformRecorder(name, address, str(tmp_path / name))
    recorder._shared_service = SimpleNamespace(store=store)
    recorder._archive_lease = token
    recorder._consumed_since = 0.0
    return recorder


def test_blocked_sidecar_io_does_not_delay_freeze_and_seal_releases_active_lease(
        tmp_path, monkeypatch):
    import builtins
    store, key, _epoch, sample, old_token = _store_with_consumed()
    recorder = _recorder_with_store(tmp_path, "old-sidecar", store, old_token)
    entered = threading.Event()
    release = threading.Event()
    original_open = builtins.open

    def blocked_open(path, *args, **kwargs):
        if str(path).endswith("consumed_states.jsonl"):
            entered.set()
            assert release.wait(5.0)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", blocked_open)
    thread = threading.Thread(target=recorder._flush_archive_consumed)
    thread.start()
    try:
        assert entered.wait(2.0)
        started = time.monotonic()
        frozen = recorder.freeze()
        elapsed = time.monotonic() - started
        # The sidecar writer is blocked inside file IO, not under freeze/state
        # locks or the archive sampling gate.
        assert elapsed < 0.5, elapsed
        assert frozen["archive_lease_sealed"] is True
        # The same-device next recorder can start while the old sidecar write
        # is still blocked; its budget/payloads remain sealed to the old owner.
        new_token = store.acquire_archive_lease("robot-a")
        assert new_token is not old_token
    finally:
        release.set()
        thread.join(5.0)
    assert not thread.is_alive()

    result = recorder.finish()
    entries = [
        json.loads(line) for line in
        (tmp_path / "old-sidecar" / "consumed_states.jsonl").read_text().splitlines()
    ]
    assert [entry["frame_id"] for entry in entries] == [sample.identity]
    assert result["archive_flush_pending"] is False
    assert store.archive_leases["robot-a"] is new_token
    assert old_token not in store.sealed_archives
    store.release_archive_lease("robot-a", new_token)


def test_old_frozen_recorder_never_reads_or_acks_new_generation_selections(tmp_path):
    store, key, epoch, old_sample, old_token = _store_with_consumed()
    old = _recorder_with_store(tmp_path, "old-generation", store, old_token)
    frozen = old.freeze()
    assert frozen["archive_lease_sealed"] is True

    # A new recording on the same device/connection immediately acquires the
    # active lease and consumes a new physical state.
    new_token = store.acquire_archive_lease("robot-a")
    new_sample = store.publish(key, epoch, b"pose-new", timestamp_ns=2,
                               clock_id="robot")
    assert store.snapshot([key], timeout_s=0) == (new_sample,)
    new_refs = store.consumed_refs([key], connection="robot-a")
    assert [ref.payload for ref in new_refs] == [b"pose-new"]

    # Old finish flushes only its sealed immutable refs.  It must not query the
    # store again after freeze, so the new generation's selection survives.
    result = old.finish()
    entries = [
        json.loads(line) for line in
        (tmp_path / "old-generation" / "consumed_states.jsonl").read_text().splitlines()
    ]
    assert [entry["frame_id"] for entry in entries] == [old_sample.identity]
    assert [entry["payload_b64"] for entry in entries] == ["cG9zZS1vbGQ="]
    assert store.consumed_refs([key], connection="robot-a") == tuple(new_refs)
    assert store.archive_leases["robot-a"] is new_token
    assert old_token not in store.sealed_archives
    assert result["archive_flush_pending"] is False

    # Both exact payloads stayed correct: old was archived, new remains owned
    # by the new generation until it releases its lease.
    store.release_archive_lease("robot-a", new_token)
    assert store._consumed_count == 0 and store._consumed_bytes == 0


def test_blocked_rename_is_admitted_before_freeze_and_preserves_sample(
        recorder, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original_replace = rec.os.replace

    def blocked_replace(src, dst):
        if Path(dst).name == "sample.json":
            entered.set()
            assert release.wait(5.0)
        return original_replace(src, dst)

    monkeypatch.setattr(rec.os, "replace", blocked_replace)
    outcome = {}
    thread = threading.Thread(
        target=lambda: outcome.setdefault(
            "sequence", recorder._flush_whep_batch(
                0, [_whep_frame("front", 1000)])))
    thread.start()
    try:
        assert entered.wait(2.0)
        started = time.monotonic()
        frozen = recorder.freeze()
        elapsed = time.monotonic() - started
        # Admission happened before the blocking rename; freeze must not wait
        # on that rename lock because the writer released it first.
        assert elapsed < 0.5, elapsed
        assert frozen["admitted_sample_count"] == 1
    finally:
        release.set()
        thread.join(5.0)
    assert not thread.is_alive()

    result = recorder.finish()
    assert result["sample_count"] == 1
    assert result["committed_samples"] == result["admitted_samples"]
    assert result["pending_commit_samples"] == []
    assert list(recorder.samples_root.glob("*/sample.json"))


def test_bounded_finish_reports_blocked_admitted_rename_without_late_manifest_entry(
        recorder, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original_replace = rec.os.replace

    def blocked_replace(src, dst):
        if Path(dst).name == "sample.json":
            entered.set()
            assert release.wait(5.0)
        return original_replace(src, dst)

    monkeypatch.setattr(rec.os, "replace", blocked_replace)
    monkeypatch.setattr(recorder, "_worker_join_timeout", lambda: 0.05)
    thread = threading.Thread(
        target=lambda: recorder._flush_whep_batch(
            0, [_whep_frame("front", 1000)]))
    recorder.worker = thread
    thread.start()
    try:
        assert entered.wait(2.0)
        started = time.monotonic()
        result = recorder.finish()
        elapsed = time.monotonic() - started
        # Bounded join + fixed admitted snapshot: no unbounded wait for the
        # rename, and the late physical file cannot enter the committed set.
        assert elapsed < 1.5, elapsed
        assert result["worker_stopped"] is False
        assert result["sample_count"] == 0
        assert result["committed_samples"] == []
        assert len(result["pending_commit_samples"]) == 1
        assert any(event["stage"] == "sample_commit_pending"
                   for event in result["failures"])
    finally:
        release.set()
        thread.join(5.0)
    assert not thread.is_alive()
    # The writer eventually completed a physical rename, but the finished
    # manifest stays fixed and honest: it is still not a committed sample.
    assert list(recorder.samples_root.glob("*/sample.json"))
    assert recorder.finish()["committed_samples"] == []


def test_bounded_finish_does_not_wait_for_blocked_archive_io_lock_and_keeps_sealed_owner(
        tmp_path):
    store, _key, _epoch, _sample, token = _store_with_consumed()
    recorder = _recorder_with_store(tmp_path, "stuck-writer", store, token)

    class StuckWorker:
        def __init__(self):
            self.alive = True

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return self.alive

    worker = StuckWorker()
    recorder.worker = worker
    recorder.timeout_s = 0.01
    recorder.freeze()
    assert store.archive_leases.get("robot-a") is None
    assert token in store.sealed_archives

    # Hold the sidecar IO lock as a blocked writer would.
    assert recorder._archive_io_lock.acquire(timeout=1.0)
    try:
        started = time.monotonic()
        result = recorder.finish()
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, elapsed
    finally:
        recorder._archive_io_lock.release()

    assert result["worker_stopped"] is False
    assert result["archive_flush_pending"] is True
    assert any(event["stage"] == "worker_stop"
               for event in result["failures"])
    # Ownership and provenance stay with the old owner while its writer may
    # still mutate the package.  A new same-task generation is rejected.
    assert token in store.sealed_archives
    assert store.archive_leases.get("robot-a") is None

    # Once the writer is really gone, the next finish flushes and releases.
    worker.alive = False
    result = recorder.finish()
    assert result["worker_stopped"] is True
    assert result["archive_flush_pending"] is False
    assert token not in store.sealed_archives
    assert not store.archive_leases


def test_same_task_rerun_is_rejected_while_old_generation_finalizes(tmp_path,
                                                                   monkeypatch):
    monkeypatch.setattr(recordings, "RECORDINGS_ROOT", str(tmp_path / "packages"))
    monkeypatch.setattr(recordings, "RUNS_ROOT", str(tmp_path / "runs"))
    task = "same-task-generation"
    token = "generation-old"
    package = Path(recordings._recording_dir(task))
    package.mkdir(parents=True)
    (package / "manifest.json").write_text(json.dumps({
        "schema_version": 1, "task_id": task, "record_request_id": token,
        "status": "finalizing", "recording": True,
    }), encoding="utf-8")
    (package / "sentinel").write_text("old-generation", encoding="utf-8")
    recordings._recording_generation_begin(task, token, str(package))
    recordings._recording_generation_finalize_start(task, token)

    with pytest.raises(recordings.RecordingGenerationConflict):
        recordings._recording_start(task, "", "", "", 1, record_video=False)
    # The rejected start did not delete or rewrite the old package.
    assert (package / "sentinel").read_text(encoding="utf-8") == "old-generation"
    assert json.loads((package / "manifest.json").read_text())["record_request_id"] == token

    # Finalization completed (manifest terminal) before the registry entry is
    # released; only then may a rerun replace the package.
    terminal = json.loads((package / "manifest.json").read_text())
    terminal["status"] = "ready"
    (package / "manifest.json").write_text(json.dumps(terminal), encoding="utf-8")
    recordings._recording_generation_writer_done(task, token)
    recordings._recording_generation_finalize_end(task, token)
    ctx = recordings._recording_start(task, "", "", "", 1, record_video=False)
    try:
        manifest = json.loads(
            (Path(ctx["package_dir"]) / "manifest.json").read_text())
        assert manifest["record_request_id"] != token
        assert manifest["status"] == "recording"
    finally:
        recordings._recording_generation_abort(
            task, ctx["recording_generation"])


def test_stale_finalize_queue_item_cannot_finalize_new_recording_package(
        tmp_path, monkeypatch):
    monkeypatch.setattr(recordings, "RECORDINGS_ROOT", str(tmp_path / "packages"))
    task = "stale-finalizer"
    package = Path(recordings._recording_dir(task))
    package.mkdir(parents=True)
    manifest = {
        "schema_version": 1, "task_id": task, "record_request_id": "new-live",
        "status": "recording", "recording": True,
    }
    (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    before = (package / "manifest.json").read_text(encoding="utf-8")

    result = recordings.finalize_one(task)
    # A queue record from the old generation must not finalize the live new
    # recording; it defers instead of rewriting manifest/state/frames.
    assert result["deferred"] is True
    assert "still recording" in result["error"]
    assert (package / "manifest.json").read_text(encoding="utf-8") == before
    assert not (package / "state.json").exists()


def test_new_task_starts_while_old_same_device_recorder_is_blocked_in_teardown(
        tmp_path):
    store, key, epoch, old_sample, old_token = _store_with_consumed()
    old = _recorder_with_store(tmp_path, "old-blocked-teardown", store, old_token)

    class StuckWorker:
        def __init__(self):
            self.alive = True

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return self.alive

    worker = StuckWorker()
    old.worker = worker
    old.timeout_s = 0.01
    old.freeze()

    # The old run is frozen but cannot complete teardown yet.  A different new
    # task must still acquire the same-device active lease and retain its own
    # exact selection.
    new_token = store.acquire_archive_lease("robot-a")
    new_sample = store.publish(key, epoch, b"pose-new", timestamp_ns=2,
                               clock_id="robot")
    assert store.snapshot([key], timeout_s=0) == (new_sample,)
    new_refs = store.consumed_refs([key], connection="robot-a")
    assert [ref.payload for ref in new_refs] == [b"pose-new"]

    first = old.finish()
    assert first["worker_stopped"] is False
    assert old_token in store.sealed_archives
    assert store.consumed_refs([key], connection="robot-a") == tuple(new_refs)

    worker.alive = False
    second = old.finish()
    assert second["worker_stopped"] is True
    old_entries = [
        json.loads(line) for line in
        (tmp_path / "old-blocked-teardown" / "consumed_states.jsonl")
        .read_text().splitlines()
    ]
    assert [entry["frame_id"] for entry in old_entries] == [old_sample.identity]
    assert store.archive_leases["robot-a"] is new_token
    assert old_token not in store.sealed_archives
    assert store.consumed_refs([key], connection="robot-a") == tuple(new_refs)
    store.release_archive_lease("robot-a", new_token)
