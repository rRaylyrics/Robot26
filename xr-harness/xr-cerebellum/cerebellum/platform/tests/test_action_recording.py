"""Action-window core regression: non-blocking observer, bounds, clocks."""
import sys
import threading
import time
import unittest
from collections import deque
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import action_recording  # noqa: E402


class _Num:
    def __init__(self, value):
        self.number_value = value


class _Str:
    def __init__(self, value):
        self.string_value = value
        self.kind = "string_value"

    def WhichOneof(self, _name):
        return self.kind


class _BadNum:
    def __init__(self, kind="string_value"):
        self.number_value = 0
        self.kind = kind

    def WhichOneof(self, _name):
        return self.kind


class _Struct:
    def __init__(self, **fields):
        self.fields = fields


class _Action:
    def __init__(self, request_id="req-1", status="running", steps=0,
                 action_id="", result=None):
        self.request_id = request_id
        self.action_id = action_id
        self.status = status
        self.published_steps = steps
        self.result = result or _Struct()


class _Event:
    def __init__(self, kind, action):
        self.type = kind
        self.action = action


class _Input:
    def __init__(self, request_id="req-1", stream_id=""):
        self.request_id = request_id
        self.chunk = type("Chunk", (), {"stream_id": stream_id})()


class _Clock:
    def __init__(self, value=0):
        self.value = int(value)

    def __call__(self):
        return self.value


def _frame(index, receipt, *, source="same", clock_id="", size=10):
    return action_recording.BufferedFrame(
        frame_id=f"f-{index}", receipt_ms=int(receipt),
        source_timestamp_ms=(int(receipt) if source == "same" else source),
        clock_id=clock_id, payload={"index": index}, size_bytes=size)


def _sink():
    rows = []
    return rows, rows.append


class NoActionAndLifecycleTests(unittest.TestCase):
    def test_skip_enabled_never_persists_unproven_frames(self):
        clock = _Clock(0)
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink, max_frames=20)
        for i in range(100):
            clock.value = i * 1000
            buf.add_frame(_frame(i, clock.value))
        closed = buf.close(ended_ms=clock.value)
        self.assertEqual(rows, [])
        self.assertEqual(closed["state"], "waiting_for_action_evidence")
        self.assertTrue(closed["truncated"])
        self.assertGreater(closed["stats"]["evicted_frames"], 0)
        self.assertEqual(closed["stats"]["buffered_frames"], 0)
        self.assertEqual(closed["discarded_frames"],
                         closed["stats"]["discarded_frames"])
        self.assertGreater(closed["discarded_frames"], 0)

    def test_skip_disabled_keeps_every_frame(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=False, now_ms=_Clock(0), sink=sink)
        for i in range(10):
            self.assertTrue(buf.add_frame(_frame(i, i * 100)))
        closed = buf.close(ended_ms=1000)
        self.assertEqual(len(rows), 10)
        self.assertEqual(closed["state"], "full")
        self.assertEqual(closed["stats"]["committed_frames"], 10)

    def test_close_blocks_further_frames_and_events(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(1000), sink=sink)
        buf.close(ended_ms=1000)
        self.assertFalse(buf.add_frame(_frame(1, 1000)))
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        report = buf.report(ended_ms=1000)
        self.assertGreaterEqual(report["stats"]["after_close_events"], 1)
        self.assertEqual(report["buffered_frames"], 0)
        self.assertEqual(rows, [])


