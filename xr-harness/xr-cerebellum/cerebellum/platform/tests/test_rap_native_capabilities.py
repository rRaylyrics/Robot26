"""Focused regression for the real raw-description discovery mapper.

Fixtures are synthetic public V3 Describe documents: code regression only,
not a real robot/simulation acceptance run.
"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from google.protobuf.json_format import MessageToDict, ParseDict
from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb
import rap_discovery
import system0_devices
import system0_requirements

FIXTURES = Path(__file__).resolve().parent / "fixtures/roboverse"
NAMES = ("franka", "go2", "g1_dof12")
ACTION_ONLY = {
    "protocol_version": "3", "runtime_id": "synthetic-action-only",
    "devices": [{"instance_id": "robot", "type": "robot"}],
    "capabilities": [{
        "instance_id": "joints", "capability": "move_joints",
        "definition": {"profile": "rap://roboverse/move_joints/v1",
                       "summary": "native action only", "kind": "action",
                       "input": {"type": "object", "properties": {},
                                 "additionalProperties": False, "required": []}},
    }],
}


def load(name):
    raw = json.loads((FIXTURES / f"{name}-describe.fixture.json").read_text())
    return ParseDict(raw["description"], pb.Description())


def mapped(name, fn=rap_discovery.describe_input):
    description = load(name)
    connection = {"id": name, "label": name, "motion_addr": "127.0.0.1:1"}
    environment = {"tasks": ["native"], "current_task": "native",
                   "scene_switch_mode": "fixed"}
    with patch.object(rap_discovery, "read_description", return_value=description), \
         patch.object(rap_discovery.RapTransport, "env_read", return_value=environment):
        return description, fn(connection)


def machine_for(descriptor):
    machine_id = descriptor["id"]
    profile = {"id": machine_id, "label": machine_id, "descriptor": descriptor}
    connection = {"id": machine_id, "motion_addr": "127.0.0.1:1"}
    return system0_devices.machines_payload(
        {machine_id: profile}, {machine_id: connection}, include_capabilities=True)[0]


class NativeCapabilityTests(unittest.TestCase):
    def test_actual_describe_paths_preserve_native_trees_and_schemas(self):
        for name in NAMES:
            with self.subTest(name=name):
                description, descriptor = mapped(name)
                _, described = mapped(name, rap_discovery.describe)
                raw = MessageToDict(description, preserving_proto_field_name=True)
                self.assertEqual(descriptor, described)
                self.assertEqual(descriptor["kind"], "input")
                self.assertEqual(descriptor["rap_devices"], raw["devices"])
                self.assertEqual(descriptor["rap_capabilities"], raw["capabilities"])
                self.assertNotIn("motion_contract", descriptor)
                machine = machine_for(descriptor)
                self.assertEqual(machine["rap_devices"], raw["devices"])
                self.assertEqual(machine["rap_capabilities"], raw["capabilities"])
                self.assertTrue(machine["native_only"])
                self.assertFalse(machine["master_ok"] or machine["slave_ok"])
                readable = {(t["instance_id"], t["capability"])
                            for t in machine["readable_targets"]}
                expected = {(c["instance_id"], c["capability"])
                            for c in raw["capabilities"]
                            if c["definition"].get("access") == "read"
                            or (not c["definition"].get("access")
                                and c["definition"]["kind"] in {"state", "observation"})}
                self.assertEqual(readable, expected)
                self.assertFalse(rap_discovery.supports_vla(
                    descriptor, {"transport": "harrix-msgpack"}))

    def test_franka_schema_and_joint_units_unchanged(self):
        _, descriptor = mapped("franka", rap_discovery.describe)
        state = next(c for c in descriptor["rap_capabilities"]
                     if c["definition"]["kind"] == "state")
        output = state["definition"]["output"]
        self.assertIn("positions", output["properties"])
        facts = state["definition"]["semantics"]["joint_facts"]
        arm_facts = [item for item in facts if "panda_joint" in str(item)]
        self.assertEqual(len(arm_facts), 7)
        self.assertTrue(all(item["velocity_unit"] == "rad_s" for item in arm_facts))

    def test_action_only_declaration_has_no_fake_read_api(self):
        description = ParseDict(ACTION_ONLY, pb.Description())
        connection = {"id": "action-only", "motion_addr": "127.0.0.1:1"}
        with patch.object(rap_discovery, "read_description", return_value=description):
            descriptor = rap_discovery.describe(connection)
            mapped_input = rap_discovery.describe_input(connection)
        self.assertEqual(descriptor, mapped_input)
        self.assertEqual(descriptor["interfaces"], [])
        self.assertEqual(descriptor["rap_devices"], ACTION_ONLY["devices"])
        self.assertEqual(descriptor["rap_capabilities"], ACTION_ONLY["capabilities"])
        from data_sources import system0_registry
        validated = system0_registry.validate_descriptor(descriptor, "action-only")
        self.assertEqual(validated["rap_capabilities"], ACTION_ONLY["capabilities"])
        machine = machine_for(descriptor)
        self.assertEqual(machine["readable_targets"], [])
        self.assertEqual(machine["capabilities_count"], 1)
        self.assertTrue(machine["native_only"])

    def test_desktop_sentinel_and_malformed_contract_are_not_rescued(self):
        description = load("franka")
        description.capabilities.add(
            instance_id="slave_left", capability="state",
            definition=pb.CapabilityDefinition(profile="rap://state/arm/v1", kind="state"))
        sentinel = {"kind": "dual_arm", "motion_contract": "desktop-projection"}
        with patch.object(rap_discovery, "read_description", return_value=description), \
                patch.object(rap_discovery, "execution_descriptor", return_value=sentinel):
            self.assertIs(rap_discovery.describe(
                {"id": "desktop", "motion_addr": "127.0.0.1:1"}), sentinel)
            self.assertIs(rap_discovery.describe_input(
                {"id": "desktop", "motion_addr": "127.0.0.1:1"}), sentinel)
        with patch.object(rap_discovery, "read_description", return_value=description):
            with self.assertRaises(ValueError):
                rap_discovery.describe({"id": "desktop", "motion_addr": "127.0.0.1:1"})
        with patch.object(rap_discovery, "read_description",
                          side_effect=ValueError("bad protocol")):
            with self.assertRaises(ValueError):
                rap_discovery.describe({"id": "bad", "motion_addr": "127.0.0.1:1"})

    def test_errors_and_unknown_ids_are_not_promoted_healthy(self):
        _, descriptor = mapped("go2")
        machines = system0_devices.machines_payload(
            {"go2": {"id": "go2", "descriptor": descriptor}},
            {"go2": {"id": "go2", "motion_addr": "127.0.0.1:1"}},
            {"go2": "discovery failed"}, include_capabilities=True)
        self.assertEqual([m["id"] for m in machines], ["go2"])
        self.assertFalse(machines[0]["online"])
        self.assertEqual(machines[0]["error"], "discovery failed")
        self.assertNotIn("missing", [m["id"] for m in machines])

    def test_missing_definition_unknown_capability_is_listable(self):
        descriptor = {
            "id": "unknown-model", "runtime_id": "unknown-model",
            "rap_capabilities": [{"instance_id": "ghost", "capability": "mystery"}],
            "rap_devices": [],
        }
        self.assertFalse(system0_requirements.master_follow_supported(descriptor))
        machine = machine_for(descriptor)
        self.assertFalse(machine["master_ok"] or machine["slave_ok"])
        self.assertFalse(machine["master_follow_ok"])
        self.assertEqual(machine["readable_targets"], [])
        self.assertEqual(machine["capabilities_count"], 1)

    def test_partial_access_uses_backend_read_gate(self):
        descriptor = {"rap_capabilities": [
            {"instance_id": "arm", "capability": "state",
             "definition": {"kind": "state"}},
            {"instance_id": "arm", "capability": "move",
             "definition": {"kind": "action", "access": "write"}},
            {"instance_id": "cam", "capability": "frame",
             "definition": {"kind": "observation", "access": "read"}},
        ]}
        self.assertEqual(system0_devices.readable_targets(descriptor),
                         [{"instance_id": "cam", "capability": "frame"}])
        legacy = {"rap_capabilities": [
            {"instance_id": "arm", "capability": "state",
             "definition": {"kind": "state"}},
            {"instance_id": "cam", "capability": "frame",
             "definition": {"kind": "observation"}},
        ]}
        self.assertEqual(system0_devices.readable_targets(legacy), [
            {"instance_id": "arm", "capability": "state"},
            {"instance_id": "cam", "capability": "frame"},
        ])


if __name__ == "__main__":
    unittest.main()


def test_machine_list_exposes_cached_native_count_and_joint_zero_flag():
    native_caps = [
        {"instance_id": "arm", "capability": "move_joints",
         "definition": {"kind": "action"}},
        {"instance_id": "arm", "capability": "return_home",
         "definition": {"kind": "action"}},
    ]
    profiles = {"g": {
        "label": "G", "descriptor_source": "discovery",
        "descriptor": {
            "runtime_id": "g",
            "rap_capabilities": [{"instance_id": "arm", "capability": "move_joints",
                                  "definition": {"kind": "action"}}],
            "native_view": {"devices": [{"instance_id": "arm"}],
                            "capabilities": native_caps},
            "capabilities": {"joint_zero_available": True},
        },
    }}
    machine = system0_devices.machines_payload(
        profiles, {"g": {"motion_addr": "127.0.0.1:1"}})[0]
    assert machine["native_capabilities_count"] == 2
    assert machine["legacy_capabilities_count"] == 1
    assert machine["native_capabilities_source"] == "raw"
    assert machine["capabilities_count"] == 2
    assert machine["joint_zero_available"] is True


def test_machine_list_marks_missing_raw_native_view_as_legacy_unknown():
    profiles = {"legacy": {
        "label": "Legacy", "descriptor_source": "discovery",
        "descriptor": {
            "runtime_id": "legacy",
            "rap_capabilities": [{"instance_id": "arm", "capability": "move_joints",
                                  "definition": {"kind": "action"}}],
            "capabilities": {"joint_zero_available": False},
        },
    }}
    machine = system0_devices.machines_payload(
        profiles, {"legacy": {"motion_addr": "127.0.0.1:2"}})[0]
    assert machine["native_capabilities_count"] is None
    assert machine["native_capabilities_source"] == "legacy"
    assert machine["capabilities_count"] == 1
    assert machine["joint_zero_available"] is False
