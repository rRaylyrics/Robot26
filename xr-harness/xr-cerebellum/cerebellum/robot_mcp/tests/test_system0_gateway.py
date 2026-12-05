import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import os

from PIL import Image
from robot_toolset_mcp.bridge import ArtifactStore
from robot_toolset_mcp.config import load_config
from robot_toolset_mcp.robot_rpc import RobotRpc, RobotRpcError


class ObservationCompatibilityTest(unittest.TestCase):
    def observation(self, depth=b"", error=""):
        buffer = io.BytesIO()
        Image.new("RGB", (3, 2), "blue").save(buffer, "JPEG")
        return {"timestamp_unix_ms": 123, "rgb": {name: buffer.getvalue() for name in
                ("camera_front", "camera_left", "camera_right")}, "depth": depth,
                "metadata": {}, "error": error}

    def test_missing_depth_keeps_three_valid_rgb_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            result = ArtifactStore(Path(directory)).save_observation(self.observation())
            self.assertFalse(result["depth_available"])
            self.assertEqual(result["depth_path"], "")
            self.assertNotIn("depth", result["shapes"])
            self.assertEqual(len(result["rgb_paths"]), 3)
            for path in result["rgb_paths"].values():
                with Image.open(path) as image:
                    self.assertEqual(image.size, (3, 2))

    def test_corrupt_depth_is_not_treated_as_rgb_only(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "PNG"):
                ArtifactStore(Path(directory)).save_observation(self.observation(depth=b"bad-depth"))

    def test_upstream_observation_error_does_not_return_success(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "camera offline"):
                ArtifactStore(Path(directory)).save_observation(self.observation(error="camera offline"))
            self.assertEqual(list(Path(directory).iterdir()), [])


class ExecutionConfigurationTest(unittest.TestCase):
    def test_automatic_vla_views_use_rpc(self):
        robot = RobotRpc("127.0.0.1:1")
        self.addCleanup(robot.close)
        with mock.patch.object(robot, "get_obs", return_value={"rgb": {"camera_front": b"jpeg"}, "error": ""}) as obs:
            self.assertEqual(robot._resolve_views(None, None), {"camera_front": b"jpeg"})
            obs.assert_called_once_with(rgb_only=True)

    def test_reset_requires_simulation_even_if_interface_is_advertised(self):
        robot = RobotRpc("127.0.0.1:1")
        self.addCleanup(robot.close)
        with mock.patch.object(robot, "describe", return_value={"id": "hardware", "kind": "dual_arm", "interfaces": ["Reset"]}):
            with self.assertRaisesRegex(RobotRpcError, "only supported for simulation"):
                robot.reset()

    def test_platform_example_leaves_execution_endpoint_to_selected_system0(self):
        root = Path(__file__).resolve().parents[1]
        with mock.patch.dict(os.environ, {}, clear=True):
            config = load_config(root / 'platform.example.yaml')
        self.assertFalse(config.rap_endpoint)
        self.assertFalse(config.vla_uri)
        self.assertEqual(config.rap_extra_tools, ())
        # A deployment can explicitly supply discovery; the checked-in example
        # must not silently pin every platform session to a Desktop endpoint.
        with mock.patch.dict(os.environ, {'RAP_ENDPOINT': '127.0.0.1:50056/describe'}, clear=True):
            selected = load_config(root / 'platform.example.yaml')
        self.assertEqual(selected.rap_endpoint, '127.0.0.1:50056/describe')

    def test_control_period_environment_override_and_invalid_values(self):
        for text in ("-1", "nan", "inf"):
            with self.subTest(value=text), mock.patch.dict(os.environ, {"ROBOT_TOOLSET_CONTROL_DT_S": text}, clear=True):
                with self.assertRaises(ValueError):
                    load_config()
        with mock.patch.dict(os.environ, {"ROBOT_TOOLSET_CONTROL_DT_S": "0.04"}, clear=True):
            self.assertEqual(load_config().control_dt_s, 0.04)


if __name__ == "__main__":
    unittest.main()
