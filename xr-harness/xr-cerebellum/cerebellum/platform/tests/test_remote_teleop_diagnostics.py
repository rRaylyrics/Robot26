"""The Client must use its selected Adapter, never a shared diagnostic volume."""
import threading
import unittest
from unittest import mock

from client import runtime


class RemoteTeleopTests(unittest.TestCase):
    def test_payload_uses_adapter_metadata_without_local_file_access(self):
        status = {"ok": True, "teleop_diagnostics": {
            "available": True, "recording": True,
            "file": {"file": "a.jsonl", "path": "/adapter/a.jsonl", "bytes": 123},
            "latest_t_ms": 1234}}
        with mock.patch.object(runtime, "_teleop_state", {
                "active": True, "task_id": "teleop-test", "started_at": 1}), \
             mock.patch.object(runtime, "_system0_runtime_status", return_value=(status, 200)), \
             mock.patch.object(runtime.os, "listdir", side_effect=AssertionError("Client-local file")):
            value = runtime._teleop_test_payload()
        self.assertTrue(value["diagnostics_available"])
        self.assertTrue(value["recording"])
        self.assertEqual(value["file"]["path"], "/adapter/a.jsonl")

    def test_old_adapter_does_not_claim_diagnostic_recording(self):
        with mock.patch.object(runtime, "_system0_runtime_status", return_value=({"ok": True}, 200)):
            value = runtime._teleop_test_payload()
        self.assertFalse(value["diagnostics_available"])
        self.assertFalse(value["recording"])
        self.assertIsNone(value["file"])

    def test_teleop_start_cannot_race_adapter_switch(self):
        lock = threading.Lock()
        lock.acquire()
        with mock.patch.object(runtime, "_run_lock", lock), \
             mock.patch.object(runtime, "_teleop_start") as start:
            self.assertEqual(runtime._teleop_test_start({})[1], 409)
            start.assert_not_called()
        lock.release()

    def test_unsupported_adapter_releases_admission_lock(self):
        lock = threading.Lock()
        with mock.patch.object(runtime, "_run_lock", lock), \
             mock.patch.object(runtime, "_system0_selected_id", return_value="sim"), \
             mock.patch.object(runtime, "SYSTEM0_BY_ID", {"sim": {"teleop_available": False}}), \
             mock.patch.object(runtime, "_teleop_start") as start:
            self.assertEqual(runtime._teleop_test_start({})[1], 400)
            self.assertFalse(lock.locked())
            start.assert_not_called()
