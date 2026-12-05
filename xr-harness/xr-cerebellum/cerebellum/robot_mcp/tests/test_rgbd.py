from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import yaml
from PIL import Image

from robot_toolset_mcp.rgbd import align_depth_to_color_target_cloud


class RgbdAlignmentTest(unittest.TestCase):
    def test_identity_alignment_saves_target_cloud(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            depth = np.full((5, 5), 1000, dtype=np.uint16)
            mask = np.zeros((5, 5), dtype=np.uint8)
            mask[1:4, 1:4] = 255
            Image.fromarray(depth).save(root / "depth.png")
            Image.fromarray(mask).save(root / "mask.png")
            calibration = {
                "color_frame_id": "color",
                "color": {
                    "width": 5, "height": 5,
                    "fx": 2.0, "fy": 2.0, "cx": 2.0, "cy": 2.0,
                },
                "depth": {
                    "width": 5, "height": 5,
                    "fx": 2.0, "fy": 2.0, "cx": 2.0, "cy": 2.0,
                },
                "depth_to_color": {
                    "rotation": np.eye(3).tolist(),
                    "translation_m": [0.0, 0.0, 0.0],
                },
            }
            (root / "calibration.yaml").write_text(
                yaml.safe_dump(calibration), encoding="utf-8"
            )
            result = align_depth_to_color_target_cloud(
                depth_path=root / "depth.png",
                mask_path=root / "mask.png",
                calibration_path=root / "calibration.yaml",
                output_dir=root / "artifacts",
                mask_dilation_px=1,
            )

            self.assertEqual(result["scene_point_count"], 25)
            self.assertEqual(result["target_point_count"], 25)
            self.assertEqual(result["frame_id"], "color")
            self.assertTrue(Path(result["aligned_depth_path"]).is_file())
            target = np.load(result["target_pointcloud_path"])
            self.assertEqual(target.shape, (25, 3))
            np.testing.assert_allclose(result["target_position"], [0, 0, 1])


if __name__ == "__main__":
    unittest.main()
