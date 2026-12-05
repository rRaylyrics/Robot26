# /// <reference path="../watcher.py" />
"""Judge state vocabulary: the three states are complete | ongoing | error.

The model's raw output is normalized in _judge_one (legacy "incomplete" folds into
"ongoing"), and the stock motion_monitor task prompt emits the new vocabulary with
the recoverability rubric. These tests pin both without a VLM (k3_call stubbed).
"""
import base64
import hashlib
import io
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watcher  # noqa: E402
from vla_status import VlaStatus  # noqa: E402


def _bare_watcher(tmp):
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
            return "VLA loop running: cycle_complete x3, last log 1.0s ago (phase=cycle_running)"

    w.vla = _Vla()
    return w


class CaptureLoopDualSpeedTests(unittest.TestCase):
    """单生产者双速缓存（§延迟优化）：厂商/运动服务仅被 capture_loop 以 --capture-hz
    访问一次来源，所有消费者（judge 派发、步进锁存）读同一 _latest_snapshot 快缓存；
    中期记忆 buffer 追加侧降采样回 ~1Hz，「最近 10 帧 ≈ 10s」语义不随快缓存加速。"""

    def _loop_watcher(self):
        w = _bare_watcher(self)
        w.args.capture_hz = 10.0  # period 0.1s：测试在 ~0.55s 内跑 ~5 次抓取
        w.buffer = []
        w.stop_file = Path(tempfile.mkdtemp()) / "stop.sentinel"
        return w

    def test_latest_refresh_fast_buffer_downsampled(self):
        w = self._loop_watcher()
        grabs = []

        def fake_grab(addr):
            grabs.append(time.time())
            return {"ts": float(len(grabs)), "front": f"b64-{len(grabs)}"}

        with mock.patch.object(watcher, "grab_snapshot", side_effect=fake_grab):
            th = threading.Thread(target=w.capture_loop, daemon=True)
            th.start()
            time.sleep(0.55)
            w.stop_file.touch()
            th.join(timeout=5.0)

        self.assertFalse(th.is_alive(), "capture_loop 应响应 stop 哨兵退出")
        # 快缓存：多次抓取（~5 次 @10Hz），最新一帧始终可被读
        self.assertGreaterEqual(len(grabs), 3, f"10Hz 下 0.55s 应至少抓 3 帧，实际 {len(grabs)}")
        self.assertEqual(w._latest_snapshot["front"], f"b64-{len(grabs)}")
        with w.buf_lock:
            latest = w._latest_snapshot
        self.assertEqual(latest["front"], f"b64-{len(grabs)}")
        # buffer 降采样：0.55s 窗口内最多 1 次追加（>=0.99s 间隔）
        self.assertEqual(len(w.buffer), 1, f"buffer 应 ~1Hz 降采样，实际 {len(w.buffer)}")
        # 初始帧锁存来自第一帧（任务起点参照）
        self.assertEqual(w._initial_snapshot["front"], "b64-1")

    def test_managed_capture_uses_paired_gripper_state_without_another_read(self):
        for has_state in (True, False):
            with self.subTest(has_state=has_state):
                w = self._loop_watcher()
                w._state_samples = []
                snap = {"ts": 10., "front": "F", "state_samples": [],
                        "state_ts_unix_ms": 9900}
                if has_state:
                    snap["state"] = {"left": {"gripper": .2}, "right": {"gripper": .8}}
                def capture(_):
                    w.stop_file.touch()
                    return snap
                with mock.patch.object(watcher, "grab_snapshot", side_effect=capture), \
                     mock.patch.object(w, "_sample_gripper_state", side_effect=AssertionError("second read")) as read:
                    w.capture_loop()
                read.assert_not_called()
                self.assertEqual(w._latest_snapshot, snap)
                self.assertEqual(w._state_samples, [(9.9, {"left": .2, "right": .8})] if has_state else [])

    def test_static_pixels_with_new_source_ids_are_not_reported_stagnant(self):
        for advancing in (True, False):
            with self.subTest(advancing=advancing):
                w = self._loop_watcher()
                w._state_samples = []
                count = 0
                def capture(_):
                    nonlocal count
                    count += 1
                    if count == 12:
                        w.stop_file.touch()
                    identity = f'epoch:{count if advancing else 1}'
                    return {"ts": 1., "front": "same-pixels", "state_samples": [],
                            "front_frame_id": identity,
                            "camera_samples": {"camera_front": {"frame_id": identity}}}
                with mock.patch.object(watcher, "grab_snapshot", side_effect=capture), \
                     mock.patch.object(watcher, "log") as log, \
                     mock.patch('watcher.capture_mixin.time.sleep'):
                    w.capture_loop()
                phases = [call.args[0]['phase'] for call in log.call_args_list]
                self.assertNotIn('capture_stagnant', phases)
                self.assertNotIn('capture_error', phases)
                self.assertEqual(phases.count('capture_repeated_sample'), 0 if advancing else 1)

    def test_capture_period_clamps(self):
        w = _bare_watcher(self)
        w.args.capture_hz = 5.0
        self.assertAlmostEqual(w._capture_period(), 0.2)
        w.args.capture_hz = 1000.0
        self.assertAlmostEqual(w._capture_period(), 1.0 / 30.0)  # 上界 30Hz
        w.args.capture_hz = 0.05
        self.assertAlmostEqual(w._capture_period(), 5.0)  # 下界 0.2Hz

    def test_default_capture_hz_matches_the_measured_source_rate(self):
        """2026-09 现场归因：默认采集率必须对齐**实测**相机源 30fps。

        旧默认 10 是照着一个陈旧的「~10fps」读数写的——那个数来自观测 TTL 封顶
        时代（TTL 100ms ⇒ 有效取帧 ≤10Hz，实测 8.8fps），不是相机本身（实测
        front=29.7 / left=30.0 / right=30.0）。10Hz 采集让判定帧最坏陈旧 0.1s，
        与 30fps 的录制差 3 帧，「判定帧 ↔ 录制帧」的精确绑定因此更难命中。"""
        source = (Path(watcher.__file__).resolve().parent
                  / "main.py").read_text(encoding="utf-8")
        self.assertIn('VLM_WATCHER_CAPTURE_HZ", "30"', source)
        self.assertNotIn('VLM_WATCHER_CAPTURE_HZ", "10"', source)


class JudgeConcurrencyTests(unittest.TestCase):
    def test_default_and_hard_service_limit_are_eight(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(watcher._judge_concurrency(), 8)
        for value, expected in ((1, 1), (4, 4), (8, 8), (9, 8), (99, 8), (0, 1), (-3, 1)):
            self.assertEqual(watcher._judge_concurrency(value), expected)
        self.assertEqual(watcher._judge_concurrency("bad"), 8)

    def _dispatch_once(self, in_flight):
        w = watcher.Watcher.__new__(watcher.Watcher)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        w.args = Namespace(judge_concurrency=8, judge_interval_s=1.0,
                           judge_hz=1.0, start_delay_s=0.0)
        w._stop_dispatch = threading.Event()
        w._inflight_lock = threading.Lock()
        w._inflight = {seq: object() for seq in range(1, in_flight + 1)}
        w._next_seq = in_flight
        w._pause_active = lambda: False
        w._latest = lambda: {"ts": 1.0, "front": "f", "left": "l", "right": "r"}
        w._wait_tick = lambda interval: True
        w._executor = mock.Mock()
        w._executor.submit.return_value = mock.sentinel.future
        events = []
        with mock.patch.object(watcher.time, "sleep"), \
             mock.patch.object(watcher.core, "log", side_effect=events.append):
            w._dispatch_loop()
        return w, events

    def test_same_observation_never_dispatches_a_second_confirmation(self):
        snap = {"ts": 100.0, "front": "f", "left": "l", "right": "r",
                "observation_id": "obs-same",
                "camera_samples": {"camera_front": {"frame_id": "frame-front"},
                                   "camera_left": {"frame_id": "frame-left"},
                                   "camera_right": {"frame_id": "frame-right"}}}
        w = watcher.Watcher.__new__(watcher.Watcher)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        w.args = Namespace(judge_concurrency=8, judge_interval_s=1.0,
                           judge_hz=1.0, start_delay_s=0.0)
        w._refresh_runtime_overrides = lambda: None
        w._judge_interval = lambda: 0.0
        w._plan_view = lambda: None
        w._initial_frame_mode = lambda: "off"
        w._takeover_judging_suppressed = lambda: False
        w._latest = lambda: snap
        decisions = iter([False, True])
        w._wait_tick = lambda interval: next(decisions)
        w._inflight = {}
        w._inflight_lock = threading.Lock()
        w._stop_dispatch = threading.Event()
        w._executor = mock.Mock()
        w._next_seq = 0
        for attr in ["_last_judge_observation_identity", "_last_judge_snapshot_ts"]:
            if hasattr(w, attr): delattr(w, attr)
        w.args.judge_concurrency = 8
        with mock.patch.object(watcher.core, "log") as logs:
            w._dispatch_loop()
        w._executor.submit.assert_called_once()
        self.assertEqual(w._next_seq, 1)
        self.assertTrue(any(row[0][0]["reason"] == "duplicate_observation"
                            for row in logs.call_args_list))

    def test_frame_timestamp_is_not_shared_front_time(self):
        w = _bare_watcher(self)
        snap = {"ts": 1.0, "front": "F", "left": "L", "right": "R",
                "left_ts_unix_ms": 1050, "right_ts_unix_ms": 1100}
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}', 0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        text = str(call.args[3])
        labels = []
        for part in call.call_args.args[3]:
            if part["type"] != "image_url": continue
            labels.append(part["image_url"]["url"])
        calls = []
        def label_trace(payload, label, **kwargs):
            calls.append(str(payload))
            return payload
        with mock.patch.object(watcher.judge_one_mixin, "_labeled_img", side_effect=label_trace) as labeled, \
             mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}', 0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        for expected in ("+0.050s", "+0.100s"):
            self.assertIn(expected, str(labeled.call_args_list))

    def test_regression_in_observation_time_is_not_a_boundary_confirmation(self):
        w0, _ = self._dispatch_once(0)
        _, error = w0._observation_freshness(
            {"ts": 10.0, "front_frame_id": "f"}) if False else (None, None)
        w, _ = self._dispatch_once(0)
        w._last_judge_snapshot_ts = 100.0
        _, error = w._observation_freshness(
            {"ts": 99.9, "front_frame_id": "frame-new"})
        self.assertEqual(error, "retrograde_observation")

    def test_eighth_call_dispatches_and_only_ninth_tick_is_shed(self):
        below_cap, events = self._dispatch_once(7)
        below_cap._executor.submit.assert_called_once()
        self.assertEqual(len(below_cap._inflight), 8)
        self.assertFalse(any(event.get("phase") == "judge_shed" for event in events))

        at_cap, events = self._dispatch_once(8)
        at_cap._executor.submit.assert_not_called()
        shed = [event for event in events if event.get("phase") == "judge_shed"]
        self.assertEqual(shed, [{"phase": "judge_shed", "reason": "concurrency_cap",
                                "cap": 8}])


class JudgeStateNormalizationTests(unittest.TestCase):
    def _judge(self, raw_text):
        w = _bare_watcher(self)
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(watcher, "k3_call",
                               return_value=(raw_text, 0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            return w._judge_one(1, snap, time.time())

    def test_ongoing_passes_through(self):
        res = self._judge('{"state": "ongoing", "reason": "勺子在桌上,可重抓"}')
        self.assertEqual(res["state"], "ongoing")

    def test_legacy_incomplete_normalizes_to_ongoing(self):
        res = self._judge('{"state": "incomplete", "reason": "still reaching"}')
        self.assertEqual(res["state"], "ongoing")

    def test_complete_and_error_pass_through(self):
        self.assertEqual(self._judge('{"state": "complete", "reason": "x"}')["state"], "complete")
        self.assertEqual(self._judge('{"state": "error", "reason": "掉出工作空间"}')["state"], "error")

    def test_unparseable_is_ongoing_not_error(self):
        # A model failure must never masquerade as a task failure or stall the drain.
        res = self._judge("not json at all")
        self.assertEqual(res["state"], "ongoing")

    def test_explicit_wrong_current_action_upgrades_ongoing_to_mistake(self):
        result = self._judge(
            '{"state":"ongoing","action_match":false,'
            '"reason":"currently holding an unrelated package"}')
        self.assertEqual(result["state"], "mistake")
        self.assertFalse(result["action_match"])

    def test_reason_text_never_overrides_structured_action_boolean(self):
        result = self._judge(
            '{"state":"ongoing","action_match":true,'
            '"reason":"Right gripper holds a bread bag, not a marker."}')
        self.assertEqual(result["state"], "ongoing")
        self.assertTrue(result["action_match"])

    def test_unqualified_mistake_is_taken_at_face_value(self):
        """预设层取消后：模型判什么就是什么。

        原先稳健版预设会在平台侧把「证据不足的 mistake」降级成 ongoing
        （strict_mistake_contract），同族的缺席恢复降级（recover_missing_target）
        也一起退场——判据的严格程度由 Link 内置 prompt 表达，不再由平台改写结论。
        """
        result = self._judge(
            '{"state":"mistake","action_match":null,"reason":"画面不清楚"}')
        self.assertEqual(result["state"], "mistake")

    def test_absence_error_with_process_evidence_is_still_error(self):
        # 判据里写了「本 run 见过的目标只是暂时不可见 → ongoing」，而这句话现在
        # 只存在于 prompt（模型自己判断），平台不再兜底改写 error。
        result = self._judge(
            '{"state":"error","named_objects_located":"红色方块",'
            '"reason":"当前视图看不到红色方块"}')
        self.assertEqual(result["state"], "error")

    def test_unfinished_target_word_does_not_trigger_reason_repair(self):
        result = self._judge(
            '{"state":"ongoing","action_match":true,'
            '"reason":"Gripper holds a marker not yet released into the box."}')
        self.assertEqual(result["state"], "ongoing")
        self.assertTrue(result["action_match"])

    def test_queued_snapshot_uses_its_paired_state_without_late_read(self):
        w = _bare_watcher(self)
        import copy
        w.task = copy.copy(w.task)
        w.task.judge_prompt += "\n$robot_state\n$current_frames"
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R",
                "robot_state_text": "PAIRED_STATE_AT_CAPTURE",
                "alignment_quality": "receipt_only",
                "state_samples": [{"frame_id": "state:epoch:7"}]}
        with mock.patch.object(watcher, "k3_call", return_value=(
                '{"state":"ongoing","reason":"still moving"}', 0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state",
                               side_effect=AssertionError("late state read")):
            w._judge_one(1, snap, time.time())
        self.assertIn("PAIRED_STATE_AT_CAPTURE", str(call.call_args))
        self.assertIn("hardware exposure synchronization is not established", str(call.call_args))

    def test_judge_uses_exactly_one_vlm_call(self):
        w = _bare_watcher(self)
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(
                watcher, "k3_call",
                return_value=(
                    '{"state":"complete","reason":"goal visible"}', 0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            result = w._judge_one(1, snap, time.time())
        self.assertEqual(result["state"], "complete")
        self.assertEqual(call.call_count, 1)
        self.assertIsNone(result["initial_camera_sample"])
        self.assertIsNone(result["prev_camera_sample"])

    def test_main_puts_current_views_before_initial_history(self):
        w = _bare_watcher(self)
        w.args.judge_initial_frame = True
        w._initial_snapshot = {"front": "I"}
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}', 0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        content = call.call_args.args[3]
        images = [part["image_url"]["url"] for part in content
                  if part["type"] == "image_url"]
        # Invalid test JPEGs make _labeled_img fall back to the originals. CURRENT
        # still occupies the first three images; INITIAL is last. Roles are burned
        # into real image pixels, so no detached per-image text messages remain.
        self.assertEqual(images, ["data:image/jpeg;base64,F",
                                  "data:image/jpeg;base64,L",
                                  "data:image/jpeg;base64,R",
                                  "data:image/jpeg;base64,I"])
        texts = [part["text"] for part in content if part["type"] == "text"]
        self.assertEqual(len(texts), 1)
        self.assertIn("PRINTED DIRECTLY ON EACH IMAGE", texts[0])

    def test_previous_judge_frame_sits_between_current_and_initial(self):
        """2026-09-19：Link 判定消息在 CURRENT 三路与 INITIAL 之间插一张上一判定帧
        （只有前摄一路，腕路的时序由夹爪机械测量块承担），结果行随记指纹。"""
        w = _bare_watcher(self)
        w.args.judge_initial_frame = True
        w._initial_snapshot = {"front": "I"}
        snap = {"ts": 4.5, "front": "F", "left": "L", "right": "R"}
        prev = {"ts": 2.0, "front": "P", "left": "pL", "right": "pR"}
        initial_ref = {"frame_id": "initial:1", "clock_id": "camera", "timestamp_unix_ms": 100}
        previous_ref = {"frame_id": "previous:2", "clock_id": "camera", "timestamp_unix_ms": 2000}
        w._initial_snapshot["camera_samples"] = {"camera_front": initial_ref}
        prev["camera_samples"] = {"camera_front": previous_ref}
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}',
                                             0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            res = w._judge_one(2, snap, time.time(), prev_snapshot=prev)
        self.assertEqual(res["initial_camera_sample"], initial_ref)
        self.assertEqual(res["prev_camera_sample"], previous_ref)
        content = call.call_args.args[3]
        images = [part["image_url"]["url"] for part in content
                  if part["type"] == "image_url"]
        self.assertEqual(images, ["data:image/jpeg;base64,F",
                                  "data:image/jpeg;base64,L",
                                  "data:image/jpeg;base64,R",
                                  "data:image/jpeg;base64,P",
                                  "data:image/jpeg;base64,I"])
        texts = [part["text"] for part in content if part["type"] == "text"]
        self.assertEqual(len(texts), 1)
        self.assertIn("amber tag marks the PREVIOUS front view", texts[0])
        self.assertIn("The final red tag marks the INITIAL/HISTORY", texts[0])
        self.assertEqual(res["prev_ts"], 2.0)
        self.assertEqual(res["prev_md5"],
                         hashlib.md5("P".encode("ascii")).hexdigest()[:8])

    def test_first_judge_of_a_run_has_no_previous_frame(self):
        """run 的第一次判定没有上一帧：不带 PREVIOUS 图，布局文案也不提它。"""
        w = _bare_watcher(self)  # judge_initial_frame=False → 只发当前三路
        snap = {"ts": 4.5, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}',
                                             0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            res = w._judge_one(1, snap, time.time())
        content = call.call_args.args[3]
        images = [part["image_url"]["url"] for part in content
                  if part["type"] == "image_url"]
        self.assertEqual(images, ["data:image/jpeg;base64,F",
                                  "data:image/jpeg;base64,L",
                                  "data:image/jpeg;base64,R"])
        texts = [part["text"] for part in content if part["type"] == "text"]
        self.assertNotIn("amber tag", texts[0])
        self.assertIsNone(res["prev_ts"])
        self.assertIsNone(res["prev_md5"])

    def test_previous_frame_has_amber_tone_and_real_gap_on_the_label(self):
        """PREVIOUS 帧的标签：琥珀色（tone='previous'，与红色 INITIAL 分档）、
        写明 'ONE JUDGE PERIOD AGO'，并烧录与 NOW 帧的真实间隔 T-x.x s。"""
        from watcher import judge_one_mixin

        w = _bare_watcher(self)
        snap = {"ts": 4.5, "front": "F", "left": "L", "right": "R"}
        prev = {"ts": 2.0, "front": "P"}
        with mock.patch.object(judge_one_mixin, "_labeled_img",
                               side_effect=lambda b64, label, **kw:
                               {"label": label, "kw": kw}) as labelled, \
             mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}',
                                             0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(2, snap, time.time(), prev_snapshot=prev)
        prev_calls = [c for c in labelled.call_args_list if "PREVIOUS" in c.args[1]]
        self.assertEqual(len(prev_calls), 1)
        prev_call = prev_calls[0]
        self.assertEqual(prev_call.args[0], "P")
        self.assertIn("ONE JUDGE PERIOD AGO", prev_call.args[1])
        self.assertEqual(prev_call.kwargs.get("tone"), "previous")
        self.assertIn("T-2.5s", prev_call.kwargs.get("time_label", ""))

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow unavailable")
    def test_pixel_label_preserves_source_dimensions(self):
        from PIL import Image

        source = Image.new("RGB", (320, 180), (220, 220, 220))
        raw = io.BytesIO()
        source.save(raw, format="JPEG")
        encoded = base64.b64encode(raw.getvalue()).decode("ascii")
        item = watcher._labeled_img(
            encoded, "CURRENT / FRONT / NOW", current=True,
            time_label="T+12.3s | 20:59:10.864")
        labelled = base64.b64decode(item["image_url"]["url"].split(",", 1)[1])
        result = Image.open(io.BytesIO(labelled))
        self.assertEqual(result.size, source.size)
        self.assertNotEqual(labelled, raw.getvalue())


class MonitorNarrativeBridgeTests(unittest.TestCase):
    def test_real_mail_narrative_reaches_k3_without_becoming_direct_events(self):
        import tempfile
        w = _bare_watcher(self)
        w.args.task_id = "run-bridge-test"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        inbox = Path(directory.name) / "monitor_inbox.jsonl"
        rows = [
            {"event": "progress", "tier": "mid", "in_reply_to": w.args.task_id,
             "observed_from": 1000.0, "observed_at": 1001.8, "mid_seq": 1,
             "summary": "抓取物在运输途中滑落，在篮子外可见，夹爪为空。",
             "ledger": ""},
            {"event": "progress", "tier": "mid", "in_reply_to": "run-other",
             "observed_from": 1000.0, "observed_at": 1001.8,
             "summary": "这是另一run的虚构放置过程。"},
            {"event": "progress", "tier": "mid", "in_reply_to": w.args.task_id,
             "observed_from": 1000.0, "observed_at": 1003.0, "summary": "未来帧中的误报。"},
        ]
        inbox.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        w._monitor_inbox = str(inbox)
        snap = {"ts": 1002.0, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"needs evidence"}', 0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        actual = str(call.call_args.args[3])
        self.assertIn("抓取物在运输途中滑落", actual)
        self.assertIn("MONITOR_NARRATIVE_CONTEXT", actual)
        self.assertIn("monitor_narrative_context_only", actual)
        self.assertNotIn("另一run", actual)
        self.assertNotIn("未来帧", actual)
        rendered = next(part["text"] for part in call.call_args.args[3]
                        if part["type"] == "text")
        self.assertLess(actual.index("RECENT PROCESS MEMORY"),
                        actual.index("MONITOR_NARRATIVE_CONTEXT"))
        self.assertIn("no structured direct events", rendered)


class ArchivedTimeCaptionTests(unittest.TestCase):
    def test_archive_caption_is_explicit_instead_of_fabricated_epoch(self):
        w = _bare_watcher(self)
        snap = {"ts": 0.0, "front": "F", "left": "L", "right": "R",
                "timestamp_caption": "archived sample; exact capture time unavailable"}
        label_args = []
        with mock.patch.object(watcher.judge_one_mixin, "_labeled_img",
                               side_effect=lambda *args, **kwargs: label_args.append((args, kwargs))), \
             mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"ongoing"}', 0.1, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="archived"):
            w._judge_one(1, snap, 0.0)
        self.assertTrue(any("capture time unavailable" in kwargs.get("time_label", "")
                            for args, kwargs in label_args))
        self.assertNotIn("epoch", str(label_args).lower())
        self.assertEqual(len(label_args), 3)


