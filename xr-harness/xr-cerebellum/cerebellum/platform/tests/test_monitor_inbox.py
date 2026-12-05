"""Monitor 自留信箱读口（watcher 判定上下文邮件化，2026-09）回归。

Monitor 方案把中期记忆解耦为独立监视进程：产出只走邮件、抄送自己进
run 自留信箱；watcher 按「信箱里最新的邮件」组织判定上下文。本文件锁
读口语义——它就是 Mailer 抄送自留原件（xr-mail 信封）的反向投影。
"""
from __future__ import annotations

import json
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watcher  # noqa: E402


def _mail(**overrides):
    mail = {
        "event": "progress", "tier": "mid", "task_id": "run-x",
        "summary": "叙事摘要", "ledger": "{\"transitions\":[]}",
        "mid_seq": 1, "message_id": "<m1@cerebellum>",
    }
    mail.update(overrides)
    return mail


class MonitorInboxMidTests(unittest.TestCase):
    def test_monitor_image_mail_keeps_watcher_tail_readable_and_primary_pixels_intact(self):
        from mail import Mailer

        path = Path(self._write([]))
        outbox = path.with_name("outbox.jsonl")
        mailer = Mailer(outbox=str(outbox), self_inbox=str(path), brain_url="http://brain/mail")
        delivered = []
        mailer._post = lambda url, payload: delivered.append((url, payload)) or "sent"
        payload = _mail(ledger="", summary="latest physical observation", from_="monitor",
                        image_evidence={"source": "monitor_observation"},
                        attachments=[{"name": "window.jpg", "type": "image/jpeg", "data": "A" * 400_000,
                                      "period": {"observed_from": 100, "observed_at": 110}}],
                        cc=[{"address": "self"}, {"address": "http://other/mail"}])
        result = mailer.send(payload)
        self.assertEqual(result["status"], "sent")
        self.assertLess(path.stat().st_size, 256 * 1024)
        self.assertEqual(watcher._monitor_inbox_mids(str(path), 3), ["latest physical observation"])
        local = json.loads(path.read_text())
        self.assertNotIn("data", local["attachments"][0])
        self.assertEqual(local["attachments"][0]["period"]["observed_at"], 110)
        self.assertEqual(local["attachment_storage"]["message_id"], result["mail"]["message_id"])
        self.assertEqual(json.loads(outbox.read_text())["attachments"][0]["data"], "A" * 400_000)
        self.assertEqual(len(delivered), 2)
        self.assertTrue(all(entry[1]["attachments"][0]["data"] == "A" * 400_000 for entry in delivered))

    def _write(self, rows):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "monitor_inbox.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for row in rows:
                if isinstance(row, str):
                    fh.write(row + "\n")
                else:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(path)

    def test_missing_inbox_is_empty_not_error(self):
        self.assertEqual(watcher._monitor_inbox_mids("/no/such/inbox.jsonl", 3), [])
        self.assertEqual(watcher._monitor_inbox_mids("", 3), [])
        self.assertEqual(watcher._monitor_inbox_mids("/no/such/x", 0), [])

    def test_only_mid_progress_mails_count_and_ledger_wins(self):
        path = self._write([
            _mail(mid_seq=1, ledger='{"transitions":[1]}'),
            _mail(event="monitor_alert"),          # 告警邮件不进判定上下文
            _mail(tier="long"),                    # 长程件不进中期读口
            "not json at all",
            json.dumps(["a", "list"]),
            _mail(mid_seq=2, ledger="", summary="只有叙事"),  # ledger 空 → 叙事兜底
            _mail(mid_seq=3, ledger='{"transitions":[3]}'),
        ])
        rows = watcher._monitor_inbox_mids(path, 3)
        self.assertEqual(rows, [
            '{"transitions":[1]}',
            "只有叙事",
            '{"transitions":[3]}',
        ])

    def test_scoped_monitor_mail_is_run_step_and_time_bounded(self):
        inputs = [
            ("run-a", 1, None, 100.2, "same step process"),
            ("run-b", 1, None, 100.3, "other task"),
            ("run-a", 2, None, 100.4, "other step"),
            ("run-a", 1, "corr-2", 100.5, "other correction"),
            ("run-a", 1, None, 101.0, "future process"),
        ]
        path = self._write([
            _mail(in_reply_to=task, task_id=task, step_id=step,
                  correction_episode=corr, observed_from=obs - 5,
                  observed_at=obs, summary=summary, mid_seq=i + 1)
            for i, (task, step, corr, obs, summary) in enumerate(inputs)
        ])
        rows = watcher._monitor_records(path, task_id="run-a", target_step=1,
                                        correction_episode=None, before=100.8)
        self.assertEqual([row["text"] for row in rows], ["same step process"])
        self.assertEqual(rows[0]["observed_at"], 100.2)
        self.assertEqual(rows[0]["mid_seq"], 1)

    def test_missing_and_future_observation_metadata_is_not_evidence(self):
        path = self._write([
            _mail(in_reply_to="run-a", task_id="run-a", step_id=1,
                  summary="missing time", observed_from=100.0),
            _mail(in_reply_to="run-a", task_id="run-a", step_id=1,
                  summary="future", observed_from=100.0, observed_at=101.0),
        ])
        self.assertEqual(watcher._monitor_records(path, task_id="run-a",
                                                   target_step=1, before=100.5), [])

    def test_duplicate_mail_sequence_is_not_two_new_observations(self):
        path = self._write([
            _mail(in_reply_to="run-a", task_id="run-a", step_id=1,
                  observed_from=90, observed_at=100, summary="first memo", mid_seq=7),
            _mail(in_reply_to="run-a", task_id="run-a", step_id=1,
                  observed_from=90, observed_at=100, summary="duplicate memo", mid_seq=7),
        ])
        rows = watcher._monitor_records(path, task_id="run-a", target_step=1, before=101)
        self.assertEqual([row["text"] for row in rows], ["first memo"])

    def test_limit_takes_the_latest_n(self):
        path = self._write([
            _mail(mid_seq=i, ledger=f"ledger-{i}") for i in range(1, 8)
        ])
        self.assertEqual(watcher._monitor_inbox_mids(path, 2),
                         ["ledger-6", "ledger-7"])
        self.assertEqual(watcher._monitor_inbox_mids(path, 30),
                         [f"ledger-{i}" for i in range(1, 8)])


if __name__ == "__main__":
    unittest.main()
