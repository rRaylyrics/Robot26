"""Registered-machine native action regression (development doubles only).

The positive path uses the real ``RapTransport.execute`` and the real
``platform_commands.Motion`` routing -> local worker IPC server ->
``Gateway.execute``.  Only the leaf device behind the gateway is doubled.  It
therefore exercises the production command_routing path rather than inserting
the gateway inside a fake transport.
"""
from __future__ import annotations

import pathlib
import sys
import threading
from contextlib import contextmanager

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from domains import rap  # noqa: E402
from execution import ipc as command_ipc  # noqa: E402
from execution.gateway import ControlError, Gateway, Lease  # noqa: E402

PRIMARY = "127.0.0.1:50055"
NONPRIMARY = "127.0.0.1:50056"


def _result(**values):
    value = Struct()
    ParseDict(values, value)
    return value


PUBLIC = {
    "protocol_version": "3",
    "runtime_id": "runtime-arm2",
    "devices": [{"instance_id": "probe", "type": "sensor"}],
    "capabilities": [{
        "instance_id": "probe",
        "capability": "sample_once",
        "verification": "verified",
        "definition": {
            "profile": "rap://vendor/sample-once/v1",
            "kind": "action",
            "summary": "vendor native probe",
            "semantics": {},
            "input": {
                "type": "object",
                "properties": {"temperature": {"type": "number"}},
                "required": ["temperature"],
                "additionalProperties": False,
            },
            "output": {"type": "object"},
        },
    }, {
        "instance_id": "probe",
        "capability": "status",
        "verification": "verified",
        "definition": {"profile": "rap://vendor/status/v1", "kind": "state",
                       "summary": "state", "semantics": {}, "input": {},
                       "output": {}},
    }],
}


class _Registry:
    def __init__(self, connections):
        self.connections = connections
        self.errors = {}


class _Server:
    def __init__(self, command_service):
        self._command_service = command_service
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active = {}
        self._home_operation = None
        self._teleop_state = {}
        self._takeover = {}
        self.SYSTEM0_REGISTRY = _Registry({
            "desk": {"id": "desk", "label": "primary", "motion_addr": PRIMARY},
            "arm2": {"id": "arm2", "label": "nonprimary", "motion_addr": NONPRIMARY},
        })

    @staticmethod
    def _system0_selected_id():
        return "desk"

    def _system0_motion_addr(self):
        return PRIMARY

    @staticmethod
    @contextmanager
    def _control_guarded(domains, actor=""):
        yield


class _Call:
    def __init__(self, events):
        self._events = list(events)
        self.cancelled = False

    def __iter__(self):
        return iter(self._events)

    def cancel(self):
        self.cancelled = True


class _LeafMotion:
    def __init__(self):
        self.calls = []
        self.control_calls = []

    def ExecuteAction(self, requests, timeout=None):
        packets = list(requests)
        self.calls.append(packets)
        request_id = packets[0].request_id
        return _Call([
            pb.ActionEvent(type="progress", action=pb.ActionStatus(
                action_id="act-1", request_id=request_id, status="running",
                published_steps=3, published_unix_ms=200,
                result=_result(first_command_unix_ms=111,
                               confirmed_executed_steps=1,
                               may_have_executed=True,
                               execution_state="partial",
                               command_clock_id="host:test:unix",
                               command_time_source="native_env_step_completed"))),
            pb.ActionEvent(type="completed", action=pb.ActionStatus(
                action_id="act-1", request_id=request_id, status="succeeded",
                published_steps=4, published_unix_ms=300,
                result=_result(last_command_unix_ms=222,
                               first_command_unix_ms=111,
                               confirmed_executed_steps=2,
                               may_have_executed=True,
                               execution_state="partial",
                               command_clock_id="host:test:unix",
                               command_time_source="native_env_step_completed"))),
        ])

    def Control(self, request, timeout=None):
        self.control_calls.append(request)
        if request.WhichOneof("command") == "stop":
            return pb.ControlResponse(stopped=Empty())
        return pb.ControlResponse()


class _Connection:
    def __init__(self):
        self.motion = _LeafMotion()
        self.idle_calls = 0

    def idle(self, timeout):
        self.idle_calls += 1

    def close(self):
        pass


@pytest.fixture()
def machine(monkeypatch, tmp_path):
    leaf = _Connection()
    gateway = Gateway(lambda: {PRIMARY, NONPRIMARY},
                      connect=lambda address: leaf)
    command = command_ipc.Server(gateway).start()
    server = _Server(command)
    monkeypatch.setitem(sys.modules, "server", server)
    monkeypatch.setattr(rap, "RAP_REGISTRY_PATH", str(tmp_path / "rap.json"))
    rap._CATALOG.update(at=0.0, value=None, key="")
    monkeypatch.setattr(rap, "_describe_once",
                        lambda connection, timeout=5.0: (object(), PUBLIC, ""))
    try:
        yield gateway, leaf, command
    finally:
        command.close()


