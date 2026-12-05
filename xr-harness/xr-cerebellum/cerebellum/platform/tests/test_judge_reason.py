# /// <reference path="../watcher.py" />
"""判定理由（reason）的必填契约。

历史缺口（186 份录制 watcher.log / 6470 条 watcher_judge 行实测）：
  - 23 条空理由——模型漏 `reason` 字段时旧代码直接写空串，那一行事后无法复盘；
  - 583 条长度正好 160，即在句中被腰斩且不带省略标记。

本文件钉住修复后的行为：理由永非空、占位符当没给、截断可见。
2026-09 用户定调：理由只留这一列文本，不再有 reason_source / reason_truncated
这类额外字段——来源区分靠措辞（兜底句自带「模型未给判定理由」）。
"""
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watcher  # noqa: E402
from watcher import judge_reason  # noqa: E402


def _bare_watcher():
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.args = Namespace(
        instruction="把勺子放进碗里", task="", judge_frame_dir="",
        judge_initial_frame=False,
        vlm_base_url="http://x", vlm_model="kimi-k3", vlm_api_key="k",
        judge_timeout=30, robot_address="127.0.0.1:1",
        thinking=True, thinking_judge=None, thinking_mid=None, thinking_long=None,
        capture_hz=5.0,
    )
    w.task = watcher.load_task()
    w.start_time = time.time() - 10
    w._hist_lock = threading.Lock()
    w.history = []
    w.buf_lock = threading.Lock()
    w._initial_snapshot = None
    w._latest_snapshot = None
    w.memory = mock.Mock()
    w.memory.long_term_snapshot.return_value = "(无)"
    w.memory.mid_term_snapshot.return_value = []
    w.mid_terms = []

    class _Vla:
        def prompt_line(self):
            return "VLA loop running"

    w.vla = _Vla()
    return w


def _judge_one(raw, error=None, active_states=None):
    w = _bare_watcher()
    if active_states is not None:
        w.active_states = active_states
    snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
    call = mock.Mock(side_effect=error) if error else mock.Mock(
        return_value=(raw, 0.5, "stop"))
    with mock.patch.object(watcher, "k3_call", call), \
         mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
        return w._judge_one(1, snap, time.time())


