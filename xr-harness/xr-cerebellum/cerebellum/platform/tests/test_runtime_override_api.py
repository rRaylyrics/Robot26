"""HTTP tests for the task-id-addressed runtime VLA/Watcher override API."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import unittest
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import runtime_overrides  # noqa: E402
try:  # The minimal developer Python may not carry the platform's grpc stack.
    import server  # noqa: E402
    from client.http_api import create_server
except ImportError:  # pragma: no cover - exercised only in minimal images
    server = None


@unittest.skipIf(server is None, "platform runtime dependencies are not installed")
class RuntimeOverrideApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="runtime-override-api-")
        cls._runs = Path(cls._tmp.name) / "runs"
        cls._patches = [
            mock.patch.object(server, "RUNS_ROOT", str(cls._runs)),
            mock.patch.object(server, "RUNTIME_OVERRIDE", create=True),
            mock.patch.object(server.Handler, "log_message", lambda self, fmt, *args: None),
        ]
        # ``RUNTIME_OVERRIDE`` is not used by the implementation; create=True
        # keeps this fixture harmless across staged server revisions.
        for patch in cls._patches:
            patch.start()
        cls.httpd = create_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        for patch in reversed(cls._patches):
            patch.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.task_id = "run-runtime-override"
        self.run_dir = self._runs / self.task_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_path = self.run_dir / "runtime_overrides.json"
        runtime_overrides.create(
            self.runtime_path,
            task_id=self.task_id,
            initial={"thinking": True},
        )
        self._old_active = dict(server._active)
        with server._state_lock:
            server._active.update({
                "task_id": self.task_id,
                "instruction": "运行中",
                "runtime_file": str(self.runtime_path),
                "runtime_revision": 1,
            })

    def tearDown(self):
        with server._state_lock:
            server._active.clear()
            server._active.update(self._old_active)

    def _request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_get_patch_and_revision_conflict(self):
        status, payload = self._request("GET", "/runtime")
        self.assertEqual(status, 200)
        self.assertEqual(payload["task_id"], self.task_id)
        revision = payload["revision"]
        self.assertEqual(payload["runtime"]["thinking"], True)

        status, changed = self._request(
            "PATCH",
            f"/tasks/{self.task_id}/runtime",
            {
                "patch": {"thinking": False},
                "expected_revision": revision,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(changed["changed"])
        self.assertEqual(changed["revision"], revision + 1)
        self.assertFalse(changed["runtime"]["thinking"])

        status, stale = self._request(
            "POST",
            "/runtime?task_id=" + self.task_id,
            {"patch": {"thinking": True}, "expected_revision": revision},
        )
        self.assertEqual(status, 409)
        self.assertEqual(stale["error"], "runtime revision conflict")
        self.assertEqual(stale["current_revision"], revision + 1)

    def test_hot_model_switch_checks_the_run_device(self):
        from data_sources.run_source import RunSource

        source = RunSource.capture(task_id=self.task_id, machine_id="run-device",
                                   motion_addr="test:50055", media_stream_base="",
                                   profile={"descriptor": {"runtime_id": "sim"}})
        with server._state_lock:
            server._active["_execution_source"] = source
        model = {"id": "next-model", "uri": "ws://model.example.test", "transport": "harrix-msgpack"}
        with (mock.patch.object(server, "_vla_backends", return_value={"by_id": {model["id"]: model}}),
              mock.patch.object(server, "_system0_vla_backend", return_value=model["id"]) as resolve):
            status, payload = self._request(
                "PATCH", f"/tasks/{self.task_id}/runtime",
                {"patch": {"vla_backend": model["id"]}, "expected_revision": 1},
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["runtime"]["vla_backend"], model["id"])
        self.assertEqual(payload["applied"]["vla"], "next_cycle")
        resolve.assert_called_once_with(source.machine_id, model["id"], profile=source.profile_copy())

    def test_historical_runtime_override_is_read_only(self):
        with server._state_lock:
            server._active["task_id"] = None
            server._active["instruction"] = None
        status, payload = self._request(
            "PATCH",
            f"/tasks/{self.task_id}/runtime",
            {"patch": {"thinking": False}},
        )
        self.assertEqual(status, 409)
        self.assertIn("当前正在运行", payload["error"])

    def test_unified_control_plane_runtime_read_and_patch(self):
        status, payload = self._request(
            "POST", "/control-plane",
            {
                "domain": "run",
                "operation": "runtime",
                "payload": {"task_id": self.task_id},
            },
        )
        self.assertEqual(status, 200)
        revision = payload["revision"]
        status, changed = self._request(
            "POST", "/control-plane",
            {
                "domain": "run",
                "operation": "runtime-edit",
                "payload": {
                    "task_id": self.task_id,
                    "patch": {"thinking": False},
                    "expected_revision": revision,
                    "confirm": True,
                },
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(changed["runtime"]["thinking"])


if __name__ == "__main__":
    unittest.main()
