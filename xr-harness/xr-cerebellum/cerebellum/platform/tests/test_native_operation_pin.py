"""P3a operation pin + native VLA admission contract (development doubles only)."""
from __future__ import annotations

import copy
import pathlib
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import domains.rap as rap  # noqa: E402
import server  # noqa: E402,F401  (admission imports resolve against this module)
from domains import run_admission  # noqa: E402
from domains.native_context import NativeContextError  # noqa: E402

DESK = "10.0.0.10:50055"
ARM2 = "10.0.0.11:50056"
CONNECTIONS = {
    "desk": {"id": "desk", "motion_addr": DESK},
    "arm2": {"id": "arm2", "motion_addr": ARM2},
}


def _cap(instance, capability, *, kind="action", props=None, semantics=None):
    return {
        "instance_id": instance,
        "capability": capability,
        "verification": "verified",
        "definition": {
            "profile": "rap://x/y/v1",
            "kind": kind,
            "semantics": semantics or {},
            "input": {"type": "object", "properties": props or {},
                      "additionalProperties": True},
            "output": {},
        },
    }


FOLLOW = _cap(
    "left", "follow_trajectory",
    props={"control_dt_s": {"type": "number", "minimum": 0.01},
           "interpolation": {"type": "integer", "maximum": 20}},
    semantics={"layout": "xyz_rpy_gripper"})
FOLLOW_R = _cap(
    "right", "follow_trajectory",
    props={"control_dt_s": {"type": "number", "minimum": 0.01},
           "interpolation": {"type": "integer", "maximum": 20}},
    semantics={"layout": "xyz_rpy_gripper"})
DESCRIPTOR = {
    "protocol_version": "3",
    "runtime_id": "runtime-arm2",
    "devices": [{"instance_id": "left", "type": "robot"},
                {"instance_id": "right", "type": "robot"}],
    "rap_capabilities": [
        FOLLOW, FOLLOW_R,
        _cap("robot.1", "return_home",
             props={"duration_s": {"type": "number", "minimum": 0.1}},
             semantics={"target_groups": [["left", "right"]],
                        "synchronous_targets": True}),
        _cap("left", "cancel_action"),
        _cap("right", "cancel_action"),
    ],
}
PIN = {"machine_id": "arm2", "runtime_id": "runtime-arm2",
       "rap_addr": ARM2, "source_epoch": None}


class _Registry:
    def __init__(self, descriptor=None, connections=None):
        self.descriptor = descriptor or DESCRIPTOR
        self.connections = copy.deepcopy(connections or CONNECTIONS)

    def probe(self, connection, fetch_descriptor=None):
        return {"descriptor": copy.deepcopy(self.descriptor)}


class _Server:
    def __init__(self, native_id=None, error=None):
        self.native_id = native_id
        self.error = error
        self._active = {}
        self.SYSTEM0_REGISTRY = _Registry()

    def _native_context_default_machine_id(self):
        if self.error is not None:
            raise self.error
        return self.native_id

    @staticmethod
    def _system0_selected_id():
        return "desk"


def _target(machine_id="arm2", descriptor=None):
    connection = dict(CONNECTIONS[machine_id])
    return SimpleNamespace(
        machine_id=machine_id,
        runtime_id="runtime-arm2",
        connection=connection,
        profile={"descriptor": copy.deepcopy(descriptor or DESCRIPTOR)},
        endpoints={"rap_addr": connection["motion_addr"]},
        pin=dict(PIN, machine_id=machine_id,
                 rap_addr=connection["motion_addr"]),
    )


@pytest.fixture(autouse=True)
def _clean_pins():
    rap._OPERATION_PINS.clear()
    rap._OPERATION_PIN_ORDER.clear()
    yield
    rap._OPERATION_PINS.clear()
    rap._OPERATION_PIN_ORDER.clear()


def _default_resolve(registry, mid):
    return _target(mid, getattr(registry, "descriptor", None))


def _patch(server, registry=None, resolve=None):
    return [
        mock.patch.object(rap, "_optional_srv", return_value=server),
        mock.patch.object(rap, "_system0_registry",
                          return_value=registry or _Registry()),
        mock.patch("data_sources.registered_targets.resolve_registered_target",
                   side_effect=resolve or _default_resolve),
    ]


def _enter(patches):
    for item in patches:
        item.start()
    return patches


def _exit(patches):
    for item in reversed(patches):
        item.stop()


