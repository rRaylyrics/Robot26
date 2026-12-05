from copy import deepcopy
from time import monotonic, sleep

import pytest

from cerebellum_robot.vla_profile import VLAProfileError, declared_action_profile
from data_sources.model_contract_discovery import ModelContractDiscovery


def declaration():
    return {"action_contract": {
        "schema": "wallx.action-contract/v1",
        "layout": "dual_arm_xyz_rpy_gripper",
        "position_unit": "m",
        "angle_unit": "rad",
        "pose_reference": "init_ee_pose",
        "gripper_convention": "native",
        "gripper_calibration": {
            "encoding": "linear_opening",
            "direction": "positive_opens",
            "arms": [{"closed": 0, "open": 4}, {"closed": 0, "open": 4}],
        },
    }}


def test_contract_requires_explicit_frame_and_opening_calibration():
    assert declared_action_profile({"action_dim": 14}) is None
    value = declaration()
    assert declared_action_profile(value)["gripper_calibration"]["arms"][0]["open"] == 4
    value["action_contract"]["pose_reference"] = "native"
    with pytest.raises(VLAProfileError, match="pose_reference"):
        declared_action_profile(value)


def test_discovery_enriches_the_effective_registry_only_for_its_connection():
    option = {"id": "self-hosted", "uri": "ws://example.test", "transport": "harrix-msgpack",
              "profile": {"state": {"pose": "euler_xyz"}}}
    registry = {"options": [option], "by_id": {"self-hosted": option}, "default": "self-hosted"}
    original = deepcopy(registry)
    discovery = ModelContractDiscovery(lambda item: "", probe=lambda *_: declared_action_profile(declaration()))
    try:
        deadline = monotonic() + 1
        while True:
            effective = discovery.enrich(registry)["by_id"]["self-hosted"]
            if "declared_action_profile" in effective:
                break
            assert monotonic() < deadline
            sleep(.01)
        assert effective["profile"]["pose_reference"] == "init_ee_pose"
        assert effective["profile"]["state"] == option["profile"]["state"]
        assert registry == original
    finally:
        discovery.close()


def test_discovery_keeps_a_known_contract_on_timeout_but_accepts_a_confirmed_removal(monkeypatch):
    from data_sources import model_contract_discovery

    monkeypatch.setattr(model_contract_discovery, "monotonic", lambda: now)
    now = 0
    profile = declared_action_profile(declaration())
    results = iter([profile, TimeoutError("handshake timed out"), None])

    def probe(*_):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    option = {"id": "self-hosted", "uri": "ws://example.test", "transport": "harrix-msgpack"}
    registry = {"options": [option], "by_id": {option["id"]: option}}
    discovery = ModelContractDiscovery(lambda item: "", probe=probe)

    def refresh():
        discovery.enrich(registry)
        deadline = monotonic() + 1
        future, = discovery._pending.values()
        while not future.done():
            assert monotonic() < deadline
            sleep(.001)
        return discovery.enrich(registry)["by_id"][option["id"]]

    try:
        assert refresh()["declared_action_profile"] == profile
        now = 61
        assert refresh()["declared_action_profile"] == profile
        now = 72
        assert "declared_action_profile" not in refresh()
    finally:
        discovery.close()


def test_inference_cannot_publish_predictions_after_the_service_contract_changes(monkeypatch):
    from action_models.rap import ApplicationRAP

    metadata = declaration()
    profile = declared_action_profile(metadata)
    result = {"metadata": metadata}
    monkeypatch.setattr("cerebellum_robot.vla.infer_action_chunk", lambda **kwargs: result)
    option = {"id": "endpoint", "uri": "ws://example.test", "api_key": "fixture",
              "profile": profile, "declared_action_profile": profile}
    request = {"instruction": "hold", "observation": {"images": {}, "state": {}}}
    assert ApplicationRAP._infer(option, request, "r1", lambda: False) == result
    result["metadata"] = {"action_dim": 14}
    with pytest.raises(ValueError, match="changed after admission"):
        ApplicationRAP._infer(option, request, "r2", lambda: False)


def test_observation_contract_is_bound_to_the_worker_admitted_frame(monkeypatch):
    from action_models.rap import ApplicationRAP
    from cerebellum_robot.vla_profile import action_contract_digest

    metadata = declaration()
    metadata["action_contract"].update(
        schema="wallx.action-contract/v2", pose_reference="observation",
        observation_references=["init_ee_pose", "native"], native_gripper_unit="rad")
    contract = declared_action_profile(metadata)
    option = {"id": "endpoint", "uri": "ws://example.test", "api_key": "fixture",
              "declared_action_profile": contract, "profile": {"pose_reference": "native"},
              "action_contract_digest": action_contract_digest(contract)}
    body = {"instruction": "hold", "observation": {"images": {}, "state": {}},
            "options": {"action_contract_digest": option["action_contract_digest"],
                        "pose_reference": "native"}}
    result = {"metadata": metadata}
    calls = []
    def infer(**kwargs):
        calls.append(kwargs["profile"])
        return result
    monkeypatch.setattr("cerebellum_robot.vla.infer_action_chunk", infer)
    assert ApplicationRAP._infer(option, body, "r1", lambda: False) == result
    assert calls[0]["profile"]["pose_reference"] == "native"
    body["options"]["pose_reference"] = "init_ee_pose"
    with pytest.raises(ValueError, match="frame changed after admission"):
        ApplicationRAP._infer(option, body, "r2", lambda: False)
    assert len(calls) == 1
    metadata["action_contract"]["observation_references"].reverse()
    body["options"]["pose_reference"] = "native"
    with pytest.raises(ValueError, match="changed after admission"):
        ApplicationRAP._infer(option, body, "r3", lambda: False)



def test_legacy_envelope_can_advertise_observation_references_without_changing_fixed_profile():
    metadata = declaration()
    profile = declared_action_profile(metadata)
    metadata["action_contract"]["observation_contract"] = {
        "schema": "xr.vla.observation-references/v1",
        "observation_references": ["init_ee_pose", "native"], "native_gripper_unit": "rad",
    }
    assert declared_action_profile(metadata) == {
        **profile, "observation_references": ["init_ee_pose", "native"], "native_gripper_unit": "rad",
    }