class NonBlockingObserverTests(unittest.TestCase):
    def test_observe_returns_while_sink_is_blocked(self):
        clock = _Clock(1000)
        entered, release = threading.Event(), threading.Event()

        def slow_sink(_record):
            entered.set()
            release.wait(2.0)

        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=slow_sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        worker = threading.Thread(
            target=lambda: buf.add_frame(_frame(1, 1500)))
        worker.start()
        self.assertTrue(entered.wait(1.0))
        started = time.monotonic()
        buf.observe("ep", "event", _Event("progress", _Action(steps=3)))
        elapsed = time.monotonic() - started
        release.set()
        worker.join(3.0)
        self.assertLess(elapsed, 0.2)

    def test_report_does_not_wait_for_a_blocked_sink(self):
        clock = _Clock(1000)
        entered, release = threading.Event(), threading.Event()

        def slow_sink(_record):
            entered.set()
            release.wait(2.0)

        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=slow_sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        worker = threading.Thread(
            target=lambda: buf.add_frame(_frame(1, 1500)))
        worker.start()
        try:
            self.assertTrue(entered.wait(1.0))
            started = time.monotonic()
            report = buf.report(ended_ms=2000)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertEqual(report["buffered_frames"], 1)
        finally:
            release.set()
            worker.join(3.0)

    def test_observer_queue_overflow_is_auditable(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(0), sink=sink, event_queue_size=2)
        for i in range(5):
            buf.observe("ep", "event",
                        _Event("progress", _Action(request_id=f"r{i}", steps=1)))
        report = buf.report()
        self.assertEqual(report["stats"]["event_dropped"], 3)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["event_queue_depth"], 0)  # report drained both

    def test_observer_never_raises_on_bad_message(self):
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(0), sink=lambda _r: None)
        buf.observe("ep", "event", object())
        self.assertGreaterEqual(buf.report()["stats"]["ignored_events"], 1)


class CanonicalCursorTests(unittest.TestCase):
    def test_confirmed_executed_steps_and_command_clock_aliases(self):
        rows, sink = _sink()
        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        result = _Struct(confirmed_executed_steps=_Num(1),
                         command_clock_id=_Str("cmd-clock"))
        first = _Action(steps=None, result=result)
        first.published_steps = None
        buf.observe("ep", "event", _Event("progress", first))
        clock.value = 2000
        second = _Action(steps=None, result=_Struct(
            confirmed_executed_steps=_Num(2),
            command_time_source=_Str("cmd-clock")))
        second.published_steps = None
        buf.observe("ep", "event", _Event("progress", second))
        buf.drain_events()
        self.assertTrue(buf._windows)
        self.assertEqual(buf._windows[0]["time_basis"], "receipt")
        self.assertFalse(buf.add_frame(_frame(1, 1500)) is False)


class LongThinkingTests(unittest.TestCase):
    def test_two_action_segments_only_gap_skipped(self):
        clock = _Clock(0)
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=100, post_roll_ms=100, max_frames=2000)
        for i in range(600):
            clock.value = i * 100
            buf.add_frame(_frame(i, clock.value))
        clock.value = 60000
        buf.observe("ep", "event", _Event("progress", _Action(steps=10)))
        clock.value = 60500
        buf.observe("ep", "event", _Event("progress", _Action(steps=11)))
        for i in range(600, 610):
            clock.value = i * 100
            buf.add_frame(_frame(i, clock.value))
        for i in range(610, 890):
            clock.value = i * 100
            buf.add_frame(_frame(i, clock.value))
        clock.value = 90000
        buf.observe("ep", "event", _Event("progress", _Action(steps=12)))
        for i in range(890, 910):
            clock.value = i * 100
            buf.add_frame(_frame(i, clock.value))
        closed = buf.close(ended_ms=95000)
        kept = sorted(int(row["frame_id"].split("-")[1]) for row in rows)
        self.assertTrue(any(index < 600 for index in kept))
        self.assertFalse(any(610 <= index < 889 for index in kept))
        self.assertTrue(any(890 <= index < 910 for index in kept))
        self.assertEqual(len(kept), len(set(kept)))
        self.assertFalse(closed["physical"])
        self.assertEqual(closed["state"], "committed")

    def test_repeated_progress_counter_never_records_rtc_idle(self):
        clock = _Clock(0)
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink, max_frames=1000)
        buf.observe("ep", "event", _Event("progress", _Action(steps=7)))
        for i in range(60):
            clock.value = 1000 + i * 1000
            buf.add_frame(_frame(i, clock.value))
            buf.observe("ep", "event", _Event("progress", _Action(steps=7)))
        closed = buf.close(ended_ms=clock.value)
        self.assertEqual(rows, [])
        self.assertEqual(closed["stats"]["repeated_progress"], 60)
        self.assertEqual(closed["state"], "waiting_for_action_evidence")


