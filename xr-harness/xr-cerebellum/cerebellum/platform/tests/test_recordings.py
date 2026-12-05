"""录制域 helpers 的直接单测（Step 4/4 拆分随迁护航）。

recordings.py 从 server.py 平移拆出后，回放时间线（watcher.log 逐行解析）与
只读取 allowlist（_recording_asset / _judge_frame_asset）不再被任何既有用例
覆盖（tests/ 从不真正 GET /recordings/*）。本文件对域模块直接断言，重点钉死
两件事：
1. Batch 3 人工辅助统一后的 phase 词表——watcher_candidate（连击未满的候选
   点击）必须进回放时间线，否则操作员动作从录制回放里消失；
2. 三态资产映射的 (kind, value) 形状——handler 的 200/206/404 分发逐字依赖它
   （分发本身留在 server，不在本文件）。

落盘隔离：重绑 recordings.RUNS_ROOT / recordings.RECORDINGS_ROOT 到临时目录
（重绑定型补丁必须打在持有该状态的模块上，re-export 不随重绑定生效）。
"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import recordings  # noqa: E402


def test_finalize_reuses_a_completed_standard_bag_after_worker_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("CEREBELLUM_STANDARD_BAG", "1")
    package = str(tmp_path)
    tar = tmp_path / "cerebellum_run-reuse.tar"
    completed = {"ok": True, "file": tar.name, "size_bytes": 3}
    ctx = {"record_video": True, "task_id": "run-reuse"}
    samples = [{"timestamp_unix_ms": 1000, "path": "frames/sample-1000-000001"}]

    def export(*args, **kwargs):
        tar.write_bytes(b"bag")
        return completed

    with mock.patch.object(recordings.standard_bag, "build_standard_bag",
                           side_effect=export) as build:
        assert recordings._build_standard_bag_if_enabled(package, samples, ctx) == completed
        assert recordings._build_standard_bag_if_enabled(package, samples, ctx) == completed
        build.assert_called_once()
        tar.write_bytes(b"")
        assert recordings._build_standard_bag_if_enabled(package, samples, ctx) == completed
        assert build.call_count == 2


class RecordingTimelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._runs = recordings.RUNS_ROOT
        recordings.RUNS_ROOT = self.tmp.name

    def tearDown(self):
        recordings.RUNS_ROOT = self._runs
        self.tmp.cleanup()

    def _write_run(self, task_id, run_meta, watcher_lines):
        run_dir = Path(self.tmp.name, task_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(
            json.dumps(run_meta, ensure_ascii=False), encoding="utf-8")
        (run_dir / "watcher.log").write_text(
            "".join(line + "\n" for line in watcher_lines), encoding="utf-8")

    def test_candidate_clicks_land_in_timeline(self):
        # Batch 3 语义：watcher_candidate（候选点击）与 mistake 同权重收录——
        # 拆分平移不得把新 phase 挤出集合（时间线丢点）。
        self._write_run("run-1", {"started_at": 1000.0, "ended_at": 1005.0}, [
            json.dumps({"phase": "watcher_candidate", "state": "pick_red_pen",
                        "ts_unix_ms": 1001000, "instruction": "把红笔放入白筐"}),
        ])
        watchers = recordings._recording_timeline("run-1")["watchers"]
        self.assertEqual(len(watchers), 1)
        self.assertEqual(watchers[0]["phase"], "watcher_candidate")
        self.assertEqual(watchers[0]["at_ms"], 1001000)
        self.assertEqual(watchers[0]["state"], "pick_red_pen")

    def test_legacy_phases_sorted_and_malformed_lines_skipped(self):
        self._write_run("run-2", {"started_at": 2000.0, "duration_s": 5.5}, [
            "not-json-at-all",
            json.dumps({"phase": "watcher_mistake", "mistake_reason": "抓空",
                        "ts_unix_ms": 2009000}),
            json.dumps({"phase": "watcher_judge", "state": "continue"}),
            json.dumps({"phase": "watcher_correction_done",
                        "triggered_ts_unix_ms": 2005000}),
            json.dumps({"phase": "unrelated_phase", "ts_unix_ms": 2002000}),
        ])
        timeline = recordings._recording_timeline("run-2")
        # 未记 ended_at 时回退到 started_at；duration_s 原样透传。
        self.assertEqual(timeline["started_at_unix_ms"], 2000000)
        self.assertEqual(timeline["ended_at_unix_ms"], 2000000)
        self.assertEqual(timeline["duration_s"], 5.5)
        # 只有词表内 phase 收录，坏行跳过，按 at_ms 升序；无钟事件（judge 行
        # 无 triggered/ts/seq）F4 起 at_ms=None 垫底，不再落 started_ms。
        self.assertEqual([w["phase"] for w in timeline["watchers"]],
                         ["watcher_correction_done", "watcher_mistake",
                          "watcher_judge"])
        # 无时间戳的 judge 行 F4 起 at_ms=None（时刻未知），不落 started_at。
        self.assertIsNone(timeline["watchers"][2]["at_ms"])
        mistake = timeline["watchers"][1]
        self.assertEqual(mistake["state"], "mistake")
        self.assertEqual(mistake["reason"], "抓空")
        # 有钟事件按自身时刻收录。
        self.assertEqual(timeline["watchers"][0]["at_ms"], 2005000)

    def test_independent_recording_uses_manifest_capture_bounds(self):
        package = Path(self.tmp.name, "rec-standalone")
        package.mkdir()
        (package / "manifest.json").write_text(json.dumps({
            "status": "ready",
            "recording_mode": "log",
            "started_at_unix_ms": 1_700_000_000_001,
            "capture_started_at_unix_ms": 1_700_000_000_101,
            "ended_at_unix_ms": 1_700_000_002_105,
        }))
        with mock.patch.object(recordings, "RECORDINGS_ROOT", self.tmp.name):
            timeline = recordings._recording_timeline("rec-standalone")
        self.assertEqual(timeline["started_at_unix_ms"], 1_700_000_000_101)
        self.assertEqual(timeline["ended_at_unix_ms"], 1_700_000_002_105)
        self.assertEqual(timeline["duration_s"], 2.004)

    def test_missing_run_dir_yields_empty_shape(self):
        timeline = recordings._recording_timeline("run-never")
        self.assertEqual(timeline["watchers"], [])
        self.assertIsNone(timeline["started_at_unix_ms"])


class RecordingAssetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # 判定帧在 run 目录、录制包在 task_packages 目录——两个根都重绑到临时
        # 目录，绝不碰真实数据卷。
        self._recordings = recordings.RECORDINGS_ROOT
        self._runs = recordings.RUNS_ROOT
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")

    def tearDown(self):
        recordings.RECORDINGS_ROOT = self._recordings
        recordings.RUNS_ROOT = self._runs
        self.tmp.cleanup()

    def test_manifest_present_vs_missing(self):
        # manifest 存在 -> ("json", manifest)；缺失 -> ("error", (404, ...))，
        # handler 据此分发 200/404（download 同一就绪判定）。
        self.assertEqual(recordings._recording_asset("/recordings/run-x/manifest")[0],
                         "error")
        pkg = Path(recordings.RECORDINGS_ROOT, "run-x")
        pkg.mkdir(parents=True)
        (pkg / "manifest.json").write_text(
            json.dumps({"status": "ready", "task_id": "run-x"}), encoding="utf-8")
        kind, value = recordings._recording_asset("/recordings/run-x/manifest")
        self.assertEqual(kind, "json")
        self.assertEqual(value["status"], "ready")
        # /download 现在也返回完整包（操作员只保留一个回放入口）。
        (pkg / "run-x.zip").write_bytes(b"small")
        (pkg / "cerebellum_run-x.tar").write_bytes(b"bag")
        (pkg / "front.mp4").write_bytes(b"video")
        frame = pkg / "frames" / "sample-1-0"
        frame.mkdir(parents=True)
        (frame / "sample.json").write_text("{}", encoding="utf-8")
        kind, value = recordings._recording_asset("/recordings/run-x/download")
        self.assertEqual(kind, "file")
        self.assertTrue(value[0].endswith("run-x-full.zip"))
        self.assertEqual(value[3], "xr-harness-x.zip")

        # The replay endpoint is independent of both bag generation and source pixels.
        (frame / "source_camera_front.rgb.lz4").write_bytes(b"source")
        (frame / "camera_front.jpg").write_bytes(b"front covered by video")
        (frame / "camera_left.jpg").write_bytes(b"left without video")
        kind, replay = recordings._recording_asset("/recordings/run-x/download_replay")
        self.assertEqual(kind, "file")
        self.assertEqual(replay[3], "xr-harness-x-replay.zip")
        import zipfile
        with zipfile.ZipFile(replay[0]) as archive:
            replay_files = set(archive.namelist())
        self.assertIn("frames/sample-1-0/camera_left.jpg", replay_files)
        self.assertIn("frames/sample-1-0/sample.json", replay_files)
        self.assertIn("front.mp4", replay_files)
        self.assertNotIn("frames/sample-1-0/camera_front.jpg", replay_files)
        self.assertNotIn("frames/sample-1-0/source_camera_front.rgb.lz4", replay_files)
        self.assertNotIn("cerebellum_run-x.tar", replay_files)

        # 完整下载：现场要求把标准 bag tar + 帧 sample.json 一起落到本地。
        kind, value = recordings._recording_asset("/recordings/run-x/download_full")
        self.assertEqual(kind, "file")
        target = value[0]
        self.assertTrue(target.endswith("run-x-full.zip"))
        self.assertEqual(value[3], "xr-harness-x.zip")
        import zipfile
        with zipfile.ZipFile(target) as archive:
            names = set(archive.namelist())
        self.assertIn("cerebellum_run-x.tar", names)
        self.assertIn("front.mp4", names)
        self.assertIn("frames/sample-1-0/sample.json", names)
        # 不把已有的普通下载 zip 再套一层
        self.assertNotIn("run-x.zip", names)

    def test_video_allowlist_and_invalid_task_id(self):
        # 只有 front/left/right.mp4 三个名字放行；越权名一律 404。
        self.assertEqual(
            recordings._recording_asset("/recordings/run-x/video/../../etc")[0],
            "error")
        self.assertEqual(
            recordings._recording_asset("/recordings/run-x/video/hack.mp4")[1][0],
            404)
        kind, value = recordings._recording_asset("/recordings/run-x/video/front.mp4")
        self.assertEqual(kind, "file")
        self.assertEqual(value[1], "video/mp4")
        # 非法 task_id 在任何资产分支前先 400（白名单前置，杜绝目录穿越）。
        kind, value = recordings._recording_asset("/recordings/../escape/manifest")
        self.assertEqual((kind, value[0]), ("error", 400))
        # 非 /recordings 路由 -> (None, None) 交还 handler 走下一条路由。
        self.assertEqual(recordings._recording_asset("/healthz"), (None, None))

    def test_judge_frame_allowlist(self):        # 判定帧回看面：文件名只认 seqNNNN_{front,left,right}.jpg 与
        # initial_front*.jpg；其余 404、非法 task_id 400、非本路由 (None, None)。
        run_dir = Path(recordings.RUNS_ROOT, "run-j")
        frames = run_dir / "judge_frames"
        frames.mkdir(parents=True, exist_ok=True)
        (frames / "seq0001_front.jpg").write_bytes(b"jpg")
        kind, value = recordings._judge_frame_asset("/runs/run-j/judge_frames/seq0001_front.jpg")
        self.assertEqual(kind, "file")
        self.assertEqual(value[0], str(frames / "seq0001_front.jpg"))
        # 完整判定 prompt（纯文本，常开落盘）：放行 + utf-8 文本类型。
        (frames / "seq0001_prompt.txt").write_text("判定目标……", encoding="utf-8")
        kind, value = recordings._judge_frame_asset("/runs/run-j/judge_frames/seq0001_prompt.txt")
        self.assertEqual(kind, "file")
        self.assertEqual(value[1], "text/plain; charset=utf-8")
        self.assertEqual(
            recordings._judge_frame_asset("/runs/run-j/judge_frames/evil.jpg")[1][0],
            404)
        self.assertEqual(
            recordings._judge_frame_asset("/runs/run-j/judge_frames/seq0002_left.jpg")[1][0],
            404)  # 白名单内名字但文件不存在 -> 404
        self.assertEqual(
            recordings._judge_frame_asset("/runs/bad..id/judge_frames/seq0001_front.jpg")[1][0],
            400)
        self.assertEqual(recordings._judge_frame_asset("/runs/run-j/logs"), (None, None))

    def test_audio_asset_allowlist(self):
        # 留存语音回看面：包内 audio/ 权威 → run 目录 audio/ 兜底 → 接管旧档
        # run 根平放量兜底。白名单外名字/穿越一律 404，不存在 404。
        base = "/recordings/run-au/audio"
        pkg_audio = Path(recordings.RECORDINGS_ROOT, "run-au", "audio")
        pkg_audio.mkdir(parents=True, exist_ok=True)
        (pkg_audio / "asr_1002500.wav").write_bytes(b"RIFF")
        kind, value = recordings._recording_asset(f"{base}/asr_1002500.wav")
        self.assertEqual((kind, value[1], value[2]),
                         ("file", "audio/wav", False))
        self.assertEqual(value[0], str(pkg_audio / "asr_1002500.wav"))
        # webm 媒体类型正确（浏览器 <audio> 直接可播）。
        (pkg_audio / "asr_1002600.webm").write_bytes(b"webm")
        kind, value = recordings._recording_asset(f"{base}/asr_1002600.webm")
        self.assertEqual((kind, value[1]), ("file", "audio/webm"))
        # run 目录兜底（未打包/包缺档的 run 同样可播）；接管旧档在 run 根。
        run_dir = Path(recordings.RUNS_ROOT, "run-legacy")
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "takeover_reason_1004000.wav").write_bytes(b"RIFF")
        kind, value = recordings._recording_asset(
            "/recordings/run-legacy/audio/takeover_reason_1004000.wav")
        self.assertEqual(kind, "file")
        self.assertEqual(value[0],
                         str(run_dir / "takeover_reason_1004000.wav"))
        # 白名单外/穿越/不存在：404；非法 task_id：400（先于一切路径拼接）。
        for path in (
            f"{base}/../asr_1002500.wav",
            f"{base}/asr_1002500.wav/extra",
            f"{base}/evil.exe",
            f"{base}/asr_9999999.wav",
        ):
            result = recordings._recording_asset(path)
            self.assertEqual((result[0], result[1][0]), ("error", 404), path)
        kind, value = recordings._recording_asset(
            "/recordings/bad..id/audio/asr_1.wav")
        self.assertEqual((kind, value[0]), ("error", 400))

    def test_judge_frame_seqs_scan(self):
        # 时间线 judge_frame 的 seq 材料：目录缺失 → None（未知→旧行为仅
        # judge 行挂名）；目录存在空 → 空集（开了落盘但没写图，不造死链）；
        # 有 seq 落盘 → 集合（initial_front / 越权文件名不算判定 seq）。
        self.assertIsNone(recordings._judge_frame_seqs("run-nope"))
        frames = Path(recordings.RUNS_ROOT, "run-s/judge_frames")
        frames.mkdir(parents=True)
        self.assertEqual(recordings._judge_frame_seqs("run-s"), set())
        for name in ("seq0001_front.jpg", "seq0007_left.jpg",
                     "seq0007_right.jpg", "initial_front.jpg"):
            (frames / name).write_bytes(b"jpg")
        self.assertEqual(recordings._judge_frame_seqs("run-s"), {1, 7})
        # prompt 文本未开图片判帧也常落——它不是 seqNNNN 原图链接的材料
        # （seq 集合只认图片，避免「只有 prompt 没有图」造死链）。
        (frames / "seq0009_prompt.txt").write_text("p", encoding="utf-8")
        self.assertEqual(recordings._judge_frame_seqs("run-s"), {1, 7})
        (frames / "seq0009_front.jpg").write_bytes(b"jpg")
        self.assertEqual(recordings._judge_frame_seqs("run-s"), {1, 7, 9})

    def test_sample_frame_asset_allowlist(self):
        # F6 帧级回放面：包内样本 JPEG/sample.json——目录名只认
        # sample-<ts>-<seq>，文件只认三路 camera_*.jpg 与 sample.json；
        # 路径穿越（多余段/..）在分段校验下一律 404，绝不触包外。
        pkg = Path(recordings.RECORDINGS_ROOT, "run-f6")
        sample = pkg / "frames" / "sample-1001000-000001"
        sample.mkdir(parents=True, exist_ok=True)
        for cam in ("front", "left", "right"):
            (sample / f"camera_{cam}.jpg").write_bytes(b"jpg")
        (sample / "sample.json").write_text("{}", encoding="utf-8")
        # 空包目录（无 frames）下这些请求不该把相对段拼出包外路径。
        base = "/recordings/run-f6/frame"
        for name, ctype in (
            ("camera_front.jpg", "image/jpeg"),
            ("camera_left.jpg", "image/jpeg"),
            ("camera_right.jpg", "image/jpeg"),
            ("sample.json", "application/json"),
        ):
            kind, value = recordings._recording_asset(
                f"{base}/sample-1001000-000001/{name}")
            self.assertEqual((kind, value[1], value[2]),
                             ("file", ctype, False), name)
        # 白名单外文件名 / 坏目录名 / 不存在的样本 / 多余路径段（穿越）。
        for path in (
            f"{base}/sample-1001000-000001/evil.jpg",
            f"{base}/sample-1001000-000001/../sample.json",
            f"{base}/not-a-sample/camera_front.jpg",
            f"{base}/sample-1002000-000002/camera_front.jpg",
            f"{base}/sample-1001000-000001/camera_front.jpg/extra",
        ):
            kind, value = recordings._recording_asset(path)
            self.assertEqual((kind, value[0]), ("error", 404), path)
        # 无 frames 的包：白名单内名字也诚实 404。
        Path(recordings.RECORDINGS_ROOT, "run-f6-bare").mkdir(
            parents=True, exist_ok=True)
        kind, value = recordings._recording_asset(
            "/recordings/run-f6-bare/frame/sample-1-1/sample.json")
        self.assertEqual((kind, value[0]), ("error", 404))


class RecordingTimelineThreeTrackTests(unittest.TestCase):
    """_recording_timeline 三轨道集成（v2）：run 目录 + 录制包夹具 → 契约 dict。

    组装规则本身由 tests/test_replay_timeline.py 护航；本类钉死 IO 侧三件事：
    1. run 目录权威 + 录制包补充的取数次序（takeover/vla 包内拷贝兜底）；
    2. 三轨道（instructions/actions/watchers）从四路日志 + mail 切片落成契约键；
    3. 视频对齐锚点（videos/video_t0_ms/samples）来自包内 manifest/state，
       无包时诚实为 {}/null/0。mail 切片按 task_id 过滤（outbox 字节切片混行）。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._runs = recordings.RUNS_ROOT
        self._recordings = recordings.RECORDINGS_ROOT
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")

    def tearDown(self):
        recordings.RUNS_ROOT = self._runs
        recordings.RECORDINGS_ROOT = self._recordings
        self.tmp.cleanup()

    def _write(self, *segments):
        """segments: (相对根, 文件名, 文本) 逐个落盘（目录自动创建）。"""
        for base, name, text in segments:
            target = Path(self.tmp.name) / base / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def test_three_tracks_filled_from_run_dir_and_package(self):
        task = "run-three"
        run_meta = json.dumps({
            "task_id": task, "started_at": 1000.0, "ended_at": 1100.0,
            "duration_s": 100.0, "instruction": "抓取香蕉 → 放入白筐",
            "instructions": ["抓取香蕉", "放入白筐"], "task": "水果分拣",
            "detail": "", "run_mode": "joint", "execution_scheme": "model",
        }, ensure_ascii=False)
        watcher_log = "\n".join([
            "not-json-at-all",  # 判定头 stdout 混杂行
            json.dumps({"phase": "watcher_judge", "seq": 1, "state": "ongoing",
                        "reason": "靠近香蕉", "step": 1,
                        "triggered_ts_unix_ms": 1001000, "infer_s": 1.8,
                        "finish": "stop", "snap_md5": "ab12cd34",
                        "output": {"named_objects_located": "香蕉、白筐",
                                   "current_held_object": "无",
                                   "outside_target_count": 0,
                                   "direct_placement_evidence": False}}),
            json.dumps({"phase": "watcher_candidate", "state": "complete",
                        "ts_unix_ms": 1002500, "count": 1, "need": 2}),
            json.dumps({"phase": "watcher_judge", "seq": 2, "state": "complete",
                        "reason": "已入筐", "step": 2,
                        "triggered_ts_unix_ms": 1008000,
                        # F4: snap 指纹——stop 行不带,供同 seq 继承断言。
                        "snap_ts": 1000.5}),
            json.dumps({"phase": "watcher_stop", "seq": 2, "state": "complete",
                        "count": 2, "need": 2, "reason": "已入筐",
                        "enforced": True,
                        "triggered_ts_unix_ms": 1008100}),
        ])
        takeover_log = "\n".join([
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 1003000,
                        "task_id": task, "event": "takeover_requested",
                        "session_id": "s1", "source": "web"}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 1003152,
                        "task_id": task, "event": "takeover_active",
                        "session_id": "s1", "source": "web",
                        "handoff_duration_ms": 15200.0}),
            # 高频 scrub 行（无 session_id）：归位到 s1 的包络区间。
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 1004000,
                        "task_id": task, "event": "takeover_replay_axis",
                        "source": "joystick", "axis": 0.4,
                        "direction": "backward", "cursor_index": 6.0,
                        "cursor_total": 48, "cursor_fraction": 0.125}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 1004300,
                        "task_id": task, "event": "takeover_replay_axis",
                        "direction": "forward", "cursor_index": 18.0,
                        "cursor_total": 48}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 1005000,
                        "task_id": task, "event": "takeover_replay_confirmed",
                        "session_id": "s1", "cursor_index": 18.0}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 1015000,
                        "task_id": task, "event": "takeover_resumed_model",
                        "session_id": "s1", "active_duration_ms": 11800.0}),
        ])
        # vla.log 落盘形状 = motion_loop.log 的 phase 键（唯一写入方，从不写
        # event）——夹具按真实形状造，防止把「读错键名」的死代码钉成绿灯。
        vla_log = "\n".join([
            json.dumps({"phase": "cycle_complete", "cycle": 1,
                        "budget": 50, "elapsed_s": 0.5}),
            json.dumps({"phase": "cycle_preempted", "cycle": 2}),  # 不计拍
            json.dumps({"phase": "cycle_complete", "cycle": 2,
                        "budget": 50, "elapsed_s": 0.6}),
            json.dumps({"phase": "cycle_complete", "final": True, "cycles": 2}),
        ])
        mail_log = "\n".join([
            # outbox 字节切片混行：其它 run 的邮件必须被 task_id 过滤掉。
            json.dumps({"event": "task_step", "task_id": "other-run",
                        "completed_step": 1, "ts_unix_ms": 1099000}),
            json.dumps({"event": "task_step", "task_id": task,
                        "completed_step": 1, "ts_unix_ms": 1007000,
                        "next_instruction": "放入白筐", "total": 2}),
            json.dumps({"event": "task_result", "task_id": task,
                        "ts_unix_ms": 1095000, "verdict": "complete",
                        "steps": [
                            {"id": 1, "instruction": "抓取香蕉",
                             "verdict": "complete", "elapsed_s": 6.5,
                             "corrections": 1},
                            {"id": 2, "instruction": "放入白筐",
                             "verdict": "complete", "elapsed_s": 93.0,
                             "corrections": 0}]}),
        ])
        manifest = json.dumps({
            "task_id": task, "status": "ready", "recording": True,
            "videos": {"front": {"url_name": "front.mp4", "frames": 415,
                                 "width": 1280, "height": 720, "fps": 5.0}},
        })
        state = json.dumps({"samples": [
            {"timestamp_unix_ms": 999000, "path": "frames/sample-a"},
            {"timestamp_unix_ms": 1000500, "path": "frames/sample-b"},
            {"timestamp_unix_ms": 1100200, "path": "frames/sample-c"},
        ]})
        self._write(
            (f"runs/{task}", "run.json", run_meta),
            (f"runs/{task}", "watcher.log", watcher_log),
            (f"runs/{task}", "takeover.jsonl", takeover_log),
            (f"runs/{task}", "vla.log", vla_log),
            (f"packages/{task}", "manifest.json", manifest),
            (f"packages/{task}", "state.json", state),
            (f"packages/{task}", "mail.jsonl", mail_log),
            # 判定帧落盘目录：seq0001/seq0002 两张前视图——stop/candidate 等
            # 判定相关相位的 judge_frame 链接按真实落盘 seq 集合挂。
            (f"runs/{task}/judge_frames", "seq0001_front.jpg", ""),
            (f"runs/{task}/judge_frames", "seq0002_front.jpg", ""),
        )

        timeline = recordings._recording_timeline(task)
        # 顶层契约键全量（v1 键不动，videos/video_t0_ms/samples 为 v2 加性，
        # voice/takeover_samples 为 F5 加性）。
        self.assertEqual(set(timeline), {"system0_id", "video_skip",
            # 2026-10-26 加性顶层键：时间对齐自检报告。
            "alignment",
            "task_id", "duration_s", "started_at_unix_ms", "ended_at_unix_ms",
            "instructions", "actions", "watchers", "videos", "video_t0_ms",
            "samples", "voice", "takeover_samples", "frame_samples",
            # 2026-11 加性：指令变更审计（请求/ACK/实测生效）与实测段。
            "instruction_changes", "instruction_effective",
            # F7 加性：运动波形轨（本夹具包内无 trajectory.jsonl → None）。
            "motion",
            # F10 加性：无动作空闲区间（无轨迹 → 空列表）。
            "idle_ranges",
            # F12 加性：Mails 轨道（本夹具包的 mail.jsonl 只带本 run 的件；
            # 无 run 自留信箱 → 只有 primary 投递事实）。
            "mails"})
        self.assertIsNone(timeline["motion"])
        # 带视频锚（t0=999000、415f@5fps → 可播到 1082000）：呈现终点取
        # 「画面播完处」与 run 记账终点(1100000)的早者——记账尾巴不摊薄轨道。
        self.assertEqual(timeline["duration_s"], 82.0)
        self.assertEqual(timeline["started_at_unix_ms"], 1000000)
        self.assertEqual(timeline["ended_at_unix_ms"], 1082000)

        # Instructions 轨道：步 1 恒从 run 起点（指令先于动作），步 2 起
        # judge 步边界（judge 优先于 task_step 邮件）；台账 verdict/corrections
        # 按 id 对齐；末步吃到呈现终点。
        self.assertEqual(
            [(i["text"], i["start_ms"], i["end_ms"], i["verdict"],
              i["corrections"]) for i in timeline["instructions"]],
            [("抓取香蕉", 1000000, 1008000, "complete", 1),
             ("放入白筐", 1008000, 1082000, "complete", 0)])

        # Actions 轨道（F8 三分段）：回放调整段（fork 聚合）+ 遥操投入起的
        # 人工段 + 首尾模型段补区间（cycles 只落首段），尾段同样收到呈现终点。
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in timeline["actions"]],
                         [("model", 1000000, 1003000),
                          ("replay", 1003000, 1005000),
                          ("manual", 1005000, 1015000),
                          ("model", 1015000, 1082000)])
        replay = timeline["actions"][1]
        self.assertEqual(replay["session_id"], "s1")
        self.assertEqual(replay["source"], "web")
        self.assertEqual(replay["fork"], {
            "at_ms": 1005000, "cursor_index": 18.0, "cursor_total": 48,
            "cursor_fraction": 0.375, "scrub_samples": 2,
            "directions": ["backward", "forward"]})
        manual = timeline["actions"][2]
        # 三分段人工段的 handoff_ms 恒 None（交权悬停已在前置回放调整段内
        # 呈现，该段 detail 仍含「交权 15.2s」）——错位挂到人工段会让前端
        # 连贯动作从遥操段头再切 handoff，占满时整段被吞（现场事故形态）。
        self.assertIsNone(manual["handoff_ms"])
        self.assertEqual(manual["active_at_ms"], 1003152)
        self.assertEqual(manual["result"], "takeover_resumed_model")
        self.assertIsNone(manual["fork"])  # fork 只挂回放调整段
        self.assertEqual(timeline["actions"][0]["cycles"], 2)
        self.assertIn("周期合计 2 拍", timeline["actions"][0]["detail"])
        self.assertIsNone(timeline["actions"][3]["cycles"])

        # Watchers 轨道：词表收录 + 接管点（本夹具的接管会话没带等效判定
        # → 合成一个 takeover 点插进受理时刻）+ 排序 + output/judge_frame 透传。
        self.assertEqual([w["phase"] for w in timeline["watchers"]],
                         ["watcher_judge", "watcher_candidate", "takeover",
                          "watcher_judge", "watcher_stop"])
        mark = timeline["watchers"][2]
        self.assertEqual((mark["at_ms"], mark["state"], mark["judge"]),
                         (1003000, "takeover", "human"))  # 受理时刻（无 pressed）
        self.assertIsNone(mark["reason"])     # 本次接管未输理由——点恒有、理由留空
        self.assertEqual(mark["video_binding"], "time")
        self.assertEqual(mark["video_frame"], 20)   # round((1003000-999000)×5/1000)
        first_judge = timeline["watchers"][0]
        self.assertEqual(first_judge["at_ms"], 1001000)
        self.assertEqual(first_judge["judge_frame"], "seq0001")
        self.assertEqual(first_judge["output"]["named_objects_located"],
                         "香蕉、白筐")
        self.assertEqual(first_judge["infer_s"], 1.8)
        stop = timeline["watchers"][4]
        self.assertEqual((stop["count"], stop["need"], stop["enforced"]),
                         (2, 2, True))
        # 帧绑定补位：stop 行裸奔（历史日志形态）→ 同 seq judge 行指纹继承，
        # 决定停机的确认票同样能绑帧（exact_ts；snap_ts=1000.5s 即 1000500ms）。
        # video_frame = mp4 帧号（像素单源：t0=999000、5fps → sample-b 的
        # 摆位槽 = round((1000500-999000)×5/1000) = 8，点击即 seek）。
        self.assertEqual(stop["video_binding"], "exact_ts")
        self.assertEqual(stop["video_frame"], 8)
        self.assertEqual(stop["snap_ts_unix_ms"], 1000500)
        # judge_frame 按真实落盘 seq 集合认：stop 行同判定的原图也挂得到。
        self.assertEqual(stop["judge_frame"], "seq0002")
        self.assertEqual(timeline["watchers"][3]["judge_frame"], "seq0002")
        # 无 seq 的候选行：原图覆盖不到（无 seqNNNN）；但判定时刻兜底档仍
        # 给帧——round((1002500-999000)×5/1000) = 18。
        self.assertIsNone(timeline["watchers"][1]["judge_frame"])
        self.assertEqual(timeline["watchers"][1]["video_binding"], "time")
        self.assertEqual(timeline["watchers"][1]["video_frame"], 18)
        # 时间对齐原则修订：time 档 skew = 事件时刻与最近录制样本 t_frame
        # 的真实距离（不再伪报 ≤半槽 的槽位量化差）。此处最近样本头戳
        # 1000500 距 1002500 达 2000ms，超出 1000ms 绑定上限 → None（未知）。
        self.assertIsNone(timeline["watchers"][1]["binding_skew_ms"])

        # 视频对齐锚点：manifest.videos 原样 + state.samples 首帧时间戳。
        self.assertEqual(timeline["videos"]["front"]["frames"], 415)
        self.assertEqual(timeline["video_t0_ms"], 999000)
        self.assertEqual(timeline["samples"], 3)

    def test_package_copy_fallback_and_missing_package(self):
        # run 目录缺 takeover.jsonl/vla.log 时用包内拷贝兜底；整包缺失时
        # 视频锚点诚实为 {}/null/0，actions 退化为单模型段。
        task = "run-fallback"
        run_meta = json.dumps({"task_id": task, "started_at": 2000.0,
                               "ended_at": 2010.0, "duration_s": 10.0,
                               "instruction": "单指令", "run_mode": "joint"})
        takeover_log = "\n".join([
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 2002000,
                        "task_id": task, "event": "takeover_requested",
                        "session_id": "s1", "source": "physical_button"}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 2005000,
                        "task_id": task, "event": "takeover_resumed_model",
                        "session_id": "s1", "active_duration_ms": 2800.0}),
        ])
        vla_log = json.dumps({"phase": "cycle_complete", "final": True,
                              "cycles": 7})
        self._write(
            (f"runs/{task}", "run.json", run_meta),
            (f"packages/{task}", "takeover.jsonl", takeover_log),
            (f"packages/{task}", "vla.log", vla_log + "\n"),
        )
        timeline = recordings._recording_timeline(task)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in timeline["actions"]],
                         [("model", 2000000, 2002000),
                          ("manual", 2002000, 2005000),
                          ("model", 2005000, 2010000)])
        self.assertEqual(timeline["actions"][1]["source"], "physical_button")
        # 只有 final 帧：合计条数 0、final cycles 7 → cycles 取 7、detail 兜底。
        self.assertEqual(timeline["actions"][0]["cycles"], 7)
        self.assertIn("周期合计 7 拍", timeline["actions"][0]["detail"])
        # 无包：视频锚点空形态；单块 instruction 覆盖整段、verdict 无台账为 null。
        self.assertEqual(timeline["videos"], {})
        self.assertIsNone(timeline["video_t0_ms"])
        self.assertEqual(timeline["samples"], 0)
        self.assertEqual(timeline["instructions"],
                         [{"index": 0, "text": "单指令", "start_ms": 2000000,
                           "end_ms": 2010000, "verdict": None,
                           "corrections": None}])

    def test_run_dir_wins_over_package_copy(self):
        # 权威次序：run 目录与录制包内同名文件**内容不同**时，必须读 run 目录
        # 侧（_read_jsonl_events 的候选次序 run → package；包内拷贝只是归档
        # 兜底）。两侧 final cycles 故意差出数量级：次序翻转会读到包侧的 99。
        task = "run-authority"
        self._write(
            (f"runs/{task}", "run.json", json.dumps({
                "task_id": task, "started_at": 3000.0, "ended_at": 3010.0,
                "instruction": "单指令", "run_mode": "joint"})),
            (f"runs/{task}", "vla.log",
             json.dumps({"phase": "cycle_complete", "final": True,
                         "cycles": 5}) + "\n"),
            (f"packages/{task}", "vla.log",
             json.dumps({"phase": "cycle_complete", "final": True,
                         "cycles": 99}) + "\n"),
        )
        timeline = recordings._recording_timeline(task)
        self.assertEqual(timeline["actions"][0]["cycles"], 5)
        self.assertIn("周期合计 5 拍", timeline["actions"][0]["detail"])

    def test_motion_track_from_package_trajectory(self):
        # F7 运动波形轨 IO 装载：包内 trajectory.jsonl（指令级轨迹，唯一权威——
        # run 目录无此档）+ takeover_trajectory state_sample 合并进 motion 轨。
        task = "run-motion"
        cmd_log = "\n".join([
            json.dumps({"event": "trajectory_dump", "point_count": 2}),
            json.dumps({"event": "point", "index": 0,
                        "timestamp_unix_ms": 3001000,
                        "left_pose": [0.1, 0.2, 0.3, 0, 0, 0, 1],
                        "right_pose": [0.4, 0.5, 0.6, 0, 0, 0, 1],
                        "left_gripper": 1.0, "right_gripper": 1.0}),
            json.dumps({"event": "point", "index": 1,
                        "timestamp_unix_ms": 3003000,
                        "left_pose": [0.11, 0.2, 0.3, 0, 0, 0, 1],
                        "right_pose": [0.41, 0.5, 0.6, 0, 0, 0, 1],
                        "left_gripper": 1.0, "right_gripper": 1.0}),
        ]) + "\n"
        takeover_traj = json.dumps({
            "event": "state_sample", "timestamp_unix_ms": 3002000,
            "session_id": "s1",
            "left": {"end_pose": [0.2, 0.2, 0.3], "gripper": 0.5},
            "right": {"end_pose": [0.5, 0.5, 0.6], "gripper": 0.5}}) + "\n"
        self._write(
            (f"runs/{task}", "run.json", json.dumps({
                "task_id": task, "started_at": 3000.0, "ended_at": 3005.0,
                "instruction": "单指令", "run_mode": "joint"})),
            (f"runs/{task}", "takeover_trajectory.jsonl", takeover_traj),
            (f"packages/{task}", "trajectory.jsonl", cmd_log),
        )
        timeline = recordings._recording_timeline(task)
        motion = timeline["motion"]
        self.assertIsNotNone(motion)
        self.assertEqual(motion["total"], 3)
        self.assertEqual([(p["at_ms"], p["src"]) for p in motion["points"]],
                         [(3001000, "model"), (3002000, "manual"),
                          (3003000, "model")])
        self.assertEqual(motion["points"][0]["left_xyz"], [0.1, 0.2, 0.3])
        self.assertEqual(motion["points"][1]["right_xyz"], [0.5, 0.5, 0.6])

    def test_motion_track_falls_back_to_measured_system0_trajectory(self):
        task = "run-measured-motion"
        measured = json.dumps({
            "index": 0, "timestamp_unix_ms": 3001000,
            "left_pose": [0.1, 0.2, 0.3, 0, 0, 0, 1],
            "right_pose": [0.4, 0.5, 0.6, 0, 0, 0, 1],
            "source": "system0_recording_state",
        }) + "\n"
        self._write(
            (f"runs/{task}", "run.json", json.dumps({
                "task_id": task, "started_at": 3000.0,
                "ended_at": 3005.0, "instruction": "单指令",
                "run_mode": "joint"})),
            (f"packages/{task}", "measured_trajectory.jsonl", measured),
        )
        timeline = recordings._recording_timeline(task)
        self.assertEqual(timeline["motion"]["total"], 1)
        self.assertEqual(timeline["motion"]["points"][0]["src"], "measured")


