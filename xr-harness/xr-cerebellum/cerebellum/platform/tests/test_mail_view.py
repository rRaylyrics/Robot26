"""直播收发件箱（GET /mails 的数据层）：投递事实的读法锁定。

守住四条语义（都是「用户看到的两栏到底代表什么」的合同）：
1. 发件箱只有 outbox spool 一行一封装，方向恒为 out，投递恒含 primary；
2. 收件箱是**真实投递路径**的并集：节点信箱（外部 POST /mail 落盘）= node_in、
   run 自留信箱（cc=self 就地落盘）= cc_self；两路的 direction 都是 in——
   自留信箱里的件 from 仍是 cerebellum:*，靠发件人猜方向会把它错标成发出；
3. run 作用域只收关联键命中的件，all 作用域收全机（含其它 run 的自留信箱）；
4. 件数如实分账（matched/listed/omitted），wire 上限不是静默截断。
另附 JsonlCache 的增量/截断/半行语义（outbox 1MB 级账本的复用保证）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))

from mail import Mailer, normalize_envelope  # noqa: E402
from data_sources.mail_store import Mailbox  # noqa: E402
from mail_view import JsonlCache, LANE_CAP, mail_boxes_payload  # noqa: E402


def envelope(run, *, event="progress", **extra):
    # 每封一个递增墙钟（同一毫秒的件按 message_id 字典序并列，序号 >9 时
    # 字典序与人读的顺序不一致——测试要的是时间序，不是 tie-break 序）。
    seq = int(extra.get("mid_seq", 0))
    fields = {"message_id": f"<{run}-{seq}@cerebellum>",
              "from": "cerebellum:cerebellum", "to": "brain:main",
              "in_reply_to": run, "thread_id": run, "correlation_id": run,
              "event": event, "ts_unix_ms": 1_700_000_000_000 + seq}
    fields.update(extra)
    return normalize_envelope(fields)


class Sandbox:
    """一次测试用的假节点：outbox 文件 + 节点信箱根 + runs 根。"""

    def __init__(self, root: Path):
        self.root = root
        self.outbox = str(root / "cerebellum_mail.jsonl")
        self.mailbox_root = str(root / "cerebellum_mailbox")
        self.runs_root = str(root / "cerebellum_runs")
        (root / "cerebellum_runs").mkdir(parents=True, exist_ok=True)

    def append(self, *envelopes):
        with open(self.outbox, "a", encoding="utf-8") as f:
            for ev in envelopes:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")

    def self_inbox(self, run, *envelopes):
        directory = self.root / "cerebellum_runs" / run
        directory.mkdir(parents=True, exist_ok=True)
        with open(directory / "monitor_inbox.jsonl", "a", encoding="utf-8") as f:
            for ev in envelopes:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")

    def node_deliver(self, *envelopes):
        box = Mailbox(self.mailbox_root)
        for ev in envelopes:
            box.deliver(ev)
        return box

    def payload(self, task_id, scope="run", cache=None):
        return mail_boxes_payload(
            task_id, scope, outbox_path=self.outbox,
            mailbox_root=self.mailbox_root, runs_root=self.runs_root,
            cache=cache)


class OutboxLaneTests(unittest.TestCase):
    def test_outbox_is_the_out_lane_and_run_scope_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            sb.append(envelope("run-a", mid_seq=1), envelope("run-b", mid_seq=1))
            run = sb.payload("run-a")
            self.assertTrue(run["ok"])
            self.assertEqual([n["event"] for n in run["out"]], ["progress"])
            self.assertEqual(run["out"][0]["direction"], "out")
            self.assertEqual(run["out"][0]["deliveries"], ["primary"])
            self.assertEqual(run["sources"]["out"]["matched"], 1)
            every = sb.payload("run-a", scope="all")
            self.assertEqual(len(every["out"]), 2)
            self.assertEqual(every["sources"]["out"]["rows"], 2)

    def test_all_scope_marks_foreign_runs(self):
        """scope=all 混着同机其它 run：每个节点带 in_view_run，前端据此标「其它任务」。"""
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            sb.append(envelope("run-a", mid_seq=1), envelope("run-b", mid_seq=1))
            # 带 task_id 的请求恒打标（字段语义恒定：本封属于查看中的 run 吗）；
            # run 作用域下自然全是 True，前端只对 False 显形。
            self.assertTrue(sb.payload("run-a")["out"][0]["in_view_run"])
            every = sb.payload("run-a", scope="all")
            marks = {n["thread_id"]: n["in_view_run"] for n in every["out"]}
            self.assertEqual(marks, {"run-a": True, "run-b": False})

    def test_cap_is_accounted_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            sb.append(*[envelope("run-a", mid_seq=i) for i in range(LANE_CAP + 7)])
            payload = sb.payload("run-a")
            self.assertEqual(len(payload["out"]), LANE_CAP)
            self.assertEqual(payload["sources"]["out"]["matched"], LANE_CAP + 7)
            self.assertEqual(payload["sources"]["out"]["listed"], LANE_CAP)
            self.assertEqual(payload["sources"]["out"]["omitted"], 7)
            # 只发最近 N 封：留在栏里的是尾部（最新）那批。
            self.assertEqual(payload["out"][-1]["mail"]["mid_seq"], LANE_CAP + 6)


class InboxLaneTests(unittest.TestCase):
    def test_self_inbox_copy_is_inbound_with_cc_self(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            mail = envelope("run-a", mid_seq=3,
                            cc=[{"name": "小脑监视·自留", "address": "self"}])
            sb.append(mail)
            sb.self_inbox("run-a", mail)
            payload = sb.payload("run-a")
            self.assertEqual(len(payload["in"]), 1)
            node = payload["in"][0]
            # 方向按投递路径定：from 是 cerebellum:*，但它在收件箱里。
            self.assertEqual(node["direction"], "in")
            self.assertEqual(node["deliveries"], ["cc_self"])
            self.assertEqual(node["cc"], [{"name": "小脑监视·自留", "address": "self"}])

    def test_node_mailbox_new_and_cur_are_inbound_with_node_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            box = sb.node_deliver(
                envelope("run-a", event="long_memory_update", mid_seq=0),
                envelope("run-a", event="long_memory_update", mid_seq=1))
            names = sorted((Path(sb.mailbox_root) / "new").glob("*.json"))
            box.mark_cur(names[0].name)
            payload = sb.payload("run-a")
            self.assertEqual(len(payload["in"]), 2)
            for node in payload["in"]:
                self.assertEqual(node["direction"], "in")
                self.assertEqual(node["deliveries"], ["node_in"])
                self.assertEqual(node["category"], "memory")

    def test_all_scope_walks_every_run_self_inbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            sb.self_inbox("run-a", envelope("run-a", mid_seq=1))
            sb.self_inbox("run-b", envelope("run-b", mid_seq=1))
            sb.self_inbox("run-b", envelope("run-b", mid_seq=2))
            scoped = sb.payload("run-a")
            self.assertEqual(len(scoped["in"]), 1)
            every = sb.payload("run-a", scope="all")
            self.assertEqual(len(every["in"]), 3)
            self.assertEqual(every["scope"], "all")

    def test_same_message_in_both_lanes_keeps_one_delivery_each(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            mail = envelope("run-a", mid_seq=2,
                            cc=[{"name": "自留", "address": "self"}])
            sb.append(mail)
            sb.self_inbox("run-a", mail)
            payload = sb.payload("run-a")
            self.assertEqual(len(payload["out"]), 1)
            self.assertEqual(len(payload["in"]), 1)
            self.assertEqual(payload["out"][0]["deliveries"], ["primary"])
            self.assertEqual(payload["in"][0]["deliveries"], ["cc_self"])
            self.assertEqual(payload["out"][0]["message_id"],
                             payload["in"][0]["message_id"])


class JsonlCacheTests(unittest.TestCase):
    def test_incremental_append_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spool.jsonl"
            path.write_text('{"a": 1}\n', encoding="utf-8")
            cache = JsonlCache()
            rows, dropped = cache.rows(str(path))
            self.assertEqual(rows, [{"a": 1}])
            self.assertEqual(dropped, 0)
            with path.open("a", encoding="utf-8") as f:
                f.write('{"a": 2}\n')
            rows, _ = cache.rows(str(path))
            self.assertEqual([r["a"] for r in rows], [1, 2])
            # 截断重写（同一 inode 变小）：整段重来，不残留旧行。
            path.write_text('{"a": 9}\n', encoding="utf-8")
            rows, _ = cache.rows(str(path))
            self.assertEqual(rows, [{"a": 9}])

    def test_partial_line_waits_for_its_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spool.jsonl"
            path.write_text('{"a": 1}\n{"b":', encoding="utf-8")
            cache = JsonlCache()
            rows, _ = cache.rows(str(path))
            self.assertEqual(rows, [{"a": 1}])
            with path.open("a", encoding="utf-8") as f:
                f.write('2}\n')
            rows, _ = cache.rows(str(path))
            self.assertEqual(rows, [{"a": 1}, {"b": 2}])

    def test_row_cap_drops_oldest_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spool.jsonl"
            path.write_text("".join(f'{{"n": {i}}}\n' for i in range(10)),
                            encoding="utf-8")
            cache = JsonlCache(row_cap=4)
            rows, dropped = cache.rows(str(path))
            self.assertEqual([r["n"] for r in rows], [6, 7, 8, 9])
            self.assertEqual(dropped, 6)

    def test_missing_file_is_an_empty_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = JsonlCache()
            self.assertEqual(cache.rows(str(Path(tmp) / "nope.jsonl")), ([], 0))


class MailerIntegrationTests(unittest.TestCase):
    """Mailer 真正写出两条投递事实（spool + 自留信箱）→ 两栏各自读得到。"""

    def test_mailer_cc_self_lands_in_both_boxes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Sandbox(Path(tmp))
            inbox = Path(sb.runs_root) / "run-a" / "monitor_inbox.jsonl"
            mailer = Mailer(outbox=sb.outbox, self_inbox=str(inbox))
            result = mailer.send({
                "from": "cerebellum:cerebellum", "to": "brain:main",
                "in_reply_to": "run-a", "event": "progress", "tier": "mid",
                "summary": "静止", "level": 3,
                "cc": [{"name": "小脑监视·自留", "address": "self"}],
            })
            self.assertEqual(result["status"], "spooled")
            payload = sb.payload("run-a")
            self.assertEqual(len(payload["out"]), 1)
            self.assertEqual(len(payload["in"]), 1)
            self.assertEqual(payload["out"][0]["level"], 3)
            self.assertTrue(payload["out"][0]["level_declared"])


if __name__ == "__main__":
    unittest.main()
