# -*- coding: utf-8 -*-
"""Instruction-plan (指令清单, contract §4.2) unit tests.

Pins the wire format and the writer/reader semantics the judge processes and
motion_loop share: atomic rewrites, single-writer mutations, correction overlay
precedence, per-step guardrail counters.
"""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import plan as P  # noqa: E402


class ValidateTests(unittest.TestCase):
    def test_accepts_normal_list(self):
        self.assertEqual(P.validate_instructions(["抓香蕉", "放进碗"]), ["抓香蕉", "放进碗"])

    def test_strips_whitespace(self):
        self.assertEqual(P.validate_instructions(["  a  "]), ["a"])

    def test_rejects_non_list(self):
        with self.assertRaises(ValueError):
            P.validate_instructions("抓香蕉")
        with self.assertRaises(ValueError):
            P.validate_instructions({"a": 1})

    def test_rejects_empty_list(self):
        with self.assertRaises(ValueError):
            P.validate_instructions([])

    def test_rejects_empty_item(self):
        with self.assertRaises(ValueError):
            P.validate_instructions(["抓香蕉", "  "])

    def test_rejects_too_many_steps(self):
        with self.assertRaises(ValueError):
            P.validate_instructions([f"step{i}" for i in range(P.PLAN_MAX_STEPS + 1)])

    def test_rejects_too_long_item(self):
        with self.assertRaises(ValueError):
            P.validate_instructions(["x" * (P.PLAN_MAX_STEP_LEN + 1)])


class PlanFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "plan.json")

    def _create(self, steps=("s1", "s2", "s3"), has_motion=True):
        return P.create(self.path, task="总目标", instructions=list(steps),
                        has_motion=has_motion)

    def test_create_roundtrip(self):
        P._last = None
        plan = self._create()
        loaded = P.load(self.path)
        self.assertEqual(loaded["active"], 1)
        self.assertEqual(P.step_count(loaded), 3)
        self.assertEqual(loaded["steps"][0]["status"], "active")
        self.assertEqual(loaded["steps"][1]["status"], "pending")
        self.assertTrue(loaded["has_motion"])
        self.assertEqual(plan["schema_version"], P.PLAN_SCHEMA_VERSION)

    def test_load_corrupt_returns_none(self):
        Path(self.path).write_text("not json", encoding="utf-8")
        self.assertIsNone(P.load(self.path))

    def test_load_missing_returns_none(self):
        self.assertIsNone(P.load(str(Path(self.tmp.name) / "nope.json")))

    def test_current_instruction_prefers_correction(self):
        plan = self._create()
        inst, mode = P.current_instruction(plan, "fallback")
        self.assertEqual((inst, mode), ("s1", "step"))
        P.inject_correction(self.path, plan, "放回桌上", "抓错对象", 5)
        inst, mode = P.current_instruction(plan, "fallback")
        self.assertEqual((inst, mode), ("放回桌上", "correction"))

    def test_judged_instruction_ignores_correction(self):
        # Base-goal helper stays available for original-step context; Link uses
        # effective_judged_instruction for the active correction target.
        plan = self._create()
        P.inject_correction(self.path, plan, "放回桌上", "x", 5)
        self.assertEqual(P.judged_instruction(plan, "fb"), "s1")

    def test_effective_judged_instruction_follows_correction(self):
        # Link 的临时纠偏指令也走同一四态 Watcher；清除后直接恢复原步。
        plan = self._create()
        P.inject_correction(self.path, plan, "放回桌上", "x", 5)
        self.assertEqual(P.effective_judged_instruction(plan, "fb"), "放回桌上")
        P.clear_correction(self.path, plan)
        self.assertEqual(P.effective_judged_instruction(plan, "fb"), "s1")

    def test_nested_correction_replaces_overlay_and_records_depth(self):
        plan = self._create(steps=("s1",))
        first = P.inject_correction(self.path, plan, "c1", "m1", 5)
        second = P.inject_correction(self.path, plan, "c2", "m2", 5)
        self.assertEqual(first["depth"], 1)
        self.assertEqual(second["depth"], 2)
        self.assertEqual(P.current_instruction(plan, "fb"), ("c2", "correction"))
        P.clear_correction(self.path, plan)
        self.assertEqual(P.current_instruction(plan, "fb"), ("s1", "step"))

    def test_advance_marks_completed_and_moves_active(self):
        plan = self._create()
        completed, nxt = P.advance(self.path, plan)
        self.assertEqual(completed["id"], 1)
        self.assertEqual(completed["status"], "complete")
        self.assertEqual(nxt["id"], 2)
        loaded = P.load(self.path)
        self.assertEqual(loaded["active"], 2)
        self.assertEqual(loaded["steps"][0]["status"], "complete")
        self.assertEqual(loaded["steps"][1]["status"], "active")

    def test_advance_clears_correction(self):
        plan = self._create()
        P.inject_correction(self.path, plan, "x", "y", 5)
        P.advance(self.path, plan)
        self.assertIsNone(plan["correction"])
        self.assertIsNone(P.load(self.path)["correction"])

    def test_is_last_step(self):
        plan = self._create(steps=("s1",))
        self.assertTrue(P.is_last_step(plan))
        plan = self._create(steps=("s1", "s2"))
        self.assertFalse(P.is_last_step(plan))

    def test_corrections_used_counts_episodes(self):
        plan = self._create()
        self.assertEqual(P.corrections_used(plan), 0)
        P.inject_correction(self.path, plan, "a", "x", 5)
        P.clear_correction(self.path, plan)
        P.inject_correction(self.path, plan, "b", "y", 5)
        self.assertEqual(P.corrections_used(plan), 2)
        # 推进后计数跟随新步重置（guardrail 是按步计的）
        P.advance(self.path, plan)
        self.assertEqual(P.corrections_used(plan), 0)

    def test_pending_correction_hold_state(self):
        # 人工纠偏悬停态（§4.2）：overlay 挂出但指令未填——计一个 episode、无 cycle
        # 预算（人工决定何时恢复）；current_instruction 仍返回原步文本（运动环单独
        # 走 correction_pending 分支悬停，不靠文本切换）。
        plan = self._create()
        ep = P.inject_pending_correction(self.path, plan, "抓错了")
        self.assertEqual(ep["episode"], 1)
        self.assertTrue(ep["pending"])
        self.assertIsNone(ep["budget_cycles"])
        self.assertTrue(P.correction_pending(P.load(self.path)))
        inst, mode = P.current_instruction(plan, "fb")
        self.assertEqual((inst, mode), ("s1", "step"))

    def test_fill_correction_switches_instruction(self):
        plan = self._create()
        P.inject_pending_correction(self.path, plan, "抓错了")
        filled = P.fill_correction(self.path, plan, "把苹果放回桌上")
        self.assertFalse(filled["pending"])
        self.assertFalse(P.correction_pending(plan))
        inst, mode = P.current_instruction(plan, "fb")
        self.assertEqual((inst, mode), ("把苹果放回桌上", "correction"))

    def test_fill_requires_overlay(self):
        plan = self._create()
        self.assertIsNone(P.fill_correction(self.path, plan, "x"))
        self.assertFalse(P.correction_pending(plan))

    def test_pending_correction_counts_episode(self):
        plan = self._create()
        P.inject_pending_correction(self.path, plan, "a")
        P.clear_correction(self.path, plan)
        P.inject_pending_correction(self.path, plan, "b")
        self.assertEqual(P.corrections_used(plan), 2)

    def test_clear_correction_returns_episode(self):
        plan = self._create()
        P.inject_correction(self.path, plan, "放回桌上", "抓错对象", 5)
        ep = P.clear_correction(self.path, plan)
        self.assertEqual(ep["instruction"], "放回桌上")
        self.assertEqual(ep["episode"], 1)
        self.assertIsNone(P.clear_correction(self.path, plan))

    def test_atomic_rewrite_no_torn_read(self):
        # 并发读在原子替换下永远见到完整旧版或完整新版（单写者约定下唯一能
        # 碰到的竞态）。
        plan = self._create()
        seen = []

        def reader():
            for _ in range(200):
                loaded = P.load(self.path)
                if loaded is not None:
                    seen.append(loaded["active"])

        t = threading.Thread(target=reader)
        t.start()
        for _ in range(100):
            steps = plan.get("steps") or []
            steps[0]["status"] = "complete" if steps[0]["status"] == "active" else "active"
            P.rewrite(self.path, plan)
        t.join()
        self.assertTrue(seen, "reader should have seen states")
        self.assertTrue(all(a in (1,) for a in seen), "no torn/rewritten active ids")

    def test_runtime_edit_updates_active_and_appends_pending(self):
        plan = self._create(steps=("原指令",))
        rev = P.revision(plan)
        saved, change = P.mutate(
            self.path,
            lambda doc: P.edit(doc, "switch", instruction="无缝切换指令"),
            expected_revision=rev,
        )
        self.assertEqual(change["step_id"], 1)
        self.assertEqual(saved["steps"][0]["instruction"], "无缝切换指令")
        self.assertEqual(P.revision(saved), rev + 1)
        saved, change = P.mutate(
            self.path,
            lambda doc: P.edit(doc, "append", instructions=["后续一步"]),
            expected_revision=P.revision(saved),
        )
        self.assertEqual(len(saved["steps"]), 2)
        self.assertEqual(saved["steps"][1]["status"], "pending")

    def test_runtime_edit_rejects_stale_revision_and_completed_step(self):
        plan = self._create()
        with self.assertRaises(P.PlanRevisionConflict):
            P.mutate(self.path,
                     lambda doc: P.edit(doc, "update", step_id=1,
                                        instruction="过期写入"),
                     expected_revision=P.revision(plan) - 1)
        P.advance(self.path, plan)
        current = P.load(self.path)
        with self.assertRaises(P.PlanMutationError):
            P.edit(current, "update", step_id=1, instruction="不应覆盖历史")

    def test_runtime_edit_rejects_correction_overlay(self):
        plan = self._create()
        P.inject_correction(self.path, plan, "纠偏动作", "测试", 2)
        current = P.load(self.path)
        with self.assertRaises(P.PlanMutationError):
            P.edit(current, "switch", instruction="与纠偏竞争")

    def test_stale_rewrite_cannot_overwrite_runtime_edit(self):
        # A watcher may have loaded revision N just before an Agent commits N+1.
        # Its whole-document rewrite must lose safely rather than erase the
        # Agent's new instruction; the next mtime poll will use the refreshed
        # in-memory snapshot.
        stale = self._create()
        winner = P.load(self.path)
        saved, _change = P.mutate(
            self.path,
            lambda doc: P.edit(doc, "switch", instruction="Agent 新指令"),
            expected_revision=P.revision(winner),
        )
        self.assertEqual(saved["steps"][0]["instruction"], "Agent 新指令")
        stale["steps"][0]["status"] = "complete"
        self.assertFalse(P.rewrite(self.path, stale))
        disk = P.load(self.path)
        self.assertEqual(disk["steps"][0]["instruction"], "Agent 新指令")
        self.assertEqual(P.revision(disk), P.revision(saved))

    def test_stale_advance_reports_failure_without_clobbering(self):
        stale = self._create()
        current = P.load(self.path)
        P.mutate(
            self.path,
            lambda doc: P.edit(doc, "switch", instruction="先切换"),
            expected_revision=P.revision(current),
        )
        completed, nxt = P.advance(self.path, stale)
        self.assertIsNone(completed)
        self.assertIsNone(nxt)
        disk = P.load(self.path)
        self.assertEqual(disk["steps"][0]["instruction"], "先切换")
        self.assertEqual(disk["steps"][0]["status"], "active")