class JudgeSnapshotStampTests(unittest.TestCase):
    """F4 判定帧绑定(平台侧):判定结果行带左右摄头戳、停机票带帧指纹——
    回放侧凭这些把 watcher 判定钉到具体样本帧,而非靠触发时刻推算。"""

    def _judge_with_snap(self, snap):
        w = _bare_watcher(self)
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state": "ongoing", "reason": "x"}',
                                             0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            return w._judge_one(1, snap, time.time())

    def test_judge_result_carries_camera_stamps(self):
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R",
                "left_ts_unix_ms": 1788188900300,
                "right_ts_unix_ms": 1788188900312}
        res = self._judge_with_snap(snap)
        self.assertEqual(res["snap_left_ts_unix_ms"], 1788188900300)
        self.assertEqual(res["snap_right_ts_unix_ms"], 1788188900312)

    def test_missing_camera_stamps_default_to_zero(self):
        # 旧 grab_snapshot 无头戳键 → 0(回放侧退 front 头戳/目录戳档)。
        res = self._judge_with_snap({"ts": 2.0, "front": "F",
                                     "left": "L", "right": "R"})
        self.assertEqual(res["snap_left_ts_unix_ms"], 0)
        self.assertEqual(res["snap_right_ts_unix_ms"], 0)


class StructuredMemoryEvidenceTests(unittest.TestCase):
    def test_only_direct_events_reach_judge_prompt(self):
        raw = json.dumps({"events": [
            {"type": "place", "object": "target-a", "destination": "dest",
             "evidence": "direct"},
            {"type": "place", "object": "target-b", "destination": "dest",
             "evidence": "uncertain"},
            {"type": "transport", "object": "target-c", "destination": "dest",
             "evidence": "direct"},
            {"type": "wrong_object", "object": "target-d", "destination": None,
             "evidence": "direct"},
        ], "latest": "target-b may still be outside"})
        projected = watcher._direct_memory_evidence(raw)
        self.assertIn("target-a", projected)
        self.assertNotIn("target-b", projected)
        self.assertNotIn("target-c", projected)
        self.assertNotIn("target-d", projected)
        self.assertNotIn("may still be outside", projected)

    def test_unstructured_legacy_memory_is_not_decision_evidence(self):
        self.assertEqual(watcher._direct_memory_evidence("可能还有一个目标"),
                         "(no structured direct events)")

    def test_transition_ledger_reaches_judge_with_consecutive_carry_compacted(self):
        raw = json.dumps({"transitions": [
            ["T03>T04", "20:59:49.200", "grasp", "red block", "gripper", "direct"],
            ["T04>T05", "20:59:51.188", "carry", "red block", "basket side", "direct"],
            ["T05>T06", "20:59:53.239", "place", "red block", "basket", "direct"],
            ["T07>T08", "20:59:55.227", "grasp", "bread", "gripper", "direct"],
            ["T08>T09", "20:59:56.167", "carry", "bread", "basket side", "direct"],
            ["T09>T10", "20:59:57.212", "carry", "bread", "basket above", "direct"],
        ]})
        parsed = json.loads(watcher._direct_memory_evidence(raw))
        events = parsed["direct_events"]
        self.assertEqual([event["type"] for event in events],
                         ["grasp", "carry", "place", "grasp", "carry"])
        self.assertEqual(events[-1]["time"], "20:59:57.212")
        self.assertEqual(events[-1]["destination"], "basket above")


class AssistDivertTakeoverLinkTests(unittest.TestCase):
    """人工辅助确认 error 的失败转接管注入（Link 判定头）：与模型滑窗确认
    error 同等待遇——开关开 + 不在接管相位时落接管请求哨兵、不停机；
    接管哨兵已在（server enter_only 吞点击）时拒绝分流、照常终局。"""

    def _bare(self, takeover_on_error=True):
        w = watcher.Watcher.__new__(watcher.Watcher)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        w.takeover_request_file = Path(tmp.name) / "takeover_request"
        w.args = mock.Mock()
        w.args.enforce_stop = True
        w.args.takeover_on_error = takeover_on_error
        w.args.task_id = "t-link-divert"
        w._stop_dispatch = threading.Event()
        return w

    def test_divert_touches_request_not_stop(self):
        w = self._bare()
        with mock.patch.object(watcher.os.path, "exists", return_value=False):
            self.assertTrue(w._assist_divert_takeover("人工辅助确认失败"))
        self.assertTrue(w.takeover_request_file.exists(),
                        "分流必须落接管请求哨兵（server 消费受理接管）")
        self.assertFalse(w.stop_file.exists(), "转接管绝不能落 stop 哨兵")
        self.assertFalse(w._stop_dispatch.is_set(), "判定派发不得中断")

    def test_divert_refused_while_takeover_active(self):
        # 接管哨兵已在（回放/交接/遥操相位）：server enter_only 幂等会吞掉这次
        # 终局点击——拒绝分流，骨架照常停机，给人确定出口。
        w = self._bare()
        with mock.patch.object(watcher.os.path, "exists", return_value=True):
            self.assertFalse(w._assist_divert_takeover("r"))
        self.assertFalse(w.takeover_request_file.exists())

    def test_divert_off_without_switch(self):
        w = self._bare(takeover_on_error=False)
        with mock.patch.object(watcher.os.path, "exists", return_value=False):
            self.assertFalse(w._assist_divert_takeover("r"))
        self.assertFalse(w.takeover_request_file.exists())


