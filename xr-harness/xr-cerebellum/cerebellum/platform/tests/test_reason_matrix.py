"""「覆盖理由必填」矩阵统一（四行：完成/失败/纠偏/接管）的契约测试。

Run:  python3 -m unittest tests.test_reason_matrix -v   (from cerebellum/platform/)

红线：
- 缺省只有纠偏必填（takeover/error/complete 缺省 false、correction 缺省 true）；
  缺键快照按矩阵缺省解析，不再有「error 缺键按旧 True 兼容」的行为分叉；
- 纠偏关（correction_reason_required=false）= mistake 确认后不进 pending——
  apply_assist_action 立即提交空指令纠偏：correction_pending() 翻 False、
  _verdict_payload 不再 409、prompt 不出 TEMPORARY CORRECTION 块（无绕行、
  继续判定原步）；HTTP correction 空文本放行（200）而非 400；
- 纠偏开（缺省）= 空 correction 400 拒绝、mistake 确认照旧进 pending 弹窗；
- settings 的 correction_reason_required 并入 /run effective 请求（显式值赢）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT.parent / "motion"))  # motion_pb2（server 依赖）

import human_assist  # noqa: E402
import human_interaction  # noqa: E402
import plan as plan_mod  # noqa: E402
import run_request  # noqa: E402

# server / watcher 延迟导入（同 test_asr_relay 的说明）：discovery 扫描阶段
# 不占 sys.modules。
server = None
watcher_mod = None
json_store = None


def setUpModule():
    global server, watcher_mod, json_store
    import server as _server  # noqa: WPS433
    import watcher as _watcher  # noqa: WPS433
    import data_sources.json_store as _json_store  # noqa: WPS433
    server = _server
    watcher_mod = _watcher
    json_store = _json_store


def _fake_vla_backends():
    return {"default": "sim", "by_id": {"sim": {}, "pi0": {}},
            "options": [{"id": "sim"}, {"id": "pi0"}]}


BASE_REQ = {
    "instruction": "把香蕉放进碗里",
    "vlm_base_url": "http://vlm.local:8000",
    "vlm_model": "kimi-vlm",
    "monitor_vlm_base_url": "http://monitor.local:8000",
    "monitor_vlm_model": "monitor-vlm",
}


class ReasonMatrixDefaultsTest(unittest.TestCase):
    """reason_required 的矩阵缺省与读法（active_ 前缀 > 裸 settings 键 > 缺省）。"""

    def test_matrix_defaults(self):
        for category, expected in (
                ("takeover", False), ("error", False),
                ("complete", False), ("correction", True)):
            self.assertEqual(
                human_interaction.reason_required({}, category), expected,
                f"{category} 缺省必须按矩阵（REASON_DEFAULTS）")

    def test_unknown_category_is_false(self):
        self.assertFalse(human_interaction.reason_required({}, "bogus"))

    def test_active_key_wins(self):
        snap = {"active_error_reason_required": True,
                "error_reason_required": False}
        self.assertTrue(human_interaction.reason_required(snap, "error"))

    def test_raw_settings_key_fallback(self):
        self.assertTrue(human_interaction.reason_required(
            {"error_reason_required": True}, "error"))

    def test_legacy_missing_key_is_matrix_default(self):
        # 旧快照没有这些键：按矩阵缺省（error=False），消灭 legacy True 分叉。
        self.assertFalse(human_interaction.reason_required(
            {"active_task_id": "t"}, "error"))
        self.assertTrue(human_interaction.reason_required(
            {"active_task_id": "t"}, "correction"))

    def test_non_bool_values_fall_through_to_default(self):
        snap = {"active_takeover_reason_required": None,
                "takeover_reason_required": "yes"}
        self.assertFalse(human_interaction.reason_required(snap, "takeover"))


class ReasonMatrixRunRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        patcher = mock.patch.object(
            run_request, "GROUPS_ROOT", str(Path(self.tmpdir.name) / "_groups"))
        patcher.start()
        self.addCleanup(patcher.stop)
        backend_patcher = mock.patch.object(
            run_request, "_vla_backends", _fake_vla_backends)
        backend_patcher.start()
        self.addCleanup(backend_patcher.stop)

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_correction_defaults_true(self):
        spec = self._parse(BASE_REQ)
        self.assertNotIsInstance(spec, run_request.RequestError)
        self.assertTrue(spec.correction_reason_required,
                        "纠偏是矩阵唯一缺省必填的行")

    def test_correction_explicit_false_wins(self):
        spec = self._parse({**BASE_REQ, "correction_reason_required": False})
        self.assertFalse(spec.correction_reason_required)

    def test_correction_settings_merge(self):
        spec = self._parse(BASE_REQ, {"correction_reason_required": False})
        self.assertFalse(spec.correction_reason_required,
                         "系统设置保存的默认必须并入 effective 请求")

    def test_correction_non_bool_rejected(self):
        err = self._parse({**BASE_REQ, "correction_reason_required": "yes"})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)


class ReasonMatrixAssistFlowTest(unittest.TestCase):
    """空纠偏全链路：mistake 确认 → 立即空提交 → 不 pending、不卡判定。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plan_path = str(Path(self.tmp.name) / "plan.json")
        self.plan = {
            "task": "把香蕉放进碗里",
            "active": 1,
            "steps": [
                {"id": 1, "instruction": "拿起香蕉", "status": "active",
                 "corrections": 0},
                {"id": 2, "instruction": "放进碗里", "status": "pending",
                 "corrections": 0},
            ],
            "correction": None,
        }

    def _apply(self, drop):
        events = []
        filled = {}

        def inject_pending(reason):
            return plan_mod.inject_pending_correction(
                self.plan_path, self.plan, reason)

        def commit_correction(note):
            filled["note"] = note
            return plan_mod.fill_correction(self.plan_path, self.plan, note)

        ctx = human_assist.AssistCtx(
            need=1, enforce_stop=True, seq=7,
            set_hold=lambda: events.append("hold"),
            clear_hold=lambda: events.append("clear_hold"),
            finish_correction=lambda seq, reason, drop_episode=None: False,
            try_advance=lambda seq, reason: False,
            inject_pending=inject_pending,
            commit_correction=commit_correction,
            clear_correction=lambda: None,
            stop_run=lambda: events.append("stop"),
            reason_complete="人工辅助确认完成", reason_error="人工辅助确认失败")
        return human_assist.apply_assist_action(drop, ctx), events, filled

    def test_read_assist_parses_correction_required(self):
        drop_path = str(Path(self.tmp.name) / "assist.json")
        with open(drop_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "mistake", "note": "歪了", "at": 1.0,
                       "confirmed": True}, fh)
        drop = human_assist.read_assist(drop_path)
        self.assertTrue(drop["correction_required"],
                        "旧 drop 缺键按 true（历史语义：mistake 后必弹窗）")
        with open(drop_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "mistake", "note": "歪了", "at": 2.0,
                       "confirmed": True, "correction_required": False}, fh)
        drop = human_assist.read_assist(drop_path)
        self.assertFalse(drop["correction_required"])

    def test_takeover_source_stamps_triggered_by_on_all_events(self):
        # 接管等效判定底稿（事故 run-6afee5c1a4bf：接管确认点在回看里被当成
        # 「人工 mistake」）：source=takeover 的 drop 产生的全部事件挂
        # triggered_by=takeover，回放/日志据此标「接管触发」可分辨真人按键。
        result, events, _ = self._apply({
            "action": "mistake", "note": "接管触发", "at": 1.0,
            "source": "takeover", "confirmed": True, "streak": 1, "need": 1,
            "pending_reason": False, "step": 1, "correction_episode": 1,
            "correction_required": False})
        self.assertTrue(result.events, "等效 mistake 必须产事件")
        for event in result.events:
            self.assertEqual(event.get("triggered_by"), "takeover",
                             f"{event.get('phase')} 缺接管底稿")
        # 真人按键（button/缺省）与旧 drop：绝不挂 takeover 底稿。
        result2, _, _ = self._apply({
            "action": "mistake", "note": "歪了", "at": 2.0, "source": "button",
            "confirmed": True, "streak": 1, "need": 1,
            "pending_reason": False, "step": 1, "correction_episode": 1,
            "correction_required": False})
        for event in result2.events:
            self.assertNotIn("triggered_by", event)

    def test_read_assist_defaults_source_to_button(self):
        drop_path = str(Path(self.tmp.name) / "assist_src.json")
        with open(drop_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "mistake", "note": "歪了", "at": 1.0,
                       "confirmed": True}, fh)
        self.assertEqual(human_assist.read_assist(drop_path)["source"], "button")

    def test_not_required_mistake_commits_empty_immediately(self):
        result, events, filled = self._apply({
            "action": "mistake", "note": "歪了", "at": 1.0, "source": "button",
            "confirmed": True, "streak": 1, "need": 1,
            "pending_reason": False, "step": 1, "correction_episode": 1,
            "correction_required": False})
        self.assertEqual(filled.get("note"), "", "必须立即提交空指令纠偏")
        self.assertIsNone(result.verdict, "空纠偏不终局，run 继续")
        self.assertIn("clear_hold", events, "不弹窗路径不得留 hold")
        corr = self.plan["correction"]
        self.assertEqual(corr["instruction"], "")
        self.assertFalse(corr["pending"])
        self.assertTrue(corr["empty"], "空提交要打 empty 标记")
        self.assertFalse(plan_mod.correction_pending(self.plan),
                         "显式提交过的空纠偏不算等待")
        # 事件流：start 后紧跟空指令 apply（回放里能看到「空指令照发」）。
        phases = [e["phase"] for e in result.events]
        self.assertIn("watcher_correction_start", phases)
        self.assertIn("watcher_correction_apply", phases)
        apply_event = next(e for e in result.events
                           if e["phase"] == "watcher_correction_apply")
        self.assertEqual(apply_event["instruction"], "")
        # 步内护栏：episode 计数已在注入时花掉，不得回滚。
        self.assertEqual(self.plan["steps"][0]["corrections"], 1)

    def test_required_mistake_keeps_pending_flow(self):
        result, events, filled = self._apply({
            "action": "mistake", "note": "歪了", "at": 1.0, "source": "button",
            "confirmed": True, "streak": 1, "need": 1,
            "pending_reason": False, "step": 1, "correction_episode": 1,
            "correction_required": True})
        self.assertNotIn("note", filled, "必填开：必须等弹窗指令，不自动提交")
        self.assertTrue(plan_mod.correction_pending(self.plan),
                        "必填开：overlay 照旧 pending 等指令")
        self.assertIn("hold", events)

    def test_empty_instruction_falls_back_to_base_step(self):
        # 下发面安全性：空 overlay 指令回落活动步（绝不把 "" 发给 VLA）。
        plan_mod.inject_pending_correction(self.plan_path, self.plan, "歪了")
        plan_mod.fill_correction(self.plan_path, self.plan, "")
        current, mode = plan_mod.current_instruction(self.plan)
        self.assertEqual(current, "拿起香蕉")
        judged = plan_mod.effective_judged_instruction(self.plan)
        self.assertEqual(judged, "拿起香蕉")

    def test_link_inject_still_counts_as_pending(self):
        # Link 注入的 overlay 没有 pending 键（None）：空指令仍算等待（行为保持）。
        plan_mod.inject_correction(self.plan_path, self.plan, "", "guard", 3)
        self.assertTrue(plan_mod.correction_pending(self.plan))


