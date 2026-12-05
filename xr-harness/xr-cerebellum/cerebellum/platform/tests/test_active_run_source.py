"""Host observations must retain the admitted run source after a next choice.

These tests exercise real routing/preview code with fake transport/store edges;
they do not contact a model, device, or simulation.
"""
import copy
import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

import server_obs
from domains import system0
from data_sources.run_source import RunSource, active_run_source
from cerebellum_robot.motion_pb2 import RobotState
from observations.store import Sample, SourceKey

SOURCE = "original:50057"
OTHER = "replacement:50055"


def make_host(camera_count=1):
    cameras = [{"id": f"camera_{i}", "stream_id": f"view-{i}",
                "whep_url": f"http://original/live/{i}/whep"}
               for i in range(camera_count)]
    profile = {"id": "run-device", "descriptor": {
        "runtime_id": "original-runtime", "rpc_service": "rap.v3.RAP", "cameras": cameras}}
    source = RunSource.capture(task_id="task-original", machine_id="run-device",
                               motion_addr=SOURCE, media_stream_base="http://original-media",
                               profile=profile)
    replacement = copy.deepcopy(profile)
    replacement["descriptor"]["runtime_id"] = "replacement-runtime"
    replacement["descriptor"]["cameras"] = [{"id": "other-camera", "whep_url": "http://other/whep"}]
    host = SimpleNamespace(
        _active={"_execution_source": source},
        _system0={"system0": "other", "slave": {"system0": "other"}, "updated_at": 2},
        SYSTEM0_LOCK=threading.RLock(),
        SYSTEM0_BY_ID={"run-device": replacement, "other": replacement},
        SYSTEM0_REGISTRY=SimpleNamespace(connections={
            "run-device": {"motion_addr": OTHER}, "other": {"motion_addr": OTHER}}, errors={}),
        SYSTEM0_SELECTION_ERROR="", _media_relay=None,
    )
    host._system0_execution_id = system0._system0_execution_id
    host._system0_motion_addr = system0._system0_motion_addr
    host._system0_media_stream_base = system0._system0_media_stream_base
    host._system0_camera_streams = system0._system0_camera_streams
    return host, source, profile


def test_source_recursively_freezes_and_copies_profile():
    host, source, original = make_host()
    original["descriptor"]["cameras"].clear()
    original["descriptor"]["runtime_id"] = "changed"
    with pytest.raises(TypeError):
        source.profile["descriptor"]["runtime_id"] = "mutate frozen profile"
    copied = source.profile_copy()
    copied["descriptor"]["cameras"].clear()
    assert len(source.profile_copy()["descriptor"]["cameras"]) == 1
    assert source.public_target() == {
        "task_id": "task-original", "machine_id": "run-device", "runtime_id": "original-runtime"}
    assert SOURCE not in json.dumps(source.public_target())


def test_active_endpoint_and_cache_key_ignore_next_choice_and_registry_mutation(monkeypatch):
    host, source, _ = make_host()
    monkeypatch.setattr(system0, "_srv", lambda: host)
    key = system0._system0_observation_key()
    assert key[:2] == ("run-device", SOURCE)
    assert system0._system0_execution_id() == "run-device"
    assert system0._system0_motion_addr() == SOURCE
    assert system0._system0_motion_addr("run-device") == SOURCE
    assert system0._system0_media_stream_base() == "http://original-media"
    host._system0["updated_at"] = 99
    host.SYSTEM0_REGISTRY.connections["run-device"]["motion_addr"] = "third:50055"
    assert system0._system0_observation_key() == key == source.observation_key
    # Explicit reads of a different device do not inherit the run pin.
    assert system0._system0_motion_addr("other") == OTHER
    host._active["_execution_source"] = None
    assert active_run_source(host) is None
    assert system0._system0_execution_id() == "other"
    assert system0._system0_motion_addr() == OTHER
    assert system0._system0_observation_key() != key


@pytest.mark.parametrize("camera_count", [0, 1, 3])
def test_active_cameras_use_frozen_declarations_without_rediscovery(monkeypatch, camera_count):
    host, source, _ = make_host(camera_count)
    monkeypatch.setattr(system0, "_srv", lambda: host)
    with mock.patch("rap_discovery.describe", side_effect=AssertionError("must not re-describe a pinned run")):
        cameras = system0._system0_camera_streams()
    assert len(cameras) == camera_count
    assert all(item["whep_url"].startswith("http://original/") for item in cameras)
    assert host.SYSTEM0_BY_ID["run-device"]["descriptor"]["runtime_id"] == "replacement-runtime"


def test_state_read_keeps_source_when_run_finishes_during_snapshot(monkeypatch):
    host, source, _ = make_host()
    monkeypatch.setattr(system0, "_srv", lambda: host)
    monkeypatch.setattr(server_obs, "_srv", lambda: host)

    def snapshot():
        host._active["_execution_source"] = None
        return {"busy": False}

    host._snapshot = snapshot
    state = RobotState(timestamp_unix_ms=123, timestamp_source="original-source")
    state.left.joints_pos.extend([.1, .2])
    stub = SimpleNamespace(GetState=lambda request, timeout: state)
    with mock.patch.object(server_obs, "_stub", return_value=(stub, 3.0)) as connect:
        payload = server_obs._state_payload()
    connect.assert_called_once_with(motion_addr=SOURCE)
    assert payload["robot"]["system0"] == "run-device"
    assert payload["robot"]["timestamp_unix_ms"] == 123
    assert payload["robot"]["left"]["joints_pos"] == [.1, .2]


