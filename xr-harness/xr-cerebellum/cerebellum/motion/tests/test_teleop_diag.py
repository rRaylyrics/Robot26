"""teleop_diag.py 的无 ROS 单测：队列/writer/摘要/失败清理的纯逻辑面。

tap 节点（rclpy）部分不在这里测——本机开发环境无 rclpy（check-cerebellum.sh
基线），start() 会走「失败清理」路径返回 None；这本身就是被测行为之一。
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import teleop_diag  # noqa: E402


class TeleopDiagRecorderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teleop-diag-test-")
        self.rec = teleop_diag.TeleopDiagRecorder(diag_dir=self.tmp)

    def tearDown(self):
        self.rec.stop("teardown")
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def _start(self):
        # 跳过 rclpy：只测记录器本体（_ensure_tap 单独 mock 掉）
        with mock.patch.object(self.rec, "_ensure_tap"):
            info = self.rec.start({"request_id": "test-req", "takeover": False})
        self.assertIsNotNone(info)
        return info

    def test_start_writes_meta_and_returns_file(self):
        info = self._start()
        self.assertTrue(os.path.isfile(info["file"]))
        with open(info["file"], "r", encoding="utf-8") as fh:
            head = json.loads(fh.readline())
        self.assertEqual(head["type"], "meta")
        self.assertEqual(head["request_id"], "test-req")
        self.assertFalse(head["takeover"])
        self.assertIn("mpose_L", head["channels"])

    def test_record_stop_writes_summary_with_hz(self):
        self._start()
        t0 = int(time.time() * 1000)
        for i in range(200):  # 200 样本
            self.rec.record("mpose_L", t0 + i * 5, t0 + i * 5 - 1, [0.1, 0.2, 0.3])
        summary = self.rec.stop("unit-test")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["reason"], "unit-test")
        self.assertEqual(summary["by_channel"]["mpose_L"]["n"], 200)
        # 文件里能逐行读回
        lines = []
        with open(summary["file"], "r", encoding="utf-8") as fh:
            for line in fh:
                lines.append(json.loads(line))
        self.assertEqual(lines[0]["type"], "meta")
        data = [l for l in lines if l.get("c") == "mpose_L"]
        self.assertEqual(len(data), 200)
        self.assertEqual(data[0]["v"], [0.1, 0.2, 0.3])
        self.assertEqual(data[0]["h"], t0 - 1)
        self.assertEqual(lines[-1]["type"], "summary")
        # 停后 is_active = False，record 静默丢弃
        self.assertFalse(self.rec.is_active)
        self.rec.record("mpose_L", t0, t0, [9.9])
        self.assertIsNone(self.rec.stop("again"))

    def test_record_ignores_when_not_started(self):
        self.rec.record("mpose_L", 1, 1, [0.0])  # 不抛、不计
        self.assertFalse(self.rec.is_active)
        self.assertIsNone(self.rec.stop("never-started"))

    def test_start_idempotent_while_active(self):
        first = self._start()
        second = self.rec.start({"request_id": "other"})
        self.assertEqual(second.get("already_active"), True)
        self.assertEqual(second["file"], first["file"])
        self.rec.stop("done")

    def test_channel_whitelist_env(self):
        with mock.patch.dict(
                os.environ,
                {"CEREBELLUM_MOTION_TELEOP_DIAG_CHANNELS": "mpose_L,sjoint_R"}):
            channels = self.rec.channels()
        self.assertEqual(channels, ("mpose_L", "sjoint_R"))

    def test_disabled_by_env(self):
        with mock.patch.dict(
                os.environ, {"CEREBELLUM_MOTION_TELEOP_DIAG": "0"}):
            self.assertIsNone(self.rec.start({}))

    def test_size_cap_stops_recording_not_raises(self):
        rec = teleop_diag.TeleopDiagRecorder(
            diag_dir=self.tmp, max_mb=16.0)  # 16MB = 下限
        with mock.patch.object(rec, "_ensure_tap"):
            rec.start({})
        big = [0.123456] * 7
        # 写到超限（16MB ≈ 每行 ~90B → 需要 ~19 万行；直接灌 250000 条）
        for i in range(250_000):
            if not rec.is_active:
                break
            rec.record("mpose_L", 1000 + i, 999 + i, big)
        rec.stop("size-test")
        # 超限后 is_active 变 False（录制停了）且不抛
        self.assertFalse(rec.is_active)


class HookTests(unittest.TestCase):
    """TeleopRpcMixin 的诊断钩子（无 rclpy：start 失败必须无痕）。"""

    def _backend(self):
        from backend.teleop_rpc_mixin import TeleopRpcMixin

        class _Fake(TeleopRpcMixin):
            _teleop_task_kind = "pure"

        return _Fake()

    def test_start_failure_leaves_no_file_and_is_silent(self):
        be = self._backend()
        tmp = tempfile.mkdtemp(prefix="teleop-diag-hook-")
        with mock.patch.dict(
                os.environ,
                {"CEREBELLUM_MOTION_TELEOP_DIAG_DIR": tmp}):
            # rclpy 缺失 → start 失败 → 文件被清理、钩子不抛
            be._teleop_diag_hook(1, takeover=False, request_id="hook-1")
            self.assertEqual(os.listdir(tmp), [])
        os.rmdir(tmp)

    def test_stop_hook_without_recorder_is_noop(self):
        be = self._backend()
        be._teleop_diag_stop_hook("nothing")  # 不抛即通过

    def test_disabled_env_skips_recorder_creation(self):
        be = self._backend()
        with mock.patch.dict(
                os.environ, {"CEREBELLUM_MOTION_TELEOP_DIAG": "0"}):
            be._teleop_diag_hook(1, takeover=False, request_id="off")
        self.assertIsNone(getattr(be, "_teleop_diag_recorder", None))


class DiagChannelBindingTests(unittest.TestCase):
    """诊断通道表来自**机器档案**（M2 2026-09-17）。

    这个 tap 原先自带 16 条厂商话题字面量，与 profile 的绑定各写一遍——换机器要对
    两处。现在话题/消息类型从档案解析，本组钉四件事：

    1. 解析结果与迁移前的字面量表**逐条一致**（搬家没改行为）；
    2. 诊断通道名（产物里的公开词汇）没有变；
    3. 源码里不再有厂商话题字面量；
    4. 本机没有 ROS2 话题时**跳过并说明原因**，不静默少录。
    """

    # 迁移前 teleop_diag._TOPICS 的**原件**（只读对照）。
    MIGRATION_BASELINE = {
        "mpose_L": "/master_left_arm/end_pose",
        "mpose_R": "/master_right_arm/end_pose",
        "mtrig_L": "/master_left_gripper/joint_states",
        "mtrig_R": "/master_right_gripper/joint_states",
        "scmd_L": "/left_arm_cartesian_controller/pose_cmd",
        "scmd_R": "/right_arm_cartesian_controller/pose_cmd",
        "sgcmd_L": "/left_gripper_controller/commands",
        "sgcmd_R": "/right_gripper_controller/commands",
        "sjoint_L": "/left_arm/joint_states",
        "sjoint_R": "/right_arm/joint_states",
        "spose_L": "/left_arm/end_pose",
        "spose_R": "/right_arm/end_pose",
        "sgripfb_L": "/left_gripper/joint_states",
        "sgripfb_R": "/right_gripper/joint_states",
        "swrench_L": "/left_arm/wrench_ext_local",
        "swrench_R": "/right_arm/wrench_ext_local",
    }
    # 迁移前的消息类型（核对 wire type 声明没写错）。
    MIGRATION_MSG_CLASSES = {
        "mpose_L": "PoseStamped", "mtrig_L": "JointState",
        "scmd_L": "PoseStamped", "sgcmd_L": "Float64MultiArray",
        "sjoint_L": "JointState", "spose_L": "PoseStamped",
        "sgripfb_L": "JointState", "swrench_L": "WrenchStamped",
    }

    def setUp(self):
        teleop_diag._TOPIC_CACHE = None

    def tearDown(self):
        teleop_diag._TOPIC_CACHE = None

    def test_topics_match_migration_baseline(self):
        report = teleop_diag.diag_channel_report()
        self.assertEqual(report["topics"], self.MIGRATION_BASELINE)

    def test_msg_classes_match_migration_baseline(self):
        topics, _skipped = teleop_diag._resolve_channel_table()
        for diag, expected in self.MIGRATION_MSG_CLASSES.items():
            self.assertEqual(topics[diag][1], expected, diag)

    def test_all_sixteen_channels_are_available_on_the_desktop_profile(self):
        report = teleop_diag.diag_channel_report()
        self.assertEqual(sorted(report["available"]),
                         sorted(self.MIGRATION_BASELINE))
        self.assertEqual(report["skipped"], {})

    def test_diag_channel_names_are_unchanged(self):
        """产物契约：JSONL 里的通道名不许变（离线对账脚本按它读）。"""
        self.assertEqual(
            tuple(teleop_diag._DIAG_CHANNELS),
            ("mpose_L", "mpose_R", "mtrig_L", "mtrig_R",
             "scmd_L", "scmd_R", "sgcmd_L", "sgcmd_R",
             "sjoint_L", "sjoint_R", "spose_L", "spose_R",
             "sgripfb_L", "sgripfb_R", "swrench_L", "swrench_R"))

    def test_default_channels_exclude_wrench(self):
        self.assertEqual(teleop_diag._DEFAULT_CHANNELS,
                         tuple(n for n in teleop_diag._DIAG_CHANNELS
                               if not n.startswith("swrench")))

    def test_source_carries_no_vendor_topic_literals(self):
        """源码级不变量：这个文件里不许再有厂商话题字面量。"""
        source = (Path(__file__).resolve().parents[1] / "teleop_diag.py"
                  ).read_text(encoding="utf-8")
        for literal in self.MIGRATION_BASELINE.values():
            self.assertNotIn(literal, source, literal)

    def test_http_machine_skips_channels_with_a_reason(self):
        """HTTP 网关机：有绑定但走 http（本 tap 订不了）；没绑定的说"没有绑定"。

        两种情况都必须**有原因**——不静默少录。
        """
        with mock.patch.dict(os.environ, {"XR_HARNESS_MACHINE": "gateway-http"}):
            report = teleop_diag.diag_channel_report()
        self.assertEqual(report["available"], [])
        self.assertEqual(len(report["skipped"]), 16)
        for name, reason in report["skipped"].items():
            self.assertTrue("http" in reason or "没有" in reason,
                            f"{name}: {reason}")
        # 网关机没有主臂 ⇒ 主臂四路"没有绑定"；从臂/夹爪有绑定但走 http
        self.assertIn("没有", report["skipped"]["mpose_L"])
        self.assertIn("http", report["skipped"]["spose_L"])

    def test_recorder_channel_list_is_empty_on_a_non_ros2_machine(self):
        with mock.patch.dict(os.environ, {"XR_HARNESS_MACHINE": "gateway-http"}):
            recorder = teleop_diag.TeleopDiagRecorder(diag_dir="/tmp")
            self.assertEqual(recorder.channels(), ())


if __name__ == "__main__":
    unittest.main()