class RecordingTimelineF5ArchiveTests(unittest.TestCase):
    """F5 新档的 IO 侧装载：takeover_trajectory/asr_markers/asr_used 三档
    （run 目录权威 + 包内拷贝兜底）→ manual 段点级样本 + 语音轨。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._runs = recordings.RUNS_ROOT
        self._recordings = recordings.RECORDINGS_ROOT
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")

    def tearDown(self):
        recordings.RUNS_ROOT = self._runs
        recordings.RECORDINGS_ROOT = self._recordings
        self.tmp.cleanup()

    def _write(self, *segments):
        for base, name, text in segments:
            target = Path(self.tmp.name) / base / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    @staticmethod
    def _f5_logs(task):
        takeover = "\n".join([
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 4002000,
                        "task_id": task, "event": "takeover_requested",
                        "session_id": "s1", "source": "web",
                        "requested_at_unix_ms": 4001950}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 4005000,
                        "task_id": task, "event": "takeover_resumed_model",
                        "session_id": "s1"}),
        ])
        trajectory = "\n".join(
            json.dumps({"schema_version": 1, "event": "state_sample",
                        "timestamp_unix_ms": 4002100 + i, "session_id": "s1",
                        "robot_timestamp_unix_ms": 4002100 + i,
                        "left": {"end_pose": [i, 0.1, 0.2], "gripper": 0.5},
                        "right": {"end_pose": [i, 0.1, 0.2], "gripper": 0.5}})
            for i in range(4))
        markers = "\n".join([
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 4002200,
                        "task_id": task, "phase": "begin", "client_unix_ms":
                        4002190}),
            json.dumps({"schema_version": 1, "timestamp_unix_ms": 4002700,
                        "task_id": task, "phase": "end", "client_unix_ms":
                        4002695}),
        ])
        used = json.dumps({"schema_version": 1, "timestamp_unix_ms": 4002500,
                           "task_id": task, "path": "/asr", "audio_bytes": 2048,
                           "ok": True, "text": "抓左边那根", "language": "zh",
                           "error": None, "http_status": 200,
                           "duration_ms": 300}) + "\n"
        return takeover, trajectory, markers, used

    def test_f5_archives_loaded_from_run_dir(self):
        task = "run-f5"
        takeover, trajectory, markers, used = self._f5_logs(task)
        self._write(
            (f"runs/{task}", "run.json", json.dumps({
                "task_id": task, "started_at": 4000.0, "ended_at": 4010.0,
                "duration_s": 10.0, "instruction": "单指令",
                "run_mode": "joint"})),
            (f"runs/{task}", "takeover.jsonl", takeover + "\n"),
            (f"runs/{task}", "takeover_trajectory.jsonl", trajectory + "\n"),
            (f"runs/{task}", "asr_markers.jsonl", markers + "\n"),
            (f"runs/{task}", "asr_used.jsonl", used),
        )
        timeline = recordings._recording_timeline(task)
        # manual 段：点级样本 4 点直通 + 显式受理钟起点。
        manual = timeline["actions"][1]
        self.assertEqual(manual["scheme"], "manual")
        self.assertEqual(manual["start_ms"], 4001950)
        self.assertEqual(manual["sample_total"], 4)
        self.assertEqual([p["at_ms"] for p in manual["samples"]],
                         [4002100, 4002101, 4002102, 4002103])
        self.assertEqual(timeline["takeover_samples"], 4)
        # 语音轨：录音窗口 + 识别点。
        self.assertEqual([item["kind"] for item in timeline["voice"]],
                         ["window", "asr"])
        self.assertEqual(timeline["voice"][0], {
            "kind": "window", "start_ms": 4002200, "end_ms": 4002700})
        self.assertEqual(timeline["voice"][1]["text"], "抓左边那根")

    def test_f5_archives_fallback_to_package_copy(self):
        # run 目录三档缺失（收包后清理/跨机迁移）：包内拷贝兜底照常成轨。
        task = "run-f5-pkg"
        takeover, trajectory, markers, used = self._f5_logs(task)
        self._write(
            (f"runs/{task}", "run.json", json.dumps({
                "task_id": task, "started_at": 4000.0, "ended_at": 4010.0,
                "instruction": "单指令", "run_mode": "joint"})),
            (f"packages/{task}", "takeover.jsonl", takeover + "\n"),
            (f"packages/{task}", "takeover_trajectory.jsonl", trajectory + "\n"),
            (f"packages/{task}", "asr_markers.jsonl", markers + "\n"),
            (f"packages/{task}", "asr_used.jsonl", used),
        )
        timeline = recordings._recording_timeline(task)
        self.assertEqual(timeline["actions"][1]["sample_total"], 4)
        self.assertEqual(timeline["takeover_samples"], 4)
        self.assertEqual(len(timeline["voice"]), 2)

    def test_f5_missing_archives_yield_empty_f5_tracks(self):
        # 旧包（无三新档）+ 无接管：voice=[] / takeover_samples=0，契约键恒在。
        task = "run-f5-old"
        self._write(
            (f"runs/{task}", "run.json", json.dumps({
                "task_id": task, "started_at": 4000.0, "ended_at": 4010.0,
                "instruction": "单指令", "run_mode": "joint"})),
        )
        timeline = recordings._recording_timeline(task)
        self.assertEqual(timeline["voice"], [])
        self.assertEqual(timeline["takeover_samples"], 0)
        self.assertEqual([a["scheme"] for a in timeline["actions"]], ["model"])
        self.assertIsNone(timeline["actions"][0]["samples"])


class CopyTaskFramesTests(unittest.TestCase):
    """_copy_task_frames 的样本目录解析与时间窗过滤（run-647c749ea087 回归）。

    事故：motion StartReplay 回执的 storage_path 是 ReplayStore 的 root，样本
    实落 <root>/samples/。_recording_start 曾把 root 直接当样本目录，listdir
    零个 sample-* → 收割 0 帧 → 前端「录制视频未生成（无帧样本）」。钉死两层：
    sample_root 已是样本目录时直接命中；误传 root 时兜底 <root>/samples。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, sample_root):
        package = self.root / "pkg"
        package.mkdir(exist_ok=True)
        return {"package_dir": str(package), "sample_root": str(sample_root),
                "started_ms": 1000}

    def _make_sample(self, parent, name):
        sample = parent / name
        sample.mkdir(parents=True)
        (sample / "sample.json").write_text("{}", encoding="utf-8")
        return sample

    def test_sample_root_with_samples_directly(self):
        samples_dir = self.root / "replay" / "samples"
        self._make_sample(samples_dir, "sample-1500-000001")
        self._make_sample(samples_dir, "sample-9500-000099")  # 窗外 → 不拷
        copied = recordings._copy_task_frames(self._ctx(samples_dir), 2000)
        self.assertEqual([c["path"] for c in copied],
                         ["frames/sample-1500-000001"])
        self.assertTrue((self.root / "pkg" / "frames"
                         / "sample-1500-000001" / "sample.json").is_file())

    def test_root_without_samples_falls_back_to_nested(self):
        # 回归主用例：sample_root 误指 root（motion storage_path 契约），样本在
        # <root>/samples/ ——兜底必须找回，否则又一次 0 帧。
        samples_dir = self.root / "replay" / "samples"
        self._make_sample(samples_dir, "sample-1500-000001")
        copied = recordings._copy_task_frames(self._ctx(self.root / "replay"), 2000)
        self.assertEqual([c["path"] for c in copied],
                         ["frames/sample-1500-000001"])

    def test_missing_root_yields_empty(self):
        copied = recordings._copy_task_frames(
            self._ctx(self.root / "nowhere"), 2000)
        self.assertEqual(copied, [])

    def test_harvest_links_instead_of_copying(self):
        """同盘收割硬链接入包（2026-09-12 I/O 收敛）：同一个 inode，不是副本。

        旧行为 copytree 让每 run 多付 900MB 读 + 900MB 写；改成硬链接后包里的
        frames/ 与回放样本共 inode，_strip_encoded_camera_jpegs 删包里的名字只
        减一个链接数——样本本体必须完好。"""
        samples_dir = self.root / "replay" / "samples"
        sample = self._make_sample(samples_dir, "sample-1500-000001")
        jpeg = b"\xff\xd8linked\xff\xd9"
        (sample / "camera_front.jpg").write_bytes(jpeg)
        copied = recordings._copy_task_frames(self._ctx(samples_dir), 2000)
        target = self.root / "pkg" / copied[0]["path"] / "camera_front.jpg"
        source_stat = os.stat(sample / "camera_front.jpg")
        target_stat = os.stat(target)
        self.assertEqual(target_stat.st_ino, source_stat.st_ino)
        self.assertEqual(target_stat.st_nlink, 2)
        # 编码完成后删包内 JPEG：样本本体（以及它的字节）不受影响。
        os.remove(target)
        self.assertEqual((sample / "camera_front.jpg").read_bytes(), jpeg)


