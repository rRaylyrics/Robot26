from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from backend import (
    ArmStateData,
    EncodedImageData,
    RobotRgbObservationData,
    RobotStateData,
    MockBackend,
)
from controller import ActionController, SafetyConfig
from controller.replay_mixin import ReplayMixin
from replay import CommandTrajectory, ReplayStore


class CommandTrajectoryTest(unittest.TestCase):
    def test_task_scoped_points_are_contiguous_across_chunks(self):
        trajectory = CommandTrajectory(max_points=16)
        pose = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
        trajectory.reset(
            left_pose=pose,
            right_pose=pose,
            left_gripper=3.9,
            right_gripper=3.9,
        )
        for chunk, values in (("chunk-1", (0.1, 0.2)), ("chunk-2", (0.3,))):
            for step, x in enumerate(values):
                next_pose = (x, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
                trajectory.append(
                    left_pose=next_pose,
                    right_pose=next_pose,
                    left_gripper=x,
                    right_gripper=x,
                    source_chunk=chunk,
                    source_step=step,
                    control_dt_s=0.01,
                )
        points = trajectory.snapshot()
        self.assertEqual([point.index for point in points], [0, 1, 2, 3])
        self.assertEqual([point.source_chunk for point in points[1:]],
                         ["chunk-1", "chunk-1", "chunk-2"])
        self.assertEqual(trajectory.status()["trajectory_point_count"], 4)

    def test_invalid_pose_is_rejected(self):
        trajectory = CommandTrajectory()
        with self.assertRaises(ValueError):
            trajectory.reset(
                left_pose=(0.0,) * 6,
                right_pose=(0.0,) * 7,
                left_gripper=0.0,
                right_gripper=0.0,
            )

    def test_append_and_reset_stamp_wall_clock(self):
        # F3.1: 每个点带「命令真正发出」的墙钟（append 紧跟 backend 发送）。
        # 显式传 0 视为未知（旧档兼容）；缺省打当下时刻。
        trajectory = CommandTrajectory(max_points=8)
        pose = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
        before = int(time.time() * 1000)
        trajectory.reset(left_pose=pose, right_pose=pose,
                         left_gripper=0.0, right_gripper=0.0)
        point = trajectory.append(
            left_pose=pose, right_pose=pose,
            left_gripper=0.0, right_gripper=0.0,
            source_chunk="chunk-1", source_step=0, control_dt_s=0.01)
        after = int(time.time() * 1000)
        self.assertTrue(before <= point.timestamp_unix_ms <= after)
        self.assertTrue(
            before <= trajectory.snapshot()[0].timestamp_unix_ms <= after)
        explicit = trajectory.append(
            left_pose=pose, right_pose=pose,
            left_gripper=0.0, right_gripper=0.0,
            timestamp_unix_ms=1234567890123)
        self.assertEqual(explicit.timestamp_unix_ms, 1234567890123)

    def test_fork_preserves_timestamps_and_dump_jsonl_roundtrips(self):
        # F3.1/F3.5: fork 重编号保时间戳；dump_jsonl 落全量轨迹（活动线 +
        # 归档侧枝），每点带 ts，供平台随包归档对齐。
        import json

        trajectory = CommandTrajectory(max_points=64)
        pose = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
        trajectory.reset(left_pose=pose, right_pose=pose,
                         left_gripper=0.0, right_gripper=0.0,
                         timestamp_unix_ms=1000000)
        for step in range(4):
            trajectory.append(
                left_pose=pose, right_pose=pose,
                left_gripper=float(step), right_gripper=0.0,
                source_chunk="chunk-1", source_step=step, control_dt_s=0.01,
                timestamp_unix_ms=1000100 + step * 100)
        forked = trajectory.fork_at(1.5, anchor_left_pose=pose,
                                    anchor_right_pose=pose,
                                    anchor_left_gripper=0.0,
                                    anchor_right_gripper=0.0)
        self.assertTrue(forked["forked"])
        active = trajectory.snapshot()
        # 前缀点保原时间戳（reset + 首 append），锚点打当下时刻（> 历史戳）。
        self.assertEqual([point.timestamp_unix_ms for point in active[:2]],
                         [1000000, 1000100])
        self.assertGreater(active[2].timestamp_unix_ms, 1000400)
        with tempfile.TemporaryDirectory() as tempdir:
            target = Path(tempdir) / "trajectory.jsonl"
            result = trajectory.dump_jsonl(target)
            self.assertEqual(result["point_count"], 3)
            self.assertEqual(result["archived_branch_count"], 1)
            self.assertEqual(result["archived_point_count"], 3)
            self.assertNotIn("error", result)
            lines = [json.loads(line) for line in
                     target.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(lines[0]["event"], "trajectory_dump")
        active_points = [line for line in lines if line["event"] == "point"]
        self.assertEqual(
            [point["timestamp_unix_ms"] for point in active_points[:2]],
            [1000000, 1000100])
        branch_points = [line for line in lines
                         if line["event"] == "branch_point"]
        self.assertEqual(
            [point["timestamp_unix_ms"] for point in branch_points],
            [1000200, 1000300, 1000400])
        self.assertTrue(all(
            line["event"] != "branch_point" or line["branch_id"]
            for line in lines))

    def test_dump_jsonl_survives_unwritable_target(self):
        trajectory = CommandTrajectory()
        # 不可写构造不能依赖 / 下的权限（root/容器内 /nonexistent-root 可建可
        # 写，原写法会假红并留垃圾）：把目标放进一个**已存在的普通文件**下面
        # —— mkdir(parents=True) 对「父路径是文件」抛 NotADirectoryError
        # （OSError 子类），任何用户下都成立。
        with tempfile.TemporaryDirectory() as tempdir:
            blocker = Path(tempdir) / "blocker"
            blocker.write_text("regular file", encoding="utf-8")
            result = trajectory.dump_jsonl(blocker / "trajectory.jsonl")
        self.assertIn("error", result)

    def test_annotate_delivery_rewrites_publish_clocks_and_marks_undelivered(self):
        # 时间对齐原则（修复 1）：已 publish 的点戳改写为真实 publish 墙钟；
        # newest-wins 顶替的点打 delivered=False（指令从未到达机械臂）；
        # 其他 chunk 与未列出的步骤不受影响；dump 落 delivered 字段。
        trajectory = CommandTrajectory(max_points=32)
        pose = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
        trajectory.reset(left_pose=pose, right_pose=pose,
                         left_gripper=0.0, right_gripper=0.0,
                         timestamp_unix_ms=1000000)
        for step in range(4):
            trajectory.append(
                left_pose=pose, right_pose=pose,
                left_gripper=0.0, right_gripper=0.0,
                source_chunk="chunk-a", source_step=step, control_dt_s=0.01,
                timestamp_unix_ms=1000100 + step * 10)
        trajectory.append(
            left_pose=pose, right_pose=pose,
            left_gripper=0.0, right_gripper=0.0,
            source_chunk="chunk-b", source_step=0, control_dt_s=0.01,
            timestamp_unix_ms=1000500)
        result = trajectory.annotate_delivery(
            source_chunk="chunk-a",
            published_by_step={0: 1000103, 1: 1000113, 3: 1000133},
            undelivered_steps={2},
        )
        self.assertEqual(result["republished_points"], 3)
        self.assertEqual(result["undelivered_points"], 1)
        points = trajectory.snapshot()
        # 已发布：戳 = 真实 publish 墙钟（≠ 入队时刻）。
        self.assertEqual(points[1].timestamp_unix_ms, 1000103)
        self.assertTrue(points[1].delivered)
        self.assertEqual(points[2].timestamp_unix_ms, 1000113)
        # 被顶替：戳保留入队时刻供事故对照，但 delivered=False —— 复盘
        # 不得再把这条指令当「执行过」。
        self.assertFalse(points[3].delivered)
        self.assertEqual(points[3].timestamp_unix_ms, 1000120)
        # chunk-a step3 在 published 里但未被列出的事实保持 delivered=True。
        self.assertTrue(points[4].delivered)
        self.assertEqual(points[4].timestamp_unix_ms, 1000133)
        # 其他 chunk 的点完全不动。
        self.assertEqual(points[5].timestamp_unix_ms, 1000500)
        self.assertTrue(points[5].delivered)
        with tempfile.TemporaryDirectory() as tempdir:
            target = Path(tempdir) / "trajectory.jsonl"
            trajectory.dump_jsonl(target)
            import json
            rows = [json.loads(line) for line in
                    target.read_text(encoding="utf-8").splitlines()
                    if json.loads(line)["event"] == "point"]
        delivered_flags = [(row["source_chunk"], row["source_step"],
                            row["delivered"]) for row in rows]
        self.assertIn(("chunk-a", 2, False), delivered_flags)
        self.assertIn(("chunk-a", 0, True), delivered_flags)


class ReplayControlTest(unittest.TestCase):
    def test_camera_totals_are_scoped_to_the_recording_window(self):
        baseline = {
            "streams": {"camera_front": {"pushed": 12000}},
            "selects": 500,
            "waits": 7,
            "callback_ms": 12.5,
        }
        current = {
            "streams": {"camera_front": {"pushed": 12090}},
            "selects": 530,
            "waits": 8,
            "callback_ms": 20.0,
            "available": True,
        }
        delta = ReplayMixin._camera_totals_delta(current, baseline)
        self.assertEqual(delta["streams"]["camera_front"]["pushed"], 90)
        self.assertEqual(delta["selects"], 30)
        self.assertEqual(delta["waits"], 1)
        self.assertEqual(delta["callback_ms"], 7.5)
        self.assertTrue(delta["available"])

    def test_continuous_control_moves_cursor_both_directions(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        backend = MockBackend()
        controller = ActionController(
            backend,
            SafetyConfig(
                replay_root=tempdir.name,
                replay_autostart=False,
                control_dt_default_s=0.01,
                endpoint_hold_timeout_s=0.0,
            ),
        )
        self.addCleanup(controller.close)
        controller.replay_start(window_s=30, sample_hz=5, clear_buffer=True)
        for index in range(30):
            point_pose = (index / 100.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
            controller.trajectory.append(
                left_pose=point_pose,
                right_pose=point_pose,
                left_gripper=1.0,
                right_gripper=1.0,
                source_chunk="chunk",
                source_step=index,
                control_dt_s=0.01,
            )
        started = controller.replay_control_start(request_id="test")
        self.assertTrue(started["active"])
        controller.replay_control_update(request_id="test", axis=-1.0)
        time.sleep(0.08)
        backwards = controller.replay_control_update(request_id="test", axis=0.0)
        self.assertLess(backwards["cursor_index"], started["cursor_index"])
        controller.replay_control_update(request_id="test", axis=1.0)
        time.sleep(0.08)
        forwards = controller.replay_control_update(request_id="test", axis=0.0)
        self.assertGreater(forwards["cursor_index"], backwards["cursor_index"])
        stopped = controller.replay_control_stop(request_id="test", reason="test")
        self.assertFalse(stopped["active"])
        self.assertGreater(backend.arm_command_count, 5)


class FakeBackend:
    name = "fake"

    def __init__(self):
        self.counter = 0
        self.last_timestamp = 0

    def get_rgb_obs(self):
        self.counter += 1
        # 每次读 = 相机交出一帧新的（真实链路 30Hz）。时间戳必须严格递增：
        # ReplayStore 按观测时间戳做同帧去重，同一毫秒内的连续两次读取不该被
        # 当成同一帧（2026-09-11 采样节拍修复）。
        timestamp = int(time.time() * 1000)
        if timestamp <= self.last_timestamp:
            timestamp = self.last_timestamp + 1
        self.last_timestamp = timestamp

        def image(name: str):
            return EncodedImageData(
                data=b"\xff\xd8" + f"{name}-{self.counter}".encode() + b"\xff\xd9",
                format="jpeg",
                frame_id=name,
                timestamp_unix_ms=timestamp,
            )

        return RobotRgbObservationData(
            timestamp_unix_ms=timestamp,
            camera_front=image("front"),
            camera_left=image("left"),
            camera_right=image("right"),
        )

    def get_state(self):
        arm = ArmStateData(
            end_pose=[0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
            gripper=float(self.counter),
            joints_pos=[0.0] * 6,
            joints_vel=[0.0] * 6,
            wrench_local=[0.0] * 6,
        )
        return RobotStateData(
            timestamp_unix_ms=int(time.time() * 1000),
            backend=self.name,
            left=arm,
            right=arm,
        )


class ReplayStoreTestBase(unittest.TestCase):
    """ReplayStore 共享夹具：临时根目录 + backend + 30s/64MB 回放窗。
    默认 FakeBackend @ 5Hz；子类以类属性覆写 backend 工厂与 sample_hz。"""

    backend_factory = FakeBackend
    sample_hz = 5.0

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.backend = self.backend_factory()
        self.store = ReplayStore(
            self.backend,
            root=self.tempdir.name,
            window_s=30.0,
            sample_hz=self.sample_hz,
            max_disk_mb=64.0,
        )
        self.addCleanup(self.store.close)


class ReplayStoreTest(ReplayStoreTestBase):
    def test_capture_pivot_uses_frame_production_time(self):
        # 时间对齐原则（修复 5）：样本权威时刻 = 观测帧产生时刻（三路相机头戳
        # max），不是「图像+状态读完之后」的本地采集墙钟——后者系统性晚。
        # 构造读取延迟 500ms 的观测：目录名/样本戳必须按帧产生时刻。
        obs_ts = int(time.time() * 1000) - 500

        def image(name):
            return EncodedImageData(
                data=b"\xff\xd8late\xff\xd9", format="jpeg", frame_id=name,
                timestamp_unix_ms=obs_ts,
            )

        with mock.patch.object(
            self.backend, "get_rgb_obs",
            return_value=RobotRgbObservationData(
                timestamp_unix_ms=obs_ts,
                camera_front=image("front"),
                camera_left=image("left"),
                camera_right=image("right"),
            ),
        ):
            self.store._capture()
        sample = self.store._samples[-1]
        self.assertEqual(sample.timestamp_unix_ms, obs_ts)
        self.assertTrue(sample.path.name.startswith(f"sample-{obs_ts}-"))

    def test_capture_pivot_falls_back_to_wall_clock_without_header(self):
        # 观测完全无头戳（旧 backend 零值）：枢轴回落采集墙钟——诚实兜底，
        # 样本内 observation_timestamp_source 如实标记（此处 mock 类无
        # 该属性，getattr 按默认 header→不改语义）。
        with mock.patch.object(
            self.backend, "get_rgb_obs",
            return_value=RobotRgbObservationData(
                timestamp_unix_ms=0,
                camera_front=EncodedImageData(
                    data=b"\xff\xd8z\xff\xd9", format="jpeg",
                    frame_id="front", timestamp_unix_ms=0),
                camera_left=EncodedImageData(
                    data=b"\xff\xd8z\xff\xd9", format="jpeg",
                    frame_id="left", timestamp_unix_ms=0),
                camera_right=EncodedImageData(
                    data=b"\xff\xd8z\xff\xd9", format="jpeg",
                    frame_id="right", timestamp_unix_ms=0),
            ),
        ):
            before = int(time.time() * 1000)
            self.store._capture()
            after = int(time.time() * 1000)
        sample = self.store._samples[-1]
        self.assertTrue(before <= sample.timestamp_unix_ms <= after)

    def test_timestamp_frame_and_range_are_read_from_robot_disk(self):
        for timestamp_s in (1000.0, 1001.0, 1002.0):
            with mock.patch("replay.time.time", return_value=timestamp_s):
                self.store._capture()

        status = self.store.status()
        self.assertEqual(status["sample_count"], 3)
        self.assertEqual(status["earliest_timestamp_unix_ms"], 1_000_000)
        self.assertEqual(status["latest_timestamp_unix_ms"], 1_002_000)
        self.assertGreater(status["disk_bytes"], 0)

        frame = self.store.get_frame(
            timestamp_unix_ms=1_002_000,
            offset_ms=-900,
        )
        self.assertEqual(frame["timestamp_unix_ms"], 1_001_000)
        self.assertEqual(frame["requested_delta_ms"], -100)
        self.assertIn(b"front-2", frame["images"]["camera_front"]["data"])
        self.assertEqual(frame["state"]["left"]["gripper"], 2.0)

        samples = list(
            self.store.stream(
                start_timestamp_unix_ms=1_001_000,
                duration_ms=1_000,
                max_samples=10,
            )
        )
        self.assertEqual(
            [sample["timestamp_unix_ms"] for sample in samples],
            [1_001_000, 1_002_000],
        )
        self.assertTrue(
            all((Path(self.tempdir.name) / "samples").iterdir())
        )

    def test_stopped_store_preserves_window_and_new_instance_indexes_it(self):
        with mock.patch("replay.time.time", return_value=2000.0):
            self.store._capture()
        self.store.stop(clear_buffer=False)
        preserved = self.store.status()
        self.assertEqual(preserved["sample_count"], 1)

        reopened = ReplayStore(
            self.backend,
            root=self.tempdir.name,
            window_s=30.0,
            sample_hz=5.0,
            max_disk_mb=64.0,
        )
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.status()["sample_count"], 1)
        reopened.stop(clear_buffer=True)
        self.assertEqual(reopened.status()["sample_count"], 0)

    def test_clear_detaches_immediately_and_purges_async(self):
        # 事故 brain-8966b69c → brain-d514eff0：上一 run 的 ~4000 样本目录曾让
        # 下一 run 的 StartReplay(clear_buffer=True) 在请求线程上同步 rmtree
        # ~18s，发车被整段卡死。修复后：in-memory 缓冲立刻清空（sample_count
        # 归零、调用立即返回），磁盘删除在后台线程异步完成。
        for _ in range(6):
            self.store._capture()
        self.assertEqual(self.store.status()["sample_count"], 6)
        samples_root = Path(self.store.samples_dir)
        before_dirs = {
            path.name for path in samples_root.iterdir()
            if path.name.startswith("sample-")
        }
        self.assertEqual(len(before_dirs), 6)

        self.store._clear_locked()
        # 关键断言：内存缓冲在清除返回时已清空（不等待磁盘删除）。
        self.assertEqual(list(self.store._samples), [])
        self.assertEqual(self.store.status()["sample_count"], 0)

        # 后台清扫最终把摘走的旧目录从盘上删掉（轮询上限防抖动）。
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            remaining = {
                path.name for path in samples_root.iterdir()
                if path.name.startswith("sample-") and path.name in before_dirs
            }
            if not remaining:
                break
            time.sleep(0.02)
        remaining = {
            path.name for path in samples_root.iterdir()
            if path.name.startswith("sample-") and path.name in before_dirs
        }
        self.assertEqual(remaining, set())

    def test_async_purge_skips_protected_sample(self):
        # 清除瞬间仍有读者（get_frame/stream 的 _protect）持有样本：该目录不被
        # 后台清扫误删、仍保留在内存缓冲里（未摘走）；其余被摘走并删除。
        for _ in range(3):
            self.store._capture()
        protected_sample = self.store._samples[0]
        self.store._protect([protected_sample])
        self.store._clear_locked()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not protected_sample.path.exists():
                break
            time.sleep(0.02)
        # 被保护的目录仍存在（跳过删除），且仍保留在内存缓冲里（未摘走）。
        self.assertTrue(protected_sample.path.exists())
        self.assertEqual(list(self.store._samples), [protected_sample])
        self.store._unprotect([protected_sample])
        shutil.rmtree(protected_sample.path, ignore_errors=True)

    def test_purge_waits_for_harvest_sentinel(self):
        # 平台拷帧期间（replay root 落 .harvesting 哨兵）清扫线程不得删样本；
        # 哨兵撤掉后恢复删除——保证「后台拷帧」与「下一 run 异步清扫」不竞态。
        for _ in range(3):
            self.store._capture()
        samples_root = Path(self.store.samples_dir)
        before = {
            path.name for path in samples_root.iterdir()
            if path.name.startswith("sample-")
        }
        self.assertEqual(len(before), 3)
        marker = samples_root.parent / ".harvesting"
        marker.write_text("", encoding="utf-8")
        try:
            self.store._clear_locked()
            # 内存缓冲已清空；哨兵存续期间盘上样本不删。
            self.assertEqual(list(self.store._samples), [])
            time.sleep(0.4)
            still = {
                path.name for path in samples_root.iterdir()
                if path.name.startswith("sample-") and path.name in before
            }
            self.assertEqual(still, before)
        finally:
            try:
                marker.unlink()
            except OSError:
                pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            remaining = {
                path.name for path in samples_root.iterdir()
                if path.name.startswith("sample-") and path.name in before
            }
            if not remaining:
                break
            time.sleep(0.02)
        self.assertEqual({
            path.name for path in samples_root.iterdir()
            if path.name.startswith("sample-") and path.name in before
        }, set())

    def test_background_start_and_stop(self):
        status = self.store.start(sample_hz=30.0, clear_buffer=True)
        self.assertTrue(status["running"])
        deadline = time.monotonic() + 2.0
        while self.store.status()["sample_count"] < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        stopped = self.store.stop(clear_buffer=False)
        self.assertFalse(stopped["running"])
        self.assertGreaterEqual(stopped["sample_count"], 2)


class JointsCurCaptureTest(ReplayStoreTestBase):
    # Gap1：joints_cur（关节电流/effort）血缘的落盘端：ArmStateData 带值时
    # sample.json 必须原样承载（native/bag 导出 JointState.effort 的唯一
    # 来源值），上游缺省时如实为空 []（不伪造零值）。

    def test_capture_persists_joints_cur(self):
        import json as _json
        cur = [0.11, 0.22, 0.33, 0.44, 0.55, 0.66]
        arm = ArmStateData(
            end_pose=[0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
            gripper=0.5,
            joints_pos=[1.0] * 6,
            joints_vel=[0.0] * 6,
            joints_cur=list(cur),
            wrench_local=[0.0] * 6,
        )
        state = RobotStateData(
            timestamp_unix_ms=int(time.time() * 1000),
            backend=self.backend.name,
            left=arm,
            right=arm,
        )
        with mock.patch.object(self.backend, "get_state",
                               return_value=state):
            self.store._capture()
        sample = self.store._samples[-1]
        payload = _json.loads(
            (sample.path / "sample.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["state"]["left"]["joints_cur"], cur)
        self.assertEqual(payload["state"]["right"]["joints_cur"], cur)

    def test_arm_state_without_joints_cur_defaults_empty(self):
        import json as _json
        self.store._capture()
        sample = self.store._samples[-1]
        payload = _json.loads(
            (sample.path / "sample.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["state"]["left"]["joints_cur"], [])


class ReplayStoreOwnershipTest(ReplayStoreTestBase):
    """录制会话归属（事故 run-6afee5c1a4bf 回归）：回放缓冲是进程级单例，
    上一 run 的并发收尾（幂等 StopReplay + 待机窗恢复 StartReplay(30s)）曾把
    下一 run 的 3600s 录制窗压回 30s、裁掉回看前 3.5 分钟帧。owner 语义：
    声明归属的 start 永远接管；匿名写与非持有者的 stop 在占用期一律 denied，
    采样/窗口/缓冲分毫不动；持有者自己 stop 即交还会话。"""

    def test_owner_start_takes_ownership_and_reports_it(self):
        status = self.store.start(owner="run-a")
        self.assertFalse(status.get("denied", False))
        self.assertEqual(status["owner"], "run-a")
        self.assertEqual(self.store.status()["owner"], "run-a")

    def test_owner_start_supersedes_previous_owner(self):
        # 新 run 发车（带归属）永远接管——前任已收尾/泄漏的会话由此回收。
        self.store.start(owner="run-a")
        status = self.store.start(window_s=3600.0, owner="run-b")
        self.assertFalse(status.get("denied", False))
        self.assertEqual(status["owner"], "run-b")
        self.assertEqual(status["window_s"], 3600.0)

    def test_anonymous_start_denied_while_owned(self):
        started = self.store.start(window_s=3600.0, sample_hz=30.0,
                                   owner="run-b")
        self.assertTrue(started["running"])
        # 上一 run 收尾的「恢复待机窗」形状：匿名 StartReplay(window_s=30)。
        denied = self.store.start(window_s=30.0)
        self.assertTrue(denied["denied"])
        self.assertEqual(denied["owner"], "run-b")
        # 对方会话分毫未动：窗口仍是 3600s、采样仍在跑。
        status = self.store.status()
        self.assertEqual(status["window_s"], 3600.0)
        self.assertEqual(status["sample_hz"], 30.0)
        self.assertTrue(status["running"])

    def test_anonymous_clear_denied_keeps_buffer(self):
        # 真实时刻直采（mock 到 1970 的旧帧会在 start 的 init 裁剪里被窗口正常
        # 裁掉，与归属无关）。
        self.store._capture()
        self.store.start(owner="run-a")
        denied = self.store.start(clear_buffer=True)  # 匿名 clear：打回
        self.assertTrue(denied["denied"])
        self.assertEqual(self.store.status()["sample_count"], 1)

    def test_foreign_and_anonymous_stop_denied_sampling_keeps_running(self):
        self.store.start(owner="run-b")
        for stop in (
            lambda: self.store.stop(),                      # 邻居收尾的幂等停
            lambda: self.store.stop(owner="run-a"),         # 非持有者停
        ):
            denied = stop()
            self.assertTrue(denied["denied"])
            self.assertEqual(denied["owner"], "run-b")
            self.assertTrue(denied["running"])
        self.assertTrue(self.store.status()["running"])

    def test_owner_stop_releases_session(self):
        self.store.start(owner="run-a")
        stopped = self.store.stop(owner="run-a")
        self.assertFalse(stopped.get("denied", False))
        self.assertEqual(stopped["owner"], "")
        # 交还后匿名链路（待机恢复/横向工具）恢复可用。
        restored = self.store.start(window_s=30.0)
        self.assertFalse(restored.get("denied", False))
        self.assertEqual(restored["window_s"], 30.0)

    def test_denied_controller_stop_skips_trajectory_dump(self):
        # stale 任务的 denied stop 不得 dump 轨迹——否则共享
        # trajectory.jsonl 会被覆盖成前任数据。
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        backend = MockBackend()
        controller = ActionController(
            backend,
            SafetyConfig(
                replay_root=tempdir.name,
                replay_autostart=False,
                control_dt_default_s=0.01,
                endpoint_hold_timeout_s=0.0,
            ),
        )
        self.addCleanup(controller.close)
        controller.replay_start(window_s=30, sample_hz=5,
                                clear_buffer=True, owner="run-a")
        denied = controller.replay_stop(clear_buffer=False, owner="run-b")
        self.assertTrue(denied["denied"])
        self.assertNotIn("trajectory_dump", denied)
        self.assertFalse(
            (Path(tempdir.name) / "trajectory.jsonl").exists())
        # 持有者自己的 stop 正常 dump。
        stopped = controller.replay_stop(clear_buffer=False, owner="run-a")
        self.assertFalse(stopped.get("denied", False))
        self.assertTrue(stopped["trajectory_dump"].get("path"))
        self.assertTrue(
            (Path(tempdir.name) / "trajectory.jsonl").exists())


class CaptureCadenceTest(ReplayStoreTestBase):
    """采样节拍与同帧去重（2026-09-11「相机链路丢帧」修复）。

    现场：相机源稳定 30Hz（camera-hub inbound front=29.7/left=30.0/right=30.0）、
    单样本落盘 0.3ms，但录下来的样本只有 25.8Hz、mp4 里 14% 的槽位是补出来的
    重复帧。旧循环 wait = period − 本轮耗时，把每轮的唤醒延迟都累加进周期。
    """

    @staticmethod
    def _observation(timestamp_ms):
        def image(name):
            return EncodedImageData(
                data=b"\xff\xd8x\xff\xd9", format="jpeg", frame_id=name,
                timestamp_unix_ms=timestamp_ms,
            )
        return RobotRgbObservationData(
            timestamp_unix_ms=timestamp_ms,
            camera_front=image("front"),
            camera_left=image("left"),
            camera_right=image("right"),
        )

    def test_same_camera_frame_is_not_stored_twice(self):
        with mock.patch.object(
            self.backend, "get_rgb_obs",
            side_effect=[self._observation(1000),
                         self._observation(1000),
                         self._observation(1033)],
        ):
            self.assertTrue(self.store._capture())
            self.assertFalse(self.store._capture())  # 同一帧：跳过
            self.assertTrue(self.store._capture())
        status = self.store.status()
        self.assertEqual(status["sample_count"], 2)
        self.assertEqual(status["duplicate_skipped"], 1)

    def test_duplicate_skip_never_reads_the_state(self):
        """去重放在读状态之前：没有新画面就不该碰 SDK 状态口。"""
        with mock.patch.object(
            self.backend, "get_rgb_obs",
            return_value=self._observation(2000),
        ), mock.patch.object(
            self.backend, "get_state", wraps=self.backend.get_state,
        ) as state_read:
            self.store._capture()
            self.store._capture()
        self.assertEqual(state_read.call_count, 1)

    def test_cadence_reports_percentiles_and_effective_rate(self):
        with self.store._lock:
            self.store._cadence.append((3.0, 1.0, 0.0))
            self.store._cadence.append((9.0, 31.0, 40.0))
            self.store._cadence.append((5.0, 2.0, 33.0))
        cadence = self.store.status()["cadence"]
        self.assertEqual(cadence["frames"], 3)
        self.assertEqual(cadence["body_ms_max"], 9.0)
        self.assertEqual(cadence["body_ms_p50"], 5.0)
        self.assertEqual(cadence["wake_latency_ms_p90"], 31.0)
        self.assertEqual(cadence["sample_interval_ms_p50"], 33.0)
        self.assertAlmostEqual(cadence["effective_hz"], 27.4, places=1)

    def test_running_store_records_cadence(self):
        """跑起来的采样线程必须留下节拍读数——它是「丢帧是否还在」的唯一真值。"""
        self.store.start(window_s=30.0, sample_hz=30.0, clear_buffer=True)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if (self.store.status().get("cadence") or {}).get("frames"):
                break
            time.sleep(0.02)
        status = self.store.stop()
        cadence = status["cadence"]
        self.assertTrue(cadence.get("frames"))
        self.assertIn("effective_hz", cadence)
        self.assertIn("duplicate_skipped", status)


class ReplayIdleCloseTest(unittest.TestCase):
    """待机回放不再常开（2026-09-11）。

    现场：待机窗每样本写三张 JPEG + 状态，30 Hz 实测 ≈6.8 MB/s（≈590 GB/天）
    全落在系统盘（KINGSTON OM8TAP4，QLC）上；而它的内容从不被消费——下一个 run
    以 clear_buffer=True 开窗，清掉的正是待机窗。修法：默认不开窗（配置
    replay_autostart=false、平台收尾不再恢复待机窗），并为匿名窗口加空闲自动
    收窗兜底。本组用例锁的就是「停采样 ≠ 丢数据」与「持有者窗口不受影响」。
    """

    def _store(self, *, idle_close_s, sample_hz=20.0):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        store = ReplayStore(
            FakeBackend(),
            root=tempdir.name,
            window_s=30.0,
            sample_hz=sample_hz,
            max_disk_mb=64.0,
            idle_close_s=idle_close_s,
        )
        self.addCleanup(store.close)
        return store, Path(tempdir.name)

    @staticmethod
    def _wait_for(predicate, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def test_anonymous_window_closes_after_idle(self):
        store, root = self._store(idle_close_s=0.2)
        store.start(window_s=30.0, sample_hz=20.0, clear_buffer=True)
        self.assertTrue(store.status()["running"])
        self.assertTrue(
            self._wait_for(lambda: not store.status()["running"]),
            "匿名窗口空闲后应自行停采样")
        status = store.status()
        self.assertEqual(status["idle_closed_count"], 1)
        self.assertGreater(status["self_stopped_unix_ms"], 0)
        self.assertEqual(status["idle_close_s"], 0.2)
        self.assertIsNone(store._thread)
        # 停采样 ≠ 丢数据：样本仍在盘上、仍可读（这就是 MCP 要的「刚才」）。
        self.assertGreater(status["sample_count"], 0)
        self.assertTrue(list((root / "samples").iterdir()))
        frame = store.get_frame(timestamp_unix_ms=0, offset_ms=0)
        self.assertIn("images", frame)
        # 盘上样本没被自动收窗删掉，盘占也不清零。
        self.assertGreater(store.status()["disk_bytes"], 0)

    def test_reads_keep_anonymous_window_alive(self):
        store, _ = self._store(idle_close_s=0.4)
        store.start(window_s=30.0, sample_hz=20.0, clear_buffer=True)
        self.assertTrue(self._wait_for(lambda: store.status()["sample_count"] > 0))
        deadline = time.monotonic() + 1.2   # 远超过 0.4s 空闲阈值
        while time.monotonic() < deadline:
            store.get_frame(timestamp_unix_ms=0, offset_ms=0)
            time.sleep(0.1)
        self.assertTrue(store.status()["running"], "有客户端在读就不该收窗")
        self.assertTrue(
            self._wait_for(lambda: not store.status()["running"]),
            "读停了以后才收窗")

    def test_owned_run_window_never_auto_closes(self):
        # run 期间平台从不读帧：用「无读取」判空闲会把正在录制的 run 掐断。
        store, _ = self._store(idle_close_s=0.1)
        store.start(window_s=3600.0, sample_hz=20.0, clear_buffer=True,
                    owner="run-a")
        time.sleep(0.6)
        status = store.status()
        self.assertTrue(status["running"])
        self.assertEqual(status["idle_closed_count"], 0)
        self.assertEqual(status["owner"], "run-a")
        store.stop(owner="run-a")

    def test_idle_close_disabled_keeps_window_open(self):
        store, _ = self._store(idle_close_s=0.0)
        store.start(window_s=30.0, sample_hz=20.0, clear_buffer=True)
        time.sleep(0.5)
        self.assertTrue(store.status()["running"])
        self.assertEqual(store.status()["idle_closed_count"], 0)

    def test_controller_wires_idle_close_config(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        controller = ActionController(
            MockBackend(),
            SafetyConfig(
                replay_root=tempdir.name,
                replay_autostart=False,
                replay_idle_close_s=120.0,
                control_dt_default_s=0.01,
                endpoint_hold_timeout_s=0.0,
            ),
        )
        self.addCleanup(controller.close)
        self.assertEqual(controller.replay._idle_close_s, 120.0)
        self.assertEqual(controller.replay.status()["idle_close_s"], 120.0)
        # 默认配置：匿名窗口 300s 空闲收窗；自动开窗默认关。
        self.assertEqual(SafetyConfig().replay_idle_close_s, 300.0)
        self.assertFalse(SafetyConfig().replay_autostart)


if __name__ == "__main__":
    unittest.main()
