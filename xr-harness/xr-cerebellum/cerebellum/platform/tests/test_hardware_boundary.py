"""Regression checks for the strict System1/System0 hardware boundary."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
SYSTEM1_ROOTS = (ROOT / "platform", ROOT / "client")
FORBIDDEN_IMPORTS = {
    "rclpy", "rospy", "rosbag2_py", "x2robot_msgs", "robocontrol",
    "vendor_sdk", "xr.sdk",
}


class HardwareBoundaryTest(unittest.TestCase):
    def test_platform_never_calls_robot_replay_or_uses_controller_proto_paths(self):
        forbidden = {"StartReplay", "StopReplay", "GetReplayStatus", "SetReplayFollow",
                     "StartReplayControl", "UpdateReplayControl", "StopReplayControl"}
        for root in SYSTEM1_ROOTS:
            for path in root.rglob("*.py"):
                if "tests" in path.parts or "tools" in path.parts:
                    continue
                source = path.read_text(encoding="utf-8")
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        self.assertNotIn(node.func.attr, forbidden, f"{path}:{node.lineno}")
                    if isinstance(node, ast.ImportFrom):
                        self.assertNotIn(node.module, {"motion_pb2", "motion_pb2_grpc"}, str(path))
                self.assertFalse('/opt/xr-cerebellum/motion' in source, str(path))

    def test_platform_does_not_import_robot_runtime(self):
        violations = []
        for path in (path for root in SYSTEM1_ROOTS for path in root.rglob("*.py")):
            if "tests" in path.parts or "tools" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for name in names:
                    if any(name == blocked or name.startswith(blocked + ".")
                           for blocked in FORBIDDEN_IMPORTS):
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
