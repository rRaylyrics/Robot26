import json
import os
import threading
import time
import unittest
from unittest.mock import patch

from server import ex001_mcp as api
from server.vla import Manager, launch_command


class Channel:
    closed = False

    def __init__(self):
        self.data = b'{"state":"READY"}\n'
        self.sent = []

    def sendall(self, data):
        self.sent.append(data)
        if data.startswith(b"{"):
            self.data += b'{"state":"RUNNING","pid":123}\n'
        if data == b"S":
            self.data += (b'{"state":"STOPPING","reason":"stop"}\n'
                          b'{"state":"EXITED","reason":"stop","exit_code":130}\n')

    def recv_ready(self):
        return bool(self.data)

    def recv(self, size):
        data, self.data = self.data, b""
        return data

    def recv_stderr_ready(self):
        return False

    def exit_status_ready(self):
        return False

    def close(self):
        self.closed = True


@patch.dict(os.environ, {"EX001_SSH_HOST": "fake", "EX001_SSH_PASSWORD": "fake",
                         "WALLX_API_KEY": "private-test-key"}, clear=True)
class TestManager(unittest.TestCase):
    def setUp(self):
        self.env_file = self.enterContext(patch("server.vla.ENV_FILE"))
        self.env_file.read_text.return_value = ""
        self.channel = Channel()
        self.m = Manager(lambda: (self.channel, self.channel))
        self.addCleanup(self.m.stop_event.set)

    def start(self, **kwargs):
        return self.m.start("fold the towel", "rtc", 10, kwargs.get("check", lambda: False))

    def wait(self, state):
        until = time.monotonic() + 3
        while time.monotonic() < until:
            info = self.m.status()
            if info["state"] == state:
                return info
            time.sleep(.01)
        self.fail(str(info))

    def test_lifecycle(self):
        result = self.start()
        self.assertEqual(result["state"], "STARTING")
        self.assertEqual(self.wait("RUNNING")["pid"], 123)
        self.assertNotIn("private-test-key", str(self.m.status()))
        self.assertNotIn("private-test-key", launch_command("client-1"))
        payload = json.loads(self.channel.sent[0])
        self.assertEqual(payload["mode"], "rtc")
        self.assertEqual(payload["embodiment"], "teletwin_desktop/gripper-g")
        self.assertEqual(result["embodiment"], payload["embodiment"])
        with self.assertRaises(RuntimeError):
            self.start()
        with self.assertRaises(ValueError):
            self.m.stop("stale")
        with patch.object(api, "_vla", self.m), patch.object(api._read_bridge, "call") as call:
            with self.assertRaises(RuntimeError):
                api.ex001_hold()
            api.ex001_lift_state()
            call.assert_called_once_with("lift_state", {}, 60)
            call.reset_mock()
            api.ex001_task()
            call.assert_called_once_with("task_status", None, 120)
        self.m.stop(result["session_id"])
        self.m.stop(result["session_id"])
        info = self.wait("EXITED")
        self.assertEqual(self.channel.sent.count(b"S"), 1)
        self.assertIsNone(info["motion_stopped"])
        self.assertEqual(info["exit_code"], 130)

    def test_trace_uses_session_path_without_upstream_key(self):
        with patch.dict(os.environ, {"EX001_WALLX_TRACE_PORT": "8710"}):
            result = self.start()
        self.wait("RUNNING")
        payload = json.loads(self.channel.sent[0])
        self.assertTrue(result["trace_enabled"])
        self.assertEqual(payload["endpoint"], f'ws://127.0.0.1:8710/runs/{result["session_id"]}')
        self.assertNotIn("private-test-key", json.dumps(payload))
        self.m.stop(result["session_id"])
        self.wait("EXITED")

    def test_cancel_during_preflight(self):
        gate = threading.Event()
        result = self.start(check=lambda: not gate.wait(2))
        self.m.stop(result["session_id"])
        gate.set()
        self.wait("CANCELLED")
        self.assertFalse(self.channel.sent)

    def test_takeover_requires_clean_matching_exit(self):
        with patch.object(api, "_vla", self.m), patch.object(api, "_call") as bridge:
            self.m.info = dict(state="EXITED", session_id="a", exit_code=1, reason="stop")
            with self.assertRaises(ValueError):
                api.ex001_takeover("b")
            with self.assertRaises(RuntimeError):
                api.ex001_takeover("a")
            bridge.assert_not_called()
            self.m.info["exit_code"] = 0
            with patch.object(api, "_sdk_session", None):
                api.ex001_takeover("a")
                bridge.assert_called_once_with("takeover", {"session_id": "a"})

    def test_sdk_busy(self):
        self.start(check=lambda: True)
        self.assertEqual(self.wait("FAILED")["reason"], "sdk_control_active")
        self.assertFalse(self.channel.sent)

    def test_connection_loss(self):
        self.start()
        self.wait("RUNNING")
        self.channel.closed = True
        self.wait("UNCONFIRMED")
        with self.assertRaises(RuntimeError):
            self.start()

    def test_project_key_first(self):
        self.env_file.read_text.return_value = 'QWEN_API_KEY=other\nWALLX_API_KEY = "file-key" # test'
        result = self.start()
        self.wait("RUNNING")
        self.assertEqual(json.loads(self.channel.sent[0])["key"], "file-key")
        self.m.stop(result["session_id"])
        self.wait("EXITED")

    def test_validation(self):
        for args in [("", "sync", 1), ("x", "bad", 1), ("x", "rtc", 0),
                     ("x", "sync", float("nan")), ("x", "sync", 481)]:
            with self.assertRaises(ValueError):
                self.m.start(*args, lambda: False)
        with self.assertRaises(ValueError):
            launch_command("foo; exit")
        del os.environ["WALLX_API_KEY"]
        with self.assertRaises(ValueError):
            self.start()
