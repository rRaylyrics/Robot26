"""Manual simulation reset: routing, stale tabs and single-motion exclusion."""
import io
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["CEREBELLUM_SYSTEM0_LEGACY"] = "1"
import server


class ResetTests(unittest.TestCase):
    def setUp(self):
        patches = {
            "_run_lock": threading.Lock(),
            "_system0": {"system0": "manaenv", "scene_by_system0": {}},
            "_active": {"instruction": None},
            "_teleop_state": {"active": False},
        }
        for key, value in patches.items():
            p = mock.patch.object(server, key, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(server, "_reset_simulation_before_run")
        self.reset = p.start()
        self.addCleanup(p.stop)

    def test_resets_each_selected_simulator(self):
        for selected in ("manaenv",):
            with self.subTest(selected=selected):
                server._system0["system0"] = selected
                scene = server._system0_selected_scene(selected)
                payload, code = server._system0_reset_payload(selected, scene)
                self.assertEqual(code, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["system0"], selected)
                self.assertEqual(payload["scene"], scene)
                self.reset.assert_called_with(selected)
                self.assertFalse(server._run_lock.locked())

    def test_missing_unknown_and_hardware_are_never_reset(self):
        for selected in (None, [], "", "nope", "dual-arm-master-slave",
                         "humanoid-full-body", "armless-mobile"):
            with self.subTest(selected=selected):
                _, code = server._system0_reset_payload(selected)
                self.assertEqual(code, 400)
        self.reset.assert_not_called()

    def test_stale_selection_rejected(self):
        server._system0["system0"] = "dual-arm-master-slave"
        _, code = server._system0_reset_payload("manaenv")
        self.assertEqual(code, 409)
        self.reset.assert_not_called()
        self.assertFalse(server._run_lock.locked())

    def test_manual_reset_does_not_require_automatic_reset_before_run(self):
        profile = dict(server.SYSTEM0_BY_ID['manaenv'], reset_available=True, reset_before_run=False)
        with mock.patch.dict(server.SYSTEM0_BY_ID, {'manaenv': profile}):
            payload, code = server._system0_reset_payload('manaenv')
        self.assertEqual(code, 200)
        self.assertTrue(payload['ok'])
        self.reset.assert_called_once_with('manaenv')

    def test_native_scene_reset_does_not_require_simulation_motion_classification(self):
        profile = dict(server.SYSTEM0_BY_ID['manaenv'], kind='input', reset_available=True, reset_before_run=False,
            descriptor=dict(rpc_service='rap.v3.RAP', env={'backend': 'simulator'},
                rap_devices=[{'type': 'simulation'}], rap_capabilities=[{
                    'instance_id': 'environment', 'capability': 'reset', 'definition': {
                        'access': 'write', 'profile': 'rap://management/environment/reset/v3'},
                }]))
        with mock.patch.dict(server.SYSTEM0_BY_ID, {'manaenv': profile}):
            self.assertEqual(server._system0_reset_payload('manaenv')[1], 200)
            profile['descriptor']['rap_devices'] = []
            self.assertEqual(server._system0_reset_payload('manaenv')[1], 400)
        self.reset.assert_called_once_with('manaenv')

    def test_stale_scene_rejected(self):
        _, code = server._system0_reset_payload("manaenv", "old-scene")
        self.assertEqual(code, 409)
        self.reset.assert_not_called()

    def test_running_or_duplicate_reset_rejected(self):
        with server._run_lock:
            _, code = server._system0_reset_payload("manaenv")
            self.assertEqual(code, 409)
            self.assertTrue(server._run_lock.locked())
        self.reset.assert_not_called()

    def test_runtime_ownership_rejected(self):
        for name, key, value in (("_active", "instruction", "task"),
                                 ("_teleop_state", "active", True)):
            with self.subTest(name=name), mock.patch.dict(getattr(server, name), {key: value}):
                _, code = server._system0_reset_payload("manaenv")
                self.assertEqual(code, 409)
        self.reset.assert_not_called()

    def test_reset_holds_lock_and_blocks_switch(self):
        def during_reset(selected):
            self.assertTrue(server._run_lock.locked())
            _, code = server._system0_save_payload("dual-arm-master-slave")
            self.assertEqual(code, 409)
            _, code = server._system0_reset_payload("manaenv")
            self.assertEqual(code, 409)
        self.reset.side_effect = during_reset
        self.assertEqual(server._system0_reset_payload("manaenv")[1], 200)

    def test_rpc_failure_returns_error_and_releases_lock(self):
        self.reset.side_effect = TimeoutError("deadline exceeded")
        payload, code = server._system0_reset_payload("manaenv")
        self.assertEqual(code, 503)
        self.assertFalse(payload["ok"])
        self.assertIn("TimeoutError", payload["error"])
        self.assertFalse(server._run_lock.locked())

    def test_reset_options_follow_the_selected_environment_schema(self):
        description = {'reset_options': {'type': 'object', 'properties': {
            'step_limit': {'type': 'integer', 'minimum': 1}}, 'additionalProperties': False}}
        transport = mock.Mock()
        transport.env_read.return_value = description
        with mock.patch.object(server.motion_client, 'stub_raw', return_value=transport):
            payload, code = server._system0_reset_payload('manaenv', options={'step_limit': 2000}, expected_episode_id='old')
            self.assertEqual(code, 200)
            self.reset.assert_called_once_with('manaenv', reset_options={'step_limit': 2000}, expected_episode_id='old')
            self.reset.reset_mock()
            for options in ({'step_limit': 0}, {'step_limit': True}, {'unavailable': True}):
                self.assertEqual(server._system0_reset_payload('manaenv', options=options)[1], 400)
            self.reset.assert_not_called()
            transport.env_read.return_value = {}
            self.assertEqual(server._system0_reset_payload('manaenv', options={'step_limit': 2000})[1], 400)
            self.assertFalse(server._run_lock.locked())

    def test_stale_episode_is_reported_as_conflict(self):
        self.reset.side_effect = ValueError('仿真回合已改变')
        self.assertEqual(server._system0_reset_payload('manaenv', expected_episode_id='old')[1], 409)
        self.assertFalse(server._run_lock.locked())

    def test_http_route_and_invalid_bodies(self):
        for path, raw, expected in (
            ("/system0/reset", b'{"system0":"manaenv","scene":"sort_blocks"}', 200),
            ("/cerebellum/system0/reset", b'{"system0":"manaenv"}', 200),
            ("/system0/reset", b"{", 400),
            ("/system0/reset", b"[]", 400),
            ("/system0/reset", b"null", 400),
            ("/system0/reset", b"{}", 400),
        ):
            with self.subTest(raw=raw, path=path):
                handler = server.Handler.__new__(server.Handler)
                handler.server = SimpleNamespace(maintenance=SimpleNamespace(available=False))
                handler.path = path
                handler.headers = {"Content-Length": str(len(raw))}
                handler.rfile = io.BytesIO(raw)
                handler._send = mock.Mock()
                with mock.patch.object(server, "_proxy_brain", return_value=False):
                    handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], expected)


if __name__ == "__main__":
    unittest.main()