class WindowValidationTests(unittest.TestCase):
    def test_huge_end_is_rejected_or_clamped(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.register_clock_offset("cam", 0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(10 ** 15),
            clock_id=_Str("cam")))))
        self.assertFalse(buf.add_frame(_frame(1, 10 ** 9, clock_id="cam")))
        report = buf.close(ended_ms=10000)
        self.assertEqual(rows, [])
        self.assertGreaterEqual(report["stats"]["invalid_windows"], 1)

    def test_moderate_future_end_is_clamped_to_skew(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0, max_clock_skew_ms=5000)
        buf.register_clock_offset("cam", 0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(200000),
            clock_id=_Str("cam")))))
        self.assertFalse(buf.add_frame(_frame(1, 100000, clock_id="cam")))
        report = buf.close(ended_ms=10000)
        self.assertEqual(rows, [])
        self.assertGreaterEqual(report["stats"]["clamped_windows"], 1)
        for window in report["windows"]:
            self.assertLessEqual(window["end_ms"], 15001)

    def test_first_equals_last_single_tick_window_is_kept(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(2000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.register_clock_offset("cam", 0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(1000),
            clock_id=_Str("cam")))))
        self.assertTrue(buf.add_frame(_frame(1, 1000, clock_id="cam")))
        closed = buf.close(ended_ms=2000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(closed["stats"]["invalid_windows"], 0)

    def test_zero_default_timestamp_is_not_a_window(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(2000), sink=sink)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(0),
            last_command_unix_ms=_Num(0),
            clock_id=_Str("cam")))))
        report = buf.report()
        self.assertEqual(report["windows"], [])
        self.assertGreaterEqual(report["stats"]["invalid_windows"], 1)

    def test_non_numeric_struct_values_are_not_zero_timestamps(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(2000), sink=sink)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_BadNum("string_value"),
            last_command_unix_ms=_BadNum("bool_value"),
            clock_id=_Str("cam")))))
        report = buf.report()
        self.assertGreaterEqual(report["stats"]["invalid_windows"], 1)
        self.assertEqual(report["windows"], [])

    def test_same_source_clock_matches_without_offset_guess(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(9000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(2000),
            clock_id=_Str("cam")))))
        self.assertTrue(buf.add_frame(
            _frame(1, 6500, source=1500, clock_id="cam")))
        closed = buf.close(ended_ms=9000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["match"], "source_clock_same")
        self.assertEqual(rows[0]["source_timestamp_ms"], 1500)
        self.assertEqual(rows[0]["output_ts_ms"], 6500)
        self.assertEqual(closed["stats"]["chunk_windows"], 1)

    def test_different_clock_without_calibration_stays_unresolved(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(9000), sink=sink)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(2000),
            clock_id=_Str("cam")))))
        self.assertFalse(buf.add_frame(
            _frame(1, 6500, source=1500, clock_id="other")))
        report = buf.close(ended_ms=9000)
        self.assertEqual(rows, [])
        self.assertEqual(len(report["pending_windows"]), 1)
        self.assertTrue(report["degraded"])

    def test_valid_receipt_fields_win_over_bad_source_fields(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(10 ** 15),
            last_command_unix_ms=_Num(10 ** 15),
            first_receipt_unix_ms=_Num(1000),
            last_receipt_unix_ms=_Num(2000),
            clock_id=_Str("cam")))))
        self.assertTrue(buf.add_frame(_frame(1, 1500, clock_id="cam")))
        closed = buf.close(ended_ms=10000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["match"], "receipt")
        self.assertEqual(closed["stats"]["invalid_windows"], 0)

    def test_invalid_receipt_pair_cannot_bypass_source_span_validation(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(10 ** 12),
            first_receipt_unix_ms=_Num(1000),
            last_receipt_unix_ms=_Num(10 ** 6),
            clock_id=_Str("cam")))))
        self.assertFalse(buf.add_frame(
            _frame(1, 10 ** 6, clock_id="cam")))
        report = buf.close(ended_ms=10000)
        self.assertEqual(rows, [])
        self.assertEqual(report["pending_windows"], [])
        self.assertGreaterEqual(report["stats"]["invalid_windows"], 1)

    def test_source_span_beyond_max_window_is_invalid(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0, max_window_ms=1000)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(10 ** 9),
            clock_id=_Str("cam")))))
        self.assertFalse(buf.add_frame(
            _frame(1, 5000, source=1500, clock_id="cam")))
        report = buf.close(ended_ms=10000)
        self.assertEqual(rows, [])
        self.assertEqual(report["pending_windows"], [])
        self.assertGreaterEqual(report["stats"]["invalid_windows"], 1)

    def test_calibrated_window_receipt_fallback_is_marked(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.register_clock_offset("cam", 5000)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(2000),
            clock_id=_Str("cam")))))
        frame = action_recording.BufferedFrame(
            "f-no-source", receipt_ms=6500, source_timestamp_ms=None,
            clock_id="", payload={}, size_bytes=1)
        self.assertTrue(buf.add_frame(frame))
        buf.close(ended_ms=10000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["match"],
                         "source_calibrated_receipt_fallback")


