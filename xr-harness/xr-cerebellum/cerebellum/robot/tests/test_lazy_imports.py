"""Cold-import contracts for the RAP/VLA worker and legacy SDK exports.

The motion worker needs ``robot_rpc``/``services``/``bridge`` but not the
optional ROS2 camera provider or perception protobuf clients.  These tests use
fresh subprocesses so another test's imports cannot mask a regression.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def _run(code: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=SRC.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _assert_ok(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, (
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_rap_motion_import_excludes_optional_ros_and_perception_modules():
    result = _run(
        """
        import sys

        import cerebellum_robot.bridge
        import cerebellum_robot.robot_rpc
        import cerebellum_robot.services

        optional = (
            "cerebellum_robot.ros2_views",
            "cerebellum_robot.grasp_rpc",
            "cerebellum_robot.object_pose_rpc",
            "cerebellum_robot.sam3_rpc",
            "rclpy",
            "sensor_msgs",
        )
        loaded = sorted(name for name in optional if name in sys.modules)
        assert not loaded, loaded
        bindings = sorted(
            name for name in sys.modules
            if name == "bindings" or name.startswith("bindings.")
        )
        assert not bindings, bindings

        robot_rpc = sys.modules["cerebellum_robot.robot_rpc"]
        assert "Ros2CameraProvider" not in vars(robot_rpc)
        assert "DEFAULT_CAMERA_TOPICS" not in vars(robot_rpc)
        print("ok")
        """
    )
    _assert_ok(result)
    assert result.stdout.strip() == "ok"


def test_explicit_legacy_camera_imports_and_wildcard_still_work():
    result = _run(
        """
        import sys

        import cerebellum_robot.robot_rpc as robot_rpc
        from cerebellum_robot.robot_rpc import (
            DEFAULT_CAMERA_TOPICS,
            Ros2CameraProvider,
        )

        assert set(DEFAULT_CAMERA_TOPICS) == {
            "camera_front", "camera_left", "camera_right"
        }
        assert Ros2CameraProvider.__name__ == "Ros2CameraProvider"
        assert "cerebellum_robot.ros2_views" in sys.modules

        namespace = {}
        exec("from cerebellum_robot.robot_rpc import *", namespace)
        missing = [name for name in robot_rpc.__all__ if name not in namespace]
        assert not missing, missing
        assert namespace["Ros2CameraProvider"] is Ros2CameraProvider
        assert namespace["DEFAULT_CAMERA_TOPICS"] == DEFAULT_CAMERA_TOPICS
        print("ok")
        """
    )
    _assert_ok(result)
    assert result.stdout.strip() == "ok"


def test_assigned_camera_export_shadows_lazy_value():
    result = _run(
        """
        import cerebellum_robot.robot_rpc as robot_rpc

        sentinel = object()
        robot_rpc.Ros2CameraProvider = sentinel

        namespace = {}
        exec(
            "from cerebellum_robot.robot_rpc import Ros2CameraProvider",
            namespace,
        )
        assert namespace["Ros2CameraProvider"] is sentinel
        print("ok")
        """
    )
    _assert_ok(result)
    assert result.stdout.strip() == "ok"


def test_explicit_perception_module_imports_still_work():
    result = _run(
        """
        from cerebellum_robot.services import (
            McpServiceConnections,
            ServiceConfig,
            grasp_rpc,
            object_pose_rpc,
            sam3_rpc,
        )

        assert grasp_rpc.__name__ == "cerebellum_robot.grasp_rpc"
        assert object_pose_rpc.__name__ == "cerebellum_robot.object_pose_rpc"
        assert sam3_rpc.__name__ == "cerebellum_robot.sam3_rpc"
        assert McpServiceConnections.__name__ == "McpServiceConnections"
        assert ServiceConfig.__name__ == "ServiceConfig"
        print("ok")
        """
    )
    _assert_ok(result)
    assert result.stdout.strip() == "ok"


def test_perception_service_monkeypatch_is_used_and_close_stays_lazy():
    result = _run(
        """
        import sys
        import types

        import cerebellum_robot.services as services

        fake = types.ModuleType("fake_sam3_rpc")
        calls = []

        def set_address(address):
            calls.append(("address", address))

        def health(**_kwargs):
            calls.append(("health", None))
            return {"healthy": True}

        fake.set_address = set_address
        fake.health = health
        services.sam3_rpc = fake

        service = services._ModuleService(
            lambda: services._load_optional_service("sam3_rpc"),
            "127.0.0.1:1",
            ("health",),
        )
        assert calls == []
        assert "cerebellum_robot.sam3_rpc" not in sys.modules
        assert service.health(timeout_s=1) == {"healthy": True}
        assert calls == [("address", "127.0.0.1:1"), ("health", None)]

        unloaded = services._ModuleService(
            lambda: services._load_optional_service("sam3_rpc"),
            "127.0.0.1:2",
            ("health",),
        )
        unloaded.close()
        assert calls == [("address", "127.0.0.1:1"), ("health", None)]

        module_like = types.SimpleNamespace(
            set_address=lambda address: calls.append(("direct-address", address)),
            health=lambda **_kwargs: {"healthy": "direct"},
        )
        direct = services._ModuleService(
            module_like, "127.0.0.1:3", ("health",)
        )
        assert calls[-1] == ("direct-address", "127.0.0.1:3")
        assert direct.health() == {"healthy": "direct"}
        print("ok")
        """
    )
    _assert_ok(result)
    assert result.stdout.strip() == "ok"
