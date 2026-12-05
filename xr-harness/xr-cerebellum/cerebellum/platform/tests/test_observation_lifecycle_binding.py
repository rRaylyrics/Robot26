"""Observation IPC allowed set and Reader lifecycle follow a provider switch."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

from cerebellum_robot import platform_observations as client  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from observations.service import Service  # noqa: E402
from observations.ipc import Server  # noqa: E402


class _Channel:
    def close(self):
        pass


class _Device:
    channel = _Channel()

    def __init__(self, address):
        self.address = address

    def describe(self, timeout=3):
        return pb.Description(protocol_version="3", runtime_id=f"mock:{self.address}")


class ObservationLifecycleBindingTests(unittest.TestCase):
    def test_reader_uses_the_same_live_allowed_set_after_switch(self):
        allowed = {"10.0.0.10:50055"}
        service = Service(allowed=lambda: set(allowed), device_factory=_Device)
        server = Server(service).start()
        try:
            old = client.Reader("10.0.0.10:50055", None)
            self.assertEqual(old.Describe(pb.DescribeRequest()).runtime_id,
                             "mock:10.0.0.10:50055")

            # A provider edit changes the allowed endpoint; the old source is
            # retired, and a newly constructed Reader sees the new live device.
            allowed.discard("10.0.0.10:50055")
            allowed.add("10.0.0.20:50055")
            service.retire("10.0.0.10:50055")
            new = client.Reader("10.0.0.20:50055", None)
            self.assertTrue(client.configured())
            self.assertEqual(new.Describe(pb.DescribeRequest()).runtime_id,
                             "mock:10.0.0.20:50055")
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
