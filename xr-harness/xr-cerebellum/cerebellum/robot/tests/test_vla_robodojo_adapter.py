"""EEF-VLA ↔ RoboDojo environment_world pose mapping."""
import unittest

from cerebellum_robot.robot_rpc import RobotRpc
from cerebellum_robot.rap_control import rpy


class RoboDojoVlaPoseAdapterTests(unittest.TestCase):
    def setUp(self):
        self.rpc = RobotRpc("127.0.0.1:1", timeout_s=0.1)
        self.rpc.vla_rap_pose_frame = {
            "left": {
                "rotation": [0.0, 0.0, 0.70710678, 0.70710678],
                "translation": [-0.3, -0.2, 0.92],
            },
            "right": {
                "rotation": [0.0, 0.0, 0.70710678, 0.70710678],
                "translation": [0.3, -0.2, 0.92],
            },
        }

    def tearDown(self):
        self.rpc.close()

    def test_world_state_maps_to_desktop_zero_pose(self):
        state = {
            "left": {"end_pose": [-0.3, -0.2, 0.92, 0, 0, 0.70710678, 0.70710678]},
            "right": {"end_pose": [0.3, -0.2, 0.92, 0, 0, 0.70710678, 0.70710678]},
        }
        mapped = self.rpc._vla_state_from_world(state)
        for side in ("left", "right"):
            pose = mapped[side]["end_pose"]
            for actual in pose[:3]:
                self.assertAlmostEqual(actual, 0.0, places=6)
            self.assertAlmostEqual(abs(pose[6]), 1.0, places=6)

    def test_desktop_action_row_maps_back_to_world_and_clamps_gripper(self):
        row = [-0.3, -0.2, 0.92, 0.0, 0.0, 1.57079632679, 1.5,
               0.3, -0.2, 0.92, 0.0, 0.0, 1.57079632679, -0.5]
        mapped = self.rpc._vla_row_to_world(row)
        self.assertAlmostEqual(mapped[0], -0.1, places=6)
        self.assertAlmostEqual(mapped[1], -0.5, places=6)
        self.assertAlmostEqual(mapped[2], 1.84, places=6)
        self.assertEqual(mapped[6], 1.0)
        self.assertEqual(mapped[13], 0.0)
        # Original row is not mutated.
        self.assertEqual(row[6], 1.5)

    def test_no_frame_keeps_rows_identical(self):
        self.rpc.vla_rap_pose_frame = None
        row = [1, 2, 3, 0, 0, 0, 0.4, 4, 5, 6, 0, 0, 0, 0.6]
        self.assertEqual(self.rpc._vla_row_to_world(row), row)


if __name__ == "__main__":
    unittest.main()
