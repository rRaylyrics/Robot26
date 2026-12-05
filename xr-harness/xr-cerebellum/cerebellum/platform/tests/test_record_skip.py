"""录制空窗口（record_skip_*）纯构建器单测。

护航对象（零 IO；编码/裁剪/绑帧的规则同这一份——改这里红的就是破契约）：
1. replay_timeline：四类窗口推导（暂停/判定弹窗/VLA 空等与开关无关的剔除）、
   合并剪集 + kinds 台账、序号摆位的剪集垂帧映射、槽/绑帧/呈现终点的压缩换算；
2. recordings：剪集丢帧计划与段内实测帧率（剪掉的空窗绝不摊进帧率——视频
   变慢动作就是这个事故）、manifest skip 记账块形状。

「已执行·已否定（rolled_back）不算空窗口」的约束在窗口推导侧兑现：四类
窗口的来源都没有 rolled_back 模型段——测试锁形状不再重复一遍。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import recordings  # noqa: E402
import replay_timeline  # noqa: E402


T0 = 1000000  # run 起点（样本墙钟从 T0 起按 200ms 一拍铺）


def _samples(count, step_ms=200, start_ms=T0):
    return [{"timestamp_unix_ms": start_ms + i * step_ms,
             "path": f"frames/s-{i}", "front_md5": f"md5-{i}"}
            for i in range(count)]


class NormalizeFlagsTests(unittest.TestCase):
    def test_non_dict_and_missing_keys_default_false(self):
        self.assertEqual(replay_timeline.normalize_record_skip_flags(None),
                         {k: False for k in replay_timeline.RECORD_SKIP_KINDS})
        self.assertEqual(replay_timeline.normalize_record_skip_flags("x"),
                         {k: False for k in replay_timeline.RECORD_SKIP_KINDS})
        flags = replay_timeline.normalize_record_skip_flags({"pause": 1})
        self.assertTrue(flags["pause"])
        self.assertFalse(flags["replay_adjust"])
        self.assertFalse(flags["reason_input"])
        self.assertFalse(flags["vla_wait"])


class WindowAlgebraTests(unittest.TestCase):
    def test_merge_windows_sorts_and_unions_overlaps(self):
        self.assertEqual(
            replay_timeline._merge_windows([(30, 40), (10, 20), (15, 25), (8, 9)]),
            [{"start_ms": 8, "end_ms": 9}, {"start_ms": 10, "end_ms": 25},
             {"start_ms": 30, "end_ms": 40}])

    def test_subtract_windows_carves_base(self):
        self.assertEqual(
            replay_timeline._subtract_windows([(0, 100)], [(10, 20), (80, 200)]),
            [{"start_ms": 0, "end_ms": 10}, {"start_ms": 20, "end_ms": 80}])
        # 扣除把基底切光 → 空集。
        self.assertEqual(replay_timeline._subtract_windows([(10, 20)], [(0, 30)]),
                         [])

    def test_merge_windows_with_kinds_unions_kinds(self):
        merged = replay_timeline._merge_windows_with_kinds(
            [("pause", 10, 30), ("vla_wait", 20, 40), ("pause", 50, 60)])
        self.assertEqual(merged, [
            {"start_ms": 10, "end_ms": 40, "kinds": ["pause", "vla_wait"]},
            {"start_ms": 50, "end_ms": 60, "kinds": ["pause"]}])


class PauseWindowTests(unittest.TestCase):
    def test_pause_resume_pair_and_takeover_close(self):
        input_events = [
            {"kind": "run.pause", "at": 1010.0},
            {"kind": "run.resume", "at": 1020.0},
            {"kind": "run.pause", "at": 1030.0},
        ]
        takeovers = [{"event": "takeover_requested",
                      "timestamp_unix_ms": 1040000}]
        self.assertEqual(
            replay_timeline._pause_windows(input_events, takeovers, T0, 1100000),
            [(1010000, 1020000), (1030000, 1040000)])

    def test_unclosed_pause_falls_back_to_ended_ms(self):
        input_events = [{"kind": "run.pause", "at": 1010.0}]
        self.assertEqual(
            replay_timeline._pause_windows(input_events, [], T0, 1100000),
            [(1010000, 1100000)])

    def test_unknown_timestamp_rows_skipped(self):
        input_events = [{"kind": "run.pause"}, {"kind": "run.pause", "at": "x"}]
        self.assertEqual(
            replay_timeline._pause_windows(input_events, [], T0, 1100000), [])


class JudgeDialogWindowTests(unittest.TestCase):
    def test_trigger_to_confirm_pairs(self):
        events = [
            {"triggered_ts_unix_ms": 1005000, "confirmed_at_unix_ms": 1009000},
            {"ts": 1010.0, "cancelled_at_unix_ms": 1012000},
            {"triggered_ts_unix_ms": 1015000},  # 未确认/未取消：不是窗口
            {"confirmed_at_unix_ms": 1016000},  # 起点未知：跳过
        ]
        self.assertEqual(replay_timeline._judge_dialog_windows(events),
                         [(1005000, 1009000), (1010000, 1012000)])

    def test_zero_width_filtered(self):
        events = [{"triggered_ts_unix_ms": 1005000,
                   "cancelled_at_unix_ms": 1005000}]
        self.assertEqual(replay_timeline._judge_dialog_windows(events), [])


class BuildRecordSkipWindowsTests(unittest.TestCase):
    def test_pause_only_flag_ranges_only_pause_windows_blind(self):
        # idle 间隔 = 前端 motion_idle_ranges 同阈值的指令缺口：1015s→1050s
        # 无指令；暂停占掉 1030→1100（未关窗收账到 ended）——vla_wait 必须
        # 把暂停段扣掉，即使 pause 开关着/关着都不改变剔除规则（开关只决定
        # ranges，不决定台账）。
        flags = {"pause": True}
        input_events = [{"kind": "run.pause", "at": 1030.0}]
        watcher_events = [
            {"triggered_ts_unix_ms": 1005000, "confirmed_at_unix_ms": 1009000}]
        # 模型指令轨迹点（point 行 + 位姿；state_sample 属 takeover 源这里
        # 进不了点列——1015s→1050s 的指令缺口 = 空闲）。
        command_trajectory = [
            {"event": "point", "timestamp_unix_ms": T0,
             "left_pose": [0.1, 0.2, 0.3]},
            {"event": "point", "timestamp_unix_ms": 1015000,
             "left_pose": [0.1, 0.2, 0.3]},
            {"event": "point", "timestamp_unix_ms": 1050000,
             "left_pose": [0.1, 0.2, 0.3]},
        ]
        result = replay_timeline.build_record_skip_windows(
            flags, run_meta={}, started_ms=T0, ended_ms=1100000,
            takeover_events=[], watcher_events=watcher_events, vla_events=[],
            input_events=input_events,
            command_trajectory=command_trajectory,
            takeover_trajectory=[])
        self.assertEqual(result["windows"]["pause"],
                         [{"start_ms": 1030000, "end_ms": 1100000}])
        self.assertEqual(result["windows"]["reason_input"],
                         [{"start_ms": 1005000, "end_ms": 1009000}])
        # 空闲还包括首段两指令点之间的 1000000→1015000，理由窗从中扣除。
        self.assertEqual(result["windows"]["vla_wait"],
                         [{"start_ms": 1000000, "end_ms": 1005000},
                          {"start_ms": 1009000, "end_ms": 1030000}])
        # 只开 pause：合并剪集只有暂停段；台账照旧全量出现（不随开关隐藏）。
        self.assertEqual(result["ranges"],
                         [{"start_ms": 1030000, "end_ms": 1100000,
                           "kinds": ["pause"]}])

    def test_all_flags_off_ranges_empty_windows_still_computed(self):
        result = replay_timeline.build_record_skip_windows(
            {}, run_meta={}, started_ms=T0, ended_ms=1100000,
            takeover_events=[], watcher_events=[], vla_events=[],
            input_events=[{"kind": "run.pause", "at": 1030.0}],
            command_trajectory=[], takeover_trajectory=[])
        self.assertEqual(result["ranges"], [])
        self.assertEqual(result["windows"]["pause"],
                         [{"start_ms": 1030000, "end_ms": 1100000}])

    def test_missing_bounds_empty(self):
        result = replay_timeline.build_record_skip_windows(
            {"pause": True}, run_meta={}, started_ms=None, ended_ms=None,
            takeover_events=[], watcher_events=[], vla_events=[],
            input_events=[], command_trajectory=[], takeover_trajectory=[])
        self.assertEqual(result["ranges"], [])


class SkipFrameMapTests(unittest.TestCase):
    def test_pre_video_cuts_do_not_shift_first_frame_or_late_frame_binding(self):
        origin = 1794759544086
        ranges = [{"start_ms": 1794759536761, "end_ms": 1794759544035},
                  {"start_ms": 1794759553612, "end_ms": 1794759553684}]
        self.assertEqual(replay_timeline._expand_video_ms(0, origin, ranges), origin)
        self.assertEqual(replay_timeline._compress_video_ms(origin + 5000, origin, ranges), 5000)
        self.assertEqual(replay_timeline._expand_video_ms(5000, origin, ranges), origin + 5000)
        self.assertEqual(replay_timeline._video_slot(origin + 5000, (origin, 10, 96, False,
                         {"ranges": ranges})), 50)

    def test_cut_crossing_video_origin_counts_only_its_remaining_part(self):
        ranges = [{"start_ms": T0 - 5000, "end_ms": T0 - 1000},
                  {"start_ms": T0 - 500, "end_ms": T0 + 500}]
        self.assertEqual(replay_timeline._expand_video_ms(0, T0, ranges), T0 + 500)
        self.assertEqual(replay_timeline._compress_video_ms(T0 + 1000, T0, ranges), 500)

    def test_vfr_source_endpoint_is_not_expanded_twice(self):
        ranges = [{"start_ms": T0 - 9000, "end_ms": T0 - 1000},
                  {"start_ms": T0 + 2000, "end_ms": T0 + 5000}]
        videos = {"front": {"frames": 61, "fps": 10, "placement": "vfr",
                            "time_axis": "compressed", "t0_unix_ms": T0,
                            "frame_sample_ms": [T0, T0 + 1000, T0 + 6000, T0 + 9000]}}
        self.assertEqual(replay_timeline._video_end_ms(videos, T0, ranges), T0 + 9000)

    def test_sample_skip_frames_counts_dropped(self):
        ranges = [{"start_ms": 1001000, "end_ms": 1001600}]  # 拍 i=5..7（3 拍）
        frame_of = replay_timeline._sample_skip_frames(_samples(10), ranges)
        expected = [0, 1, 2, 3, 4, None, None, None, 5, 6]
        self.assertEqual(frame_of, expected)

    def test_compress_expand_roundtrip_and_inside_edge(self):
        ranges = [{"start_ms": 1010000, "end_ms": 1020000}]
        # 剪集前恒等；剪集内压到左缘；剪集后剪长回归。
        self.assertEqual(
            replay_timeline._compress_video_ms(1005000, T0, ranges), 5000)
        self.assertEqual(
            replay_timeline._compress_video_ms(1015000, T0, ranges), 10000)
        self.assertEqual(
            replay_timeline._compress_video_ms(1025000, T0, ranges), 15000)
        self.assertEqual(
            replay_timeline._expand_video_ms(15000, T0, ranges), 1025000)


class ActionGateSkipLedgerTests(unittest.TestCase):
    def _ctx(self, root, *, flags, removed):
        run_dir = Path(root) / "run"
        package_dir = Path(root) / "package"
        run_dir.mkdir()
        package_dir.mkdir()
        (run_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(item) for item in (
                {"kind": "run.pause", "at": 1020.0},
                {"kind": "run.resume", "at": 1040.0},
            )) + "\n")
        return {
            "task_id": "task-gate", "package_dir": str(package_dir),
            "started_ms": 1000000, "record_skip": flags,
            "action_execution": {
                "evidence_kind": "chunk_window", "time_basis": "source",
                "degraded": False, "truncated": False,
                "output_timeline": {"removed_ranges": removed},
            },
        }, run_dir

    def test_action_gate_keeps_pause_ledger_and_unions_ranges(self):
        with tempfile.TemporaryDirectory() as root:
            ctx, run_dir = self._ctx(
                root, flags={"pause": True, "vla_wait": True},
                removed=[{"start_ms": 1050000, "end_ms": 1060000}])
            errors = []
            with mock.patch.object(recordings, "_run_dir", return_value=str(run_dir)):
                result = recordings._compute_record_skip_windows(
                    ctx, 1100000, errors)
            self.assertFalse(errors)
            self.assertEqual(result["source"], "action_gate")
            self.assertEqual(result["windows"]["pause"],
                             [{"start_ms": 1020000, "end_ms": 1040000}])
            self.assertEqual(result["windows"]["vla_wait"],
                             [{"start_ms": 1050000, "end_ms": 1060000}])
            self.assertEqual(
                [(r["start_ms"], r["end_ms"], r["kinds"])
                 for r in result["ranges"]],
                [(1020000, 1040000, ["pause"]),
                 (1050000, 1060000, ["vla_wait"])])

    def test_overlapping_action_and_pause_ranges_merge_once(self):
        with tempfile.TemporaryDirectory() as root:
            ctx, run_dir = self._ctx(
                root, flags={"pause": True, "vla_wait": True},
                removed=[{"start_ms": 1030000, "end_ms": 1050000}])
            with mock.patch.object(recordings, "_run_dir", return_value=str(run_dir)):
                result = recordings._compute_record_skip_windows(
                    ctx, 1100000, [])
            self.assertEqual(
                [(r["start_ms"], r["end_ms"], r["kinds"])
                 for r in result["ranges"]],
                [(1020000, 1050000, ["pause", "vla_wait"])])

    def test_disabled_pause_still_has_full_ledger_but_not_ranges(self):
        with tempfile.TemporaryDirectory() as root:
            ctx, run_dir = self._ctx(
                root, flags={"vla_wait": True},
                removed=[{"start_ms": 1050000, "end_ms": 1060000}])
            with mock.patch.object(recordings, "_run_dir", return_value=str(run_dir)):
                result = recordings._compute_record_skip_windows(
                    ctx, 1100000, [])
            self.assertEqual(result["windows"]["pause"],
                             [{"start_ms": 1020000, "end_ms": 1040000}])
            self.assertEqual(
                [(r["start_ms"], r["end_ms"], r["kinds"])
                 for r in result["ranges"]],
                [(1050000, 1060000, ["vla_wait"])])

    def test_unmapped_action_timeline_is_explicit_unknown(self):
        with tempfile.TemporaryDirectory() as root:
            ctx, run_dir = self._ctx(
                root, flags={"vla_wait": True}, removed=[])
            ctx["action_execution"] = {
                "degraded": True, "output_timeline": {}}
            with mock.patch.object(recordings, "_run_dir", return_value=str(run_dir)):
                result = recordings._compute_record_skip_windows(
                    ctx, 1100000, [])
            self.assertEqual(result["windows"]["vla_wait"], [])
            self.assertEqual(result["ranges"], [])
            self.assertFalse(result["action_gate"]["mapped"])
            self.assertTrue(result["action_gate"]["unknown"])

    def test_no_action_gate_keeps_legacy_vla_derivation(self):
        with tempfile.TemporaryDirectory() as root:
            ctx, run_dir = self._ctx(
                root, flags={"vla_wait": True}, removed=[])
            ctx.pop("action_execution")
            (Path(run_dir) / "trajectory.jsonl").write_text(
                json.dumps({"event": "point", "timestamp_unix_ms": 1000000,
                            "left_pose": [0, 0, 0]}) + "\n" +
                json.dumps({"event": "point", "timestamp_unix_ms": 1100000,
                            "left_pose": [0, 0, 0]}) + "\n")
            with mock.patch.object(recordings, "_run_dir", return_value=str(run_dir)):
                result = recordings._compute_record_skip_windows(
                    ctx, 1100000, [])
            self.assertNotIn("source", result)
            self.assertEqual(result["flags"]["vla_wait"], True)


class SlotBindEndTests(unittest.TestCase):
    """锚：540 帧 @ 6fps（剪集上下文挂锚第 5 位）。"""

    def _anchor(self):
        ranges = [{"start_ms": 1010000, "end_ms": 1020000}]
        skip_ctx = {"ranges": ranges,
                    "frame_of": replay_timeline._sample_skip_frames(
                        _samples(540, step_ms=200), ranges)}
        return (T0, 6.0, 490, True, skip_ctx), ranges

    def test_video_slot_compresses_wall_time(self):
        anchor, _ranges = self._anchor()
        # 剪集前：9500ms × 6fps = 57 号槽（同旧公式）。
        self.assertEqual(replay_timeline._video_slot(1009500, anchor), 57)
        self.assertIsNone(replay_timeline._video_slot(1011500, None))
        # 剪集内：压到左缘——10000ms × 6fps = 60。
        self.assertEqual(replay_timeline._video_slot(1015000, anchor), 60)
        # 剪集后：剪掉 10s 的墙钟跨度不再计入（-60 槽）。
        self.assertEqual(replay_timeline._video_slot(1021500, anchor), 69)

    def test_bind_video_frame_remaps_index(self):
        anchor, _ranges = self._anchor()
        # 顺序索引 100（ts=1020000，剪集右缘开）→ 100-50=50 号帧。
        self.assertEqual(replay_timeline._bind_video_frame(100, None, anchor), 50)
        # 剪集内样本（ts=1010000 起 50 拍）→ None（诚实「视频里没这帧」）。
        self.assertIsNone(replay_timeline._bind_video_frame(50, None, anchor))
        self.assertIsNone(replay_timeline._bind_video_frame(99, None, anchor))

    def test_video_end_ms_expands_over_skip(self):
        _anchor, ranges = self._anchor()
        videos = {"front": {"frames": 490, "fps": 6.0}}
        # 490f/6fps = 81.667s 压缩时长 → 展开回墙钟加 10s ≈ 91.667s。
        self.assertEqual(
            replay_timeline._video_end_ms(videos, T0, skip_ranges=ranges),
            T0 + 91667)


class BuildTimelineSkipWireTests(unittest.TestCase):
    """build_timeline 装配：manifest.video.skip → wire 键 + 绑帧重映射。"""

    def _timeline(self):
        samples = _samples(500, step_ms=200)  # 99.8s
        manifest = {
            "videos": {"front": {"url_name": "front.mp4", "frames": 400,
                                 "width": 1280, "height": 720, "fps": 5.0,
                                 "placement": "index"}},
            "video": {"skip": {
                "flags": {"replay_adjust": False, "reason_input": False,
                          "pause": True, "vla_wait": False},
                "windows": {"pause": [{"start_ms": 1020000,
                                        "end_ms": 1030000}]},
                "ranges": [{"start_ms": 1020000, "end_ms": 1030000,
                            "kinds": ["pause"]}],
            }},
        }
        watchers = [
            # 剪集前判定：绑定样本 idx 50（exact ts 1010000）。
            {"phase": "watcher_judge", "seq": 1, "state": "ongoing",
             "triggered_ts_unix_ms": 1010000, "snap_ts": 1010.0},
            # 剪集内判定：snap 落在 sample idx 125（1025000）→ 视频里没这帧。
            {"phase": "watcher_judge", "seq": 2, "state": "ongoing",
             "triggered_ts_unix_ms": 1025000, "snap_ts": 1025.0},
            # 剪集后判定：绑定样本 idx 150（1030000）→ 帧号 150-50=100。
            {"phase": "watcher_judge", "seq": 3, "state": "ongoing",
             "triggered_ts_unix_ms": 1030000, "snap_ts": 1030.0},
        ]
        return replay_timeline.build_timeline(
            "run-x",
            {"started_at": 1000.0, "ended_at": 1100.0,
             "instruction": "抓", "run_mode": "joint"},
            watchers, [], [], [], manifest, {"samples": samples})

    def test_video_skip_wire_key_constant(self):
        timeline = self._timeline()
        skip = timeline["video_skip"]
        self.assertEqual(skip["pause"], True)
        self.assertEqual(skip["replay_adjust"], False)
        self.assertEqual(skip["ranges"],
                         [{"start_ms": 1020000, "end_ms": 1030000,
                           "kinds": ["pause"]}])
        self.assertEqual(skip["windows"],
                         {"pause": [{"start_ms": 1020000, "end_ms": 1030000}]})

    def test_old_package_without_skip_still_emits_empty_key(self):
        timeline = replay_timeline.build_timeline(
            "run-x",
            {"started_at": 1000.0, "ended_at": 1100.0,
             "instruction": "抓"},
            [], [], [], [], {"videos": {}}, {"samples": []})
        skip = timeline["video_skip"]
        self.assertEqual(skip["ranges"], [])
        self.assertEqual(skip["pause"], False)

    def test_judge_binding_remaps_frames(self):
        timeline = self._timeline()
        by_at = {w["at_ms"]: w for w in timeline["watchers"]}
        before = by_at[1010000]
        self.assertEqual(before["video_frame"], 50)
        inside = by_at[1025000]
        # 剪集内绑定：None（取帧入口消失，前端不拿邻帧冒充）。
        self.assertIsNone(inside["video_frame"])
        after = by_at[1030000]
        # 剪集丢 50 帧（idx 100..149：200ms×50=10s）→ 帧号 150-50=100。
        self.assertEqual(after["video_frame"], 100)

    def test_video_end_expands_over_cut(self):
        timeline = self._timeline()
        # 400f/5fps=80s 压缩时长 + 剪过的 10s = 90s 墙钟呈现终点。
        self.assertEqual(timeline["duration_s"], 90.0)


class RecordingsPlanTests(unittest.TestCase):
    """recordings：剪集丢帧计划 + 段内实测帧率（慢动作事故的护栏）。"""

    def test_video_samples_plan_drops_cut_frames(self):
        samples = _samples(10, step_ms=1000)
        ranges = [(1003000, 1006000)]  # 拍 3,4,5
        kept, fps = recordings._video_samples_plan(samples, ranges)
        self.assertEqual(
            [s["timestamp_unix_ms"] for s in kept],
            [T0, 1001000, 1002000, 1006000, 1007000, 1008000, 1009000])
        # 段内实测：左段 3 拍跨 2s、右段 4 拍跨 3s——(2+3)/(2s+3s) = 1.0fps。
        self.assertAlmostEqual(fps, 1.0, places=6)

    def test_video_samples_plan_all_cut_returns_none_marker(self):
        samples = _samples(3, step_ms=1000)
        kept, fps = recordings._video_samples_plan(
            samples, [(T0 - 1, 1003000 + 1)])
        self.assertEqual(kept, [])  # 吞掉全部 = 视频面确实没有样本
        self.assertIsNone(fps)

    def test_apply_video_skip_books_frame_tally(self):
        ctx = {"record_skip_windows": {"ranges": [
            {"start_ms": 1003000, "end_ms": 1006000}]}}
        video_samples, video_fps = recordings._apply_video_skip(
            _samples(10, step_ms=1000), ctx)
        self.assertEqual(len(video_samples), 7)
        self.assertEqual(video_fps, 1.0)
        self.assertEqual(ctx["record_skip_frames"]["kept"], 7)
        self.assertEqual(ctx["record_skip_frames"]["dropped"], 3)

    def test_apply_video_skip_all_cut_returns_empty_video_and_books_drop(self):
        ctx = {"record_skip_windows": {"ranges": [
            {"start_ms": T0 - 1, "end_ms": 1003000}]}}
        video_samples, video_fps = recordings._apply_video_skip(_samples(3), ctx)
        self.assertEqual(video_samples, [])
        self.assertIsNone(video_fps)
        self.assertEqual(ctx["record_skip_frames"], {
            "kept": 0, "dropped": 3, "fps": None, "empty": True,
        })

    def test_zero_cycle_recording_with_skip_window_has_no_anchor_frame(self):
        ctx = {"record_skip_windows": {"ranges": [
            {"start_ms": T0, "end_ms": T0 + 2000}]}}
        self.assertEqual(recordings._apply_video_skip([], ctx), ([], None))
        self.assertEqual(ctx["record_skip_frames"], {
            "kept": 0, "dropped": 0, "fps": None, "empty": True})

    def test_manifest_skip_block_shape_and_invisible_when_off(self):
        ctx = {
            "record_skip_windows": {
                "flags": {"pause": True},
                "windows": {"pause": [{"start_ms": 10, "end_ms": 20}]},
                "ranges": [{"start_ms": 10, "end_ms": 20, "kinds": ["pause"]}],
            },
            "record_skip_frames": {"kept": 7, "dropped": 3, "fps": 1.2},
        }
        block = recordings._record_skip_manifest_block(ctx)
        self.assertEqual(block["skip"]["flags"],
                         {k: (k == "pause")
                          for k in replay_timeline.RECORD_SKIP_KINDS})
        self.assertEqual(block["skip"]["ranges"],
                         [{"start_ms": 10, "end_ms": 20, "kinds": ["pause"]}])
        self.assertEqual(block["skip"]["dropped_frames"], 3)
        # 四类全关 → 空（manifest.video 键形态与旧包完全一致）。
        self.assertEqual(
            recordings._record_skip_manifest_block({"record_skip_windows": {
                "flags": {}, "windows": {}, "ranges": []}}), {})


if __name__ == "__main__":
    unittest.main()
