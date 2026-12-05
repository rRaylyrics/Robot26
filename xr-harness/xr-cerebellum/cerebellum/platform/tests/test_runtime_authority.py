# -*- coding: utf-8 -*-
"""Bottom-up invariants for the canonical AI/HUMAN runtime reducer."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from runtime_authority import (  # noqa: E402
    Authority,
    HumanDecisionLedger,
    RuntimeCoordinator,
    RuntimePhase,
    WatcherState,
)


class RuntimeAuthorityTests(unittest.TestCase):
    def test_human_takeover_fences_old_ai_and_requests_stop(self):
        runtime = RuntimeCoordinator("run-1", total_steps=2)
        old_epoch = runtime.snapshot().authority_epoch
        old_revision = runtime.snapshot().revision
        runtime.takeover(reason="operator")
        snap = runtime.snapshot()
        self.assertEqual(snap.authority, "human")
        self.assertEqual(snap.phase, RuntimePhase.HUMAN_ACTIVE.value)
        self.assertGreater(snap.authority_epoch, old_epoch)
        self.assertEqual(snap.revision, old_revision + 1)
        accepted, events = runtime.submit_watcher("ai", "complete",
                                                  authority_epoch=old_epoch)
        self.assertFalse(accepted)
        self.assertEqual(events[0].kind, "stale_event")
        self.assertFalse(events[0].accepted)
        self.assertEqual(runtime.snapshot().current_step, 1)
        self.assertTrue(any(e.kind == "safe_stop_requested" for e in runtime.events))

    def test_pending_takeover_blocks_until_confirmation(self):
        runtime = RuntimeCoordinator("run-2")
        runtime.takeover(require_confirmation=True)
        self.assertEqual(runtime.snapshot().phase, RuntimePhase.HUMAN_PENDING.value)
        accepted, events = runtime.submit_watcher("ai", "complete", authority_epoch=0)
        self.assertFalse(accepted)
        self.assertEqual(events[0].kind, "stale_event")
        accepted, events = runtime.submit_action("human", {"joint": [0]})
        self.assertFalse(accepted)
        self.assertEqual(events.payload["reason"], "human_confirmation_required")
        runtime.confirm_takeover()
        self.assertEqual(runtime.snapshot().phase, RuntimePhase.HUMAN_ACTIVE.value)

    def test_first_human_decision_is_an_atomic_preemption(self):
        runtime = RuntimeCoordinator("human-first", total_steps=2)
        decision = runtime.submit_human_decision("complete", required=1,
                                                reason="operator saw placement")
        self.assertTrue(decision.confirmed)
        self.assertEqual(runtime.snapshot().authority, "ai",
                         "judgment is a temporary human preemption")
        self.assertEqual(runtime.snapshot().current_step, 2)
        self.assertTrue(any(event.kind == "safe_stop_requested"
                            for event in runtime.events))

    def test_human_and_ai_complete_share_step_reducer(self):
        ai = RuntimeCoordinator("ai", total_steps=2)
        epoch = ai.snapshot().authority_epoch
        accepted, events = ai.submit_watcher("ai", "complete", authority_epoch=epoch,
                                              reason="model")
        self.assertTrue(accepted)
        self.assertEqual(ai.snapshot().current_step, 2)
        self.assertEqual(events[-1].kind, "step_advanced")

        human = RuntimeCoordinator("human", total_steps=2)
        human.submit_human_decision("complete", required=1, reason="button")
        self.assertEqual(human.snapshot().current_step, 2)
        self.assertTrue(any(event.kind == "step_advanced" for event in human.events))

    def test_last_step_complete_and_error_are_common_terminal_effects(self):
        complete = RuntimeCoordinator("complete")
        _, complete_events = complete.submit_watcher("ai", "complete", authority_epoch=0)
        self.assertEqual(complete.snapshot().phase, RuntimePhase.STOPPED.value)
        self.assertEqual(complete_events[-1].kind, "run_completed")

        failed = RuntimeCoordinator("failed")
        decision = failed.submit_human_decision("error", required=1,
                                                reason="unsafe")
        self.assertTrue(decision.confirmed)
        self.assertEqual(failed.snapshot().phase, RuntimePhase.STOPPED.value)
        self.assertTrue(any(event.kind == "run_failed" for event in failed.events))

    def test_human_double_click_ledger_is_step_scoped_and_independent(self):
        ledger = HumanDecisionLedger(required=2)
        first = ledger.submit("complete", 1)
        self.assertFalse(first.confirmed)
        second = ledger.submit("complete", 1)
        self.assertTrue(second.confirmed)
        next_step = ledger.submit("complete", 2)
        self.assertEqual(next_step.count, 1)
        self.assertFalse(next_step.confirmed)

    def test_correction_is_not_a_fourth_watcher_state(self):
        runtime = RuntimeCoordinator("corr")
        accepted, _ = runtime.submit_watcher("ai", "mistake", authority_epoch=0,
                                              reason="wrong object")
        self.assertTrue(accepted)
        accepted, event = runtime.request_correction("human", "move left")
        self.assertTrue(accepted)
        self.assertEqual(event.kind, "correction_requested")
        self.assertEqual(runtime.snapshot().watcher_state, WatcherState.MISTAKE.value)
        accepted, event = runtime.complete_correction("human")
        self.assertTrue(accepted)
        self.assertEqual(event.kind, "correction_completed")
        self.assertEqual(runtime.snapshot().watcher_state, WatcherState.ONGOING.value)

    def test_mistake_enters_correction_phase_and_over_budget_can_be_failed_by_caller(self):
        runtime = RuntimeCoordinator("mistake")
        accepted, events = runtime.submit_watcher("ai", "mistake", authority_epoch=0,
                                                  reason="wrong object")
        self.assertTrue(accepted)
        self.assertEqual(runtime.snapshot().phase, RuntimePhase.CORRECTION_PENDING.value)
        self.assertTrue(runtime.snapshot().pending_correction)
        self.assertTrue(any(event.kind == "safe_stop_requested" for event in events))
        accepted, event = runtime.complete_correction("ai", authority_epoch=0)
        self.assertTrue(accepted)
        self.assertEqual(event.kind, "correction_completed")
        self.assertEqual(runtime.snapshot().watcher_state, WatcherState.ONGOING.value)

    def test_observation_has_no_runtime_mutation_path(self):
        runtime = RuntimeCoordinator("observe")
        before = runtime.snapshot()
        # Observation adapters only read this immutable snapshot; no motion
        # method is called and no event/revision changes are possible.
        observed = runtime.snapshot().as_dict()
        self.assertEqual(observed["run_id"], "observe")
        self.assertEqual(runtime.snapshot(), before)

    def test_human_mistake_uses_independent_confirmation_and_correction_budget(self):
        runtime = RuntimeCoordinator("human-mistake", mistake_confirm_n=2, correction_budget=1)
        first = runtime.submit_human_decision("mistake", required=99, reason="wrong")
        self.assertFalse(first.confirmed)
        second = runtime.submit_human_decision("mistake", required=99, reason="wrong")
        self.assertTrue(second.confirmed)
        self.assertEqual(runtime.snapshot().phase, RuntimePhase.CORRECTION_PENDING.value)
        self.assertTrue(runtime.request_correction("human", "retry")[0])
        self.assertEqual(runtime.snapshot().correction_cycles, 1)
        self.assertTrue(runtime.complete_correction("human")[0])
        # A second mistake exceeds the independent correction budget and is a
        # normal run_failed terminal, not an unbounded correction loop.
        accepted, events = runtime.submit_watcher("ai", "mistake", authority_epoch=runtime.snapshot().authority_epoch)
        self.assertTrue(accepted)
        self.assertEqual(runtime.snapshot().phase, RuntimePhase.STOPPED.value)
        self.assertEqual(events[-1].kind, "run_failed")

    def test_snapshot_document_restores_epoch_and_mistake_counters(self):
        runtime = RuntimeCoordinator("restore", mistake_confirm_n=2, correction_budget=4)
        runtime.takeover()
        runtime.submit_watcher("human", "mistake", reason="retry")
        document = runtime.document()
        restored = RuntimeCoordinator.from_document(document)
        self.assertEqual(restored.snapshot().authority_epoch, runtime.snapshot().authority_epoch)
        self.assertEqual(restored.snapshot().pending_correction, True)
        self.assertEqual(restored.snapshot().correction_budget, 4)
        self.assertEqual(restored.snapshot().event_seq, runtime.snapshot().event_seq)

    def test_ai_control_from_fenced_epoch_cannot_pause_or_stop_human(self):
        runtime = RuntimeCoordinator("control-fence")
        runtime.takeover()
        with self.assertRaises(PermissionError):
            runtime.pause(source="ai", authority_epoch=0)
        with self.assertRaises(PermissionError):
            runtime.stop(source="ai", authority_epoch=0)
        # The new attributable Agent source is an AI-role producer: it must be
        # fenced exactly like "ai", never treated as a third authority.
        for method in ("pause", "resume", "stop", "terminate"):
            with self.assertRaises(PermissionError):
                getattr(runtime, method)(source="agent", authority_epoch=0)
        self.assertEqual(runtime.snapshot().phase, RuntimePhase.HUMAN_ACTIVE.value)

    def test_action_idempotency_key_is_applied_once(self):
        runtime = RuntimeCoordinator("idempotent")
        first, _ = runtime.submit_action("ai", {"idempotency_key": "a-1"}, authority_epoch=0)
        second, event = runtime.submit_action("ai", {"idempotency_key": "a-1"}, authority_epoch=0)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(event.payload["reason"], "duplicate_idempotency_key")
        self.assertEqual(event.as_dict()["category"], "action")


if __name__ == "__main__":
    unittest.main()
