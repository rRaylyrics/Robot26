"""Full native RAP v3 view from the same Describe call as the legacy projection.

The checked-in JSON is an anonymous structural fixture derived from an
authorized Describe: 8 capabilities (including management/environment
services), 12 devices and the complete status/contracts/relations/resources
catalogues.  It is developer regression material only, not live evidence,
readiness, calibration or acceptance data.
"""
import json
import pytest
from pathlib import Path
from types import SimpleNamespace

from google.protobuf.json_format import MessageToDict, ParseDict

from cerebellum_robot import rap_connection
from cerebellum_robot.rap_protocol import rap_pb2 as pb2
from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
import rap_discovery
from domains import rap as rap_domain

FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "rap"
           / "v3-native-full-describe.fixture.json")


def raw_json():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def raw_message():
    # No ignore_unknown_fields: schema drift must fail instead of silently
    # dropping fields from the whole-view equality check.
    return ParseDict(raw_json(), v3.Description())


def state_with(message):
    connection = SimpleNamespace(
        version="3", pb=v3, description=message,
        capabilities={(c.instance_id, c.capability): c for c in message.capabilities},
        negotiate=lambda timeout=5: None,
        stub=SimpleNamespace(Describe=lambda *a, **k: message),
        legacy=(None, None, None),
    )
    connection.update_description = lambda value: rap_connection.Connection.update_description(connection, value)
    return rap_connection.State(connection), connection


def public_of(message):
    return MessageToDict(message, preserving_proto_field_name=True)


def test_native_view_equals_the_whole_fixture_description():
    raw = raw_json()
    assert rap_discovery._native_view(raw_message(), None) == raw
    assert len(raw["capabilities"]) == 8
    assert len(raw["devices"]) == 12
    assert len(raw["contracts"]) == 8
    assert len(raw["relations"]) == 10
    assert len(raw["resources"]) == 12
    assert any(c["instance_id"] == "environment" for c in raw["capabilities"])


def test_fixture_is_anonymous_and_repo_relative():
    blob = FIXTURE.read_text(encoding="utf-8")
    assert "/Users/" not in blob
    assert "dev-dds" not in blob
    assert "roboverse_pack" not in blob


def test_x2real_branch_forwards_caller_timeout(monkeypatch):
    description = v3.Description(protocol_version="3", runtime_id="x")
    cap = description.capabilities.add(instance_id="arm", capability="move_eef")
    cap.definition.profile = "rap://x2real/move_eef/v1"
    seen = []
    monkeypatch.setattr(rap_discovery, "x2real_descriptor",
                        lambda connection, msg, timeout=3: seen.append(timeout) or {"kind": "simulation"})
    assert rap_discovery._map_description({"id": "x"}, description, timeout=7)["kind"] == "simulation"
    assert seen == [7]


def test_capability_without_definition_cannot_fake_gripper_or_input_mode():
    import system0_requirements
    descriptor = {"rap_capabilities": [
        {"instance_id": "unknown", "capability": "state"}]}
    assert system0_requirements.gripper_supported(descriptor) is False
    modes = system0_requirements.input_modes(descriptor)
    assert modes["handles"] is False and modes["default"] is None


def test_raw_cache_is_full_and_projection_stays_legacy_four():
    state, connection = state_with(raw_message())
    projected = state.Describe(pb2.DescribeRequest())
    assert len(projected.capabilities) == 4
    assert not any(c.definition.kind == "service" for c in projected.capabilities)
    assert not any(d.instance_id == "environment" for d in projected.devices)
    raw = state.RawDescription()
    assert len(raw.capabilities) == 8
    assert raw is not connection.description
    raw.capabilities[0].capability = "mutated"
    assert state.RawDescription().capabilities[0].capability == "state"


def test_native_descriptor_keeps_environment_and_full_catalogues():
    state, _ = state_with(raw_message())
    projected = state.Describe(pb2.DescribeRequest())
    native = state.RawDescription()
    descriptor = rap_discovery.native_description({"id": "roboverse"}, projected, native=native)
    assert len(descriptor["rap_capabilities"]) == 8
    assert len(descriptor["rap_devices"]) == 12
    assert any(c["instance_id"] == "environment" for c in descriptor["rap_capabilities"])
    assert {c["capability"] for c in descriptor["rap_capabilities"]} >= {"stop", "description", "reset"}
    view = descriptor["native_view"]
    assert len(view["contracts"]) == 8
    assert len(view["relations"]) == 10
    assert len(view["resources"]) == 12
    assert len(view["status"]["capabilities"]) == 8


def test_capability_rows_keep_actual_access_and_unknown_service():
    rows = rap_domain._capability_rows(public_of(raw_message()))
    assert len(rows) == 8
    by_key = {(r["instance_id"], r["capability"]): r for r in rows}
    assert by_key[("environment", "description")]["access"] == "read"
    assert by_key[("environment", "reset")]["access"] == "write"
    assert by_key[("robot", "stop")]["kind"] == "service"
    assert {r["access"] for r in rows} == {"read", "write"}