class JudgeReasonModuleTests(unittest.TestCase):
    """judge_reason 纯函数层：归一化、兜底、截断。"""

    def test_clean_reason_collapses_whitespace_and_newlines(self):
        # 判定行是 JSONL：理由里混进换行会让行内多行文本在 grep/阅读时不可靠。
        self.assertEqual(judge_reason.clean_reason("  左夹爪\n仍握着\t香蕉  "),
                         "左夹爪 仍握着 香蕉")

    def test_clean_reason_rejects_placeholders(self):
        for filler in ("", "   ", "-", "n/a", "none", "ok", "无", "暂无", "unknown",
                       "ongoing", "进行中", "?"):
            self.assertEqual(judge_reason.clean_reason(filler), "",
                             "%r 应被视为没给理由" % filler)

    def test_clean_reason_keeps_short_real_answers(self):
        for real in ("没有看到盘子", "none visible on the table", "画面太暗，看不清目标"):
            self.assertEqual(judge_reason.clean_reason(real), real)

    def test_clean_reason_rejects_non_strings(self):
        for junk in (None, {"a": 1}, ["x"], ("y",)):
            self.assertEqual(judge_reason.clean_reason(junk), "")

    def test_fallback_names_state_and_only_the_fields_the_model_returned(self):
        text = judge_reason.fallback_reason(
            "ongoing", {"current_held_object": "uncertain",
                        "direct_placement_evidence": False})
        self.assertIn("模型未给判定理由", text)
        self.assertIn("ongoing", text)
        self.assertIn("持物=uncertain", text)
        self.assertIn("落位证据=false", text)
        self.assertNotIn("目标定位", text, "模型没回的字段不该出现在兜底理由里")

    def test_fallback_without_any_structured_field_says_so(self):
        text = judge_reason.fallback_reason("error", {})
        self.assertIn("模型未回任何结构化字段", text)

    def test_japanese_fallback_keeps_the_machine_verdict_and_fields(self):
        reason = judge_reason.compose_reason(
            state="ongoing", fields={"current_held_object": "cup"}, output_locale="ja-JP")
        self.assertIn("判定理由が返されませんでした", reason)
        self.assertIn("把持中の物体=cup", reason)
        self.assertIn("ongoing", reason)

    def test_compose_keeps_the_model_wording(self):
        self.assertEqual(
            judge_reason.compose_reason("CURRENT LEFT WRIST: 夹爪仍握着香蕉", state="ongoing"),
            "CURRENT LEFT WRIST: 夹爪仍握着香蕉")

    def test_compose_backfills_a_missing_reason(self):
        text = judge_reason.compose_reason(
            "", state="ongoing", fields={"current_held_object": "uncertain"})
        self.assertIn("模型未给判定理由", text)

    def test_compose_backfills_a_filler_reason(self):
        self.assertIn("模型未给判定理由",
                      judge_reason.compose_reason("无", state="complete"))

    def test_compose_policy_keeps_both_the_gate_and_the_model_wording(self):
        text = judge_reason.compose_reason(
            "画面不清楚", state="ongoing", policy="纠偏证据不足（画面不清楚），继续观察")
        self.assertIn("纠偏证据不足", text)
        self.assertIn("画面不清楚", text)

    def test_compose_error_reason_says_the_vote_does_not_count(self):
        text = judge_reason.compose_reason(error="TimeoutError")
        self.assertIn("TimeoutError", text)
        self.assertIn("不计票", text)

    def test_truncation_is_marked(self):
        limit = judge_reason.MAX_REASON_CHARS
        text = judge_reason.compose_reason("长" * (limit + 50))
        self.assertEqual(len(text), limit)
        self.assertTrue(text.endswith(judge_reason.TRUNCATION_MARK),
                        "截断必须留省略标记，否则读起来像模型原话就断在这里")

    def test_exactly_at_the_limit_is_not_truncated(self):
        limit = judge_reason.MAX_REASON_CHARS
        text = judge_reason.compose_reason("长" * limit)
        self.assertEqual(len(text), limit)
        self.assertFalse(text.endswith(judge_reason.TRUNCATION_MARK))

    def test_reason_limit_leaves_room_for_evidence(self):
        # 旧上限 160 让 9% 的判定理由在句中被切（实测 p90 已到 155）。
        self.assertGreaterEqual(judge_reason.MAX_REASON_CHARS, 200)

    def test_every_combination_yields_a_non_empty_reason(self):
        cases = [
            dict(raw="", state="ongoing"),
            dict(raw=None, state="complete"),
            dict(raw="   ", state="mistake"),
            dict(raw="none", state="error", fields={"current_held_object": "none"}),
            dict(raw="", state="ongoing", policy="平台改写"),
            dict(error="TimeoutError"),
            dict(error=""),
        ]
        for case in cases:
            self.assertTrue(judge_reason.compose_reason(**case).strip(),
                            "%r 不应产出空理由" % (case,))