class SlidingWindowVoteTests(unittest.TestCase):
    """judge_loop 的滑窗投票：近 confirm_window 次判定里 ≥confirm_n 次同向终局即
    确认——中间夹 ongoing/反向判定只占窗口位、不清零（区别于旧的严格连击）。"""

    def _run_loop(self, states, confirm_n=2, confirm_window=5, enforce=False,
                  takeover_on_error=False, takeover_request_file=None,
                  takeover_active=None, preset_attrs=None):
        import concurrent.futures
        import itertools
        import tempfile

        w = watcher.Watcher.__new__(watcher.Watcher)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        # 失败转接管：可选的接管请求哨兵（server 侧消费它受理接管）。
        w.takeover_request_file = (
            Path(takeover_request_file) if takeover_request_file else None)
        w.task = mock.Mock()
        w.task.stop_states = ["complete", "error"]
        w.args = mock.Mock()
        w.args.confirm_n = confirm_n
        w.args.confirm_window = confirm_window
        w.args.enforce_stop = enforce
        w.args.takeover_on_error = takeover_on_error
        # 接管期间 AI 判定开关已整链移除：接管系相位恒抑制模型判定（接管期
        # 只认人工判断），不再有可翻转的行为分支。
        # 接管系相位脚本：judge_loop 每圈（含循环前那次播种）调一次
        # _takeover_active()；列表耗尽后以末值续答。
        if takeover_active is not None:
            answers = itertools.chain(takeover_active,
                                      itertools.repeat(takeover_active[-1]))
            w._takeover_active = lambda: next(answers)
        for name, value in (preset_attrs or {}).items():
            setattr(w, name, value)
        w._stop_dispatch = threading.Event()
        w._stop_dispatch.set()  # dispatcher "done" — drain ends after the last seq
        # Candidate-boost plumbing judge_loop touches (candidate -> extra judge).
        w._boost_tick = threading.Event()
        w._last_boost = 0.0
        w.args.judge_interval_s = 2.5  # _judge_interval() reads this for the boost cooldown
        w._inflight_lock = threading.Lock()
        w._next_seq = len(states)
        w._inflight = {}
        for i, item in enumerate(states, 1):
            extra = item if isinstance(item, dict) else {}
            state = extra.get("state", item)
            fut = concurrent.futures.Future()
            fut.set_result({"seq": i, "elapsed": i, "state": state, "reason": f"r{i}",
                            "infer_s": 0.1, "finish": "stop",
                            "triggered_ts_unix_ms": None, **extra})
            w._inflight[i] = fut
        w._hist_lock = threading.Lock()
        w.history = []
        w._executor = mock.Mock()
        finalized = {}
        w._finalize = lambda v, r: finalized.update(verdict=v, reason=r)
        events = []
        with mock.patch.object(watcher.core, "log", side_effect=lambda e: events.append(e)):
            w.judge_loop()
        return events, finalized, w.stop_file.exists(), w

    def test_votes_across_ongoing_gap_confirm(self):
        # complete … ongoing … complete:旧连击绝不会确认；滑窗第 3 次即确认。
        events, finalized, stopped, _ = self._run_loop(
            ["complete", "ongoing", "complete"], enforce=True)
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["count"], 2)
        self.assertEqual(stops[0]["need"], 2)
        self.assertEqual(stops[0]["window_n"], 5)
        self.assertTrue(stopped, "enforce 确认必须落 stop 哨兵")
        self.assertEqual(finalized["verdict"], "complete")

    def test_final_judge_log_retains_snapshot_provenance_and_degradation(self):
        for image_only in (False, True):
            with self.subTest(image_only=image_only):
                provenance = {
                    'camera_samples': {'camera_front': {'frame_id': 'epoch:8',
                        'clock_id': 'camera', 'timestamp_unix_ms': 100}},
                    'initial_camera_sample': {'frame_id': 'epoch:1', 'clock_id': 'camera'},
                    'prev_camera_sample': {'frame_id': 'epoch:5', 'clock_id': 'camera'},
                    'state_samples': [] if image_only else [{'frame_id': 'state:4',
                        'clock_id': 'robot', 'timestamp_unix_ns': 100000000}],
                    'alignment_quality': 'unavailable' if image_only else 'receipt_only',
                    'observation_mode': 'image_only' if image_only else 'paired',
                    'state_error': 'stale_source_timestamp' if image_only else None,
                }
                events, _, _, _ = self._run_loop([{'state': 'ongoing', **provenance}])
                event = next(e for e in events if e['phase'] == 'watcher_judge')
                saved = json.loads(json.dumps(event))
                for key, value in provenance.items():
                    self.assertEqual(saved[key], value)

    def test_single_vote_is_candidate_only(self):
        events, finalized, stopped, _ = self._run_loop(
            ["complete", "ongoing", "ongoing"], enforce=False)
        candidates = [e for e in events if e["phase"] == "watcher_candidate"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["count"], 1)
        self.assertFalse(any(e["phase"] == "watcher_stop" for e in events))
        self.assertFalse(stopped)
        self.assertIsNone(finalized["verdict"], "未确认 = 无终局判定")

    def test_votes_slide_out_of_the_window(self):
        # 第 1 张 complete 滑出窗口后，再来一张也不够——窗口语义可验证。
        states = ["complete", "ongoing", "ongoing", "ongoing", "ongoing",
                  "complete", "complete"]
        events, finalized, stopped, _ = self._run_loop(states, enforce=True)
        judges = [e for e in events if e["phase"] in ("watcher_candidate", "watcher_stop")]
        # seq6 的 complete:窗口 = [ongoing×4, complete] → 票数 1,仍是候选
        seq6 = [e for e in judges if e["seq"] == 6][0]
        self.assertEqual(seq6["phase"], "watcher_candidate")
        self.assertEqual(seq6["count"], 1)
        # seq7 的 complete:窗口 = [ongoing×3, complete×2] → 票数 2,确认
        seq7 = [e for e in judges if e["seq"] == 7][0]
        self.assertEqual(seq7["phase"], "watcher_stop")
        self.assertTrue(stopped)
        self.assertEqual(finalized["verdict"], "complete")

    def test_window_two_equals_legacy_strict_streak(self):
        # window=2 + n=2 即退回旧的"严格连续 2 次"语义。
        events, finalized, stopped, _ = self._run_loop(
            ["complete", "ongoing", "complete", "complete"],
            confirm_n=2, confirm_window=2, enforce=True)
        first_stop = [e for e in events
                      if e["phase"] in ("watcher_candidate", "watcher_stop")]
        self.assertEqual(first_stop[0]["phase"], "watcher_candidate")
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual(stops[0]["seq"], 4, "连续两张才确认")
        self.assertTrue(stopped)

    def test_stop_vote_carries_snapshot_fingerprint(self):
        # F4:决定停机的确认票上的 snap_ts/snap_md5 必须原样进 watcher_stop 行——
        # 实测旧行 snap_ts=None,回放只能按停机时刻推算停机帧。
        states = ["complete",
                  {"state": "complete", "snap_ts": 1788188900.25,
                   "snap_md5": "ab12cd34"}]
        events, _, _, _ = self._run_loop(states, enforce=True)
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["snap_ts"], 1788188900.25)
        self.assertEqual(stops[0]["snap_md5"], "ab12cd34")




    def test_complete_while_target_held_is_not_a_completion_vote(self):
        """释放门（2026-09 判定复核）：放置类子步上，模型自称完成却同时说目标还在
        夹爪里 —— 这是自相矛盾的票，不进滑窗。历史 3046 条判定里 complete 票有 17%
        是这一形态，典型是「香蕉在盘子上、夹爪就在旁边」被判完成、两秒后又改判
        mistake，而机械真值显示那一刻夹爪还夹着香蕉。"""
        judged = {"_judged_text": lambda: "把香蕉放到盘子里"}
        held = {"target_instruction": "把香蕉放到盘子里",
                "current_held_object": "banana"}
        events, finalized, stopped, _ = self._run_loop(
            [{"state": "complete", **held},
             {"state": "complete", **held},
             {"state": "complete", **held}],
            enforce=True, preset_attrs=judged)
        self.assertIsNone(finalized["verdict"], "目标还夹着时不得确认完成")
        self.assertFalse(stopped, "自相矛盾的票不得触发停机")
        dropped = [e for e in events if e.get("phase") == "watcher_judge_dropped"]
        self.assertEqual(len(dropped), 3)
        self.assertEqual(dropped[0]["reason"],
                         "goal_reported_complete_while_target_held")

    def test_release_gate_leaves_released_and_non_placement_completions_alone(self):
        # 松手后的完成（held=none）与非放置类子步照旧计票：提取类子步完成时目标
        # 本来就在夹爪里，不能被释放门误伤。
        judged = {"_judged_text": lambda: "把香蕉放到盘子里"}
        released = {"target_instruction": "把香蕉放到盘子里",
                    "current_held_object": "none"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "complete", **released},
             {"state": "complete", **released}],
            enforce=True, preset_attrs=judged)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertFalse(any(e.get("phase") == "watcher_judge_dropped" for e in events))
        grabbing = {"target_instruction": "把绿色方块从篮子里拿出来",
                    "current_held_object": "绿色方块"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "complete", **grabbing},
             {"state": "complete", **grabbing}],
            enforce=True,
            preset_attrs={"_judged_text": lambda: "把绿色方块从篮子里拿出来"})
        self.assertEqual(finalized["verdict"], "complete",
                         "提取类子步不得被释放门误伤")

    def test_home_trigger_is_vetoed_while_model_reports_target_held(self):
        """归位持物否决（2026-09-19 判据复核，run-93d542e73413 / run-ffc17b99922a
        两场事故）：归位触发原把该轮替换为 complete，但——
        (a) 模型在同一票里自报目标仍在夹爪（seq58 held=banana）；
        (b) 持物先验未清（早前自报持物、此后没有释放见证），当前票哪怕报
            none/uncertain 也不够（seq59 held=uncertain 照被换、步 5 误判推进）。
        两条都保留模型票、记 home_judge_vetoed；释放见证（非完成票亲眼报空）
        之后才恢复归位替换。"""
        judged = {"_judged_text": lambda: "把香蕉放到绿色盘子里"}
        home = {"_home_monitor": mock.Mock(),
                "_home_judge_tick": lambda seq: seq in (1, 2)}
        held_seq1 = {"state": "ongoing",
                     "target_instruction": "把香蕉放到绿色盘子里",
                     "current_held_object": "banana (right gripper)"}
        none_seq2 = {"state": "ongoing",
                     "target_instruction": "把香蕉放到绿色盘子里",
                     "current_held_object": "none"}
        events, finalized, stopped, _ = self._run_loop(
            [held_seq1, none_seq2, "complete", "complete"], enforce=True,
            preset_attrs={**judged, **home})
        judge_rows = [e for e in events if e.get("phase") == "watcher_judge"]
        self.assertEqual(judge_rows[0]["state"], "ongoing",
                         "自报持物的轮必须保留模型票，不得被归位替换")
        self.assertNotEqual(judge_rows[0].get("reason"),
                            watcher.core.home_judge.VOTE_NOTE)
        self.assertEqual(judge_rows[1]["state"], "ongoing",
                         "先验未清时报 none 也不足以让位置证据接管结论")
        self.assertNotEqual(judge_rows[1].get("reason"),
                            watcher.core.home_judge.VOTE_NOTE)
        vetoed = [e for e in events if e.get("phase") == "home_judge_vetoed"]
        self.assertEqual(len(vetoed), 2)
        self.assertEqual(vetoed[0]["held"], "banana (right gripper)")
        self.assertEqual(vetoed[1]["prime_held"], "banana (right gripper)")
        self.assertEqual(finalized["verdict"], "complete",
                         "释放见证后后续 complete 票照常确认")
        self.assertTrue(stopped)

    def test_home_trigger_not_vetoed_for_non_place_instruction(self):
        # 否决谓词与释放门同一口径：非放置类子步不否决——如后续抓取类任务
        # 需要持物归位收尾，归位触发照旧替换。
        judged = {"_judged_text": lambda: "挥舞手臂"}
        home = {"_home_monitor": mock.Mock(),
                "_home_judge_tick": lambda seq: seq <= 2}
        held = {"target_instruction": "挥舞手臂",
                "current_held_object": "香蕉"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "ongoing", **held}, {"state": "ongoing", **held}],
            enforce=True, preset_attrs={**judged, **home})
        self.assertEqual(finalized["verdict"], "complete",
                         "非放置类子步不得被持物否决误伤")
        self.assertFalse(any(e.get("phase") == "home_judge_vetoed" for e in events))

    def test_home_trigger_not_vetoed_when_held_is_uncertain(self):
        # "uncertain/不确定/遮挡" 不算自称持有（与释放门同口径）——否决只拦
        # 模型明说自己还持物的票。
        judged = {"_judged_text": lambda: "把香蕉放到盘子里"}
        home = {"_home_monitor": mock.Mock(),
                "_home_judge_tick": lambda seq: seq <= 2}
        held = {"target_instruction": "把香蕉放到盘子里",
                "current_held_object": "uncertain"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "ongoing", **held}, {"state": "ongoing", **held}],
            enforce=True, preset_attrs={**judged, **home})
        self.assertEqual(finalized["verdict"], "complete")
        self.assertFalse(any(e.get("phase") == "home_judge_vetoed" for e in events))

    def test_judge_row_carries_prev_fingerprint(self):
        # PREVIOUS（上一判定帧）指纹随判定行透传——instances.json 事件级帧绑
        # 定链条补齐（snap 三路 + prev 一帧 + initial 一帧）。
        states = [{"state": "ongoing", "prev_ts": 1788188899.5,
                   "prev_md5": "ff00aa11"}]
        events, _, _, _ = self._run_loop(states, enforce=False)
        rows = [e for e in events if e["phase"] == "watcher_judge"]
        self.assertEqual(rows[0]["prev_ts"], 1788188899.5)
        self.assertEqual(rows[0]["prev_md5"], "ff00aa11")

    def test_complete_blocked_while_prime_held_until_release_witnessed(self):
        """持物先验闸（2026-09-19 判据复核，run-93d542e73413 步 2 原型）：模型
        早前自报持物（seq17/18 banana）后，complete+空报（seq19 none）一律丢票；
        直到一张非 complete 票亲眼报空（释放见证）清先验，后续 complete 才放行。"""
        judged = {"_judged_text": lambda: "把香蕉放到桌子上"}
        held = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "banana"}
        none = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "none"}
        events, finalized, stopped, _ = self._run_loop(
            [{"state": "ongoing", **held},
             {"state": "ongoing", **held},
             {"state": "complete", **none},
             {"state": "complete", **none},
             {"state": "ongoing", **none},
             {"state": "complete", **none},
             {"state": "complete", **none}],
            enforce=True, preset_attrs=judged)
        dropped = [e for e in events if e.get("phase") == "watcher_judge_dropped"]
        self.assertEqual(len(dropped), 2)
        self.assertTrue(all(d["reason"] == "goal_reported_complete_while_prime_held"
                            for d in dropped))
        self.assertEqual(dropped[0]["prime_held"], "banana")
        self.assertEqual(dropped[0]["prime_seq"], 2,
                         "先验随最新一次持物自报续期（seq 只用于复盘溯源）")
        self.assertEqual(finalized["verdict"], "complete")
        self.assertTrue(stopped)

    def test_prime_gate_only_scopes_place_like_instructions(self):
        # 口径与释放门一致：非放置类子步不拦（抓取/提取类任务的完成正当持物）。
        judged = {"_judged_text": lambda: "挥舞手臂"}
        held = {"target_instruction": "挥舞手臂",
                "current_held_object": "香蕉"}
        none = {"target_instruction": "挥舞手臂",
                "current_held_object": "none"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "ongoing", **held},
             {"state": "complete", **none},
             {"state": "complete", **none}],
            enforce=True, preset_attrs=judged)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertFalse(any(e.get("reason") == "goal_reported_complete_while_prime_held"
                             for e in events))

    def test_uncertain_neither_clears_prime_nor_skips_its_block(self):
        # uncertain 不是释放见证：它不清先验；而 complete+uncertain 在先验下仍被
        # 拦（「看不清」不能换「完成」——判据对 wrist-view 模糊的一贯口径）。
        judged = {"_judged_text": lambda: "把香蕉放到桌子上"}
        held = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "banana"}
        unc = {"target_instruction": "把香蕉放到桌子上",
               "current_held_object": "uncertain"}
        events, _, _, _ = self._run_loop(
            [{"state": "ongoing", **held},
             {"state": "ongoing", **unc},
             {"state": "complete", **unc}],
            enforce=False, preset_attrs=judged)
        rows = [e for e in events if e.get("phase") == "watcher_judge_dropped"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "goal_reported_complete_while_prime_held")

    def test_gates_read_production_shape_of_held_field(self):
        # run-ffc17b99922a 实证：_judge_one 真实成果是顶层键，嵌套 "output"
        # 只是老夹具形状——闸门若读错形状即整闸沉默失灵（上线 0 次触发）。
        # 闸门谓词直接拱一次真实形状 + 一次老夹具形状，两路都不许死。
        w = watcher.Watcher.__new__(watcher.Watcher)
        held_top = {"target_instruction": "把香蕉放到盘子里",
                    "current_held_object": "banana"}
        self.assertEqual(w._held_text(held_top), "banana")
        self.assertTrue(w._completion_release_missing(held_top))
        held_nested = {"target_instruction": "把香蕉放到盘子里",
                       "output": {"current_held_object": "banana"}}
        self.assertEqual(w._held_text(held_nested), "banana")
        self.assertTrue(w._completion_release_missing(held_nested))

    def test_complete_with_direct_placement_evidence_witnesses_release(self):
        """释放见证的第二条通道（防死锁，run-ffc17b99922a 复盘补记）：快释放
        场景（爪松开→臂直接回 home）里可能永远没有「ongoing + 空爪」票——
        模型看到的下一帧就是完成态。complete + none + 直接落位证据（dpe=true）
        也算亲眼见证释放：放行且清先验，后续 complete 照常确认。"""
        judged = {"_judged_text": lambda: "把香蕉放到绿色盘子里"}
        held = {"target_instruction": "把香蕉放到绿色盘子里",
                "current_held_object": "banana"}
        witness = {"target_instruction": "把香蕉放到绿色盘子里",
                   "current_held_object": "none",
                   "direct_placement_evidence": True}
        events, finalized, stopped, _ = self._run_loop(
            [{"state": "ongoing", **held},
             {"state": "complete", **witness},   # dpe 见证 → 放行 + 清先验
             {"state": "complete", **witness}],  # 先验已清 → 正常进窗确认
            enforce=True, preset_attrs=judged)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertTrue(stopped)
        self.assertFalse(any(e.get("reason") == "goal_reported_complete_while_prime_held"
                             for e in events))

    def test_stale_prime_auto_releases_complete_votes(self):
        """F5 有界释放：持物先验锁存超过 HELD_PRIME_MAX_TICKS 个有效判定拍既
        无释放见证也无持物续报 → 按陈旧证据自动释放——complete+空报票恢复
        进窗（否则「先验持物、此后模型只报不确定」会把 run 永久锁在丢票
        循环里）。"""
        judged = {"_judged_text": lambda: "把香蕉放到桌子上"}
        held = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "banana"}
        unc = {"target_instruction": "把香蕉放到桌子上",
               "current_held_object": "uncertain"}
        none = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "none"}
        states = ([{"state": "ongoing", **held}]
                  + [{"state": "ongoing", **unc}] * 31   # 31 拍无证人无续报
                  + [{"state": "complete", **none}] * 2)
        events, finalized, stopped, w = self._run_loop(
            states, enforce=True, preset_attrs=judged)
        expired = [e for e in events
                   if e.get("phase") == "watcher_held_prime_expired"]
        self.assertEqual(len(expired), 1, "先验超龄必须留痕释放一次")
        self.assertEqual(expired[0]["prime_held"], "banana")
        self.assertEqual(finalized["verdict"], "complete",
                         "先验过期释放后 complete+空报票照常进窗确认")
        self.assertTrue(stopped)
        dropped = [e for e in events
                   if e.get("reason") == "goal_reported_complete_while_prime_held"]
        self.assertEqual(dropped, [], "超龄先验不得再拦 complete 票")

    def test_fresh_prime_still_blocks_before_max_ticks(self):
        # 新鲜先验（未达 HELD_PRIME_MAX_TICKS）拦截逐字节保持：uncertain 不
        # 动先验，complete+uncertain 照拦；且拦截轮不撞线释放。
        judged = {"_judged_text": lambda: "把香蕉放到桌子上"}
        held = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "banana"}
        unc = {"target_instruction": "把香蕉放到桌子上",
               "current_held_object": "uncertain"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "ongoing", **held}]
            + [{"state": "ongoing", **unc}] * 20  # 未达 30 拍上限
            + [{"state": "complete", **unc}],
            enforce=False, preset_attrs=judged)
        rows = [e for e in events
                if e.get("reason") == "goal_reported_complete_while_prime_held"]
        self.assertEqual(len(rows), 1, "新鲜先验的拦截语义不回归")
        self.assertFalse(any(e.get("phase") == "watcher_held_prime_expired"
                             for e in events))
        self.assertIsNone(finalized["verdict"])

    def test_release_witness_clears_prime_without_expiry_row(self):
        # raw 空报见证清除路径不回归：先验被见证正常清掉时不该出现超龄行——
        # 有界释放只兜「闸门消费点先撞线」的自锁形态；间档全是 ongoing 票时
        # 闸门从不消费先验，见证清除照旧单独生效。
        judged = {"_judged_text": lambda: "把香蕉放到桌子上"}
        held = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "banana"}
        unc = {"target_instruction": "把香蕉放到桌子上",
               "current_held_object": "uncertain"}
        none = {"target_instruction": "把香蕉放到桌子上",
                "current_held_object": "none"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "ongoing", **held}]
            + [{"state": "ongoing", **unc}] * 31
            + [{"state": "ongoing", **none}]       # 释放见证清先验
            + [{"state": "complete", **none}] * 2,
            enforce=True, preset_attrs=judged)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertFalse(any(e.get("phase") == "watcher_held_prime_expired"
                             for e in events),
                         "见证清除路径不得触发超龄释放")
        dropped = [e for e in events
                   if e.get("reason") == "goal_reported_complete_while_prime_held"]
        self.assertEqual(dropped, [])

    def test_dual_rules_probe_only_in_wall_ticks(self):
        # F10 探针去重（2026-09-19 起从「判定拍」迁到「墙钟拍」）：探测搬进
        # _rules_tick_due（一拍一次 GetState 同喂两条监测，逐拍语义由
        # test_motion_judge.SharedProbeTests 护航）；判定轮方法只补拍+读锁存，
        # 不再接收探测参数。
        probes = []
        ticks = []
        preset = {
            "_home_monitor": mock.Mock(),
            "_motion_monitor": mock.Mock(),
            "_probe_robot_state": lambda: probes.append(1) or ("RESP", None),
            "_home_judge_tick": lambda seq, probe=None:
                ticks.append(("home", probe)) or False,
            "_motion_judge_tick": lambda seq, probe=None:
                ticks.append(("motion", probe)) or False,
        }
        self._run_loop(["ongoing", "ongoing"], preset_attrs=preset)
        self.assertEqual([t[0] for t in ticks],
                         ["home", "motion", "home", "motion"])
        self.assertTrue(all(t[1] is None for t in ticks),
                        "判定轮不再接收共享探测（探测在墙钟拍里）")
        self.assertLessEqual(len(probes), 1,
                             "毫秒级跑完的循环至多一拍到期探测")

    def test_failed_judge_call_does_not_vote(self):
        """判定调用失败（超时/网关 5xx）不是一票 ongoing：只留痕，不进滑窗。

        容器实测：VLM_WATCHER_JUDGE_TIMEOUT=3 对上远端网关时 18 次里 14 次是这类
        失败——旧行为把它们当 ongoing 塞进窗口，既看不见又污染确认。"""
        failed = {"judge_failed": "TimeoutError"}
        events, finalized, _, _ = self._run_loop([
            {"state": "ongoing", **failed},
            {"state": "ongoing", **failed},
            {"state": "complete"},
            {"state": "complete"},
        ], enforce=True)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertEqual(len([e for e in events
                              if e.get("phase") == "watcher_judge_failed"]), 2)
        self.assertFalse(any(e.get("phase") == "watcher_candidate" for e in events[:1]),
                         "失败轮不得变成候选")

    def test_repeated_judge_failures_raise_a_teaching_log(self):
        # 判定多数失败时必须有人说话：现象本来只是"判定永远 ongoing"。
        failed = [{"state": "ongoing", "judge_failed": "TimeoutError"}] * 12
        events, _, _, _ = self._run_loop(failed, enforce=False)
        unhealthy = [e for e in events if e.get("phase") == "watcher_judge_unhealthy"]
        self.assertEqual(len(unhealthy), 1)
        # 告警在第 JUDGE_CALL_ALERT_AFTER 次调用时触发，记的是当时的计数。
        self.assertEqual(unhealthy[0]["calls"],
                         watcher.Watcher.JUDGE_CALL_ALERT_AFTER)
        self.assertEqual(unhealthy[0]["failures"], unhealthy[0]["calls"])

    def test_error_vote_is_ignored_when_the_target_was_located_recently(self):
        """缺席宽限：同一模型 10 秒前还定位到目标 → 这次的"缺席"票不算（只是被挡）。"""
        judged = {"_judged_text": lambda: "把绿色方块放到白筐里"}
        seen = {"target_instruction": "把绿色方块放到白筐里", "snap_ts": 1000.0,
                "output": {"named_objects_located": "all"}}
        absent = {"target_instruction": "把绿色方块放到白筐里", "snap_ts": 1010.0,
                  "output": {"named_objects_located": "绿色方块"}}
        events, finalized, stopped, _ = self._run_loop(
            [{"state": "ongoing", **seen},
             {"state": "error", **absent},
             {"state": "error", **absent}],
            enforce=True, preset_attrs=judged)
        dropped = [e for e in events if e.get("phase") == "watcher_judge_dropped"]
        self.assertEqual(len(dropped), 2)
        self.assertEqual(dropped[0]["reason"], "absent_but_located_recently")
        self.assertIsNone(finalized["verdict"], "宽限内的缺席票不得确认 error")
        self.assertFalse(stopped, "宽限内的缺席票不得停机")

    def test_error_vote_counts_after_the_grace_window(self):
        # 反过来：目标很久没被定位（超过宽限）→ 缺席票照常计票并可确认。
        judged = {"_judged_text": lambda: "把绿色方块放到白筐里"}
        seen = {"target_instruction": "把绿色方块放到白筐里", "snap_ts": 1000.0,
                "output": {"named_objects_located": "all"}}
        late = {"target_instruction": "把绿色方块放到白筐里",
                "snap_ts": 1000.0 + watcher.Watcher.ABSENCE_GRACE_S + 5.0,
                "output": {"named_objects_located": "绿色方块"}}
        events, finalized, _, _ = self._run_loop(
            [{"state": "ongoing", **seen},
             {"state": "error", **late},
             {"state": "error", **late}],
            enforce=True, preset_attrs=judged)
        self.assertEqual(finalized["verdict"], "error",
                         "超过宽限的缺席必须照旧判 error")
        self.assertFalse(any(e.get("phase") == "watcher_judge_dropped" for e in events))

    def test_release_gate_accepts_uncertain_held_reports(self):
        # 「不确定/被遮挡」正是模型该说的话，不算自称持有。
        judged = {"_judged_text": lambda: "把香蕉放到盘子里"}
        unsure = {"target_instruction": "把香蕉放到盘子里",
                  "current_held_object": "不确定（被机械臂遮挡）"}
        events, finalized, _, _ = self._run_loop(
            [{"state": "complete", **unsure},
             {"state": "complete", **unsure}],
            enforce=True, preset_attrs=judged)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertFalse(any(e.get("phase") == "watcher_judge_dropped" for e in events))


