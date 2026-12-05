# -*- coding: utf-8 -*-
"""Regression tests for the shared human-assist state machine.

These tests intentionally import only ``human_assist`` so they remain runnable
on a development machine without the platform's optional ROS/grpc stack.
"""
import sys
import unittest
from pathlib import Path


PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))

import human_assist  # noqa: E402


class HumanAssistCoreTest(unittest.TestCase):
    def _ctx(self, *, advance=True):
        return human_assist.AssistCtx(
            need=2,
            enforce_stop=True,
            set_hold=lambda: None,
            clear_hold=lambda: None,
            finish_correction=lambda *args: False,
            try_advance=(lambda *args: advance),
            inject_pending=lambda *args: None,
            commit_correction=lambda *args: None,
            clear_correction=lambda *args: None,
            stop_run=lambda: None,
            reason_complete="人工辅助确认完成",
            reason_error="人工辅助确认失败",
            seq=99,
        )

    def test_complete_advance_resets_model_vote_lane(self):
        ctx = self._ctx(advance=True)
        result = human_assist.apply_assist_action({
            "action": "complete", "note": "", "at": 1.0,
            "source": "button", "confirmed": True, "streak": 2,
            "need": 2, "pending_reason": False, "step": 3,
            "correction_episode": None,
        }, ctx)
        self.assertIsNone(result.verdict)
        self.assertTrue(result.reset_votes,
                        "人工推进步骤后旧模型票不得进入新步骤")

    def test_assist_seq_is_separate_from_vlm_seq(self):
        ctx = self._ctx(advance=False)
        ctx.assist_seq = 7
        result = human_assist.apply_assist_action({
            "action": "error", "note": "失败", "at": 1.0,
            "source": "button", "confirmed": True, "streak": 2,
            "need": 2, "pending_reason": False, "step": 3,
            "correction_episode": None,
        }, ctx)
        judge = next(event for event in result.events
                     if event["phase"] == "watcher_judge")
        self.assertEqual(judge["seq"], 7)
        self.assertEqual(judge["assist_seq"], 7)

    def test_takeover_source_is_preserved_with_assist_seq(self):
        ctx = self._ctx(advance=False)
        ctx.assist_seq = 8
        result = human_assist.apply_assist_action({
            "action": "mistake", "note": "抓错对象", "at": 1.0,
            "source": "takeover", "confirmed": True, "streak": 2,
            "need": 2, "pending_reason": False, "step": 3,
            "correction_episode": None, "correction_required": True,
        }, ctx)
        self.assertTrue(result.events)
        for event in result.events:
            self.assertEqual(event.get("assist_seq"), 8)
            self.assertEqual(event.get("triggered_by"), "takeover")

    def test_stamped_step_behind_current_step_never_advances(self):
        """步戳围栏（2026-09-10 用户实测「双击确认后指令跳两条」）。

        drop 的 step 停在旧步（= 服务端写下它时的权威活动子步），而判定头这边
        已经走到下一步：这一击是连击窗口内上一次确认的迟到重复，既不推进、也不
        落任何判定事件——只留一条 stale 审计行。"""
        calls = []
        ctx = self._ctx(advance=True)
        ctx.try_advance = lambda *args: (calls.append(args), True)[1]
        ctx.current_step = lambda: 4
        result = human_assist.apply_assist_action({
            "action": "complete", "note": "", "at": 1.0,
            "source": "button", "confirmed": True, "streak": 3,
            "need": 2, "pending_reason": False, "step": 3,
            "correction_episode": None,
        }, ctx)
        self.assertEqual(calls, [], "迟到重复击键不得推进子步")
        self.assertIsNone(result.verdict)
        self.assertTrue(any(e["phase"] == "watcher_stale_event"
                            for e in result.events))
        self.assertFalse(any(e["phase"] == "watcher_judge" for e in result.events))

    def test_step_fence_is_off_without_current_step(self):
        """未注入 current_step（旧调用方/旧测试）= 围栏关闭，行为与从前一致。"""
        ctx = self._ctx(advance=True)
        result = human_assist.apply_assist_action({
            "action": "complete", "note": "", "at": 1.0,
            "source": "button", "confirmed": True, "streak": 2,
            "need": 2, "pending_reason": False, "step": 1,
            "correction_episode": None,
        }, ctx)
        self.assertIsNone(result.verdict)
        self.assertTrue(result.reset_votes, "围栏关闭时按原语义推进")

    def test_stale_step_drop_is_audited_noop(self):
        ctx = self._ctx(advance=True)
        result = human_assist.apply_assist_action({
            "action": "complete", "note": "", "at": 1.0,
            "source": "button", "confirmed": False, "streak": 1,
            "need": 1, "pending_reason": False, "step": 1,
            "active_step": 2, "stale_step": True,
            "correction_episode": None,
        }, ctx)
        self.assertIsNone(result.verdict)
        self.assertTrue(any(e["phase"] == "watcher_stale_event" for e in result.events))


if __name__ == "__main__":
    unittest.main()
