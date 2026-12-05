"""Offline coverage for continuous RTC queue ownership and publication clocks."""

import collections
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import MockBackend
from controller import ActionController, ControllerBusy, SafetyConfig
from backend.pose_mixin import PoseMixin


def row(x=0.0):
    return [x, 0, 0, 0, 0, 0, 1, x, 0, 0, 0, 0, 0, 1]


class RtcStreamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = MockBackend(left_gripper=1, right_gripper=1)
        config = SafetyConfig(
            log_path=str(Path(self.temp.name) / "actions.jsonl"),
            replay_root=str(Path(self.temp.name) / "replay"),
            endpoint_hold_timeout_s=0.03, hold_duration_s=0.005,
            endpoint_hold_stable_samples=1,
        )
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}):
            self.controller = ActionController(self.backend, config)

    def tearDown(self):
        self.controller.close()
        self.temp.cleanup()

    def submit(self, request_id="one", **kwargs):
        defaults = dict(
            session_id="stream", request_id=request_id, instruction="offline",
            actions=[row(i * 0.0001) for i in range(1, 41)], anchor=row(),
            control_dt_s=0.005, interpolation=2, interpolation_mode="linear",
            first_chunk=request_id == "one", source_request_id="",
            origin_published_steps=0, prefix_steps=0,
        )
        defaults.update(kwargs)
        return self.controller.submit_rtc_chunk(**defaults)

    def wait_for(self, predicate, timeout=1.5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = self.controller.get_rtc_state("stream")
            if predicate(value):
                return value
            time.sleep(0.002)
        self.fail(f"RTC condition timed out: {value}")

    def test_anchor_is_not_repeated_and_grid_clock_has_no_extra_interval(self):
        result = self.submit(actions=[row(0.01), row(0.02)])
        self.assertEqual(result["accepted_start"], 1)
        self.assertEqual(result["accepted_end"], 5)
        result = self.controller.finish_rtc_stream("stream", drain=True)
        self.assertEqual(result["published_steps"], 4)
        self.assertFalse(result["active"])
        self.assertAlmostEqual(self.backend.arm_commands[0][0][0], 0.005)
        self.assertAlmostEqual(self.backend.arm_commands[3][0][0], 0.02)

    def test_atomic_replacement_preserves_control_prefix_without_endpoint_hold(self):
        with mock.patch.object(self.controller, "_hold_endpoint_until_reached") as hold:
            self.submit()
            self.wait_for(lambda s: s["published_steps"] >= 3)
            with self.controller._rtc_lock:
                old = list(self.controller._rtc_session["commands"])
                ack = self.submit("two", first_chunk=False, source_request_id="one",
                                  prefix_steps=50, actions=[row(0.02)] * 40)
                self.assertTrue(ack["ok"], ack)
                self.assertEqual(ack["accepted_start"], ack["load_published_steps"] + 1)
                new = self.controller._rtc_session["commands"]
                self.assertEqual(new[ack["accepted_start"]:51], old[ack["accepted_start"]:51])
                self.assertNotEqual(new[52], old[52])
            self.assertEqual(hold.call_count, 0)
            self.controller.finish_rtc_stream("stream", drain=False)
            self.assertEqual(hold.call_count, 0)

    def test_expired_prefix_and_stale_source_leave_old_queue_running(self):
        self.submit()
        self.wait_for(lambda s: s["published_steps"] >= 4)
        expired = self.submit("two", first_chunk=False, source_request_id="one", prefix_steps=1)
        self.assertFalse(expired["ok"])
        self.assertIn("protected prefix", expired["error"])
        stale = self.submit("three", first_chunk=False, source_request_id="old", prefix_steps=60)
        self.assertFalse(stale["ok"])
        state = self.controller.get_rtc_state("stream")
        self.assertEqual(state["request_id"], "one")
        self.assertTrue(state["active"])

    def test_duplicate_submit_returns_original_ack_without_replaying(self):
        ack = self.submit()
        self.wait_for(lambda s: s["published_steps"] >= 3)
        duplicate = self.submit()
        self.assertEqual(duplicate["load_published_steps"], ack["load_published_steps"])
        self.assertEqual(duplicate["accepted_start"], ack["accepted_start"])
        self.assertGreaterEqual(self.controller.get_rtc_state("stream")["published_steps"], 3)
        self.assertEqual(len(self.controller._rtc_session["acks"]), 1)

    def test_stop_before_first_submit_and_late_duplicate_cannot_resurrect(self):
        self.controller.finish_rtc_stream("stream", reason="preempt")
        result = self.submit()
        self.assertFalse(result["ok"])
        self.assertEqual(self.backend.arm_command_count, 0)
        self.assertFalse(self.backend.control_active)

    def test_stopped_session_cannot_be_reused(self):
        self.submit()
        self.controller.finish_rtc_stream("stream", reason="preempt")
        commands = self.backend.arm_command_count
        self.assertFalse(self.submit()["ok"])
        time.sleep(0.015)
        self.assertEqual(self.backend.arm_command_count, commands)

    def test_safe_stop_releases_motion_ownership_and_stops_publication(self):
        self.submit()
        self.wait_for(lambda s: s["published_steps"] >= 2)
        self.controller.safe_stop("offline-stop")
        state = self.controller.get_rtc_state("stream")
        self.assertFalse(state["active"])
        self.assertIn("offline-stop", state["error"])
        count = self.backend.arm_command_count
        time.sleep(0.02)
        self.assertEqual(self.backend.arm_command_count, count)
        self.assertTrue(self.controller._action_lock.acquire(blocking=False))
        self.controller._action_lock.release()

    def test_drained_queue_requires_new_observation_and_new_session(self):
        self.submit(actions=[row(0.001)])
        state = self.wait_for(lambda s: s["queue_drained"])
        result = self.submit("two", first_chunk=False, source_request_id="one", prefix_steps=20)
        self.assertFalse(result["ok"])
        self.assertIn("drained", result["error"])
        time.sleep(0.015)
        self.assertEqual(self.controller.get_rtc_state("stream")["published_steps"],
                         state["published_steps"])

    def test_observation_history_does_not_substitute_now_for_old_or_future_frames(self):
        before = int(time.time() * 1000) - 100
        self.submit()
        self.wait_for(lambda s: s["published_steps"] >= 4)
        stamp = int(time.time() * 1000)
        observed = self.controller.get_rtc_state("stream", stamp)
        self.assertTrue(observed["observation_clock_valid"])
        time.sleep(0.025)
        later = self.controller.get_rtc_state("stream", stamp)
        self.assertEqual(later["observation_published_steps"], observed["observation_published_steps"])
        self.assertFalse(self.controller.get_rtc_state("stream", before)["observation_clock_valid"])
        self.assertFalse(self.controller.get_rtc_state("stream", stamp + 5000)["observation_clock_valid"])

    def test_other_motion_stays_excluded_for_entire_stream(self):
        self.submit()
        with self.assertRaises(ControllerBusy):
            self.controller.execute_action_chunk(
                lease_token="", request_id="other", instruction="", actions=[row()],
                control_dt_s=0.005, interpolation=1, interpolation_mode="linear")

    def test_actual_publish_failure_does_not_advance_counter(self):
        with mock.patch.object(self.backend, "publish_arm_end_pose_sync",
                               side_effect=RuntimeError("DDS failed")):
            self.submit()
            state = self.wait_for(lambda s: not s["active"])
        self.assertEqual(state["published_steps"], 0)
        self.assertIn("DDS failed", state["error"])

    def test_activation_failure_does_not_leak_action_lock(self):
        with mock.patch.object(self.backend, "begin_control", side_effect=RuntimeError("offline")):
            with self.assertRaises(Exception):
                self.submit()
        self.assertTrue(self.controller._action_lock.acquire(blocking=False))
        self.controller._action_lock.release()

    def test_finish_during_first_request_preparation_tombstones_before_activation(self):
        entered, release = threading.Event(), threading.Event()
        original = self.controller._rtc_grid
        result = []

        def slow_grid(*args):
            entered.set()
            self.assertTrue(release.wait(1))
            return original(*args)

        with mock.patch.object(self.controller, "_rtc_grid", side_effect=slow_grid):
            thread = threading.Thread(target=lambda: result.append(self.submit()))
            thread.start()
            self.assertTrue(entered.wait(1))
            self.controller.finish_rtc_stream("stream", reason="cancel-in-flight")
            release.set()
            thread.join(1)
        self.assertFalse(result[0]["ok"])
        self.assertEqual(self.backend.arm_command_count, 0)

    def test_slow_publication_and_queue_replacement_share_one_authoritative_clock(self):
        entered, release = threading.Event(), threading.Event()
        original = self.backend.publish_arm_end_pose_sync
        result = []

        def delayed_publish(*args):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(1))
            return original(*args)

        with mock.patch.object(self.backend, "publish_arm_end_pose_sync", side_effect=delayed_publish):
            self.submit()
            self.assertTrue(entered.wait(1))
            thread = threading.Thread(target=lambda: result.append(self.submit(
                "two", first_chunk=False, source_request_id="one", prefix_steps=60)))
            thread.start()
            time.sleep(0.01)
            self.assertEqual(result, [])
            release.set()
            thread.join(1)
        self.assertTrue(result[0]["ok"])
        self.assertGreaterEqual(result[0]["load_published_steps"], 1)
        self.assertEqual(result[0]["accepted_start"], result[0]["load_published_steps"] + 1)

    def test_invalid_first_handoff_does_not_leave_busy_session(self):
        with self.assertRaisesRegex(Exception, "handoff"):
            self.submit(anchor=row(0.079), actions=[row(0.15)], interpolation=1)
        self.assertTrue(self.controller._action_lock.acquire(blocking=False))
        self.controller._action_lock.release()
        self.assertFalse(self.backend.control_active)

    def test_queue_starvation_is_bounded_and_keeps_counter_at_last_published_tick(self):
        self.controller.RTC_EMPTY_TIMEOUT_S = 0.02
        self.submit(actions=[row(0.001)])
        state = self.wait_for(lambda s: not s["active"])
        self.assertFalse(state["ok"])
        self.assertEqual(state["published_steps"], 2)
        self.assertIn("drained", state["error"])
        self.assertFalse(self.backend.control_active)

    def test_stop_during_activation_cannot_be_adopted_as_new_clock_epoch(self):
        original = self.controller._begin_motion

        def stopped_activation(token):
            original(token)
            self.controller.request_stop("activation-race")

        with mock.patch.object(self.controller, "_begin_motion", side_effect=stopped_activation):
            with self.assertRaisesRegex(Exception, "activation-race"):
                self.submit()
        state = self.wait_for(lambda s: not s["active"])
        self.assertEqual(state["published_steps"], 0)
        self.assertTrue(all(abs(left[0]) < 1e-9 for left, _ in self.backend.arm_commands))
        self.assertTrue(self.controller._action_lock.acquire(blocking=False))
        self.controller._action_lock.release()

    def test_cold_ramp_uses_pose_refreshed_after_activation_without_extra_ticks(self):
        original = self.backend.begin_control

        def activated(client_id):
            original(client_id)
            self.backend._left_pose[0] = 0.02
            self.backend._right_pose[0] = 0.02

        with mock.patch.object(self.backend, "begin_control", side_effect=activated):
            ack = self.submit(anchor=row(0.06), actions=[row(0.07), row(0.08)], interpolation=4)
        result = self.controller.finish_rtc_stream("stream", drain=True)
        self.assertEqual(ack["accepted_end"], 9)
        self.assertEqual(result["published_steps"], 8)
        self.assertAlmostEqual(self.backend.arm_commands[0][0][0], 0.0325)
        self.assertAlmostEqual(self.backend.arm_commands[3][0][0], 0.07)
        self.assertAlmostEqual(self.backend.arm_commands[4][0][0], 0.0725)
        self.assertAlmostEqual(self.backend.arm_commands[7][0][0], 0.08)

    def test_early_replacement_preserves_actual_cold_ramp_instead_of_raw_anchor(self):
        with self.controller._rtc_lock:
            self.submit(anchor=row(0.06), actions=[row(0.07), row(0.08)], interpolation=4)
            original = list(self.controller._rtc_session["commands"])
            ack = self.submit("two", first_chunk=False, source_request_id="one",
                              anchor=row(0.06), actions=[row(0.07), row(0.08)],
                              interpolation=4, prefix_steps=4)
            self.assertTrue(ack["ok"], ack)
            self.assertEqual(self.controller._rtc_session["commands"][1:5], original[1:5])
            self.assertAlmostEqual(original[1].left_pose[0], 0.0175)
        self.controller.finish_rtc_stream("stream", drain=True)
        self.assertAlmostEqual(self.backend.arm_commands[0][0][0], 0.0175)

    def test_no_interpolation_still_checks_fresh_pose_to_first_target(self):
        original = self.backend.begin_control

        def activated(client_id):
            original(client_id)
            self.backend._left_pose[0] = 0.15
            self.backend._right_pose[0] = 0.15

        with mock.patch.object(self.backend, "begin_control", side_effect=activated):
            with self.assertRaisesRegex(Exception, "handoff"):
                self.submit(anchor=row(), actions=[row(0.01)], interpolation=1)
        self.assertEqual(self.backend.arm_command_count, 0)
        self.assertTrue(self.controller._action_lock.acquire(blocking=False))
        self.controller._action_lock.release()

    def test_first_control_tick_waits_dt_and_row_one_keeps_model_time(self):
        with mock.patch("threading.Thread.start"):
            self.submit(actions=[row(0.01), row(0.02)])
        session = self.controller._rtc_session
        session.update(finishing=True, drain=True)
        self.controller.config.endpoint_hold_timeout_s = 0
        clock = [100.0]
        published_at = []
        original = self.backend.publish_arm_end_pose_sync

        class Wake:
            def wait(self, delay):
                clock[0] += delay
                return False

            def clear(self):
                pass

        def publish(*args):
            published_at.append(clock[0])
            return original(*args)

        session["wake"] = Wake()
        with mock.patch("controller.rtc_mixin.time.monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(self.backend, "publish_arm_end_pose_sync", side_effect=publish):
            self.controller._rtc_publish_loop(session)
        self.assertEqual(len(published_at), 4)
        for actual, expected in zip(published_at, (100.005, 100.01, 100.015, 100.02)):
            self.assertAlmostEqual(actual, expected)

    def test_failed_thread_launch_releases_owner_and_tombstones_session(self):
        with mock.patch("threading.Thread.start", side_effect=RuntimeError("thread limit")):
            with self.assertRaisesRegex(RuntimeError, "thread limit"):
                self.submit()
        self.assertFalse(self.controller.get_rtc_state("stream")["active"])
        self.assertFalse(self.backend.control_active)
        self.assertTrue(self.controller._action_lock.acquire(blocking=False))
        self.controller._action_lock.release()
        self.assertFalse(self.submit()["ok"])

    def test_finish_waits_for_exact_measured_hold_publication_ack(self):
        self.submit()
        self.wait_for(lambda s: s["published_steps"] >= 2)
        target = (0.0123, 0, 0, 0, 0, 0, 1)
        original = self.backend.publish_arm_end_pose_sync
        entered, release = threading.Event(), threading.Event()
        result = []

        def publish(left, right):
            if left == target:
                entered.set()
                self.assertTrue(release.wait(1))
            return original(left, right)

        with mock.patch.object(self.controller, "_hold_current_locked", return_value=(target, target)), \
                mock.patch.object(self.backend, "publish_arm_end_pose_sync", side_effect=publish):
            thread = threading.Thread(target=lambda: result.append(
                self.controller.finish_rtc_stream("stream", reason="operator-stop")))
            thread.start()
            self.assertTrue(entered.wait(1))
            self.assertEqual(result, [])
            release.set()
            thread.join(1)
        self.assertTrue(result[0]["ok"], result)
        self.assertFalse(result[0]["active"])
        self.assertEqual(self.backend.arm_commands[-1][0], list(target))

    def test_failed_final_hold_ack_is_fault_and_never_keeps_sdk_session_hot(self):
        self.submit()
        self.wait_for(lambda s: s["published_steps"] >= 2)
        target = (0.0123, 0, 0, 0, 0, 0, 1)
        original = self.backend.publish_arm_end_pose_sync

        def publish(left, right):
            if left == target:
                raise RuntimeError("hold DDS timeout")
            return original(left, right)

        with mock.patch.object(self.controller, "_hold_current_locked", return_value=(target, target)), \
                mock.patch.object(self.backend, "publish_arm_end_pose_sync", side_effect=publish), \
                mock.patch.object(self.backend, "end_control", wraps=self.backend.end_control) as end:
            result = self.controller.finish_rtc_stream("stream", reason="operator-stop")
        self.assertFalse(result["ok"])
        self.assertIn("hold DDS timeout", result["error"])
        self.assertFalse(end.call_args.kwargs["keep_session"])

    def test_normal_drain_respects_disabled_endpoint_hold(self):
        self.controller.config.endpoint_hold_timeout_s = 0
        self.submit(actions=[row(0.01)])
        with mock.patch.object(self.controller, "_hold_current_locked") as hold:
            result = self.controller.finish_rtc_stream("stream", drain=True)
        self.assertTrue(result["ok"])
        hold.assert_not_called()

    def test_finish_registers_during_slow_activation_and_prevents_first_future_tick(self):
        entered, release = threading.Event(), threading.Event()
        original = self.backend.begin_control
        submitted, stopped = [], []

        def activate(client_id):
            entered.set()
            self.assertTrue(release.wait(1))
            original(client_id)

        with mock.patch.object(self.backend, "begin_control", side_effect=activate):
            submit_thread = threading.Thread(target=lambda: submitted.append(self.submit()))
            submit_thread.start()
            self.assertTrue(entered.wait(1))
            stop_thread = threading.Thread(target=lambda: stopped.append(
                self.controller.finish_rtc_stream("stream", reason="activation-cancel")))
            stop_thread.start()
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                with self.controller._rtc_close_lock:
                    registered = "stream" in self.controller._rtc_cancelled_sessions
                if registered:
                    break
                time.sleep(0.001)
            self.assertTrue(registered, "cancellation registration waited for SDK activation")
            release.set()
            submit_thread.join(1)
            stop_thread.join(1)
        self.assertFalse(submitted[0]["ok"])
        self.assertFalse(stopped[0]["active"])
        self.assertEqual(stopped[0]["published_steps"], 0)
        self.assertTrue(all(abs(left[0]) < 1e-9 for left, _ in self.backend.arm_commands))


class PosePublicationAckTests(unittest.TestCase):
    def make_backend(self):
        backend = object.__new__(PoseMixin)
        backend._pose_delivery_lock = threading.Lock()
        backend._pose_delivery_condition = threading.Condition(backend._pose_delivery_lock)
        backend._pose_delivery_journal = collections.deque(maxlen=20)
        backend._closed = False
        backend.send_arm_end_pose = mock.Mock(return_value=7)
        return backend

    def test_waits_for_matching_published_sequence(self):
        backend = self.make_backend()
        values = []
        thread = threading.Thread(target=lambda: values.append(backend.publish_arm_end_pose_sync([], [])))
        thread.start()
        backend._journal_pose_delivery("published", 6, 100)
        time.sleep(0.01)
        self.assertEqual(values, [])
        backend._journal_pose_delivery("published", 7, 123)
        thread.join(1)
        self.assertEqual(values, [123])

    def test_superseded_is_not_a_publication_ack(self):
        backend = self.make_backend()
        backend._journal_pose_delivery("superseded", 7)
        with self.assertRaisesRegex(RuntimeError, "superseded"):
            backend.publish_arm_end_pose_sync([], [])


if __name__ == "__main__":
    unittest.main()