class PlanOverlapWarningTests(unittest.TestCase):
    """相邻子步重叠提示（2026-09 判定复核）：同动作同物体、只有目的地不同的相邻
    子步会被标出来——不拒绝、不判定对错，只把"判定可能在这两条之间横跳"摆给操作员。
    实测那条 run（run-90471a53b222）就是「把香蕉放到盘子里 → 把香蕉放到桌子上」，
    判定在两步之间反复 complete/mistake，最后靠人工点完成。"""

    def test_same_object_different_destination_is_flagged(self):
        warnings = P.overlap_warnings(["把香蕉放到盘子里", "把香蕉放到桌子上"])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][0], 1)

    def test_identical_neighbours_are_flagged(self):
        self.assertEqual(len(P.overlap_warnings(["拿杯子", "拿杯子"])), 1)

    def test_different_objects_or_actions_are_not_flagged(self):
        self.assertEqual(P.overlap_warnings(
            ["把香蕉放到盘子里", "把所有马克笔放到白色盒子里"]), [])
        self.assertEqual(P.overlap_warnings(
            ["把红色方块放到白色篮筐里", "把绿色方块放到蓝色盘子上"]), [])
        self.assertEqual(P.overlap_warnings(["把香蕉取出来", "把香蕉放到盘子里"]), [])

    def test_note_is_operator_facing_and_empty_when_clean(self):
        self.assertEqual(P.overlap_note(["抓香蕉", "放进碗"]), "")
        note = P.overlap_note(["把香蕉放到盘子里", "把香蕉放到桌子上"])
        self.assertIn("第 1 步与第 2 步", note)
        self.assertIn("建议合并或改写", note)

    def test_new_plan_carries_the_warning(self):
        created = P.new_plan("总目标", ["把香蕉放到盘子里", "把香蕉放到桌子上"], True)
        self.assertEqual(len(created["step_warnings"]), 1)
        clean = P.new_plan("总目标", ["抓香蕉", "放进碗"], True)
        self.assertEqual(clean["step_warnings"], [])


