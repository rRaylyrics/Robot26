from __future__ import annotations

import unittest
from pathlib import Path

import numpy as np

from robot_toolset_mcp.calibration_16h5 import (
    load_16h5_calibration,
    right_control_from_head,
    transform_grasp_poses,
)


class Calibration16h5Test(unittest.TestCase):
    def setUp(self):
        self.path = (
            Path(__file__).resolve().parents[1]
            / "policies"
            / "calibration"
            / "right_16h5_handeye.yaml"
        )

    def test_loads_checked_in_calibration(self):
        calibration = load_16h5_calibration(self.path)
        self.assertEqual(calibration["preferred_ids"], (8, 29))
        self.assertAlmostEqual(calibration["tag_size_m"], 0.0525)
        np.testing.assert_allclose(
            calibration["tcp_offset_from_flange_m"], [0.162, 0.0, 0.0]
        )
        np.testing.assert_allclose(
            calibration["rotation_grasp_from_tcp"], np.diag([1.0, -1.0, -1.0])
        )

    def test_builds_live_control_transform_from_flange_and_handeye(self):
        calibration = load_16h5_calibration(self.path)
        calibration["right_camera_from_flange"] = np.eye(4)
        right_from_head = np.eye(4)
        right_from_head[:3, 3] = [0.1, 0.2, 0.3]
        live = {"transform_right_camera_from_head": right_from_head}
        state = {
            "busy": False,
            "right": {"end_pose": [1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 1.0]},
        }
        result = right_control_from_head(live, state, calibration)
        np.testing.assert_allclose(result[:3, 3], [1.1, 2.2, 3.3])
        np.testing.assert_allclose(result[:3, :3], np.eye(3))

    def test_converts_anygrasp_depth_tcp_and_flange_pose(self):
        calibration = load_16h5_calibration(self.path)
        transform = np.eye(4)
        transform[:3, 3] = [1.0, 2.0, 3.0]
        result = transform_grasp_poses(
            [
                {
                    "position": [0.1, 0.0, 0.5],
                    "orientation": np.eye(3).tolist(),
                    "depth": 0.02,
                    "width": 0.08,
                    "score": 0.9,
                }
            ],
            transform,
            calibration,
        )[0]
        np.testing.assert_allclose(result["tcp_pose"]["xyz_m"], [1.12, 2.0, 3.5])
        np.testing.assert_allclose(
            result["tcp_pose"]["rotation"], np.diag([1.0, -1.0, -1.0])
        )
        np.testing.assert_allclose(
            result["flange_command_pose"]["xyz_m"], [0.958, 2.0, 3.5]
        )
        np.testing.assert_allclose(
            result["head_camera_grasp"]["depth_compensation_m"],
            [0.02, 0.0, 0.0],
        )

    def test_rejects_live_calibration_while_robot_is_busy(self):
        calibration = load_16h5_calibration(self.path)
        with self.assertRaisesRegex(RuntimeError, "stationary"):
            right_control_from_head(
                {"transform_right_camera_from_head": np.eye(4)},
                {"busy": True, "right": {"end_pose": [0.0] * 7}},
                calibration,
            )


if __name__ == "__main__":
    unittest.main()
