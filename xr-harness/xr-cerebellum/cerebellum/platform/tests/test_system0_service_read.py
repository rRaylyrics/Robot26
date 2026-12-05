"""Focused developer regressions for explicit one-shot service reads.

The fixture is local public protobuf declarations plus in-process fakes. It
uses no private Describe JSON path, real runtime endpoint, or network server,
so it is portable across developer checkouts.
"""
import pytest

from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct
import system0_inputs
from system0_inputs import InputPool, selected_targets

ENV_STATE = {"instance_id": "environment", "capability": "state"}
ENV_RESET = {"instance_id": "environment", "capability": "reset"}
ROBOT_STATE = {"instance_id": "robot", "capability": "state"}

DESCRIPTION = {"rap_capabilities": [
    {"instance_id": "environment", "capability": "state", "definition": {
        "kind": "service", "access": "read", "semantics": {"max_rate_hz": 1}}},
    {"instance_id": "environment", "capability": "reset", "definition": {
        "kind": "service", "access": "write"}},
    {"instance_id": "robot", "capability": "state", "definition": {
        "kind": "state", "semantics": {"max_rate_hz": 20}}},
]}


class _Call:
    def __init__(self, frame):
        self.frame, self.cancelled, self._sent = frame, False, False

    def __iter__(self):
        return self

    def __next__(self):
        if self._sent:
            raise StopIteration
        self._sent = True
        return self.frame

    def cancel(self):
        self.cancelled = True


class _Channel:
    def __init__(self):
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


def _connection(monkeypatch):
    class Connection:
        def __init__(self, channel, *, metrics_peer=None):
            self.state = object()

    monkeypatch.setattr(system0_inputs, "RapConnection", Connection)


def _pool(description):
    pool = InputPool()
    connection = {"id": "native", "motion_addr": "127.0.0.1:1",
                  "input_targets": [ENV_STATE], "input_rate_hz": 5}
    pool.sync({"native": connection},
              {"native": {"descriptor": description}})
    return pool


def test_declared_read_service_uses_explicit_native_once(monkeypatch):
    requests, calls, channels = [], [], []

    class NativeState:
        def Read(self, request, timeout=None):
            requests.append((request, timeout))
            frame = pb.DataFrame(samples=[pb.Sample(
                target=pb.TargetRef(**ENV_STATE),
                values=struct({"objects": ["cup"]}))])
            call = _Call(frame)
            calls.append(call)
            return call

    class Transport:
        def __init__(self, channel, *, metrics_peer=None):
            assert isinstance(channel, _Channel)
            self.state = NativeState()

    class Managed:
        def __init__(self, address, upstream):
            pass

        def Read(self, *args, **kwargs):
            raise AssertionError("managed observation cannot read service kinds")

    def channel(*args, **kwargs):
        value = _Channel()
        channels.append(value)
        return value

    _connection(monkeypatch)
    monkeypatch.setattr(system0_inputs, "RapTransport", Transport)
    monkeypatch.setattr(system0_inputs, "Reader", Managed)
    monkeypatch.setattr(system0_inputs.grpc, "insecure_channel", channel)

    result = _pool(DESCRIPTION).read_once("native", [ENV_STATE])

    assert result["frames"]["service"]["samples"][0]["values"] == {"objects": ["cup"]}
    request, timeout = requests[0]
    assert [(t.instance_id, t.capability) for t in request.targets] == [
        ("environment", "state")]
    assert request.mode == pb.ONCE
    assert request.rate_hz == 0
    assert timeout == 5
    assert calls[0].cancelled is True
    assert channels[0].closed is True


def test_normal_robot_state_keeps_managed_one_shot_route(monkeypatch):
    requests, native_use = [], []

    class Managed:
        def __init__(self, address, upstream):
            pass

        def Read(self, request, timeout=None):
            requests.append((request, timeout))
            return _Call(pb.DataFrame(samples=[pb.Sample(
                target=pb.TargetRef(**ROBOT_STATE),
                values=struct({"positions": [0.1, 0.2]}))]))

    class Transport:
        def __init__(self, *args, **kwargs):
            native_use.append(True)

    _connection(monkeypatch)
    monkeypatch.setattr(system0_inputs, "Reader", Managed)
    monkeypatch.setattr(system0_inputs, "RapTransport", Transport)
    monkeypatch.setattr(system0_inputs.grpc, "insecure_channel",
                        lambda *a, **k: _Channel())

    result = _pool(DESCRIPTION).read_once("native", [ROBOT_STATE])

    assert result["frames"]["state"]["samples"][0]["values"]["positions"] == [0.1, 0.2]
    assert requests[0][0].mode == pb.ONCE
    assert native_use == []


def test_service_gate_rejects_write_undeclared_and_default_continuous():
    legacy = {"rap_capabilities": [
        {"instance_id": "robot", "capability": "state",
         "definition": {"kind": "state"}}]}
    assert selected_targets({"input_targets": [ROBOT_STATE], "input_rate_hz": 5},
                            legacy) == {"state": [ROBOT_STATE]}
    assert selected_targets({"input_targets": [ENV_STATE], "input_rate_hz": 5},
                            DESCRIPTION, allow_read_services=True) == {
                                "service": [ENV_STATE]}
    for target in (ENV_RESET, {"instance_id": "environment", "capability": "ghost"}):
        with pytest.raises(ValueError, match="unknown RAP input target"):
            selected_targets({"input_targets": [target], "input_rate_hz": 5},
                             DESCRIPTION, allow_read_services=True)
    with pytest.raises(ValueError, match="unknown RAP input target"):
        selected_targets({"input_targets": [ENV_STATE], "input_rate_hz": 5},
                         DESCRIPTION)
    slow_state = {"rap_capabilities": [
        {"instance_id": "robot", "capability": "state",
         "definition": {"kind": "state", "semantics": {"max_rate_hz": 1}}}]}
    with pytest.raises(ValueError, match="does not support 5 Hz"):
        selected_targets({"input_targets": [ROBOT_STATE], "input_rate_hz": 5},
                         slow_state)
