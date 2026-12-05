from __future__ import annotations

import unittest

from robot_toolset_mcp import motion_pb2 as pb


class RobocontrolProtoSurfaceTest(unittest.TestCase):
    def test_matches_dev_alan_desktop_rpc_surface(self):
        service = pb.DESCRIPTOR.services_by_name["CerebellumMotion"]
        self.assertEqual(service.full_name, "cerebellum.motion.v1.CerebellumMotion")
        self.assertEqual(
            {method.name for method in service.methods},
            {
                "Health",
                "GetState",
                "GetObs",
                "GetVideoStreams",
                "StreamState",
                "ExecuteActionChunk",
                "SetGrippers",
                "SafeStop",
                "Shutdown",
                "ReturnHome",
                "Teleoperation",
                "SetMasterFollow",
                "GetRecordStatus",
                "StartRecord",
                "StopRecord",
            },
        )

    def test_removed_fields_and_rgb_only_contract(self):
        self.assertEqual(
            set(pb.GetObsRequest.DESCRIPTOR.fields_by_name),
            {"rgb_only"},
        )
        for request in (
            pb.ExecuteActionChunkRequest,
            pb.SetGrippersRequest,
            pb.ReturnHomeRequest,
            pb.StartRecordRequest,
            pb.StopRecordRequest,
        ):
            self.assertNotIn("lease_token", request.DESCRIPTOR.fields_by_name)

        service = pb.DESCRIPTOR.services_by_name["CerebellumMotion"]
        removed = {
            "GetReplayStatus",
            "StartReplay",
            "StopReplay",
            "GetReplayFrame",
            "StreamReplay",
            "CameraPointToAction",
        }
        self.assertFalse(removed & {method.name for method in service.methods})


if __name__ == "__main__":
    unittest.main()
