"""ReturnHome follows the selected System0 and native planner timing."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server


class ReturnHomeRoutingTests(unittest.TestCase):
    def setUp(self):
        capability = mock.patch.object(
            server, "_system0_capability", return_value=True)
        capability.start()
        self.addCleanup(capability.stop)

    def test_selected_motion_service_receives_configured_return_home(self):
        for address in ("robot.test:50051", "simulator.test:50057"):
            with self.subTest(address=address):
                stub = mock.Mock()
                stub.ReturnHome.return_value = SimpleNamespace(
                    ok=True, error="", request_id="platform-home-route-test")
                with mock.patch.object(server, "_system0_motion_addr", return_value=address), \
                     mock.patch.object(server, "_settings_snapshot", return_value={"home_duration_s": 1.5}), \
                     mock.patch.object(server, "_system0_home_duration_available", return_value=False), \
                     mock.patch.object(server.motion_client, "stub", return_value=stub) as connect:
                    result = server._motion_return_home("route-test")
                self.assertTrue(result["ok"])
                connect.assert_called_once_with(address)
                stub.ReturnHome.assert_called_once()
                request = stub.ReturnHome.call_args.args[0]
                self.assertEqual(request.request_id, "platform-home-route-test")
                # 原生 arm-home 没有 duration 字段：main 语义是不下发覆盖字段。
                self.assertEqual(request.duration_s, 0)
                self.assertEqual(request.gripper_open_duration_s, 0)
                self.assertEqual(stub.ReturnHome.call_args.kwargs["timeout"], 70.0)

    def test_desktop_four_arm_home_carries_setting(self):
        stub = mock.Mock()
        stub.ReturnHome.return_value = SimpleNamespace(
            ok=True, error="", request_id="platform-home-duration")
        with mock.patch.object(server, "_system0_motion_addr", return_value="desktop.test:50055"), \
             mock.patch.object(server, "_settings_snapshot", return_value={"home_duration_s": 1.5}), \
             mock.patch.object(server, "_system0_home_duration_available", return_value=True), \
             mock.patch.object(server.motion_client, "stub", return_value=stub):
            result = server._motion_return_home("route-duration")
        self.assertTrue(result["ok"])
        request = stub.ReturnHome.call_args.args[0]
        self.assertEqual(request.duration_s, 1.5)

    def test_deferred_home_remains_bound_to_original_system0(self):
        original = "dual-arm-master-slave"
        stub = mock.Mock()
        stub.ReturnHome.return_value = SimpleNamespace(ok=True, error="", request_id="home")
        with mock.patch.object(server, "_system0_selected_id", return_value="manaenv"), \
             mock.patch.object(server, "_system0_motion_addr", return_value="original:50054") as address, \
             mock.patch.object(server.motion_client, "stub", return_value=stub):
            result = server._motion_return_home("finished-run", system0_id=original)
        self.assertTrue(result["ok"])
        address.assert_called_once_with(original)
