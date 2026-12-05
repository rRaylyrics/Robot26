"""HTTP contract tests for the task-id-addressable runtime Plan queue.

These tests use the real ``Handler`` (no robot subprocesses) and only exercise
the filesystem Plan carrier.  A single instruction is intentionally represented
by the same one-step document as a multi-step run, so the exact same endpoint
is useful to WebUI, CLI, and MCP callers.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

try:  # The developer Python may omit the robot-only grpc dependency.
    import server  # noqa: E402
except ImportError:  # pragma: no cover - exercised in minimal CI images
    server = None


@unittest.skipIf(server is None, "platform runtime dependencies are not installed")
class RuntimePlanApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="runtime-plan-api-")
        cls._runs = Path(cls._tmp.name) / "runs"
        cls._patches = [
            mock.patch.object(server, "RUNS_ROOT", str(cls._runs)),
            mock.patch.object(server.Handler, "log_message",
                              lambda self, fmt, *args: None),
        ]
        for patch in cls._patches:
            patch.start()
        from client.maintenance import Maintenance

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.maintenance = Maintenance(cls.httpd)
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
        self.task_id = "run-runtime-api"
        self.run_dir = self._runs / self.task_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.plan_path = self.run_dir / "plan.json"
        server.instruction_plan.create(
            self.plan_path, task="总目标", instructions=["第一步", "第二步"],
            has_motion=True)
        self._old_active = dict(server._active)
        with server._state_lock:
            server._active.update({
                "task_id": self.task_id,
                "instruction": "第一步",
                "plan_file": str(self.plan_path),
            })

    def tearDown(self):
        with server._state_lock:
            server._active.clear()
            server._active.update(self._old_active)

    def _request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_get_patch_append_and_cas(self):
        status, payload = self._request("GET", "/plan")
        self.assertEqual(status, 200)
        self.assertEqual(payload["task_id"], self.task_id)
        self.assertEqual(payload["plan"]["steps"][0]["status"], "active")
        revision = payload["revision"]

        status, payload = self._request(
            "PATCH", f"/tasks/{self.task_id}/plan",
            {"operation": "switch", "instruction": "切换中的第一步",
             "expected_revision": revision},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["revision"], revision + 1)
        self.assertEqual(payload["active_instruction"], "切换中的第一步")

        status, payload = self._request(
            "POST", f"/plan?task_id={self.task_id}",
            {"operation": "append", "instruction": "追加的一步",
             "expected_revision": revision + 1},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["plan"]["steps"][-1]["instruction"], "追加的一步")

        status, stale = self._request(
            "PUT", "/plan",
            {"operation": "switch", "instruction": "过期写入",
             "expected_revision": revision},
        )
        self.assertEqual(status, 409)
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error"], "plan revision conflict")
        self.assertEqual(stale["current_revision"], revision + 2)

    def test_overall_goal_stays_optional_when_editing_a_single_instruction(self):
        plan = server.instruction_plan.create(
            self.plan_path, task="原指令", instructions=["原指令"],
            has_motion=True, task_is_goal=False)
        from domains.plan_edit import _plan_snapshot

        def update(instruction, revision, **extra):
            status, result = self._request(
                "POST", f"/tasks/{self.task_id}/plan",
                {"operation": "update", "step_id": 1, "instruction": instruction,
                 "expected_revision": revision, **extra})
            self.assertEqual(status, 200, result)
            return result["revision"]

        self.assertIsNone(_plan_snapshot(self.plan_path)["overall_goal"])
        revision = update("新指令", plan["revision"])
        self.assertEqual(_plan_snapshot(self.plan_path)["task"], "原指令")
        self.assertIsNone(_plan_snapshot(self.plan_path)["overall_goal"])
        revision = update("新指令", revision, task="显式目标")
        self.assertEqual(_plan_snapshot(self.plan_path)["overall_goal"], "显式目标")
        update("新指令", revision, task="")
        self.assertIsNone(_plan_snapshot(self.plan_path)["overall_goal"])

    def test_completed_step_and_historical_write_are_rejected(self):
        plan = server.instruction_plan.load(self.plan_path)
        server.instruction_plan.advance(self.plan_path, plan)
        current_revision = server.instruction_plan.revision(
            server.instruction_plan.load(self.plan_path))
        status, payload = self._request(
            "PATCH", f"/tasks/{self.task_id}/plan",
            {"operation": "update", "step_id": 1, "instruction": "不能覆盖",
             "expected_revision": current_revision},
        )
        self.assertEqual(status, 409)
        self.assertIn("已完成", payload["error"])

        with server._state_lock:
            server._active["task_id"] = None
            server._active["instruction"] = None
        status, payload = self._request(
            "POST", f"/tasks/{self.task_id}/plan",
            {"operation": "switch", "instruction": "历史不可写"},
        )
        self.assertEqual(status, 409)
        self.assertIn("只能修改当前正在运行", payload["error"])

    def test_agent_surface_replaces_pending_and_reads_back_with_cas(self):
        revision = server.instruction_plan.load(self.plan_path)["revision"]
        pending = ["收红笔", "收蓝笔", "收细笔"]
        change = {"path": "plan.replace_pending", "expected_revision": revision,
                  "value": {"instructions": pending}}
        status, receipt = self._request("POST", "/agent-surface/write", {
            "task_id": self.task_id, "changes": [change]})
        self.assertEqual((status, receipt.get("ok")), (200, True), receipt)
        status, current = self._request("GET", f"/tasks/{self.task_id}/plan")
        self.assertEqual(status, 200)
        self.assertEqual(current["revision"], revision + 1)
        self.assertEqual(current["active_instruction"], "第一步")
        self.assertEqual([s["instruction"] for s in current["plan"]["steps"]],
                         ["第一步", *pending])
        status, stale = self._request("POST", "/agent-surface/write", {
            "task_id": self.task_id, "changes": [change]})
        self.assertEqual((status, stale.get("ok")), (409, False), stale)
        self.assertEqual(server.instruction_plan.load(self.plan_path), current["plan"])

    def test_agent_surface_append_and_replace_use_canonical_editor(self):
        for operation, instructions in (("append", ["追加甲", "追加乙"]),
                                        ("replace", ["新首步", "新后步"])):
            revision = server.instruction_plan.load(self.plan_path)["revision"]
            status, receipt = self._request("POST", "/agent-surface/write", {
                "task_id": self.task_id, "changes": [{"path": "plan." + operation,
                    "expected_revision": revision, "value": {"instructions": instructions}}]})
            self.assertEqual((status, receipt.get("ok")), (200, True), receipt)
            current = server.instruction_plan.load(self.plan_path)
            self.assertEqual(current["revision"], revision + 1)
            self.assertEqual([s["instruction"] for s in current["steps"]][-2:], instructions)

    def test_agent_surface_keeps_ai_authority_checks(self):
        before = server.instruction_plan.load(self.plan_path)
        status, receipt = self._request("POST", "/agent-surface/write", {
            "task_id": self.task_id, "changes": [{"path": "plan.replace_pending",
                "expected_revision": before["revision"], "source": "ai",
                "expected_runtime_revision": -1, "authority_epoch": -1,
                "step": 1, "correction_episode": None,
                "value": {"instructions": ["拒绝过期的修改"]}}]})
        self.assertEqual((status, receipt.get("ok")), (409, False), receipt)
        self.assertEqual(server.instruction_plan.load(self.plan_path), before)

    def test_agent_surface_accepts_current_ai_review_target(self):
        with mock.patch.object(server, "_runtime_registry", {}):
            runtime = server._runtime_for_task(self.task_id, total_steps=2)
            server._runtime_persist(self.task_id, runtime)
            target = server.instruction_plan.load(self.plan_path)
            snapshot = runtime.snapshot()
            status, receipt = self._request("POST", "/agent-surface/write", {
                "task_id": self.task_id, "changes": [{"path": "plan.replace_pending",
                    "source": "ai", "expected_revision": target["revision"],
                    "expected_runtime_revision": snapshot.revision,
                    "authority_epoch": snapshot.authority_epoch, "step": target["active"],
                    "correction_episode": None,
                    "value": {"instructions": ["已复核的后续步骤"]}}]})
            self.assertEqual((status, receipt.get("ok")), (200, True), receipt)
            plan = server.instruction_plan.load(self.plan_path)
            self.assertEqual(plan["steps"][0]["instruction"], "第一步")
            self.assertEqual(plan["steps"][1]["instruction"], "已复核的后续步骤")

    def test_stale_edit_returns_current_target_and_fresh_read_can_revise_active_step(self):
        with mock.patch.object(server, "_runtime_registry", {}):
            runtime = server._runtime_for_task(self.task_id, total_steps=2)
            # The run record's legacy runtime_revision differs from live CAS.
            (self.run_dir / "run.json").write_text(json.dumps({"runtime_revision": 0}))
            server._runtime_persist(self.task_id, runtime)
            read_url = f"/agent-surface?sections=run_context&task_id={self.task_id}"
            status, response = self._request("GET", read_url)
            self.assertEqual(status, 200)
            old = response["sections"]["run_context"]["plan_edit_target"]
            self.assertEqual(old["step"], 1)
            self.assertIsNone(old["correction_episode"])
            initial = server.instruction_plan.load(self.plan_path)
            server.instruction_plan.advance(self.plan_path, initial)
            runtime.align_plan(2, 2)
            server._runtime_persist(self.task_id, runtime)
            change = {"path": "plan.edit", "source": "ai", **old,
                      "value": {"instructions": ["修订当前步骤"]}}
            before = server.instruction_plan.load(self.plan_path)
            status, rpc = self._request("POST", "/mcp", {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "platform", "arguments": {
                    "op": "write", "params": {"task_id": self.task_id, "changes": [change]},
                }},
            })
            self.assertEqual(status, 200, rpc)
            self.assertTrue(rpc["result"]["isError"], rpc)
            failure = json.loads(rpc["result"]["content"][0]["text"])
            self.assertEqual(failure["status"], 409, failure)
            self.assertEqual(failure["outcome"], "not_dispatched", failure)
            stale = failure["details"]
            self.assertEqual(stale["code"], "stale_plan_edit_target")
            self.assertEqual(stale["target"]["step"], 2)
            self.assertIn("plan_edit_target", stale["next"])
            self.assertEqual(server.instruction_plan.load(self.plan_path), before)
            status, response = self._request("GET", read_url)
            self.assertEqual(status, 200)
            run = response["sections"]["run_context"]
            current = run["plan_edit_target"]
            self.assertEqual(current["expected_runtime_revision"], run["hot"]["snapshot"]["revision"])
            self.assertEqual(current, {key: stale["target"][key] for key in current})
            status, receipt = self._request("POST", "/agent-surface/write", {
                "task_id": self.task_id, "changes": [{**change, **current}]})
            self.assertEqual((status, receipt.get("ok")), (200, True), receipt)
            after = server.instruction_plan.load(self.plan_path)
            self.assertEqual(after["steps"][0], before["steps"][0])
            self.assertEqual(after["steps"][1]["instruction"], "修订当前步骤")

    def test_state_detail_follows_live_plan_advance(self):
        # 「当前执行步骤」回归（2026-09，run-153b33d95792 实机上报）：
        # active_detail 曾只在热编辑时同步一次，watcher 单写者推进步进后
        # 页面步骤卡冻结在编辑时刻文本。现在 /state 读时投影 plan 直播活动步。
        with server._state_lock:
            server._active.update({"instruction": "第一步", "detail": None})
        with mock.patch.object(server, "_stub",
                               side_effect=RuntimeError("no motion in tests")):
            status, payload = self._request("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(payload["active_detail"], "第一步")

        plan = server.instruction_plan.load(self.plan_path)
        server.instruction_plan.advance(self.plan_path, plan)
        with mock.patch.object(server, "_stub",
                               side_effect=RuntimeError("no motion in tests")):
            status, payload = self._request("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(payload["active_detail"], "第二步")

        # 无 plan 的单指令 run：active_detail 照旧回退启动 detail。
        with server._state_lock:
            server._active.update({"plan_file": None, "detail": "单步明细"})
        with mock.patch.object(server, "_stub",
                               side_effect=RuntimeError("no motion in tests")):
            status, payload = self._request("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(payload["active_detail"], "单步明细")

    def test_unified_control_plane_reads_and_edits_plan(self):
        status, snapshot = self._request(
            "POST", "/control-plane",
            {
                "domain": "run",
                "operation": "plan",
                "payload": {"task_id": self.task_id},
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["task_id"], self.task_id)
        revision = snapshot["revision"]

        # The generic Agent-facing envelope requires an explicit confirmation
        # for a run-domain hot edit, then delegates to the same CAS helper as
        # PATCH /tasks/<id>/plan.
        status, changed = self._request(
            "POST", "/control-plane",
            {
                "domain": "run",
                "operation": "append",
                "payload": {
                    "task_id": self.task_id,
                    "instruction": "统一入口追加",
                    "expected_revision": revision,
                    "confirm": True,
                },
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(changed["plan"]["steps"][-1]["instruction"], "统一入口追加")

        status, missing_confirmation = self._request(
            "POST", "/control-plane",
            {
                "domain": "run",
                "operation": "append",
                "payload": {
                    "task_id": self.task_id,
                    "instruction": "应该被拦截",
                    "expected_revision": changed["revision"],
                },
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(missing_confirmation["code"], "confirmation_required")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