class JudgeOneReasonTests(unittest.TestCase):
    """_judge_one 出口：每条判定结果都带非空 reason，且不带额外标签字段。"""

    def test_model_reason_passes_through(self):
        res = _judge_one('{"state":"ongoing","reason":"勺子在桌上，还没放进碗里"}')
        self.assertEqual(res["reason"], "勺子在桌上，还没放进碗里")

    def test_result_carries_no_reason_metadata_fields(self):
        res = _judge_one('{"state":"ongoing","reason":"x"}')
        self.assertNotIn("reason_source", res)
        self.assertNotIn("reason_truncated", res)

    def test_missing_reason_field_is_backfilled(self):
        # 录制日志里 23 条这样的空理由行——当时那一行事后完全无法复盘。
        res = _judge_one('{"state":"ongoing","current_held_object":"uncertain"}')
        self.assertTrue(res["reason"].strip())
        self.assertIn("持物=uncertain", res["reason"])

    def test_filler_reason_is_backfilled(self):
        res = _judge_one('{"state":"ongoing","reason":"无"}')
        self.assertIn("模型未给判定理由", res["reason"])

    def test_reason_with_newlines_is_flattened(self):
        res = _judge_one('{"state":"ongoing","reason":"左夹爪握着\n香蕉"}')
        self.assertNotIn("\n", res["reason"])

    def test_long_reason_is_cut_with_a_marker(self):
        res = _judge_one('{"state":"ongoing","reason":"%s"}' % ("长" * 400))
        self.assertEqual(len(res["reason"]), judge_reason.MAX_REASON_CHARS)
        self.assertTrue(res["reason"].endswith(judge_reason.TRUNCATION_MARK))

    def test_failed_call_reason_is_self_explaining(self):
        res = _judge_one("", error=TimeoutError("judge timeout"))
        self.assertEqual(res["state"], "ongoing")
        self.assertEqual(res["judge_failed"], "TimeoutError")
        self.assertIn("TimeoutError", res["reason"])
        self.assertIn("不计票", res["reason"])

    def test_state_circle_downgrade_names_the_platform_reason(self):
        res = _judge_one('{"state":"error","reason":"目标不可达"}',
                         active_states={"ongoing", "complete"})
        self.assertEqual(res["state"], "ongoing")
        self.assertIn("未启用", res["reason"])
        self.assertIn("目标不可达", res["reason"], "平台改写要把模型原话一起留下")

    def test_circle_reason_without_model_text_stays_readable(self):
        res = _judge_one('{"state":"error"}', active_states={"ongoing", "complete"})
        self.assertNotIn("（）", res["reason"])

    def test_every_judged_state_produces_a_reason(self):
        for raw in ('{"state":"complete"}', '{"state":"error"}',
                    '{"state":"mistake","action_match":false}',
                    '{"state":"ongoing"}', "not json at all"):
            res = _judge_one(raw)
            self.assertTrue(res["reason"].strip(), raw)


class JudgeReasonLogTests(unittest.TestCase):
    """watcher_judge 行的 reason 永远非空——它是对外唯一的解释列。"""

    def _collect(self, results):
        import concurrent.futures
        import tempfile

        w = watcher.Watcher.__new__(watcher.Watcher)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        w.takeover_request_file = None
        w.task = mock.Mock()
        w.task.stop_states = ["complete", "error"]
        w.args = mock.Mock()
        w.args.confirm_n = 2
        w.args.confirm_window = 5
        w.args.enforce_stop = False
        w.args.takeover_on_error = False
        w.args.judge_interval_s = 2.5
        w.args.task_id = "t"
        w._stop_dispatch = threading.Event()
        w._stop_dispatch.set()
        w._boost_tick = threading.Event()
        w._last_boost = 0.0
        w._inflight_lock = threading.Lock()
        w._next_seq = len(results)
        w._inflight = {}
        for i, extra in enumerate(results, 1):
            fut = concurrent.futures.Future()
            fut.set_result({"seq": i, "elapsed": i, "state": extra.get("state", "ongoing"),
                            "reason": extra.get("reason", "r"), "infer_s": 0.1,
                            "finish": "stop", "triggered_ts_unix_ms": None, **extra})
            w._inflight[i] = fut
        w._hist_lock = threading.Lock()
        w.history = []
        w._executor = mock.Mock()
        w._finalize = lambda v, r: None
        events = []
        with mock.patch.object(watcher.core, "log",
                               side_effect=lambda e: events.append(e)):
            w.judge_loop()
        return [e for e in events if e.get("phase") == "watcher_judge"]

    def test_row_reason_is_never_empty(self):
        rows = self._collect([{"state": "ongoing", "reason": "模型未给判定理由；兜底"}])
        self.assertTrue(rows[0]["reason"].strip())

    def test_row_carries_no_reason_metadata_fields(self):
        rows = self._collect([{"state": "ongoing", "reason": "x"}])
        self.assertNotIn("reason_source", rows[0])
        self.assertNotIn("reason_truncated", rows[0])


