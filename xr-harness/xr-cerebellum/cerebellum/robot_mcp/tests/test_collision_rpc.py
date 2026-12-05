from __future__ import annotations

import unittest
from unittest import mock

from robot_toolset_mcp import collision_rpc
from robot_toolset_mcp import collision_service_pb2 as pb


class CollisionRpcValidationTest(unittest.TestCase):
    def test_rejects_wrong_arm_length(self):
        with self.assertRaises(collision_rpc.CollisionRpcError):
            collision_rpc.check_state(left_arm=[0.0] * 5)

    def test_rejects_non_finite_joints(self):
        with self.assertRaises(collision_rpc.CollisionRpcError):
            collision_rpc.check_state(right_arm=[float("nan")] * 6)

    def test_rejects_empty_state_and_trajectory(self):
        with self.assertRaises(collision_rpc.CollisionRpcError):
            collision_rpc.check_state()
        with self.assertRaises(collision_rpc.CollisionRpcError):
            collision_rpc.check_trajectory([])


class CollisionRpcStubTest(unittest.TestCase):
    def setUp(self):
        collision_rpc.close()

    def tearDown(self):
        collision_rpc.close()

    def test_check_state_passes_visualize_and_contacts(self):
        stub = mock.MagicMock()
        response = pb.CheckStateResponse(
            valid=False,
            group_name="both_arms",
            inference_ms=1.5,
        )
        response.contacts.add(body_1="a_link", body_2="b_link")
        stub.CheckState.return_value = response
        with mock.patch.object(collision_rpc, "_get_stub", return_value=stub):
            result = collision_rpc.check_state(
                left_arm=[0.0] * 6,
                right_arm=[0.0] * 6,
                visualize=True,
            )

        request = stub.CheckState.call_args.args[0]
        self.assertTrue(request.visualize)
        self.assertFalse(result["valid"])
        self.assertEqual(
            result["contacts"],
            [{"body_1": "a_link", "body_2": "b_link"}],
        )

    def test_check_trajectory_passes_points_and_visualize(self):
        stub = mock.MagicMock()
        stub.CheckTrajectory.return_value = pb.CheckTrajectoryResponse(
            valid=False,
            point_valid=[True, False],
            first_invalid_index=1,
            points_checked=2,
        )
        with mock.patch.object(collision_rpc, "_get_stub", return_value=stub):
            result = collision_rpc.check_trajectory(
                [
                    {"left_arm": [0.0] * 6},
                    {"left_arm": [0.1] * 6},
                ],
                visualize=True,
            )

        request = stub.CheckTrajectory.call_args.args[0]
        self.assertEqual(len(request.states), 2)
        self.assertTrue(request.visualize)
        self.assertEqual(result["first_invalid_index"], 1)

    def test_health_shape(self):
        stub = mock.MagicMock()
        stub.Health.return_value = pb.HealthResponse(
            healthy=True,
            version="0.1.0",
            move_group_ready=True,
        )
        with mock.patch.object(collision_rpc, "_get_stub", return_value=stub):
            result = collision_rpc.health(timeout_s=1.0)
        self.assertTrue(result["healthy"])
        self.assertTrue(result["move_group_ready"])


if __name__ == "__main__":
    unittest.main()