class GripperTimelineTests(unittest.TestCase):
    """判定 prompt 里的机械测量块（夹爪开合时间线）。

    historical fact this encodes: complete votes fired while the target was still in
    the gripper (53% of them before the first proven release), because the judge had
    no way to know whether the gripper had ever let go.
    """

    def _bare(self, samples):
        import collections
        w = watcher.Watcher.__new__(watcher.Watcher)
        w._state_samples = collections.deque(samples, maxlen=24)
        return w

    def test_sampler_reads_both_grippers_and_survives_failure(self):
        """取样器走宿主已有的 core._motion（不自己解析 proto），失败只返回 None。

        这条是现网抓到的：取样器一开始写成 core.memory_lane._motion()，而 watcher/core
        只把 _motion 绑在自己命名空间里——AttributeError 被兜住以后表现为"永远没有
        机械样本"，且日志里一个错都不留。"""
        class _Arm:
            def __init__(self, value):
                self.gripper = value

        class _State:
            left = _Arm(0.28)
            right = _Arm(1.10)

        w = watcher.Watcher.__new__(watcher.Watcher)
        w.args = mock.Mock(robot_address="127.0.0.1:50054")
        with mock.patch.object(watcher.core, "_motion",
                               return_value=(object(), lambda: "req")), \
             mock.patch.object(watcher.core.motion_client, "call",
                               return_value=_State()) as patched:
            sample = w._sample_gripper_state()
        self.assertIsNotNone(sample)
        _ts, openings = sample
        self.assertEqual(openings, {"left": 0.28, "right": 1.10})
        self.assertEqual(patched.call_args[0][0], "GetState")
        with mock.patch.object(watcher.core, "_motion",
                               side_effect=RuntimeError("no proto")):
            self.assertIsNone(w._sample_gripper_state())

    def test_open_gripper_is_a_hard_denial(self):
        w = self._bare([(0.0, {"left": 1.20, "right": 1.10}),
                        (1.0, {"left": 1.22, "right": 1.15}),
                        (2.0, {"left": 1.18, "right": 1.12})])
        text = w._gripper_timeline()
        self.assertIn("机械测量", text)
        self.assertIn("左臂夹爪开合 1.18–1.22", text)
        self.assertIn("一次都没有闭合过", text)
        self.assertIn("不可能夹住任何东西", text)

    def test_closed_gripper_is_context_not_a_denial(self):
        w = self._bare([(0.0, {"left": 0.02, "right": 0.03}),
                        (1.0, {"left": 0.01, "right": 0.02})])
        text = w._gripper_timeline()
        self.assertIn("一直闭合", text)
        self.assertIn("不能据此断定没有抓取", text)
        self.assertNotIn("不可能夹住任何东西", text)

    def test_transitions_are_reported_with_their_times(self):
        w = self._bare([(0.0, {"left": 0.02, "right": 1.20}),
                        (1.0, {"left": 0.02, "right": 1.20}),
                        (2.0, {"left": 0.02, "right": 0.10}),
                        (3.0, {"left": 0.02, "right": 0.90})])
        text = w._gripper_timeline()
        self.assertIn("右臂夹爪开合", text)
        self.assertIn("T+2.0s 闭合", text)
        self.assertIn("T+3.0s 张开", text)

    def test_no_samples_means_no_block(self):
        self.assertEqual(self._bare([])._gripper_timeline(), "")
        self.assertEqual(self._bare([(0.0, {"left": 0.0, "right": 0.0})])._gripper_timeline(), "")

class JudgeSourceTagTests(unittest.TestCase):
    """判定者标签：watcher.log 给本进程产出默认打 judge=model，人工辅助自带
    judge=human_assist 的事件不被覆盖——live 泳道角标/紫色外圈与回放详情
    都读这个键区分「这条是谁判的」。"""

    def test_log_defaults_to_model_and_preserves_human(self):
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            watcher.log({"phase": "watcher_judge", "state": "ongoing"})
            watcher.log({"phase": "watcher_judge", "state": "complete",
                         "judge": "human_assist"})
        rows = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assertEqual(rows[0]["judge"], "model")
        self.assertEqual(rows[1]["judge"], "human_assist")