class BoundsAndAccountingTests(unittest.TestCase):
    def test_oversized_frame_is_not_reported_as_committed(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(0), sink=sink, max_bytes=25)
        self.assertFalse(buf.add_frame(_frame(1, 100, size=100)))
        report = buf.close(ended_ms=1000)
        self.assertEqual(rows, [])
        self.assertEqual(report["stats"]["evicted_frames"], 1)
        self.assertEqual(report["stats"]["committed_frames"], 0)

    def test_duplicate_frame_id_above_4096_buffer_cannot_be_written_twice(self):
        rows, sink = _sink()
        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink, max_frames=5000)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        frame = _frame(1, 1500)
        self.assertTrue(buf.add_frame(frame))
        self.assertFalse(buf.add_frame(frame))
        report = buf.close(ended_ms=2000)
        self.assertEqual(report["stats"]["duplicate_frames"], 1)
        self.assertEqual(len(rows), 1)

    def test_pending_windows_are_bounded(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(100000), sink=sink,
            max_pending_windows=8)
        for i in range(20):
            clock = type("S", (), {"string_value": f"clock-{i}"})()
            buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
                first_command_unix_ms=_Num(1000 + i),
                last_command_unix_ms=_Num(1001 + i),
                clock_id=clock))))
        report = buf.report()
        self.assertEqual(len(report["pending_windows"]), 8)
        self.assertEqual(report["pending_overflow"], 12)
        self.assertTrue(report["truncated"])

    def test_progress_and_terminal_state_are_bounded(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(1000), sink=sink,
            max_state_entries=4)
        for i in range(20):
            buf.observe("ep", "event",
                        _Event("progress", _Action(request_id=f"r{i}", steps=1)))
            buf.observe("ep", "event",
                        _Event("failed", _Action(request_id=f"r{i}",
                                                 status="failed", steps=1)))
        report = buf.report()
        self.assertLessEqual(len(buf._progress), 4)
        self.assertLessEqual(len(buf._terminals), 4)
        self.assertGreater(report["state_overflow"], 0)

    def test_clock_offsets_are_bounded(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(1000), sink=sink,
            max_state_entries=4)
        for i in range(10):
            buf.register_clock_offset(f"clock-{i}", i)
        self.assertLessEqual(len(buf._clock_offsets), 4)
        self.assertGreater(buf.report()["state_overflow"], 0)

    def test_pending_promotion_counts_late_window_once(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(9000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(2000),
            clock_id=_Str("cam")))))
        self.assertEqual(buf.report()["stats"]["chunk_windows"], 1)
        buf.register_clock_offset("cam", 0)
        report = buf.close(ended_ms=9000)
        self.assertEqual(report["stats"]["chunk_windows"], 1)
        self.assertEqual(report["stats"]["late_windows"], 1)

    def test_sink_failure_is_auditable_and_retryable(self):
        rows = []
        calls = {"n": 0}

        def sink(record):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("disk full")
            rows.append(record)

        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        self.assertFalse(buf.add_frame(_frame(1, 1500)))
        self.assertEqual(buf.report()["stats"]["sink_errors"], 1)
        self.assertTrue(buf.drain() >= 1)
        self.assertEqual(len(rows), 1)

    def test_failed_sink_does_not_report_committed_ranges_on_close(self):
        calls = {"n": 0}

        def sink(_record):
            calls["n"] += 1
            raise RuntimeError("disk full")

        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        self.assertFalse(buf.add_frame(_frame(1, 1500)))
        closed = buf.close(ended_ms=2000)
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(closed["committed_receipt_ranges"], [])
        self.assertEqual(closed["committed_source_ranges"], [])
        self.assertEqual(closed["stats"]["committed_frames"], 0)
        self.assertEqual(closed["discarded_frames"], 1)

    def test_sink_retry_reuses_record_id_and_commits_ranges_after_success(self):
        records = []

        def sink(record):
            records.append(record)
            if len(records) == 1:
                raise RuntimeError("disk full")

        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        self.assertFalse(buf.add_frame(_frame(1, 1500)))
        self.assertEqual(buf.report()["committed_receipt_ranges"], [])
        self.assertGreaterEqual(buf.drain(), 1)
        self.assertEqual([row["record_id"] for row in records], ["f-1", "f-1"])
        self.assertEqual(buf.report()["committed_receipt_ranges"],
                         [[1500, 1501]])

    def test_archived_mapping_overflow_is_counted(self):
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=lambda _r: None)
        for i in range(600):
            buf._archive_window_locked({
                "start_ms": i * 2,
                "end_ms": i * 2 + 1,
                "source_start_ms": i * 2,
                "source_end_ms": i * 2 + 1,
                "time_basis": "source_calibrated",
                "evidence_kind": action_recording.EVIDENCE_CHUNK_WINDOW,
            })
        report = buf.report()
        self.assertEqual(
            len(report["output_timeline"]["source_output_mappings"]), 512)
        self.assertEqual(report["archived_mapping_overflow"], 88)
        self.assertTrue(report["truncated"])

    def test_uncertain_history_overflow_is_counted(self):
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=lambda _r: None)
        for i in range(80):
            buf._record_uncertain_locked(
                f"r{i}", i * 10, i * 10 + 5, reason="transport_loss")
        report = buf.report()
        self.assertEqual(len(report["uncertain_attempts"]), 64)
        self.assertEqual(report["uncertain_overflow"], 16)
        self.assertTrue(report["truncated"])

    def test_dedupe_window_tracks_exact_last_ids_without_stale_entries(self):
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(2000), sink=lambda _r: None,
            max_frames=100)
        buf._dedupe_limit = 4
        buf._seen_frame_ids = deque(maxlen=4)
        buf._seen_frame_id_set.clear()
        for i in range(8):
            buf._remember_frame_id_locked(f"u{i}")
        self.assertEqual(list(buf._seen_frame_ids),
                         ["u4", "u5", "u6", "u7"])
        self.assertEqual(buf._seen_frame_id_set,
                         {"u4", "u5", "u6", "u7"})

    def test_output_timeline_reports_kept_and_removed_ranges(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(10000), sink=sink,
            started_ms=0, pre_roll_ms=0, post_roll_ms=0)
        buf.register_clock_offset("cam", 0)
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(2000),
            clock_id=_Str("cam")))))
        buf.add_frame(_frame(1, 1500, clock_id="cam"))
        report = buf.close(ended_ms=10000)
        timeline = report["output_timeline"]
        self.assertEqual(timeline["kept_ranges"],
                         [{"start_ms": 1000, "end_ms": 2001}])
        self.assertEqual(timeline["removed_ranges"],
                         [{"start_ms": 0, "end_ms": 1000},
                          {"start_ms": 2001, "end_ms": 10000}])
        self.assertEqual(timeline["source_output_mappings"][0]["source_start_ms"],
                         1000)
        self.assertFalse(report["physical"])


