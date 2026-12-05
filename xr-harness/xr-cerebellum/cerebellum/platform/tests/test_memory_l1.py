import copy
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import memory_l1
import plan


import data_sources.json_store as json_store
from domains import runtime_ops
from runtime_authority import RuntimeCoordinator
from watcher.finalize_mixin import FinalizeMixin
from watcher.judge_text_mixin import JudgeTextMixin
from watcher.step_mixin import StepMixin


class L1ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "plan.json")

    def create(self, steps=("放苹果", "放香蕉")):
        return plan.create(self.path, "收拾水果", list(steps), True)

    def test_advance_and_terminal_close_share_receipt_shape(self):
        document = self.create()
        evidence = {
            "task_id": "run-1", "judge": "model", "judge_id": "j-1",
            "reason": "CURRENT: 苹果在篮子里，双手为空",
            "snap_ts": 100.0, "snap_md5": "abc123", "snap_ts_source": "header",
            "current_held_object": "none", "direct_placement_evidence": True,
        }
        closed, nxt = plan.advance(self.path, document, evidence=evidence)
        self.assertEqual((closed["status"], nxt["id"]), ("complete", 2))
        first = closed["close"]
        document = plan.load(self.path)
        terminal, no_next = plan.close_step(
            self.path, document, "error",
            evidence={"task_id": "run-1", "judge": "human", "judge_id": "h-1",
                      "reason": "人工确认失败", "step_id": 2},
            emit=None)
        self.assertEqual((terminal["status"], no_next), ("error", None))
        second = terminal["close"]
        required = {"schema_version", "close_id", "goal_id", "step_id", "instruction",
                    "verdict", "reason", "closed_at", "plan_revision", "judge",
                    "judge_id", "observation", "structured_state", "monitor_narration",
                    "counters"}
        self.assertTrue(required <= set(first))
        self.assertTrue(required <= set(second))
        self.assertEqual(first["counters"]["correction_count"], 0)
        self.assertEqual(memory_l1.close_event(first)["phase"], "watcher_step_close")

    def test_first_close_wins_on_retry(self):
        document = self.create(("放苹果",))
        first, _ = plan.close_step(
            self.path, document, "complete",
            evidence={"task_id": "run-2", "judge": "model", "judge_id": "j-1",
                      "reason": "first", "step_id": 1})
        close_id = first["close"]["close_id"]
        document = plan.load(self.path)
        with self.assertRaises(plan.PlanCloseConflict) as raised:
            plan.close_step(
                self.path, document, "error",
                evidence={"task_id": "run-2", "judge": "human", "judge_id": "h-1",
                          "reason": "must not replace", "step_id": 1})
        self.assertEqual(raised.exception.close_id, close_id)
        self.assertEqual(raised.exception.verdict, 'complete')
        self.assertEqual(raised.exception.judge, 'model')
        self.assertEqual(plan.load(self.path)["steps"][0]["close"]["verdict"], "complete")

    def test_projection_excludes_active_goal_and_bounds_events(self):
        document = self.create()
        closed, _ = plan.advance(
            self.path, document,
            evidence={"task_id": "run-3", "judge": "model", "judge_id": "j-1",
                      "reason": "done", "step_id": 1})
        document = plan.load(self.path)
        event = memory_l1.close_event(closed["close"])
        surface = memory_l1.working_memory(document, [event] * 20,
                                           max_events=3, max_bytes=4096)
        self.assertIn("历史提示", surface["memory_notice"])
        self.assertEqual([x["step_id"] for x in surface["completed_steps"]], [1])
        self.assertEqual(surface["active_step"]["step_id"], 2)
        self.assertLessEqual(len(surface["recent_events"]), 3)
        self.assertNotIn("苹果", str(surface["active_step"]))