def test_legacy_absent_default_unchanged():
    server = _Server(native_id=None)
    patches = _enter(_patch(server))
    try:
        connection, target, source = rap._resolve_operation_target({})
    finally:
        _exit(patches)
    assert source == "legacy"
    assert target is None
    assert connection["id"] == "desk"


def test_native_default_resolves_without_home_requirement():
    server = _Server(native_id="arm2")
    patches = _enter(_patch(server))
    try:
        connection, target, source = rap._resolve_operation_target({})
    finally:
        _exit(patches)
    assert source == "native_default"
    assert target is not None and target.machine_id == "arm2"
    assert connection["motion_addr"] == ARM2


def test_explicit_machine_and_runtime_priority():
    server = _Server(native_id="arm2")
    patches = _enter(_patch(server))
    try:
        _c, target, source = rap._resolve_operation_target({"machine_id": "arm2"})
        assert source == "explicit_machine" and target.machine_id == "arm2"
        connection, target, source = rap._resolve_operation_target({"runtime": "desk"})
    finally:
        _exit(patches)
    assert source == "explicit_runtime"
    assert target is None
    assert connection["id"] == "desk"


def test_explicit_null_machine_id_is_400_not_absence():
    with pytest.raises(rap._RapError) as info:
        rap._resolve_operation_target({"machine_id": None})
    assert info.value.status == 400
    assert info.value.code == "invalid_machine_id"


def test_broken_native_config_does_not_fall_back():
    server = _Server(error=NativeContextError(503, "invalid_native_context", "bad"))
    patches = _enter(_patch(server))
    try:
        with mock.patch.object(rap, "_select_runtime") as select:
            with pytest.raises(rap._RapError) as info:
                rap._resolve_operation_target({})
    finally:
        _exit(patches)
    assert info.value.status == 503
    assert info.value.code == "invalid_native_context"
    select.assert_not_called()


def test_one_resolver_call_per_new_operation():
    server = _Server(native_id="arm2")
    calls = []

    def resolve(registry, mid):
        calls.append(mid)
        return _target(mid)

    patches = _enter(_patch(server, resolve=resolve))
    try:
        with mock.patch.object(rap, "_describe_once",
                               return_value=(None, DESCRIPTOR, None)):
            payload, code = rap._rap_call_payload({
                "targets": [{"instance_id": "left",
                             "capability": "cancel_action", "action": {}}],
            }, actor="tester")
    finally:
        _exit(patches)
    assert code == 200, payload
    assert calls == ["arm2"]


def test_execute_records_pin_and_status_uses_it_after_selection_changes():
    server = _Server(native_id="arm2")
    patches = _enter(_patch(server))
    try:
        with mock.patch.object(rap, "_describe_once",
                               return_value=(None, DESCRIPTOR, None)), \
             mock.patch.object(rap, "_execute_rap_call",
                               return_value=({"ok": True,
                                              "action_id": "act-pin",
                                              "request_id": "req-pin"}, 200)), \
             mock.patch("domains.action_ops._journal"):
            payload, code = rap._rap_call_payload({
                "targets": [
                    {"instance_id": "left", "capability": "cancel_action",
                     "action": {}},
                    {"instance_id": "right", "capability": "cancel_action",
                     "action": {}},
                ],
                "confirm": True,
                "request_id": "req-pin",
            }, actor="tester")
        assert code == 200, payload
        server.native_id = "desk"  # selection B while operation A exists
        with mock.patch.object(rap, "_describe_once",
                               return_value=(None, DESCRIPTOR, None)), \
             mock.patch.object(rap, "_select_runtime") as select:
            connection, rows, error, status = rap._describe_motion_rows(
                {"action_id": "act-pin"}, "cancel_action")
        assert error is None and status == 200
        assert connection["id"] == "arm2"
        select.assert_not_called()
    finally:
        _exit(patches)


def test_explicit_mismatch_rejects_without_dispatch():
    server = _Server(native_id="arm2")
    patches = _enter(_patch(server))
    try:
        with mock.patch.object(rap, "_describe_once",
                               return_value=(None, DESCRIPTOR, None)):
            rap._remember_operation_pin(PIN, action_id="act-pin")
            connection, rows, error, status = rap._describe_motion_rows(
                {"action_id": "act-pin", "machine_id": "desk"},
                "cancel_action")
    finally:
        _exit(patches)
    assert connection is None and rows is None
    assert status == 409
    assert error["code"] == "target_mismatch"


