"""watcher/step_consume.py 统一消费契约分支回归（2026-09-14 三 watcher 收敛）。

Run:  python3 -m unittest tests.test_step_consume -v   (from cerebellum/platform/)
"""
import sys
import unittest
from pathlib import Path

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

from watcher import step_consume  # noqa: E402


def _plan(active, n=4):
    return {"active": active,
            "steps": [{"id": i, "instruction": f"ins-{i}", "corrections": 0}
                      for i in range(1, n + 1)]}


class ClassifyCompleteConsumeTest(unittest.TestCase):

    def test_advance_from_ledger(self):
        kind, ledger = step_consume.classify_complete_consume(
            {"advance": {"next_id": 2, "completed_id": 1}, "step": 1},
            _plan(active=1))
        self.assertEqual(kind, "advance_from_ledger")
        self.assertEqual(ledger["next_id"], 2)

    def test_terminal_on_last_step(self):
        kind, _ = step_consume.classify_complete_consume(
            {"step": 4}, _plan(active=4, n=4))
        self.assertEqual(kind, "terminal")

    def test_reconcile_when_authority_moved_on(self):
        # 权威步 3 > drop.step 2：另一路判定/连击先行——合成台账，绝不推进。
        kind, ledger = step_consume.classify_complete_consume(
            {"step": 2}, _plan(active=3, n=4))
        self.assertEqual(kind, "reconcile")
        self.assertEqual(ledger["completed_id"], 2)
        self.assertEqual(ledger["next_id"], 3)
        self.assertEqual(ledger["next_instruction"], "ins-3")

    def test_stale_when_authority_lags(self):
        kind, detail = step_consume.classify_complete_consume(
            {"step": 3}, _plan(active=2, n=4))
        self.assertEqual(kind, "stale")
        self.assertEqual(detail["active"], 2)

    def test_no_advance_alarm_same_step_not_terminal(self):
        # 收敛后不应出现：confirmed 但服务端没推进且非终局。
        kind, detail = step_consume.classify_complete_consume(
            {"step": 2}, _plan(active=2, n=4))
        self.assertEqual(kind, "no_advance_alarm")

    def test_plan_missing_is_alarm(self):
        kind, detail = step_consume.classify_complete_consume(
            {"step": 1}, None)
        self.assertEqual(kind, "no_advance_alarm")
        self.assertEqual(detail["reason"], "plan_missing")


class LedgerShapeTest(unittest.TestCase):
    ledger = {
        "completed_id": 1, "completed_instruction": "ins-1",
        "completed_corrections": 2, "next_id": 2,
        "next_instruction": "ins-2", "total": 3,
    }

    def test_events_shape_matches_watcher_schema(self):
        ev = step_consume.ledger_to_events(self.ledger, seq=7,
                                           ledger_lost=True)
        self.assertEqual(ev["phase"], "watcher_step_advance")
        self.assertEqual(ev["completed_step"], 1)
        self.assertEqual(ev["step"], 2)
        self.assertEqual(ev["total"], 3)
        self.assertEqual(ev["instruction"], "ins-2")
        self.assertEqual(ev["seq"], 7)
        self.assertTrue(ev["ledger_lost_recovered"])

    def test_history_shape_matches_step_history_schema(self):
        entry = step_consume.ledger_to_history_entry(
            self.ledger, reason="人工确认", elapsed_s=1.5)
        self.assertEqual(entry["id"], 1)
        self.assertEqual(entry["instruction"], "ins-1")
        self.assertEqual(entry["verdict"], "complete")
        self.assertEqual(entry["corrections"], 2)
        self.assertEqual(entry["elapsed_s"], 1.5)


if __name__ == "__main__":
    unittest.main()