class TakeoverOnErrorTests(unittest.TestCase):
    """失败转接管（takeover_on_error）：滑窗确认 error 不再停机终局——落接管
    请求哨兵（server 消费后按接管设定受理人工接管）、判定与 run 继续；
    complete 提交不受影响照常停机；无接管请求哨兵时退回原停机路径。"""

    def _run(self, states, **kw):
        return SlidingWindowVoteTests._run_loop(
            self, states, enforce=True, **kw)

    def test_confirmed_error_requests_takeover_instead_of_stopping(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        events, finalized, stopped, _ = self._run(
            ["error", "error", "error"],
            takeover_on_error=True, takeover_request_file=str(req_file))
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        # 穿越锁存：一次确认失败只发一条（seq2 凑齐第 2 票），第 3 票不重复。
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["seq"], 2)
        self.assertEqual(stops[0]["state"], "error")
        self.assertFalse(stops[0]["enforced"])
        self.assertTrue(stops[0]["takeover"])
        self.assertFalse(stopped, "失败转接管绝不能落 stop 哨兵（run 不自动结束）")
        self.assertTrue(req_file.exists(), "确认失败必须落接管请求哨兵")
        self.assertIsNone(finalized["verdict"],
                          "转接管不产生终局——run 与判定都继续")

    def test_latch_rearms_after_votes_drop_and_refires(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        # 第一簇确认（seq1-2）→ 发请求；票数跌出窗口后重新武装，第二簇
        # （seq8-9）再发一次——那次失败是新的一次。
        events, _, stopped, _ = self._run(
            ["error", "error", "ongoing", "ongoing", "ongoing", "ongoing",
             "ongoing", "error", "error"],
            takeover_on_error=True, takeover_request_file=str(req_file))
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual([e["seq"] for e in stops], [2, 9])
        self.assertTrue(all(e["takeover"] for e in stops))
        self.assertFalse(stopped)

    def test_takeover_release_resets_window_and_refires_divert(self):
        # 用户场景回归：确认 error 转接管（seq2）→ 人接管期间 error 持续
        # （seq3-4 被穿越锁存静默吞掉）→ 人交回模型（接管哨兵「在→撤」的
        # 下降沿）但失败原因并未消失。旧行为：锁存永久卡死，此后再也不发
        # 接管请求；修复后：交回沿清投票道与锁存，仍失败时 ~need 票内再次
        # 发出接管请求（seq6 的第二条 watcher_stop）。
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        events, finalized, stopped, _ = self._run(
            ["error"] * 6,
            takeover_on_error=True, takeover_request_file=str(req_file),
            # 播种 False；seq1-2 圈接管未发生；seq3-4 圈接管系相位中；
            # seq5 圈哨兵已撤（人交回模型）= 下降沿。
            takeover_active=[False, False, False, True, True, False, False])
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual([e["seq"] for e in stops], [2, 6],
                         "交回模型后持续失败必须重新武装并再发一次接管请求")
        self.assertTrue(all(e["takeover"] for e in stops))
        resets = [e for e in events if e["phase"] == "watcher_votes_reset"]
        self.assertEqual(len(resets), 1)
        self.assertEqual(resets[0]["reason"], "takeover_released")
        # 接管进入沿同样留痕（主判断泳道的阶段标记）；接管恒抑制（只认人工）。
        enters = [e for e in events if e["phase"] == "watcher_takeover"]
        self.assertEqual(len(enters), 1)
        self.assertEqual(enters[0]["state"], "enter")
        self.assertTrue(enters[0]["judge_suppressed"])
        # 交回后的第一票只是候选——窗口被清空、旧票不凑数。
        candidates = [e for e in events if e["phase"] == "watcher_candidate"
                      and e.get("state") == "error"]
        self.assertEqual(candidates[-1]["seq"], 5)
        self.assertEqual(candidates[-1]["count"], 1)
        self.assertFalse(stopped, "转接管绝不能落 stop 哨兵")
        self.assertIsNone(finalized["verdict"])

    def test_reset_vote_lane_clears_all_latches(self):
        # 清道 helper 的直接单测：滑窗 / mistake 穿越锁存 / mistake 升级
        # 转接管锁存一并清零，返回 None 供调用方复位穿越锁存 voted_state。
        from collections import deque
        w = watcher.Watcher.__new__(watcher.Watcher)
        w._mistake_latched = True
        w._takeover_escalate_latched = True
        window = deque(["error", "error"], maxlen=5)
        voted_state = w._reset_vote_lane(window)
        self.assertIsNone(voted_state, "返回 None = 调用方复位 voted_state")
        self.assertEqual(list(window), [])
        self.assertFalse(w._mistake_latched)
        self.assertFalse(w._takeover_escalate_latched)

    def test_takeover_still_active_no_reset(self):
        # 接管系相位持续中（只有「在」没有「撤」）：无下降沿 → 不重置，
        # 确认 error 仍被穿越锁存吞掉——锁存只在交回时解除。
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        events, _, stopped, _ = self._run(
            ["error"] * 4,
            takeover_on_error=True, takeover_request_file=str(req_file),
            takeover_active=[False, False, False, True, True])
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual([e["seq"] for e in stops], [2])
        self.assertFalse([e for e in events
                          if e["phase"] == "watcher_votes_reset"])
        self.assertFalse(stopped)

    def test_takeover_enter_event_fires_once(self):
        # 进入沿只触发一次（整个接管 episode 一行），不随每圈重复打。
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        events, _, _, _ = self._run(
            ["error"] * 3,
            takeover_on_error=True, takeover_request_file=str(req_file),
            takeover_active=[False, True, True, True, True])
        enters = [e for e in events if e["phase"] == "watcher_takeover"]
        self.assertEqual(len(enters), 1)
        self.assertEqual(enters[0]["state"], "enter")

    def test_judging_suppressed_during_takeover(self):
        # 接管就是接管（开关已移除、恒抑制）：接管系相位中模型判定行照常
        # 留痕，但不进滑窗——确认阈值永远凑不齐，转接管/候选/终局一概不发生；
        # 接管期只认人工。
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        events, finalized, stopped, _ = self._run(
            ["error"] * 4,
            takeover_on_error=True, takeover_request_file=str(req_file),
            takeover_active=[True])  # 播种即接管中
        judges = [e for e in events if e["phase"] == "watcher_judge"]
        self.assertEqual(len(judges), 4, "模型判定行照常留痕")
        self.assertFalse([e for e in events
                          if e["phase"] in ("watcher_stop", "watcher_candidate")])
        self.assertFalse(stopped)
        self.assertFalse(req_file.exists(), "被抑制的票绝不能触发接管请求")
        self.assertIsNone(finalized["verdict"])

    def test_complete_still_terminates_under_takeover_on_error(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        req_file = Path(tmp.name) / "takeover_request"
        events, finalized, stopped, _ = self._run(
            ["error", "error", "complete", "complete"],
            takeover_on_error=True, takeover_request_file=str(req_file))
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual([(e["state"], e["enforced"]) for e in stops],
                         [("error", False), ("complete", True)])
        takeover_rows = [e for e in stops if e.get("takeover")]
        self.assertEqual(len(takeover_rows), 1)
        self.assertEqual(takeover_rows[0]["state"], "error",
                         "转接管标记只属于 error 行——complete 照常真实停机")
        self.assertTrue(req_file.exists())
        self.assertTrue(stopped, "complete 确认必须照常落 stop 哨兵")
        self.assertEqual(finalized["verdict"], "complete")

    def test_no_request_file_falls_back_to_plain_stop(self):
        # 开关开但没有接管请求哨兵（老 server / 手工拉起）= 原停机路径。
        events, finalized, stopped, _ = self._run(
            ["error", "error"], takeover_on_error=True)
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual(len(stops), 1)
        self.assertTrue(stops[0]["enforced"])
        self.assertNotIn("takeover", stops[0])
        self.assertTrue(stopped)
        self.assertEqual(finalized["verdict"], "error")

    def test_switch_off_keeps_plain_stop(self):
        events, finalized, stopped, _ = self._run(
            ["error", "error"], takeover_on_error=False)
        self.assertTrue(stopped)
        self.assertEqual(finalized["verdict"], "error")


class CandidateBoostTests(unittest.TestCase):
    """终局候选(票数未满)→ collector 唤醒 dispatcher 立即补一判确认票,不等完整
    节奏;冷却(一个节奏间隔)内连续候选只补一次;已确认的判定不补。"""

    def _run_loop(self, states, confirm_n=2, confirm_window=5, enforce=False):
        return SlidingWindowVoteTests._run_loop(self, states, confirm_n,
                                                confirm_window, enforce)

    def test_first_candidate_boosts_following_are_cooled(self):
        # 两个候选间隔 1s < judge_interval(2.5s 冷却)→ 首个补判,次个抑制。
        # Patch only the judge clock. Replacing the process-wide time.time
        # lets unrelated background threads consume these two scripted ticks.
        clock = mock.Mock(wraps=watcher.time)
        clock.time.side_effect = [1000.0, 1001.0]
        with mock.patch("watcher.verdict_mixin.time", clock):
            events, _, _, w = self._run_loop(["complete", "error"], enforce=False)
        cands = [e for e in events if e["phase"] == "watcher_candidate"]
        self.assertEqual(len(cands), 2)
        self.assertTrue(cands[0]["boost"])        # 首个候选触发补判
        self.assertFalse(cands[1]["boost"])       # 冷却内 → 抑制
        self.assertTrue(w._boost_tick.is_set(), "补判信号必须已置位")

    def test_cooldown_expiry_allows_new_boost(self):
        # 两个候选间隔 3s > 冷却(2.5s)→ 两次都补判。
        clock = mock.Mock(wraps=watcher.time)
        clock.time.side_effect = [1000.0, 1003.0]
        with mock.patch("watcher.verdict_mixin.time", clock):
            events, _, _, _ = self._run_loop(["complete", "error"], enforce=False)
        cands = [e for e in events if e["phase"] == "watcher_candidate"]
        self.assertEqual(len(cands), 2)
        self.assertTrue(all(e["boost"] for e in cands))

    def test_confirmed_verdict_never_boosts(self):
        events, _, stopped, _ = self._run_loop(
            ["complete", "complete", "complete"], enforce=True)
        self.assertTrue(stopped)
        candidates = [e for e in events if e["phase"] == "watcher_candidate"]
        self.assertEqual(len(candidates), 1, "第一票是候选,第二票即确认")
        self.assertTrue(candidates[0]["boost"])

    def _bare_dispatcher(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = watcher.Watcher.__new__(watcher.Watcher)
        w.stop_file = Path(tmp.name) / "stop"
        w._stop_dispatch = threading.Event()
        w._boost_tick = threading.Event()
        return w

    def test_boost_wakes_dispatcher_tick_early(self):
        w = self._bare_dispatcher()
        threading.Timer(0.2, w._boost_tick.set).start()
        t0 = time.time()
        self.assertFalse(w._wait_tick(2.5), "boost = 立即补一判,不是停派判")
        self.assertLess(time.time() - t0, 1.0,
                        "boosted tick must not sleep out the full cadence")

    def test_stop_still_beats_the_tick(self):
        w = self._bare_dispatcher()
        w._stop_dispatch.set()
        t0 = time.time()
        self.assertTrue(w._wait_tick(2.5))
        self.assertLess(time.time() - t0, 1.0)


class MotionMonitorPromptTests(unittest.TestCase):
    """The stock task prompt is where the judging STANDARD lives — pin its key rules."""

    @classmethod
    def setUpClass(cls):
        # 判据 = Link 内置那一套（watcher/link_task.py）：预设文件层已取消。
        cls.prompt = watcher.LINK_JUDGE_PROMPT

    def test_emits_ongoing_vocabulary(self):
        self.assertIn('"state":"complete|ongoing|mistake|error"', self.prompt)
        self.assertIn('"action_match":true|false|null', self.prompt)

    def test_recoverable_failures_are_ongoing(self):
        # spoon-missed-the-bowl class: dropped but reachable = ongoing, never error
        self.assertIn("slipped but remains recoverable", self.prompt)

    def test_unrecoverable_cases_are_error(self):
        self.assertIn("physically unrecoverable", self.prompt)
        self.assertIn("CURRENT directly shows", self.prompt)

    def test_absent_named_object_is_error(self):
        # 指令点名的目标/目的地/引用物从未在场 = 完成条件不可满足 → error（唯一
        # 打扰大脑的失败路径），不得退 ongoing/mistake，也不许用「视野盲区/证据
        # 不足」开脱持续性缺席；模型有「指令提及即存在」的先验（会把边缘杂物脑补成
        # 点名物），所以判据显式禁止脑补并要求输出结构化在场性字段。
        self.assertIn("Presence check for named objects", self.prompt)
        self.assertIn("target, destination, or referenced item", self.prompt)
        self.assertIn("completion condition is then unsatisfiable", self.prompt)
        self.assertIn("required object absent", self.prompt)
        self.assertIn("never convert it into ongoing or a mistake verdict", self.prompt)
        self.assertIn("excuse it as a hidden CURRENT area", self.prompt)
        self.assertIn("instruction presupposition is not evidence", self.prompt)

    def test_named_object_presence_is_a_structured_field(self):
        # 在场性检查必须逐帧显式作答（字段先于 state 输出），不能埋在散文里。
        self.assertIn('"named_objects_located":', self.prompt)
        self.assertIn("fill named_objects_located FIRST", self.prompt)

    def test_uncertainty_defaults_to_ongoing(self):
        self.assertIn("relevant CURRENT area is hidden", self.prompt)

    def test_object_identity_is_part_of_the_goal(self):
        # 外观相似物(同色不同类别/形状)放到目标位 ≠ complete;判据保持抽象,不钉具体案例。
        self.assertIn("category-defining", self.prompt)
        self.assertIn("defining shape/proportions", self.prompt)
        self.assertIn("never color alone", self.prompt)

    def test_prompt_stays_case_agnostic(self):
        # 通用性回归:不得泄漏具体对象、事故场景、目的地或平台阈值。
        for leaked in ("marker", "马克笔", "小零食", "白色篮子", "棕色纸盒",
                       "red-and-white", "spoon", "bowl", "white basket",
                       "brown box", "x>0.35"):
            self.assertNotIn(leaked, self.prompt)

    def test_disappearance_is_not_arrival(self):
        # 真实事故钉死：单个目标无放置动作地“消失”不等于到达——判据显式禁止；
        # 但对「全部实例离场 + 见过放向容器的动作」禁止用容器不透明卡死 complete。
        self.assertIn("positive CURRENT destination evidence", self.prompt)
        self.assertIn("Disappearance alone", self.prompt)

    def test_gripper_target_blocks_until_release_without_proximity_guess(self):
        self.assertIn("correct, recoverable attempt in progress", self.prompt)
        self.assertIn("action_match=true", self.prompt)

    def test_wrong_target_is_recoverable_but_must_be_flagged(self):
        # 抓了相似物/放错容器 → 可纠 mistake,reason 必须点名错配(证据进记忆)。
        self.assertIn("it is a non-target", self.prompt)
        self.assertIn("action_match=false", self.prompt)

    def test_wrong_destination_is_recoverable_but_must_be_flagged(self):
        # 放进了违背指令的容器 → 可纠 mistake,一步 detour 可修。
        self.assertIn("current relation contradicts the instruction", self.prompt)

    def test_mistake_requires_named_wrong_evidence(self):
        # run-78dcf81f 事故钉死：空夹爪/还没做完被大量判成 mistake（38/117）。
        # 判据：mistake 必须能点名具体的错对象/错目的地，未完成的子步不是错误。
        self.assertIn("POSITIVE current evidence", self.prompt)
        self.assertIn("NAME the specific wrong object", self.prompt)
        self.assertIn("specific wrong destination", self.prompt)
        self.assertIn("unfinished sub-step is not a wrong action", self.prompt)

    def test_empty_grippers_and_transit_are_never_mistake(self):
        self.assertIn("empty grippers", self.prompt)
        self.assertIn("still in transit", self.prompt)

    def test_uncertain_held_identity_is_not_a_mismatch(self):
        # 看不清 ≠ 拿错：遮挡/模糊/identity 只能猜时 action_match=null + ongoing。
        self.assertIn("action_match=null", self.prompt)
        self.assertIn("occluded, blurry, partly hidden", self.prompt)

    def test_prompt_uses_memory_without_timing_heuristics(self):
        self.assertIn("$mid_term_block", self.prompt)
        self.assertIn("$long_term", self.prompt)
        self.assertIn("past transitions", self.prompt)
        # 时间阈值不是物理证据，不能靠累计时长制造状态。
        for leaked in (">= 40 s", ">= 60 s", "repeated off-instruction"):
            self.assertNotIn(leaked, self.prompt)

    def test_current_outranks_memory_contradicted_events(self):
        # run-89d82a652eb5: 记忆 lane 把「从篮内取出」方向记反成「放置入篮」并标了
        # direct 证据；judge 让这条被画面反驳的记忆与 CURRENT 对峙，目标明明已达成
        # 却判 ongoing（「矛盾、目标关系未达成」）。规则：CURRENT 直接反驳的记忆事件
        # 作废，不许再拿来与 CURRENT 对峙或复述为矛盾。
        self.assertIn("CURRENT outranks memory", self.prompt)
        self.assertIn("remembered event is void", self.prompt)
        self.assertIn("remaining consistent events", self.prompt)

    def test_previous_frame_pair_reads_motion_and_settlement(self):
        # 2026-09-19 误票事故钉死：目标还在夹爪/下移途中就误判 complete——
        # 单帧 CURRENT 分不出「正往目的地放」与「已放好」。判据要求用
        # PREVIOUS→CURRENT 配对读位移方向与落定；配对仍显示运动/持物 ≠ complete。
        self.assertIn("PREVIOUS-to-CURRENT pair", self.prompt)
        self.assertIn("not settled yet - do not answer complete", self.prompt)
        self.assertIn("settled in place between PREVIOUS and CURRENT", self.prompt)
        self.assertIn("it never vetoes CURRENT", self.prompt)

    def test_mechanical_binding_hard_gate_for_release(self):
        # 2026-09-19 run-93d542e73413：香蕉全程夹在右指间，「腕图看不清 + 机械
        # 块一直闭合」被模型读成「已释放」→ complete 幻觉链（seq16/19）。判据
        # 加硬门：机械块是本体感受真值；左臂=LEFT WRIST、右臂=RIGHT WRIST 成
        # 对互查；宣告夹爪已空必须有正向证据——看不见/模糊/一直闭合一律不算。
        self.assertIn("Mechanical-block binding (hard gate)", self.prompt)
        self.assertIn("左臂 (left arm) is exactly the CURRENT LEFT WRIST view",
                      self.prompt)
        self.assertIn("右臂 (right arm) is exactly the CURRENT RIGHT WRIST view",
                      self.prompt)
        self.assertIn("PROVEN RELEASED", self.prompt)
        self.assertIn("closed-all-along NEVER reads as released", self.prompt)
        self.assertIn("proven empty or away", self.prompt)


class LinkBuiltinStandardTests(unittest.TestCase):
    """原稳健版并进唯一一套内置判据的部分：过程纵深 + 正向纠偏证据要求。"""

    @classmethod
    def setUpClass(cls):
        cls.task = watcher.load_task()
        cls.prompt = cls.task.judge_prompt

    def test_builtin_standard_flags(self):
        # 过程记忆纵深取原稳健版的 12 段（跨子步的目标身份连续性靠它）；
        # 纠偏指令走严格措辞；平台侧的两个结论改写已退场。
        self.assertEqual(self.task.judge_mid_term_limit, 12)
        self.assertTrue(self.task.strict_correction)
        self.assertFalse(hasattr(self.task, "strict_mistake_contract"))
        self.assertFalse(hasattr(self.task, "recover_missing_target"))

    def test_prompt_keeps_seen_targets_out_of_error(self):
        # 「暂时看不见」≠「从来没出现过」：三条 hard 条件 + 暂时遮挡的口径都在判据里。
        self.assertIn("temporarily hidden", self.prompt)
        self.assertIn("it was never seen in ANY CURRENT view of this run", self.prompt)
        self.assertIn("no process-memory event ever touched it", self.prompt)

    def test_prompt_requires_positive_mistake_evidence(self):
        self.assertIn("state=mistake requires action_match=false backed by POSITIVE current evidence",
                      self.prompt)
        self.assertIn("Never convert 'I cannot see clearly' into a mistake verdict",
                      self.prompt)


class MistakeStateTests(unittest.TestCase):
    """第四态 mistake（§4.2）：词汇归一化——mistake 直通、未知值退 ongoing。"""

    def _judge(self, raw_text):
        w = _bare_watcher(self)
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(watcher, "k3_call",
                               return_value=(raw_text, 0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            return w._judge_one(1, snap, time.time())

    def test_mistake_passes_through(self):
        res = self._judge('{"state": "mistake", "reason": "抓错对象"}')
        self.assertEqual(res["state"], "mistake")

    def test_unknown_state_folds_to_ongoing(self):
        # 模型即兴状态词绝不能伪装成终局或假 mistake。
        res = self._judge('{"state": "sidetracked", "reason": "x"}')
        self.assertEqual(res["state"], "ongoing")


class _FakeMailer:
    """同步捕获 Mailer.send 的桩（deliver 线程照常跑，测试等待 done 事件）。"""

    def __init__(self):
        self.sent = []
        self.done = threading.Event()

    def send(self, mail):
        self.sent.append(mail)
        self.done.set()
        return {"status": "sent", "mail": mail}


class _SeqFixture:
    """judge_loop 的指令清单/mistake 版裸 watcher（绕开 grpc/记忆）。"""

    @staticmethod
    def build(testcase, states, steps=("s1", "s2"), correction=True,
              mistake_need=2, max_corrections=3, cycles_budget=5,
              vla_cycles=0, enforce=True, confirm_n=2, step_tags=None,
              step_mail=False, rearm_need=3):
        import concurrent.futures
        import tempfile
        from argparse import Namespace

        import plan as P

        tmp = tempfile.TemporaryDirectory()
        testcase.addCleanup(tmp.cleanup)
        plan_path = str(Path(tmp.name) / "plan.json")
        plan = P.create(plan_path, task="总目标", instructions=list(steps),
                        has_motion=True)
        w = watcher.Watcher.__new__(watcher.Watcher)
        w.stop_file = Path(tmp.name) / "stop"
        w.plan_file = plan_path
        w._plan = plan
        w._plan_lock = threading.Lock()
        w._mistake_latched = False
        w._episode = None
        w._rearm_streak = None
        w.pause_file = None
        w._pause_logged = False
        w.lt_lock = threading.Lock()
        w.mid_terms = []
        w._step_history = []
        w._step_started_at = time.time()
        w.args = Namespace(
            confirm_n=confirm_n, confirm_window=5, enforce_stop=enforce,
            judge_interval_s=2.5, correction=correction,
            mistake_confirm_n=mistake_need, correction_cycles=cycles_budget,
            max_corrections_per_step=max_corrections,
            correction_rearm_n=rearm_need,
            step_mail=step_mail,
            # 逐步复核邮件需要的信封字段（终局邮件同名词段）。
            task_id="t-fixture", instance_id="cerebellum-test",
            brain_id="brain-test", instruction="s1 → s2",
            watcher_scheme="link",
        )
        w.mailer = _FakeMailer()
        w.start_time = time.time()
        w.task = mock.Mock()
        w.task.stop_states = ["complete", "error"]
        w._stop_dispatch = threading.Event()
        w._stop_dispatch.set()
        w._boost_tick = threading.Event()
        w._last_boost = 0.0
        w._inflight_lock = threading.Lock()
        w._next_seq = len(states)
        w._inflight = {}
        for i, s in enumerate(states, 1):
            fut = concurrent.futures.Future()
            res = {"seq": i, "elapsed": i, "state": s, "reason": f"r{i}",
                   "infer_s": 0.1, "finish": "stop",
                   "triggered_ts_unix_ms": None}
            # 派发步章（§4.2 陈票丢弃）：None = 未打章（旧路径/无 plan），幂为非空
            # 时 judge_loop 会与当前活动步比对，不一致即整条丢弃。
            if step_tags is not None and step_tags[i - 1] is not None:
                res["step"] = step_tags[i - 1]
            fut.set_result(res)
            w._inflight[i] = fut
        w._hist_lock = threading.Lock()
        w.history = []
        w._executor = mock.Mock()
        w.buf_lock = threading.Lock()
        w._latest_snapshot = None
        finalized = {}
        w._finalize = lambda v, r: finalized.update(verdict=v, reason=r)
        w._generate_correction = lambda reason, evidence=None: "放回桌上"
        cyc = {"n": vla_cycles}

        class _Vla:
            def snapshot(self2):
                # 与真实 VlaStatus.snapshot() 同构：available=False（无日志源）
                # 时时钟对停摆监控不可见——夹具模拟的是「VLA 日志存在」的常态。
                return {"available": True, "cycles_completed": cyc["n"]}

        w.vla = _Vla()
        return w, plan_path, plan, finalized, cyc

    @staticmethod
    def run(w):
        events = []
        with mock.patch.object(watcher.core, "log", side_effect=lambda e: events.append(e)):
            w.judge_loop()
        return events


class InstructionSequencerTests(unittest.TestCase):
    """指令清单（§4.2）：非最后一步 complete 确认 = 推进子步（不停 run）；最后
    一步 complete 照旧终局。"""

    def test_complete_on_non_last_step_advances_without_stop(self):
        w, plan_path, plan, finalized, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("抓香蕉", "放进碗"))
        events = _SeqFixture.run(w)
        adv = [e for e in events if e["phase"] == "watcher_step_advance"]
        self.assertEqual(len(adv), 1)
        self.assertEqual((adv[0]["completed_step"], adv[0]["step"]), (1, 2))
        self.assertEqual(adv[0]["instruction"], "放进碗")
        stops = [e for e in events if e["phase"] == "watcher_stop" and e["enforced"]]
        # 只有最后一步确认才落 stop 哨兵
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["state"], "complete")
        self.assertTrue(w.stop_file.exists())
        import plan as P
        final = P.load(plan_path)
        self.assertEqual([s["status"] for s in final["steps"]], ["complete", "complete"])
        self.assertEqual(final["active"], 2)
        self.assertEqual(finalized["verdict"], "complete")
        # 推进步进了台账
        self.assertEqual(w._step_history[0]["verdict"], "complete")
        self.assertEqual(w._step_history[0]["id"], 1)

    def test_step_advance_starts_fresh_home_cycle(self):
        """步推进 = 新归位周期（run-65d49c13e56a 事故钉死）：推进点必须复位
        归位周期——消费锁只靠「实测出带」解锁，判定节拍漏看出带窗口后焊死，
        新子步进 home 区停再久也不触发。"""
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("抓香蕉", "放进碗"))
        resets = []
        w._home_monitor = mock.Mock()
        w._home_judge_reset_cycle = lambda: resets.append(1)
        _SeqFixture.run(w)
        self.assertEqual(len(resets), 1, "一次步推进开一次新归位周期")
        self.assertEqual(finalized["verdict"], "complete")

    def test_rule_lane_advances_without_waiting_for_model_votes(self):
        """规则道独立生效（人工 > 规则 > 模型）：归位触发锁存置位即推进——
        不等下一个模型判定轮，模型票全是 ongoing 也照样推（条件评估/确认
        都已在规则自己的墙钟拍里完成）。run-65d49c13e56a 复盘建制。"""
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["ongoing"] * 4, steps=("s1", "s2"))
        w._home_monitor = mock.Mock()
        w._home_trigger_latch = True
        w._home_trigger_step = 1
        events = _SeqFixture.run(w)
        adv = [e for e in events if e["phase"] == "watcher_step_advance"]
        self.assertEqual(len(adv), 1)
        self.assertEqual(adv[0]["reason"], watcher.core.home_judge.VOTE_NOTE)
        rule_rows = [e for e in events if e.get("phase") == "watcher_judge"
                     and e.get("lane") == "rule"]
        self.assertEqual(len(rule_rows), 1, "规则道生效要落一行可溯源的判定行")
        self.assertEqual(rule_rows[0]["judge"], watcher.core.home_judge.VOTE_SOURCE)
        self.assertIsNone(finalized.get("verdict"), "步 2 模型票全 ongoing → 不终局")

    def test_rule_lane_terminal_completes_the_run(self):
        """规则道终局：单子步 run 触发即确认 complete 并停机（不等模型票）。"""
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["ongoing"] * 4, steps=("s1",))
        w._home_monitor = mock.Mock()
        w._home_trigger_latch = True
        w._home_trigger_step = None  # 单子步无 plan active 章位差异
        _SeqFixture.run(w)
        self.assertEqual(finalized["verdict"], "complete")
        self.assertEqual(finalized["reason"], watcher.core.home_judge.VOTE_NOTE)
        self.assertTrue(w.stop_file.exists())

    def test_rule_lane_suppressed_while_prime_outstanding(self):
        """持物先验压制规则道（与判定道否决同一谓词）：放置类子步先验未清
        （早前自报持物、无释放见证）时触发不落完成，且一次锁存期只落一行
        压制日志（墙钟拍转速下不刷行）。"""
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["ongoing"] * 4, steps=("把香蕉放到绿色盘子里",))
        w._home_monitor = mock.Mock()
        w._home_trigger_latch = True
        w._home_trigger_step = None
        w._held_prime_seen = {"held": "banana", "seq": 3}
        events = _SeqFixture.run(w)
        self.assertIsNone(finalized.get("verdict"))
        self.assertFalse(w.stop_file.exists())
        vetoed = [e for e in events if e.get("phase") == "home_judge_vetoed"]
        lane_veto = [e for e in vetoed if e.get("seq") is None]
        self.assertEqual(len(lane_veto), 1, "规则道压制一次锁存期只落一行")
        self.assertEqual(lane_veto[0]["prime_held"], "banana")
        self.assertTrue(any(e.get("seq") is not None for e in vetoed),
                        "投票道的归位替换同样被先验否决")
        self.assertFalse(any(e.get("state") == "complete" for e in events
                             if e.get("phase") == "watcher_judge"),
                         "先验未清时任何道都不得出 complete 票")

    def test_rule_lane_yields_to_takeover(self):
        """人工 > 规则：接管在场时规则道不生效（不推进不终局）。"""
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["ongoing"] * 4, steps=("s1",))
        w._home_monitor = mock.Mock()
        w._home_trigger_latch = True
        w._home_trigger_step = None
        w._takeover_active = lambda: True
        events = _SeqFixture.run(w)
        self.assertIsNone(finalized.get("verdict"))
        self.assertFalse(any(e.get("lane") == "rule" for e in events))

    def test_rule_lane_pending_when_plan_snapshot_missing(self):
        """F2：plan 快照瞬态缺失（plan_file 已下发但暂不可读）时规则道不落
        complete 终局——与模型道同款 pending：落 advance_pending 行（规则道
        源标签）、清窗、保留锁存待重试。plan 文件刻意删空 = 模拟瞬态不可读
        （_refresh_plan_if_changed 对缺文件按 key=None 短路面不修快照）。"""
        import os as _os
        w, plan_path, _, finalized, _ = _SeqFixture.build(
            self, ["ongoing"] * 4, steps=("s1", "s2"))
        _os.unlink(plan_path)        # 快照瞬态不可读：plan_file 仍下发
        w._plan = None
        w._home_monitor = None       # 不挂监测，排除模型票被替换的噪声
        w._home_trigger_latch = True
        w._home_trigger_step = None  # 快照无章可比 → 锁存照新鲜
        w._takeover_active = lambda: False
        events = _SeqFixture.run(w)
        self.assertIsNone(finalized.get("verdict"),
                          "快照缺失时规则道不得直落 complete 终局（F2 修复点）")
        self.assertFalse(w.stop_file.exists())
        pending = [e for e in events
                   if e.get("phase") == "watcher_step_advance_pending"]
        self.assertTrue(pending, "快照缺失要落 pending 行等重试，而不是终局")
        self.assertEqual(pending[0].get("judge"),
                         watcher.core.home_judge.VOTE_SOURCE,
                         "规则道的 pending 行要带规则源溯源标签")
        self.assertTrue(w._home_trigger_latch, "pending 保留锁存：快照恢复后照样生效")

    def test_stale_latch_from_previous_step_never_fires(self):
        """跨步废章：锁存盖章时的活动步与当前不一致 → 锁存作废清零，
        旧步的触发绝不落进新步（人工辅助推进等不改归位周期的路径也兜住）。"""
        import plan as P
        w, plan_path, plan, _, _ = _SeqFixture.build(
            self, ["ongoing"] * 4, steps=("s1", "s2"))
        P.advance(plan_path, w._plan)
        w._plan = P.load(plan_path)  # 活动步已是 2
        w._home_monitor = mock.Mock()
        w._home_trigger_latch = True
        w._home_trigger_step = 1     # 章是旧步 1 的
        events = _SeqFixture.run(w)
        self.assertFalse(any(e.get("lane") == "rule" for e in events))
        self.assertFalse(w._home_trigger_latch, "跨步锁存应被废章清零")

    def test_votes_reset_after_advance(self):
        # 滑窗在子步推进后清零：第 3 张 complete 不足以终局（需要第 4 张补票）。
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["complete", "complete", "complete"], steps=("s1", "s2"))
        events = _SeqFixture.run(w)
        self.assertEqual(len([e for e in events if e["phase"] == "watcher_step_advance"]), 1)
        stops = [e for e in events if e["phase"] == "watcher_stop" and e["enforced"]]
        self.assertEqual(len(stops), 0, "推进后 3 票只剩 1 票 = 仍是候选")
        self.assertEqual(len([e for e in events if e["phase"] == "watcher_candidate"]), 2)
        self.assertIsNone(finalized.get("verdict"))
        self.assertFalse(w.stop_file.exists())

    def test_stale_ticket_dropped_after_advance(self):
        """跨步陈票（§4.2 回归）：派发时盖旧步章的在途判定，收集时活动步已推进则
        整条丢弃——旧步的 complete 票绝不凑成新步的确认票（真实事故：step_advance
        清窗后，#12 盖着第 1 步章的 complete 与 #16 拼票提前终局）。"""
        # 序列：第 1 步 complete×2 → advance 到第 2 步；#3 是盖着第 1 步章的陈票
        # complete；#4 盖第 2 步章 complete——若陈票被丢，此时只有 1 票 = 候选，
        # 无 step_advance 外的终局，也无 stop。
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["complete", "complete", "complete", "complete"],
            steps=("抓香蕉", "把杯子放盘上"),
            step_tags=[1, 1, 1, 2])
        events = _SeqFixture.run(w)
        self.assertEqual(len([e for e in events if e["phase"] == "watcher_step_advance"]), 1)
        stale = [e for e in events if e["phase"] == "watcher_step_stale"]
        self.assertEqual(len(stale), 1)
        self.assertEqual((stale[0]["dispatched_step"], stale[0]["current_step"]), (1, 2))
        self.assertEqual(stale[0]["state"], "complete")
        # 第 2 步只有 1 票 complete = 仍是候选（计数重启），无终局。
        stops = [e for e in events if e["phase"] == "watcher_stop" and e["enforced"]]
        self.assertEqual(len(stops), 0, "陈票被丢弃，#4 仅剩 1/2 票，不得终局")
        cands = [e for e in events if e["phase"] == "watcher_candidate"]
        self.assertEqual(len(cands), 2)
        self.assertEqual(cands[-1]["count"], 1)
        self.assertIsNone(finalized.get("verdict"))
        # 陈票不进 history（终局报告不含旧步证据）。
        self.assertEqual([h["seq"] for h in w.history], [1, 2, 4])

    def test_tagged_ticket_same_step_kept(self):
        """同步打章（dispatch_step == 当前活动步）的判定照常计票——打章只拦跨步。"""
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["complete", "complete"], steps=("s1", "s2"),
            step_tags=[1, 1])
        events = _SeqFixture.run(w)
        self.assertEqual(len([e for e in events if e["phase"] == "watcher_step_advance"]), 1)
        self.assertEqual(len([e for e in events if e["phase"] == "watcher_step_stale"]), 0)

    def test_shadow_mode_never_advances(self):
        # 影子（--no-enforce-stop）= 观察者：complete 确认只记录，不推进子步。
        w, _, _, finalized, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("s1", "s2"), enforce=False)
        events = _SeqFixture.run(w)
        self.assertFalse(any(e["phase"] == "watcher_step_advance" for e in events))
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertTrue(stops and all(not e["enforced"] for e in stops))
        self.assertFalse(w.stop_file.exists())


