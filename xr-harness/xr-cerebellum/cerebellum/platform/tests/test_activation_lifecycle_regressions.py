"""Activation lifecycle: validate first, keep old endpoint, surface real cause."""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

from data_sources import system0_registry  # noqa: E402
from domains import system0 as domain_system0  # noqa: E402


class _Service:
    def __init__(self, resolve_fails=False):
        self.resolve_fails = resolve_fails
        self.resolved = False
        self.retired = []

    def retire(self, address):
        if self.resolve_fails:
            raise AssertionError("retire must not run before validation")
        self.retired.append(address)


class _Registry:
    def __init__(self, service, fails):
        self.service = service
        self.fails = fails
        self.connections = {
            "provider": {"id": "provider", "motion_addr": "10.0.0.20:50055"}}

    def resolve(self, selected, legacy):
        if self.fails:
            raise ValueError("ObservationError: unregistered_device")
        self.service.resolved = True
        return {"id": selected, "descriptor_source": "adapter",
                "connection": {"configured": True,
                               "motion_addr": "10.0.0.20:50055"}}


class _FakeServer:
    def __init__(self, service, fails):
        self.SYSTEM0_BY_ID = {
            "provider": {"id": "provider",
                         "connection": {"configured": True,
                                        "motion_addr": "10.0.0.10:50055"}}}
        self.SYSTEM0_REGISTRY = _Registry(service, fails)
        self._LEGACY_SYSTEM0_PROFILES = {}
        self.installed = []

    def _install_adapter_profile(self, profile):
        self.installed.append(profile)


class ActivationLifecycleTests(unittest.TestCase):
    def _discover(self, service, fails):
        fake = _FakeServer(service, fails)
        with mock.patch.object(domain_system0, "_srv", lambda: fake), \
             mock.patch.object(domain_system0, "_system0_inputs_sync",
                               lambda: None), \
             mock.patch(
                 "cerebellum_robot.platform_observations.local_service",
                 return_value=service):
            return domain_system0._discover_system0("provider"), fake

    def test_failed_describe_does_not_retire_live_endpoint(self):
        service = _Service(resolve_fails=True)
        with self.assertRaises(ValueError):
            self._discover(service, fails=True)
        self.assertEqual(service.retired, [])

    def test_retire_old_and_new_address_only_after_validation(self):
        service = _Service()
        profile, fake = self._discover(service, fails=False)
        self.assertEqual(profile["id"], "provider")
        self.assertEqual(set(service.retired),
                         {"10.0.0.10:50055", "10.0.0.20:50055"})
        self.assertEqual(fake.installed, [profile])


class DiscoveryDetailTests(unittest.TestCase):
    def test_error_keeps_cause_and_redacts_credentials(self):
        registry = system0_registry.Registry()
        registry.connections["x"] = {"id": "x", "motion_addr": "10.0.0.1:50055"}

        def fetch(connection):
            raise RuntimeError(
                "ObservationError: unregistered_device token=secret "
                "https://user:pass@example.test/x")

        with self.assertRaises(ValueError) as raised:
            registry.probe(registry.connections["x"], fetch=fetch)
        message = str(raised.exception)
        self.assertIn("RuntimeError: adapter discovery failed", message)
        self.assertIn("unregistered_device", message)
        self.assertNotIn("secret", message)
        self.assertNotIn("user:pass", message)


class JointZeroCapabilityTests(unittest.TestCase):
    def test_unsupported_zero_is_rejected_before_starting_home_thread(self):
        from client import runtime

        with mock.patch.object(runtime, "_system0_capability",
                               return_value=False), \
             mock.patch.object(runtime, "_auto_home_internal") as home:
            payload, code = runtime._joint_zero_payload("start")
        self.assertEqual(code, 409)
        self.assertEqual(payload["code"], "joint_zero_unsupported")
        self.assertIn("未声明关节归零能力", payload["error"])
        self.assertIn("reset", payload["error"])
        home.assert_not_called()


if __name__ == "__main__":
    unittest.main()
