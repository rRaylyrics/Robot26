"""Remote capabilities must describe the selected backend, not the Client host."""
import copy
import json
from pathlib import Path
import unittest
from unittest import mock

from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from bindings.adapter_contract import capability_manifest, machine_summary, validate_capability_manifest


class RemoteCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.descriptor = json.loads((Path(__file__).resolve().parents[2] /
                                     "adapter/config/manaenv.system0.json").read_text())

    def test_legacy_adapter_preserves_its_range_without_loading_local_profile(self):
        with mock.patch("bindings.registry.load_machine_profile", side_effect=AssertionError("local machine")):
            summary = machine_summary(self.descriptor)
        self.assertEqual(summary["source"], "adapter-v1-compat")
        caps = {cap["id"]: cap for cap in summary["capabilities"]}
        self.assertEqual(caps["gripper.motion"]["contract"]["range"], [0, 1])
        self.assertIn("simulation.reset", caps)
        self.assertNotIn("teleop.master_arm", caps)
        self.assertNotIn("record.bag", caps)

    def test_new_descriptor_roundtrips_through_actual_protobuf_struct(self):
        self.descriptor["capability_manifest"] = capability_manifest(self.descriptor)
        wire = Struct()
        wire.update(self.descriptor)
        restored = MessageToDict(Struct.FromString(wire.SerializeToString()))
        self.assertEqual(validate_capability_manifest(restored), self.descriptor["capability_manifest"])
        self.assertEqual(machine_summary(restored)["source"], "adapter")

    def test_forged_teleop_declaration_is_rejected(self):
        self.descriptor["capability_manifest"] = capability_manifest(self.descriptor)
        self.descriptor["capability_manifest"]["capabilities"].append({"id": "teleop.master_arm"})
        with self.assertRaisesRegex(ValueError, "contradicts"):
            validate_capability_manifest(self.descriptor)

    def test_wire_versions_and_identity_cannot_be_silently_ignored(self):
        for value in (True, 2, "1"):
            with self.subTest(version=value):
                self.descriptor["capability_manifest"] = capability_manifest(self.descriptor)
                self.descriptor["capability_manifest"]["schema_version"] = value
                with self.assertRaises(ValueError):
                    validate_capability_manifest(self.descriptor)
        self.descriptor["capability_manifest"] = capability_manifest(self.descriptor)
        self.descriptor["capability_manifest"]["id"] = "another-robot"
        with self.assertRaises(ValueError):
            validate_capability_manifest(self.descriptor)

    def test_missing_method_does_not_become_a_capability(self):
        self.descriptor["capabilities"]["vendor_recording_available"] = True
        self.descriptor["interfaces"].append("StartRecord")
        self.assertNotIn("record.bag", {c["id"] for c in capability_manifest(self.descriptor)["capabilities"]})

    def test_chunk_pause_requires_both_method_and_execution_capability(self):
        def available():
            return "arm.motion.pause" in {c["id"] for c in capability_manifest(self.descriptor)["capabilities"]}
        self.assertFalse(available())
        self.descriptor["execution"]["action_chunk_pause_resume"] = True
        self.assertFalse(available())
        self.descriptor["interfaces"].append("SetActionPaused")
        self.assertTrue(available())

    def test_backend_changes_rebuild_identity_contract_and_reset_timeout(self):
        first = machine_summary(self.descriptor)
        other = copy.deepcopy(self.descriptor)
        other.update(id="robodojo", motion_contract="cerebellum.motion.v1/dual-arm-joint14")
        other["action"]["layout"] = "left_joint6_gripper,right_joint6_gripper"
        other["execution"]["reset_timeout_s"] = 180
        second = machine_summary(other)
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(first["motion_contract"], second["motion_contract"])
        caps = {c["id"]: c for c in second["capabilities"]}
        self.assertEqual(caps["simulation.reset"]["contract"]["timeout_s"], 180)

    def test_dexterous_hand_exposes_hand_motion_without_grippers(self):
        descriptor = copy.deepcopy(self.descriptor)
        descriptor["motion_contract"] = "cerebellum.motion.v1/wuji-hand-v1-joint20"
        descriptor["action"] = {
            "dimensions": 20,
            "angle_unit": "rad",
            "layout": "right_hand_joint20",
            "space": "joint_position_normalized",
            "range": [-1, 1],
            "joint_names": [f"joint_{index}" for index in range(20)],
        }
        descriptor["state"] = {
            "position_unit": "m", "pose_format": "xyz_xyzw",
            "joint_layout": "right_hand_joint20", "joint_count": 20,
            "hand_slot": "right",
        }
        caps = {cap["id"]: cap for cap in capability_manifest(descriptor)["capabilities"]}
        self.assertIn("hand.motion", caps)
        self.assertNotIn("arm.motion", caps)
        self.assertNotIn("gripper.motion", caps)


if __name__ == "__main__":
    unittest.main()
