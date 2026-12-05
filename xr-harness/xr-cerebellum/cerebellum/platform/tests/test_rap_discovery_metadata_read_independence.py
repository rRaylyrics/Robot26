"""Descriptor metadata reads must use native RAP state, not platform observations."""
from __future__ import annotations

import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import grpc  # noqa: E402
from cerebellum_robot import platform_observations  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc  # noqa: E402
from cerebellum_robot.rap_transport import struct  # noqa: E402

import rap_discovery  # noqa: E402
from cerebellum.platform.tests.test_rap_discovery import description  # noqa: E402


class _State(rpc.StateServicer):
    def __init__(self, fail_metadata=False):
        self.fail_metadata = fail_metadata
        self.reads = 0

    def Describe(self, request, context):
        result = description()
        for name in ("front", "left_wrist", "right_wrist"):
            result.capabilities.add(
                instance_id=f"camera.{name}", capability="rgb_stream",
                definition=pb.CapabilityDefinition(kind="state"))
        return result

    def Read(self, request, context):
        self.reads += 1
        if self.fail_metadata:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "native metadata Read failed")
        frame = pb.DataFrame()
        for target in request.targets:
            frame.samples.add(
                target=target,
                values=struct(dict(
                    url=f"http://media/{target.instance_id}",
                    transport="http", encoding="mjpeg")))
        yield frame


class _BrokenObservation:
    def __init__(self):
        self.calls = []

    def snapshot(self, *args, **kwargs):
        self.calls.append("snapshot")
        raise platform_observations.ObservationClientError(
            "source_unavailable", "managed observation empty")

    def describe(self, *args, **kwargs):
        self.calls.append("describe")
        raise platform_observations.ObservationClientError(
            "source_unavailable", "managed observation empty")


class DiscoveryMetadataReadIndependenceTests(unittest.TestCase):
    def _describe(self, *, fail_metadata=False):
        service = grpc.server(ThreadPoolExecutor(max_workers=4))
        servicer = _State(fail_metadata)
        rpc.add_StateServicer_to_server(servicer, service)
        port = service.add_insecure_port("127.0.0.1:0")
        service.start()
        self.addCleanup(lambda: service.stop(0).wait())
        observation = _BrokenObservation()
        platform_observations.install_local(observation)
        self.addCleanup(platform_observations.install_local, None)
        with mock.patch.object(platform_observations, "configured", return_value=True):
            result = rap_discovery.describe(
                {"id": "desktop", "motion_addr": f"127.0.0.1:{port}"}, timeout=2)
        return result, servicer, observation

    def test_metadata_read_uses_native_state_when_managed_observation_fails(self):
        result, servicer, observation = self._describe()
        self.assertEqual(servicer.reads, 1)
        self.assertEqual(observation.calls, [])
        urls = {camera["id"]: camera.get("mjpeg_url") for camera in result["cameras"]}
        self.assertEqual(urls, {
            "camera_front": "http://media/camera.front",
            "camera_left": "http://media/camera.left_wrist",
            "camera_right": "http://media/camera.right_wrist",
        })

    def test_native_metadata_read_error_still_fails_discovery(self):
        with self.assertRaises(grpc.RpcError):
            self._describe(fail_metadata=True)


if __name__ == "__main__":
    unittest.main()