def test_unknown_operation_status_is_404_without_rpc():
    patches = _enter(_patch(_Server(native_id="arm2")))
    try:
        with mock.patch("domains.action_ops.lookup_action_execution",
                    return_value={"ok": True, "found": False}), \
         mock.patch("domains.action_ops.lookup_historical_action_status",
                    return_value=None), \
             mock.patch.object(rap, "_channel",
                               side_effect=AssertionError("must not open a channel")):
            payload, code = rap._action_status_payload(
                {"action_id": "op-unknown-not-local"})
    finally:
        _exit(patches)
    assert code == 404
    assert payload["code"] == "unknown_operation"


def test_native_home_without_declared_capability_sends_nothing():
    descriptor = copy.deepcopy(DESCRIPTOR)
    descriptor["rap_capabilities"] = [
        cap for cap in descriptor["rap_capabilities"]
        if cap["capability"] != "return_home"
    ]
    server = _Server(native_id="arm2")
    patches = _enter(_patch(server, registry=_Registry(descriptor)))
    try:
        with mock.patch.object(rap, "_describe_once",
                               side_effect=AssertionError("no Describe needed")):
            plan, error, status = rap._home_plan({})
    finally:
        _exit(patches)
    assert plan is None
    assert status == 409
    assert error["code"] == "home_unsupported"


def test_native_vla_contract_uses_existing_rules_not_target_groups():
    move_eef = copy.deepcopy(DESCRIPTOR)
    move_eef["rap_capabilities"] = [
        _cap("left", "move_eef", props={"target_pose": {"type": "object"}},
             semantics={"position_unit": "m", "pose_format": "xyz_xyzw"}),
        _cap("right", "move_eef", props={"target_pose": {"type": "object"}},
             semantics={"position_unit": "m", "pose_format": "xyz_xyzw"}),
    ]
    assert run_admission._native_vla_contract_error(
        {"descriptor": move_eef})

    # No trajectory.target_groups anywhere: the dual follow_trajectory contract
    # with layout + control_dt_s + interpolation is enough.
    assert run_admission._native_vla_contract_error(
        {"descriptor": DESCRIPTOR}) == ""

    missing_dt = copy.deepcopy(DESCRIPTOR)
    for cap in missing_dt["rap_capabilities"]:
        if cap["capability"] == "follow_trajectory":
            cap["definition"]["input"]["properties"].pop("control_dt_s")
    assert "control_dt_s" in run_admission._native_vla_contract_error(
        {"descriptor": missing_dt})


# ---------------------------------------------------------------- admission ---

BASE_REQ = {
    "instruction": "把香蕉放进碗里",
    "vlm_base_url": "http://vlm.local:8000",
    "vlm_model": "kimi-vlm",
    "monitor_vlm_base_url": "http://monitor.local:8000",
    "monitor_vlm_model": "monitor-vlm",
    "execution_scheme": "model",
    "vla_backend": "fake",
}


class _AdmissionServer:
    SYSTEM0_SELECTION_ERROR = ""
    _stop_epoch = 0

    def __init__(self, descriptor, native_id="g-native", selected_addr=DESK):
        import threading

        self._state_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._home_operation = None
        self._teleop_state = {}
        self._launched = False
        self._reserved = False
        self._native_id = native_id
        self._selected_addr = selected_addr
        self._descriptor = descriptor
        self.SYSTEM0_BY_ID = {"desk": {}}
        self.SYSTEM0_REGISTRY = _Registry(descriptor)
        self.SYSTEM0_REGISTRY.errors = {}
        self.SYSTEM0_REGISTRY.connections = {
            "desk": {"id": "desk", "motion_addr": DESK},
            "g-native": {"id": "g-native", "motion_addr": "10.0.0.12:50057"},
        }

    @staticmethod
    def _settings_snapshot():
        return {}

    @staticmethod
    def _snapshot():
        return {}

    @staticmethod
    def _send_reject_notice(*args, **kwargs):
        return None

    @staticmethod
    def _system0_selected_id():
        return "desk"

    def _system0_motion_addr(self, system0_id=None):
        return self._selected_addr

    def _native_context_default_machine_id(self):
        return self._native_id

    def _system0_vla_backend(self, system0_id, backend):
        return backend or "fake"

    def _system0_vla_compatibility(self, system0_id, **kwargs):
        return []  # This fixture exercises routing; negotiation has separate tests.

    def _release_run_lock(self):
        if self._run_lock.locked():
            self._run_lock.release()

    def _run_meta_patch(self, *args, **kwargs):
        return None

    def _recording_start(self, *args, **kwargs):
        raise AssertionError("must not start recording on rejection")

    def _launch_run(self, *args, **kwargs):
        raise AssertionError("must not launch on rejection")

    @property
    def _command_service(self):
        class _Service:
            @staticmethod
            def worker_environment(*args, **kwargs):
                raise AssertionError("must not reserve on rejection")
        return _Service()


