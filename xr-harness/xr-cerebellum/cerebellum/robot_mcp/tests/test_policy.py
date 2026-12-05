from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from robot_toolset_mcp.policy import PolicyRegistry, select_best_grasp


class PolicyRegistryTest(unittest.TestCase):
    def test_loads_registered_repo_policies(self):
        directory = Path(__file__).resolve().parents[1] / "policies"
        registry = PolicyRegistry(directory)
        policies = registry.list()

        self.assertEqual(
            [item["name"] for item in policies],
            [
                "backfill_plan_query_images",
                "head_rgbd_target_cloud",
                "object_name_to_grasp_pose",
            ],
        )

        grasp = registry.get("object_name_to_grasp_pose")
        resolved = grasp.resolve_arguments({"obj_name": "yellow sponge"})
        self.assertEqual(resolved, {"obj_name": "yellow sponge"})
        self.assertEqual(grasp.settings["backend"]["value"], "anygrasp")
        self.assertEqual(grasp.settings["top_k"]["value"], 10)
        self.assertEqual(
            grasp.settings["handeye_calibration_path"]["value"],
            "calibration/right_16h5_handeye.yaml",
        )
        self.assertFalse(grasp.safety["robot_motion"])

    def test_rejects_dynamic_implementation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unsafe.yaml"
            path.write_text(
                """
version: 1
name: unsafe
implementation: arbitrary_python
parameters: {}
safety:
  robot_motion: false
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "unsupported policy implementation"):
                PolicyRegistry(directory)

    def test_select_best_grasp_uses_score_and_stable_ties(self):
        grasps = [
            {"position": [1, 0, 0], "score": 0.2},
            {"position": [2, 0, 0], "score": 0.8},
            {"position": [3, 0, 0], "score": 0.8},
        ]
        selected = select_best_grasp(grasps)
        self.assertEqual(selected["position"], [2, 0, 0])
        self.assertIsNone(select_best_grasp([]))


if __name__ == "__main__":
    unittest.main()
