"""判定链收敛回归测试（2026-09-14：锁内单写原子事务 + 400ms 双击幂等护堤）。

两条红线：
1) confirmed 判定 drop 在磁盘上只有一次最终写入（on_finalise 锁内产出推进
   台账并合并到同一份 payload）——watcher 任何时刻读到的都是终态，不存在
   「confirmed 但台账未随」的可读瞬间（事故 run-0566bb90b5aa 的根因）。
2) 同步推进落账后 400ms 窗口内，同 endpoint+同 action 的连击一律 409——
   手柄（step=None）路径的双击不可能绕过步戳门再次推进。

Run:  python3 -m unittest tests.test_judgment_atomicity -v   (from cerebellum/platform/)
"""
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
import data_sources.json_store as json_store  # noqa: E402
from domains import human_judge  # noqa: E402


class _JudgmentCase(unittest.TestCase):
    watcher_type = "vlm"
    task_id = None

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        prefix = ("vla_human_assist_" if self.watcher_type in ("vlm", "rules")
                  else "vla_verdict_")
        self.drop_name = prefix + self.task_id
        self.plan_path = str(Path(self.temp.name) / "plan.json")
        plan.create(self.plan_path, task="demo",
                    instructions=["a", "b", "c"], has_motion=True)
        self.saved_active = dict(server._active)
        self.addCleanup(self._restore)
        server._active.clear()
        server._active.update({"task_id": self.task_id,
                                "plan_file": self.plan_path})

    def _restore(self):
        server._active.clear()
        server._active.update(self.saved_active)

    def _snapshot(self, **over):
        base = {
            "active_task_id": self.task_id,
            "active_watcher_type": self.watcher_type,
            "active_human_assist": True,
            "active_enforce_stop": True,
            "active_watcher_states": ["complete", "error", "mistake"],
            "active_confirm_n": 1,
            "active_plan": {"active": 1, "total": 3},
        }
        base.update(over)
        return base

    def _drop_path(self):
        return str(Path(self.temp.name) / self.drop_name)

    def _drop_write_spy(self):
        """spy 磁盘写入计数（只统计 drop 路径的写）；返回 (writes, do_patch)。"""
        drop_path = self._drop_path()
        real_write = json_store.write_json
        writes = []

        def _spy(path, obj):
            if str(path) == drop_path:
                writes.append(dict(obj))
            return real_write(path, obj)

        return writes, mock.patch.object(json_store, "write_json",
                                         side_effect=_spy), drop_path


class AssistAtomicityTest(_JudgmentCase):
    watcher_type = "vlm"
    task_id = "t-atomic-assist"

    def _ctx(self, confirm_n=1):
        return (
            mock.patch.object(server, "_SENTINEL_TMP", self.temp.name),
            mock.patch.object(
                server, "_snapshot",
                side_effect=lambda: self._snapshot(active_confirm_n=confirm_n)),
            mock.patch.object(server, "_runtime_sync_legacy_human",
                              return_value={}),
            mock.patch.object(server, "_set_human_interaction_state"),
            mock.patch.object(server, "_pause_release_owner"),
        )

    def test_confirmed_complete_writes_drop_exactly_once(self):
        p1, p2, p3, p4, p5 = self._ctx()
        with p1, p2, p3, p4, p5:
            writes, spy, drop_path = self._drop_write_spy()
            with spy:
                payload, code = server._human_assist_payload(
                    "complete", "", step=None)
            self.assertEqual(code, 200, payload)
            self.assertTrue(payload["confirmed"], payload)
            # 红线 1：整条判定链（含推进台账）对 drop 文件只有最终一次写。
            self.assertEqual(len(writes), 1,
                             f"drop 应只有一次最终写入，实际 {len(writes)} 次")
            drop = json.loads(Path(drop_path).read_text(encoding="utf-8"))
            self.assertTrue(drop["confirmed"])
            self.assertEqual(drop["advance"]["next_id"], 2)
            self.assertIn("advance_at_unix_ms", drop)
            self.assertEqual(plan.load(self.plan_path)["active"], 2)

    def test_duplicate_click_guard_rejects_400ms_window(self):
        p1, p2, p3, p4, p5 = self._ctx()
        with p1, p2, p3, p4, p5:
            payload, code = server._human_assist_payload(
                "complete", "", step=None)
            self.assertEqual(code, 200, payload)
            self.assertEqual(plan.load(self.plan_path)["active"], 2)
            dup, dup_code = server._human_assist_payload(
                "complete", "", step=None)
            self.assertEqual(dup_code, 409, dup)
            self.assertTrue(dup["duplicate_confirmed"])
            self.assertEqual(plan.load(self.plan_path)["active"], 2,
                             "拒墙内点击绝不推进计划")

    def test_need2_triple_click_advances_exactly_one_step(self):
        p1, p2, p3, p4, p5 = self._ctx(confirm_n=2)
        with p1, p2, p3, p4, p5:
            codes = []
            for _i in range(3):
                payload, code = server._human_assist_payload(
                    "complete", "", step=None)
                codes.append(code)
            # 三击（双击其中一次在确认后再来一击）：计划只允许推进一步——
            # 第三击被 400ms 拒墙或落 next-step streak 首击，绝不双进。
            self.assertEqual(plan.load(self.plan_path)["active"], 2,
                             f"三击只能推进一步（codes={codes}）")