class SampleFrameMetaTests(unittest.TestCase):
    """F4 样本元数据增富：samples[] 附带三路相机头戳 + front 指纹——判定帧
    绑定材料。md5 口径必须与 watcher snap_md5 一致（对 b64 串做 md5），否则
    字节相同的帧也配不上。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_enriched_entry_carries_camera_stamps_and_md5(self):
        samples_dir = self.root / "replay" / "samples"
        sample = samples_dir / "sample-1500-000001"
        sample.mkdir(parents=True)
        jpeg = b"\xff\xd8fake-jpeg-bytes\xff\xd9"
        (sample / "camera_front.jpg").write_bytes(jpeg)
        (sample / "sample.json").write_text(json.dumps({
            "images": {
                "camera_front": {"timestamp_unix_ms": 1477},
                "camera_left": {"timestamp_unix_ms": 1472},
                "camera_right": {"timestamp_unix_ms": 1472},
            }}), encoding="utf-8")
        ctx = {"package_dir": str(self.root / "pkg"),
               "sample_root": str(samples_dir), "started_ms": 1000}
        (self.root / "pkg").mkdir()
        copied = recordings._copy_task_frames(ctx, 2000)
        entry = copied[0]
        self.assertEqual(entry["timestamp_unix_ms"], 1500)
        self.assertEqual(entry["front_ts_unix_ms"], 1477)
        self.assertEqual(entry["left_ts_unix_ms"], 1472)
        self.assertEqual(entry["right_ts_unix_ms"], 1472)
        # 与 watcher.py 的 snap_md5 同口径：md5(base64 ASCII)[:8]。
        expected = hashlib.md5(base64.b64encode(jpeg)).hexdigest()[:8]
        self.assertEqual(entry["front_md5"], expected)
        copied_target = self.root / "pkg" / entry["path"]
        self.assertTrue((copied_target / "camera_front.jpg").is_file())

    def test_stored_front_md5_is_reused_without_reading_the_jpeg(self):
        """采样当刻算好的 front_md5 直接采用：终局不再重读 520MB front JPEG。"""
        samples_dir = self.root / "replay" / "samples"
        sample = samples_dir / "sample-1500-000001"
        sample.mkdir(parents=True)
        (sample / "sample.json").write_text(json.dumps({
            "front_md5": "deadbeef",
            "images": {"camera_front": {"timestamp_unix_ms": 1477}},
        }), encoding="utf-8")
        ctx = {"package_dir": str(self.root / "pkg"),
               "sample_root": str(samples_dir), "started_ms": 1000}
        (self.root / "pkg").mkdir()
        entry = recordings._copy_task_frames(ctx, 2000)[0]
        self.assertEqual(entry["front_md5"], "deadbeef")
        self.assertFalse((self.root / "pkg" / entry["path"]
                          / "camera_front.jpg").exists())

    def test_broken_sample_json_degrades_to_dir_timestamp_only(self):
        samples_dir = self.root / "replay" / "samples"
        sample = samples_dir / "sample-1500-000001"
        sample.mkdir(parents=True)
        (sample / "sample.json").write_text("not-json{", encoding="utf-8")
        ctx = {"package_dir": str(self.root / "pkg"),
               "sample_root": str(samples_dir), "started_ms": 1000}
        (self.root / "pkg").mkdir()
        entry = recordings._copy_task_frames(ctx, 2000)[0]
        self.assertEqual(entry["timestamp_unix_ms"], 1500)
        self.assertNotIn("front_ts_unix_ms", entry)
        self.assertNotIn("front_md5", entry)


class StripCameraJpegsTests(unittest.TestCase):
    """像素单源化：只有 ``id:<frame_id>`` 的逐样本编码身份才删 JPEG。
    timestamp 键只是旧近邻索引；同毫秒两帧必须靠 frame_id 区分。"""

    SAMPLES = ("sample-1000-000001", "sample-1033-000002")
    STAMPS = {
        "sample-1000-000001": {"front": 990, "left": 985, "right": 980},
        "sample-1033-000002": {"front": 1023, "left": 1018, "right": 1013},
    }
    FRAME_IDS = {
        "sample-1000-000001": {"front": "front-990", "left": "left-985",
                               "right": "right-980"},
        "sample-1033-000002": {"front": "front-1023", "left": "left-1018",
                               "right": "right-1013"},
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_package(self, metadata_for=None):
        metadata_for = metadata_for or {}
        for name in self.SAMPLES:
            sample = self.pkg / "frames" / name
            sample.mkdir(parents=True, exist_ok=True)
            for cam in ("front", "left", "right"):
                (sample / f"camera_{cam}.jpg").write_bytes(b"jpg")
            payload = metadata_for.get(name)
            if payload is None:
                payload = {"images": {
                    f"camera_{cam}": {
                        "timestamp_unix_ms": self.STAMPS[name][cam],
                        "frame_id": self.FRAME_IDS[name][cam],
                    }
                    for cam in ("front", "left", "right")
                }}
            (sample / "sample.json").write_text(
                payload if isinstance(payload, str) else json.dumps(payload),
                encoding="utf-8")

    def _video(self, source_frames, frames=2):
        return {"url_name": "camera.mp4", "frames": frames, "fps": 10.0,
                "width": 1280, "height": 720, "t0_unix_ms": 1000,
                "placement": "index", "source_frames": source_frames}

    def _all_videos(self):
        videos = {}
        for cam in ("front", "left", "right"):
            source_frames = {}
            for index, name in enumerate(self.SAMPLES):
                # 真实编码账：timestamp 键（旧消费者）+ id: 身份键（删除铁证）。
                source_frames[str(self.STAMPS[name][cam])] = index
                source_frames["id:" + self.FRAME_IDS[name][cam]] = index
            videos[cam] = self._video(source_frames)
        return videos

    def _assert_cam_files(self, name, keep_front, keep_left, keep_right):
        sample = self.pkg / "frames" / name
        self.assertEqual((sample / "camera_front.jpg").exists(), keep_front)
        self.assertEqual((sample / "camera_left.jpg").exists(), keep_left)
        self.assertEqual((sample / "camera_right.jpg").exists(), keep_right)
        self.assertTrue((sample / "sample.json").is_file())  # 元数据不动

    def test_all_cameras_encoded_strips_all_jpegs(self):
        self._make_package()
        recordings._strip_encoded_camera_jpegs(str(self.pkg), self._all_videos())
        for name in self.SAMPLES:
            self._assert_cam_files(name, False, False, False)

    def test_failed_camera_keeps_its_jpegs(self):
        # 宁可重复也不丢图：缺少/零帧的路保留样本 JPEG 兜底。
        self._make_package()
        videos = self._all_videos()
        videos["left"] = self._video({
            "id:" + self.FRAME_IDS[name]["left"]: i
            for i, name in enumerate(self.SAMPLES)}, frames=0)
        del videos["right"]
        recordings._strip_encoded_camera_jpegs(str(self.pkg), videos)
        for name in self.SAMPLES:
            self._assert_cam_files(name, False, True, True)

    def test_no_videos_or_no_frames_dir_is_noop(self):
        self._make_package()
        recordings._strip_encoded_camera_jpegs(str(self.pkg), {})
        self._assert_cam_files("sample-1000-000001", True, True, True)
        recordings._strip_encoded_camera_jpegs(
            str(self.pkg / "nowhere"), {"front": {"frames": 1}})

    def test_clip_omitted_source_frame_keeps_only_that_jpeg(self):
        # e72307eec6f4 cycle18：resume 后被消费的 right 源帧 1013 其采样时刻
        # 落在视频窗口内，但该源帧没有对应视频像素（只有 980 编码了）。
        self._make_package()
        videos = self._all_videos()
        videos["right"] = self._video({"id:right-980": 0})
        recordings._strip_encoded_camera_jpegs(str(self.pkg), videos)
        self._assert_cam_files("sample-1000-000001", False, False, False)
        self._assert_cam_files("sample-1033-000002", False, False, True)
        # 非编码源图留在包里，现有 ZIP 下载件必须照常带上它。
        target = self.pkg / "download.zip"
        recordings._build_package_zip(str(self.pkg), str(target),
                                      include_all=True)
        import zipfile
        with zipfile.ZipFile(target) as archive:
            names = set(archive.namelist())
        self.assertIn("frames/sample-1033-000002/camera_right.jpg", names)
        self.assertNotIn("frames/sample-1033-000002/camera_front.jpg", names)

    def test_same_timestamp_distinct_frame_ids_only_encoded_one_stripped(self):
        # VFR 故障实测：两帧可共享同一毫秒。旧 timestamp 键 990 同时指向
        # 编码帧 0，但 sample2 的相机身份 front-1023 没编码——它的 JPEG 必留。
        self._make_package()
        sample = self.pkg / "frames" / "sample-1033-000002"
        payload = {"images": {
            "camera_front": {"timestamp_unix_ms": 990,
                             "frame_id": "front-1023"},
            "camera_left": {"timestamp_unix_ms": self.STAMPS[
                "sample-1033-000002"]["left"],
                "frame_id": "left-1018"},
            "camera_right": {"timestamp_unix_ms": self.STAMPS[
                "sample-1033-000002"]["right"],
                "frame_id": "right-1013"},
        }}
        (sample / "sample.json").write_text(json.dumps(payload), encoding="utf-8")
        videos = self._all_videos()
        # 只有 front-990 真正编码；timestamp 990 的老键仍在，但不得删第二帧。
        videos["front"] = self._video({"id:front-990": 0, "990": 0})
        recordings._strip_encoded_camera_jpegs(str(self.pkg), videos)
        self._assert_cam_files("sample-1000-000001", False, False, False)
        self._assert_cam_files("sample-1033-000002", True, False, False)

    def test_legacy_timestamp_only_mapping_keeps_all_jpegs(self):
        self._make_package()
        videos = self._all_videos()
        for cam in videos:
            videos[cam]["source_frames"] = {
                str(self.STAMPS[name][cam]): i
                for i, name in enumerate(self.SAMPLES)
            }
        recordings._strip_encoded_camera_jpegs(str(self.pkg), videos)
        for name in self.SAMPLES:
            self._assert_cam_files(name, True, True, True)

    def test_malformed_sample_metadata_keeps_all_jpegs(self):
        self._make_package({"sample-1033-000002": "not-json{"})
        recordings._strip_encoded_camera_jpegs(str(self.pkg), self._all_videos())
        self._assert_cam_files("sample-1000-000001", False, False, False)
        self._assert_cam_files("sample-1033-000002", True, True, True)

    def test_missing_or_malformed_frame_id_keeps_jpegs(self):
        self._make_package({
            "sample-1000-000001": {},
            "sample-1033-000002": {"images": {
                "camera_front": {"timestamp_unix_ms": 1023},  # 缺 frame_id
                "camera_left": {"timestamp_unix_ms": 1018, "frame_id": "  "},
                "camera_right": {"timestamp_unix_ms": 1013,
                                 "frame_id": "right-1013"},
            }},
        })
        recordings._strip_encoded_camera_jpegs(str(self.pkg), self._all_videos())
        self._assert_cam_files("sample-1000-000001", True, True, True)
        self._assert_cam_files("sample-1033-000002", True, True, False)

    def test_invalid_frame_index_is_not_proof(self):
        self._make_package()
        videos = self._all_videos()
        videos["front"]["source_frames"] = {
            "id:front-990": 2, "id:front-1023": 2}  # 越界
        videos["left"]["source_frames"] = {
            "id:left-985": "0", "id:left-1018": "1"}  # 非整数
        recordings._strip_encoded_camera_jpegs(str(self.pkg), videos)
        for name in self.SAMPLES:
            self._assert_cam_files(name, True, True, False)

    def test_nonfinite_timestamps_do_not_crash_identity_deletion(self):
        # strip 只认 frame_id；NaN/Inf 时间戳（坏包）既不崩也不影响身份证明。
        self._make_package()
        sample = self.pkg / "frames" / "sample-1033-000002"
        payload = {"images": {
            "camera_front": {"timestamp_unix_ms": float("inf"),
                             "frame_id": "front-1023"},
            "camera_left": {"timestamp_unix_ms": float("nan"),
                            "frame_id": "left-1018"},
            "camera_right": {"timestamp_unix_ms": float("-inf"),
                             "frame_id": "right-1013"},
        }}
        (sample / "sample.json").write_text(json.dumps(payload), encoding="utf-8")
        recordings._strip_encoded_camera_jpegs(str(self.pkg), self._all_videos())
        for name in self.SAMPLES:
            self._assert_cam_files(name, False, False, False)


class _Pb:
    """pb 响应替身：recordings 侧只按属性读字段。"""

    def __init__(self, **fields):
        for key, value in fields.items():
            setattr(self, key, value)


class _FakeMotionStub:
    """厂商 bag 管理面的 motion stub 替身（录制生命周期 + 管理四件套）。"""

    def __init__(self):
        self.checks = []
        self.uploads = []
        self.deletes = []
        self.check_response = _Pb(ok=True, complete=True,
                                  missing_topics=[], error="")
        self.list_response = _Pb(ok=True, bags=["cerebellum_run-t"])
        self.upload_response = _Pb(ok=True, failed_bags=[], error="")
        self.delete_response = _Pb(ok=True, error="")
        self.raise_on = set()
        self.stop_records = 0
        self.stop_replays = 0
        self.start_replays = 0
        # 回放会话归属仿真（对齐 motion ReplayStore 的 owner 语义）：非空 =
        # 该 run 独占中，匿名写/非持有者 stop 一律 denied、对方分毫不动。
        self.replay_owner = ""
        self.replay_running = False
        self.replay_window_s = 30.0
        self.replay_sample_hz = 5.0

    def _maybe_raise(self, name):
        if name in self.raise_on:
            raise RuntimeError(f"{name} unreachable")

    # 生命周期（_recording_freeze / _recording_finish 收割链路）：调用计数供
    # 冻结路径断言「冻结停过、finish 不重复停」。
    def StartRecord(self, req, timeout=None):
        self._maybe_raise("start_record")
        return _Pb(ok=True, bag_name=req.bag_name,
                   recording_token=f"tok-{req.bag_name}",
                   record_failed_topics=[], recorder_error="",
                   status=_Pb(record_backend="fake", bag_process_mode=0))

    def StopRecord(self, req, timeout=None):
        self._maybe_raise("stop_record")
        self.stop_records += 1
        return _Pb(ok=True, bag_name="cerebellum_run-t",
                   compression_observed=True, record_failed_topics=[],
                   recorder_error="",
                   status=_Pb(status_name="IDLE"))

    def StopReplay(self, req, timeout=None):
        self._maybe_raise("stop_replay")
        self.stop_replays += 1
        owner = getattr(req, "owner", "") or ""
        if self.replay_owner and owner != self.replay_owner:
            # 会话归别人：采样/窗口/缓冲分毫不动，denied 原样打回。
            return _Pb(running=self.replay_running, sample_count=12,
                       buffered_s=0.0, earliest_timestamp_unix_ms=0,
                       latest_timestamp_unix_ms=995000,
                       storage_path="/replay",
                       owner=self.replay_owner, denied=True)
        self.replay_running = False
        self.replay_owner = ""  # 持有者 stop = 交还会话
        return _Pb(running=False, sample_count=12, buffered_s=0.0,
                   earliest_timestamp_unix_ms=0,
                   latest_timestamp_unix_ms=995000,
                   storage_path="/replay", owner="", denied=False)

    def StartReplay(self, req, timeout=None):
        self.start_replays += 1
        owner = getattr(req, "owner", "") or ""
        if not owner and self.replay_owner:
            return _Pb(running=self.replay_running,
                       window_s=self.replay_window_s,
                       sample_hz=self.replay_sample_hz, storage_path="",
                       already_running=self.replay_running,
                       owner=self.replay_owner, denied=True)
        if owner:
            self.replay_owner = owner  # 声明归属的 start 永远接管
        if req.window_s:
            self.replay_window_s = req.window_s
        if req.sample_hz:
            self.replay_sample_hz = req.sample_hz
        was_running = self.replay_running
        self.replay_running = True
        return _Pb(running=True, window_s=self.replay_window_s,
                   sample_hz=self.replay_sample_hz, storage_path="",
                   already_running=was_running,
                   owner=self.replay_owner, denied=False)

    # 管理面
    def CheckRecordBag(self, req, timeout=None):
        self._maybe_raise("check")
        self.checks.append(req.bag_name)
        return self.check_response

    def ListRecordBags(self, req, timeout=None):
        self._maybe_raise("list")
        return self.list_response

    def UploadRecordBags(self, req, timeout=None):
        self._maybe_raise("upload")
        self.uploads.append(req)
        return self.upload_response

    def DeleteRecordBags(self, req, timeout=None):
        self._maybe_raise("delete")
        self.deletes.append(req)
        return self.delete_response


class VendorBagEndpointTests(unittest.TestCase):
    """平台厂商 bag 管理端点（透传 motion、锚定本 run manifest 的 bag）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._recordings = recordings.RECORDINGS_ROOT
        self._stub = recordings._stub
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        self.stub = _FakeMotionStub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        self.pkg = Path(recordings.RECORDINGS_ROOT) / "run-t"
        self.pkg.mkdir(parents=True)
        (self.pkg / "manifest.json").write_text(json.dumps({
            "task_id": "run-t", "status": "ready", "record_video": True,
            "vendor_record": {"ok": True, "bag_name": "cerebellum_run-t"},
            "vendor_stop": {"ok": True, "bag_name": "cerebellum_run-t"},
        }), encoding="utf-8")

    def tearDown(self):
        recordings.RECORDINGS_ROOT = self._recordings
        recordings._stub = self._stub
        self.tmp.cleanup()

    def test_route_parser(self):
        self.assertEqual(
            recordings.recording_vendor_bag_route("/recordings/run-t/vendor_bag"),
            ("run-t", ""))
        # upload/delete 端点已随自研上传通道上线而移除（2026-09-16）：
        # 厂商 UploadRecordBags 只认它自己录的 bag，我们的标准 tar 点名上传
        # 直接 failed_bags——路由不再解析这两个 op。
        self.assertEqual(
            recordings.recording_vendor_bag_route("/recordings/run-t/vendor_bag/upload"),
            (None, None))
        self.assertEqual(
            recordings.recording_vendor_bag_route("/recordings/run-t/vendor_bag/delete"),
            (None, None))
        self.assertEqual(
            recordings.recording_vendor_bag_route("/recordings/run-t/manifest"),
            (None, None))
        self.assertEqual(
            recordings.recording_vendor_bag_route("/recordings/run-t/vendor_bag/hack"),
            (None, None))

    def test_check_returns_integrity_and_queue(self):
        code, payload = recordings._vendor_bag_check_payload("run-t")
        self.assertEqual(code, 200)
        self.assertEqual(payload["bag_name"], "cerebellum_run-t")
        self.assertTrue(payload["in_queue"])
        self.assertTrue(payload["complete"])
        self.assertEqual(payload["missing_topics"], [])
        self.assertIn("cerebellum_run-t", payload["queue"])
        self.assertEqual(self.stub.checks, ["cerebellum_run-t"])

    def test_check_surfaces_missing_topics(self):
        self.stub.check_response = _Pb(
            ok=True, complete=False, missing_topics=["/camera1"], error="")
        code, payload = recordings._vendor_bag_check_payload("run-t")
        self.assertEqual(code, 200)
        self.assertFalse(payload["complete"])
        self.assertEqual(payload["missing_topics"], ["/camera1"])

    def test_check_deleted_bag_reports_not_in_queue(self):
        # 厂商 quirk（真机实测）：已删 bag 的 check 也 res=True，只凭
        # error 非空识别「不在队列」——in_queue 必须 False 而非跟随 res。
        self.stub.check_response = _Pb(
            ok=True, complete=False, missing_topics=[],
            error="tar file not found: /var/lib/robot/recordings/x.tar")
        code, payload = recordings._vendor_bag_check_payload("run-t")
        self.assertEqual(code, 200)
        self.assertFalse(payload["in_queue"])
        self.assertFalse(payload["complete"])
        self.assertIn("not found", payload["check_error"])

    def test_check_404_without_manifest_or_bag(self):
        code, _ = recordings._vendor_bag_check_payload("run-absent")
        self.assertEqual(code, 404)
        (self.pkg / "manifest.json").write_text(json.dumps({
            "task_id": "run-t", "status": "ready", "record_video": False}),
            encoding="utf-8")
        code, payload = recordings._vendor_bag_check_payload("run-t")
        self.assertEqual(code, 404)
        self.assertIn("没有厂商 bag", payload["error"])

    def test_check_502_when_motion_unreachable(self):
        self.stub.raise_on.add("check")
        code, payload = recordings._vendor_bag_check_payload("run-t")
        self.assertEqual(code, 502)
        self.assertIn("unreachable", payload["error"])

    # 厂商 upload/delete payload 已随自研上传通道上线而移除（2026-09-16），
    # 对应用例一并下线；厂商 bag 只保留只读完整性对账（GET vendor_bag）。