if __name__ == "__main__":
    unittest.main()


class StepMetaTests(unittest.TestCase):
    """大脑逐步验收声明：校验、落盘到步骤、Agent 上下文可读。"""
    def test_validate_and_attach(self):
        meta = P.validate_step_meta([
            {"expected_container": {"container": "yellow pen holder", "same_class_total": 2, "expected_count_when_complete": 2, "members": ["red marker", "black-and-red marker"]},
             "scene_notes": "两支红笔外观相近"},
            None,
        ], 2)
        self.assertEqual(meta[0]["expected_container"]["remaining_allowed_outside"], 0)
        self.assertEqual(meta[1], {})
        document = P.new_plan("tidy", ["put marker", "put cube"], True, step_meta=meta)
        self.assertEqual(document["steps"][0]["expected_container"]["container"], "yellow pen holder")
        self.assertEqual(document["steps"][0]["scene_notes"], "两支红笔外观相近")
        self.assertNotIn("expected_container", document["steps"][1])
        self.assertIsNone(P.validate_step_meta(None, 2))

    def test_rejects_bad_meta(self):
        for bad in ([{}], [{"expected_container": {"container": "", "same_class_total": 2, "expected_count_when_complete": 1}}, {}],
                    [{"expected_container": {"container": "bowl", "same_class_total": 2, "expected_count_when_complete": 3}}, {}],
                    [{"unknown": 1}, {}], "x"):
            with self.assertRaises(ValueError):
                P.validate_step_meta(bad, 2)

    def test_member_descriptions_allow_160_chars(self):
        long_ok = "x" * 160
        meta = P.validate_step_meta([{"expected_container": {"container": "bowl", "same_class_total": 1,
                                                             "expected_count_when_complete": 1, "members": [long_ok]}}], 1)
        self.assertEqual(meta[0]["expected_container"]["members"], [long_ok])
        with self.assertRaisesRegex(ValueError, "160"):
            P.validate_step_meta([{"expected_container": {"container": "bowl", "same_class_total": 1,
                                                          "expected_count_when_complete": 1, "members": ["x" * 161]}}], 1)
