"""Offline contract tests for the dependency-light platform MCP adapter.

These tests never import ``server.py`` and never contact a robot.  The HTTP
layer is exercised with a tiny injected opener so the test suite also works in
the production image where the optional ``mcp`` package is not installed.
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
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self, _limit=-1):
        return self._body

    def getcode(self):
        return self.status


class _Opener:
    def __init__(self, payload=None):
        self.payload = payload or {"ok": True}
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append((request, timeout, context))
        return _Response(self.payload)


class PlatformMcpClientTests(unittest.TestCase):
    def test_base_url_rejects_embedded_credentials_and_query(self):
        with self.assertRaises(ValueError):
            platform_mcp.ControlPlaneClient("https://agent:secret@example.test")
        with self.assertRaises(ValueError):
            platform_mcp.ControlPlaneClient("https://example.test/?api_key=oops")

    def test_call_uses_control_plane_envelope_and_confirm_inside_payload(self):
        opener = _Opener({"ok": True, "result": {"changed": True}})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006",
            owner="agent-a",
            lock_token="lock-secret",
            opener=opener,
        )
        result = client.call(
            "settings",
            "set",
            {"cycles": 50},
            confirm=True,
        )
        self.assertTrue(result["ok"])
        request, _timeout, _context = opener.requests[-1]
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["domain"], "settings")
        self.assertEqual(body["payload"], {"cycles": 50, "confirm": True})
        self.assertEqual(body["owner"], "agent-a")
        self.assertEqual(body["lock_token"], "lock-secret")

    def test_runtime_plan_edit_prefers_patch_and_has_task_path(self):
        opener = _Opener({"ok": True, "task_id": "run-1", "revision": 3})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", opener=opener
        )
        result = client.runtime_plan_edit(
            task_id="run-1",
            operation="append",
            instruction="检查结果",
            expected_revision=2,
        )
        self.assertEqual(result["revision"], 3)
        request, _timeout, _context = opener.requests[-1]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertTrue(request.full_url.endswith("/tasks/run-1/plan"))
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["expected_revision"], 2)

    def test_runtime_override_edit_sends_cas_patch_and_actor(self):
        opener = _Opener({"ok": True, "task_id": "run-1", "revision": 4})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", actor="agent", opener=opener
        )
        result = client.runtime_override_edit(
            task_id="run-1",
            patch={"vla_backend": "registered-model"},
            expected_revision=3,
        )
        self.assertEqual(result["revision"], 4)
        request, _timeout, _context = opener.requests[-1]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(request.headers.get("X-control-actor"), "agent")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["patch"]["vla_backend"], "registered-model")
        self.assertEqual(body["expected_revision"], 3)

    def test_canonical_runtime_action_uses_resource_endpoint_and_fences(self):
        opener = _Opener({"ok": True, "run_id": "run-1", "runtime": {"revision": 4}})
        client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006", opener=opener)
        result = client.runtime_action(
            "run-1", {"trajectory": [1, 2]}, source="ai",
            authority_epoch=3, execution_id="exec-1", idempotency_key="act-1", expected_revision=3)
        self.assertTrue(result["ok"])
        request, _timeout, _context = opener.requests[-1]
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/api/v1/runs/run-1/action"))
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["source"], "ai")
        self.assertEqual(body["authority_epoch"], 3)
        self.assertEqual(body["idempotency_key"], "act-1")
        self.assertEqual(body["expected_revision"], 3)

    def test_canonical_watcher_and_events_endpoints(self):
        opener = _Opener({"ok": True, "events": []})
        client = platform_mcp.ControlPlaneClient("http://127.0.0.1:5006", opener=opener)
        client.runtime_watcher("run/1", "mistake", source="human", expected_revision=7)
        request, _timeout, _context = opener.requests[-1]
        self.assertTrue(request.full_url.endswith("/api/v1/runs/run%2F1/watcher"))
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["state"], "mistake")
        self.assertEqual(body["source"], "human")
        client.runtime_events("run/1", limit=12)
        request, _timeout, _context = opener.requests[-1]
        self.assertIn("/api/v1/runs/run%2F1/events?limit=12", request.full_url)

    def test_policy_update_can_use_operator_actor(self):
        opener = _Opener({"ok": True, "policy": {"agent_mutations_locked": True}})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", actor="agent", opener=opener
        )
        result = client.set_policy(True, owner="operator-1", actor="operator")
        self.assertTrue(result["ok"])
        request, _timeout, _context = opener.requests[-1]
        self.assertEqual(request.headers.get("X-control-actor"), "operator")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["actor"], "operator")

    def test_run_requires_explicit_confirmation_before_network(self):
        opener = _Opener()
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", opener=opener
        )
        result = client.run({"instruction": "只做预览"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "confirmation_required")
        self.assertEqual(opener.requests, [])

    def test_run_control_and_run_forward_per_call_actor(self):
        opener = _Opener({"ok": True})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", actor="agent", opener=opener
        )
        client.call("run", "pause", {}, actor="operator", confirm=True)
        request, _timeout, _context = opener.requests[-1]
        self.assertEqual(request.headers.get("X-control-actor"), "operator")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["actor"], "operator")
        self.assertTrue(body["payload"]["confirm"])

    def test_redaction_keeps_lock_token_only_when_explicit(self):
        value = {
            "api_key": "secret",
            "nested": {"password": "pw", "token": "t"},
            "lock": {"token": "opaque"},
        }
        safe = platform_mcp.redact_secrets(value)
        self.assertEqual(safe["api_key"], "***")
        self.assertEqual(safe["nested"]["password"], "***")
        self.assertEqual(safe["lock"]["token"], "***")
        leased = platform_mcp.redact_secrets(value, preserve_lock_token=True)
        self.assertEqual(leased["lock"]["token"], "opaque")

    def test_lock_get_does_not_preserve_accidentally_echoed_token(self):
        opener = _Opener({"ok": True, "lock": {"token": "should-hide"}})
        client = platform_mcp.ControlPlaneClient(
            "http://127.0.0.1:5006", opener=opener
        )
        result = client.lock("get")
        self.assertEqual(result["lock"]["token"], "***")

    def test_mcp_dependency_is_optional_at_import_time(self):
        # The test environment intentionally has no mcp package.  If a host
        # does install it, building the app is still covered by FastMCP itself;
        # this assertion only guarantees the import path remains lightweight.
        self.assertTrue(hasattr(platform_mcp, "build_mcp"))


if __name__ == "__main__":
    unittest.main()