def test_env_readonly_allowed_but_write_and_unknown_rejected(monkeypatch):
    rows = rap_domain._capability_rows(public_of(raw_message()))
    monkeypatch.setattr(rap_domain, "rap_snapshot_payload",
                        lambda **kwargs: {"runtimes": [{"id": "r", "capabilities": rows}]})
    connection = {"id": "r"}
    allowed = [{"instance_id": "environment", "capability": "description"},
               {"instance_id": "environment", "capability": "state"}]
    assert rap_domain._unavailable_read_targets(connection, allowed) == []
    assert rap_domain._unavailable_read_targets(
        connection, [{"instance_id": "environment", "capability": "reset"}]
    ) == [("environment", "reset")]
    assert rap_domain._unavailable_read_targets(
        connection, [{"instance_id": "ghost", "capability": "state"}]
    ) == [("ghost", "state")]


def test_describe_payload_exposes_eight_and_keeps_legacy_rows(monkeypatch):
    message = raw_message()
    state, _ = state_with(message)
    projected = state.Describe(pb2.DescribeRequest())
    public = public_of(state.RawDescription())
    monkeypatch.setattr(rap_domain, "_select_runtime", lambda payload: {"id": "r"})
    monkeypatch.setattr(rap_domain, "_describe_once",
                        lambda connection, timeout=5.0: (projected, public, ""))
    body, status = rap_domain._rap_describe_payload({})
    assert status == 200
    assert len(body["capabilities"]) == 8
    assert len(body["legacy_capabilities"]) == 4
    assert body["native_view"]["protocol_version"] == "3"


