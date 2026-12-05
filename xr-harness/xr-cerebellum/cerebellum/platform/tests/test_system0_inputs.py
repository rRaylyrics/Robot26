"""Multiple real gRPC State servers; none registers a Motion service."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import threading
import time
import types
from unittest import mock

import grpc
import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import struct
from system0_inputs import InputPool, frame_payload, selected_targets
from data_sources.system0_registry import Registry

STATE_TARGET = {"instance_id": "input", "capability": "state"}
RGB_TARGET = {"instance_id": "camera", "capability": "rgb"}


def test_remove_unbound_provider_creates_persistent_registry(tmp_path, monkeypatch):
    from domains import system0 as domain
    registry = Registry()
    registry.connections = {"provider": {"id": "provider", "motion_addr": "test:1"}}
    registry._provider_ids = {"provider"}
    fake = types.SimpleNamespace(
        SYSTEM0_REGISTRY=registry, SYSTEM0_BY_ID={"provider": {}},
        SYSTEM0_PATH=str(tmp_path / "system0.json"), os=__import__('os'),
        _SYSTEM0_INPUT_LOCK=threading.RLock(), _run_lock=threading.Lock(),
        _system0={"system0": "base"}, _system0_selected_id=lambda: "base",
        _system0_inputs=types.SimpleNamespace(snapshot=lambda: {"ok": True}))
    monkeypatch.setattr(domain, "_srv", lambda: fake)
    monkeypatch.setattr(domain, "_system0_inputs_sync", lambda: None)
    with mock.patch('cerebellum_robot.platform_observations.local_service', return_value=None):
        reply, code = domain._system0_input_remove_payload({"system0": "provider"})
    assert code == 200 and reply['ok']
    assert 'provider' not in fake.SYSTEM0_BY_ID
    assert json.loads(registry.path.read_text()) == {
        'schema_version': 1, 'connections': [], 'removed_provider_ids': ['provider']}


@pytest.mark.parametrize('selection', [
    {'system0': 'base', 'master': {'system0': 'provider'}, 'slave': None},
    {'system0': 'base', 'master': None, 'slave': {'system0': 'provider'}},
])
def test_remove_bound_provider_leaves_registry_intact(selection, monkeypatch):
    from domains import system0 as domain
    registry = Registry()
    registry.connections = {"provider": {"id": "provider", "motion_addr": "test:1"}}
    registry._provider_ids = {"provider"}
    fake = types.SimpleNamespace(
        SYSTEM0_REGISTRY=registry, _SYSTEM0_INPUT_LOCK=threading.RLock(),
        _run_lock=threading.Lock(), _system0=selection,
        _system0_selected_id=lambda: "base")
    monkeypatch.setattr(domain, "_srv", lambda: fake)
    reply, code = domain._system0_input_remove_payload({"system0": "provider"})
    assert code == 409 and not reply['ok']
    assert registry.is_provider_owned('provider')
    assert 'provider' in registry.connections and registry.path is None


class InputService(rpc.StateServicer):
    def __init__(self, value):
        self.value = value
        self.offline = False
        self.active = 0
        self.modes = []

    def Describe(self, request, context):
        return pb.Description(protocol_version="2", runtime_id=f"input-{self.value}", capabilities=[
            pb.CapabilityInstance(instance_id="input", capability="state", definition=pb.CapabilityDefinition(
                kind="state", profile="rap://input/controller/v1", semantics=struct({"max_rate_hz": 20}))),
            pb.CapabilityInstance(instance_id="camera", capability="rgb", definition=pb.CapabilityDefinition(
                kind="observation", profile="rap://vision/rgb-image/v1", semantics=struct({"max_rate_hz": 10}))),
        ])

    def Read(self, request, context):
        yield from self._frames(request, context, request.targets[0].capability == 'rgb')

    def _frames(self, request, context, image):
        self.active += 1
        self.modes.append(request.mode)
        cancelled = threading.Event()
        context.add_callback(cancelled.set)
        try:
            sequence = 0
            while context.is_active():
                if self.offline:
                    context.abort(grpc.StatusCode.UNAVAILABLE, "test input offline")
                sequence += 1
                sample = pb.Sample(target=pb.TargetRef(instance_id="camera" if image else "input", capability="rgb" if image else "state"),
                    timestamp_unix_ns=time.time_ns(), clock_id=f"clock-{self.value}", timestamp_source="simulated")
                if image:
                    sample.encoding = "jpeg"
                    sample.data = b"jpeg-test-bytes"
                else:
                    sample.values.CopyFrom(struct({"axis": self.value}))
                yield pb.DataFrame(sequence=sequence, emitted_at_unix_ns=time.time_ns(), samples=[sample])
                if request.mode == pb.ONCE:
                    return
                if cancelled.wait(.02):
                    break
        finally:
            self.active -= 1


@contextmanager
def endpoint(value):
    service = InputService(value)
    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    rpc.add_StateServicer_to_server(service, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        yield service, f"127.0.0.1:{port}"
    finally:
        server.stop(0).wait(2)


def until(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError("input did not reach expected state")


def register(registry, key, address, targets=None):
    registry.upsert({"id": key, "motion_addr": address, "role": "input",
                     "input_targets": targets or [STATE_TARGET], "input_rate_hz": 5})
    return registry.resolve(key, {})


def streams(pool, key):
    return pool.snapshot(key)["inputs"][0]["streams"]


def test_two_input_only_runtimes_stream_without_motion_and_keep_target_identity(tmp_path):
    registry = Registry()
    registry.path = tmp_path / "connections.json"
    pool = InputPool()
    with endpoint(1) as (left, left_addr), endpoint(2) as (right, right_addr):
        profiles = {"left": register(registry, "left", left_addr, [STATE_TARGET, RGB_TARGET]),
                    "right": register(registry, "right", right_addr)}
        assert profiles["left"]["kind"] == "input"
        pool.start(registry.connections, profiles)
        try:
            until(lambda: all(streams(pool, key).get("state", {}).get("frame") for key in profiles))
            until(lambda: streams(pool, "left").get("observation", {}).get("frame"))
            inputs = {item["system0_id"]: item for item in pool.snapshot()["inputs"]}
            for key, expected in (("left", 1), ("right", 2)):
                sample = inputs[key]["streams"]["state"]["frame"]["samples"][0]
                assert sample["target"] == STATE_TARGET
                assert sample["values"]["axis"] == expected
                assert sample["clock_id"] == f"clock-{expected}"
                assert inputs[key]["runtime_id"] == f"input-{expected}"
            image = inputs["left"]["streams"]["observation"]["frame"]["samples"][0]
            assert image["byte_length"] == len(b"jpeg-test-bytes")
            assert "data" not in image
            once = pool.read_once("left", [STATE_TARGET, RGB_TARGET])
            assert once["frames"]["state"]["samples"][0]["values"]["axis"] == 1
            assert once["frames"]["observation"]["samples"][0]["data"]
            assert pb.ONCE in left.modes and pb.CONTINUOUS in left.modes
        finally:
            pool.close()
        until(lambda: left.active == right.active == 0)
    reloaded = Registry(registry.path)
    assert reloaded.connections["left"]["input_targets"] == [STATE_TARGET, RGB_TARGET]


def test_disconnect_clears_samples_and_reconnect_gets_a_new_stream_identity(tmp_path):
    registry = Registry(); registry.path = tmp_path / "connections.json"
    pool = InputPool()
    with endpoint(1) as (service, address):
        profiles = {"one": register(registry, "one", address)}
        pool.start(registry.connections, profiles)
        try:
            first = until(lambda: streams(pool, "one").get("state", {}).get("stream_id"))
            service.offline = True
            until(lambda: streams(pool, "one")["state"]["status"] == "disconnected")
            assert "frame" not in streams(pool, "one")["state"]
            service.offline = False
            until(lambda: streams(pool, "one")["state"].get("stream_id") not in (None, first))
        finally:
            pool.close()


def test_edit_stop_and_remove_cancel_only_the_affected_input(tmp_path):
    registry = Registry(); registry.path = tmp_path / "connections.json"
    pool = InputPool()
    with endpoint(1) as (old, old_addr), endpoint(2) as (new, new_addr):
        profiles = {"one": register(registry, "one", old_addr), "two": register(registry, "two", new_addr)}
        pool.start(registry.connections, profiles)
        try:
            until(lambda: old.active == new.active == 1)
            second_stream = until(lambda: streams(pool, "two")["state"].get("stream_id"))
            profiles["one"] = register(registry, "one", new_addr)
            pool.sync(registry.connections, profiles)
            until(lambda: old.active == 0 and new.active == 2)
            assert streams(pool, "two")["state"]["stream_id"] == second_stream
            registry.upsert({**registry.connections["one"], "input_targets": []})
            pool.sync(registry.connections, profiles)
            until(lambda: new.active == 1)
            assert streams(pool, "one") == {}
            registry.remove("one"); profiles.pop("one")
            pool.sync(registry.connections, profiles)
            assert [item["system0_id"] for item in pool.snapshot()["inputs"]] == ["two"]
        finally:
            pool.close()


def test_input_subscription_rejects_unknown_sources_and_unsupported_rate(tmp_path):
    registry = Registry(); registry.path = tmp_path / "connections.json"
    with endpoint(1) as (_, address):
        profile = register(registry, "one", address)
    description = profile["descriptor"]
    for patch in ({"input_targets": [{"instance_id": "slave_left", "capability": "follow_trajectory"}]}, {"input_rate_hz": 21}):
        with pytest.raises(ValueError):
            selected_targets({**registry.connections["one"], **patch}, description)
    for patch in ({"input_rate_hz": float("nan")}, {"input_rate_hz": True}, {"input_targets": "input.state"}):
        with pytest.raises(ValueError):
            registry.validate_connection({**registry.connections["one"], **patch})
    registry.upsert({"id": "primary", "motion_addr": "robot:50055"})
    registry.remove("primary")
    assert "primary" not in registry.connections


def test_input_targets_preserve_multiple_capabilities_on_one_device():
    description = {"rap_capabilities": [
        {"instance_id": "camera.front", "capability": capability,
         "definition": {"kind": "observation", "semantics": {"max_rate_hz": 10}}}
        for capability in ("rgb", "depth")]}
    groups = selected_targets({"input_targets": [{"instance_id": "camera.front", "capability": cap} for cap in ("rgb", "depth")],
                               "input_rate_hz": 5}, description)
    assert groups == {"observation": [{"instance_id": "camera.front", "capability": cap} for cap in ("rgb", "depth")]}


def test_registry_failed_write_keeps_live_connections_unchanged(tmp_path, monkeypatch):
    registry = Registry(); registry.path = tmp_path / "connections.json"
    registry.upsert({"id": "primary", "motion_addr": "robot:50055"})
    before = dict(registry.connections)
    monkeypatch.setattr(type(registry.path), "replace", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        registry.upsert({"id": "input", "motion_addr": "input:50055", "role": "input"})
    assert registry.connections == before
    assert json.loads(registry.path.read_text())["connections"] == list(before.values())


def test_platform_add_read_and_remove_inputs_leave_primary_route_unchanged(tmp_path, monkeypatch):
    import server
    import system0
    registry = Registry(); registry.path = tmp_path / "connections.json"
    primary = "dual-arm-master-slave"
    registry.upsert({"id": primary, "motion_addr": "primary:50055"})
    pool = InputPool()
    profiles = dict(server.SYSTEM0_BY_ID)
    monkeypatch.setattr(server, "SYSTEM0_REGISTRY", registry)
    monkeypatch.setattr(server, "_system0_inputs", pool)
    monkeypatch.setattr(server, "SYSTEM0_BY_ID", profiles)
    monkeypatch.setattr(system0, "PROFILE_BY_ID", profiles)
    monkeypatch.setattr(server, "_system0", {"system0": primary, "gripper_reverse": False, "updated_at": None})
    with endpoint(1) as (_, address):
        reply, code = server._system0_configure_payload({"system0": "vr", "motion_addr": address, "role": "input"})
        assert code == 200 and reply["ok"]
        assert reply["selected"] == primary
        assert "vr" in [item["id"] for item in reply["options"]]
        assert server._system0_motion_addr() == "primary:50055"
        assert server._system0_save_payload("vr")[1] == 400
        read, code = server._system0_input_read_payload({"system0": "vr", "targets": [STATE_TARGET]})
        assert code == 200 and read["frames"]["state"]["samples"][0]["values"]["axis"] == 1
        check, code = server._system0_selftest_payload("vr")
        assert code == 200 and check["overall"] == "pass"
        reply, code = server._system0_configure_payload({"system0": "vr", "motion_addr": address,
            "role": "input", "input_targets": [STATE_TARGET], "input_rate_hz": 100})
        assert code == 400 and registry.connections["vr"]["input_targets"] == []
        reply, code = server._system0_input_remove_payload({"system0": "vr"})
        assert code == 200 and [item["system0_id"] for item in reply["inputs"]] == [primary]
        assert server._system0_selected_id() == primary


def test_full_robot_input_remains_eligible_for_primary_selection(tmp_path, monkeypatch):
    import server
    import system0
    from cerebellum.platform.tests.test_rap_discovery import description
    registry = Registry(); registry.path = tmp_path / "connections.json"
    profiles = dict(server.SYSTEM0_BY_ID)
    primary = "dual-arm-master-slave"
    monkeypatch.setattr(server, "SYSTEM0_REGISTRY", registry)
    monkeypatch.setattr(server, "SYSTEM0_PATH", str(tmp_path / "system0.json"))
    monkeypatch.setattr(server, "_system0_inputs", InputPool())
    monkeypatch.setattr(server, "SYSTEM0_BY_ID", profiles)
    monkeypatch.setattr(system0, "PROFILE_BY_ID", profiles)
    monkeypatch.setattr(server, "_system0", {"system0": primary, "gripper_reverse": False, "updated_at": None})
    monkeypatch.setattr(server, "_write_settings", lambda value: None)
    monkeypatch.setattr(server, "_settings", dict(server._settings))
    monkeypatch.setattr(server, "_system0_deps", lambda *args: {"health": lambda: {"healthy": True, "robot_ready": True}})
    monkeypatch.setattr(server, "_takeover_replay_axis_sender_stop", lambda: None)
    with mock.patch.object(InputService, "Describe", return_value=description()), endpoint(2) as (_, full_address):
        reply, code = server._system0_configure_payload({"system0": "second", "motion_addr": full_address, "role": "input"})
        assert code == 200 and reply["ok"]
        assert "second" in [item["id"] for item in reply["options"]]
        reply, code = server._system0_save_payload("second")
        assert code == 200 and reply["selected"] == "second"
        assert server._system0_motion_addr() == full_address
        assert server._system0_input_remove_payload({"system0": "second"})[1] == 409


def test_http_stream_relays_frames_with_namespace_and_binary_payload(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.request import urlopen
    registry = Registry(); registry.path = tmp_path / "connections.json"
    pool = InputPool()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            pool.relay(self, "one")
        def log_message(self, *args):
            pass
    with endpoint(1) as (_, address):
        profile = register(registry, "one", address, [STATE_TARGET, RGB_TARGET])
        pool.start(registry.connections, {"one": profile})
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            until(lambda: streams(pool, "one").get("observation", {}).get("frame"))
            with urlopen(f"http://127.0.0.1:{server.server_port}", timeout=3) as response:
                assert response.headers["Content-Type"] == "application/x-ndjson"
                first = json.loads(response.readline())["inputs"][0]
                assert first["system0_id"] == "one"
                assert first["streams"]["observation"]["frame"]["samples"][0]["data"]
                second = json.loads(response.readline())["inputs"][0]
                assert first["streams"] != second["streams"]
        finally:
            pool.close()
            server.shutdown(); server.server_close(); thread.join(2)


@pytest.mark.parametrize("targets", [None, "input.state", ["input.state"], [{}],
    [{"instance_id": "input"}], [STATE_TARGET, STATE_TARGET],
    [{**STATE_TARGET, "source_id": "input.state"}]])
def test_input_target_contract_rejects_malformed_and_legacy_values(targets):
    with pytest.raises(ValueError):
        Registry.validate_connection({"id": "vr", "motion_addr": "vr:50055", "role": "input",
                                      "input_targets": targets})


def test_old_input_fields_are_rejected():
    import server
    assert server._system0_input_read_payload({"system0": "vr", "sources": ["input.state"]})[1] == 400
    assert server._system0_configure_payload({"system0": "vr", "motion_addr": "vr:50055",
                                             "role": "input", "input_sources": []})[1] == 400
    with pytest.raises(ValueError):
        Registry.validate_connection({"id": "vr", "motion_addr": "vr:50055", "role": "input",
                                      "input_sources": []})


def test_input_frame_rejects_duplicate_or_wrong_target():
    from system0_inputs import validate_frame
    frame = pb.DataFrame(samples=[pb.Sample(target=STATE_TARGET), pb.Sample(target=STATE_TARGET)])
    with pytest.raises(ValueError):
        validate_frame(frame, [STATE_TARGET, RGB_TARGET])
    frame.samples[1].target.CopyFrom(pb.TargetRef(instance_id="input", capability="rgb"))
    with pytest.raises(ValueError):
        validate_frame(frame, [STATE_TARGET, RGB_TARGET])


def test_address_only_connect_discovers_and_reuses_connection(tmp_path, monkeypatch):
    import server
    import system0
    registry = Registry(); registry.path = tmp_path / "connections.json"
    profiles = dict(server.SYSTEM0_BY_ID)
    monkeypatch.setattr(server, "SYSTEM0_REGISTRY", registry)
    monkeypatch.setattr(server, "SYSTEM0_PATH", str(tmp_path / "system0.json"))
    monkeypatch.setattr(server, "_system0_inputs", InputPool())
    monkeypatch.setattr(server, "SYSTEM0_BY_ID", profiles)
    monkeypatch.setattr(system0, "PROFILE_BY_ID", profiles)
    monkeypatch.setattr(server, "_system0", {"system0":"dual-arm-master-slave", "updated_at":None})
    with endpoint(1) as (_, address), endpoint(2) as (_, other_address):
        first, code = server._system0_configure_payload({"motion_addr":address})
        assert code == 200 and first["ok"]
        key = first["connected"]
        assert key in registry.connections and profiles[key]["descriptor"]["runtime_id"] == "input-1"
        again, code = server._system0_configure_payload({"motion_addr":address})
        assert code == 200 and again["connected"] == key and len(registry.connections) == 1
        second, code = server._system0_configure_payload({"motion_addr":other_address})
        assert code == 200 and second["connected"] != key and len(registry.connections) == 2
        # Generic input/observation connections are listed in the master dropdown
        # for comparison but stay unavailable (no arm state pair), and cannot
        # be saved as master.
        options = {option["id"]: option for option in second["master"]["options"]}
        assert set(registry.connections) <= set(options)
        assert all(not option["available"] for option in options.values()
                   if option["id"] in registry.connections)
        assert server._system0_save_payload(first["selected"], master={"system0":key})[1] == 400
        assert server._system0_input_remove_payload({"system0":key})[1] == 200



def test_add_device_selects_executor_and_rejects_duplicates_without_changing_binding(tmp_path, monkeypatch):
    import server
    import system0
    from cerebellum.platform.tests.test_rap_discovery import description

    registry = Registry()
    registry.path = tmp_path / "connections.json"
    profiles = dict(server.SYSTEM0_BY_ID)
    previous = "dual-arm-master-slave"
    state_path = tmp_path / "system0.json"
    monkeypatch.setattr(server, "SYSTEM0_REGISTRY", registry)
    monkeypatch.setattr(server, "SYSTEM0_PATH", str(state_path))
    monkeypatch.setattr(server, "SYSTEM0_BY_ID", profiles)
    monkeypatch.setattr(system0, "PROFILE_BY_ID", profiles)
    monkeypatch.setattr(server, "_system0_inputs", InputPool())
    monkeypatch.setattr(server, "_system0", {
        "system0": previous, "master": {"system0": previous}, "gripper_reverse": True, "updated_at": None,
    })
    with endpoint(1) as (_, read_only):
        readonly, code = server._system0_configure_payload({
            "motion_addr": read_only, "register_new": True, "role": "input"})
        assert code == 200 and readonly["ok"]
        assert readonly["execution"] == previous

        declared = description()
        for capability in declared.capabilities:
            if capability.capability == "follow_trajectory":
                capability.definition.semantics.update({"target_groups": [["slave_left", "slave_right"]]})
                properties = capability.definition.input["properties"]
                properties.update({"control_dt_s": {"minimum": 0.005}})
        with mock.patch.object(InputService, "Describe", return_value=declared), endpoint(2) as (_, executor):
            added, code = server._system0_configure_payload({
                "motion_addr": executor, "register_new": True})
        assert code == 200 and added["ok"]
        option = next(item for item in added["slave"]["options"] if item["id"] == added["connected"])
        assert option["available"], option["match"]["missing"]
        assert added["execution"] == added["connected"]
        assert added["master"]["system0"] == previous
        stored = json.loads(state_path.read_text())
        assert stored["slave"] == {"system0": added["connected"]}
        assert stored["gripper_reverse"] is True

        with mock.patch.object(server, "_discover_system0") as discover:
            duplicate, code = server._system0_configure_payload({
                "motion_addr": executor, "register_new": True})
        assert code == 409 and duplicate["code"] == "already_registered"
        assert duplicate["duplicate_device"]["id"] == added["connected"]
        discover.assert_not_called()
        assert len(registry.connections) == 2
        assert json.loads(state_path.read_text()) == stored

        with mock.patch("rap_discovery.fetch_description") as discover:
            duplicate, code = server._system0_probe_payload({
                "address": f"rap://{executor}/", "register_new": True})
        assert code == 409 and duplicate["duplicate_device"]["address"] == executor
        discover.assert_not_called()

def test_native_state_target_passes_existing_read_validation_and_undeclared_action_rejected():
    """Native declarations are the only authority; no 14D/left-right projection."""
    descriptor = {"rap_capabilities": [
        {"instance_id": "joints", "capability": "state", "definition": {
            "kind": "state", "semantics": {"max_rate_hz": 20}}},
        {"instance_id": "joints", "capability": "move", "definition": {"kind": "action"}},
    ]}
    state = {"instance_id": "joints", "capability": "state"}
    groups = selected_targets({"input_targets": [state], "input_rate_hz": 5}, descriptor)
    assert groups == {"state": [state]}
    for target in ({"instance_id": "joints", "capability": "move"},
                   {"instance_id": "joints", "capability": "not_declared"},
                   {"instance_id": "ghost", "capability": "state"}):
        with pytest.raises(ValueError):
            selected_targets({"input_targets": [target], "input_rate_hz": 5}, descriptor)

    # Existing read handler rejects unknown providers and action targets before RPC.
    import server
    pool = InputPool()
    connection = {"id": "native", "motion_addr": "127.0.0.1:1", "input_targets": []}
    profile = {"id": "native", "descriptor": descriptor}
    pool.sync({"native": connection}, {"native": profile})
    with mock.patch.object(server, "_system0_inputs", pool, create=True):
        reply, code = server._system0_input_read_payload(
            {"system0": "ghost", "targets": [state]})
        assert code == 404 and reply["ok"] is False
        reply, code = server._system0_input_read_payload(
            {"system0": "native", "targets": [{"instance_id": "joints", "capability": "move"}]})
        assert code == 400 and reply["ok"] is False
        assert "unknown RAP input target" in reply["error"]

    # Serialization keeps the declared native vector as-is.
    frame = pb.DataFrame(samples=[pb.Sample(
        target=pb.TargetRef(**state), values=struct({"positions": [0.1, 0.2, 0.3]}))])
    payload = frame_payload(frame, include_data=True)
    assert payload["samples"][0]["values"]["positions"] == [0.1, 0.2, 0.3]
    assert payload["samples"][0]["target"] == state