def _admission_call(server, descriptor, *, registered_target=None, **request_options):
    import server as server_module
    import run_request
    from data_sources import vla_registry

    registry = {"by_id": {"fake": {
        "label": "fake", "image_passing_mode": "base64",
        "model_control_hz": 16, "interpolation": 10,
        "uri": "ws://192.0.2.1:1", "transport": "harrix-msgpack"}}}
    with mock.patch.object(run_admission, "_srv", return_value=server), \
         mock.patch.object(run_request, "_vla_backends", return_value=registry), \
         mock.patch.object(vla_registry, "vla_backends", return_value=registry), \
         mock.patch.object(sys.modules["server"], "_settings_snapshot",
                           return_value={}, create=True):
        return run_admission._submit_run_unlocked(
            {**BASE_REQ, **request_options}, registered_target=registered_target)


def test_incompatible_native_run_rejects_before_reservation():
    move_eef = copy.deepcopy(DESCRIPTOR)
    move_eef["rap_capabilities"] = [
        cap for cap in move_eef["rap_capabilities"]
        if cap["capability"] != "follow_trajectory"
    ] + [
        _cap("left", "move_eef", props={"target_pose": {"type": "object"}},
             semantics={"position_unit": "m", "pose_format": "xyz_xyzw"}),
        _cap("right", "move_eef", props={"target_pose": {"type": "object"}},
             semantics={"position_unit": "m", "pose_format": "xyz_xyzw"}),
    ]
    server = _AdmissionServer(move_eef, selected_addr="10.0.0.11:50056")
    payload, code = _admission_call(server, move_eef)
    assert code == 409, payload
    assert payload["code"] == "native_profile_incompatible"
    assert payload["pin"]["machine_id"] == "g-native"
    assert server._launched is False and server._reserved is False
    assert not server._run_lock.locked()


class _RoutedAdmissionServer(_AdmissionServer):
    RUN_FAST_ACCEPT = True

    def __init__(self):
        super().__init__(DESCRIPTOR, selected_addr=DESK)
        self.SYSTEM0_SELECTION_ERROR = 'legacy destination is unavailable'
        self.calls = {}
        self.service = SimpleNamespace(
            worker_environment=self.worker_environment,
            reserve_worker=lambda owner: self.calls.update(reserved=owner))

    @property
    def _command_service(self):
        return self.service

    def worker_environment(self, addresses, **kwargs):
        self.calls['worker'] = (addresses, kwargs)
        return {'CEREBELLUM_COMMAND_OWNER': 'owner'}

    def _system0_vla_backend(self, system0_id, backend, *, profile=None):
        assert system0_id == 'g-native'
        assert profile['descriptor']['runtime_id'] == 'runtime-arm2'
        self.calls['backend'] = copy.deepcopy(profile)
        return 'fake'

    def _preflight_robot_state(self, *, motion_addr):
        self.calls['preflight'] = motion_addr
        # Another next-task selection and registry update during admission must
        # not alter the captured target, media, descriptor or command scope.
        self._native_id = 'desk'
        self.SYSTEM0_REGISTRY.connections['g-native']['motion_addr'] = 'rebound:9'
        self.SYSTEM0_REGISTRY.descriptor = {'runtime_id': 'replacement'}

    @staticmethod
    def _system0_media_stream_base(*args):
        raise AssertionError('native admission must not resolve legacy media')

    def _recording_start(self, **kwargs):
        self.calls['recording'] = kwargs
        return object()

    @staticmethod
    def _recording_attach_grounding(*args):
        pass

    @staticmethod
    def _tri_bool(*args):
        return None

    def _launch_run(self, **kwargs):
        self.calls['launch'] = kwargs
        return {}

    def _rap_control_plan(self, *, execution_source):
        self.calls['teleop_plan'] = execution_source

    def _teleop_start(self, task_id, *, execution_source):
        self.calls['teleop'] = execution_source