class LinkJudgeStandardTests(unittest.TestCase):
    """判据 = Link 内置那一套（预设层已取消）：prompt 里必须有必填理由契约。"""

    def test_builtin_prompt_mandates_a_reason(self):
        prompt = watcher.LINK_JUDGE_PROMPT
        self.assertIn('"reason"', prompt)
        rule = [line for line in prompt.splitlines() if line.startswith("reason is the ONLY")]
        self.assertEqual(len(rule), 1, "内置判据缺少 reason 规则行")
        self.assertIn("MANDATORY", rule[0])
        self.assertIn("WHERE you saw it", rule[0])
        self.assertIn("mechanical gripper block", rule[0])

    def test_return_contract_marks_every_field_mandatory(self):
        contract = [line for line in watcher.LINK_JUDGE_PROMPT.splitlines()
                    if "Return only {" in line]
        self.assertEqual(len(contract), 1)
        self.assertIn("reason included", contract[0])

    def test_builtin_prompt_drops_the_preset_era_field(self):
        # 稳健版预设当年多出来的那个字段随预设层一起退场。
        self.assertNotIn("previously_touched_named_objects", watcher.LINK_JUDGE_PROMPT)

    def test_task_definition_is_built_in_and_isolated(self):
        first, second = watcher.load_task(), watcher.load_task()
        self.assertIsNot(first, second, "每次构造都要给新实例（运行期会就地收窄）")
        self.assertEqual(first.name, "link")
        self.assertEqual(first.stop_states, ["complete", "error"])
        self.assertEqual(first.judge_mid_term_limit, 12)

    def test_goal_check_retains_plain_text_memory_as_historical_context(self):
        w = _bare_watcher()
        w.task = watcher.load_task("goal_check")
        w.memory.long_term_snapshot.return_value = "The tray was moved to the front."
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        model = mock.Mock(return_value=('{"state":"ongoing","reason":"The spoon is held."}', .5, "stop"))
        with mock.patch.object(watcher, "k3_call", model), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        prompt = model.call_args.args[3][-1]["text"]
        self.assertIn("LONG_MEMORY_CONTEXT", prompt)
        self.assertIn("The tray was moved to the front.", prompt)
        self.assertIn("以当前画面核实状态", prompt)

    def test_goal_check_uses_shorter_prompt_and_selected_language_on_the_wire(self):
        w = _bare_watcher()
        w.args.output_locale = "en-US"
        w.task = watcher.load_task("goal_check")
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        model = mock.Mock(return_value=('{"state":"ongoing","reason":"The spoon is still held."}', .5, "stop"))
        with mock.patch.object(watcher, "k3_call", model), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            result = w._judge_one(1, snap, time.time())
        text = model.call_args.args[3][-1]["text"]
        self.assertIn("judge the goal", text.lower())
        self.assertIn('"reason"', text)
        self.assertIn("Output language: English (en-US)", text)
        self.assertIn(w.args.instruction, text)
        self.assertLess(len(w.task.judge_prompt), len(watcher.LINK_JUDGE_PROMPT))
        self.assertEqual(result["state"], "ongoing")


if __name__ == "__main__":
    unittest.main()


def test_later_languages_use_english_for_fixed_judgment_notices():
    assert "The model gave no reason." in judge_reason.compose_reason(output_locale="ar")
    error = judge_reason.compose_reason(error="HTTP 503", output_locale="ko-KR")
    assert error == "Judgment model request failed (HTTP 503). No vote was counted."