def test_read_service_write_is_unsupported_before_dispatch(monkeypatch):
    public = public_of(raw_message())
    monkeypatch.setattr(rap_domain, "_select_runtime", lambda payload: {"id": "r", "motion_addr": "x"})
    monkeypatch.setattr(rap_domain, "_targets", lambda payload, connection: [
        {"instance_id": "environment", "capability": "description", "action": {}}])
    monkeypatch.setattr(rap_domain, "_describe_once",
                        lambda connection, timeout=5.0: (None, public, ""))
    monkeypatch.setattr(rap_domain, "_execute_rap_call",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dispatched")))
    body, status = rap_domain._rap_call_payload({"confirm": True, "runtime": "r"})
    assert status == 400
    assert any(issue["code"] == "unsupported_service_write" for issue in body["issues"])


@pytest.mark.parametrize('version,access,expected', [('3','write',200),('2','write',400),('3','read',400)])
def test_only_explicit_native_v3_write_services_can_dispatch(monkeypatch,version,access,expected):
    public={'protocol_version':version,'capabilities':[{
        'instance_id':'robot','capability':'stop','definition':{
            'kind':'service','access':access,'profile':'rap://test/native-stop/v1',
            'input':{'type':'object','properties':{'reason':{'type':'string'}},'additionalProperties':False}}}]}
    target={'instance_id':'robot','capability':'stop','action':{'reason':'operator stop'}}
    seen=[]
    monkeypatch.setattr(rap_domain,'_select_runtime',lambda payload:{'id':'r','motion_addr':'x'})
    monkeypatch.setattr(rap_domain,'_targets',lambda payload,connection:[target])
    monkeypatch.setattr(rap_domain,'_describe_once',lambda connection,timeout=5.0:(None,public,''))
    def execute(connection,targets,**kwargs):
        seen.append(targets)
        return {'ok':True,'status':'succeeded'},200
    monkeypatch.setattr(rap_domain,'_execute_rap_call',execute)
    body,status=rap_domain._rap_call_payload({'confirm':True,'request_id':'native-stop'})
    assert status==expected
    assert seen==([[target]] if expected==200 else [])
    if expected==200:assert body['status']=='succeeded'

def test_generic_description_nonempty_cap_empty_devices_keeps_native_view():
    description = v3.Description(protocol_version="3", runtime_id="generic")
    cap = description.capabilities.add(instance_id="robot", capability="status")
    cap.definition.kind = "state"
    descriptor = rap_discovery.native_description({"id": "generic"}, description)
    assert len(descriptor["rap_capabilities"]) == 1
    assert descriptor["rap_devices"] == []
    assert "devices" not in descriptor["native_view"]
    assert descriptor["native_view"]["capabilities"][0]["instance_id"] == "robot"


def test_generic_description_empty_capabilities_raises_intended_value_error():
    description = v3.Description(protocol_version="3", runtime_id="empty")
    try:
        rap_discovery.native_description({"id": "empty"}, description)
    except ValueError as exc:
        assert "no capability declarations" in str(exc)
    else:
        raise AssertionError("empty native description must raise ValueError")


def test_agent_describe_joins_native_status_contracts_and_templates_once(monkeypatch):
    from unittest.mock import Mock

    public = raw_json()
    statuses = public["status"]["capabilities"]
    statuses[:] = [row for row in statuses if row["capability"] != "state"]
    statuses[0].update(availability="unavailable", reason="busy calibrating")
    describe = Mock(return_value=(None, public, ""))
    monkeypatch.setattr(rap_domain, "_resolve_operation_target", lambda payload:
                        ({"id": "r"}, None, "legacy"))
    monkeypatch.setattr(rap_domain, "_describe_once", describe)
    body, status = rap_domain.control_rap_operation("describe", {"view": "agent"})
    assert status == 200 and body["view"] == "agent"
    assert body["runtime_id"] == public["runtime_id"]
    assert body["status"] == {"healthy": True, "busy": False}
    assert "native_view" not in body and "description" not in body
    describe.assert_called_once()
    by_key = {(r["instance_id"], r["capability"]): r for r in body["capabilities"]}
    assert len(by_key) == 8
    state = by_key["robot", "state"]
    for field in ("definition", "contract", "binding", "binding_digest", "identity",
                  "verification", "verification_status"):
        assert state[field] == public["capabilities"][0][field]
    assert state["availability"] == "unknown"
    for row, native in zip(body["capabilities"], public["capabilities"], strict=True):
        supplied = dict(row.get("parameters") or {})
        supplied.update({key: row["definition"]["semantics"][key]
                         for key in row.get("parameters_from_semantics", [])})
        assert supplied == (native.get("parameters") or {})
    assert state["call_template"]["arguments"]["op"] == "state"
    offline = by_key["robot", "move_joints"]
    assert offline["availability_reason"] == "busy calibrating"
    assert "call_template" not in offline and offline["unmapped_reason"] == "capability_unavailable"
    assert by_key["camera.front", "rgb"]["call_template"]["arguments"] == {
        "op": "obs", "params": {"machine_id": "r", "targets": [
            {"instance_id": "camera.front", "capability": "rgb"}]}}
    # The anonymizer replaced the stop input's reason subschema with prose.
    # It cannot pass the same schema check that a real preview performs.
    assert by_key["robot", "stop"]["unmapped_reason"] == "input_unverified"
    write = by_key["environment", "reset"]["call_template"]
    assert write == {"tool": "rap", "arguments": {"op": "call", "dry_run": True,
                     "params": {"machine_id": "r", "targets": [
                         {"instance_id": "environment", "capability": "reset", "action": {}}]}}}


def test_agent_describe_uses_same_registered_snapshot_as_pin(monkeypatch):
    from data_sources.registered_targets import resolve_registered_target

    public = raw_json()
    desc = {"runtime_id": public["runtime_id"], "native_view": public,
            "rap_capabilities": public["capabilities"], "kind": "simulation"}
    conn = {"id": "registered", "motion_addr": "localhost:12345"}
    target = resolve_registered_target(
        SimpleNamespace(connections={"registered": conn}), "registered",
        cached_profile={"descriptor": desc, "connection": conn})
    monkeypatch.setattr(rap_domain, "_resolve_operation_target", lambda payload:
                        (conn, target, "explicit_machine"))
    monkeypatch.setattr(rap_domain, "_describe_once", lambda *a, **k: pytest.fail("duplicate Describe"))
    body, status = rap_domain.control_rap_operation("describe",
                                                   {"machine_id": "registered", "view": "agent"})
    assert status == 200
    assert body["target"]["machine_id"] == "registered"
    assert body["runtime_id"] == body["pin"]["runtime_id"] == public["runtime_id"]


def test_agent_templates_respect_native_options_and_declared_groups():
    shared = {"required_instances": ["left", "right"]}
    def item(instance, capability, kind, access, **definition):
        return {"instance_id": instance, "capability": capability,
                "definition": {"kind": kind, "access": access, **definition}}
    public = {"protocol_version": "3", "capabilities": [
        item("left", "sample", "service", "read", read_options={"required": ["sensor"]}),
        item("left", "pair", "action", "write", semantics=shared),
        item("right", "pair", "action", "write", semantics=shared),
        item("left", "incomplete", "action", "write", semantics=shared),
        item("left", "future", "unknown", "write"),
        item("left", "unspecified", "action", ""),
    ]}
    agent = rap_domain._agent_describe(public, {"machine_id": "r"})
    rows = agent["capabilities"]
    assert agent["status"] is None and all(r["availability"] == "unknown" for r in rows)
    assert rows[0]["call_template"]["arguments"]["params"]["options"] == {}
    assert rows[0]["template_inputs"] == [{"path": "arguments.params.options",
            "schema": "definition.read_options", "fill_required": True, "required": ["sensor"]}]
    assert [rows[i]["unmapped_reason"] for i in (3, 4, 5)] == [
        "target_group_unavailable",
        "unsupported_access_or_kind", "unsupported_access_or_kind"]
    assert rows[1]["call_template"] == rows[2]["call_template"]
    args = rows[1]["call_template"]["arguments"]
    assert args["dry_run"] is True and "confirm" not in args
    assert [t["instance_id"] for t in args["params"]["targets"]] == ["left", "right"]
