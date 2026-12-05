"""`GET /ui-snapshot`：一次调用聚合 WebUI 的全部可读面。

这里钉两件事：(1) 聚合只做汇总、不新增事实来源——每个字段都来自既有域的
同一个函数；(2) 帧体积闸，超阈值自动降级为 refs 并写 warning，绝不把 4MB+
的 base64 塞进一次 MCP 响应。
"""

from __future__ import annotations

import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

try:  # grpc is only present in the full robot image
    import server  # noqa: E402
except ImportError:  # pragma: no cover - minimal CI images
    server = None

import domains.ui_snapshot as ui_snapshot  # noqa: E402


def _image(size):
    return {"stream_id": "camera_front", "media_type": "image/jpeg",
            "base64": "AAECAw==", "byte_length": size, "frame_id": "f",
            "timestamp_unix_ms": 1}


class UiSnapshotPayloadTests(unittest.TestCase):
    def setUp(self):
        self._patches = [
            mock.patch.object(server, "_snapshot",
                              lambda: {"ok": True, "busy": False,
                                       "active_task_id": None}),
            mock.patch.object(server, "_ui_config_payload",
                              lambda: {"ok": True, "settings": {"geometry_log": 1}}),
            mock.patch.object(server, "_system0_snapshot",
                              lambda: {"selected": "manaenv"}),
            mock.patch.object(server, "_control_vla_payload",
                              lambda: {"default": "b", "options": [{"id": "b"}]}),
            mock.patch.object(server, "_control_public", lambda value: value),
            mock.patch.object(server, "_tasks_payload",
                              lambda query="": {"tasks": [{"task_id": "t1"}],
                                                "total": 1}),
            mock.patch.object(server, "_plan_get_payload",
                              lambda task_id: ({"ok": True, "task_id": task_id}, 200)),
            mock.patch.object(server, "_runtime_snapshot_payload",
                              lambda task_id: {"task_id": task_id}),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_aggregates_every_surface(self):
        seen = {}

        def obs_payload(**kwargs):
            seen.update(kwargs)
            return {"images": [_image(10)], "error": None}

        with mock.patch.object(server, "_obs_payload", obs_payload):
            payload, code = ui_snapshot._ui_snapshot_payload("frames=refs")
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(seen.get("include_images"))
        for key in ("status", "ui_config", "system0", "action_backends",
                    "policy", "frames", "tasks", "warnings"):
            self.assertIn(key, payload)
        self.assertEqual(payload["tasks"]["recent"], [{"task_id": "t1"}])

    def test_inline_downgrades_over_budget(self):
        calls = []

        def obs_payload(**kwargs):
            calls.append(bool(kwargs.get("include_images")))
            if kwargs.get("include_images"):
                return {"images": [_image(ui_snapshot.INLINE_BUDGET_BYTES + 1)]}
            return {"images": [{"stream_id": "camera_front",
                                "timestamp_unix_ms": 1}]}

        with mock.patch.object(server, "_obs_payload", obs_payload):
            payload, _ = ui_snapshot._ui_snapshot_payload("frames=inline")
        self.assertEqual(calls, [True, False])
        self.assertTrue(any("降级" in warning for warning in payload["warnings"]))

    def test_none_skips_frames_entirely(self):
        with mock.patch.object(server, "_obs_payload",
                               side_effect=AssertionError("must not read")):
            payload, _ = ui_snapshot._ui_snapshot_payload("frames=none")
        self.assertIsNone(payload["frames"])

    def test_rejects_unknown_frame_mode(self):
        payload, code = ui_snapshot._ui_snapshot_payload("frames=big")
        self.assertEqual(code, 400)
        self.assertFalse(payload["ok"])

    def test_task_scoped_request_pulls_plan_and_runtime(self):
        payload, code = ui_snapshot._ui_snapshot_payload(
            "frames=none&task_id=task-1")
        self.assertEqual(code, 200)
        self.assertEqual(payload["task_id"], "task-1")
        self.assertEqual(payload["plan"]["task_id"], "task-1")
        self.assertEqual(payload["runtime"]["task_id"], "task-1")

    def test_aggregate_failures_become_warnings(self):
        def explode(*args, **kwargs):
            raise RuntimeError("boom")

        with mock.patch.object(server, "_tasks_payload", explode):
            payload, code = ui_snapshot._ui_snapshot_payload("frames=none")
        self.assertEqual(code, 200)
        self.assertTrue(any("tasks" in warning for warning in payload["warnings"]))


@unittest.skipIf(server is None, "platform runtime dependencies are not installed")
class UiSnapshotHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import ThreadingHTTPServer
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_endpoint_is_reachable_over_http(self):
        payload = {"ok": True, "marker": "ui"}
        with mock.patch.object(server, "_ui_snapshot_payload",
                               lambda query: (payload, 200)), mock.patch.object(
                server.Handler, "log_message", lambda *args: None):
            try:
                with urllib.request.urlopen(
                        self.base + "/ui-snapshot?frames=none", timeout=10) as resp:
                    body = json.loads(resp.read())
            except urllib.error.HTTPError as exc:  # pragma: no cover
                self.fail(exc.read())
        self.assertEqual(body, payload)


if __name__ == "__main__":
    unittest.main()