class RulesAssistAtomicityTest(_JudgmentCase):
    """规则判定头 + 人工辅助（用户定调放宽）：与 Link 同一条原子链。

    规则是自动判定头的一档：`_human_assist_payload` 受理 rules（开过
    human_assist 的 run）、confirmed complete 同样锁内同步推进（advance
    台账随 drop 一次落盘）；判定状态能力上限 = 全三态（2026-10），未圈选
    的 error 点击按 watcher_states 圈选口径 409。"""

    watcher_type = "rules"
    task_id = "t-atomic-rules-assist"

    def _ctx(self, confirm_n=1):
        return (
            mock.patch.object(server, "_SENTINEL_TMP", self.temp.name),
            mock.patch.object(
                server, "_snapshot",
                side_effect=lambda: self._snapshot(
                    active_confirm_n=confirm_n,
                    active_watcher_states=["complete"])),
            mock.patch.object(server, "_runtime_sync_legacy_human",
                              return_value={}),
            mock.patch.object(server, "_set_human_interaction_state"),
            mock.patch.object(server, "_pause_release_owner"),
        )

    def test_confirmed_complete_writes_drop_exactly_once(self):
        p1, p2, p3, p4, p5 = self._ctx()
        with p1, p2, p3, p4, p5:
            writes, spy, drop_path = self._drop_write_spy()
            with spy:
                payload, code = server._human_assist_payload(
                    "complete", "", step=None)
            self.assertEqual(code, 200, payload)
            self.assertTrue(payload["confirmed"], payload)
            # 红线 1 同 Link：drop 只有一次最终写入，advance 台账随之落盘。
            self.assertEqual(len(writes), 1,
                             f"drop 应只有一次最终写入，实际 {len(writes)} 次")
            drop = json.loads(Path(drop_path).read_text(encoding="utf-8"))
            self.assertTrue(drop["confirmed"])
            self.assertEqual(drop["advance"]["next_id"], 2)
            self.assertEqual(plan.load(self.plan_path)["active"], 2)
            # 双击幂等护堤同门（400ms 拒墙，计划不二进）。
            dup, dup_code = server._human_assist_payload(
                "complete", "", step=None)
            self.assertEqual(dup_code, 409, dup)
            self.assertTrue(dup["duplicate_confirmed"])
            self.assertEqual(plan.load(self.plan_path)["active"], 2)

    def test_error_click_409_state_not_enabled(self):
        # 本 run 圈选只有 complete（watcher_states=["complete"]）：error 点击
        # 按圈选口径 409 教学（人侧覆盖面 = 能力上限 ∩ 本次圈选）。
        p1, p2, p3, p4, p5 = self._ctx()
        with p1, p2, p3, p4, p5:
            payload, code = server._human_assist_payload(
                "error", "抓空了", step=None)
            self.assertEqual(code, 409, payload)
            self.assertIn("未启用", payload["error"])

    def test_assist_gate_requires_run_flag(self):
        # 受理门与 vlm 同款：本 run 没开 human_assist → 409（快照沿用
        # _JudgmentCase 默认 active_human_assist=True，这里显式关掉）。
        p1, p2, p3, p4, p5 = self._ctx()
        with p1, mock.patch.object(
                server, "_snapshot",
                side_effect=lambda: self._snapshot(
                    active_watcher_states=["complete"],
                    active_human_assist=False)), p3, p4, p5:
            payload, code = server._human_assist_payload(
                "complete", "", step=None)
            self.assertEqual(code, 409, payload)
            self.assertIn("未开启人工辅助", payload["error"])