def test_real_transport_routing_keeps_nonprimary_endpoint_and_gateway_once(machine):
    gateway, leaf, _command = machine
    observed = []

    def observer(address, direction, message):
        observed.append((address, direction, message,
                         gateway.snapshot(address)))

    gateway.add_action_observer(observer)
    real_execute = gateway.execute
    entered = []

    def counted_execute(*args, **kwargs):
        entered.append(args[0])
        return real_execute(*args, **kwargs)

    gateway.execute = counted_execute

    payload, code = rap.control_rap_operation("call", {
        "machine_id": "arm2",
        "instance_id": "probe",
        "capability": "sample_once",
        "input": {"temperature": 42.5},
        "request_id": "req-ipc-1",
        "confirm": True,
    }, actor="alice")

    assert code == 200, (payload.get("code"), payload.get("error"))
    assert payload["executed"] is True
    assert entered == [NONPRIMARY], "one Gateway.execute on the registered endpoint"
    assert len(leaf.motion.calls) == 1, "leaf receives one SDK write"
    packet = leaf.motion.calls[0][0]
    assert packet.targets[0].instance_id == "probe"
    assert packet.targets[0].capability == "sample_once"
    assert MessageToDict(packet.targets[0].action) == {"temperature": 42.5}
    assert [item[1] for item in observed] == ["publish", "event", "event"]
    assert all(item[0] == NONPRIMARY for item in observed)
    publish_snapshot = observed[0][3]
    assert publish_snapshot["owner"], "lease owner visible before the leaf write"
    assert publish_snapshot["request_id"] == "req-ipc-1"
    progress = observed[1][2].action
    assert progress.published_steps == 3
    assert progress.result["first_command_unix_ms"] == 111
    assert progress.result["command_clock_id"] == "host:test:unix"
    terminal = observed[2][2].action
    assert terminal.result["last_command_unix_ms"] == 222
    assert terminal.result["confirmed_executed_steps"] == 2


def test_machine_action_negative_cases_write_nothing(machine):
    gateway, leaf, _command = machine
    cases = [
        ({"machine_id": "missing", "instance_id": "probe",
          "capability": "sample_once", "input": {"temperature": 1}},
         "runtime_not_found", 404),
        ({"machine_id": "arm2", "instance_id": "probe",
          "capability": "status", "input": {}}, "invalid_target", 400),
        ({"machine_id": "arm2", "instance_id": "probe",
          "capability": "sample_once", "input": {"temperature": "hot"}},
         "schema_validation_failed", 400),
        ({"machine_id": "arm2", "instance_id": "probe",
          "capability": "sample_once", "input": "raw"}, "invalid_argument", 400),
    ]
    for body, expected, status in cases:
        body.update({"confirm": True, "request_id": "req-negative"})
        payload, code = rap.control_rap_operation("call", body, actor="alice")
        assert code == status, (expected, payload)
        assert payload.get("code") == expected or any(
            issue.get("code") == expected for issue in payload.get("issues", [])), payload
    assert leaf.motion.calls == []
    assert gateway.snapshot(NONPRIMARY)["owner"] is None


def test_gateway_rejects_other_actor_and_cancel_before_sdk_write():
    leaf = _Connection()
    gateway = Gateway(lambda: {PRIMARY, NONPRIMARY},
                      connect=lambda address: leaf)
    gateway.reserve(PRIMARY, "alice")
    with pytest.raises(ControlError) as busy:
        list(gateway.execute(PRIMARY, "bob", [pb.ActionInput(
            request_id="req-other", sequence=1)], authorize=lambda: None))
    assert busy.value.code == "control_reserved"
    assert leaf.motion.calls == []

    with pytest.raises(ControlError) as wrong:
        gateway.control(PRIMARY, "bob", pb.ControlRequest(
            cancel=pb.ActionQuery(request_id="req-other")))
    assert wrong.value.code in {"unknown_owned_action", "owner_mismatch"}
    assert leaf.motion.control_calls == []

    device = gateway._device(PRIMARY)
    device.active = Lease("alice", "req-owned")
    with pytest.raises(ControlError) as scoped:
        gateway.control(PRIMARY, "bob", pb.ControlRequest(
            cancel=pb.ActionQuery(request_id="req-owned")))
    assert scoped.value.code == "owner_mismatch"
    assert leaf.motion.control_calls == []

def test_legacy_targets_with_top_level_keys_use_declared_dispatcher(machine):
    _gateway, leaf, _command = machine
    payload, code = rap.control_rap_operation("call", {
        "runtime": "arm2",
        "targets": [{"instance_id": "probe", "capability": "sample_once",
                     "action": {"temperature": 42.5}}],
        "instance_id": "probe", "capability": "status",
        "request_id": "req-legacy-1", "confirm": True,
    }, actor="alice")
    assert code == 200, (payload.get("code"), payload.get("error"))
    assert payload["executed"] is True
    assert len(leaf.motion.calls) == 1
    packet = leaf.motion.calls[0][0]
    assert packet.targets[0].instance_id == "probe"
    assert packet.targets[0].capability == "sample_once"
    assert MessageToDict(packet.targets[0].action) == {"temperature": 42.5}

    conflict, status = rap.control_rap_operation("call", {
        "machine_id": "arm2",
        "instance_id": "probe", "capability": "sample_once",
        "input": {"temperature": 1},
        "targets": [{"instance_id": "probe", "capability": "sample_once",
                     "action": {"temperature": 1}}],
        "confirm": True,
    }, actor="alice")
    assert status == 400
    assert conflict.get("code") == "invalid_argument"


def test_completed_direct_action_releases_without_extra_control_stop(machine):
    """A terminal native action is bookkeeping-released, not stopped again."""
    gateway, leaf, _command = machine
    payload, code = rap.control_rap_operation("call", {
        "machine_id": "arm2",
        "instance_id": "probe",
        "capability": "sample_once",
        "input": {"temperature": 42.5},
        "request_id": "req-terminal-release",
        "confirm": True,
    }, actor="alice")
    assert code == 200, (payload.get("code"), payload.get("error"))
    assert payload["status"] == "succeeded"
    assert leaf.motion.control_calls == []
    snapshot = gateway.snapshot(NONPRIMARY)
    assert snapshot["owner"] is None
    assert snapshot["reservation"] is None