class MistakeCorrectionTests(unittest.TestCase):
    """mistake 投票与递归纠错 episode（§4.2）：确认 → 注入临时指令；
    临时指令也走 complete/ongoing/error/mistake 状态机，步内超限升级 error。"""

    def test_confirmed_mistake_injects_and_resolves_on_track(self):
        w, plan_path, plan, finalized, _ = _SeqFixture.build(
            self, ["mistake", "mistake", "complete", "complete"])
        events = _SeqFixture.run(w)
        starts = [e for e in events if e["phase"] == "watcher_correction_start"]
        applies = [e for e in events if e["phase"] == "watcher_correction_apply"]
        dones = [e for e in events if e["phase"] == "watcher_correction_done"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(applies), 1)
        self.assertEqual(applies[0]["instruction"], "放回桌上")
        self.assertEqual(applies[0]["step"], 1)
        self.assertEqual(applies[0]["budget_cycles"], 5)
        self.assertEqual(len(dones), 1)
        self.assertTrue(dones[0]["resolved"], "临时纠偏指令确认 complete 才结束")
        import plan as P
        final = P.load(plan_path)
        self.assertIsNone(final["correction"])
        self.assertEqual(final["active"], 1, "纠偏 complete 不能推进父子步")
        self.assertEqual(final["steps"][0]["status"], "active")
        self.assertEqual(final["steps"][0]["corrections"], 1)
        self.assertIsNone(finalized.get("verdict"), "mistake 绝不直接终局")
        self.assertFalse(w.stop_file.exists())

    def test_cycle_budget_is_the_failsafe_clear(self):
        # 纠偏注入后判定没快速回轨（ongoing 只有 1 连），cycle 预算超了也收口。
        w, plan_path, _, finalized, cyc = _SeqFixture.build(
            self, ["mistake", "mistake", "ongoing"], vla_cycles=0)
        # episode 建立时 start_cycles=0；下一判前把 VLA 时钟拨过预算。
        orig_tick = w._episode_tick

        def tick_throttle(res, state):
            cyc["n"] = 9
            orig_tick(res, state)

        w._episode_tick = tick_throttle
        events = _SeqFixture.run(w)
        dones = [e for e in events if e["phase"] == "watcher_correction_done"]
        self.assertEqual(len(dones), 1)
        self.assertFalse(dones[0]["resolved"])
        self.assertEqual(dones[0]["note"], "budget_exhausted")

    def test_exhausted_guardrail_escalates_to_error(self):
        # 本步纠偏集数已用尽 → 再次确认 mistake 直接升级 error（这是通往大脑的
        # 唯一 mistake 出口）。
        import plan as P
        w, plan_path, plan, finalized, _ = _SeqFixture.build(
            self, ["mistake", "mistake"], max_corrections=1)
        P.inject_correction(plan_path, plan, "x", "y", 5)
        P.clear_correction(plan_path, plan)  # used=1，overlay 清掉
        w._plan = plan
        events = _SeqFixture.run(w)
        stops = [e for e in events if e["phase"] == "watcher_stop"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["state"], "error")
        self.assertEqual(stops[0]["escalated_from"], "mistake")
        self.assertTrue(stops[0]["enforced"])
        self.assertTrue(w.stop_file.exists())
        self.assertEqual(finalized["verdict"], "error")
        self.assertIn("纠偏已达上限", finalized["reason"])
        # 且没有再生成新的纠偏注入
        self.assertFalse(any(e["phase"] == "watcher_correction_apply" for e in events))

    def test_correction_off_records_mistake_event_only(self):
        w, plan_path, _, _, _ = _SeqFixture.build(
            self, ["mistake", "mistake", "mistake"], correction=False)
        events = _SeqFixture.run(w)
        mistakes = [e for e in events if e["phase"] == "watcher_mistake"]
        self.assertEqual(len(mistakes), 1, "穿越只记一行；后续同向判定静默")
        self.assertFalse(any(e["phase"].startswith("watcher_correction") for e in events))
        self.assertFalse(w.stop_file.exists())

    def test_mistake_candidate_uses_independent_threshold(self):
        w, _, _, _, _ = _SeqFixture.build(
            self, ["mistake"], mistake_need=2)
        events = _SeqFixture.run(w)
        cands = [e for e in events if e["phase"] == "watcher_candidate" and e["state"] == "mistake"]
        self.assertEqual(len(cands), 1)
        self.assertEqual((cands[0]["count"], cands[0]["need"]), (1, 2))
        # 终局补判 boost 不适用于 mistake 车道
        self.assertFalse(cands[0]["boost"])

    def test_rearm_guard_suppresses_immediate_reopen(self):
        # 纠偏 complete 后进入 re-arm 抑制期；不足 N 次非 mistake 时的新 mistake
        # 只记录，不再开一轮。
        w, plan_path, _, _, _ = _SeqFixture.build(
            self, ["mistake", "complete", "complete", "mistake"],
            mistake_need=1, rearm_need=3)
        events = _SeqFixture.run(w)
        applies = [e for e in events if e["phase"] == "watcher_correction_apply"]
        self.assertEqual(len(applies), 1, "抑制期内的孤立 mistake 不得再开 episode")
        dones = [e for e in events if e["phase"] == "watcher_correction_done"]
        self.assertEqual(len(dones), 1)
        suppressed = [e for e in events if e["phase"] == "watcher_mistake"]
        self.assertEqual(len(suppressed), 1)
        self.assertIn("re-arm", suppressed[0]["note"])
        import plan as P
        final = P.load(plan_path)
        self.assertEqual(final["steps"][0]["corrections"], 1, "抑制只记录不计集数")

    def test_rearm_guard_unlocks_after_consecutive_non_mistakes(self):
        # 抑制期攒满连判非 mistake → 重新武装，后续确认 mistake 照常开新 episode。
        w, plan_path, _, _, _ = _SeqFixture.build(
            self, ["mistake", "complete", "complete", "ongoing", "ongoing", "mistake"],
            mistake_need=1, rearm_need=2)
        events = _SeqFixture.run(w)
        applies = [e for e in events if e["phase"] == "watcher_correction_apply"]
        self.assertEqual(len(applies), 2)

    def test_rearm_guard_disabled_when_zero(self):
        w, _, _, _, _ = _SeqFixture.build(
            self, ["mistake", "complete", "complete", "mistake"],
            mistake_need=1, rearm_need=0)
        events = _SeqFixture.run(w)
        applies = [e for e in events if e["phase"] == "watcher_correction_apply"]
        self.assertEqual(len(applies), 2, "0 = 不抑制，旧行为不变")

    def test_episode_resolve_waits_for_complete_votes(self):
        # ongoing 永远不是纠偏完成信号：中间夹再多次 ongoing，也必须等
        # correction target 的两次 complete 投票才收口。
        w, _, _, _, cyc = _SeqFixture.build(
            self, ["mistake", "mistake", "ongoing", "ongoing", "complete", "complete"])
        events = _SeqFixture.run(w)
        dones = [e for e in events if e["phase"] == "watcher_correction_done"]
        self.assertEqual(len(dones), 1)
        self.assertTrue(dones[0]["resolved"])
        self.assertEqual(dones[0]["seq"], 6)

    def test_episode_stays_open_when_budget_frozen(self):
        # VLA 时钟不走（预算永不前进）且没有 complete → episode 不被误清，
        # overlay 一直挂到真实时间兜底。
        w, _, _, _, cyc = _SeqFixture.build(
            self, ["mistake", "mistake", "ongoing", "ongoing", "ongoing"])
        events = _SeqFixture.run(w)
        self.assertFalse(
            any(e["phase"] == "watcher_correction_done" for e in events),
            "预算未达且无 complete：episode 不应提前收口")

    # 说明：原 test_resolve_n_configurable / test_min_cycle_zero_keeps_fast_resolve
    # 两个用例只用于钉住旧参数 resolve_n / min_cycles 已不参与状态机这一事实；
    # 参数链删除后它们的输入与断言和上面保留的用例完全重合，故一并删除。

    def test_nested_mistake_replaces_overlay_and_complete_returns_to_original(self):
        # 原步 mistake → correction#1；纠偏本身 mistake → correction#2（原地替换，
        # depth 递增但不保存父栈）；#2 complete 后一次 clear 直接回原步。
        import plan as P
        w, plan_path, _, finalized, _ = _SeqFixture.build(
            self, ["mistake", "mistake", "mistake", "mistake",
                   "complete", "complete"],
            max_corrections=3, rearm_need=0)
        generated = iter(["第一层纠偏", "第二层纠偏"])
        w._generate_correction = lambda reason, evidence=None: next(generated)
        events = _SeqFixture.run(w)
        applies = [e for e in events if e["phase"] == "watcher_correction_apply"]
        self.assertEqual([e["episode"] for e in applies], [1, 2])
        self.assertEqual([e["depth"] for e in applies], [1, 2])
        self.assertEqual(applies[-1]["instruction"], "第二层纠偏")
        dones = [e for e in events if e["phase"] == "watcher_correction_done"]
        self.assertEqual(len(dones), 1)
        self.assertEqual((dones[0]["episode"], dones[0]["depth"]), (2, 2))
        final = P.load(plan_path)
        self.assertIsNone(final["correction"])
        self.assertEqual(P.effective_judged_instruction(final), "s1")
        self.assertEqual(final["steps"][0]["corrections"], 2)
        self.assertIsNone(finalized.get("verdict"))
        self.assertFalse(w.stop_file.exists())


