"""Offline integration test for the built-in SDK Server backend."""

from __future__ import annotations

import socket
import sys
import tempfile
import threading
import time
from concurrent import futures
from pathlib import Path

import grpc
import pytest

# 这是唯一需要真 ROS2 运行时（rclpy）的 motion 用例：它给一个明确的 skip 原因，
# 而不是让整个 motion/tests 在离线容器里收集失败（其它用例都刻意不 import rclpy）。
# 真机 / ROS2 镜像里照常执行，不做静默降级。
rclpy = pytest.importorskip("rclpy", reason="需要 ROS2 运行时（真机镜像 / source setup.bash 后）")
from std_msgs.msg import Float64MultiArray  # noqa: E402


RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

import vendor_sdk as sdkpb  # noqa: E402
from backend import VendorSdkBackend as NativeSdkBackend  # noqa: E402
from controller import ActionController, SafetyConfig  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _handler(function, request_type, response_type):
    return grpc.unary_unary_rpc_method_handler(
        function,
        request_deserializer=request_type.FromString,
        response_serializer=response_type.SerializeToString,
    )


class FakeNativeSdk:
    def __init__(self):
        self.lock = threading.Lock()
        self.heartbeats: list[str] = []
        self.work_modes: list[int] = []
        self.manipulator_modes: list[int] = []
        self.poses = {
            "left": [-0.1, 0.02, 0.03, 0.0, 0.0, 0.0, 1.0],
            "right": [0.1, -0.02, 0.04, 0.0, 0.0, 0.0, 1.0],
        }
        self.grippers = {"left": 3.0, "right": 2.0}

    @staticmethod
    def execution_ok(request, context):
        del request, context
        return sdkpb.ExecutionResult(is_success=True)

    def heartbeat(self, request, context):
        del context
        with self.lock:
            self.heartbeats.append(request.client_id)
        return sdkpb.HeartbeatResponse(success=True)

    def set_work_mode(self, request, context):
        del context
        with self.lock:
            self.work_modes.append(request.mode)
        return sdkpb.ExecutionResult(is_success=True)

    def set_manipulator_mode(self, request, context):
        del context
        with self.lock:
            self.manipulator_modes.append(request.mode)
        return sdkpb.ExecutionResult(is_success=True)

    def get_pose(self, side):
        def call(request, context):
            del request, context
            result = sdkpb.PoseStamped()
            values = self.poses[side]
            result.pose.position.x = values[0]
            result.pose.position.y = values[1]
            result.pose.position.z = values[2]
            result.pose.orientation.x = values[3]
            result.pose.orientation.y = values[4]
            result.pose.orientation.z = values[5]
            result.pose.orientation.w = values[6]
            return result

        return call

    def set_pose(self, side):
        def call(request, context):
            del context
            with self.lock:
                self.poses[side] = [
                    request.position.x,
                    request.position.y,
                    request.position.z,
                    request.orientation.x,
                    request.orientation.y,
                    request.orientation.z,
                    request.orientation.w,
                ]
            return sdkpb.ExecutionResult(is_success=True)

        return call

    @staticmethod
    def get_joints(request, context):
        del request, context
        return sdkpb.JointState(
            name=[f"joint_{index}" for index in range(6)],
            position=[0.1 * index for index in range(6)],
            velocity=[0.01 * index for index in range(6)],
        )

    @staticmethod
    def get_wrench(request, context):
        del request, context
        result = sdkpb.WrenchStamped()
        result.wrench.force.x = 1.0
        result.wrench.force.y = 2.0
        result.wrench.force.z = 3.0
        result.wrench.torque.x = 4.0
        result.wrench.torque.y = 5.0
        result.wrench.torque.z = 6.0
        return result

    def get_gripper(self, side):
        def call(request, context):
            del request, context
            return sdkpb.GripperPosition(position=self.grippers[side])

        return call

    def set_gripper(self, side):
        def call(request, context):
            del context
            with self.lock:
                self.grippers[side] = request.position
            return sdkpb.ExecutionResult(is_success=True)

        return call

    @staticmethod
    def image(name):
        def call(request, context):
            del request, context
            result = sdkpb.CompressedImage(
                format=(
                    "16UC1; compressedDepth png"
                    if name == "depth"
                    else "rgb8; jpeg compressed bgr8"
                ),
                data=f"fake-{name}".encode(),
            )
            result.header.frame_id = f"fake_{name}"
            result.header.stamp.sec = 1_700_000_000
            result.header.stamp.nanosec = 123_000_000
            return result

        return call

    def handlers(self):
        empty = sdkpb.Empty
        execution = sdkpb.ExecutionResult
        handlers = [
            grpc.method_handlers_generic_handler(
                "xr.sdk.State",
                {
                    "HeartBeat": _handler(
                        self.heartbeat,
                        sdkpb.HeartbeatRequest,
                        sdkpb.HeartbeatResponse,
                    )
                },
            ),
            grpc.method_handlers_generic_handler(
                "xr.sdk.System",
                {
                    "SetWorkMode": _handler(
                        self.set_work_mode, sdkpb.RobotModeParam, execution
                    )
                },
            ),
            grpc.method_handlers_generic_handler(
                "xr.sdk.RobotControl",
                {
                    "SetManipulatorControlMode": _handler(
                        self.set_manipulator_mode,
                        sdkpb.ManipulatorControlModeParam,
                        execution,
                    )
                },
            ),
        ]
        for side, service in (
            ("left", "LeftArmController"),
            ("right", "RightArmController"),
        ):
            handlers.append(
                grpc.method_handlers_generic_handler(
                    f"xr.sdk.{service}",
                    {
                        "GetEndPose": _handler(
                            self.get_pose(side), empty, sdkpb.PoseStamped
                        ),
                        "GetJointStates": _handler(
                            self.get_joints, empty, sdkpb.JointState
                        ),
                        "GetWrenchExtLocal": _handler(
                            self.get_wrench, empty, sdkpb.WrenchStamped
                        ),
                        "SetEndPose": _handler(
                            self.set_pose(side), sdkpb.Pose, execution
                        ),
                    },
                )
            )
        for side, service in (
            ("left", "LeftGripperController"),
            ("right", "RightGripperController"),
        ):
            handlers.append(
                grpc.method_handlers_generic_handler(
                    f"xr.sdk.{service}",
                    {
                        "GetPosition": _handler(
                            self.get_gripper(side), empty, sdkpb.GripperPosition
                        ),
                        "SetPosition": _handler(
                            self.set_gripper(side),
                            sdkpb.GripperPosition,
                            execution,
                        ),
                    },
                )
            )
        handlers.extend(
            [
                grpc.method_handlers_generic_handler(
                    "xr.sdk.HeadCamera",
                    {
                        "GetRGBImage": _handler(
                            self.image("front"), empty, sdkpb.CompressedImage
                        ),
                        "GetDepthImage": _handler(
                            self.image("depth"), empty, sdkpb.CompressedImage
                        ),
                    },
                ),
                grpc.method_handlers_generic_handler(
                    "xr.sdk.LeftArmCamera",
                    {
                        "GetRawImage": _handler(
                            self.image("left"), empty, sdkpb.CompressedImage
                        )
                    },
                ),
                grpc.method_handlers_generic_handler(
                    "xr.sdk.RightArmCamera",
                    {
                        "GetRawImage": _handler(
                            self.image("right"), empty, sdkpb.CompressedImage
                        )
                    },
                ),
            ]
        )
        return handlers