class L1IntegrationTests(L1ReceiptTests):
    def host(self, document):
        directory = Path(self.path).parent
        runtime = RuntimeCoordinator('run-1', total_steps=len(document['steps']))
        host = SimpleNamespace(
            _active={'task_id': 'run-1', 'plan_file': self.path,
                     'watcher_scheme': 'link'},
            _append_watcher_event=Mock(), _write_json=plan._write_unlocked,
            _sentinel_file=lambda kind, task: str(directory / kind),
            _run_file=lambda task, name: str(directory / name),
            _runtime_for_task=lambda *a, **k: runtime,
            _runtime_persist=Mock(), _runtime_legacy_effects=Mock(),
            _control_normalized_operation=lambda value: value,
            Mailer=Mock(), MAIL_OUTBOX=str(directory), json_store=json_store,
        )
        return host, runtime

    def test_chinese_memory_reaches_receipt_and_projection(self):
        meta = plan.validate_step_meta([{'instruction_zh': ' 右臂把芒果放进灰碗 '}, {}], 2)
        self.assertEqual(meta, [{'instruction_zh': '右臂把芒果放进灰碗'}, {}])
        with self.assertRaises(ValueError):
            plan.validate_step_meta([{'instruction_zh': '长' * 201}], 1)
        document = plan.create(self.path, '收拾水果', ['Right arm puts the mango into the gray bowl.',
                                                   'Left arm puts the cube into the basket.'], True,
                               step_meta=[{'instruction_zh': '右臂把芒果放进灰碗'}, {'instruction_zh': '左臂把方块放进篮子'}])
        host, runtime = self.host(document)
        _, events = runtime.submit_watcher('ai', 'complete', authority_epoch=0,
                                           reason='前视图确认芒果已在灰碗内')
        with patch.object(runtime_ops, '_srv', return_value=host):
            runtime_ops._runtime_legacy_effects('run-1', events)
        document = plan.load(self.path)
        receipt = document['steps'][0]['close']
        self.assertEqual(receipt['instruction_zh'], '右臂把芒果放进灰碗')
        self.assertEqual((receipt['judge'], receipt['reason']), ('ai', '前视图确认芒果已在灰碗内'))
        self.assertEqual((receipt['review']['judge'], receipt['review']['reason']), ('ai', '前视图确认芒果已在灰碗内'))
        surface = memory_l1.working_memory(document)
        self.assertEqual(surface['completed_steps'][0]['instruction'], '右臂把芒果放进灰碗')
        self.assertEqual(surface['completed_steps'][0]['verdict'], '此前判定完成')
        self.assertEqual(surface['active_step']['instruction'], 'Left arm puts the cube into the basket.')
        self.assertEqual(surface['active_step']['instruction_zh'], '左臂把方块放进篮子')

    def test_runtime_old_client_marks_missing_source(self):
        host, runtime = self.host(self.create())
        _, events = runtime.submit_watcher('ai', 'complete', authority_epoch=0)
        with patch.object(runtime_ops, '_srv', return_value=host):
            runtime_ops._runtime_legacy_effects('run-1', events)
        self.assertIs(plan.load(self.path)['steps'][0]['close']['missing_source'], True)

    def finalizer(self, document, evidence=None):
        class Fixture(FinalizeMixin):
            def _report_from_memory(self, *args):
                return ''
        watcher = Fixture()
        watcher._plan = document
        watcher._plan_lock = threading.Lock()
        watcher.plan_file = self.path
        watcher._step_history = []
        watcher._step_started_at = time.time()
        watcher._mail_enabled = False
        watcher.args = SimpleNamespace(enforce_stop=True, task_id='run-1')
        watcher.stop_file = str(Path(self.path).with_name('stop'))
        watcher.vla = SimpleNamespace(snapshot=lambda: {})
        watcher.history = [evidence or {}]
        return watcher

    def test_finalize_rejected_target_or_cas_does_not_claim_success(self):
        for failure in ('target', 'cas'):
            document = self.create(('放苹果',))
            watcher = self.finalizer(document, {'goal_id': 'other'} if failure == 'target' else {})
            if failure == 'cas':
                plan.mutate(self.path, lambda current: current.update(task='新任务'))
            with patch('watcher.core.log'), patch.object(plan, 'close_step', wraps=plan.close_step) as close:
                watcher._finalize('complete', '完成')
            self.assertEqual(close.call_count, 1)
            self.assertEqual(watcher._step_history, [])
            self.assertNotIn('close', plan.load(self.path)['steps'][0])
            self.assertEqual(plan.load(self.path)['steps'][0]['status'], 'active')

    def test_finalize_reads_monitor_outside_lock_and_records_success(self):
        watcher = self.finalizer(self.create(('放苹果',)))
        def read(*a, **kw):
            self.assertFalse(watcher._plan_lock.locked())
            return None
        with patch.object(memory_l1, 'latest_monitor', side_effect=read) as monitor, patch('watcher.core.log'):
            watcher._finalize('complete', '完成')
        self.assertEqual(monitor.call_count, 1)
        self.assertEqual(len(watcher._step_history), 1)

    def test_concurrent_plan_view_never_observes_empty_steps(self):
        class SharedPlan(dict):
            def clear(self):
                super().clear()
                time.sleep(.005)
        document = SharedPlan(self.create(tuple('步骤%d' % i for i in range(25))))
        class Reader(JudgeTextMixin):
            def _refresh_plan_if_changed(self):
                pass
        reader = Reader()
        reader._plan, reader._plan_lock = document, threading.Lock()
        stopped, ready, errors = threading.Event(), threading.Event(), []
        def read():
            ready.set()
            while not stopped.is_set():
                try:
                    if not reader._plan_view()['steps']:
                        errors.append('empty')
                except KeyError:
                    errors.append('missing')
        thread = threading.Thread(target=read)
        thread.start()
        ready.wait(2)
        try:
            for index in range(25):
                if index == 5:
                    plan.mutate(self.path, lambda current: current.update(task='并发编辑'))
                    self.assertEqual(plan.close_step(self.path, document, 'complete'), (None, None))
                plan.close_step(self.path, document, 'complete', advance=True)
        finally:
            stopped.set()
            thread.join(5)
        self.assertFalse(errors)

    def test_monitor_never_falls_back_to_previous_step(self):
        inbox = Path(self.path).with_name('monitor_inbox.jsonl')
        row = {'event': 'progress', 'tier': 'mid', 'task_id': 'run-1', 'ts_unix_ms': 15000,
               'summary': '上一步', 'step_id': 1, 'observed_from': 12}
        inbox.write_text(json.dumps(row))
        self.assertIsNone(memory_l1.latest_monitor(self.path, task_id='run-1', before=20,
                                                  step_id=2, step_started_at=10))
        row.pop('step_id')
        inbox.write_text(json.dumps(row))
        self.assertIsNone(memory_l1.latest_monitor(self.path, task_id='run-1', before=20,
                                                  step_id=2, step_started_at=13))
        self.assertEqual(memory_l1.latest_monitor(self.path, task_id='run-1', before=20,
                                                  step_id=2, step_started_at=10)['text'], '上一步')

    def test_projection_field_switches_and_dual_budget(self):
        document = self.create(('放苹果', '放香蕉', '放橘子', '结束'))
        events = []
        for _ in range(3):
            closed, _ = plan.advance(self.path, document)
            events.append(memory_l1.close_event(closed['close']))
        full = memory_l1.working_memory(document, events)
        self.assertNotIn('task', full)
        self.assertEqual(memory_l1.working_memory(document, fields={'task'})['task'], '收拾水果')
        self.assertNotIn('active_step', memory_l1.working_memory(document, fields=set()))
        capped = memory_l1.working_memory(document, events, max_tokens=memory_l1.estimate_tokens(full) - 20)
        self.assertLessEqual(memory_l1.estimate_tokens(capped), capped['budget']['limit_tokens'])
        self.assertIn('recent_events', capped['budget']['truncated'])
        self.assertEqual(len(capped['completed_steps']), 3)
        by_bytes = memory_l1.working_memory(document, events, max_bytes=900)
        self.assertLessEqual(len(json.dumps(by_bytes, ensure_ascii=False, separators=(',', ':')).encode()), 900)
        self.assertEqual(by_bytes['budget']['truncated'], ['recent_events', 'completed_steps'])
        self.assertEqual(memory_l1.estimate_tokens('中文 hello world'), 4)
        self.assertIn('document', memory_l1.working_memory(None)['budget']['missing'])

    def test_override_emits_once_after_commit_and_preserves_original(self):
        document = self.create()
        first, _ = plan.advance(self.path, document, evidence={'judge': 'model', 'event_id': 'model-result'})
        original = copy.deepcopy(first['close'])
        prior_revision = document['revision']
        observed = []
        def emit(row):
            observed.append(row)
            disk = plan.load(self.path)
            self.assertEqual(disk['revision'], prior_revision + 1)
            self.assertEqual(disk['steps'][0]['close_overrides'], [row['close']])
            self.assertEqual(disk['steps'][0]['close'], original)
        updated, _ = plan.override_close(self.path, document, 'error',
                                         {'step_id': 1, 'reason': '人工撤销', 'judge': 'model'}, emit=emit)
        self.assertEqual(updated['close'], original)
        receipt = updated['close_overrides'][0]
        self.assertEqual(receipt['supersedes'], original['close_id'])
        self.assertEqual(receipt['judge'], 'human')
        self.assertEqual(receipt['plan_revision'], prior_revision + 1)
        self.assertEqual(document['active'], 2)
        self.assertEqual(observed, [{**memory_l1.close_event(receipt), 'kind': 'human.close_override',
                                    'supersedes': original['close_id'],
                                    'override_event_id': receipt['override_event_id']}])
        self.assertEqual(observed[0]['source_event_id'], receipt['override_event_id'])
        self.assertNotEqual(observed[0]['event_id'], observed[0]['override_event_id'])
        self.assertEqual(memory_l1.close_event(original)['source_event_id'], 'model-result')
        self.assertEqual(memory_l1.close_event(original)['event_id'], original['close_id'])
        with self.assertRaises(plan.PlanCloseConflict) as raised:
            plan.close_step(self.path, document, 'complete', evidence={'step_id': 1})
        self.assertEqual(raised.exception.close_id, receipt['close_id'])
        self.assertEqual(memory_l1.working_memory(document)['completed_steps'][0]['close_id'], receipt['close_id'])

    def test_override_default_log_has_one_committed_close_event(self):
        document = self.create(('放苹果',))
        first, _ = plan.close_step(self.path, document, 'complete', evidence={'judge': 'model'})
        original = copy.deepcopy(first['close'])
        plan.override_close(self.path, document, 'error', {'event_id': 'human-confirm'})
        rows = [json.loads(line) for line in (Path(self.path).parent / 'watcher.log').read_text().splitlines()]
        receipt = plan.load(self.path)['steps'][0]['close_overrides'][0]
        self.assertEqual(rows, [{**memory_l1.close_event(receipt), 'kind': 'human.close_override',
                                'supersedes': original['close_id'],
                                'override_event_id': receipt['override_event_id']}])
        self.assertEqual(rows[0]['source_event_id'], 'human-confirm')
        self.assertEqual(plan.load(self.path)['steps'][0]['close'], original)

    def test_override_cas_or_write_failure_publishes_nothing(self):
        for failure in ('cas', 'write'):
            for sink in ('emit', 'watcher.log'):
                with self.subTest(failure=failure, sink=sink):
                    document = self.create(('放苹果',))
                    first, _ = plan.close_step(self.path, document, 'complete', evidence={'judge': 'model'})
                    log = Path(self.path).parent / 'watcher.log'
                    original_log = json.dumps(memory_l1.close_event(first['close'])) + '\n'
                    log.write_text(original_log)
                    if failure == 'cas':
                        plan.mutate(self.path, lambda current: current.update(task='改名'))
                    before = plan.load(self.path)
                    emit = Mock() if sink == 'emit' else None
                    # 写盘失败发生在 apply 已构造收据之后，覆盖提交前泄漏事件的路径。
                    with patch.object(plan.os, 'replace', side_effect=OSError('disk')) as replace:
                        self.assertEqual(plan.override_close(self.path, document, 'error', {}, emit=emit), (None, None))
                    self.assertEqual(replace.call_count, 1 if failure == 'write' else 0)
                    if emit is not None:
                        emit.assert_not_called()
                    self.assertEqual(log.read_text(), original_log)
                    self.assertEqual(plan.load(self.path), before)
                    self.assertEqual(document, before)

    def test_override_audit_failure_keeps_committed_receipt(self):
        document = self.create(('放苹果',))
        first, _ = plan.close_step(self.path, document, 'complete', evidence={'judge': 'model'})
        original = copy.deepcopy(first['close'])
        emit = Mock(side_effect=OSError('audit disk'))
        updated, _ = plan.override_close(self.path, document, 'error', {}, emit=emit)
        emit.assert_called_once()
        self.assertEqual(updated['close'], original)
        self.assertEqual(updated, plan.load(self.path)['steps'][0])
        self.assertEqual(updated['close_overrides'][0]['supersedes'], original['close_id'])

    def test_stale_snapshot_reports_existing_receipt_after_cas_refresh(self):
        document = self.create(('放苹果',))
        stale = copy.deepcopy(document)
        closed, _ = plan.close_step(self.path, document, 'complete', evidence={'judge': 'model'})
        with self.assertRaises(plan.PlanCloseConflict) as raised:
            plan.close_step(self.path, stale, 'error', evidence={'judge': 'human'})
        self.assertEqual(raised.exception.close_id, closed['close']['close_id'])

    def test_human_http_handlers_return_close_conflict_metadata(self):
        from domains import human_judge
        document = self.create(('放苹果',))
        closed, _ = plan.close_step(self.path, document, 'complete', evidence={'judge': 'model'})
        host, _ = self.host(document)
        snap = {'active_task_id': 'run-1', 'active_watcher_type': 'human', 'active_enforce_stop': True}
        host._snapshot = lambda: snap
        host._fresh_plan_target = lambda snap: ('base', 1, None, (), None)
        host._human_streak_lock = threading.RLock()
        with patch.object(human_judge, '_srv', return_value=host):
            for response, status in [human_judge._verdict_payload('error', '人工复核', step=1),
                                     human_judge._human_assist_payload('complete', '', step=1)]:
                self.assertEqual(status, 409)
                self.assertEqual({key: response[key] for key in ('close_id', 'verdict', 'judge')},
                                 {key: closed['close'][key] for key in ('close_id', 'verdict', 'judge')})
            self.assertEqual(human_judge._sync_human_complete_plan('run-1', step=1, snap=snap)['code'],
                             'plan_close_conflict')

    def test_runtime_api_accepts_both_review_id_names(self):
        for key in ('review_event_id', 'event_id'):
            document = self.create()
            host, runtime = self.host(document)
            event_id = "historical-review-1"
            body = {'expected_revision': runtime.snapshot().revision, 'authority_epoch': 0,
                    'expected_plan_revision': document['revision'], 'step': 1, 'correction_episode': None,
                    'state': 'complete', key: event_id}
            with patch.object(runtime_ops, '_srv', return_value=host):
                response, status = runtime_ops._runtime_operation_payload_locked('run-1', 'decision', body)
            self.assertEqual(status, 200, response)
            self.assertEqual(plan.load(self.path)['steps'][0]['close']['source_event_id'], event_id)

    def test_human_observation_timestamps_and_supplied_monitor_are_preserved(self):
        document = self.create(('放苹果',))
        with patch.object(memory_l1, 'latest_monitor') as monitor:
            closed, _ = plan.close_step(self.path, document, 'complete', evidence={
                'triggered_at_unix_ms': 123, 'confirmed_at_unix_ms': 456, 'monitor_narration': None})
        monitor.assert_not_called()
        self.assertEqual(closed['close']['observation']['triggered_at_unix_ms'], 123)
        self.assertEqual(closed['close']['observation']['confirmed_at_unix_ms'], 456)

    def test_step_mixin_reads_monitor_outside_lock(self):
        class Fixture(StepMixin):
            def _refresh_plan_if_changed(self):
                pass
        watcher = Fixture()
        watcher._plan = self.create()
        watcher._plan_lock = threading.Lock()
        watcher.plan_file = self.path
        watcher._step_started_at = time.time()
        watcher._step_history = []
        watcher.args = SimpleNamespace(task_id='run-1')
        watcher._set_initial_target = Mock()
        watcher._send_step_mail = Mock()
        def monitor(*args, **kwargs):
            self.assertFalse(watcher._plan_lock.locked())
            return None
        with patch.object(memory_l1, 'latest_monitor', side_effect=monitor), patch('watcher.core.log'):
            self.assertTrue(watcher._advance_step({'seq': 1}, '完成'))
        self.assertEqual(len(watcher._step_history), 1)

    def test_monitor_envelopes_copy_only_known_instruction_context(self):
        from memory_lane import MemoryLane
        lane = MemoryLane(instruction='放苹果', vlm_base_url='', vlm_model='', vlm_api_key='',
                          thinking=lambda *a: False, robot_address='', stop_file=Path(self.tmp.name)/'stop',
                          frame_provider=lambda n: [], instruction_context={
                              'step_id': 1, 'goal_id': 'goal-1', 'correction_episode': 2})
        old_context = dict(lane._instruction_context)
        lane.set_instruction('放香蕉', instruction_context={'step_id': 2, 'goal_id': 'goal-2'})
        progress = lane._progress_mail('mid', '摘要', instruction_context=old_context)
        alert = lane._alert_mail([{'rule': '规则'}], '放苹果', 1, '摘要', instruction_context=old_context)
        for envelope in (progress, alert):
            for key, value in old_context.items():
                self.assertEqual(envelope[key], value)
        lane.set_instruction('未知')
        self.assertNotIn('step_id', lane._progress_mail('mid', '无上下文'))


if __name__ == '__main__':
    unittest.main()