class VerdictAtomicityTest(_JudgmentCase):
    watcher_type = "human"
    task_id = "t-atomic-verdict"

    def test_verdict_single_write_and_duplicate_guard(self):
        with mock.patch.object(server, "_SENTINEL_TMP", self.temp.name), \
             mock.patch.object(server, "_snapshot",
                               side_effect=self._snapshot), \
             mock.patch.object(server, "_runtime_sync_legacy_human",
                               return_value={}), \
             mock.patch.object(server, "_set_human_interaction_state"), \
             mock.patch.object(server, "_pause_release_owner"):
            writes, spy, drop_path = self._drop_write_spy()
            with spy:
                payload, code = server._verdict_payload("complete", "",
                                                        step=None)
            self.assertEqual(code, 200, payload)
            self.assertTrue(payload["confirmed"], payload)
            self.assertEqual(1, len(writes),
                             (f"verdict drop 应只有一次最终写入，"
                              f"实际 {len(writes)} 次"))
            drop = json.loads(Path(drop_path).read_text(encoding="utf-8"))
            self.assertTrue(drop["confirmed"])
            self.assertEqual(drop["advance"]["next_id"], 2)
            self.assertEqual(plan.load(self.plan_path)["active"], 2)
            dup, dup_code = server._verdict_payload("complete", "", step=None)
            self.assertEqual(dup_code, 409, dup)
            self.assertTrue(dup["duplicate_confirmed"])
            self.assertEqual(plan.load(self.plan_path)["active"], 2)


class DuplicateGuardUnitTest(unittest.TestCase):
    """_duplicate_confirmed_guard 纯函数读数（时间轴可控）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "drop.json")

    def _write(self, obj):
        Path(self.path).write_text(json.dumps(obj), encoding="utf-8")

    def test_400ms_window_boundaries(self):
        self._write({"action": "complete", "advance_at_unix_ms": 1000})
        # 窗口内：拦（手柄双击 80~300ms 落此）。
        self.assertTrue(human_judge._duplicate_confirmed_guard(
            self.path, "complete", now_ms=1000), "same-ms clicks also guarded")
        self.assertTrue(human_judge._duplicate_confirmed_guard(
            self.path, "complete", now_ms=1100))
        self.assertTrue(human_judge._duplicate_confirmed_guard(
            self.path, "complete", now_ms=1399))
        # 越过窗口：放行（下一条指令的合法新判定）。
        self.assertFalse(human_judge._duplicate_confirmed_guard(
            self.path, "complete", now_ms=1401))
        # 换向（error）不受 complete 的推进账拦。
        self.assertFalse(human_judge._duplicate_confirmed_guard(
            self.path, "error", now_ms=1100))

    def test_next_step_stamp_exempts_legitimate_new_judgment(self):
        # 带新步戳（= 上笔推进 next_id）的连击是合法新判定——反应 UI 翻页按新步。
        self._write({"action": "complete", "advance_at_unix_ms": 1000,
                     "advance": {"completed_id": 1, "next_id": 2}})
        self.assertFalse(human_judge._duplicate_confirmed_guard(
            self.path, "complete", step=2, now_ms=1100))
        # 步戳不是 next_id 的同 action 连击：在窗内照拦（双击其首落点）。
        self.assertTrue(human_judge._duplicate_confirmed_guard(
            self.path, "complete", step=1, now_ms=1100))

    def test_no_ledger_no_block(self):
        # 无台账 drop（stale/candidate/终局确认）：不拦。
        self._write({"action": "complete", "confirmed": True,
                     "advance": None})
        self.assertFalse(human_judge._duplicate_confirmed_guard(
            self.path, "complete", now_ms=2000))


if __name__ == "__main__":
    unittest.main()
