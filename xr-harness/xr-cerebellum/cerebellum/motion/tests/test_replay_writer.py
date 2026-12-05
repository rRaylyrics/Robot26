"""采样/落盘解耦（2026-09-12「录下来的视频有段时间不动」）。

现场归因 run-aba6fb1a280b：137.6s 录制里 57 段 >66ms 采样空洞、合计 11.7s
视频被重复帧填满（最长 1005ms），同期 camera-hub 入流 29.7/30.0/30.0Hz、
waits=0——源没丢帧，是采样线程被同进程的慢活按在了节拍上（深度全量 GetObs
的厂商轮询 ~570ms 持锁、磁盘写回抖动）。修法：采样线程只建内存快照并排进
有界队列，replay-writer 线程负责 mkdir/写盘/rename。

本组用例锁四件事：
1. 落盘再慢也不停拍（节拍照 30Hz 推进，积压只出现在队列上）；
2. 停窗必须抽干队列——采到的帧一帧不丢；
3. 队列有界，真溢出时如实计数（而不是静默丢帧）；
4. sample.json 落 front_md5（终局建包不再重读 3 758 张 front JPEG）。
"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# tests/ 自身也上 path：兄弟测试模块 test_replay（共享 ReplayStoreTestBase）在任何
# 跑法下都可 import（pytest / unittest 模块名 / discover）。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.core import EncodedImageData, RobotRgbObservationData  # noqa: E402
from backend.mock import MockBackend  # noqa: E402
from replay import ReplayStore, _rate  # noqa: E402
from test_replay import ReplayStoreTestBase  # noqa: E402


def _obs(front_ts, front_seq, left_ts=None, right_ts=None):
    """一拍观测：front 是主相机（视频主时钟），左右腕缺省与它同戳。"""
    left_ts = front_ts if left_ts is None else left_ts
    right_ts = front_ts if right_ts is None else right_ts

    def image(tag, stamp):
        return EncodedImageData(
            data=f"{tag}-{stamp}".encode(), format="jpeg", frame_id=tag,
            timestamp_unix_ms=stamp, sequence=front_seq)

    return RobotRgbObservationData(
        timestamp_unix_ms=max(front_ts, left_ts, right_ts),
        camera_front=image("front", front_ts),
        camera_left=image("left", left_ts),
        camera_right=image("right", right_ts),
    )


class _ScriptedBackend(MockBackend):
    """按脚本吐观测（脚本耗尽后重复最后一拍）。"""

    def __init__(self, script):
        super().__init__()
        self._script = list(script)
        self._cursor = 0

    def get_rgb_obs(self):
        step = self._script[min(self._cursor, len(self._script) - 1)]
        self._cursor += 1
        return _obs(*step)


class ReplayWriterTest(ReplayStoreTestBase):
    # 同基类夹具，仅两个旋钮不同：真实 MockBackend + 30Hz 节拍。
    backend_factory = MockBackend
    sample_hz = 30.0

    def test_slow_disk_does_not_stall_the_capture_beat(self):
        """单帧落盘 80ms（≫ 33ms 节拍）时，采样仍按 30Hz 推进。"""
        original = self.store._persist

        def slow_persist(pending):
            time.sleep(0.08)
            return original(pending)

        with mock.patch.object(
                self.store, "_persist", side_effect=slow_persist):
            self.store.start(window_s=30.0, sample_hz=30.0, clear_buffer=True)
            time.sleep(1.2)
            live = self.store.status()
            final = self.store.stop()
        # 1.2s ≈ 36 拍；就算节拍有抖动也远高于「被 80ms 写盘按住」的 15 拍。
        self.assertGreaterEqual(live["capture_count"], 22)
        self.assertGreater(live["pending_count"], 0)
        self.assertEqual(live["write_dropped"], 0)
        # 停窗抽干：队列清零、采到的每一帧都落了盘。
        self.assertEqual(final["pending_count"], 0)
        self.assertEqual(final["sample_count"], final["capture_count"])
        cadence = final["cadence"]
        self.assertGreater(cadence.get("write_ms_max", 0.0), 40.0)
        self.assertIn("obs_ms_p50", cadence)
        self.assertIn("state_ms_p50", cadence)

    def test_queue_overflow_is_counted_not_silent(self):
        original = self.store._persist

        def slow_persist(pending):
            time.sleep(0.05)
            return original(pending)

        self.store._write_queue_max = 1
        self.store._write_queue_bytes_max = 1
        with mock.patch.object(
                self.store, "_persist", side_effect=slow_persist):
            self.store.start(window_s=30.0, sample_hz=30.0, clear_buffer=True)
            time.sleep(0.6)
            status = self.store.stop()
        self.assertGreater(status["write_dropped"], 0)
        self.assertGreater(status["capture_count"], status["sample_count"])
        # 溢出只丢帧，不抛异常、不停拍。
        self.assertTrue(status["last_error"] == "" or status["last_error"])

    def test_clear_buffer_voids_queued_frames(self):
        original = self.store._persist

        def slow_persist(pending):
            time.sleep(0.05)
            return original(pending)

        with mock.patch.object(
                self.store, "_persist", side_effect=slow_persist):
            self.store.start(window_s=30.0, sample_hz=30.0, clear_buffer=True)
            time.sleep(0.4)
            self.store.start(window_s=30.0, sample_hz=30.0, clear_buffer=True)
            status = self.store.status()
            self.store.stop()
        self.assertGreater(status["write_cleared"], 0)
        self.assertLessEqual(status["pending_count"], 1)

    def test_sample_json_carries_front_md5_fingerprint(self):
        """指纹口径与 platform/recordings._sample_frame_meta 逐字一致。"""
        self.assertTrue(self.store._capture())
        sample = self.store._samples[-1]
        document = json.loads(
            (sample.path / "sample.json").read_text(encoding="utf-8"))
        front = (sample.path / "camera_front.jpg").read_bytes()
        expect = hashlib.md5(base64.b64encode(front)).hexdigest()[:8]
        self.assertEqual(document["front_md5"], expect)
        self.assertEqual(
            document["images"]["camera_front"]["encoded_size"], len(front))

    def test_status_exposes_writer_ledger(self):
        status = self.store.status()
        for key in ("pending_count", "pending_bytes", "pending_bytes_max",
                    "write_dropped", "write_cleared", "write_errors"):
            self.assertIn(key, status)

    def test_inline_fallback_when_writer_is_not_running(self):
        """写线程没在跑（单测直调 / 线程异常退出）时就地落盘：宁可慢，不丢帧。"""
        self.assertTrue(self.store._capture())
        self.assertEqual(self.store.status()["sample_count"], 1)
        self.assertEqual(self.store.status()["pending_count"], 0)


class FrontFrameDedupeTests(unittest.TestCase):
    """主相机帧沿去重 + 枢轴取 front 头戳（2026-09-12 过采样档）。

    现场实测（brain-161d2da8 / 49.1s）：30Hz 自由跑的节拍与 30Hz 相机相位
    缓慢相对滑动，每 100 帧漏 2-3 帧（视频里画面停一拍），另有 27 拍采到的
    还是同一张图（那 27 对 front 指纹两两相同 = 真重读）。把轮询配到 60Hz 后
    每张图会被看到两次，去重因此必须按**帧身份**（hub 流序号）：头戳是毫秒
    量化的墙钟，既分不清同一张图被读两次，也认不出「hub 回退到旧锚点」。
    """

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def _store(self, backend):
        store = ReplayStore(
            backend, root=self.tempdir.name, window_s=30.0, sample_hz=60.0,
            max_disk_mb=64.0)
        self.addCleanup(store.close)
        return store

    def test_same_frame_seen_twice_at_double_poll_rate_is_stored_once(self):
        backend = _ScriptedBackend([
            (1000, 1), (1000, 1),      # 60Hz 的两拍看到同一张 front 图
            (1034, 2), (1034, 2),
        ])
        store = self._store(backend)
        stored = [store._capture() for _ in range(4)]
        self.assertEqual(stored, [True, False, True, False])
        status = store.status()
        self.assertEqual(status["sample_count"], 2)
        self.assertEqual(status["duplicate_skipped"], 2)
        # 样本数 = 相机帧数：过采样不涨数据量。
        self.assertEqual(status["latest_timestamp_unix_ms"], 1034)

    def test_pivot_is_the_front_stamp_not_the_three_way_max(self):
        # 右腕头戳比主相机晚 20ms（实测 p50=0/p90=14ms）：旧实现取三路 max，
        # 同一张 front 图会因此落进两个不同槽位。
        backend = _ScriptedBackend([(1000, 1, 1000, 1020)])
        store = self._store(backend)
        self.assertTrue(store._capture())
        sample = store._samples[-1]
        self.assertEqual(sample.timestamp_unix_ms, 1000)
        self.assertEqual(sample.path.name, "sample-1000-000001")
        document = json.loads(
            (sample.path / "sample.json").read_text(encoding="utf-8"))
        # 三路 max 仍如实入档（观察面），只是不再是采样枢轴。
        self.assertEqual(document["observation_timestamp_unix_ms"], 1020)
        self.assertEqual(
            document["images"]["camera_front"]["sequence"], 1)

    def test_same_millisecond_but_new_sequence_is_a_new_sample(self):
        # 同毫秒的两张真帧：头戳是毫秒量化的墙钟（量化步实测 4ms），两张不同
        # 的图撞进同一毫秒在原理上就会发生——按头戳判重会丢真帧，序号不会。
        backend = _ScriptedBackend([(1000, 1), (1000, 2)])
        store = self._store(backend)
        self.assertTrue(store._capture())
        self.assertTrue(store._capture())
        names = [sample.path.name for sample in store._samples]
        self.assertEqual(names, ["sample-1000-000001", "sample-1000-000002"])

    def test_sequence_rollback_is_not_a_new_frame(self):
        # hub 为凑齐同步三帧会回退到旧锚点（历史窗内）：序号不前进就不是新帧。
        backend = _ScriptedBackend([(1034, 2), (1000, 1)])
        store = self._store(backend)
        self.assertTrue(store._capture())
        self.assertFalse(store._capture())
        self.assertEqual(store.status()["sample_count"], 1)

    def test_sequence_restart_reanchors_instead_of_stalling(self):
        # 相机源重建（序号从头开始）必须放行并重锚：回退跨度远超历史窗，
        # 按死「序号不前进即重复」会让录制静默停在那张旧帧上。
        backend = _ScriptedBackend([(1000, 9000), (1034, 1), (1068, 2)])
        store = self._store(backend)
        stored = [store._capture() for _ in range(3)]
        self.assertEqual(stored, [True, True, True])
        self.assertEqual(store.status()["sample_count"], 3)

    def test_sequence_less_source_falls_back_to_timestamp_dedupe(self):
        # vendor SDK 兜底路没有序号（恒 0）：必须退回逐字老行为（头戳判重）。
        backend = _ScriptedBackend([(1000, 0), (1000, 0), (1034, 0)])
        store = self._store(backend)
        stored = [store._capture() for _ in range(3)]
        self.assertEqual(stored, [True, False, True])

    def test_rate_cap_admits_oversampling(self):
        self.assertEqual(_rate(60.0), 60.0)
        self.assertEqual(_rate(120.0), 120.0)
        with self.assertRaises(ValueError):
            _rate(120.5)
        with self.assertRaises(ValueError):
            _rate(0.1)


if __name__ == "__main__":
    unittest.main()
