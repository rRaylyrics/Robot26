"""Focused declaration-only tests for new preflight and Describe archiving tools."""

from rap.tests import ROOT
import json
from copy import deepcopy

import pytest

from rap.model import dictionary, struct
from rap.protocol import rap_pb2 as pb
import importlib.util
from pathlib import Path
_SCRIPT = ROOT / "tools" / "preflight_readonly.py"
_SPEC = importlib.util.spec_from_file_location("rap_onboarding_preflight", _SCRIPT)
preflight = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(preflight)


def subject():
    cap = pb.CapabilityInstance(instance_id="slave_left", capability="state",
        contract=pb.ContractRef(uri="rap://desktop/vision/video-endpoint/v1", digest="sha256:" + "a" * 64),
        binding_digest="sha256:" + "b" * 64,
        definition=pb.CapabilityDefinition(kind="state", access="read", semantics=struct({
            "reference_frame": "adapter_robot_base", "position_unit": "m", "angle_unit": "rad"})))
    return pb.Description(runtime_id="test-readonly", protocol_version="3",
        status=pb.RuntimeStatus(healthy=True),
        devices=[pb.Device(instance_id="slave_left", type="arm")], capabilities=[cap])


def check(tmp_path, description, expectations):
    config = {"runtime_id": description.runtime_id, "protocol_version": "3",
              "expect_all_read_only": True, "expect_healthy": True,
              "expect_capabilities": expectations}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    target = tmp_path / "describe.json"
    target.write_text(json.dumps(dictionary(description)))
    result = tmp_path / "report.json"
    code = preflight.main(["--config", str(path), "--describe", str(target), "--output", str(result)])
    return code, json.loads(result.read_text())


def test_green_desktop_units_only_in_definition_and_top_level_pins(tmp_path):
    cap = dictionary(subject().capabilities[0])
    status, report = check(tmp_path, subject(), {"slave_left.state": {
        "reference_frame": "adapter_robot_base", "position_unit": "m", "angle_unit": "rad",
        "contract": cap["contract"], "binding_digest": cap["binding_digest"]}})
    assert status == 0 and report["verdict"] == "PASS"


def test_red_when_expected_field_is_missing_everywhere(tmp_path):
    status, report = check(tmp_path, subject(), {"slave_left.state": {"tool_reference": "left_arm_link6"}})
    assert status == 1
    assert "slave_left.state.semantics.tool_reference: missing in both device and definition" in report["errors"]


def test_red_on_contract_and_on_binding_digest_mismatch(tmp_path):
    value = subject()
    first, failures = check(tmp_path, value, {"slave_left.state": {
        "contract": dictionary(value.capabilities[0].contract),
        "binding_digest": "wrong-sha256:" + "c" * 64}})
    assert first == 1 and any("binding_digest" in error for error in failures["errors"])
    other = deepcopy(value)
    contract = dictionary(other.capabilities[0].contract)
    contract["uri"] = "rap://example-other/state/v1"
    output = tmp_path / "other"
    output.mkdir()
    second, failures = check(output, other, {"slave_left.state": {"contract": contract}})
    assert second == 1 and any("contract" in error for error in failures["errors"])


def test_device_and_definition_each_compared_but_not_both_required(tmp_path):
    value = subject()
    value.devices[0].semantics.update(struct({"position_unit": "mm"}))
    status, report = check(tmp_path, value, {"slave_left.state": {"position_unit": "m"}})
    assert status == 1
    assert any("device_semantics.position_unit" in error for error in report["errors"])
    value.devices[0].semantics.update(struct({"position_unit": "m"}))
    output = tmp_path / "output"
    output.mkdir()
    status, report = check(output, value, {"slave_left.state": {"position_unit": "m"}})
    assert status == 0


def test_red_when_service_is_not_healthy_or_read_only(tmp_path):
    value = subject()
    value.protocol_version = "2"

    value.capabilities[0].definition.access = "write"
    value.status.healthy = False
    value.execution.control = True
    status, report = check(tmp_path, value, {"slave_left.state": {}})
    assert status == 1
    for key in ("protocol_version", "non-read", "execution.control", "not currently healthy"):
        assert any(key in error for error in report["errors"])


def test_invalid_config_and_output_no_overwrite(tmp_path):
    output = tmp_path / "original.json"
    output.write_text("retain\n")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"runtime_id": "test", "protocol_version": "3", "unknown_key": True}))
    target = tmp_path / "data.json"
    target.write_text(json.dumps(dictionary(subject())))
    with pytest.raises(SystemExit) as caught:
        preflight.main(["--config", str(path), "--describe", str(target), "--output", str(output)])
    assert caught.value.code == 2
    assert output.read_text() == "retain\n"


def test_output_parent_missing_reports_fail_and_returns_nonzero(tmp_path):
    target = tmp_path / "valid-describe.json"
    target.write_text(json.dumps(dictionary(subject())))
    config = tmp_path / "valid-config.json"
    config.write_text(json.dumps({
        "runtime_id": "test-readonly", "protocol_version": "3",
        "expect_all_read_only": True, "expect_healthy": True,
        "expect_capabilities": {"left.state": {}},
    }))
    def invoke():
        return preflight.main([
            "--config", str(config), "--describe", str(target),
            "--output", str(tmp_path / "missing-parent" / "report.json")])
    first = invoke()
    second = invoke()
    assert first != 0 and second != 0


@pytest.mark.parametrize("place", ["missing", "empty"])
def test_missing_or_empty_expectations_is_red(tmp_path, capsys, place):
    config = {"runtime_id": "test-readonly", "protocol_version": "3",
              "expect_healthy": True, "expect_all_read_only": True}
    if place == "empty":
        config["expect_capabilities"] = {}
    target = tmp_path / "config.json"
    target.write_text(json.dumps(config))
    source = tmp_path / "description.json"
    source.write_text(json.dumps(dictionary(subject())))
    output = tmp_path / "report.json"
    assert preflight.main(["--config", str(target), "--describe", str(source), "--output", str(output)]) != 0
    assert json.loads(output.read_text())["verdict"] == "FAIL"
    assert "expect_capabilities is required" in capsys.readouterr().out


def test_healthy_empty_shell_description_cannot_pass_preflight(tmp_path):
    value = pb.Description(runtime_id="empty-shell", protocol_version="3",
                           status=pb.RuntimeStatus(healthy=True))
    status, report = check(tmp_path, value, {"slave_left.state": {}})
    assert status == 1 and report["verdict"] == "FAIL"
    assert any("capability is not registered" in e for e in report["errors"])


def test_expected_capability_missing_top_level_pins_is_red(tmp_path):
    status, report = check(tmp_path, subject(), {"slave_left.state": {
        "binding_digest": "not-the-declared-binding",
        "contract": {"uri": "not-the-declared-contract", "digest": "not-the-declared-digest"}}})
    assert status == 1
    assert any("slave_left.state.binding_digest" in e for e in report["errors"])
    assert any("slave_left.state.contract.uri" in e for e in report["errors"])