def _stub_encoder(test):
    """编码成功路径不依赖宿主有没有 cv2（镜像带 opencv，开发机常没有）。

    只测状态机/对账的用例用它把编码桩成成功；编码失败本身另有专门用例。"""
    real_encode = recordings._encode_videos_in_subprocess
    recordings._encode_videos_in_subprocess = (
        lambda *a, **k: ({"front": {"frames": 1, "fps": 10.0}}, None, None))
    test.addCleanup(
        setattr, recordings, "_encode_videos_in_subprocess", real_encode)


class FinishVendorBagCheckTests(unittest.TestCase):
    """收割链路的厂商 bag 对账：manifest.vendor_bag 形状 + 异常降级。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        roots = {}
        for name in ("RECORDINGS_ROOT", "RUNS_ROOT", "MAIL_OUTBOX"):
            roots[name] = getattr(recordings, name)
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.MAIL_OUTBOX = str(Path(self.tmp.name) / "mail.jsonl")
        self._roots = roots
        self._stub = recordings._stub
        self.stub = _FakeMotionStub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        self.pkg = Path(recordings.RECORDINGS_ROOT) / "run-t"
        self.pkg.mkdir(parents=True)
        self.run_dir = Path(recordings.RUNS_ROOT) / "run-t"
        self.run_dir.mkdir(parents=True)
        Path(recordings.MAIL_OUTBOX).write_text("", encoding="utf-8")
        _stub_encoder(self)

    def tearDown(self):
        for name, value in self._roots.items():
            setattr(recordings, name, value)
        recordings._stub = self._stub
        self.tmp.cleanup()

    def _ctx(self):
        return {
            "task_id": "run-t", "instruction": "抓取", "task": "", "detail": "",
            "cycles": 1, "record_video": True, "record_vendor": True,
            "package_dir": str(self.pkg), "started_ms": 1000, "mail_start": 0,
            "bag_name": "cerebellum_run-t",
            "recording_token": "tok", "sample_root": str(self.pkg / "none"),
            "vendor_record": {"ok": True, "bag_name": "cerebellum_run-t"},
            "replay_start": {"running": True},
        }

    def test_manifest_carries_vendor_bag_block(self):
        manifest = recordings._recording_finish(
            self._ctx(), str(self.pkg / "vla.log"), str(self.pkg / "w.log"),
            str(self.pkg / "exit.json"), 0, lambda task_id: {})
        bag = manifest["vendor_bag"]
        self.assertEqual(bag["bag_name"], "cerebellum_run-t")
        self.assertTrue(bag["checked"])
        self.assertTrue(bag["in_queue"])
        self.assertTrue(bag["complete"])
        self.assertEqual(self.stub.checks, ["cerebellum_run-t"])

    def test_check_failure_degrades_to_check_error(self):
        self.stub.raise_on.add("check")
        manifest = recordings._recording_finish(
            self._ctx(), str(self.pkg / "vla.log"), str(self.pkg / "w.log"),
            str(self.pkg / "exit.json"), 0, lambda task_id: {})
        bag = manifest["vendor_bag"]
        self.assertFalse(bag["checked"])
        self.assertIn("unreachable", bag["check_error"])
        # 校验失败不是收割错误——包状态仍 ready。
        self.assertEqual(manifest["status"], "ready")
        self.assertEqual(manifest["errors"], [])

    def test_manifest_carries_package_bytes(self):
        # 任务历史直接读落盘包大小。下载 ZIP 在请求时才构建。
        manifest = recordings._recording_finish(
            self._ctx(), str(self.pkg / "vla.log"), str(self.pkg / "w.log"),
            str(self.pkg / "exit.json"), 0, lambda task_id: {})
        value = manifest.get("package_bytes")
        self.assertIsInstance(value, int)
        self.assertGreater(value, 0)
        # 落盘持久化——/tasks 列表读的是盘上 manifest，不是内存返回值。
        on_disk = json.loads(
            (self.pkg / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk.get("package_bytes"), value)
        self.assertFalse(list(self.pkg.glob("*.zip")))
        walked = sum(p.stat().st_size for p in self.pkg.rglob("*")
                     if p.is_file())
        self.assertLessEqual(value, walked)
        self.assertLess(walked - value, 1024)


class RecordingFreezeTests(unittest.TestCase):
    """_recording_freeze（replay-alignment-audit.md 症状 5 修复）。

    判定生效（loop 进程退出）即停：StopReplay 同步掐断采样尾巴；StopRecord
    后台线程停厂商 bag（压缩等待不阻塞收割链）。幂等哨兵 freeze_ms；任何
    失败只记 freeze_errors 绝不上抛——冻结失败时 finish 的原路径兜底。"""

    def setUp(self):
        self._stub = recordings._stub
        self.stub = _FakeMotionStub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)

    def tearDown(self):
        recordings._stub = self._stub

    def _ctx(self, **extra):
        ctx = {"task_id": "run-t"}
        ctx.update(extra)
        return ctx

    def test_freeze_stops_replay_sync_and_is_idempotent(self):
        ctx = self._ctx(record_video=True, replay_start={"running": True})
        first = recordings._recording_freeze(ctx)
        self.assertEqual(self.stub.stop_replays, 0)
        self.assertEqual(ctx["replay_freeze"]["stopped_at_unix_ms"], first)
        self.assertNotIn("latest_timestamp_unix_ms", ctx["replay_freeze"])
        # 幂等：收割链/finish 的重复触发不得二次 StopReplay（采样早已停，
        # 二次调用只会拖慢收割）。
        self.assertEqual(recordings._recording_freeze(ctx), first)
        self.assertEqual(self.stub.stop_replays, 0)

    def test_freeze_stops_vendor_record_in_background_thread(self):
        ctx = self._ctx(record_video=True, recording_token="tok")
        recordings._recording_freeze(ctx)
        thread = ctx["_vendor_stop_thread"]
        self.assertTrue(thread.name.startswith("record-stop-run-t"))
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.stub.stop_records, 1)
        self.assertEqual(ctx["vendor_stop"]["bag_name"], "cerebellum_run-t")
        self.assertNotIn("freeze_errors", ctx)

    def test_freeze_failures_recorded_not_raised(self):
        ctx = self._ctx(record_video=True, platform_trajectory_id="capture-test")
        with mock.patch.object(recordings.trajectory_replay, "finish", side_effect=RuntimeError("sampler blocked")):
            ms = recordings._recording_freeze(ctx)
        self.assertIsNotNone(ms)
        self.assertTrue(any("sampler blocked" in e for e in ctx["freeze_errors"]))
        # 厂商停止线程内的异常写 ctx["vendor_stop_error"]（不落局部 errors：
        # freeze 主线程对该列表的合并在真实 StopRecord 的秒级压缩等待下早已
        # 跑完，append 只会落孤儿——对抗评审修复），finish join 后收口。
        self.stub.raise_on.add("stop_record")
        ctx2 = self._ctx(record_video=True, recording_token="tok")
        recordings._recording_freeze(ctx2)
        ctx2["_vendor_stop_thread"].join(timeout=2.0)
        self.assertIn("vendor record stop", ctx2["vendor_stop_error"])
        # 线程错误不混进 freeze_errors（那是 freeze 主线程同步段的清单）。
        self.assertTrue(all("vendor record stop" not in e
                            for e in ctx2.get("freeze_errors", [])))
        self.assertNotIn("vendor_stop", ctx2)

    def test_freeze_without_recording_touches_nothing(self):
        # 不录制不回放的 run：冻结只盖时间戳哨兵，不碰 motion。
        ctx = self._ctx()
        self.assertIsNotNone(recordings._recording_freeze(ctx))
        self.assertEqual((self.stub.stop_replays, self.stub.stop_records),
                         (0, 0))
        self.assertNotIn("_vendor_stop_thread", ctx)


class FinishFreezeAccountingTests(unittest.TestCase):
    """冻结后的 _recording_finish 记账：ended_ms 取冻结时刻、不重复停厂商、
    state.json/manifest 落冻结块。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        roots = {}
        for name in ("RECORDINGS_ROOT", "RUNS_ROOT", "MAIL_OUTBOX"):
            roots[name] = getattr(recordings, name)
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.MAIL_OUTBOX = str(Path(self.tmp.name) / "mail.jsonl")
        self._roots = roots
        self._stub = recordings._stub
        self.stub = _FakeMotionStub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        self.pkg = Path(recordings.RECORDINGS_ROOT) / "run-t"
        self.pkg.mkdir(parents=True)
        self.run_dir = Path(recordings.RUNS_ROOT) / "run-t"
        self.run_dir.mkdir(parents=True)
        Path(recordings.MAIL_OUTBOX).write_text("", encoding="utf-8")
        _stub_encoder(self)

    def tearDown(self):
        for name, value in self._roots.items():
            setattr(recordings, name, value)
        recordings._stub = self._stub
        self.tmp.cleanup()

    def _ctx(self):
        return {
            "task_id": "run-t", "instruction": "抓取", "task": "", "detail": "",
            "cycles": 1, "record_video": True, "record_vendor": True,
            "package_dir": str(self.pkg), "started_ms": 1000, "mail_start": 0,
            "bag_name": "cerebellum_run-t",
            "recording_token": "tok", "sample_root": str(self.pkg / "none"),
            "vendor_record": {"ok": True, "bag_name": "cerebellum_run-t"},
            "replay_start": {"running": True},
        }

    def _finish(self, ctx):
        return recordings._recording_finish(
            ctx, str(self.pkg / "vla.log"), str(self.pkg / "w.log"),
            str(self.pkg / "exit.json"), 0, lambda task_id: {})

    def test_finish_joins_freeze_thread_and_uses_freeze_ms(self):
        ctx = self._ctx()
        freeze_ms = recordings._recording_freeze(ctx)
        manifest = self._finish(ctx)
        # ended = 冻结时刻（判定生效），不再被尾巴最后一帧（995000 之后收割
        # 链的秒级动作）覆盖——症状 5 的记账面。
        self.assertEqual(manifest["ended_at_unix_ms"], freeze_ms)
        self.assertEqual(manifest["replay"]["freeze"]["stopped_at_unix_ms"],
                         freeze_ms)
        # 厂商 bag 只由冻结线程停一次；finish 不再同步 StopRecord。
        self.assertEqual(self.stub.stop_records, 1)
        # StopReplay 两次：冻结 1 + finish 幂等取状态 1。
        self.assertEqual(self.stub.stop_replays, 0)
        self.assertEqual(manifest["status"], "ready")
        state = json.loads((self.pkg / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["freeze_ms"], freeze_ms)
        self.assertIn("replay_freeze", state)
        self.assertNotIn("_vendor_stop_thread", ctx)  # join 后弹出

    def test_finish_without_freeze_keeps_inline_stop_path(self):
        # 发射失败回滚路径（无冻结）：原同步 StopRecord 兜底仍在，ended 取
        # 墙钟（> started_ms 即可），manifest 无 freeze 块（旧形状可分辨）。
        ctx = self._ctx()
        manifest = self._finish(ctx)
        self.assertEqual(self.stub.stop_records, 1)
        self.assertGreater(manifest["ended_at_unix_ms"], 1000)
        self.assertNotIn("freeze", manifest["replay"])
        state = json.loads((self.pkg / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("freeze_ms", state)

    def test_background_vendor_stop_failure_reaches_manifest(self):
        # 对抗评审修复的记账面：冻结线程 StopRecord 失败写 ctx
        # ["vendor_stop_error"]（此刻 freeze 的局部 errors 合并早已跑完），
        # finish join 后必须把它收进 stop_errors——manifest status=error、
        # errors 可见，而不是无声丢失（包看似 ready，厂商 bag 其实没停）。
        ctx = self._ctx()
        recordings._recording_freeze(ctx)
        # 直接模拟「线程在 freeze 返回后才失败」的最坏时序（freeze 的局部
        # errors 合并此刻早已跑完，这是旧实现丢失该错误的窗口）。
        ctx["vendor_stop_error"] = (
            "vendor record stop: _PbError: motion unreachable")
        manifest = self._finish(ctx)
        self.assertEqual(manifest["status"], "error")
        self.assertTrue(any("vendor record stop: _PbError" in e
                            for e in manifest["errors"]))
        self.assertNotIn("vendor_stop_error", ctx)  # finish 收口后弹出




class _FakeFrame:
    """cv2.imread 替身返回的「图像」：只吃 _make_recording_videos 用到的面
    （shape / copy / __setitem__），key 标记身份、zeroed 标记黑帧。"""

    def __init__(self, key, shape=(720, 1280, 3)):
        self.key = key
        self.shape = shape
        self.zeroed = False

    def copy(self):
        return _FakeFrame(self.key, self.shape)

    def __setitem__(self, key, value):
        self.zeroed = True


class _FakeVideoWriter:
    def __init__(self, output, fourcc, fps, size):
        self.output = output
        self.fourcc = fourcc
        self.fps = fps
        self.size = size
        self.frames = []
        self.released = False

    def isOpened(self):
        return True

    def write(self, image):
        self.frames.append((image.key, image.zeroed))

    def release(self):
        self.released = True


class _FakeCv2:
    """inject 到 sys.modules['cv2'] 的替身：imread 按路径取帧（缺文件 None，
    对应解码失败），VideoWriter 逐路记录写入序列。"""

    def __init__(self):
        self.frames_by_path = {}
        self.writers = {}

    def imread(self, path, flags=None):
        return self.frames_by_path.get(path)

    def VideoWriter(self, output, fourcc, fps, size):
        writer = _FakeVideoWriter(output, fourcc, fps, size)
        self.writers[output] = writer
        return writer

    @staticmethod
    def VideoWriter_fourcc(*fourcc):
        return "".join(fourcc)

    @staticmethod
    def resize(image, size):
        return image


class ChunkPlanTests(unittest.TestCase):
    """分段数规划：段太短会摊薄 x264 的 GOP 收益，所以有帧数下限。"""

    def test_no_chunking_below_the_minimum(self):
        self.assertEqual(recordings._plan_chunks(3, 12), 1)
        self.assertEqual(recordings._plan_chunks(0, 6000), 1)
        self.assertEqual(recordings._plan_chunks(1, 6000), 1)

    def test_chunks_are_capped_by_the_frame_budget(self):
        self.assertEqual(recordings._plan_chunks(3, 600), 3)
        self.assertEqual(recordings._plan_chunks(9, 120), 2)  # 120/60 = 2 段
        self.assertEqual(recordings._plan_chunks(9, 6000), 9)

    def test_spans_cover_every_frame_exactly_once(self):
        spans = recordings._chunk_spans(2020, 3)
        self.assertEqual(spans[0][0], 0)
        self.assertEqual(spans[-1][1], 2020)
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertEqual(end, start)
        self.assertEqual(sum(end - start for start, end in spans), 2020)
        self.assertEqual(recordings._chunk_spans(10, 1), [(0, 10)])

    def test_merged_chunk_meta_takes_global_slots(self):
        merged = recordings._merge_chunk_meta([
            {"frames": 4, "width": 1280, "height": 720, "fps": 30.0,
             "t0_unix_ms": 1000, "slot_collisions": 1,
             "placeholder_frames": 1, "placement": "index"},
            {"frames": 9, "width": 1280, "height": 720, "fps": 30.0,
             "t0_unix_ms": 1000, "slot_collisions": 2,
             "placeholder_frames": 2, "placement": "index"},
        ])
        self.assertEqual(merged["frames"], 9)      # 帧号全局：末段即总帧数
        self.assertEqual(merged["slot_collisions"], 3)
        self.assertEqual(merged["placeholder_frames"], 3)
        self.assertEqual(merged["placement"], "index")
        self.assertEqual(merged["t0_unix_ms"], 1000)


class FinalizeProgressMergeTests(unittest.TestCase):
    """收尾窗口内的部分视频（2026-09-12 回看提速）。

    编码三路并行 + 每路分段，front 常在开编几秒内落地，而 manifest 要等整个收尾
    （native 索引 / 标准 bag / zip）才翻 ready。worker 每落一路写一次进度文件，
    平台读 manifest 时并进 videos —— 回看页不用改一行就能先接上能看的那几路。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pkg = Path(self.tmp.name) / "run-progress"
        self.pkg.mkdir()

    def _manifest(self, status, **extra):
        recordings._write_manifest(
            str(self.pkg / "manifest.json"),
            {"status": status, "task_id": "run-progress", **extra})

    def _progress(self, camera="front", frames=5):
        recordings._write_video_progress(
            str(self.pkg), 30.0, 1000,
            {camera: {"url_name": f"{camera}.mp4", "frames": frames,
                      "width": 1280, "height": 720, "fps": 30.0,
                      "t0_unix_ms": 1000, "slot_collisions": 0}})

    def test_partial_cameras_show_up_while_finalizing(self):
        self._manifest("finalizing")
        self._progress("front")
        merged = recordings._recording_manifest(str(self.pkg))
        self.assertEqual(sorted(merged["videos"]), ["front"])
        self.assertEqual(merged["videos_partial"], ["front"])

    def test_progress_accumulates_across_cameras(self):
        self._manifest("finalizing")
        self._progress("front")
        self._progress("left")
        merged = recordings._recording_manifest(str(self.pkg))
        self.assertEqual(sorted(merged["videos"]), ["front", "left"])
        self.assertEqual(sorted(merged["videos_partial"]), ["front", "left"])

    def test_ready_manifest_ignores_leftover_progress(self):
        self._progress("front")
        self._manifest("ready", videos={"right": {"url_name": "right.mp4"}})
        merged = recordings._recording_manifest(str(self.pkg))
        self.assertEqual(sorted(merged["videos"]), ["right"])
        self.assertNotIn("videos_partial", merged)

    def test_manifest_videos_win_over_progress(self):
        self._manifest("finalizing", videos={"front": {"url_name": "front.mp4",
                                                       "frames": 99}})
        self._progress("front", frames=5)
        merged = recordings._recording_manifest(str(self.pkg))
        self.assertEqual(merged["videos"]["front"]["frames"], 99)
        self.assertNotIn("videos_partial", merged)


class MakeRecordingVideosTests(unittest.TestCase):
    """F1 时间戳摆位编码：slot = round((ts−t0)×fps/1000) 构造性对齐。

    旧实现顺序写帧：丢一帧之后所有帧的视频秒整体前移，恒定帧率 seek 公式
    从第 N 个丢帧起系统性错位。本类钉死四件事：丢帧补位不前移、解码失败
    按槽缺失处理、首帧之前的空洞黑帧占位、t0 = 最早样本时刻。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self.tmp.name) / "pkg"
        self.pkg.mkdir()
        self.fake = _FakeCv2()
        self._cv2 = sys.modules.get("cv2")
        sys.modules["cv2"] = self.fake
        # 现场容器 env（CEREBELLUM_REPLAY_SAMPLE_HZ=30）是部署设定不是代码
        # 默认：本类全部用例钉「代码默认节拍」的契约，ambient env 在本类是
        # 无效变量——统一钉 10，env 泄漏不再左右摆位数学。
        self._hz = mock.patch.object(recordings, "REPLAY_SAMPLE_HZ", 10.0)
        self._hz.start()
        self.addCleanup(self._hz.stop)

    def tearDown(self):
        if self._cv2 is None:
            sys.modules.pop("cv2", None)
        else:
            sys.modules["cv2"] = self._cv2
        self.tmp.cleanup()

    def _sample(self, ts, seq, cameras=("front",), unreadable=()):
        """落一个样本目录 + 对应假帧。unreadable 里的相机不注册帧（imread
        返回 None = 解码失败）。"""
        name = f"sample-{ts}-{seq:06d}"
        for camera in cameras:
            path = self.pkg / "frames" / name / \
                recordings.RECORD_CAMERA_FILES[camera]
            path.parent.mkdir(parents=True, exist_ok=True)
            if camera not in unreadable:
                self.fake.frames_by_path[str(path)] = _FakeFrame(name)
        return {"timestamp_unix_ms": ts, "path": f"frames/{name}"}

    def _front_writes(self, videos):
        writer = self.fake.writers[str(self.pkg / "front.mp4")]
        return [key for key, _ in writer.frames]

    def test_video_source_index_only_includes_encoded_source_frames(self):
        from unittest.mock import patch
        a = self._sample(1000, 1)
        b = self._sample(1300, 2, unreadable=("front",))
        c = self._sample(1500, 3)
        for sample, stamp in [(a, 990), (b, 1290), (c, 1490)]:
            (self.pkg / sample["path"] / "sample.json").write_text(json.dumps(
                {"images": {"camera_front": {
                    "timestamp_unix_ms": stamp,
                    "frame_id": f"front-{stamp}"}}}))
        with patch.object(recordings, "REPLAY_SAMPLE_HZ", 10):
            videos = recordings._make_recording_videos(str(self.pkg), [a,b,c])
        # timestamp 键保留给旧消费者；id: 键是像素身份铁证。未解码成功的 b
        # 两个键都不得出现（source_frames 只记真正进编码器的帧）。
        self.assertEqual(videos["front"]["source_frames"], {
            "990": 0, "id:front-990": 0,
            "1490": 2, "id:front-1490": 2,
        })

    def test_default_sample_hz_is_ten(self):
        # F1 用户可见的一半：默认节拍 10Hz（源相机 ~10fps），不再 5。
        # 源码扫描钉默认字面量——断言不能读本类 setUp 钉过的运行时常数
        # （否则只剩重言），也不做 reload（扰动全局态）。
        src = (PLATFORM_DIR / "recordings.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("CEREBELLUM_REPLAY_SAMPLE_HZ", "10")', src,
                      "REPLAY_SAMPLE_HZ 的代码默认必须保持 10（env 只负责现场加速）")

    def test_parallel_encoding_matches_the_sequential_path(self):
        """三路并行（2026-09-12 提速）必须与串行逐帧等价。

        现场 run-fafc5b03c71d：三路串行 285s（单核 SCHED_IDLE），三路之间零共享
        状态——并行只是换执行方式，产物必须一模一样，否则「提速」就成了改数据。
        """
        cameras = ("front", "left", "right")
        samples = [self._sample(ts, i, cameras=cameras)
                   for i, ts in enumerate((0, 100, 200, 300))]
        sequential = recordings._make_recording_videos(str(self.pkg), samples)
        sequential_writes = {
            camera: [key for key, _ in self.fake.writers[
                str(self.pkg / f"{camera}.mp4")].frames]
            for camera in cameras
        }
        self.assertEqual(set(sequential), set(cameras))
        self.fake.writers = {}
        parallel = recordings._make_recording_videos(
            str(self.pkg), samples, parallel=True)
        self.assertEqual(set(parallel), set(cameras))
        for camera in cameras:
            self.assertEqual(parallel[camera], sequential[camera])
            self.assertEqual(
                [key for key, _ in self.fake.writers[
                    str(self.pkg / f"{camera}.mp4")].frames],
                sequential_writes[camera])

    def _fake_concat(self, package_dir, camera, chunk_paths, output):
        """替代 ffmpeg：把各段 writer 记下的帧序原样拼到最后一路输出上。"""
        frames = []
        for path in chunk_paths:
            writer = self.fake.writers.get(path)
            if writer is None:
                return False
            frames.extend(writer.frames)
        merged = _FakeVideoWriter(output, "avc1", 30.0, (0, 0))
        merged.frames = frames
        self.fake.writers[output] = merged
        return True

    def test_chunked_parallel_matches_the_sequential_path(self):
        """每路分段并行（2026-09-12 二段提速）必须与整段串行逐帧等价。

        段边界是这里唯一的风险点：补洞靠上一段末帧、黑帧前缀只属于视频开头——
        等价性一旦破了，视频时间轴就会整体错位。"""
        cameras = ("front", "left", "right")
        stamps = (0, 100, 200, 300, 500, 600, 700, 800, 900, 1100, 1200, 1300)
        samples = [self._sample(ts, i, cameras=cameras)
                   for i, ts in enumerate(stamps)]
        sequential = recordings._make_recording_videos(str(self.pkg), samples)
        sequential_writes = {
            camera: [key for key, _ in self.fake.writers[
                str(self.pkg / f"{camera}.mp4")].frames]
            for camera in cameras
        }
        self.fake.writers = {}
        with mock.patch.object(recordings, "_MIN_CHUNK_FRAMES", 2), \
                mock.patch.object(recordings, "_concat_chunk_videos",
                                  self._fake_concat):
            chunked = recordings._make_recording_videos(
                str(self.pkg), samples, parallel=True, chunks=3)
        self.assertEqual(set(chunked), set(cameras))
        for camera in cameras:
            self.assertEqual(chunked[camera]["frames"],
                             sequential[camera]["frames"])
            self.assertEqual(chunked[camera]["fps"], sequential[camera]["fps"])
            self.assertEqual([key for key, _ in self.fake.writers[
                str(self.pkg / f"{camera}.mp4")].frames],
                sequential_writes[camera])

    def test_chunk_failure_falls_back_to_one_pass(self):
        """任一段缺失/concat 不可用 → 该路退回整段单链重编（宁可慢，不可缺）。"""
        cameras = ("front", "left", "right")
        samples = [self._sample(ts, i, cameras=cameras)
                   for i, ts in enumerate((0, 100, 200, 300, 400, 500, 600, 700))]
        sequential = recordings._make_recording_videos(str(self.pkg), samples)
        expected = [key for key, _ in self.fake.writers[
            str(self.pkg / "front.mp4")].frames]
        self.fake.writers = {}
        with mock.patch.object(recordings, "_MIN_CHUNK_FRAMES", 2), \
                mock.patch.object(recordings, "_concat_chunk_videos",
                                  lambda *args, **kwargs: False):
            fallback = recordings._make_recording_videos(
                str(self.pkg), samples, parallel=True, chunks=2)
        self.assertEqual(fallback["front"]["frames"],
                         sequential["front"]["frames"])
        self.assertEqual([key for key, _ in self.fake.writers[
            str(self.pkg / "front.mp4")].frames], expected)

    def test_even_spacing_writes_one_frame_per_slot(self):
        samples = [self._sample(ts, i) for i, ts in enumerate((0, 100, 200))]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertEqual(self._front_writes(videos),
                         ["sample-0-000000", "sample-100-000001",
                          "sample-200-000002"])
        self.assertEqual(videos["front"]["frames"], 3)
        self.assertEqual(videos["front"]["fps"], recordings.REPLAY_SAMPLE_HZ)
        self.assertEqual(videos["front"]["t0_unix_ms"], 0)

    def test_dropped_sample_is_absorbed_into_the_measured_rate(self):
        # 2026-09-11：帧率改由样本实测速率给出后，局部丢拍**不再补重复帧**——
        # 缺口被平均帧率吸收，视频总时长保持与真实一致（旧行为是硬按标称帧率
        # 铺槽位、用上一帧补洞，结果 14% 的帧是假的、视频比真实快 14%）。
        # 仍然成立的是 F1 那条：后续帧按各自真实时刻落位，不整体前移。
        samples = [self._sample(ts, i) for i, ts in enumerate((0, 100, 300))]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertEqual(self._front_writes(videos),
                         ["sample-0-000000", "sample-100-000001",
                          "sample-300-000002"])
        self.assertEqual(videos["front"]["frames"], 3)
        self.assertLess(videos["front"]["fps"], recordings.REPLAY_SAMPLE_HZ)

    def test_decode_failure_treated_as_missing_slot(self):
        # 100ms 样本解码失败（imread None）：不推进 last_slot，200ms 帧按真实
        # 时刻落 slot2，slot1 由上一帧补——解码失败不改变时间轴。
        samples = [self._sample(0, 0),
                   self._sample(100, 1, unreadable=("front",)),
                   self._sample(200, 2), self._sample(300, 3),
                   self._sample(400, 4)]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertEqual(self._front_writes(videos),
                         ["sample-0-000000", "sample-0-000000",
                          "sample-200-000002", "sample-300-000003",
                          "sample-400-000004"])
        self.assertEqual(videos["front"]["frames"], 5)

    def test_late_first_frame_gets_black_prefix(self):
        # t0=0 的样本解码失败，首个可用帧在 slot1：前 1 槽黑帧占位，锚点仍
        # 是 t0（最早样本时刻），该路不整体左移。
        samples = [self._sample(0, 0, unreadable=("front",)),
                   self._sample(100, 1), self._sample(200, 2),
                   self._sample(300, 3)]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        writer = self.fake.writers[str(self.pkg / "front.mp4")]
        self.assertEqual(writer.frames,
                         [("sample-100-000001", True)] +
                         [("sample-100-000001", False),
                          ("sample-200-000002", False),
                          ("sample-300-000003", False)])
        self.assertEqual(videos["front"]["frames"], 4)
        self.assertEqual(videos["front"]["t0_unix_ms"], 0)

    def test_irregular_stamps_keep_every_sample_once(self):
        """头戳不等距不再补帧/丢帧（2026-09-12「视频有一段不动」回归）。

        现场实测头戳带着主机负载引起的相位游走（49s 的 run 局部速率
        28.8–30.0Hz），旧槽摆位下这组样本会：前两帧抢同一个槽被丢、中间的
        空洞用上一帧补、末尾同槽再丢——一份健康 run 里 87/1533 帧（5.7%）
        就是这么补出来的。序号摆位后每一帧都是自己的像素，顺序不变。
        """
        stamps = (0, 33, 66, 5000, 5033, 5066)
        samples = [self._sample(ts, i) for i, ts in enumerate(stamps)]
        expected = [f"sample-{ts}-{i:06d}" for i, ts in enumerate(stamps)]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertEqual(self._front_writes(videos), expected)
        self.assertEqual(videos["front"]["frames"], len(stamps))
        self.assertEqual(videos["front"]["placeholder_frames"], 0)
        self.assertEqual(videos["front"]["slot_collisions"], 0)
        self.assertEqual(videos["front"]["placement"], "index")

    def test_tied_timestamps_are_two_real_frames(self):
        """同毫秒的两拍是两张真帧，不再被当成重复丢掉。

        头戳量化 4ms + 30Hz 下相邻两帧撞同一毫秒是实测存在的（run
        brain-161d2da8 的样本序列 0/36/100/100/136…）；采样侧按帧序号去重
        （motion/replay.py）之后，能进到包里的同戳样本就是两张不同的图。
        """
        samples = [self._sample(0, 0), self._sample(0, 1), self._sample(100, 2)]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertEqual(self._front_writes(videos),
                         ["sample-0-000000", "sample-0-000001",
                          "sample-100-000002"])
        self.assertEqual(videos["front"]["frames"], 3)

    def test_trailing_decode_failures_keep_the_frame_count(self):
        """末尾破帧也占位：帧数恒等于样本数，分段 concat 的帧数对账才成立。

        旧实现里末尾解不开的帧直接消失（frames = 末帧槽号 + 1 不再推进），
        分段编码时这一段就会比别的段短，concat 出来的时间轴整体错位。
        """
        samples = [self._sample(0, 0), self._sample(100, 1),
                   self._sample(200, 2, unreadable=("front",)),
                   self._sample(300, 3, unreadable=("front",))]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertEqual(self._front_writes(videos),
                         ["sample-0-000000", "sample-100-000001",
                          "sample-100-000001", "sample-100-000001"])
        self.assertEqual(videos["front"]["frames"], 4)
        self.assertEqual(videos["front"]["placeholder_frames"], 2)

    def test_camera_with_no_decodable_frames_omitted(self):
        # left 路全部解码失败：不出 videos（无 writer 可开），front 正常。
        samples = [self._sample(0, 0, cameras=("front", "left"),
                                unreadable=("left",))]
        videos = recordings._make_recording_videos(str(self.pkg), samples)
        self.assertIn("front", videos)
        self.assertNotIn("left", videos)




class CardSnapshotTests(unittest.TestCase):
    """整卡快照入包（2026-09-16 用户定调）：包里原来只有 card_id 引用，
    卡片后改/删旧包无法自证；现在 run 启动即定格整卡进 ctx，启动稿与
    finalize manifest 都落 card_snapshot。装载失败静默——快照是溯源
    增强，绝不阻断录制。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        roots = {}
        for name in ("RECORDINGS_ROOT", "RUNS_ROOT", "MAIL_OUTBOX"):
            roots[name] = getattr(recordings, name)
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.MAIL_OUTBOX = str(Path(self.tmp.name) / "mail.jsonl")
        self._roots = roots
        self._stub = recordings._stub
        self.stub = _FakeMotionStub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        Path(recordings.MAIL_OUTBOX).write_text("", encoding="utf-8")

    def tearDown(self):
        for name, value in self._roots.items():
            setattr(recordings, name, value)
        recordings._stub = self._stub
        self.tmp.cleanup()

    def _manifest(self, ctx):
        return json.loads(
            Path(ctx["package_dir"], "manifest.json").read_text("utf-8"))

    def test_card_run_freezes_snapshot_into_start_manifest(self):
        fake_cards = mock.Mock()
        fake_cards.load_card.return_value = {
            "card_id": "tc-0123456789abcdef", "title": "采香蕉流水"}
        with mock.patch.dict(sys.modules, {"data_sources.task_cards": fake_cards}), \
                mock.patch("data_sources.task_cards", fake_cards):
            ctx = recordings._recording_start(
                task_id="run-card", instruction="抓", task="", detail="",
                cycles=1, record_video=False, card_id="tc-0123456789abcdef")
        fake_cards.load_card.assert_called_once_with("tc-0123456789abcdef")
        self.assertEqual(ctx["card_snapshot"]["title"], "采香蕉流水")
        manifest = self._manifest(ctx)
        self.assertEqual(manifest["card_id"], "tc-0123456789abcdef")
        self.assertEqual(manifest["card_snapshot"]["title"], "采香蕉流水")

    def test_card_load_failure_silent_omits_only_snapshot(self):
        fake_cards = mock.Mock()
        fake_cards.load_card.side_effect = OSError("card gone")
        with mock.patch.dict(sys.modules, {"data_sources.task_cards": fake_cards}), \
                mock.patch("data_sources.task_cards", fake_cards):
            ctx = recordings._recording_start(
                task_id="run-gone", instruction="抓", task="", detail="",
                cycles=1, record_video=False, card_id="tc-0123456789abcdef")
        self.assertIsNone(ctx["card_snapshot"])
        manifest = self._manifest(ctx)
        self.assertEqual(manifest["card_id"], "tc-0123456789abcdef")
        self.assertNotIn("card_snapshot", manifest)

    def test_non_card_run_omits_card_fields(self):
        ctx = recordings._recording_start(
            task_id="run-plain", instruction="抓", task="", detail="",
            cycles=1, record_video=False)
        self.assertIsNone(ctx["card_snapshot"])
        manifest = self._manifest(ctx)
        self.assertNotIn("card_id", manifest)
        self.assertNotIn("card_snapshot", manifest)

    def test_finish_manifest_carries_snapshot(self):
        ctx = recordings._recording_start(
            task_id="run-fin", instruction="抓", task="", detail="",
            cycles=1, record_video=False, card_id=None)
        ctx.update({"card_id": "tc-x", "card_snapshot": {"title": "T"},
                    "vendor_record": {"ok": True, "bag_name": "b"},
                    "replay_start": {"running": True}})
        manifest = recordings._recording_finish(
            ctx, str(Path(ctx["package_dir"]) / "vla.log"),
            str(Path(ctx["package_dir"]) / "w.log"),
            str(Path(ctx["package_dir"]) / "exit.json"),
            0, lambda task_id: {})
        self.assertEqual(manifest["card_id"], "tc-x")
        self.assertEqual(manifest["card_snapshot"], {"title": "T"})




class FinalizingStatusTests(unittest.TestCase):
    """manifest.status 中间态「finalizing」（run-212953592991 反馈：任务结束
    数分钟回看页仍无视频、占位文案却写死「录制视频未生成」）。

    状态机：recording（任务中）→ finalizing（冻结/收割/编码中，分钟级）→
    ready/error（终态）。回看页与任务列表按此显示「编码打包中」并自动刷新。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        roots = {}
        for name in ("RECORDINGS_ROOT", "RUNS_ROOT", "MAIL_OUTBOX"):
            roots[name] = getattr(recordings, name)
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.MAIL_OUTBOX = str(Path(self.tmp.name) / "mail.jsonl")
        self._roots = roots
        self._stub = recordings._stub
        self.stub = _FakeMotionStub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        patch = mock.patch.object(recordings.motion_client, "stub", return_value=self.stub)
        patch.start()
        self.addCleanup(patch.stop)

        Path(recordings.MAIL_OUTBOX).write_text("", encoding="utf-8")

    def tearDown(self):
        for name, value in self._roots.items():
            setattr(recordings, name, value)
        recordings._stub = self._stub
        self.tmp.cleanup()

    def _on_disk_status(self, package_dir):
        return json.loads(
            Path(package_dir, "manifest.json").read_text(encoding="utf-8")
        ).get("status")

    def test_freeze_flips_manifest_to_finalizing(self):
        ctx = recordings._recording_start(
            task_id="run-fz", instruction="抓取", task="", detail="",
            cycles=1, record_video=True)
        self.assertEqual(self._on_disk_status(ctx["package_dir"]), "recording")
        recordings._recording_freeze(ctx)
        # 冻结=任务终局已定：包即刻可观察为「收尾编码中」。
        self.assertEqual(self._on_disk_status(ctx["package_dir"]), "finalizing")
        # 幂等：二次冻结不再翻牌（哨兵短路），也不碰终态。
        recordings._recording_freeze(ctx)
        self.assertEqual(self._on_disk_status(ctx["package_dir"]), "finalizing")

    def test_finish_finalizes_during_encode_then_reports_empty_capture(self):
        """编码期间先展示 finalizing，空录像收尾后应明确报错。"""
        ctx = recordings._recording_start(
            task_id="run-en", instruction="抓取", task="", detail="",
            cycles=1, record_video=True)
        ctx["record_device"] = False
        observed = []
        # 编码已下沉到低优先级子进程（事故 brain-8966b69c → brain-d514eff0），
        # 父进程里不再直接调 _make_recording_videos；「编码前」的观察点因此改挂
        # 在子进程编码的边界 _encode_videos_in_subprocess 上。
        # 编码成功路径不依赖宿主有没有 cv2：真编码器缺失时 videos 会带
        # error（编码失败已在别处单独断言），这里只测状态机翻牌。
        probes = []
        def spy_run(package_dir, samples, ctx, ended_ms, idle_probe=None):
            observed.append(self._on_disk_status(package_dir))
            probes.append(idle_probe)
            return {"front": {"frames": 1, "fps": 10.0}}, None, None
        real_run = recordings._encode_videos_in_subprocess
        recordings._encode_videos_in_subprocess = spy_run
        try:
            with mock.patch.object(recordings, "_build_package_zip",
                                   wraps=recordings._build_package_zip) as build_zip:
                manifest = recordings._recording_finish(
                    ctx, str(Path(ctx["package_dir"]) / "vla.log"),
                    str(Path(ctx["package_dir"]) / "w.log"),
                    str(Path(ctx["package_dir"]) / "exit.json"),
                    0, lambda task_id: {})
                build_zip.assert_not_called()
        finally:
            recordings._encode_videos_in_subprocess = real_run
        # 无 freeze 的 finish（发射失败回滚同款路径）也要在编码前翻牌。
        self.assertEqual(observed, ["finalizing"])
        # 让路判据（idle_probe）必须一路透传到编码子进程边界：不传 = 收尾又会
        # 压在活动 run 上（2026-09-11 快起快停卡顿的触发器）。
        self.assertEqual(probes, [None])
        self.assertEqual(manifest["status"], "error")
        self.assertIn("平台录制没有生成可回放的样本", manifest["errors"])
        self.assertEqual(self._on_disk_status(ctx["package_dir"]), "error")
        self.assertFalse(list(Path(ctx["package_dir"]).glob("*.zip")))
        target = recordings._ensure_full_package_zip(ctx["package_dir"], "run-en")
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(json.loads(archive.read("manifest.json"))["errors"], manifest["errors"])

    def test_encoder_unavailable_lands_in_manifest_errors(self):
        """编码器缺失（镜像没带 cv2）时 videos 只有 error：必须同时写进
        manifest.errors——任务历史/回看页读的是 errors，否则用户看到的是
        「录了视频但哪儿都打不开」，没有一句解释。"""
        ctx = recordings._recording_start(
            task_id="run-cv", instruction="抓取", task="", detail="",
            cycles=1, record_video=True)
        ctx["record_device"] = False
        real_encode = recordings._encode_videos_in_subprocess

        def no_cv2(package_dir, samples, ctx, ended_ms, idle_probe=None):
            return ({"error": "OpenCV unavailable: No module named 'cv2'"},
                    None, None)

        recordings._encode_videos_in_subprocess = no_cv2
        try:
            manifest = recordings._recording_finish(
                ctx, str(Path(ctx["package_dir"]) / "vla.log"),
                str(Path(ctx["package_dir"]) / "w.log"),
                str(Path(ctx["package_dir"]) / "exit.json"),
                0, lambda task_id: {})
        finally:
            recordings._encode_videos_in_subprocess = real_encode
        self.assertTrue(any(
            "视频编码失败" in e and "cv2" in e for e in manifest["errors"]),
            manifest["errors"])
        # 数据面不受影响：样本与标准 bag 仍在包里，包本身不是 error 态。
        self.assertEqual(manifest["videos"], {"error": "OpenCV unavailable: No module named 'cv2'"})

    def test_finalizing_never_overrides_terminal_status(self):
        pkg = Path(recordings.RECORDINGS_ROOT, "run-term")
        pkg.mkdir(parents=True)
        for status in ("ready", "error"):
            (pkg / "manifest.json").write_text(
                json.dumps({"task_id": "run-term", "status": status}),
                encoding="utf-8")
            recordings._manifest_mark_finalizing(str(pkg))
            self.assertEqual(self._on_disk_status(str(pkg)), status)


class NativeEpisodeTests(unittest.TestCase):
    def test_native_episode_preserves_state_and_parser_mapping(self):
        with tempfile.TemporaryDirectory() as root:
            package = Path(root) / "run-native"
            sample = package / "frames" / "sample-1000-000001"
            sample.mkdir(parents=True)
            (sample / "sample.json").write_text(json.dumps({
                "observation_timestamp_unix_ms": 1001,
                "observation_timestamp_source": "header",
                "images": {"camera_front": {"timestamp_unix_ms": 1001}},
                "state": {"left": {"joints_pos": [1, 2, 3]},
                          "right": {"gripper": 0.2}},
            }), encoding="utf-8")
            path = recordings._write_native_episode(
                str(package), "run-native", "抓取红块", 900, 1100,
                [{"timestamp_unix_ms": 1000,
                  "path": "frames/sample-1000-000001"}],
                {"front": {"frames": 1, "fps": 10.0}},
            )
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "xr-native-episode")
            self.assertEqual(payload["compatibility"]["rosbag_parse"],
                             "native-adapter-v1")
            self.assertEqual(payload["cameras"]["front"]["topic"],
                             "/camera_head_front/color/image_raw/compressed")
            # 2026-10-26 包体积：episode 行只引用 sample.json，不内嵌重复的
            # state / images（回看帧面菜单与 validators 都按 sample.json 读）。
            row = payload["frames"][0]
            self.assertNotIn("state", row)
            self.assertNotIn("images", row)
            self.assertEqual(row["sample"], "sample.json")
            self.assertEqual(
                json.loads((package / row["path"] / row["sample"]).read_text(
                    encoding="utf-8"))["state"]["left"]["joints_pos"],
                [1, 2, 3])
            old_root = recordings.RECORDINGS_ROOT
            recordings.RECORDINGS_ROOT = root
            try:
                kind, value = recordings._recording_asset(
                    "/recordings/run-native/native_episode")
            finally:
                recordings.RECORDINGS_ROOT = old_root
            # Asset route is allowlisted and returns JSON, just like manifest.
            self.assertEqual(kind, "json")
            self.assertEqual(value["task_id"], "run-native")


class SweepInterruptedRecordingsTests(unittest.TestCase):
    """启动清扫（收尾队列化后语义分档）：recording 包 = 收割从未开始，如实
    改写 error；finalizing 包 = collect 已落盘（state/tail 在包内），重新入
    收尾队列（重启不丢收尾，回看页继续显示「编码打包中」直到队列完成）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._recordings = recordings.RECORDINGS_ROOT
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        # 隔离默认队列单例：sweep 缺省走 default_queue()，测试里换成临时目录
        # 的独立实例（不触 /data/cerebellum，也不受进程内其他测试的入队污染）。
        import finalize_queue
        self._queue = finalize_queue.FinalizeQueue(
            queue_dir=str(Path(self.tmp.name) / "finalize_queue"))
        self._default_queue = finalize_queue.default_queue
        finalize_queue.default_queue = lambda: self._queue

    def tearDown(self):
        import finalize_queue
        finalize_queue.default_queue = self._default_queue
        recordings.RECORDINGS_ROOT = self._recordings
        self.tmp.cleanup()

    def _pkg(self, task_id, status):
        pkg = Path(recordings.RECORDINGS_ROOT, task_id)
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "manifest.json").write_text(json.dumps(
            {"task_id": task_id, "status": status, "errors": ["pre-existing"]}
            if status == "error" else {"task_id": task_id, "status": status}),
            encoding="utf-8")

    def _state(self, task_id):
        return json.loads(Path(
            recordings.RECORDINGS_ROOT, task_id, "manifest.json"
        ).read_text(encoding="utf-8"))

    def test_stale_statuses_flipped_to_error_with_note(self):
        self._pkg("run-rec", "recording")
        self._pkg("run-fin", "finalizing")
        self._pkg("run-ok", "ready")
        self._pkg("run-err", "error")
        result = recordings.sweep_interrupted_recordings()
        # finalizing → 重排（queue 收到任务）；recording → error 翻牌。
        self.assertEqual(result["requeued"], ["run-fin"])
        self.assertEqual(result["interrupted"], ["run-rec"])
        queued = [item["task_id"] for item in self._queue.status()["items"]]
        self.assertIn("run-fin", queued)
        manifest = self._state("run-fin")
        self.assertEqual(manifest["status"], "finalizing",
                         "重排的包保持 finalizing——队列完成后才翻 ready")
        manifest = self._state("run-rec")
        self.assertEqual(manifest["status"], "error")
        self.assertTrue(any("recording" in e for e in manifest["errors"]))
        # 终态包分毫不动（error 包连既有 errors 都不追加）。
        self.assertEqual(self._state("run-ok")["status"], "ready")
        self.assertEqual(self._state("run-err"),
                         {"task_id": "run-err", "status": "error",
                          "errors": ["pre-existing"]})
        # 幂等：二次清扫零改写、零重复入队。
        second = recordings.sweep_interrupted_recordings()
        self.assertEqual(second["requeued"], [])
        self.assertEqual(second["interrupted"], [])
        self.assertEqual(len(self._queue.status()["items"]), 1)

    def test_sweep_requeues_pending_then_recovers_failed(self):
        """sweep × 队列状态机：failed 的队列项被 sweep 重新入队（attempts 清零，
        manifest 仍 finalizing = 收尾没丢）；done 的项不再重复入队。"""
        self._pkg("run-done", "finalizing")
        self._pkg("run-fail", "finalizing")
        # 先 sweep 一次入队，再人工把一项推到 done、一项推到 failed。
        recordings.sweep_interrupted_recordings()
        with self._queue._lock:
            for rec in self._queue._records.values():
                if rec["task_id"] == "run-done":
                    rec["state"] = "done"
                if rec["task_id"] == "run-fail":
                    rec["state"] = "failed"
                    rec["attempts"] = self._queue.max_attempts
        # sweep 的重排记忆按队列实例记；failed 项重新入队是 enqueue 语义
        # （显式 requeue），绕过「已扫过」记忆——重置记忆模拟新一次启动。
        recordings._queue_swept.pop(id(self._queue), None)
        # run-done：队列已完成、manifest 没跟上 → 不再计入 requeued（诚实：
        # 队列不会自己重跑它；需要人工 force）。run-fail：清零重排。
        result = recordings.sweep_interrupted_recordings()
        self.assertEqual(result["requeued"], ["run-fail"])
        self.assertNotIn("run-done", result["requeued"])
        failed = [r for r in self._queue.status()["items"]
                  if r["task_id"] == "run-fail"][0]
        self.assertEqual(failed["state"], "pending")
        self.assertEqual(failed["attempts"], 0)


if __name__ == "__main__":
    unittest.main()


class InstructionChangeArchiveTests(unittest.TestCase):
    """plan_updates archive + package-only replay contract.

    The real run directory is authoritative; a copied recording package must be
    able to reconstruct the same requested/effective instruction evidence even
    when vla.log/plan_updates.jsonl only exist inside the package.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._runs = recordings.RUNS_ROOT
        self._recordings = recordings.RECORDINGS_ROOT
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")

    def tearDown(self):
        recordings.RUNS_ROOT = self._runs
        recordings.RECORDINGS_ROOT = self._recordings
        self.tmp.cleanup()

    def _write(self, base, name, text="", binary=None):
        target = Path(self.tmp.name) / base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if binary is not None:
            target.write_bytes(binary)
        else:
            target.write_text(text, encoding="utf-8")
        return target

    def test_package_only_plan_updates_retains_old_text_and_effective_window(self):
        task = "run-pkg-change"
        # run.json is final-state (B); the original A text only survives in the
        # archived vla.log/transition identity and must not be rewritten.
        self._write(f"runs/{task}", "run.json", json.dumps({
            "task_id": task, "started_at": 1000.0, "ended_at": 1010.0,
            "duration_s": 10.0, "instruction": "B",
            "instructions": ["B"], "task": "task",
        }, ensure_ascii=False))
        old = {"instruction": "A", "mode": "step", "goal_id": "g-a",
               "step_id": 1, "correction_episode": None, "revision": 1}
        new = {"instruction": "B", "mode": "step", "goal_id": "g-b",
               "step_id": 1, "correction_episode": None, "revision": 2}
        vla_lines = [
            {"phase": "rtc_chunk_window", "cycle": 1,
             "instruction": "A", "instruction_mode": "step", "goal_id": "g-a",
             "step_id": 1, "plan_revision": 1, "commit_plan_revision": 1,
             "exec_first_unix_ms": 1_000_800, "exec_last_unix_ms": 1_001_100,
             "request_id": "runtime-1"},
            {"phase": "rtc_instruction_transition_requested", "session_id": "s-1",
             "reason": "instruction_changed", "source": "monitor",
             "old": old, "new": new, "requested_at_unix_ms": 1_001_000},
            {"phase": "rtc_instruction_transition_applied", "session_id": "s-1",
             "reason": "instruction_changed", "source": "monitor",
             "old": old, "new": new, "request_id": "load-2",
             "ack_received_at_unix_ms": 1_001_500, "cycle": 5},
            {"phase": "rtc_chunk_window", "cycle": 5,
             "instruction": "B", "instruction_mode": "step", "goal_id": "g-b",
             "step_id": 1, "plan_revision": 2, "commit_plan_revision": 2,
             "exec_first_unix_ms": 1_001_600, "exec_last_unix_ms": 1_001_900,
             "request_id": "runtime-5", "load_request_id": "load-2"},
        ]
        plan = {"schema_version": 1, "task_id": task, "revision": 2,
                "operation": "replace", "source": "runtime_api", "at": 1000.9,
                "change": {"operation": "replace",
                           "replacement": ["B"]}}
        # Logs live only in the package: run-dir copies intentionally absent.
        self._write(f"packages/{task}", "vla.log",
                    "".join(json.dumps(row, ensure_ascii=False) + "\n"
                            for row in vla_lines))
        self._write(f"packages/{task}", "plan_updates.jsonl",
                    json.dumps(plan, ensure_ascii=False) + "\n")
        timeline = recordings._recording_timeline(task)
        self.assertEqual(len(timeline["instruction_changes"]), 1)
        change = timeline["instruction_changes"][0]
        self.assertEqual(change["category"], "manual_edit")
        self.assertEqual(change["status"], "applied")
        self.assertEqual(change["old_text"], "A")
        self.assertEqual(change["new_text"], "B")
        self.assertEqual(change["requested_ms"], 1_001_000)
        self.assertEqual(change["effective_ms"], 1_001_600)
        self.assertEqual(change["requested_time_source"], "requested_at_unix_ms")
        self.assertEqual(timeline["instruction_effective"][-1]["text"], "B")
        self.assertEqual(timeline["instruction_effective"][-1]["end_ms"], 1_010_000)

    def test_archive_task_files_and_full_zip_include_plan_updates(self):
        task = "run-archive-change"
        package_dir = Path(self.tmp.name) / "packages" / task
        package_dir.mkdir(parents=True, exist_ok=True)
        run_dir = Path(self.tmp.name) / "runs" / task
        run_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_dir / "vla.log"
        watch_path = run_dir / "watcher.log"
        exit_path = run_dir / "exit.json"
        log_path.write_text('{"phase": "execution_goal"}\n', encoding="utf-8")
        watch_path.write_text('{"phase": "watcher_judge"}\n', encoding="utf-8")
        exit_path.write_text('{"rc": 0}\n', encoding="utf-8")
        plan_updates = run_dir / "plan_updates.jsonl"
        plan_updates.write_text('{"revision": 2, "operation": "replace"}\n',
                                encoding="utf-8")
        recordings._archive_task_files(
            {"task_id": task, "package_dir": str(package_dir)},
            str(log_path), str(watch_path), str(exit_path))
        archived = package_dir / "plan_updates.jsonl"
        self.assertTrue(archived.is_file())
        self.assertIn('"operation": "replace"',
                      archived.read_text(encoding="utf-8"))
        # Full download walks the package directory, so the audit file is in the
        # actual zip (not only in the on-disk package).
        import zipfile
        zip_path = package_dir / f"{task}-full.zip"
        recordings._build_package_zip(str(package_dir), str(zip_path),
                                      include_all=True)
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
        self.assertIn("plan_updates.jsonl", names)