class TerminalAndUncertainTests(unittest.TestCase):
    def test_post_terminal_progress_does_not_reopen_idle(self):
        clock = _Clock(1000)
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=100, max_frames=100)
        buf.observe("ep", "event", _Event("progress", _Action(steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(steps=2)))
        buf.observe("ep", "event", _Event("failed", _Action(status="failed", steps=2)))
        clock.value = 5000
        buf.add_frame(_frame(99, 5000))
        clock.value = 10000
        buf.observe("ep", "event", _Event("progress", _Action(steps=3)))
        closed = buf.close(ended_ms=10000)
        self.assertEqual(rows, [])
        self.assertFalse(any(window["end_ms"] > 3000
                             for window in closed["windows"]))
        self.assertGreaterEqual(closed["stats"]["post_terminal_progress"], 1)

    def test_late_progress_after_terminal_eviction_does_not_open_window(self):
        clock = _Clock(1000)
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=0, max_state_entries=2)
        buf.observe("ep", "event", _Event("progress", _Action(
            request_id="req-1", steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(
            request_id="req-1", steps=2)))
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-1", status="failed", steps=2)))
        clock.value = 3000
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-2", status="failed")))
        clock.value = 4000
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-3", status="failed")))
        self.assertNotIn("req-1", buf._terminals)
        clock.value = 5000
        buf.observe("ep", "event", _Event("progress", _Action(
            request_id="req-1", steps=3)))
        clock.value = 5500
        buf.observe("ep", "event", _Event("progress", _Action(
            request_id="req-1", steps=4)))
        report = buf.close(ended_ms=6000)
        self.assertEqual(rows, [])
        self.assertFalse(any(window["end_ms"] > 2001
                             for window in report["windows"]))
        self.assertGreaterEqual(report["stats"]["post_terminal_progress"], 2)
        self.assertGreater(report["state_overflow"], 0)

    def test_failed_with_publish_keeps_bounded_uncertain_attempt(self):
        rows, sink = _sink()
        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            max_uncertain_ms=4000)
        buf.observe("ep", "publish", _Input(request_id="req-f"))
        clock.value = 3000
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-f", status="failed")))
        report = buf.report()
        self.assertEqual(report["state"], "uncertain_attempts")
        self.assertEqual(len(report["uncertain_attempts"]), 1)
        start, end = report["uncertain_receipt_ranges"][0]
        self.assertLessEqual(end - start, 4000)
        self.assertFalse(report["physical"])
        self.assertFalse(buf.add_frame(_frame(1, 1500)))

    def test_success_without_publish_records_zero(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(2000), sink=sink)
        buf.observe("ep", "event", _Event("succeeded", _Action(
            status="succeeded")))
        report = buf.close(ended_ms=2000)
        self.assertEqual(rows, [])
        self.assertEqual(report["uncertain_attempts"], [])
        self.assertEqual(report["state"], "waiting_for_action_evidence")

    def test_partial_window_failure_keeps_bounded_uncertain_tail(self):
        rows, sink = _sink()
        clock = _Clock(1000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink,
            pre_roll_ms=0, post_roll_ms=0, max_uncertain_ms=4000)
        buf.observe("ep", "publish", _Input(request_id="req-p"))
        buf.observe("ep", "event", _Event("progress", _Action(
            request_id="req-p", steps=1)))
        clock.value = 2000
        buf.observe("ep", "event", _Event("progress", _Action(
            request_id="req-p", steps=2)))
        clock.value = 5000
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-p", status="failed")))
        report = buf.report()
        self.assertEqual(len(report["windows"]), 1)
        self.assertEqual(len(report["uncertain_attempts"]), 1)
        start, end = report["uncertain_receipt_ranges"][0]
        self.assertGreaterEqual(start, 2000)
        self.assertLessEqual(end - start, 4000)
        self.assertTrue(report["degraded"])
        self.assertFalse(buf.add_frame(_frame(1, 4500)))

    def test_failed_with_source_window_commits_uncertain_frames_once(self):
        rows, sink = _sink()
        clock = _Clock(2000)
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=clock, sink=sink, max_frames=10)
        for index in range(3):
            buf.add_frame(action_recording.BufferedFrame(
                f"u-{index}", receipt_ms=2000 + index,
                source_timestamp_ms=1000 + index * 100,
                clock_id="cam", payload={}, size_bytes=1))
        buf.observe("ep", "publish", _Input(request_id="req-u"))
        clock.value = 3000
        result = _Struct(
            first_command_unix_ms=_Num(1000),
            last_command_unix_ms=_Num(1200),
            clock_id=_Str("cam"))
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-u", status="failed", result=result)))
        buf.drain()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["uncertain"] and not row["confirmed"]
                            for row in rows))
        self.assertEqual({row["time_basis"] for row in rows},
                         {"uncertain_source_clock"})
        report = buf.report()
        self.assertEqual(report["state"], "uncertain_committed")
        self.assertEqual(report["uncertain_committed_frames"], 3)
        self.assertGreaterEqual(report["uncertain_coverage"]["source_ranges"][0][0],
                                1000)
        # Replayed terminal is recorded once; no duplicate frame commit.
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-u", status="failed", result=result)))
        buf.drain()
        self.assertEqual(len(rows), 3)
        self.assertGreaterEqual(report["stats"]["uncertain_attempts"], 1)

    def test_confirmed_and_uncertain_overlap_do_not_double_commit(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(3000), sink=sink,
            pre_roll_ms=0, post_roll_ms=0)
        buf.add_frame(action_recording.BufferedFrame(
            "c-0", 2000, 1000, "cam", {}, 1))
        buf.observe("ep", "event", _Event("chunk_window", _Action(result=_Struct(
            first_command_unix_ms=_Num(1000), last_command_unix_ms=_Num(1000),
            clock_id=_Str("cam")))))
        buf.drain()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["confirmed"])
        buf.add_frame(action_recording.BufferedFrame(
            "u-1", 2100, 1100, "cam", {}, 1))
        buf.observe("ep", "publish", _Input(request_id="req-u"))
        buf.observe("ep", "event", _Event("failed", _Action(
            request_id="req-u", status="failed", result=_Struct(
                first_command_unix_ms=_Num(1000),
                last_command_unix_ms=_Num(1200), clock_id=_Str("cam")))))
        buf.drain()
        self.assertEqual([row["frame_id"] for row in rows], ["c-0", "u-1"])
        self.assertEqual(rows[1]["uncertain"], True)

    def test_transport_loss_attempt_is_bounded_and_not_motion(self):
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=_Clock(1000), sink=sink,
            max_uncertain_ms=3000)
        buf.observe("ep", "publish", _Input(request_id="req-lost"))
        report = buf.note_transport_loss("req-lost", receipt_ms=100000)
        start, end = report["uncertain_receipt_ranges"][0]
        self.assertLessEqual(end - start, 3000)
        self.assertEqual(report["state"], "uncertain_attempts")
        self.assertEqual(rows, [])

    def test_endpoint_and_session_are_isolated(self):
        clock = _Clock(1000)
        rows, sink = _sink()
        buf = action_recording.ActionWindowBuffer(
            enabled=True, endpoint="robot-a", session_id="sess-a",
            now_ms=clock, sink=sink, pre_roll_ms=0, post_roll_ms=0)
        buf.add_frame(_frame(1, 1000))
        buf.observe("robot-b", "event", _Event("progress", _Action(steps=1)))
        buf.observe("robot-b", "event", _Event("progress", _Action(steps=2)))
        buf.observe("robot-a", "event",
                    _Event("progress", _Action("other", steps=1)))
        buf.observe("robot-a", "event",
                    _Event("progress", _Action("other", steps=2)))
        self.assertEqual(rows, [])
        buf.observe("robot-a", "event",
                    _Event("progress", _Action("sess-a", steps=1)))
        clock.value = 2000
        buf.observe("robot-a", "event",
                    _Event("progress", _Action("sess-a", steps=2)))
        buf.close(ended_ms=2000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(buf.report()["session_id"], "sess-a")


class ObserverIsolationTests(unittest.TestCase):
    def test_gateway_detaches_failing_observer_without_raising(self):
        from execution.gateway import Gateway

        gateway = Gateway(lambda: {"ep"})
        seen = []

        def good(address, direction, message):
            seen.append((address, direction))

        def bad(address, direction, message):
            raise RuntimeError("recording bug")

        gateway.add_action_observer(bad)
        gateway.add_action_observer(good)
        gateway._notify_action_observers("ep", "publish", object())
        self.assertEqual(seen, [("ep", "publish")])
        self.assertNotIn(bad, gateway._action_observers)
        self.assertIn(good, gateway._action_observers)


if __name__ == "__main__":
    unittest.main()
