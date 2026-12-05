from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cerebellum_robot.policy import PolicyRegistry


class PolicyRegistryTest(unittest.TestCase):
    def test_loads_registered_repo_policies(self):
        directory = Path(__file__).resolve().parents[1] / "policies"
        registry = PolicyRegistry(directory)
        policies = registry.list()

        self.assertEqual(
            [item["name"] for item in policies],
            ["backfill_plan_query_images", "plan_latest_replay"],
        )
        plan = registry.get("plan_latest_replay")
        self.assertFalse(plan.safety["robot_motion"])
        resolved = plan.resolve_arguments({"previous_subtask": "done"})
        self.assertEqual(
            resolved["task"],
            "Put all the objects on the table into the box.",
        )
        self.assertEqual(resolved["previous_subtask"], "done")

    def test_rejects_unknown_arguments(self):
        directory = Path(__file__).resolve().parents[1] / "policies"
        policy = PolicyRegistry(directory).get("plan_latest_replay")
        with self.assertRaisesRegex(ValueError, "unknown arguments"):
            policy.resolve_arguments({"confirm_motion": True})
        with self.assertRaisesRegex(ValueError, "duration_ms must be integer"):
            policy.resolve_arguments({"duration_ms": "1600"})
        with self.assertRaisesRegex(ValueError, "language must be one of"):
            policy.resolve_arguments({"language": "fr"})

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


if __name__ == "__main__":
    unittest.main()
