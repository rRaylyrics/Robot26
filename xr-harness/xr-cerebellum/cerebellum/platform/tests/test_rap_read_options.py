"""RAP MCP read options reach the chosen native owner as one validated batch."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.protobuf.json_format import MessageToDict

from cerebellum_robot import platform_observations
from cerebellum_robot.rap_protocol import rap_pb2 as legacy
from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from domains import rap
from observations.service import Service
from observations.ipc import Server


TARGETS = [{"instance_id": name, "capability": "state"} for name in ("left", "right")]
OPTIONS_SCHEMA = {"type": "object", "required": ["precision"], "additionalProperties": False,
                  "properties": {"precision": {"type": "integer", "minimum": 1}}}


@pytest.fixture
def model(monkeypatch):
    public = {"protocol_version": "3", "capabilities": [
        {**target, "definition": {"kind": "state", "access": "read", "read_options": OPTIONS_SCHEMA}}
        for target in TARGETS]}
    connection = {"id": "fixture", "motion_addr": "fixture-only"}
    monkeypatch.setattr(rap, "_resolve_operation_target", lambda _: (connection, None, "explicit_runtime"))
    describe = Mock(return_value=(None, public, ""))
    monkeypatch.setattr(rap, "_describe_once", describe)
    monkeypatch.setattr(rap, "_unavailable_read_targets", lambda *args: pytest.fail("second catalogue"))
    return public, describe


class ReadStream:
    def __init__(self, request):
        self.closed = False
        self.frame = pb.DataFrame(sequence=7, skew_ms=1, samples=[
            pb.Sample(target=t, clock_id="fixture", timestamp_unix_ns=51) for t in request.targets])
        for sample in self.frame.samples:
            sample.values.SetInParent()
            sample.values.update(dict(request.options))

    def __next__(self):
        return self.frame

    def cancel(self):
        self.closed = True


@pytest.mark.parametrize("route", ["direct", "local", "ipc"])
@pytest.mark.parametrize("options", [{"precision": 3}, {}])
def test_option_batch_preserves_native_frame_and_consumer_budgets(model, monkeypatch, route, options):
    resident = route != "direct"
    requests, calls = [], []
    def read(request, timeout):
        requests.append(request)
        call = ReadStream(request)
        calls.append(call)
        return call
    stub = SimpleNamespace(Read=read)
    channel = Mock()
    monkeypatch.setattr(rap, "_channel", lambda *_: pytest.fail("owner bypass") if resident else channel)
    monkeypatch.setattr(rpc, "RAPStub", lambda _: stub)
    public, describe = model
    if not options:
        for row in public["capabilities"]:
            row["definition"]["read_options"] = {}
    caps = [pb.CapabilityInstance(instance_id=t["instance_id"], capability=t["capability"],
            definition=pb.CapabilityDefinition(kind="state", access="read")) for t in TARGETS]
    connection = SimpleNamespace(version="3", description=pb.Description(capabilities=caps), stub=stub)
    device = SimpleNamespace(state=SimpleNamespace(c=connection), channel=Mock(),
                             describe=lambda _: legacy.Description(protocol_version="3"))
    service = Service(allowed=lambda: ["fixture-only"], device_factory=lambda _: device) if resident else None
    monkeypatch.setattr(platform_observations, "_LOCAL", service)
    monkeypatch.delenv("CEREBELLUM_OBSERVATION_URL", raising=False)
    server = None
    if route == "ipc":
        server = Server(service).start()
        platform_observations.install_local(None)
    try:
        result, code = rap.control_rap_operation("state", {"targets": TARGETS, "options": options,
            "max_age_ms": 0, "max_skew_ms": 17})
        assert code == 200 and result["ok"], result
        assert result["request"]["options"] == options
        assert result["frame"]["sequence"] == "7" and result["frame"]["skew_ms"] == 1
        assert len(requests) == len(calls) == 1 and calls[0].closed
        query = requests[0]
        assert [MessageToDict(t, preserving_proto_field_name=True) for t in query.targets] == TARGETS
        assert query.HasField("options") and dict(query.options) == options
        assert (query.max_age_ms, query.max_skew_ms) == (0, 17)
        assert [s["clock_id"] for s in result["frame"]["samples"]] == ["fixture", "fixture"]
        assert [s["values"] for s in result["frame"]["samples"]] == [options, options]
        describe.assert_called_once()
    finally:
        if server is not None:
            server.close()
        elif service is not None:
            service.close()


@pytest.mark.parametrize("options,version,second_schema,expected", [
    (None, "3", OPTIONS_SCHEMA, "invalid_read_options"),
    ({"precision": 9007199254740993}, "3", OPTIONS_SCHEMA, "invalid_read_options"),
    ({"precision": 4}, "2", OPTIONS_SCHEMA, "read_options_unsupported"),
    ({}, "3", OPTIONS_SCHEMA, "invalid_read_options"),
    ({"precision": 4}, "3", {}, "invalid_read_options"),
    ({"precision": 4}, "3", {"type": "object", "properties": {"precision": {"maximum": 3}}},
     "invalid_read_options"),
    ({"precision": 4}, "3", {"$ref": "https://example.invalid/schema"}, "invalid_read_options_schema"),
])
def test_read_option_errors_never_open_native_read(model, monkeypatch, options, version, second_schema, expected):
    public, _ = model
    public["protocol_version"] = version
    public["capabilities"][-1]["definition"]["read_options"] = second_schema
    monkeypatch.setattr(rap, "_channel", lambda *_: pytest.fail("Read after invalid options"))
    with pytest.raises(rap._RapError) as failure:
        rap.control_rap_operation("state", {"targets": TARGETS, "options": options})
    assert failure.value.code == expected
