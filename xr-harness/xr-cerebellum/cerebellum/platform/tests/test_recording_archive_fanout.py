"""Fan out one physical observation source to independent archive consumers.

The source/store is shared.  Each recorder owns only its lease, cursor, refs
and package; releasing one must never clear another's pending evidence.
"""
from __future__ import annotations

import json
import pytest

import platform_recording as rec
from cerebellum_robot.motion_pb2 import RobotState
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.budget import QueueBudget
from observations.store import ObservationError, SourceKey, Store


def _publish_state(store, payload=b"pose-1"):
    key = SourceKey("robot-a", "slave_left", "state")
    epoch = store.begin(key)
    sample = store.publish(
        key, epoch, payload, timestamp_ns=1_000_000_000,
        clock_id="robot", timestamp_source="header", size=len(payload))
    return key, epoch, sample


def test_two_consumers_share_connection_with_independent_refs_and_release():
    store = Store()
    state, epoch, _sample = _publish_state(store)
    run = store.acquire_archive_lease("robot-a", consumer="run:task-1")
    independent = store.acquire_archive_lease("robot-a", consumer="record:rec-1")
    assert run is not independent

    store.snapshot([state], timeout_s=0, archive_lease=run)
    run_refs = store.consumed_refs([state], token=run)
    store.snapshot([state], timeout_s=0, archive_lease=independent)
    independent_refs = store.consumed_refs([state], token=independent)
    assert [ref.payload for ref in run_refs] == [b"pose-1"]
    assert [ref.payload for ref in independent_refs] == [b"pose-1"]
    assert run_refs[0] is not independent_refs[0]

    # One archive acknowledging its own selection must not erase the peer's.
    store.ack_consumed(run_refs, token=run)
    assert not store.consumed_refs([state], token=run)
    assert store.consumed_refs([state], token=independent) == independent_refs

    # Stopping the first recorder leaves the second lease and the source alive.
    assert store.release_archive_lease("robot-a", run)
    assert store.archive_leases["robot-a"] is independent
    assert store.consumed_refs([state], token=independent) == independent_refs
    assert store.sources[state].epoch == epoch

    # Only the last consumer releases the connection's archive retention.
    assert store.release_archive_lease("robot-a", independent)
    assert not store.archive_leases
    assert not store.consumed_refs(None)
    assert store.sources[state].epoch == epoch


def test_slow_consumer_overflow_is_visible_and_does_not_poison_peer():
    store = Store(max_consumed=1)
    state, _epoch, _sample = _publish_state(store)
    slow = store.acquire_archive_lease("robot-a", consumer="record:slow")
    fast = store.acquire_archive_lease("robot-a", consumer="record:fast")
    store.snapshot([state], timeout_s=0, archive_lease=slow)

    store.publish(state, store.sources[state].epoch, b"pose-2",
                  timestamp_ns=2_000_000_000, clock_id="robot",
                  timestamp_source="header", size=6)
    # An explicit consumer read that overflows fails only that consumer.
    with pytest.raises(ObservationError) as info:
        store.snapshot([state], timeout_s=0, archive_lease=slow)
    assert info.value.code == "consumed_archive_capacity"
    # A non-explicit fanout read still delivers to the healthy consumer and
    # records the slow one's overflow instead of failing the read globally.
    store.snapshot([state], timeout_s=0)
    assert [ref.payload for ref in store.consumed_refs([state], token=fast)] == [b"pose-2"]
    status = {entry["consumer"]: entry for entry in store.archive_status()["active"]}
    assert status["record:slow"]["overflow"] >= 1
    assert status["record:fast"]["overflow"] == 0

    store.release_archive_lease("robot-a", slow)
    assert [ref.payload for ref in store.consumed_refs([state], token=fast)] == [b"pose-2"]
    store.release_archive_lease("robot-a", fast)


