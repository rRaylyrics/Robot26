"""Contract tests for the MCP adapter's atomic action tools.

The agent-facing surface must be one call per job: ``action_infer`` is a single
POST, ``action_execute`` carries ``confirm`` verbatim, and ``action_log`` maps
the human-facing stream name ``action`` onto the frozen wire name ``vla``.
"""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import platform_mcp  # noqa: E402


class _Response:
    status = 200

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, _limit=-1):
        return self._body

    def getcode(self):
        return self.status


class _Opener:
    def __init__(self, payload=None):
        self.payload = payload or {"ok": True}
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        return _Response(self.payload)


def _client(opener):
    return platform_mcp.ControlPlaneClient(
        "http://127.0.0.1:5006", owner="agent-a", actor="agent", opener=opener)


def _body(request):
    return json.loads(request.data.decode("utf-8"))


class ActionToolContractTests(unittest.TestCase):
    def test_action_infer_posts_one_request_with_defaults_omitted(self):
        opener = _Opener({"ok": True, "action_id": "act-" + "1" * 32})
        _client(opener).action_infer("pick", return_images="refs")
        self.assertEqual(len(opener.requests), 1)
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/api/v1/action/infer"))
        body = _body(request)
        self.assertEqual(body["instruction"], "pick")
        self.assertEqual(body["return_images"], "refs")
        # 空/零值不出现在线上：例如 timeout_s=0 表示「用平台默认」。
        self.assertNotIn("timeout_s", body)
        self.assertNotIn("image_quality", body)
        self.assertNotIn("task_id", body)

    def test_action_execute_forwards_chunks_and_confirm(self):
        opener = _Opener({"ok": True, "executed": True})
        row = [0.0] * 14
        _client(opener).action_execute(
            chunks=[row], confirm=True, reason="抬高 2cm",
            target={"mode": "direct", "max_steps": 512})
        request = opener.requests[0]
        self.assertTrue(request.full_url.endswith("/api/v1/action/execute"))
        body = _body(request)
        self.assertEqual(body["chunks"], [row])
        self.assertTrue(body["confirm"])
        self.assertEqual(body["reason"], "抬高 2cm")
        self.assertEqual(body["target"], {"mode": "direct", "max_steps": 512})

    def test_action_execute_preview_defaults_to_no_confirm(self):
        opener = _Opener({"ok": True})
        _client(opener).action_execute(action_id="act-" + "2" * 32)
        body = _body(opener.requests[0])
        self.assertFalse(body["confirm"])
        self.assertNotIn("chunks", body)

    def test_action_execute_carries_control_headers(self):
        opener = _Opener({"ok": True})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", owner="agent-a", actor="agent",
            lock_token="tok", opener=opener)
        client.action_execute(chunks=[[0.0] * 14], confirm=True)
        request = opener.requests[0]
        self.assertEqual(request.get_header("X-control-owner"), "agent-a")
        self.assertEqual(request.get_header("X-control-actor"), "agent")
        self.assertEqual(request.get_header("X-control-lock"), "tok")

    def test_action_log_maps_action_to_the_frozen_wire_name(self):
        opener = _Opener({"ok": True})
        _client(opener).action_log("task-1", stream="action", offset=7)
        url = opener.requests[0].full_url
        self.assertIn("/logs?", url)
        self.assertIn("stream=vla", url)
        self.assertIn("offset=7", url)
        self.assertIn("task_id=task-1", url)

    def test_action_log_rejects_unknown_stream(self):
        opener = _Opener({"ok": True})
        with self.assertRaises(ValueError):
            _client(opener).action_log("task-1", stream="bogus")
        self.assertEqual(opener.requests, [])

    def test_action_record_uses_resource_path(self):
        opener = _Opener({"ok": True})
        _client(opener).action_record("act-" + "3" * 32)
        self.assertTrue(opener.requests[0].full_url.endswith(
            "/api/v1/action/act-" + "3" * 32))

    def test_ui_snapshot_requests_refs_by_default(self):
        opener = _Opener({"ok": True})
        _client(opener).ui_snapshot()
        url = opener.requests[0].full_url
        self.assertIn("/ui-snapshot?", url)
        self.assertIn("frames=refs", url)
        self.assertNotIn("task_id", url)


if __name__ == "__main__":
    unittest.main()
