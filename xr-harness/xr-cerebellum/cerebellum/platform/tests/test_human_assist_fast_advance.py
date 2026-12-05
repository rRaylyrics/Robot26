"""HTTP adapter regression tests for atomic AI-run human-assist judgments."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import plan  # noqa: E402
import server  # noqa: E402


class HumanAssistFastAdvanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.task_id = "t-human-assist-fast"
        self.plan_path = str(Path(self.temp.name) / "plan.json")
        plan.create(self.plan_path, task="demo", instructions=["a", "b", "c"], has_motion=True)
        self.saved_active = dict(server._active)
        self.addCleanup(self._restore)
        server._active.clear()
        server._active.update({"task_id": self.task_id, "plan_file": self.plan_path})

    def _restore(self):
        server._active.clear()
        server._active.update(self.saved_active)

    def _snapshot(self):
        return {
            "active_task_id": self.task_id,
            "active_watcher_type": "vlm",
            "active_human_assist": True,
            "active_enforce_stop": True,
            "active_watcher_states": ["complete", "error", "mistake"],
            "active_confirm_n": 2,  # 人工辅助确认阈值跟随 confirm_n（与人工 watcher 一致）
            "active_plan": {"active": 1, "total": 3},
        }

    def test_two_clicks_confirm_then_advance_and_duplicate_is_stale(self):
        with mock.patch.object(server, "_SENTINEL_TMP", self.temp.name), \
             mock.patch.object(server, "_snapshot", side_effect=self._snapshot), \
             mock.patch.object(server, "_runtime_sync_legacy_human", return_value={}), \
             mock.patch.object(server, "_set_human_interaction_state"), \
             mock.patch.object(server, "_pause_release_owner"):
            # 第一击：候选（streak=1 < need=2），不推进。
            payload, code = server._human_assist_payload("complete", "", step=1)
            self.assertEqual(code, 200, payload)
            self.assertEqual(payload["need"], 2)
            self.assertFalse(payload["confirmed"])
            self.assertEqual(plan.load(self.plan_path)["active"], 1)
            # 第二击：确认（streak=2 >= need=2），推进到第 2 步。
            payload, code = server._human_assist_payload("complete", "", step=1)
            self.assertEqual(code, 200, payload)
            self.assertTrue(payload["confirmed"])
            self.assertEqual(payload["advanced_to"], 2)
            self.assertEqual(plan.load(self.plan_path)["active"], 2)
            drop = json.loads(Path(self.temp.name, f"vla_human_assist_{self.task_id}").read_text())
            self.assertEqual(drop["advance"]["next_id"], 2)

            # 第三击（重复）：stale。
            stale, stale_code = server._human_assist_payload("complete", "", step=1)
            self.assertEqual(stale_code, 409, stale)
            self.assertTrue(stale["stale_step"])
            # The early step fence rejects a sequential duplicate before any
            # new drop is written.  The in-flight race path is separately
            # represented by ``stale_step`` in human_assist.py.

    def test_late_confirm_after_plan_moved_on_is_stale(self):
        """双击的第二击：本请求读到的仍是第 1 步，但处理期间计划已被推进到第 2 步
        （快速推进 CAS 失败 = advanced is None）。这一击必须落成 stale，绝不能留
        一份 confirmed 底稿让判定头去推进下一条指令。"""
        with mock.patch.object(server, "_SENTINEL_TMP", self.temp.name), \
             mock.patch.object(server, "_snapshot", side_effect=self._snapshot), \
             mock.patch.object(server, "_runtime_sync_legacy_human", return_value={}), \
             mock.patch.object(server, "_set_human_interaction_state"), \
             mock.patch.object(server, "_pause_release_owner"):
            server._human_assist_payload("complete", "", step=1)  # 候选

            def _cas_lost(task_id, *, step=None, snap=None):
                # 并发改签：计划已被别处推进，本请求的快速推进没落地。
                plan.advance(self.plan_path, plan.load(self.plan_path))
                return None

            with mock.patch.object(server, "_sync_human_complete_plan",
                                   side_effect=_cas_lost):
                payload, code = server._human_assist_payload("complete", "", step=1)
            self.assertEqual(code, 409, payload)
            self.assertTrue(payload["stale_step"])
            self.assertEqual(payload["active_step"], 2)
            drop = json.loads(Path(self.temp.name, f"vla_human_assist_{self.task_id}").read_text())
            self.assertTrue(drop["stale_step"], "底稿必须写成 stale，不能留 confirmed")
            self.assertFalse(drop["confirmed"])


if __name__ == "__main__":
    unittest.main()
