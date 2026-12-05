# -*- coding: utf-8 -*-
"""统一系统事件流（run_events）回归：归并顺序、增量读、截断重置、客户端上报校验。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import run_events  # noqa: E402


class RunEventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.task_id = "run-events-test"
        self.run_dir = Path(self.root, self.task_id)
        self.run_dir.mkdir(parents=True, exist_ok=True)

    def _write(self, name, rows):
        path = self.run_dir / name
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n"
                                for row in rows), encoding="utf-8")
        return path

    def test_emit_and_collect_round_trip(self):
        run_events.emit_event(self.task_id, kind="ui.key", text="按下键盘 R（重放）",
                              actor="operator", root=self.root)
        run_events.emit_event(self.task_id, kind="input.button",
                              text="实体按钮 sw2 按下（right）", root=self.root)
        payload = run_events.collect_events(self.task_id, root=self.root)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["counts"].get("input"), 2)
        kinds = [event["kind"] for event in payload["events"]]
        self.assertEqual(kinds, ["ui.key", "input.button"])
        self.assertEqual([event["seq"] for event in payload["events"]], [0, 1])
        self.assertEqual(payload["events"][0]["actor"], "operator")

    def test_merge_orders_by_wall_clock_across_sources(self):
        # 真实量级的墙钟：秒（watch/vla/monitor）与毫秒（takeover）混着来，归并器
        # 必须统一折算到秒再排序。
        base = 1789038400.0
        self._write("vla.log", [
            {"phase": "cycle_complete", "ts": base + 0.5, "cycle": 1, "actions": 32,
             "actions_raw": 32, "detail": "抓香蕉", "motion_ms": 2000},
        ])
        self._write("watcher.log", [
            {"phase": "watcher_judge", "ts": base + 0.2, "state": "ongoing",
             "reason": "还没到位", "judge": "model", "count": 1, "need": 2,
             "step": 1},
            {"phase": "watcher_step_advance", "ts": base + 0.9, "completed_step": 1,
             "step": 2, "total": 3, "instruction": "放进碗", "judge": "human_assist"},
        ])
        self._write("monitor.log", [{"phase": "memory_start", "ts": base}])
        self._write("takeover.jsonl", [
            {"event": "takeover_replay_entered",
             "timestamp_unix_ms": int((base + 0.7) * 1000),
             "source": "physical_button", "reason": "人工接管"},
        ])
        self._write("runtime-events.jsonl", [
            {"kind": "run_started", "created_at": base + 0.1, "step": 1,
             "payload": {}},
        ])
        payload = run_events.collect_events(self.task_id, root=self.root)
        order = [(event["source"], event["kind"]) for event in payload["events"]]
        self.assertEqual(order, [
            ("monitor", "memory_start"),
            ("runtime", "run_started"),
            ("watcher", "watcher_judge"),
            ("action", "cycle_complete"),
            ("takeover", "takeover_replay_entered"),   # 100.7s（毫秒折算）
            ("watcher", "watcher_step_advance"),
        ])
        after = payload["events"][5]
        self.assertAlmostEqual(after["at"], 1789038400.9, places=6)
        self.assertEqual(after["actor"], "operator")
        self.assertIn("指令切换", after["text"])

    def test_mail_envelope_time_uses_ts_unix_ms(self):
        """邮件信封的时间戳键是 ts_unix_ms（Mailer 盖章），必须能参与排序。"""
        import os
        outbox = Path(self.root, "cerebellum_mail.jsonl")
        outbox.write_text(json.dumps({
            "in_reply_to": self.task_id, "from": "cerebellum:cerebellum",
            "to": "brain", "subject": "Re: task", "event": "progress",
            "ts_unix_ms": 1789038400500,
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self._write("watcher.log", [{"phase": "watcher_start", "ts": 1789038400.9}])
        previous = os.environ.get("CEREBELLUM_MAIL_OUTBOX")
        os.environ["CEREBELLUM_MAIL_OUTBOX"] = str(outbox)
        try:
            payload = run_events.collect_events(self.task_id, root=self.root)
        finally:
            if previous is None:
                os.environ.pop("CEREBELLUM_MAIL_OUTBOX", None)
            else:
                os.environ["CEREBELLUM_MAIL_OUTBOX"] = previous
        mail = [event for event in payload["events"] if event["source"] == "mail"]
        self.assertEqual(len(mail), 1)
        self.assertAlmostEqual(mail[0]["at"], 1789038400.5, places=6)
        self.assertEqual([event["source"] for event in payload["events"]],
                         ["mail", "watcher"])   # 邮件按盖章时刻排在前

    def test_voice_source_merges_markers_and_transcripts(self):
        """语音：录音边界（markers）与识别透传（used，含文本/语言/时延）同源入流。"""
        base = 1789038400.0
        self._write("asr_markers.jsonl", [
            {"phase": "asr_start", "timestamp_unix_ms": int(base * 1000)},
        ])
        self._write("asr_used.jsonl", [
            {"timestamp_unix_ms": int((base + 1.5) * 1000), "ok": True,
             "text": "把香蕉放到绿色盘子里", "language": "zh", "duration_ms": 900},
        ])
        payload = run_events.collect_events(self.task_id, root=self.root)
        voice = [event for event in payload["events"] if event["source"] == "voice"]
        self.assertEqual(len(voice), 2)
        self.assertEqual(voice[0]["kind"], "asr_start")
        self.assertIn("录音开始", voice[0]["text"])
        self.assertEqual(voice[1]["kind"], "asr_used")
        self.assertIn("语音指令", voice[1]["text"])
        self.assertIn("把香蕉放到绿色盘子里", voice[1]["text"])
        self.assertAlmostEqual(voice[1]["at"], base + 1.5, places=6)

    def test_rows_without_timestamp_keep_file_order_and_no_invented_time(self):
        self._write("watcher.log", [
            {"phase": "watcher_start"},
            {"phase": "watcher_judge", "state": "ongoing", "reason": "老日志"},
        ])
        payload = run_events.collect_events(self.task_id, root=self.root)
        self.assertEqual([event["at"] for event in payload["events"]], [None, None])
        self.assertEqual([event["index"] for event in payload["events"]], [0, 1])

    def test_incremental_read_sees_appends_once(self):
        path = self._write("watcher.log", [{"phase": "watcher_start", "ts": 10.0}])
        first = run_events.collect_events(self.task_id, root=self.root)
        self.assertEqual(len(first["events"]), 1)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"phase": "watcher_exit", "ts": 11.0}) + "\n")
        second = run_events.collect_events(self.task_id, root=self.root)
        self.assertEqual([event["kind"] for event in second["events"]],
                         ["watcher_start", "watcher_exit"])

    def test_truncated_source_is_re_read_from_scratch(self):
        path = self._write("vla.log", [
            {"phase": "cycle_complete", "ts": 1.0, "cycle": 1},
            {"phase": "cycle_complete", "ts": 2.0, "cycle": 2},
        ])
        self.assertEqual(len(run_events.collect_events(self.task_id, root=self.root)["events"]), 2)
        path.write_text(json.dumps({"phase": "cycle_complete", "ts": 9.0, "cycle": 9}) + "\n",
                        encoding="utf-8")
        payload = run_events.collect_events(self.task_id, root=self.root)
        self.assertEqual([event["data"]["cycle"] for event in payload["events"]], [9])

    def test_sources_filter_and_limit_keep_the_tail(self):
        self._write("watcher.log", [{"phase": "watcher_start", "ts": 1.0}])
        self._write("vla.log", [{"phase": "cycle_complete", "ts": 2.0, "cycle": 1}])
        only_action = run_events.collect_events(self.task_id, sources=["action"],
                                                root=self.root)
        self.assertEqual(only_action["sources"], ["action"])
        tail = run_events.collect_events(self.task_id, limit=1, root=self.root)
        self.assertTrue(tail["truncated"])
        self.assertEqual(len(tail["events"]), 1)
        self.assertEqual(tail["events"][-1]["source"], "action")

    def test_client_event_payload_validation(self):
        bad, code = run_events.client_event_payload({"kind": "nope"}, task_id="t")
        self.assertEqual(code, 400)
        missing, code = run_events.client_event_payload(
            {"kind": "ui.key", "text": "R"}, task_id=None)
        self.assertEqual(code, 409)
        ok, code = run_events.client_event_payload(
            {"kind": "voice.asr_text", "text": "把香蕉放到盘子里",
             "actor": "operator", "data": {"lang": "zh"}}, task_id=self.task_id)
        self.assertEqual(code, 200, ok)
        self.assertEqual(ok["event"]["source"], "input")
        self.assertEqual(ok["event"]["kind"], "voice.asr_text")
        self.assertEqual(ok["event"]["data"], {"lang": "zh"})


if __name__ == "__main__":
    unittest.main()
