import base64
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock
from pathlib import Path

from PIL import Image


PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import memory_lane  # noqa: E402
import monitor_checks  # noqa: E402
import monitor_frames  # noqa: E402
from memory_lane import MemoryLane  # noqa: E402


def snapshot(ts, color=(200, 20, 20), size=(160, 120)):
    """One capture snapshot in the shape grab_snapshot() produces.

    The lane decodes and composes these frames, so a test frame has to be a real
    JPEG - the historical "f1"/"f2" placeholders stopped being a faithful fixture
    the moment observation moved into monitor_frames.
    """
    source = Image.new("RGB", size, color)
    output = io.BytesIO()
    source.save(output, format="JPEG", quality=80)
    body = base64.b64encode(output.getvalue()).decode("ascii")
    return {"ts": float(ts), "front": body, "left": body, "right": body}


def snapshots(ts, count, color=(200, 20, 20)):
    return [snapshot(ts + i, color) for i in range(count)]


class _FakeMailer:
    def __init__(self):
        self.sent = []

    def send(self, payload):
        self.sent.append(payload)
        return {"status": "sent", "payload": payload}
class LaneFixture(unittest.TestCase):
    """Shared scaffolding: real JPEG snapshots, a recording k3 stub, a temp stop file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stop_file = str(Path(self.tmp.name) / "stop")
        self.events = []
        self.mailer = _FakeMailer()
        self._k3 = memory_lane.k3_call
        self._state = memory_lane._fetch_robot_state
        memory_lane._fetch_robot_state = lambda *a, **k: "(state)"
        self.k3_calls = []
        self.k3_kwargs = []
        self.narration = "摘要1"

        def fake_k3(base_url, model, key, content, **kwargs):
            self.k3_calls.append(content)
            self.k3_kwargs.append(kwargs)
            text = " ".join(str(part.get("text") or "") for part in content)
            if "监视规则" in text:  # the trigger pass asks for rule hits
                return (json.dumps({"alerts": []}), 0.01, "stop")
            self.narration = "摘要%d" % len(self.k3_calls)
            return (self.narration, 0.01, "stop")

        memory_lane.k3_call = fake_k3

    def tearDown(self):
        memory_lane.k3_call = self._k3
        memory_lane._fetch_robot_state = self._state
        self.tmp.cleanup()

    def _lane(self, provider, **overrides):
        kwargs = dict(
            instruction="把方块放进盒子",
            mid_term_s=0.01, window_s=2.0, mid_frames=3, long_term_midterms=2,
            vlm_base_url="http://vlm", vlm_model="kimi-k3", vlm_api_key="k",
            thinking=lambda lane: False,
            robot_address="127.0.0.1:1", stop_file=self.stop_file,
            frame_provider=provider, mailer=self.mailer,
            task_id="t-1", brain_id="brain", instance_id="test",
            event_log=self.events.append,
        )
        kwargs.update(overrides)
        return MemoryLane(**kwargs)

    def _run_until(self, lane, condition, timeout=5.0):
        thread = threading.Thread(target=lane.run, daemon=True)
        thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline and not condition():
            time.sleep(0.01)
        Path(self.stop_file).touch()
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive(), "lane did not exit on the stop sentinel")

    def _phases(self):
        return [e["phase"] for e in list(self.events)]

    @staticmethod
    def _provider(count=6, base_ts=1787576400.0):
        """frame_provider in capture order: the newest ``n`` frames, oldest first."""
        frames = snapshots(base_ts, count)

        def provider(n):
            return frames[-n:]

        return provider


class MemoryLaneTests(LaneFixture):
    def test_mid_mail_contains_the_exact_monitor_pixels_and_historical_period(self):
        lane = self._lane(self._provider())
        self._run_until(lane, lambda: len(self.mailer.sent) >= 1)
        mail = self.mailer.sent[0]
        attachments = mail["attachments"]
        self.assertGreater(len(attachments), 0)
        self.assertEqual(attachments[0]["view"], "front_timeline")
        # No second fetch/encoding and no substituted latest frame: the mail is
        # exactly the window consumed by the narration model.
        image_parts = [part["image_url"]["url"].split(",", 1)[1]
                       for part in self.k3_calls[0] if part.get("type") == "image_url"]
        self.assertEqual([item["data"] for item in attachments], image_parts)
        self.assertEqual(attachments[0]["period"], mail["period"])
        self.assertLess(mail["observed_at"], time.time())
        for item in attachments:
            raw = base64.b64decode(item["data"], validate=True)
            self.assertEqual(len(raw), item["size"])
            self.assertEqual(Image.open(io.BytesIO(raw)).format, "JPEG")
        self.assertLessEqual(sum(a["size"] for a in attachments), monitor_frames.MAX_PAYLOAD_BYTES)

    def test_alert_mail_reuses_its_trigger_observation_and_long_mail_has_no_fake_frames(self):
        lane = self._lane(self._provider())
        observation = monitor_frames.observation(snapshots(100, 10))
        alert = lane._alert_mail([{"rule": "object_fell", "evidence": "frame"}], "put block", 1,
                                 "check the scene", observation=observation)
        self.assertEqual(alert["attachments"][0]["data"], observation["images"][0])
        self.assertEqual(alert["period"], observation["period"])
        self.assertNotIn("attachments", lane._progress_mail("long", "historical text"))

    def test_mail_evidence_bounds_malformed_and_oversized_images(self):
        evidence = monitor_frames.mail_evidence({"images": ["invalid!", "A" * 2_000_000]})
        self.assertEqual(evidence["attachments"], [])
        self.assertEqual(evidence["image_evidence"]["omitted_images"], 2)

    def test_mid_then_long_cycle_and_progress_mails(self):
        lane = self._lane(self._provider())
        self._run_until(lane, lambda: "long_summary" in self._phases())
        # ≥2 mid narrations triggered a long compression (the loop is fast, so more
        # cycles may have run past the trigger - assert the contract, not the count).
        self.assertTrue(lane.long_term_snapshot().startswith("摘要"))
        phases = self._phases()
        self.assertGreaterEqual(phases.count("mid_summary"), 2)
        self.assertGreaterEqual(phases.count("long_summary"), 1)
        # The first cycle is exactly mid, mid, long.
        tiers = [m["tier"] for m in self.mailer.sent]
        self.assertEqual(tiers[:3], ["mid", "mid", "long"])
        # Lane contract: progress envelopes only - no verdict/task_result, no marker.
        self.assertTrue(all(m["event"] == "progress" for m in self.mailer.sent))
        self.assertTrue(all("verdict" not in m for m in self.mailer.sent))
        # mid_terms never grows past long_term_midterms: compression clears it in place.
        self.assertLessEqual(len(lane.mid_terms), lane.long_term_midterms)

    def test_progress_mail_envelope_skeleton_shared_across_tiers(self):
        """mid/long 两路 progress 邮件共用同一信封骨架（_progress_mail）。

        骨架字段（in_reply_to/from/to/event/status/subject 前缀/elapsed_s）
        两 tier 必须一致；差异只允许出现在 tier、正文、subject 后缀与附加字段上。
        """
        lane = self._lane(self._provider())
        self._run_until(lane, lambda: "long_summary" in self._phases())
        mid_mail = next(m for m in self.mailer.sent if m["tier"] == "mid")
        long_mail = next(m for m in self.mailer.sent if m["tier"] == "long")
        for mail in (mid_mail, long_mail):
            self.assertEqual(mail["in_reply_to"], "t-1")
            self.assertEqual(mail["from"], "cerebellum:test")
            self.assertEqual(mail["to"], "brain")
            self.assertEqual(mail["event"], "progress")
            self.assertEqual(mail["status"], "in_progress")
            self.assertTrue(mail["subject"].startswith("任务回复：把方块放进盒子（"))
            self.assertIsInstance(mail["elapsed_s"], float)
        # subject 后缀随 tier 走：中期观察 / 阶段性总结。
        self.assertTrue(mid_mail["subject"].endswith("（中期观察）"))
        self.assertTrue(long_mail["subject"].endswith("（阶段性总结）"))
        # mid 附加字段：instruction + memory_scope（无桥文件 → 回退 task_id）+ mid_seq
        # + 本段的窗口与布局（操作台与复盘据此知道"这条叙述看的是哪一段录像"）。
        self.assertEqual(mid_mail["instruction"], "把方块放进盒子")
        self.assertEqual(mid_mail["memory_scope"], "t-1")
        self.assertGreaterEqual(mid_mail["mid_seq"], 1)
        self.assertEqual(mid_mail["window_s"], 2.0)
        self.assertEqual(mid_mail["layout"], "grid")
        # 进程内长记忆模式 meta 恒为 None：long 邮件不带 memory_scope/seq。
        self.assertNotIn("memory_scope", long_mail)
        self.assertNotIn("seq", long_mail)

    def test_long_summary_is_copied_to_the_watchers_inbox(self):
        from mail import Mailer
        from watcher.core import _monitor_inbox_long

        outbox = Path(self.tmp.name) / "outbox.jsonl"
        inbox = Path(self.tmp.name) / "monitor.jsonl"
        mailer = Mailer(outbox, self_inbox=inbox)
        lane = self._lane(self._provider(), mailer=mailer,
                          cc=[{"name": "Watcher", "address": Mailer.SELF_ADDRESS}])
        self._run_until(lane, lambda: bool(_monitor_inbox_long(inbox)))
        self.assertTrue(_monitor_inbox_long(inbox).startswith("摘要"))

    def test_progress_mail_helper_passes_extra_fields(self):
        """_progress_mail 的 extra 透传：long 调用点 meta 存在时补 scope/seq。"""
        lane = self._lane(self._provider())
        mail = lane._progress_mail("long", "阶段性正文", memory_scope="root-1", seq=7)
        self.assertEqual(mail["tier"], "long")
        self.assertEqual(mail["summary"], "阶段性正文")
        self.assertEqual(mail["subject"], "任务回复：把方块放进盒子（阶段性总结）")
        self.assertEqual(mail["memory_scope"], "root-1")
        self.assertEqual(mail["seq"], 7)

    def test_single_frame_never_summarizes(self):
        lane = self._lane(lambda n: [snapshot(1787576400.0)])
        self._run_until(lane, lambda: time.sleep(0.15) or False, timeout=0.5)
        self.assertEqual(self.k3_calls, [])
        self.assertEqual(self.mailer.sent, [])

    def test_dark_window_is_voided_without_spending_a_call(self):
        """全黑窗口编不出事实：曝光门直接作废本段，不烧调用。"""
        lane = self._lane(lambda n: snapshots(1787576400.0, n, color=(0, 0, 0)))
        self._run_until(lane, lambda: "mid_window_void" in self._phases())
        self.assertEqual(self.k3_calls, [])
        self.assertNotIn("mid_summary_error", self._phases())

    def test_mid_error_isolated_and_cycle_continues(self):
        requested = []

        def provider(n):
            requested.append(n)
            return snapshots(1787576400.0, max(n, 3))
        calls = {"n": 0}

        def flaky(base_url, model, key, content, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("vlm down")
            return ("恢复后的摘要", 0.01, "stop")

        memory_lane.k3_call = flaky
        lane = self._lane(provider)
        self._run_until(
            lane,
            lambda: "mid_summary_error" in self._phases() and "mid_summary" in self._phases(),
        )
        phases = self._phases()
        # One failure is logged and isolated; the very next cycle summarizes fine.
        self.assertLess(phases.index("mid_summary_error"),
                        phases.index("mid_summary", phases.index("mid_summary_error") + 1))
        recovered = [e for e in self.events if e.get("summary") == "恢复后的摘要"]
        self.assertTrue(recovered)
        # Recovery widens its source history so the failed interval is not a memory hole.
        self.assertGreater(requested[1], requested[0])

    def test_summary_retryable_classification(self):
        retryable = urllib.error.URLError(TimeoutError("timed out"))
        self.assertTrue(memory_lane._summary_retryable(retryable))
        self.assertTrue(memory_lane._summary_retryable(TimeoutError("x")))
        self.assertTrue(memory_lane._summary_retryable(
            ConnectionResetError("reset")))
        self.assertTrue(memory_lane._summary_retryable(
            urllib.error.HTTPError("u", 500, "h", {}, None)))
        self.assertTrue(memory_lane._summary_retryable(
            urllib.error.HTTPError("u", 429, "h", {}, None)))
        self.assertFalse(memory_lane._summary_retryable(
            urllib.error.HTTPError("u", 400, "h", {}, None)))
        # HTTPError 是 URLError 子类：4xx 不能被大堂规则吞掉。
        self.assertIsInstance(urllib.error.HTTPError("u", 410, "h", {}, None),
                              urllib.error.URLError)
        self.assertFalse(memory_lane._summary_retryable(
            urllib.error.HTTPError("u", 410, "h", {}, None)))
        self.assertFalse(memory_lane._summary_retryable(RuntimeError("vlm down")))

    def test_gateway_queue_timeout_recovered_within_same_interval(self):
        """judge 并发打满、叙述请求在网关排队造成 URLError 模拟。

        记忆 lane 不可被「最大并行数」饿死：同一段原地重试成功，不记
        mid_summary_error，不进入「下段扩历史」修复路径。"""
        calls = {"n": 0}

        def congested(base_url, model, key, content, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError(TimeoutError("timed out"))
            return ("排队后恢复的摘要", 0.01, "stop")

        memory_lane.k3_call = congested
        lane = self._lane(self._provider(), long_term_midterms=0)
        self._run_until(
            lane, lambda: self._phases().count("mid_summary") >= 2, timeout=10.0)
        self.assertNotIn("mid_summary_error", self._phases())
        self.assertGreaterEqual(calls["n"], 2)

    def test_persistent_queue_timeout_fails_after_retry_budget(self):
        """三次尝试全部超时才退化为本段失败（log 一次），下段按既有修复路径走。"""
        calls = {"n": 0}

        def always_timeout(base_url, model, key, content, **kwargs):
            calls["n"] += 1
            raise urllib.error.URLError(TimeoutError("timed out"))

        memory_lane.k3_call = always_timeout
        # 三次用完后不再返回足够帧：run 循环停车等数据，k3 调用次数就此确定。
        provider = (lambda n: snapshots(1787576400.0, n)
                    if calls["n"] < memory_lane._SUMMARY_ATTEMPTS else [])
        lane = self._lane(provider, long_term_midterms=0)
        self._run_until(
            lane, lambda: "mid_summary_error" in self._phases(), timeout=15.0)
        self.assertEqual(calls["n"], memory_lane._SUMMARY_ATTEMPTS)
        err = next(e for e in self.events if e["phase"] == "mid_summary_error")
        self.assertIn("URLError", err["error"])
        self.assertEqual(err["error"], "URLError: <urlopen error timed out>")

    def test_http_4xx_fails_without_retry(self):
        """请求自身问题（4xx）立即失败，不把重试预算烧在必然重发的调用上。"""
        calls = {"n": 0}

        def bad_request(base_url, model, key, content, **kwargs):
            calls["n"] += 1
            raise urllib.error.HTTPError("http://vlm", 400, "Bad Request", {}, None)

        memory_lane.k3_call = bad_request
        provider = lambda n: [] if calls["n"] else snapshots(1787576400.0, n)
        lane = self._lane(provider, long_term_midterms=0)
        self._run_until(
            lane, lambda: "mid_summary_error" in self._phases(), timeout=5.0)
        self.assertEqual(calls["n"], 1)

    def test_long_lane_disabled_never_compresses(self):
        lane = self._lane(self._provider(), long_term_midterms=0)  # --no-long-lane
        self._run_until(lane, lambda: self._phases().count("mid_summary") >= 3)
        self.assertNotIn("long_summary", self._phases())
        self.assertTrue(all(m["tier"] == "mid" for m in self.mailer.sent))
        self.assertGreaterEqual(len(lane.mid_terms), 1)

    def test_mailer_optional(self):
        lane = self._lane(self._provider(count=2), mailer=None)
        self._run_until(lane, lambda: "mid_summary" in self._phases())
        self.assertIn("mid_summary", self._phases())
    def test_observation_layout_and_window_bounds(self):
        """一次观察 = 一张时间网格 + 若干三视角细节图；窗口秒数决定取样帧数。"""
        lane = self._lane(self._provider(count=8), window_s=5.0, details=2,
                          long_term_midterms=0)
        self._run_until(lane, lambda: "mid_summary" in self._phases())
        event = next(e for e in self.events if e["phase"] == "mid_summary")
        self.assertEqual(event["layout"], "grid")
        self.assertEqual(event["images"], 3)          # 1 grid + 2 detail panels
        self.assertEqual(event["frames"], 6)          # round(5 s * 1 fps) + 1
        self.assertEqual(event["window_s"], 5.0)      # ts span of the sampled window
        self.assertGreater(event["payload_bytes"], 0)
        # 叙述调用是自述文本：不要求 JSON 输出契约，但保留排队解耦的墙钟预算。
        image_parts = [p for p in self.k3_calls[0] if p["type"] == "image_url"]
        self.assertEqual(len(image_parts), 4 - 1)
        self.assertEqual(self.k3_kwargs[0]["timeout"], memory_lane._SUMMARY_TIMEOUT_S)
        self.assertGreaterEqual(memory_lane._SUMMARY_TIMEOUT_S, 30)
        self.assertEqual(self.k3_kwargs[0]["budget"], memory_lane._NARRATION_BUDGET)
        self.assertFalse(self.k3_kwargs[0]["json_object"])
        self.assertNotIn("max_tokens", self.k3_kwargs[0])

    def test_window_is_independent_of_interval(self):
        """窗口与节奏解耦：window_s > interval_s 时相邻观察看到重叠的录像。"""
        requested = []

        def provider(n):
            requested.append(n)
            return snapshots(1787576400.0, max(n, 3))

        lane = self._lane(provider, mid_term_s=2.0, window_s=6.0,
                          long_term_midterms=0)
        self._run_until(lane, lambda: len(requested) >= 2)
        # 窗口 6 秒 ⇒ 每次观察索取约 7 帧，与 2 秒的节奏无关（旧实现按频率索取）。
        self.assertEqual(requested[0], 7)
        self.assertGreater(requested[0], int(lane.interval_s) + 1)

    def test_mail_attaches_actual_bounded_evidence(self):
        lane = self._lane(self._provider(count=8), window_s=5.0, details=2,
                          long_term_midterms=0)
        self._run_until(lane, lambda: "mid_summary" in self._phases())
        mail = self.mailer.sent[-1]
        self.assertIn("period", mail)
        self.assertIn("observation_epoch", mail)
        self.assertEqual(mail["observed_at"], mail["period"]["observed_at"])
        self.assertEqual(mail["raw_frame_count"], 6)
        self.assertEqual(mail.get("rendered_grid_frames"), 6)
        self.assertIsInstance(mail["evidence_refs"], list)
        self.assertEqual(len(mail["evidence_refs"]), 2)

    def test_narration_is_stored_verbatim_and_mails_no_ledger(self):
        """叙述原文就是判定上下文：mid_terms 存叙述，邮件带叙述不带台账。"""
        lane = self._lane(self._provider(), long_term_midterms=0)
        self._run_until(lane, lambda: "mid_summary" in self._phases())
        event = next(e for e in self.events if e["phase"] == "mid_summary")
        self.assertNotIn("ledger", event)
        self.assertEqual(lane.mid_terms[0], event["summary"])
        self.assertEqual(self.mailer.sent[0]["summary"], event["summary"])
        self.assertNotIn("ledger", self.mailer.sent[0])

    def test_k3_call_omits_max_tokens_from_http_body(self):
        captured, usage = {}, {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def read(self):
                return json.dumps({
                    "usage": {"completion_tokens": 3, "completion_tokens_details": {"reasoning_tokens": 0}},
                    "choices": [{
                        "message": {"content": "{\"ok\":true}"},
                        "finish_reason": "stop",
                    }]
                }).encode()

        def request(url, data, headers):
            captured["body"] = json.loads(data)
            return object()

        with mock.patch.object(memory_lane.urllib.request, "Request", request), \
             mock.patch.object(memory_lane.urllib.request, "urlopen", lambda req, timeout: Response()):
            text, _, finish = self._k3(
                "http://vlm", "kimi-k3", "key", [{"type": "text", "text": "x"}],
                budget=512, thinking=True, timeout=15, json_object=True, usage_out=usage,
            )
        self.assertEqual(text, '{"ok":true}')
        self.assertEqual(finish, "stop")
        self.assertEqual(usage, {"completion_tokens": 3, "reasoning_tokens": 0, "attempts": 1})
        self.assertNotIn("max_tokens", captured["body"])
        self.assertEqual(captured["body"]["response_format"], {"type": "json_object"})

    def test_completion_url_accepts_base_or_complete_endpoint(self):
        expected = "http://gateway.example/openai/v1/chat/completions"
        self.assertEqual(
            memory_lane.completion_url("http://gateway.example/openai/v1"), expected)
        self.assertEqual(
            memory_lane.completion_url(expected + "/"), expected)

    def test_step_change_keeps_task_level_mid_narrative_and_long_memory(self):
        """中期叙述与长期记忆都属于 L2/L3 任务，跨 L1/L2 子步保留。"""
        lane = self._lane(self._provider(count=2))
        lane.mid_terms.extend(["old-mid"])
        lane.long_term = "old-long"
        old_epoch = lane._instruction_epoch
        lane.set_instruction("把杯子放到盘子上")
        self.assertGreater(lane._instruction_epoch, old_epoch)
        self.assertEqual(lane.mid_term_snapshot(), ["old-mid"])
        self.assertEqual(lane.long_term_snapshot(), "old-long")


class MonitorFramesTests(unittest.TestCase):
    """画面布局模块（纯函数）：网格/细节图组成、负载预算、时刻标注、曝光门。"""

    def _frames(self, count=8, ts=1787576400.0):
        return snapshots(ts, count, color=(200, 20, 20))

    def test_grid_observation_is_one_timeline_plus_detail_panels(self):
        obs = monitor_frames.observation(self._frames(8), layout="grid", details=2)
        self.assertEqual(obs["kind"], "grid")
        self.assertEqual(obs["frames"], 8)
        self.assertEqual(len(obs["images"]), 3)
        grid = Image.open(io.BytesIO(base64.b64decode(obs["images"][0])))
        self.assertEqual(grid.size, (monitor_frames.GRID_CELL[0] * monitor_frames.GRID_COLUMNS,
                                     monitor_frames.GRID_CELL[1] * 2))
        panel = Image.open(io.BytesIO(base64.b64decode(obs["images"][1])))
        self.assertEqual(panel.size, (monitor_frames.PANEL_FRONT[0],
                                      monitor_frames.PANEL_FRONT[1] + monitor_frames.PANEL_WRIST[1]))

    def test_panels_layout_keeps_the_three_camera_timepoints(self):
        obs = monitor_frames.observation(self._frames(6), layout="panels", details=4)
        self.assertEqual(obs["kind"], "panels")
        self.assertEqual(len(obs["images"]), 4)

    def test_large_monitor_grid_is_bounded_and_detail_is_event_biased(self):
        frames = self._frames(120)
        frames[50].update({"front_frame_id": "opening-boundary",
                           "state": {"left": {"gripper": .85},
                                     "right": {"gripper": .10, "end_pose": [0,0,.2], "joints_vel": [0.0]}}})
        detail = monitor_frames.detail_snapshots(frames, 4)
        self.assertEqual(detail[0]["ts"], frames[0]["ts"])
        self.assertEqual(detail[-1]["ts"], frames[-1]["ts"])
        self.assertIn(frames[50], detail)
        obs = monitor_frames.observation(frames, details=4)
        self.assertLessEqual(obs["rendered_grid_frames"], monitor_frames.MAX_GRID_FRAMES)
        self.assertEqual(obs["raw_frame_count"], 120)
        self.assertEqual(len(obs["detail_frames"]), len(detail))
        self.assertIn("opening-boundary", [row["frame_id"] for row in obs["detail_frames"]])
        grid = Image.open(io.BytesIO(base64.b64decode(obs["images"][0])))
        self.assertLessEqual(grid.height, monitor_frames.GRID_CELL[1] * 6)
        self.assertEqual(obs["period"]["observed_from"], frames[0]["ts"])
        self.assertEqual(obs["period"]["observed_at"], frames[-1]["ts"])

    def test_only_bound_actual_images_become_refs(self):
        frames = self._frames(25)
        output = monitor_frames.observation(frames, details=4, budget=1)
        self.assertEqual(output["evidence_refs"], [])
        self.assertEqual(len(output["detail_frames"]), len(output["evidence_refs"]))

    def test_payload_budget_drops_detail_but_keeps_the_grid(self):
        obs = monitor_frames.observation(self._frames(24), layout="grid", details=4,
                                         budget=1)
        self.assertEqual(len(obs["images"]), 1)  # 网格恒在，细节图按预算裁掉

    def test_observation_needs_frames(self):
        with self.assertRaises(ValueError):
            monitor_frames.observation([])

    def test_exposure_reports_dark_windows(self):
        bright = monitor_frames.exposure(self._frames(6, ))[0]
        dark = monitor_frames.exposure(snapshots(1787576400.0, 6, color=(0, 0, 0)))[0]
        self.assertGreater(bright, monitor_frames.DARK_LUMA_THRESHOLD)
        self.assertLess(dark, monitor_frames.DARK_LUMA_THRESHOLD)


    def test_state_facts_reports_measured_arm_behaviour(self):
        """本体感受事实：夹爪开合/关节运动是机械真值（缺状态时返回空串）。"""
        frames = [dict(snapshot(1787576400.0 + i), state={
            "left": {"gripper": 0.02, "end_pose": [0, 0, 0.10], "joints_vel": [0.0]},
            # 右爪先张开、再闭合、再张开：一次真实的"取—放"机械签名。
            "right": {"gripper": (0.95, 0.95, 0.10, 0.10, 0.90, 0.90)[i],
                      "end_pose": [0, 0, 0.05 if i > 2 else 0.02],
                      "joints_vel": [0.2 if i else 0.0]},
        }) for i in range(6)]
        facts = monitor_frames.state_facts(frames)
        self.assertIn("机械测量", facts)
        self.assertIn("左臂夹爪开合 0.02–0.02", facts)
        self.assertIn("右臂夹爪开合", facts)
        self.assertIn("左臂夹爪闭合", facts)
        transitions = monitor_frames.state_transitions(frames)
        self.assertIn("右臂夹爪开合变化", transitions)
        self.assertIn("左臂夹爪本段没有开合变化", transitions)

    def test_state_facts_absent_without_state(self):
        """没有状态遥测的部署：事实串为空，prompt 逐字退回纯画面口径。"""
        frames = snapshots(1787576400.0, 4)
        self.assertEqual(monitor_frames.state_facts(frames), "")
        self.assertEqual(monitor_frames.state_transitions(frames), "")
        body = monitor_frames.narration_body("grid", 2, 3.0, "x", frames)
        self.assertNotIn("机械测量", body)
        with_facts = monitor_frames.narration_body("grid", 2, 3.0, "x", frames,
                                                   facts="机械测量：夹爪未动")
        self.assertIn("机械测量：夹爪未动", with_facts)

    def test_panel_labels_are_per_camera_and_missing_time_is_not_synchronization(self):
        frame = self._frames(1)[0]
        frame.update({"front_ts_unix_ms": 1787576400123, "left_ts_unix_ms": 0,
                      "right_ts_unix_ms": 1787576401456})
        note = monitor_frames._camera_time_label(frame)
        self.assertIn("相机前摄", note)
        self.assertIn("左腕=time unknown", note)
        self.assertIn("右腕", note)
        self.assertNotIn("epoch", note)

    def test_relative_source_caption_is_explicit_and_camera_specific(self):
        frame = {"front_ts_unix_ms": None, "left_ts_unix_ms": None,
                 "right_ts_unix_ms": None, "ts": 1.0,
                 "time_origin": "relative_playback",
                 "timestamp_caption": "source t=1.0s"}
        self.assertEqual(monitor_frames.timestamp_label(frame), "source t=1.0s")
        self.assertIn("左腕=source t=1.0s", monitor_frames._camera_time_label(frame))
        self.assertIn("历史回放", monitor_frames._stamp_note([frame], "grid"))
        # A generic caption outside a declared replay is not an exposure clock.
        self.assertNotIn("time unknown", monitor_frames.timestamp_label(
            {"timestamp_caption": "not an exposure timestamp"}))

    def test_composed_replay_grid_does_not_announce_read_wall_clock(self):
        from unittest import mock
        frame = self._frames(1)[0]
        frame.update({"front_ts_unix_ms": None, "time_origin": "relative_playback",
                      "timestamp_caption": "source t=1.0s"})
        with mock.patch.object(monitor_frames, "_label", wraps=monitor_frames._label) as label:
            monitor_frames.grid_image([frame])
        label.assert_called_once_with(mock.ANY, "source t=1.0s [relative source]", 14)

    def test_narration_body_carries_history_only_when_asked(self):
        frames = snapshots(1787576400.0, 4)
        plain = monitor_frames.narration_body("grid", 2, 3.0, "x", frames,
                                              recent=["上一段叙述"],
                                              history_continuity=False)
        self.assertNotIn("上一段叙述", plain)
        chained = monitor_frames.narration_body("grid", 2, 3.0, "x", frames,
                                                recent=["上一段叙述"],
                                                history_continuity=True)
        self.assertIn("上一段叙述", chained)
        self.assertIn("不要重复", chained)

    def test_prompt_bodies_describe_the_layout_that_was_sent(self):
        frames = self._frames(4)
        body = monitor_frames.narration_body("grid", 2, 3.0, "整理桌面", frames)
        self.assertIn("时间网格", body)
        self.assertIn("整理桌面", body)
        self.assertIn("3.0", body)
        trigger = monitor_frames.trigger_body("grid", 2, frames, "1. 看到小狗要通知", "叙述正文")
        self.assertIn("1. 看到小狗要通知", trigger)
        self.assertIn("叙述正文", trigger)

    def test_clock_binds_wall_time_to_the_frame(self):
        # 帧上的标签必须与该帧的墙钟一致（Asia/Shanghai）。
        self.assertEqual(monitor_frames.clock(1787576400.0), "21:00:00.000")
class MonitorLaneTests(LaneFixture):
    """Monitor 监视方案（2026-09）：叙述与规则核对是两次独立调用、命中发
    monitor_alert 重要邮件、阶段汇报低等级 + 抄送自留装饰、逐规则冷却。"""

    def _lane(self, **overrides):
        kwargs = dict(
            instruction="收拾桌面", mid_term_s=0.01, window_s=2.0, mid_frames=3,
            long_term_midterms=0,
            vlm_base_url="http://vlm", vlm_model="kimi-k3", vlm_api_key="k",
            thinking=lambda lane: False,
            robot_address="127.0.0.1:1", stop_file=self.stop_file,
            frame_provider=self._provider(), mailer=self.mailer,
            task_id="t-9", brain_id="brain:main", instance_id="inst1",
            event_log=self.events.append,
            watch_rules=["看到小兔子出现要通知"],
            from_name="小脑监视·一号机", from_addr="https://10.0.0.1:5006/mail",
            to_name="大脑", cc=[{"name": "小脑监视·一号机·自留", "address": "self"}],
        )
        kwargs.update(overrides)
        return MemoryLane(**kwargs)

    def _hitting_k3(self):
        """Stub that narrates freely and then reports one rule hit on the画面核对。"""
        self.k3_calls = []

        def fake_k3(base_url, model, key, content, **kwargs):
            self.k3_calls.append(content)
            text = " ".join(str(part.get("text") or "") for part in content)
            if "监视规则" in text:
                return (json.dumps({"alerts": [{"rule": "看到小兔子出现要通知",
                                                "note": "画面右上角白色兔子进入视野"}],
                                    "seen": ["左夹爪靠近桌面"]}, ensure_ascii=False),
                        0.01, "stop")
            return ("左夹爪悬停在桌面上方，右夹爪静止。", 0.01, "stop")

        memory_lane.k3_call = fake_k3

    def test_narration_and_trigger_are_separate_calls(self):
        """两种能力两次调用：叙述 prompt 里没有规则，核对 prompt 里带规则与叙述。"""
        self._hitting_k3()
        lane = self._lane()
        self._run_until(lane, lambda: any(
            m.get("event") == "monitor_alert" for m in self.mailer.sent))
        texts = [str(part.get("text") or "") for call in self.k3_calls
                 for part in call if part.get("type") == "text"]
        narration_prompt = next(t for t in texts if "完整的过程叙述" in t or "过程叙述" in t)
        self.assertNotIn("监视规则", narration_prompt)
        trigger_prompt = next(t for t in texts if "监视规则" in t)
        self.assertIn("1. 看到小兔子出现要通知", trigger_prompt)
        self.assertIn("左夹爪悬停在桌面上方", trigger_prompt)   # 叙述只当线索
        self.assertIn('"alerts"', trigger_prompt)
        alert = next(m for m in self.mailer.sent if m["event"] == "monitor_alert")
        self.assertEqual(alert["level"], 1)
        self.assertEqual(alert["alerts"], [{"rule": "看到小兔子出现要通知",
                                            "note": "画面右上角白色兔子进入视野"}])
        self.assertEqual(alert["to"], "brain:main")
        self.assertEqual(alert["memory_scope"], "t-9")
        # 规范四件套：昵称/地址/抄送/等级在告警与阶段汇报上同时出现。
        for mail in self.mailer.sent:
            self.assertEqual(mail["from_name"], "小脑监视·一号机")
            self.assertEqual(mail["from_addr"], "https://10.0.0.1:5006/mail")
            self.assertEqual(mail["to_name"], "大脑")
            self.assertEqual(mail["cc"],
                             [{"name": "小脑监视·一号机·自留", "address": "self"}])
        stage = next(m for m in self.mailer.sent if m["event"] == "progress")
        self.assertEqual(stage["level"], 3)  # 阶段汇报 = 低等级常态件
        self.assertIn("window_s", stage)     # 汇报带本段窗口，可回溯看到了哪一段
        self.assertTrue(str(stage["subject"]).startswith("任务回复："))

    def test_trigger_failure_never_disturbs_the_narration(self):
        """核对调用塌了：叙述照发，只多一条 monitor_trigger_error。"""
        def fake_k3(base_url, model, key, content, **kwargs):
            text = " ".join(str(part.get("text") or "") for part in content)
            if "监视规则" in text:
                raise RuntimeError("trigger endpoint down")
            return ("叙述照常发布。", 0.01, "stop")

        memory_lane.k3_call = fake_k3
        lane = self._lane()
        self._run_until(lane, lambda: "monitor_trigger_error" in self._phases()
                        and "mid_summary" in self._phases())
        self.assertIn("monitor_progress_mail", self._phases())
        self.assertFalse(any(m.get("event") == "monitor_alert"
                             for m in self.mailer.sent))

    def test_alert_cooldown_suppresses_repeat_hits(self):
        self._hitting_k3()
        lane = self._lane(alert_cooldown_s=3600.0)
        self._run_until(lane, lambda: len(self.mailer.sent) >= 4)
        alerts = [m for m in self.mailer.sent if m.get("event") == "monitor_alert"]
        self.assertEqual(len(alerts), 1)

    def test_no_rules_never_calls_the_trigger_pass(self):
        lane = self._lane(watch_rules=[])
        self._run_until(lane, lambda: len(self.mailer.sent) >= 1)
        texts = [str(part.get("text") or "") for call in self.k3_calls
                 for part in call if part.get("type") == "text"]
        self.assertTrue(texts)
        self.assertFalse(any("监视规则" in t for t in texts))
        self.assertFalse(any(m.get("event") == "monitor_alert"
                             for m in self.mailer.sent))

    def test_parse_watch_rules_and_alert_parser(self):
        rules = memory_lane.parse_watch_rules(
            "\n  看到小兔子出现要通知 \n\n发现烟雾立即上报\n" + "x\n" * 30)
        self.assertEqual(rules[:2], ["看到小兔子出现要通知", "发现烟雾立即上报"])
        self.assertLessEqual(len(rules), memory_lane.MONITOR_MAX_RULES)
        self.assertEqual(memory_lane._mid_alerts('{"description":"d"}'), [])
        self.assertEqual(memory_lane._mid_alerts("not json"), [])
        self.assertEqual(
            memory_lane._mid_alerts(json.dumps({
                "alerts": [{"rule": " r ", "note": " n "}, "bad", {"note": "无规则"}],
            })),
            [{"rule": "r", "note": "n"}])

    def test_accepts_contract_and_lane_args(self):
        args = memory_lane._parser().parse_args([
            "看一眼现场",
            "--task", "t", "--robot-address", "127.0.0.1:50054",
            "--stop-file", "/tmp/s", "--pause-file", "/tmp/p",
            "--mid-term-s", "12", "--mid-frames", "8", "--long-term-midterms", "4",
            "--window-s", "20", "--layout", "panels", "--details", "3",
            "--vlm-base-url", "http://vlm/v1", "--vlm-model", "kimi-k3",
            "--vlm-api-key", "k", "--thinking-mid", "--no-thinking-long",
            "--mail-outbox", "/tmp/o.jsonl", "--brain-url", "http://b/mail",
            "--brain-id", "brain", "--instance-id", "i", "--task-id", "t-9",
            "--watcher-scheme", "human", "--group-id", "grp-1",
        ])
        self.assertEqual(args.mid_term_s, 12.0)
        self.assertEqual(args.window_s, 20.0)
        self.assertEqual(args.layout, "panels")
        self.assertEqual(args.details, 3)
        self.assertEqual(args.mid_frames, 8)
        self.assertEqual(args.long_term_midterms, 4)
        self.assertTrue(args.thinking_mid)
        self.assertFalse(args.thinking_long)
        self.assertEqual(args.watcher_scheme, "human")
        self.assertEqual(args.group_id, "grp-1")

    def test_lane_takes_the_window_independently_of_the_cadence(self):
        lane = self._lane(mid_term_s=10.0, window_s=25.0)
        self.assertEqual(lane.interval_s, 10.0)
        self.assertEqual(lane.window_s, 25.0)
        # interval_s 覆盖 mid_term_s（历史名让位于新名）。
        lane2 = self._lane(mid_term_s=10.0, interval_s=4.0)
        self.assertEqual(lane2.interval_s, 4.0)
        # 窗口下限/上限夹紧：太短看不清，太长烧预算。
        self.assertEqual(self._lane(window_s=0.5).window_s,
                         memory_lane.MONITOR_MIN_WINDOW_S)
        self.assertEqual(self._lane(window_s=9999.0).window_s,
                         memory_lane.MONITOR_MAX_WINDOW_S)



class MonitorChecksTests(unittest.TestCase):
    """机械交叉核对：夹爪全程没动过的手臂，叙述里就不该有抓取断言。"""

    # 强否决 = 全程张开（机械上不可能夹住东西）；全程闭合只是参考，不算错。
    STILL = ("夹爪开合时间线（机械真值）：\n"
             "  左臂夹爪本段没有开合变化（一直保持张开，因此本段不可能夹住任何东西）\n"
             "  右臂夹爪开合变化：3.0 张开")

    def test_flags_a_grip_claim_by_a_provably_still_gripper(self):
        text = "左臂夹起一块积木并把它放到桌子左边；右臂张开夹爪退到右侧。"
        self.assertEqual(monitor_checks.count(text, self.STILL), 1)
        self.assertIn("左臂", monitor_checks.summarize(text, self.STILL))

    def test_negated_or_uncertain_sentences_are_not_flagged(self):
        # 「没动过」「看不清」是老实说法，不是机械反证的对象。
        text = "左臂夹爪全程没有开合过，一直攥着线缆；左臂是否抓起方块看不清。"
        self.assertEqual(monitor_checks.count(text, self.STILL), 0)

    def test_a_gripper_that_stayed_closed_is_context_not_a_fault(self):
        # 全程闭合有歧义（可能窗口开始前就握着东西）：只报告，不判错。
        closed = "夹爪开合时间线（机械真值）：\n  左臂夹爪本段没有开合变化（一直保持闭合；可能在窗口开始前就已经握着东西，不能据此断定本段没有抓取）"
        text = "左臂夹起一块积木"
        self.assertEqual(monitor_checks.count(text, closed), 0)
        self.assertIn("left", monitor_checks.context(text, closed))

    def test_no_judgement_when_both_grippers_moved(self):
        moving = "夹爪开合时间线（机械真值）：\n  左臂夹爪开合变化：2.0 闭合\n  右臂夹爪开合变化：3.0 张开"
        self.assertEqual(monitor_checks.count("左臂夹起方块", moving), 0)
        self.assertEqual(monitor_checks.summarize("", moving), "无强否决级别的抓取断言")


class MidNarrativeTests(unittest.TestCase):
    """历史台账渲染面（旧邮件/旧录制的兼容读取，链路已不再生成台账）。"""

    def test_legacy_ledger_prompt_is_kept_for_old_callers(self):
        prompt = memory_lane.ledger_prompt(10, 9, 10, "整理桌面")
        self.assertIn("transitions", prompt)
        # 历史 prompt 的 instruction 槽位在原文里根本没被引用（只进 .format 不落地），
        # 兼容面照抄原文，不替它修 bug——真正用 instruction 的是新叙述 prompt。
        self.assertNotIn("整理桌面", prompt)
        self.assertIn("T01/10", prompt)

    def test_prefers_model_narrative_from_the_same_structured_response(self):
        ledger = ('{"description":"右夹爪拿起香蕉并向盒子方向移动。",'
                  '"transitions":[["T01>T02","19:00:01","grasp",'
                  '"香蕉","右夹爪","direct"]]}')
        self.assertEqual(memory_lane._mid_narrative(ledger),
                         "右夹爪拿起香蕉并向盒子方向移动。")

    def test_collapses_continuous_carry_and_reports_trailing_no_change(self):
        ledger = """```json
        {"transitions":[
          ["T01>T02","19:17:07.165","grasp","绿色方块","左夹爪附近","direct"],
          ["T02>T03","19:17:08.141","carry","绿色方块","向左移动","direct"],
          ["T03>T04","19:17:09.118","carry","绿色方块","收纳篮附近","direct"],
          ["T04>T05","19:17:10.198","place","绿色方块","收纳篮左侧","direct"],
          ["T05>T06","19:17:11.273","none",null,null,"direct"]
        ],"latest_change":"T05"}
        ```"""
        summary = memory_lane._mid_narrative(ledger)
        self.assertFalse(summary.startswith("{"))
        self.assertIn("抓取绿色方块", summary)
        self.assertIn("19:17:08.141 至 19:17:09.118，持续搬运绿色方块", summary)
        self.assertEqual(summary.count("搬运绿色方块"), 1)
        self.assertIn("将绿色方块放置在收纳篮左侧", summary)
        self.assertIn("此后至 19:17:11.273，未观察到明确操作变化", summary)

    def test_all_none_and_uncertain_are_rendered_without_task_judgement(self):
        all_none = ('{"transitions":['
                    '["T01>T02","19:00:01","none",null,null,"direct"],'
                    '["T02>T03","19:00:02","none",null,null,"direct"]]}')
        self.assertEqual(
            memory_lane._mid_narrative(all_none),
            "19:00:01 至 19:00:02，未观察到明确的抓取、搬运、放置或掉落行为。",
        )
        uncertain = ('{"transitions":['
                     '["T01>T02","19:00:03","drop","黄色杯子",'
                     '"桌面/托盘附近","uncertain"]]}')
        summary = memory_lane._mid_narrative(uncertain)
        self.assertIn("可能观察到黄色杯子从夹爪脱离", summary)
        self.assertIn("观察不确定", summary)
        for judgement in ("完成", "ongoing", "错误", "目标"):
            self.assertNotIn(judgement, summary)

    def test_unparseable_output_is_preserved_for_audit(self):
        self.assertEqual(memory_lane._mid_narrative("自然语言原文"), "自然语言原文")


if __name__ == "__main__":
    unittest.main()