class ReasonMatrixServerGatesTest(unittest.TestCase):
    """HTTP 门：/human/assist 的 correction 空文本按矩阵开关放行或 400；
    _verdict_payload 对已提交空纠偏不再 409。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._root = mock.patch.object(server, "_SENTINEL_TMP", self.tmp.name)
        self._root.start()
        self.addCleanup(self._root.stop)
        self.task_id = "t-matrix-test"
        self.assist_path = os.path.join(
            self.tmp.name, f"vla_human_assist_{self.task_id}")
        self.verdict_path = os.path.join(
            self.tmp.name, f"vla_verdict_{self.task_id}")
        with server._human_interaction_lock:
            self._interaction_saved = dict(server._human_interaction_state)
        self.addCleanup(self._restore_interaction)

    def _restore_interaction(self):
        with server._human_interaction_lock:
            server._human_interaction_state.clear()
            server._human_interaction_state.update(self._interaction_saved)

    def _snap(self, **over):
        base = {
            "active_task_id": self.task_id,
            "active_watcher_type": "human",
            "active_confirm_n": 1,
            "active_enforce_stop": True,
            "active_plan": {"active": 1, "total": 2, "correction": {
                "instruction": "", "pending": False, "empty": True,
                "step": 1, "episode": 1}},
        }
        base.update(over)
        return base

    def test_empty_correction_rejected_when_required(self):
        with mock.patch.object(server, "_snapshot",
                               return_value=self._snap()), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._human_assist_payload("correction", "")
        self.assertEqual(code, 400, payload)
        self.assertIn("说明", payload["error"])

    def test_empty_correction_allowed_when_not_required(self):
        snap = self._snap(active_correction_reason_required=False)
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._human_assist_payload("correction", "")
        self.assertEqual(code, 200, payload)
        with open(self.assist_path, encoding="utf-8") as fh:
            drop = json.load(fh)
        self.assertEqual(drop["action"], "correction")
        self.assertEqual(drop["note"], "", "空指令照发：drop 落空 note")

    def test_committed_empty_overlay_no_longer_blocks_verdict(self):
        # 矩阵关路径下 mistake 已空提交（pending=False 的空 overlay）：判定回原步
        # 继续，不再 409 死锁。
        real_exists = os.path.exists
        tmp_dir = self.tmp.name

        def fake_exists(path):
            if isinstance(path, str) and path.startswith(tmp_dir):
                return real_exists(path)
            return False

        with mock.patch.object(server, "_snapshot",
                               return_value=self._snap()), \
             mock.patch.object(server, "_motion_safe_stop",
                               return_value={"ok": True}), \
             mock.patch.object(json_store, "write_json", lambda *a, **k: None), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=fake_exists), \
             mock.patch("builtins.open", mock.mock_open(read_data="")):
            payload, code = server._verdict_payload("error", "没抓住")
        self.assertEqual(code, 200, payload)

    def test_pending_overlay_still_blocks_verdict(self):
        # 仍 pending 的空 overlay（必填开、等输入）照旧 409——防绕过弹窗直接判定。
        snap = self._snap(active_plan={"active": 1, "total": 2, "correction": {
            "instruction": "", "pending": True, "step": 1, "episode": 1}})
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._verdict_payload("error", "没抓住")
        self.assertEqual(code, 409, payload)

    def test_prompt_status_empty_for_committed_empty_overlay(self):
        # prompt 侧安全：空 overlay 不出 TEMPORARY CORRECTION 块（无绕行）。
        plan = {
            "task": "把香蕉放进碗里", "active": 1,
            "steps": [{"id": 1, "instruction": "拿起香蕉", "status": "active",
                       "corrections": 1}],
            "correction": {"instruction": "", "pending": False, "empty": True,
                           "step": 1, "episode": 1, "reason": "歪了"},
        }
        bare = object.__new__(watcher_mod.Watcher)  # 官方裸夹具路径
        bare._plan = plan
        status = bare._plan_prompt_status()
        self.assertNotIn("TEMPORARY CORRECTION", status)
        self.assertEqual(status.strip(), "")


class AssistDivertTakeoverTest(unittest.TestCase):
    """失败转接管的人工辅助分流（骨架层）：Link/Guard 注入 divert_error 时，
    确认 error 不停机转接管；人工头不注入（None）→ 行为逐字节不变。"""

    def _apply(self, drop, divert):
        events = []

        ctx = human_assist.AssistCtx(
            need=1, enforce_stop=True, seq=7,
            set_hold=lambda: events.append("hold"),
            clear_hold=lambda: events.append("clear_hold"),
            finish_correction=lambda seq, reason, drop_episode=None: False,
            try_advance=lambda seq, reason: False,
            inject_pending=lambda reason: None,
            commit_correction=lambda note: None,
            clear_correction=lambda: None,
            stop_run=lambda: events.append("stop"),
            divert_error=divert,
            reason_complete="人工辅助确认完成", reason_error="人工辅助确认失败")
        return human_assist.apply_assist_action(drop, ctx), events

    def _confirmed_error(self, note="没看见香蕉"):
        return {"action": "error", "note": note, "at": 1.0, "source": "button",
                "confirmed": True, "streak": 1, "need": 1,
                "pending_reason": False, "step": 1, "correction_episode": None}

    def test_divert_true_no_stop_and_takeover_event(self):
        calls = []

        def divert(reason):
            calls.append(reason)
            return True

        result, events = self._apply(self._confirmed_error(), divert)
        self.assertEqual(calls, ["没看见香蕉"], "分流回调拿到本次理由")
        self.assertNotIn("stop", events, "转接管不得落停止哨兵")
        self.assertIn("clear_hold", events,
                      "run 继续则悬停必解（否则接管结束回模型后永久冻结）")
        self.assertIsNone(result.verdict, "分流不终局：run 与判定继续")
        self.assertTrue(result.reset_votes, "人工收口清模型投票道")
        stops = [e for e in result.events if e["phase"] == "watcher_stop"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["state"], "error")
        self.assertFalse(stops[0]["enforced"])
        self.assertTrue(stops[0]["takeover"])
        self.assertEqual(stops[0]["judge"], "human_assist")

    def test_divert_false_falls_through_to_terminal_stop(self):
        result, events = self._apply(
            self._confirmed_error(), lambda reason: False)
        self.assertIn("stop", events, "分流拒绝（如已在接管相位）→ 照常停机")
        self.assertEqual(result.verdict, ("error", "没看见香蕉"))

    def test_no_divert_callback_is_unchanged_terminal_stop(self):
        # 人工头（单独选人工）不注入 divert_error：确认 error 照旧终局停机。
        result, events = self._apply(self._confirmed_error(), None)
        self.assertIn("stop", events)
        self.assertEqual(result.verdict, ("error", "没看见香蕉"))
        stops = [e for e in result.events if e["phase"] == "watcher_stop"]
        self.assertNotIn("takeover", stops[0])

    def test_complete_never_diverts(self):
        divert = mock.Mock(return_value=True)
        result, events = self._apply(
            {**self._confirmed_error(), "action": "complete", "note": ""}, divert)
        divert.assert_not_called()
        self.assertIn("stop", events)
        self.assertIsNotNone(result.verdict)


if __name__ == "__main__":
    unittest.main()


class StaleCorrectionTargetGateTest(unittest.TestCase):
    """陈票门（事故 run-212953592991）：drop 判的纠偏 episode 已被先行收口时，
    该次确认必须幂等丢弃——绝不落进推进/终局的去处，连击/投票道清零。"""

    def _apply_complete(self, drop_ep, finish_result=False):
        side = []
        captured = {}

        def finish(seq, reason, drop_episode=None):
            captured["drop_episode"] = drop_episode
            return finish_result

        ctx = human_assist.AssistCtx(
            need=2, enforce_stop=True, seq=7,
            set_hold=lambda: None, clear_hold=lambda: None,
            finish_correction=finish,
            try_advance=lambda seq, reason: side.append("advance") or True,
            inject_pending=lambda reason: None,
            commit_correction=lambda note: None,
            clear_correction=lambda: None,
            stop_run=lambda: side.append("stop"),
            reason_complete="人工辅助确认完成", reason_error="人工辅助确认失败")
        result = human_assist.apply_assist_action({
            "action": "complete", "note": "", "at": 1.0, "source": "button",
            "confirmed": True, "streak": 2, "need": 2,
            "pending_reason": False, "step": 7,
            "correction_episode": drop_ep}, ctx)
        return result, side, captured, ctx

    def test_stale_target_is_discarded_without_advance_or_terminal(self):
        result, side, captured, ctx = self._apply_complete(1, finish_result=False)
        self.assertEqual(captured["drop_episode"], 1,
                         "陈票门的 episode 必须透传给收口回调比对")
        self.assertEqual(side, [], "陈票绝不推进、绝不终局")
        self.assertIsNone(result.verdict, "陈票无终局")
        self.assertTrue(result.reset_streak, "陈票后连击清零（原步从 1/N 重判）")
        self.assertTrue(result.reset_votes, "陈票后投票道清零")
        stale = [e for e in result.events if e["phase"] == "watcher_stale_target"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["correction_episode"], 1)

    def test_matching_target_still_resolves_normally(self):
        result, side, captured, _ = self._apply_complete(1, finish_result=True)
        self.assertEqual(captured["drop_episode"], 1)
        self.assertEqual(side, [], "收口纠偏不得推进子步")
        self.assertIsNone(result.verdict)
        self.assertTrue(result.reset_streak)

    def test_base_target_without_overlay_keeps_old_semantics(self):
        # drop 目标是基础子步（无 episode 章）且确实无 overlay：照旧走
        # 推进/终局去处（本夹具 try_advance=True → 推进路径）。
        result, side, captured, _ = self._apply_complete(None, finish_result=False)
        self.assertIsNone(captured["drop_episode"])
        self.assertEqual(side, ["advance"], "基础步目标照旧推进")
        self.assertIsNone(result.verdict)
        stale = [e for e in result.events if e.get("phase") == "watcher_stale_target"]
        self.assertEqual(stale, [], "无 episode 章不得误进陈票门")


class AdvancePendingSafetyTest(unittest.TestCase):
    """非最后一步推进竞态不得被误判为整任务终局。"""

    def test_pending_advance_keeps_run_alive(self):
        side = []
        ctx = human_assist.AssistCtx(
            need=1, enforce_stop=True, seq=11,
            set_hold=lambda: None, clear_hold=lambda: None,
            finish_correction=lambda seq, reason, drop_episode=None: False,
            try_advance=lambda seq, reason: human_assist.ADVANCE_PENDING,
            inject_pending=lambda reason: None,
            commit_correction=lambda note: None,
            clear_correction=lambda: None,
            stop_run=lambda: side.append("stop"),
            reason_complete="人工辅助确认完成", reason_error="人工辅助确认失败")
        result = human_assist.apply_assist_action({
            "action": "complete", "note": "人工确认", "at": 1.0,
            "source": "button", "confirmed": True, "streak": 1, "need": 1,
            "pending_reason": False, "step": 2,
            "correction_episode": None}, ctx)
        self.assertIsNone(result.verdict)
        self.assertEqual(side, [], "推进竞态不得触发 stop_run")
        self.assertTrue(result.reset_streak)
        self.assertTrue(result.reset_votes)
        pending = [e for e in result.events
                   if e.get("phase") == "watcher_step_advance_pending"]
        self.assertEqual(len(pending), 1)


class StampedCorrectionEpisodeServerGateTest(unittest.TestCase):
    """前端随点击盖章的纠偏 episode 与权威读数比对（TOCTOU 护栏）：
    对不上 = 409 stale_correction 幂等丢弃（不记账、不落 drop）；对上照常。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._root = mock.patch.object(server, "_SENTINEL_TMP", self.tmp.name)
        self._root.start()
        self.addCleanup(self._root.stop)
        self.task_id = "t-stamp-test"
        self.assist_path = os.path.join(
            self.tmp.name, f"vla_human_assist_{self.task_id}")
        self.verdict_path = os.path.join(
            self.tmp.name, f"vla_verdict_{self.task_id}")
        with server._human_interaction_lock:
            self._interaction_saved = dict(server._human_interaction_state)
        self.addCleanup(self._restore_interaction)

    def _restore_interaction(self):
        with server._human_interaction_lock:
            server._human_interaction_state.clear()
            server._human_interaction_state.update(self._interaction_saved)

    def _snap(self, **over):
        base = {
            "active_task_id": self.task_id,
            "active_watcher_type": "human",
            "active_confirm_n": 1,
            "active_enforce_stop": True,
            "active_plan": {"active": 1, "total": 2, "correction": {
                "instruction": "把苹果放回桌上", "pending": False,
                "step": 1, "episode": 1}},
        }
        base.update(over)
        return base

    def test_assist_stale_episode_is_dropped(self):
        # overlay 已先行收口（权威读数 correction=None）——盖章 #1 的点击 409。
        snap = self._snap(active_plan={"active": 1, "total": 2, "correction": None})
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._human_assist_payload(
                "complete", "", target_correction_episode=1)
        self.assertEqual(code, 409, payload)
        self.assertTrue(payload["stale_correction"])
        self.assertFalse(os.path.exists(self.assist_path),
                         "stale 点击绝不落 drop（记账 = 把 complete 错位记回原步）")

    def test_assist_episode_mismatch_is_dropped(self):
        # overlay 已换药成 #2，点击章还是 #1 —— 同样 409，绝不碰当前 overlay。
        snap = self._snap(active_plan={"active": 1, "total": 2, "correction": {
            "instruction": "把杯子放回桌上", "pending": False,
            "step": 1, "episode": 2}})
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._human_assist_payload(
                "complete", "", target_correction_episode=1)
        self.assertEqual(code, 409, payload)
        self.assertTrue(payload["stale_correction"])
        self.assertFalse(os.path.exists(self.assist_path))

    def test_assist_matching_episode_proceeds(self):
        with mock.patch.object(server, "_snapshot",
                               return_value=self._snap()), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._human_assist_payload(
                "complete", "", target_correction_episode=1)
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["confirmed"])
        with open(self.assist_path, encoding="utf-8") as fh:
            drop = json.load(fh)
        self.assertEqual(drop["correction_episode"], 1,
                         "落 drop 的目标章必须是权威读数")
        self.assertEqual(drop["action"], "complete")

    def test_verdict_stale_episode_is_dropped(self):
        snap = self._snap(active_plan={"active": 1, "total": 2, "correction": None})
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._verdict_payload(
                "complete", "", want_correction_episode=1)
        self.assertEqual(code, 409, payload)
        self.assertTrue(payload["stale_correction"])
        self.assertFalse(os.path.exists(self.verdict_path))

    def test_verdict_matching_episode_proceeds(self):
        with mock.patch.object(server, "_snapshot",
                               return_value=self._snap()), \
             mock.patch.object(server.os.path, "exists", return_value=False):
            payload, code = server._verdict_payload(
                "complete", "", want_correction_episode=1)
        self.assertEqual(code, 200, payload)
        with open(self.verdict_path, encoding="utf-8") as fh:
            drop = json.load(fh)
        self.assertEqual(drop["correction_episode"], 1)