class _Frames:
    """Recorder-facing consumer with no hardware or media connection."""

    def __init__(self, service, address, name, **_kwargs):
        self.service = service
        self.address = address
        self.name = name
        self.whep_urls = {"front": "platform:" + address}
        self.stopped = False

    def stop(self):
        self.stopped = True

    def stats(self):
        return {"transport": "test", "consumer": self.name}


class _Service:
    def __init__(self, store):
        self.store = store
        self.consumer_budget = QueueBudget()

    def sample_jpeg(self, sample, **_kwargs):
        return b"jpeg"


class _Transport:
    def _robot_state(self, frame, targets):
        state = RobotState(timestamp_unix_ms=1000, backend="fake")
        state.left.end_pose.extend([0.0] * 7)
        state.right.end_pose.extend([0.0] * 7)
        return state


def _camera_frame(sample):
    return {
        "camera": "front",
        "timestamp_unix_ms": sample.timestamp_ns // 1_000_000,
        "timestamp_source": sample.timestamp_source,
        "clock_id": sample.clock_id,
        "frame_id": sample.identity,
        "pts": sample.timestamp_ns,
        "width": 16,
        "height": 12,
        "_sample": sample,
    }


def test_real_recorders_own_separate_leases_cursors_and_packages(tmp_path, monkeypatch):
    import cerebellum_robot.platform_observations as platform_observations
    from observations import consumer

    store = Store()
    service = _Service(store)
    monkeypatch.setattr(platform_observations, "configured", lambda: True)
    monkeypatch.setattr(platform_observations, "local_service", lambda: service)
    monkeypatch.setattr(consumer, "Frames", _Frames)
    monkeypatch.setattr("observations.native_recording.discover", lambda service,address: None)
    # Keep the sampler worker inert; start/stop/lease/archive paths stay real.
    monkeypatch.setattr(rec.PlatformRecorder, "_run",
                        lambda self: self.stop_event.wait(5.0))

    state_pb = pb.Sample(timestamp_unix_ns=1_000_000_000,
                         clock_id="robot", timestamp_source="header")
    state_pb.data = b"pose"
    state, _state_epoch, state_sample = _publish_state(
        store, state_pb.SerializeToString())
    camera = SourceKey("robot-a", "front", "rgb")
    camera_epoch = store.begin(camera)
    camera_sample = store.publish(
        camera, camera_epoch, b"img", timestamp_ns=1_000_000_000,
        clock_id="camera", timestamp_source="header", size=3)

    run = rec.PlatformRecorder("run-task", "robot-a", str(tmp_path / "run"))
    independent = rec.PlatformRecorder("rec-1", "robot-a", str(tmp_path / "independent"))
    for recorder in (run, independent):
        recorder._state_binding = (_Transport(), [], [state])
        recorder._state = None
        recorder.start()

    try:
        assert run._archive_lease is not independent._archive_lease
        assert store.archive_leases["robot-a"] is independent._archive_lease
        # One source/camera reader exists; each recorder only adds a consumer.
        assert len(store.sources) == 2

        for recorder in (run, independent):
            assert recorder._flush_whep_batch(0, [_camera_frame(camera_sample)]) == 1
        for recorder in (run, independent):
            committed = list(recorder.samples_root.glob("*/sample.json"))
            assert len(committed) == 1
            assert json.loads(committed[0].read_text())["state_samples"][0]["frame_id"] == \
                state_sample.identity

        # Each package has its own consumed-state sidecar; both retained the
        # same physical state only through their own lease.
        for recorder in (run, independent):
            entries = [json.loads(line) for line in
                       (recorder.package_dir / "consumed_states.jsonl").read_text().splitlines()]
            assert [entry["frame_id"] for entry in entries] == [state_sample.identity]

        run_result = run.finish()
        assert run_result["worker_stopped"] is True
        assert store.archive_leases["robot-a"] is independent._archive_lease
        assert not store.consumed_refs([state], token=run._archive_lease)
        assert independent._archive_lease in store._active_leases

        independent_result = independent.finish()
        assert independent_result["worker_stopped"] is True
        assert not store.archive_leases
        assert not store.consumed_refs(None)
        # Releasing archive consumers never tears down the shared source.
        assert store.sources[state].epoch == _state_epoch
        assert store.sources[camera].epoch == camera_epoch
    finally:
        run.finish()
        independent.finish()