def main() -> None:
    # The production backend keeps the vendor control session warm for a short
    # idle grace between chunks; this offline test asserts the immediate-stop
    # path instead, so run it with the grace disabled.
    import os

    os.environ["CEREBELLUM_MOTION_CONTROL_GRACE_S"] = "0"
    fake = FakeNativeSdk()
    port = _free_port()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
    server.add_generic_rpc_handlers(fake.handlers())
    assert server.add_insecure_port(f"127.0.0.1:{port}") == port
    server.start()

    backend = NativeSdkBackend(
        f"127.0.0.1:{port}",
        connect_timeout_s=2.0,
        rpc_timeout_s=1.0,
        heartbeat_interval_s=0.05,
        mode_settle_s=0.01,
    )
    # Gripper commands travel over the ROS2 controller topics, not the SDK
    # SetPosition RPC. Probe the real path: subscribe to both topics in this
    # process and record the published values.
    if not rclpy.ok():
        rclpy.init(args=None)
    probe_node = rclpy.create_node("gripper_test_probe")
    received = {}
    probe_node.create_subscription(
        Float64MultiArray,
        "/left_gripper_controller/commands",
        lambda msg: received.__setitem__("left", list(msg.data)),
        10,
    )
    probe_node.create_subscription(
        Float64MultiArray,
        "/right_gripper_controller/commands",
        lambda msg: received.__setitem__("right", list(msg.data)),
        10,
    )
    with tempfile.TemporaryDirectory(prefix="native-sdk-backend-test-") as temp:
        controller = ActionController(
            backend,
            SafetyConfig(
                log_path=str(Path(temp) / "actions.jsonl"),
                hold_duration_s=0.005,
                control_dt_default_s=0.005,
                lease_ttl_min_ms=50,
                lease_ttl_default_ms=100,
                lease_watchdog_interval_s=0.01,
            ),
        )
        try:
            state = controller.get_state().robot
            assert state.backend == "vendor_sdk"
            assert state.left.end_pose[0] == -0.1
            assert all(
                abs(actual - expected) < 1e-9
                for actual, expected in zip(
                    state.right.joints_pos,
                    [0.0, 0.1, 0.2, 0.3, 0.4, 0.5],
                )
            )
            assert state.left.wrench_local == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]

            observation = controller.get_obs()
            assert observation.camera_front.data == b"fake-front"
            assert observation.depth.format == "16UC1; compressedDepth png"
            assert observation.camera_left.frame_id == "fake_left"

            try:
                backend.send_grippers(1.0, 1.5)
                raise AssertionError("motion unexpectedly worked outside an operation")
            except RuntimeError as exc:
                assert "active motion session" in str(exc)

            lease = controller.acquire_lease("offline-test", 2_000)
            assert lease["lease_token"] == "lease-disabled"
            assert not controller.lease_snapshot()["held"]
            assert fake.work_modes == []
            assert fake.manipulator_modes == []
            result = controller.execute_action_chunk(
                lease_token="",
                request_id="lease-free-native-motion",
                instruction="offline lease-free motion",
                actions=[
                    [
                        -0.08, 0.02, 0.03, 0.0, 0.0, 0.0, 1.0,
                        0.12, -0.02, 0.04, 0.0, 0.0, 0.0, 1.5,
                    ]
                ],
                control_dt_s=0.005,
                interpolation=1,
                interpolation_mode="linear",
            )
            assert result["ok"]
            assert fake.work_modes == [sdkpb.SDK_WORK_MODE]
            assert fake.manipulator_modes == [sdkpb.MANIPULATOR_END_POSE]
            target_left = [-0.08, 0.02, 0.03, 0.0, 0.0, 0.0, 1.0]
            target_right = [0.12, -0.02, 0.04, 0.0, 0.0, 0.0, 1.0]
            assert fake.poses["left"] == target_left
            assert fake.poses["right"] == target_right
            from rclpy.executors import SingleThreadedExecutor

            probe_executor = SingleThreadedExecutor()
            probe_executor.add_node(probe_node)
            deadline = time.monotonic() + 3.0
            while ("left" not in received or "right" not in received) and (
                time.monotonic() < deadline
            ):
                probe_executor.spin_once(timeout_sec=0.05)
            assert "left" in received and "right" in received, (
                f"gripper topics not received: {received}"
            )
            assert abs(received["left"][0] - 1.0) < 1e-6
            assert abs(received["right"][0] - 1.5) < 1e-6

            assert len(fake.heartbeats) >= 1
            release = controller.release_lease(
                lease["lease_token"], "offline-test-finished"
            )
            assert release["ok"]
            heartbeat_count = len(fake.heartbeats)
            time.sleep(0.12)
            assert len(fake.heartbeats) == heartbeat_count
        finally:
            controller.close()
            probe_node.destroy_node()
            rclpy.shutdown()
            server.stop(grace=0).wait()

    print("native SDK backend offline integration test passed")


if __name__ == "__main__":
    main()
