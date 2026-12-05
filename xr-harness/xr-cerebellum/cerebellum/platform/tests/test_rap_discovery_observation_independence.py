"""Describe must not depend on the platform observation IPC being installed."""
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
from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc  # noqa: E402
from cerebellum_robot.rap_transport import RapTransport  # noqa: E402

from cerebellum.platform.tests.test_rap_discovery import description  # noqa: E402


class _State(rpc.StateServicer):
    def Describe(self, request, context):
        return description()


class DiscoveryObservationIndependenceTests(unittest.TestCase):
    def test_describe_works_without_observation_endpoint(self):
        service = grpc.server(ThreadPoolExecutor(max_workers=2))
        rpc.add_StateServicer_to_server(_State(), service)
        port = service.add_insecure_port("127.0.0.1:0")
        service.start()
        try:
            with mock.patch.object(platform_observations, "local_service",
                                   return_value=None), \
                 mock.patch.object(platform_observations, "configured",
                                   return_value=False), \
                 mock.patch.dict(platform_observations.os.environ,
                                 {"CEREBELLUM_OBSERVATION_URL": ""}):
                with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
                    transport = RapTransport(
                        channel, address=f"127.0.0.1:{port}")
                    result = transport.describe(timeout=2)
            self.assertEqual(result.runtime_id, "test-runtime")
            self.assertEqual(result.protocol_version, "2")
        finally:
            service.stop(0).wait()


if __name__ == "__main__":
    unittest.main()