class HumanAssistSentinelTests(unittest.TestCase):
    """AI 头（watcher.py）人工辅助 drop 的哨兵纪律（悬停语义统一到 hold 后）：

    - mistake 候选（未确认）绝不落 hold 哨兵——server 权威语义是「连击未满的
      候选只是计数，绝不停机」，也不得暂停判定派发；
    - 悬停语义统一到 hold（/tmp/vla_hold_<task_id> 同款语义）：确认 mistake
      只 touch hold，AI 头不再 touch/unlink pause 哨兵（pause 归 server 的
      /pause /resume/弹窗/接管独占）；判定 dispatch 的暂停门（_pause_active）
      读 pause ∪ hold——纠偏等待期 VLM 判定调用继续被暂停（不烧钱），server
      的 /pause 照旧暂停判定；
    - hold 的清理只走 correction 提交通路（single-cleaner）；server 写下的
      pause 不得被纠偏提交误清（否则操作员的手动暂停会被判定头吃掉）；
    - mistake → correction 注入门（本头差异）：plan AND --correction AND
      enforce_stop 三者齐备才注入 pending 纠偏；任一缺 = 只记录且不留 hold；
    - assist 哨兵读取走 mtime 短路缓存：judge_loop 每 50ms 一圈原本 ~20 次
      读盘/秒，mtime 未变直接复用上次解析结果。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assist_file = Path(self.tmp.name) / "assist.json"
        self.pause_file = Path(self.tmp.name) / "pause.sentinel"
        # hold 哨兵与 /tmp/vla_hold_<task_id> 同语义，测试里指向临时目录，
        # 避免与真实运行/其它用例串扰。
        self.hold_file = Path(self.tmp.name) / "hold.sentinel"

    def _drop_assist(self, **fields):
        payload = {"action": "mistake", "note": "", "at": time.time(),
                   "source": "button", "confirmed": True, "streak": 2, "need": 2}
        payload.update(fields)
        self.assist_file.write_text(json.dumps(payload), encoding="utf-8")

    def _watcher(self, enforce=True, correction=False, with_plan=False):
        w = watcher.Watcher.__new__(watcher.Watcher)
        w.stop_file = Path(self.tmp.name) / "stop.sentinel"
        w.pause_file = self.pause_file
        w.hold_file = self.hold_file
        w._pause_logged = False
        w.task = mock.Mock()
        w.task.stop_states = ["complete", "error"]
        w._plan_lock = threading.Lock()
        w.plan_file = None
        w._plan = None
        if with_plan:
            # 注入门/提交通路需要真实 plan（单写者文件）：两个子步，非末步可推进。
            import plan as P
            w.plan_file = str(Path(self.tmp.name) / "plan.json")
            w._plan = P.create(w.plan_file, task="总目标",
                               instructions=["抓香蕉", "放进碗"], has_motion=True)
        w.args = Namespace(
            human_assist_file=str(self.assist_file), enforce_stop=enforce,
            correction=correction,
            task_id="t-judge-assist", confirm_n=2, confirm_window=5,
            mistake_confirm_n=2, judge_interval_s=2.5)
        w._stop_dispatch = threading.Event()
        w._stop_dispatch.set()  # 无派发者：assist 圈处理完即退出收集循环
        w._boost_tick = threading.Event()
        w._last_boost = 0.0
        w._inflight_lock = threading.Lock()
        w._inflight = {}
        w._next_seq = 0
        w._mistake_latched = False  # reset_votes 路径会写它
        # 子步推进（_advance_step）需要的最小记账：既有用例只判 hold/纠偏，不推进
        # 子步，这里补齐，供「确认推进 / 迟到重复不得推进」两类回归使用。
        w._step_history = []
        w._step_started_at = time.time()
        w.buf_lock = threading.Lock()
        w._hist_lock = threading.Lock()
        w.history = []
        w._executor = mock.Mock()
        w.start_time = time.time()
        w._finalize = lambda v, r: None
        return w

    def _run(self, w):
        events = []
        with mock.patch.object(watcher.core, "log", side_effect=lambda e: events.append(e)):
            w.judge_loop()
        return events

    def test_late_duplicate_complete_cannot_advance_next_step(self):
        """步戳围栏（2026-09-10 用户实测 run-06135cadcd45）：双击确认的第二击如果
        落在「上一次确认已经把计划推进了」之后，绝不能拿它推进下一条指令——现场
        现象就是当前指令 2、双击完成直接跳到 4。"""
        import plan as P
        w = self._watcher(enforce=True, with_plan=True)
        # 三步计划，先由上一次确认推进到第 2 步。
        w.plan_file = str(Path(self.tmp.name) / "plan3.json")
        w._plan = P.create(w.plan_file, task="总目标",
                           instructions=["抓香蕉", "放进碗", "盖盖子"], has_motion=True)
        P.advance(w.plan_file, w._plan)
        w._plan = P.load(w.plan_file)
        self.assertEqual(w._plan["active"], 2)
        # 迟到重复的那一击：确认态、戳着第 1 步（服务端写下它时看到的活动步）。
        self._drop_assist(action="complete", confirmed=True, streak=3, need=2, step=1)
        events = self._run(w)
        self.assertEqual(P.load(w.plan_file)["active"], 2,
                         "迟到重复击键不得推进子步（跳两条即此回归）")
        self.assertTrue(any(e["phase"] == "watcher_stale_event" for e in events))
        self.assertFalse(any(e["phase"] == "watcher_step_advance" for e in events))

    def test_complete_with_matching_step_still_advances(self):
        """正向对照：戳 == 当前步（正常单击确认）照旧推进。"""
        import plan as P
        w = self._watcher(enforce=True, with_plan=True)
        w.plan_file = str(Path(self.tmp.name) / "plan3b.json")
        w._plan = P.create(w.plan_file, task="总目标",
                           instructions=["抓香蕉", "放进碗", "盖盖子"], has_motion=True)
        self._drop_assist(action="complete", confirmed=True, streak=2, need=2, step=1)
        events = self._run(w)
        self.assertEqual(P.load(w.plan_file)["active"], 2, "正常确认必须推进")
        self.assertTrue(any(e["phase"] == "watcher_step_advance" for e in events))

    def _home_cycle_spy(self, w):
        """归位周期调用序探针（F3）：父 mock 记录 confirmed→reset_cycle 的精确
        次序（消费锁置位必须先于周期复位——与判定道推进同序）。"""
        monitor = mock.Mock()
        w._home_monitor = monitor
        order = mock.Mock()
        order.attach_mock(monitor.confirmed, "confirmed")
        order.attach_mock(monitor.reset_cycle, "reset_cycle")
        return monitor, order

    def test_assist_confirm_advance_resets_home_cycle(self):
        """F3：人工辅助确认推进 = 新归位周期（WATCHER_CONTRACT「子步推进/纠偏
        结束 = 新归位周期：武装/消费锁/落稳计数全复位」覆盖人工通道）——
        _advance_step 成功支路必须先消费锁置位（confirmed）再复位周期
        （reset_cycle），旧步的武装/触发锁存不得带进新步。"""
        import plan as P
        w = self._watcher(enforce=True, with_plan=True)
        _, order = self._home_cycle_spy(w)
        w._home_trigger_latch = True   # 旧步的触发锁存：新步之前必须作废
        self._drop_assist(action="complete", confirmed=True, streak=2, need=2, step=1)
        events = self._run(w)
        self.assertTrue(any(e["phase"] == "watcher_step_advance" for e in events),
                        "确认照常推进到新步")
        self.assertEqual(P.load(w.plan_file)["active"], 2)
        order.assert_has_calls([mock.call.confirmed(True),
                                mock.call.reset_cycle()])
        self.assertFalse(w._home_trigger_latch,
                         "推进后旧步触发锁存不得存活（周期已复位）")

    def test_assist_ledger_projection_advance_resets_home_cycle(self):
        """F3（台账投影支路）：Link 侧已同步持久化推进、AI 头只消费台账的支路
        同样是归位周期复位点（同一支路同序 confirmed→reset_cycle）。"""
        w = self._watcher(enforce=True, with_plan=True)
        _, order = self._home_cycle_spy(w)
        w._home_trigger_latch = True
        self._drop_assist(action="complete", confirmed=True, streak=2, need=2,
                          step=1,
                          advance={"completed_id": 1,
                                   "completed_instruction": "抓香蕉",
                                   "completed_corrections": 0,
                                   "next_id": 2, "next_instruction": "放进碗",
                                   "total": 2})
        events = self._run(w)
        self.assertEqual(len(w._step_history), 1, "台账投影支路照常记推进台账")
        self.assertEqual(w._step_history[0]["verdict"], "complete")
        self.assertIsNone(w._assist_advance_ledger, "台账消费后清空")
        order.assert_has_calls([mock.call.confirmed(True),
                                mock.call.reset_cycle()])
        self.assertFalse(w._home_trigger_latch)

    def test_assist_correction_close_resets_home_cycle(self):
        """F3（纠偏收口支路）：人工辅助确认 complete 收口纠偏 overlay = 纠偏
        结束——契约「纠偏结束 = 新归位周期」条款覆盖本通道（判定道/规则道
        收口同款复位）：先消费锁置位再复位，纠偏绕行期的武装/触发锁存不带
        回父步。"""
        import plan as P
        w = self._watcher(enforce=True, correction=True, with_plan=True)
        _, order = self._home_cycle_spy(w)
        w._home_trigger_latch = True
        # 注入并提交一条就绪纠偏（操作员已给出纠偏指令）。
        P.inject_pending_correction(w.plan_file, w._plan, "抓错对象")
        w._plan = P.load(w.plan_file)
        P.fill_correction(w.plan_file, w._plan, "把苹果放回桌上")
        w._plan = P.load(w.plan_file)
        ep = (w._plan.get("correction") or {}).get("episode")
        self.assertIsNotNone(ep)
        w._episode = {"episode": ep, "step": 1,
                      "instruction": "把苹果放回桌上", "cycles": 0, "depth": 1}
        self._drop_assist(action="complete", confirmed=True, streak=2, need=2,
                          correction_episode=ep)
        events = self._run(w)
        self.assertTrue(any(e["phase"] == "watcher_correction_done" for e in events),
                        "纠偏收口照常落 done 事件")
        order.assert_has_calls([mock.call.confirmed(True),
                                mock.call.reset_cycle()])
        self.assertFalse(w._home_trigger_latch)

    def test_unconfirmed_mistake_candidate_never_holds(self):
        # 红线：候选只是计数。单次未确认 mistake drop 绝不能落 hold 哨兵，也
        # 不得暂停判定派发——候选停机属于越权（server 语义：候选只计数）。
        w = self._watcher(enforce=True)
        self._drop_assist(confirmed=False, streak=1, need=2)
        self._run(w)
        self.assertFalse(self.hold_file.exists(),
                         "未确认 mistake 候选绝不悬停（server 语义：候选只计数）")
        self.assertFalse(self.pause_file.exists())
        self.assertFalse(w._pause_active(), "候选不得暂停判定派发")

    def test_confirmed_mistake_holds_and_pauses_dispatch(self):
        # 正向对照：确认的那次点击 + 统一停机权开 + 注入门开（plan/纠错开关）
        # → 落 hold 悬停等纠偏；判定 dispatch 的暂停门读 hold（纠偏等待期 VLM
        # 判定调用继续被暂停，不烧钱）。
        w = self._watcher(enforce=True, correction=True, with_plan=True)
        self._drop_assist(confirmed=True)
        self._run(w)
        self.assertTrue(self.hold_file.exists(),
                        "确认 mistake 且 enforce_stop 开才允许悬停（hold 哨兵）")
        self.assertTrue(w._pause_active(), "hold 在 → 判定派发暂停")
        self.assertFalse(self.pause_file.exists(), "悬停只写 hold，不写 pause")

    def test_confirmed_mistake_in_shadow_mode_never_holds(self):
        # 影子模式（--no-enforce-stop）= 纯观察者：确认了也不停机、不悬停。
        w = self._watcher(enforce=False)
        self._drop_assist(confirmed=True)
        self._run(w)
        self.assertFalse(self.hold_file.exists(),
                        "影子模式下确认 mistake 也不得落 hold 哨兵")
        self.assertFalse(self.pause_file.exists())

    def test_correction_submit_clears_hold_and_resumes_dispatch(self):
        # single-cleaner：hold 的解除只走纠偏提交这一条通路。提交后 hold 清除、
        # 判定派发恢复（后续判定继续给纠偏指令打票）。
        w = self._watcher(enforce=True)
        self.hold_file.write_text('{"by": "human_assist"}', encoding="utf-8")
        self._drop_assist(action="correction", note="把苹果放回桌上", confirmed=True)
        events = self._run(w)
        self.assertFalse(self.hold_file.exists(),
                         "纠偏提交必须解除 hold 哨兵（motion_loop 的 human_hold 只认它）")
        self.assertFalse(w._pause_active(), "hold 清除 → 判定派发恢复")
        self.assertTrue(any(e["phase"] == "watcher_correction_apply" for e in events))

    def test_assist_path_never_touches_pause_sentinel(self):
        # 悬停语义统一到 hold（显式决策）：assist 全程（确认 mistake 悬停、
        # 纠偏提交解除）都不得写 pause 哨兵——pause 归 server 独占。
        w = self._watcher(enforce=True, correction=True, with_plan=True)
        self._drop_assist(confirmed=True)
        self._run(w)
        self.assertTrue(self.hold_file.exists())
        self.assertFalse(self.pause_file.exists(), "AI 头的 assist 路径不得写 pause")

    def test_confirmed_mistake_without_inject_path_clears_hold(self):
        # 注入门未开（无 plan/纠错关）时确认 mistake：record-only 回退必须解除
        # hold——否则没有 correction 提交这唯一清理通路，机械臂被永久卡住。
        w = self._watcher(enforce=True, correction=False, with_plan=False)
        self._drop_assist(confirmed=True)
        events = self._run(w)
        self.assertFalse(self.hold_file.exists(),
                         "注入门未开：确认 mistake 不得留下无人清理的 hold")
        self.assertFalse(w._pause_active())
        self.assertTrue(any(e["phase"] == "watcher_mistake"
                            and e.get("note") for e in events))

    def test_correction_submit_keeps_server_owned_pause(self):
        # server（/pause、弹窗、接管）落下的 pause 不得被纠偏提交误清——旧内嵌
        # 版在此 unlink pause，操作员的手动暂停会被判定头吃掉。
        w = self._watcher(enforce=True)
        self.pause_file.touch()  # 模拟 server 的 /pause
        self.hold_file.write_text('{"by": "human_assist"}', encoding="utf-8")
        self._drop_assist(action="correction", note="把苹果放回桌上", confirmed=True)
        self._run(w)
        self.assertTrue(self.pause_file.exists(),
                        "server 写下的 pause 必须保留（判定头无权清理他人暂停）")
        self.assertFalse(self.hold_file.exists())

    def test_server_pause_still_gates_dispatch(self):
        # /pause 端点仍写 pause 哨兵（通路保留）：dispatch 门必须继续读它。
        w = self._watcher(enforce=True)
        self.pause_file.touch()
        self.assertTrue(w._pause_active(), "server 的 pause 照旧暂停判定派发")

    def test_mistake_inject_gate_needs_correction_switch_and_enforce(self):
        # AI 头注入门（与人工头的差异）：--correction 开 AND enforce_stop 开才
        # 注入 pending 纠偏；任一关闭 = 只记录（record-only），且不留 hold。
        import plan as P
        for correction, enforce, injected in ((True, True, True),
                                              (False, True, False),
                                              (True, False, False)):
            w = self._watcher(enforce=enforce, correction=correction, with_plan=True)
            self._drop_assist(confirmed=True, note="抓错对象")
            events = self._run(w)
            overlay = (P.load(w.plan_file) or {}).get("correction")
            self.assertEqual(overlay is not None, injected,
                             f"correction={correction}, enforce={enforce} 注入判断错")
            self.assertEqual(any(e["phase"] == "watcher_correction_start"
                                 for e in events), injected)
            if not injected:
                self.assertFalse(self.hold_file.exists(),
                                 "注入门未开时不得把机械臂留在 hold 上")
                self.assertTrue(any(e["phase"] == "watcher_mistake"
                                    and e.get("note") for e in events),
                                "注入门未开必须留 record-only 记录")

    def test_assist_read_short_circuits_on_unchanged_mtime(self):
        # mtime 未变 → 直接复用上次解析结果，不再读盘；原子替换写（mtime 变化）
        # → 缓存失效，读到新动作。
        w = self._watcher()
        self._drop_assist(action="mistake", confirmed=False)
        real_read = watcher._read_human_assist
        with mock.patch.object(watcher, "_read_human_assist",
                               side_effect=real_read) as read_mock:
            first = w._read_assist_cached(str(self.assist_file))
            second = w._read_assist_cached(str(self.assist_file))
            self.assertEqual(read_mock.call_count, 1,
                             "mtime 未变时第二圈不得再读盘解析")
            self.assertEqual(first["action"], "mistake")
            self.assertEqual(second, first)
            self._drop_assist(action="correction", note="放回桌上", confirmed=True)
            # 显式拨 mtime，杜绝同 ns 写入导致缓存误命中的偶发。
            stamp = time.time() + 10
            os.utime(self.assist_file, ns=(int(stamp * 1e9),) * 2)
            third = w._read_assist_cached(str(self.assist_file))
            self.assertEqual(read_mock.call_count, 2, "mtime 变化必须重新读盘")
            self.assertEqual(third["action"], "correction")

    def test_missing_assist_file_is_cached_as_none(self):
        # 「文件不存在」是最常见稳态（run 期间没人点按钮）：同样走缓存短路，
        # 不得每圈都 stat+open 各落空一次。
        w = self._watcher()
        missing = str(Path(self.tmp.name) / "absent.json")
        real_read = watcher._read_human_assist
        with mock.patch.object(watcher, "_read_human_assist",
                               side_effect=real_read) as read_mock:
            self.assertIsNone(w._read_assist_cached(missing))
            self.assertIsNone(w._read_assist_cached(missing))
            self.assertEqual(read_mock.call_count, 1,
                             "文件持续不存在时第二圈不得再尝试读盘")

    def test_read_assist_is_the_shared_superset_parser(self):
        # 解析器统一：两个判定头共用 human_assist.read_assist（11 字段超集——
        # correction_episode / streak_expires_at 也透传），watcher 侧旧名仅为
        # _read_assist_cached/测试 patch 点保留的别名。
        import human_assist
        self.assertIs(watcher._read_human_assist, human_assist.read_assist)
        self._drop_assist(confirmed=True, correction_episode=3,
                          streak_expires_at=12345.6)
        parsed = watcher._read_human_assist(str(self.assist_file))
        self.assertEqual(parsed["correction_episode"], 3)
        self.assertEqual(parsed["streak_expires_at"], 12345.6)
        self.assertEqual(parsed["source"], "button")


class VlaCycleClockTests(unittest.TestCase):
    """_vla_cycles 的时钟可见性：无日志源/日志未产出时返回 None（0 不是时钟；
    纠偏预算此时只剩时间兜底）。停摆监控已整体移除后，该语义仍是纠偏
    episode 记账正确性的前提（run-e129a194 事故钉死）。"""

    def test_no_vla_log_source_means_no_clock(self):
        # 人工遥操/纯 watcher run 未配 --vla-log：真实 VlaStatus("", "") 的
        # snapshot 停在 available=False、cycles_completed=0——这个 0 不得当时钟。
        w, _, _, _, _ = _SeqFixture.build(self, ["ongoing"])
        w.vla = VlaStatus("", "")
        self.assertIsNone(w._vla_cycles())

    def test_vla_log_not_yet_written_keeps_clock_hidden(self):
        # joint run 的 VLA 启动期：日志文件存在但还没任何行 → available=False，
        # 启动期的 0 不算时钟；日志一出，时钟上线。
        w, _, _, _, _ = _SeqFixture.build(self, ["ongoing"])
        empty_log = str(Path(tempfile.mkdtemp()) / "vla.log")
        Path(empty_log).touch()
        w.vla = VlaStatus(empty_log, "")
        self.assertIsNone(w._vla_cycles())
        with open(empty_log, "a", encoding="utf-8") as f:
            f.write('{"phase":"cycle_complete"}\n')
        self.assertEqual(w._vla_cycles(), 1)


class MemoryPromptTests(unittest.TestCase):
    """中/长期记忆只记过程事实；Judge 才负责目标比较和状态判断。"""

    """中/长期记忆只记过程事实；Judge 才负责目标比较和状态判断。

    监视通道的两条 prompt（2026-09 复核后）：叙述 prompt 只要求把这段录像讲清楚，
    触发 prompt 只要求逐条核对规则；两者都不含成败判断词。（叙述 prompt 里出现的
    任务二字是机器人操作任务这个场景词，不是任务成败。）
    """

    @classmethod
    def setUpClass(cls):
        import memory_lane  # noqa: PLC0415  (grpc lazily imported — safe here)
        cls.narration = memory_lane.NARRATION_PROMPT
        cls.trigger = memory_lane.TRIGGER_PROMPT
        cls.long = memory_lane.LONG_PROMPT
        cls.legacy_ledger = memory_lane.LEDGER_PROMPT_LEGACY

    def test_narration_prompt_asks_for_a_replayable_story(self):
        self.assertIn("完整的过程叙述", self.narration)
        self.assertIn("重演", self.narration)
        self.assertIn("按时间顺序", self.narration)
        self.assertIn("不要数图", self.narration)
        self.assertIn("事无巨细", self.narration)

    def test_narration_prompt_separates_holding_from_approaching(self):
        # 实测最常见的错读是"夹爪靠近"被写成"已经抓起"：prompt 必须点名这条。
        self.assertIn("靠近", self.narration)
        self.assertIn("离开桌面", self.narration)
        self.assertIn("看不清", self.narration)

    def test_narration_prompt_carries_no_ledger_schema(self):
        # 逐帧台账是这条链路被否掉的形状：叙述里不该再出现槽位/证据等级。
        self.assertNotIn('"transitions"', self.narration)
        self.assertNotIn("none|grasp|carry|place|drop", self.narration)
        self.assertNotIn("证据", self.narration)

    def test_trigger_prompt_checks_rules_against_pixels(self):
        self.assertIn("监视规则", self.trigger)
        self.assertIn("{rules}", self.trigger)
        self.assertIn("{narration}", self.trigger)
        self.assertIn("宁缺毋滥", self.trigger)
        self.assertIn("画面依据", self.trigger)
        self.assertIn('"alerts"', self.trigger)

    def test_legacy_ledger_prompt_survives_only_for_old_callers(self):
        self.assertIn('"transitions"', self.legacy_ledger)
        self.assertIn("none|grasp|carry|place|drop", self.legacy_ledger)
        self.assertIn("相邻时间点", self.legacy_ledger)
        self.assertIn("容器或支撑面中/上直接可见", self.legacy_ledger)

    def test_long_prompt_preserves_only_observed_facts(self):
        self.assertIn("抓取、搬运、放置、掉落", self.long)
        self.assertIn("保留 direct 证据等级", self.long)
        self.assertNotIn("当前子步", self.long)
        self.assertNotIn("wrong_object", self.long)

    def test_memory_prompts_never_judge_the_task(self):
        # 判定是 Judge 的职权：记忆/监视面不得出现成败或状态词。
        for judgment_word in ("Judge", "正确", "错误", "完成", "失败",
                              "complete", "ongoing", "mistake", "wrong_object"):
            self.assertNotIn(judgment_word, self.narration)
            self.assertNotIn(judgment_word, self.trigger)
            self.assertNotIn(judgment_word, self.long)

    def test_long_prompt_has_conflict_reconciliation(self):
        self.assertIn("用新位置更新旧位置", self.long)
        self.assertIn("归一同一物体的异名", self.long)
        self.assertIn("保留 direct 证据等级", self.long)

class JudgeInstanceEnumerationTests(unittest.TestCase):
    """复数/全称目标先建立初始集合，再只从当前帧判断剩余项。"""

    @classmethod
    def setUpClass(cls):
        cls.prompt = watcher.LINK_JUDGE_PROMPT

    def test_plural_targets_require_instance_enumeration(self):
        self.assertIn("starting target identity and quantity", self.prompt)
        self.assertIn("required quantity", self.prompt)

    def test_enumeration_failure_means_not_complete(self):
        self.assertIn("relevant CURRENT area is hidden", self.prompt)
        self.assertIn("Answer ONGOING", self.prompt)

    def test_initial_objects_cannot_be_copied_into_current_scene(self):
        self.assertIn("it is never a current view", self.prompt)
        self.assertIn("Never copy a stale remembered location into CURRENT", self.prompt)


class StepMailTests(unittest.TestCase):
    """逐步复核通道（§4.2.5.1）：确认推进 → 非终局 task_step 邮件；默认关；
    末步完成不产生逐步邮件（那是终局 task_result 的地盘）。"""

    def _wait_step_mails(self, mailer, n, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = [m for m in mailer.sent if m.get("event") == "task_step"]
            if len(got) >= n:
                return got
            time.sleep(0.02)
        return [m for m in mailer.sent if m.get("event") == "task_step"]

    def test_advance_fires_one_step_mail(self):
        w, _, _, _, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("抓香蕉", "放进碗"), step_mail=True)
        _SeqFixture.run(w)
        mails = self._wait_step_mails(w.mailer, 1)
        self.assertEqual(len(mails), 1)
        mail = mails[0]
        # 非终局：不含 verdict/success 终局字段，只报推进事实 + 台账增量。
        self.assertNotIn("verdict", mail)
        self.assertEqual((mail["completed_step"], mail["next_step"], mail["total"]), (1, 2, 2))
        self.assertEqual(mail["completed_instruction"], "抓香蕉")
        self.assertEqual(mail["next_instruction"], "放进碗")
        self.assertEqual(mail["task_id"], "t-fixture")
        self.assertEqual(len(mail["steps"]), 1)
        self.assertEqual(mail["steps"][0]["verdict"], "complete")

    def test_off_by_default_no_mail(self):
        w, _, _, _, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("抓香蕉", "放进碗"))
        _SeqFixture.run(w)
        time.sleep(0.1)  # 若有误发，给 daemon 线程一个冒头的机会
        self.assertEqual(self._wait_step_mails(w.mailer, 1, timeout=0.2), [])

    def test_terminal_step_sends_no_step_mail(self):
        # 2 步清单、连续 complete：只在 1→2 推进点发一封，末步终局不再发。
        w, _, _, _, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("抓香蕉", "放进碗"), step_mail=True)
        _SeqFixture.run(w)
        time.sleep(0.1)
        mails = self._wait_step_mails(w.mailer, 2, timeout=0.2)
        self.assertEqual(len(mails), 1)  # 若逻辑走红，这里会是 2 封


class PreviousJudgeFrameDispatchTests(unittest.TestCase):
    """上一判定帧的派发契约（2026-09-19）：派发循环是唯一锁存点（单生产者，
    boost 与确认重判都走它）；Watcher.__init__ 负责把游标初始化成 None。
    锚源文本，防后续重构把这个参数从派发链上拆丢。"""

    def test_dispatch_loop_latches_previous_snapshot_and_passes_it(self):
        import inspect

        from watcher import dispatch_mixin

        src = inspect.getsource(dispatch_mixin.DispatchMixin._dispatch_loop)
        self.assertIn('prev_snapshot = getattr(self, "_prev_judge_snap", None)', src)
        self.assertIn("self._prev_judge_snap = snap", src)
        self.assertIn("prev_snapshot)", src)

    def test_watcher_init_initializes_the_latch(self):
        import inspect

        src = inspect.getsource(watcher.Watcher.__init__)
        self.assertIn("self._prev_judge_snap = None", src)


class InflightAndInputDiagnosticsTests(unittest.TestCase):
    """52/53 diagnostics: distinguish stop cancellation from timeout/exception,
    and prove image count/size without dumping pixels or changing stop timing."""

    class _Future:
        def __init__(self, *, exc=None, value=None, done=False, cancel=False):
            self._exc, self._value, self._done, self._cancel = exc, value, done, cancel
            self._watcher_triggered_at = 123456
            self._watcher_target_instruction = "put red block in basket"
            self._watcher_correction_episode = None
            self._watcher_snapshot_meta = {
                "snap_ts": 100.0, "snap_ts_source": "header",
                "snap_frame_id": "front-frame",
                "camera_samples": {"camera_front": {"frame_id": "front-frame",
                                                   "timestamp_unix_ms": 100000,
                                                   "clock_id": "desktop:unix"}},
                "alignment_quality": "receipt_only",
            }
        def result(self, timeout=None):
            if self._exc is not None:
                raise self._exc
            return self._value
        def done(self):
            return self._done
        def cancel(self):
            return self._cancel

    def _watcher(self):
        w = watcher.Watcher.__new__(watcher.Watcher)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        w.start_time = time.time() - 1.0
        return w

    def test_natural_result_is_not_replaced(self):
        w = self._watcher()
        fut = self._Future(done=True, value={"seq": 7, "state": "complete"})
        done, res = w._poll_judge_future(7, fut, time.monotonic() + 1)
        self.assertTrue(done)
        self.assertEqual(res, {"seq": 7, "state": "complete"})

    def test_run_stop_is_run_ended_in_flight_and_cancel_is_honest(self):
        w = self._watcher()
        w.stop_file.touch()
        fut = self._Future(exc=TimeoutError("poll"), cancel=False)
        done, res = w._poll_judge_future(4, fut, time.monotonic() + 30)
        self.assertTrue(done)
        self.assertEqual(res["reason"], "run_ended_in_flight")
        self.assertEqual(res["synthetic_origin"], "run_stop")
        self.assertEqual(res["state"], "ongoing")
        self.assertNotIn("states", res)
        self.assertEqual(res["infer_s"], 0.0)
        self.assertEqual(res["finish"], "")
        self.assertIsNone(res["judge_failed"])
        self.assertIsNone(res["future_error_type"])
        self.assertNotIn("judge_timeout", res)
        self.assertTrue(res["cancel_requested"])
        self.assertIs(res["cancel_accepted"], False)
        self.assertIsNone(res["judge_failed"])
        self.assertEqual(res["seq"], 4)
        self.assertEqual(res["triggered_ts_unix_ms"], 123456)
        self.assertEqual(res["snap_frame_id"], "front-frame")
        self.assertNotIn("base64", json.dumps(res))

    def test_synthetic_result_never_copies_image_payload(self):
        w = self._watcher()
        fut = self._Future(done=False)
        fut._watcher_snapshot_meta["camera_samples"] = {
            "camera_front": {"frame_id": "front-frame", "data": "BASE64-PIXELS",
                             "clock_id": "desktop:unix"}}
        res = w._synthetic_inflight_result(
            1, fut, reason="run_ended_in_flight", synthetic_origin="run_stop")
        self.assertNotIn("BASE64-PIXELS", json.dumps(res))
        self.assertEqual(res["camera_samples"]["camera_front"]["frame_id"], "front-frame")
        self.assertNotIn("data", res["camera_samples"]["camera_front"])

    def test_collect_deadline_is_judge_timeout(self):
        w = self._watcher()
        fut = self._Future(exc=TimeoutError("poll"), cancel=False)
        done, res = w._poll_judge_future(5, fut, time.monotonic() - 1)
        self.assertTrue(done)
        self.assertEqual(res["reason"], "judge_timeout")
        self.assertEqual(res["synthetic_origin"], "collect_deadline")
        self.assertEqual(res["future_error_type"], "TimeoutError")
        self.assertEqual(res["state"], "ongoing")
        self.assertNotIn("states", res)
        self.assertEqual(res["infer_s"], 0.0)
        self.assertEqual(res["finish"], "")
        self.assertIsNone(res["judge_failed"])
        self.assertNotIn("judge_timeout", res)
        self.assertIs(res["cancel_accepted"], False)

    def test_real_future_exception_is_future_error_with_type(self):
        w = self._watcher()
        fut = self._Future(exc=RuntimeError("boom"), cancel=False)
        done, res = w._poll_judge_future(6, fut, time.monotonic() + 30)
        self.assertTrue(done)
        self.assertEqual(res["reason"], "future_error")
        self.assertEqual(res["synthetic_origin"], "future_exception")
        self.assertEqual(res["future_error_type"], "RuntimeError")
        self.assertEqual(res["state"], "ongoing")
        self.assertNotIn("states", res)
        self.assertEqual(res["infer_s"], 0.0)
        self.assertEqual(res["finish"], "")
        self.assertIsNone(res["judge_failed"])
        self.assertNotIn("judge_timeout", res)

    def test_judge_input_images_are_logged_without_payload_when_dump_off(self):
        w = _bare_watcher(self)
        w.args.judge_frame_dir = ""
        w.args.judge_prompt_dir = ""
        w.args.judge_initial_frame = False
        w._plan_view = lambda: None
        raw = b"fake-jpeg-bytes"
        b64 = base64.b64encode(raw).decode("ascii")
        snap = {
            "ts": 100.0, "front": b64, "left": b64, "right": b64,
            "front_frame_id": "front-frame", "left_frame_id": "left-frame",
            "right_frame_id": "right-frame",
            "front_ts_unix_ms": 100000, "left_ts_unix_ms": 100004,
            "right_ts_unix_ms": 100008,
            "camera_samples": {
                "camera_front": {"frame_id": "front-frame", "clock_id": "desktop:unix"},
                "camera_left": {"frame_id": "left-frame", "clock_id": "desktop:unix"},
                "camera_right": {"frame_id": "right-frame", "clock_id": "desktop:unix"},
            },
            "alignment_quality": "receipt_only",
        }
        events = []
        with mock.patch.object(watcher.core, "log", side_effect=events.append), \
             mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}', 0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        rows = [e for e in events if e.get("phase") == "judge_input_images"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["image_count"], 3)
        self.assertFalse(row["frame_dump"])
        self.assertEqual(len(row["images"]), 3)
        for item, frame in (("current_front", "front-frame"),
                            ("current_left", "left-frame"),
                            ("current_right", "right-frame")):
            got = next(x for x in row["images"] if x["role"] == item)
            self.assertEqual(got["frame_id"], frame)
            self.assertEqual(got["source_timestamp_unix_ms"],
                             100000 if frame == "front-frame" else
                             100004 if frame == "left-frame" else 100008)
            self.assertEqual(got["source_clock"], "desktop:unix")
            self.assertEqual(got["encoded_bytes"], len(raw))
            self.assertEqual(len(got["sha256_16"]), 16)
            self.assertNotIn("data", got)
            self.assertNotIn(b64, json.dumps(row))

    def test_judge_input_images_count_includes_previous_and_initial(self):
        w = _bare_watcher(self)
        w.args.judge_frame_dir = ""
        w.args.judge_prompt_dir = ""
        w.args.judge_initial_frame = "instruction"
        w._plan_view = lambda: None
        raw = b"fake-jpeg-bytes"
        b64 = base64.b64encode(raw).decode("ascii")
        snap = {
            "ts": 100.0, "front": b64, "left": b64, "right": b64,
            "front_frame_id": "current-front", "left_frame_id": "current-left",
            "right_frame_id": "current-right",
            "front_ts_unix_ms": 100000, "left_ts_unix_ms": 100004,
            "right_ts_unix_ms": 100008,
            "camera_samples": {
                "camera_front": {"frame_id": "current-front", "clock_id": "desktop:unix"},
                "camera_left": {"frame_id": "current-left", "clock_id": "desktop:unix"},
                "camera_right": {"frame_id": "current-right", "clock_id": "desktop:unix"},
            },
        }
        initial = {"ts": 90.0, "front": b64, "front_frame_id": "initial-frame",
                   "front_ts_unix_ms": 90000,
                   "camera_samples": {"camera_front": {"frame_id": "initial-frame",
                                                      "clock_id": "desktop:unix"}}}
        prev = {"ts": 98.0, "front": b64, "front_frame_id": "previous-frame",
                "front_ts_unix_ms": 98000,
                "camera_samples": {"camera_front": {"frame_id": "previous-frame",
                                                   "clock_id": "desktop:unix"}}}
        events = []
        with mock.patch.object(watcher.core, "log", side_effect=events.append), \
             mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}', 0.5, "stop")), \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(2, snap, time.time(), initial_snapshot=initial,
                         prev_snapshot=prev)
        row = next(e for e in events if e.get("phase") == "judge_input_images")
        self.assertEqual(row["image_count"], 5)
        self.assertEqual(row["diagnostic_image_count"], 5)
        self.assertEqual(row["metadata_alignment"], "aligned")
        by_role = {item["role"]: item for item in row["images"]}
        self.assertEqual(by_role["previous_front"]["frame_id"], "previous-frame")
        self.assertEqual(by_role["initial_front"]["frame_id"], "initial-frame")
        self.assertEqual(by_role["current_front"]["frame_id"], "current-front")
        for role in ("previous_front", "initial_front"):
            self.assertNotEqual(by_role[role]["frame_id"], "current-front")


if __name__ == "__main__":
    unittest.main()