def test_compatible_native_model_routes_past_legacy_anchor_without_master():
    host = _RoutedAdmissionServer()
    payload, code = _admission_call(host, DESCRIPTOR)
    assert code == 202, payload
    assert payload['pin']['machine_id'] == 'g-native'
    assert host.calls['preflight'] == '10.0.0.12:50057'
    assert host.calls['recording']['motion_addr'] == '10.0.0.12:50057'
    assert host.calls['recording']['media_stream_base'] == ''
    addresses, worker = host.calls['worker']
    assert addresses == {'10.0.0.12:50057'}
    assert worker['expected_sources']['10.0.0.12:50057']['pin']['runtime_id'] == 'runtime-arm2'
    launch = host.calls['launch']
    assert launch['admitted_motion_addr'] == '10.0.0.12:50057'
    assert launch['admitted_source'].profile_copy()['descriptor']['runtime_id'] == 'runtime-arm2'
    assert 'teleop' not in host.calls


def test_explicit_run_target_uses_prepared_snapshot_without_resolving_global_selection():
    from data_sources.registered_targets import resolve_registered_target

    host = _RoutedAdmissionServer()
    target = resolve_registered_target(host.SYSTEM0_REGISTRY, "g-native")
    forbidden = mock.Mock(side_effect=AssertionError("explicit target was already resolved"))
    host._native_context_default_machine_id = forbidden
    host._system0_selected_id = forbidden
    host.SYSTEM0_REGISTRY.probe = forbidden
    payload, code = _admission_call(host, DESCRIPTOR, registered_target=target)
    assert code == 202, payload
    assert payload["pin"]["machine_id"] == "g-native"
    assert host.calls["preflight"] == host.calls["launch"]["admitted_motion_addr"] == target.endpoints["rap_addr"]
    forbidden.assert_not_called()


def test_confirmation_rejects_different_registered_target_before_dispatch():
    from data_sources.registered_targets import resolve_registered_target

    host = _RoutedAdmissionServer()
    target = resolve_registered_target(host.SYSTEM0_REGISTRY, "g-native")
    payload, code = _admission_call(
        host, DESCRIPTOR, registered_target=target,
        expected_execution_system0="legacy-slave",
    )
    assert code == 409
    assert payload["code"] == "execution_device_changed"
    assert not host.calls
    assert not host._run_lock.locked()

    payload, code = _admission_call(
        host, DESCRIPTOR, registered_target=target,
        expected_execution_system0=target.machine_id,
    )
    assert code == 202, payload
    assert host.calls["launch"]["admitted_motion_addr"] == target.endpoints["rap_addr"]


def test_run_recording_uses_slave_endpoint_and_descriptor_without_master_registration():
    class Host(_AdmissionServer):
        def __init__(self):
            super().__init__(DESCRIPTOR, native_id=None)
            self._system0 = {'system0': 'desk', 'master': {'system0': None},
                             'slave': {'system0': 'g-native'}}
            self.SYSTEM0_BY_ID = {
                'desk': {'recording_available': True, 'descriptor': {'action': {'layout': 'desktop-layout'}}},
                'g-native': {'recording_available': True, 'descriptor': {
                    'action': {'layout': 'g-layout'}, 'state': {'gripper_range': [0, 1]},
                    'interfaces': ['StreamState']}, 'media_stream_base': 'http://g-media'},
            }
            self.recording = None

        @property
        def _command_service(self):
            return None

        def _system0_motion_addr(self, system0_id=None):
            return self.SYSTEM0_REGISTRY.connections[system0_id or 'desk']['motion_addr']

        @staticmethod
        def _preflight_robot_state(**kwargs):
            return None

        @staticmethod
        def _system0_media_stream_base(*args):
            return 'http://desktop-media'

        @staticmethod
        def _teleop_stop(*args, **kwargs):
            return None

        def _recording_start(self, **kwargs):
            self.recording = kwargs
            raise RuntimeError('test checkpoint before launch; no device calls')

    host = Host()
    _admission_call(host, DESCRIPTOR, recording=True, record_skip_vla_wait=True)
    assert host.recording is not None
    assert host.recording['motion_addr'] == '10.0.0.12:50057'
    assert host.recording['media_stream_base'] == 'http://g-media'
    assert host.recording['action_layout'] == 'g-layout'
    assert host.recording['state_gripper_range'] == [0, 1]
    assert host.recording['record_video'] is True
    assert host.recording['record_skip']['vla_wait'] is True
    assert host.recording.get('action_buffer') is None


# -------------------------------------------------- query/cancel matrix ---

from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402