def test_live_state_provenance_drain_is_bounded_even_when_no_video_frame_commits(tmp_path):
    import base64
    store = Store(max_consumed=8)
    recorder = rec.PlatformRecorder('long-action-wait', 'robot-a', str(tmp_path))
    recorder._shared_service = _Service(store)
    recorder._archive_lease = store.acquire_archive_lease('robot-a', consumer='record:long-action-wait')
    key = SourceKey('robot-a', 'arm1', 'state');epoch = store.begin(key)
    recorder._consumed_since = 0
    expected = []
    try:
        for sequence in range(1100):
            value = pb.Sample(target=pb.TargetRef(instance_id='arm1', capability='state'),
                timestamp_unix_ns=sequence+1, clock_id='native', timestamp_source='native_state_read_completed')
            value.values.update({'joint': sequence})
            payload = value.SerializeToString();expected.append(payload)
            store.publish(key, epoch, payload, timestamp_ns=sequence+1, clock_id='native',
                          timestamp_source='native_state_read_completed',size=len(payload))
            store.snapshot([key], timeout_s=0)
            recorder._drain_consumed_live()
            assert not store.consumed_refs(None, token=recorder._archive_lease)
        entries = [json.loads(s) for s in (tmp_path/'consumed_states.jsonl').read_text().splitlines()]
        assert [base64.b64decode(entry['payload_b64']) for entry in entries] == expected
        assert store.archive_status()['active'][0]['overflow'] == 0
        assert not list(recorder.samples_root.glob('*/sample.json'))
    finally:
        recorder._release_archive_lease()


def test_failed_live_sidecar_write_keeps_exact_refs_for_retry(tmp_path, monkeypatch):
    store = Store(max_consumed=8)
    recorder = rec.PlatformRecorder('disk-failure', 'robot-a', str(tmp_path))
    recorder._shared_service = _Service(store)
    recorder._archive_lease = store.acquire_archive_lease('robot-a', consumer='record:disk-failure')
    key, _, _ = _publish_state(store)
    store.snapshot([key], timeout_s=0)
    refs = store.consumed_refs(None, token=recorder._archive_lease)
    monkeypatch.setattr(recorder, '_archive_consumed_states', lambda refs: False)
    recorder._drain_consumed_live()
    assert store.consumed_refs(None, token=recorder._archive_lease) == refs
    recorder._release_archive_lease()


def test_archive_encodes_owned_pixels_after_cache_eviction_but_rejects_epoch_change(monkeypatch):
    from types import SimpleNamespace
    import av
    import numpy as np
    store=Store();key=SourceKey('sim','front','rgb');epoch=store.begin(key)
    sample=store.publish(key,epoch,object(),size=1)
    with store.condition:store.sources[key].samples.clear()
    def expired(*a,**k):raise ObservationError('sample_evicted')
    recorder=object.__new__(rec.PlatformRecorder)
    recorder.policy={'jpeg_quality':82,'max_dimension':1280}
    recorder._shared_service=SimpleNamespace(store=store,sample_jpeg=expired)
    frame=av.VideoFrame.from_ndarray(np.zeros((18,24,3),dtype=np.uint8),format='rgb24')
    info={'_sample':sample,'frame':frame}
    try:
        data=recorder._shared_frame_jpeg(info)
        assert data[:2]==b'\xff\xd8'
        # No new source image or new identity was manufactured.
        assert store.status()[0]['samples']==0
        store.begin(key)
        with pytest.raises(ObservationError):recorder._shared_frame_jpeg(info)
    finally:store.close()