def test_system0_view_keeps_admitted_profile_after_active_pointer_is_cleared(monkeypatch):
    host, source, _ = make_host()
    host.SYSTEM0_SELECTION_ERROR = 'stale legacy selection'
    monkeypatch.setattr(system0, "_srv", lambda: host)
    host._settings_snapshot = lambda: {}
    host._system0_public_profile = lambda profile: {"descriptor": profile.get("descriptor")}
    host._system0_profiles_payload = lambda: []
    host._system0_selected_scene = lambda machine: None
    host._system0_scene_options = lambda machine: []
    host._system0_machine_snapshot = lambda machine: {"id": machine}
    host._system0_teleop_features = lambda devices: {}
    host._system0_vla_options = lambda machine, **kwargs: []
    host._vla_backends = lambda: {'options': []}
    host._system0_vla_backend = lambda *args, **kwargs: ""
    host.motion_client = SimpleNamespace(stub=lambda address: SimpleNamespace(
        status=lambda timeout: SimpleNamespace(capabilities=[])))

    def scene_runtime(machine):
        host._active["_execution_source"] = None
        return None

    monkeypatch.setattr(system0, "_scene_runtime", scene_runtime)
    payload = system0._system0_snapshot()
    assert payload["execution"] == "run-device"
    assert payload["execution_target"] == source.public_target()
    assert payload["motion_addr"] == SOURCE
    assert payload["selection_error"] is None
    assert payload["legacy_selection_error"] == 'stale legacy selection'
    assert payload["execution_profile"]["descriptor"]["runtime_id"] == "original-runtime"
    assert payload["camera_streams"][0]["whep_url"] == "http://original/live/0/whep"
    json.dumps(payload)  # frozen profile containers never leak into the API


def test_preview_captures_address_and_camera_descriptor_from_same_source(monkeypatch):
    host, source, _ = make_host()
    monkeypatch.setattr(system0, "_srv", lambda: host)
    monkeypatch.setattr(server_obs, "_srv", lambda: host)
    key = SourceKey(SOURCE, "camera.front", "rgb")
    now_ns = time.time_ns()
    sample = Sample(key, "source-epoch", 4, now_ns, "original-clock", "sensor",
                    time.monotonic(), b"original-frame")

    def camera_sources(service, address):
        assert address == SOURCE
        # Clear the active pointer between the two reads. This request must
        # still use source's camera descriptor, not the replacement registry.
        host._active["_execution_source"] = None
        return {"front": key}

    # Give the frozen declaration a canonical preview slot.
    profile = source.profile_copy()
    profile["descriptor"]["cameras"][0].update(id="camera_front", stream_id="original-front")
    host._active["_execution_source"] = RunSource.capture(
        task_id=source.task_id, machine_id=source.machine_id, motion_addr=source.motion_addr,
        media_stream_base=source.media_stream_base, profile=profile)
    service = SimpleNamespace(store=SimpleNamespace(snapshot=mock.Mock(return_value=[sample])),
                              sample_jpeg=lambda retained: b"original-jpeg")
    monkeypatch.setattr("observations.consumer.camera_sources", camera_sources)
    payload = server_obs._capture_platform_obs_payload(service)
    assert payload["images"][0]["stream_id"] == "original-front"
    assert payload["images"][0]["source_instance"] == "camera.front"
    assert payload["images"][0]["frame_id"] == "source-epoch:4"
    assert payload["images"][0]["timestamp_unix_ms"] == now_ns // 1_000_000
    assert service.store.snapshot.call_args.args[0] == [key]


def test_standalone_preview_keeps_source_when_getobs_finishes_after_run(monkeypatch):
    host, source, _ = make_host()
    profile = source.profile_copy()
    profile["descriptor"]["cameras"][0].update(id="camera_front")
    host._active["_execution_source"] = RunSource.capture(
        task_id=source.task_id, machine_id=source.machine_id, motion_addr=source.motion_addr,
        media_stream_base=source.media_stream_base, profile=profile)
    monkeypatch.setattr(system0, "_srv", lambda: host)
    monkeypatch.setattr(server_obs, "_srv", lambda: host)
    image = SimpleNamespace(data=b"original-jpeg", frame_id="original-frame", timestamp_unix_ms=123)

    def read(request, timeout):
        host._active["_execution_source"] = None
        return SimpleNamespace(camera_front=image, timestamp_unix_ms=123, error="")

    with mock.patch.object(server_obs, "_stub", return_value=(SimpleNamespace(GetObs=read), 3.0)) as connect:
        payload = server_obs._capture_legacy_obs_payload(time.perf_counter_ns())
    connect.assert_called_once_with(motion_addr=SOURCE)
    assert not payload["error"]
    assert payload["images"][0]["stream_id"] == "camera_front"
    assert payload["images"][0]["frame_id"] == "original-frame"