class _FakeStatusTransport:
    seen: list = []

    def __init__(self, channel, address=None, **kwargs):
        type(self).seen.append(address)

    def action_status(self, query, timeout=5.0):
        return pb.ActionStatus(request_id="req-live", action_id="act-live",
                               status="running", executing_sequence=2)


def _status_call(server, payload):
    _FakeStatusTransport.seen = []
    patches = _enter([
        mock.patch.object(rap, "_optional_srv", return_value=server),
        mock.patch.object(rap, "_system0_registry",
                          return_value=server.SYSTEM0_REGISTRY),
        mock.patch("data_sources.registered_targets.resolve_registered_target",
                   side_effect=_default_resolve),
    ])
    try:
        with mock.patch("domains.action_ops.lookup_action_execution",
                        return_value={"ok": True, "found": False}), \
             mock.patch("domains.action_ops.lookup_historical_action_status",
                        return_value=None), \
             mock.patch.object(rap, "_channel",
                               return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch("cerebellum_robot.rap_transport.RapTransport",
                        _FakeStatusTransport):
            result = rap._action_status_payload(dict(payload))
    finally:
        _exit(patches)
    return result, list(_FakeStatusTransport.seen)


def test_status_local_pin_wins_over_next_selection():
    server = _Server(native_id="desk")  # next selection B
    rap._remember_operation_pin(PIN, action_id="act-live")
    (payload, code), seen = _status_call(server, {"action_id": "act-live"})
    assert code == 200, payload
    assert payload["resolution"] == "local_operation"
    assert payload["runtime"] == "arm2"
    assert seen == [ARM2]


def test_status_explicit_runtime_without_local_record_needs_no_describe():
    server = _Server(native_id="arm2")
    with mock.patch.object(rap, "_describe_once",
                           side_effect=AssertionError("query must not Describe")):
        (payload, code), seen = _status_call(
            server, {"action_id": "act-live", "runtime": "desk"})
    assert code == 200, payload
    assert payload["resolution"] == "explicit_runtime"
    assert payload["runtime"] == "desk"
    assert seen == [DESK]


def test_status_native_unknown_without_selector_is_404_not_next_native():
    server = _Server(native_id="arm2")
    (payload, code), seen = _status_call(server, {"action_id": "op-unknown"})
    assert code == 404
    assert payload["code"] == "unknown_operation"
    assert payload["need_explicit_runtime"] is True
    assert seen == []


def test_status_legacy_without_record_queries_known_selected_endpoint():
    server = _Server(native_id=None)
    (payload, code), seen = _status_call(server, {"action_id": "act-live"})
    assert code == 200, payload
    assert payload["resolution"] == "legacy_existing"
    assert seen == [DESK]


def test_status_legacy_prefers_active_direct_endpoint_pin():
    server = _Server(native_id=None)
    server._active = {"direct_address": ARM2, "direct_request_id": "req-live"}
    (payload, code), seen = _status_call(server, {"action_id": "act-live"})
    assert code == 200, payload
    assert payload["resolution"] == "legacy_existing"
    assert seen == [ARM2]


def test_status_explicit_selector_mismatch_with_local_pin_rejects_no_rpc():
    server = _Server(native_id="arm2")
    rap._remember_operation_pin(PIN, action_id="act-live")
    (payload, code), seen = _status_call(
        server, {"action_id": "act-live", "runtime": "desk"})
    assert code == 409
    assert payload["code"] == "target_mismatch"
    assert seen == []


# ---------------------------------------------- review 114 negative matrix ---

PIN_DESK = dict(PIN, machine_id="desk", rap_addr=DESK)


def _pin_for(machine_id, rap_addr):
    return dict(PIN, machine_id=machine_id, rap_addr=rap_addr)


def _remember_two_same_action():
    rap._remember_operation_pin(_pin_for("arm2", ARM2),
                                action_id="a1", request_id="r1")
    rap._remember_operation_pin(_pin_for("desk", DESK),
                                action_id="a1", request_id="r2")


def test_h1_same_action_id_two_devices_both_ids_selects_original():
    server = _Server(native_id="desk")
    _remember_two_same_action()
    (payload, code), seen = _status_call(
        server, {"action_id": "a1", "request_id": "r1"})
    assert code == 200, payload
    assert payload["runtime"] == "arm2"
    assert seen == [ARM2]


def test_h1_action_only_ambiguous_is_409_zero_rpc():
    server = _Server(native_id="desk")
    _remember_two_same_action()
    (payload, code), seen = _status_call(server, {"action_id": "a1"})
    assert code == 409, payload
    assert payload["code"] == "ambiguous_operation"
    assert payload.get("need_explicit_runtime") is True
    assert seen == []


def test_h1_explicit_runtime_disambiguates_without_describe():
    server = _Server(native_id="desk")
    _remember_two_same_action()
    with mock.patch.object(rap, "_describe_once",
                           side_effect=AssertionError("must not Describe")):
        (payload, code), seen = _status_call(
            server, {"action_id": "a1", "runtime": "arm2"})
    assert code == 200, payload
    assert payload["resolution"] == "local_operation"
    assert seen == [ARM2]


def test_h1_cross_namespace_ids_must_both_match():
    server = _Server(native_id="arm2")
    rap._remember_operation_pin(_pin_for("arm2", ARM2),
                                action_id="a1", request_id="r1")
    rap._remember_operation_pin(_pin_for("desk", DESK),
                                action_id="r2", request_id="a1")
    (payload, code), seen = _status_call(
        server, {"action_id": "a1", "request_id": "r2"})
    assert code == 404, payload
    assert payload["code"] == "unknown_operation"
    assert seen == []


def test_h1_journal_collision_requires_both_ids_and_ambiguity():
    rows = [
        {"action_id": "a1", "request_id": "r1",
         "extra": {"target_pin": _pin_for("arm2", ARM2)}},
        {"action_id": "a1", "request_id": "r2",
         "extra": {"target_pin": _pin_for("desk", DESK)}},
    ]
    server = _Server(native_id="desk")
    with mock.patch("domains.action_ops.read_action_journal",
                    return_value={"rows": rows, "total": 2}):
        (payload, code), seen = _status_call(
            server, {"action_id": "a1", "request_id": "r1"})
        assert code == 200, payload
        assert payload["runtime"] == "arm2"
        assert seen == [ARM2]
        (ambiguous, code), seen = _status_call(
            server, {"action_id": "a1"})
    assert code == 409
    assert ambiguous["code"] == "ambiguous_operation"
    assert seen == []


def _real_registry_patches(server):
    return [mock.patch.object(rap, "_optional_srv", return_value=server)]


def test_m1_cancel_uses_pinned_snapshot_after_registry_repoint():
    server = _Server(native_id="arm2")
    rap._remember_operation_pin(_pin_for("arm2", ARM2), action_id="act-pin")
    server.SYSTEM0_REGISTRY.connections["arm2"] = {
        "id": "arm2", "motion_addr": "10.0.0.99:50099"}
    captured = {}
    patches = _enter(_real_registry_patches(server))
    try:
        with mock.patch.object(rap, "_describe_once",
                               return_value=(None, DESCRIPTOR, None)), \
             mock.patch.object(rap, "_execute_rap_call",
                               side_effect=lambda connection, *a, **k: (
                                   captured.update(addr=connection["motion_addr"])
                                   or ({"ok": True, "action_id": "act-pin",
                                        "request_id": "req-pin"}, 200))), \
             mock.patch("domains.action_ops._journal"):
            payload, code = rap.control_rap_operation(
                "action", {"action": "cancel",
                           "params": {"action_id": "act-pin"},
                           "confirm": True})
    finally:
        _exit(patches)
    assert code == 200, payload
    assert captured["addr"] == ARM2


def test_m1_cancel_still_reaches_old_endpoint_after_unregister():
    server = _Server(native_id="arm2")
    rap._remember_operation_pin(_pin_for("arm2", ARM2), action_id="act-pin")
    del server.SYSTEM0_REGISTRY.connections["arm2"]
    captured = {}
    patches = _enter(_real_registry_patches(server))
    try:
        with mock.patch.object(rap, "_describe_once",
                               return_value=(None, DESCRIPTOR, None)), \
             mock.patch.object(rap, "_execute_rap_call",
                               side_effect=lambda connection, *a, **k: (
                                   captured.update(addr=connection["motion_addr"])
                                   or ({"ok": True, "action_id": "act-pin",
                                        "request_id": "req-pin"}, 200))), \
             mock.patch("domains.action_ops._journal"):
            payload, code = rap.control_rap_operation(
                "action", {"action": "cancel",
                           "params": {"action_id": "act-pin"},
                           "confirm": True})
    finally:
        _exit(patches)
    assert code == 200, payload
    assert captured["addr"] == ARM2


def test_m1_forged_pin_connection_json_is_rejected():
    payload, code = rap._rap_call_payload({
        "targets": [{"instance_id": "left", "capability": "cancel_action",
                     "action": {}}],
        "_pin_connection": {"id": "arm2", "motion_addr": "10.0.0.99:50099"},
    }, actor="tester")
    assert code == 400, payload
    assert payload["code"] == "invalid_argument"


def test_l6_legacy_alias_same_motion_addr_is_not_false_409():
    server = _Server(native_id="arm2")
    server.SYSTEM0_REGISTRY.connections["arm2-alias"] = {
        "id": "arm2-alias", "motion_addr": ARM2}
    rap._remember_operation_pin(_pin_for("arm2", ARM2), action_id="act-alias")
    (payload, code), seen = _status_call(
        server, {"action_id": "act-alias", "runtime": "arm2-alias"})
    assert code == 200, payload
    assert payload["resolution"] == "local_operation"
    assert seen == [ARM2]


@pytest.mark.parametrize('scheme', ['observe', 'manual'])
def test_native_observe_and_manual_use_original_target_after_next_selection_changes(scheme):
    host = _RoutedAdmissionServer()
    import server as server_module
    import run_request

    with mock.patch.object(run_admission, "_srv", return_value=host), \
         mock.patch.object(run_request, "_vla_backends",
                           return_value={"by_id": {"fake": {
                               "label": "fake", "image_passing_mode": "base64",
                               "model_control_hz": 16, "interpolation": 10}}}):
        payload, code = run_admission._submit_run_unlocked({
            **BASE_REQ, "execution_scheme": scheme})
    assert code == 202, payload
    launch = host.calls['launch']
    assert launch['admitted_motion_addr'] == '10.0.0.12:50057'
    assert launch['admitted_system0'] == 'g-native'
    assert host.calls['recording']['motion_addr'] == '10.0.0.12:50057'
    assert 'worker' not in host.calls
    if scheme == 'manual':
        assert host.calls['teleop_plan'] is launch['admitted_source']
        assert host.calls['teleop'] is launch['admitted_source']
    else:
        assert 'teleop' not in host.calls


@pytest.mark.parametrize("plan_error", [None, "input and output arms must be distinct on the same RAP"])
def test_manual_admission_uses_rap_pair_even_when_legacy_flag_is_false(plan_error):
    host = _RoutedAdmissionServer()
    host.SYSTEM0_SELECTION_ERROR = ""
    host._native_id = None
    host._system0 = {"master": {"system0": "desk"}, "slave": {"system0": "desk"}}
    host.SYSTEM0_BY_ID["desk"] = {"teleop_available": False, "descriptor": DESCRIPTOR}
    host._system0_media_stream_base = lambda _: ""
    if plan_error:
        host._rap_control_plan = mock.Mock(side_effect=ValueError(plan_error))

    payload, code = _admission_call(host, DESCRIPTOR, execution_scheme="manual")
    if plan_error:
        assert code == 400, payload
        assert payload["code"] == "teleop_pair_incompatible"
        assert plan_error in payload["error"]
        assert not host.calls and not host._run_lock.locked()
    else:
        assert code == 202, payload
        assert host.calls["teleop"] is host.calls["teleop_plan"]
        assert host.calls["teleop"].machine_id == "desk"


def test_native_replay_admission_uses_execution_pin_and_native_capture_contract():
    host = _RoutedAdmissionServer()
    host.SYSTEM0_SELECTION_ERROR = ""
    host._native_id = None
    host._system0 = {"master": {"system0": "desk"}, "slave": {"system0": "desk"}}
    host._system0_media_stream_base = lambda _: ""
    spec = {"action_layout": "left_xyz_rpy_gripper,right_xyz_rpy_gripper",
            "stream_state_available": True, "state_gripper_range": [-.1, 4],
            "action_gripper_range": [0, 4]}
    host.SYSTEM0_BY_ID["desk"] = {
        "descriptor": DESCRIPTOR, "takeover_replay_available": True, "native_replay_contract": spec,
    }
    host._rap_control_plan = mock.Mock()
    host._system0_vla_backend = lambda *_args, **_kwargs: "fake"

    payload, code = _admission_call(host, DESCRIPTOR, takeover_replay=True)
    assert code == 202, payload
    recording = host.calls["recording"]
    pin = host.calls["launch"]["admitted_source"]
    assert recording["capture_replay"] and recording["replay_execution_source"] is pin
    assert {k: recording[k] for k in spec} == spec
    host._rap_control_plan.assert_called_once_with(follow=True, execution_source=pin)
