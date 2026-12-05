#!/usr/bin/env python3
"""云端 rosbag-parse 标准 bag 导出（platform/standard_bag.py）单测。

钉死与 infra/rosbag-parse data_parse_ros2.py（git_tag v260908.01）对齐的契约：

1. 话题面：三路 CompressedImage（face/left/right，名称逐字）、双臂
   /{left,right}_arm/state/end_pose（PoseStamped）、/state/joint（JointState）、
   夹爪 Float64、wrench_ext_local（WrenchStamped）、/instruction_data（String）；
2. 时间戳：相机取 sample.json images[cam].timestamp_unix_ms（header.stamp），
   缺失回退样本观测时刻——与 parser 读取优先级一致；
3. 平台日志随包：.jsonl 一行一条（时间戳取行内 timestamp_unix_ms，缺失 +1ms
   保序）、整文件一条、超限分片；
4. 降级：rosbags 未安装 / 相机全缺失 → {"ok": False, "error"}，收割不沉；
5. tar 契约：内层目录名 == tar 文件名（data_parse_ros2.py extract_file 约定）。

rosbags / numpy 一律用内存级 stub（本测试不验证 CDR 序列化本身——那是 rosbags
库的职责；真机镜像的端到端对齐由收割后回归脚本对 data_parse_ros2.py 实跑）。
"""

import json
import os
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import standard_bag  # noqa: E402


# ---------------------------------------------------------------------------
# 内存级 rosbags / numpy stub：Message 类按名生成（kwargs 即字段），Writer 记录
# (connection, ns, raw)，serialize_cdr 落 JSON 方便断言。
# ---------------------------------------------------------------------------


class _Msg:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _MsgType:
    def __init__(self, name):
        self.name = name

    def __call__(self, **kwargs):
        msg = _Msg()
        msg.__dict__["__msgtype__"] = self.name
        msg.__dict__.update(kwargs)
        return msg


class _FakeTypestoreNs:
    def __init__(self):
        self.types = _TypestoreTypes()

    def serialize_cdr(self, msg, _msgtype):
        def default(value):
            if isinstance(value, (bytes, bytearray)):
                return {"bytes_len": len(value)}
            if isinstance(value, _Msg):
                return value.__dict__
            if isinstance(value, (list, tuple)):
                return [default(v) if isinstance(v, _Msg) else v for v in value]
            return str(value)
        return json.dumps(msg.__dict__, default=default).encode("utf-8")


class _TypestoreTypes:
    def __init__(self):
        self._cache = {}

    def __getitem__(self, name):
        if name not in self._cache:
            self._cache[name] = _MsgType(name)
        return self._cache[name]


class _FakeWriter:
    instances = []

    def __init__(self, path, version=9):
        self.path = str(path)
        self.version = version
        self.connections = {}      # topic -> msgtype
        self.writes = []           # (topic, ns, raw_bytes)
        os.makedirs(self.path, exist_ok=True)
        Path(self.path, "metadata.yaml").write_text("rosbag2_bagfile_information: {}\n")
        _FakeWriter.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def add_connection(self, topic, msgtype, typestore=None):
        self.connections[topic] = msgtype
        return topic

    def write(self, conn, ns, raw):
        self.writes.append((conn, int(ns), raw))


class _FakeStores:
    ROS2_HUMBLE = "ROS2_HUMBLE"


def _install_fake_rosbags(module_snapshot):
    rosbags_pkg = types.ModuleType("rosbags")
    rosbag2_mod = types.ModuleType("rosbags.rosbag2")
    rosbag2_mod.Writer = _FakeWriter
    typesys_mod = types.ModuleType("rosbags.typesys")
    typesys_mod.Stores = _FakeStores

    store = _FakeTypestoreNs()

    def get_typestore(_stores):
        return store

    typesys_mod.get_typestore = get_typestore
    rosbags_pkg.rosbag2 = rosbag2_mod
    rosbags_pkg.typesys = typesys_mod
    for key in ("rosbags", "rosbags.rosbag2", "rosbags.typesys"):
        module_snapshot[key] = sys.modules.get(key)
    sys.modules["rosbags"] = rosbags_pkg
    sys.modules["rosbags.rosbag2"] = rosbag2_mod
    sys.modules["rosbags.typesys"] = typesys_mod
    return store


def _install_fake_numpy():
    numpy_mod = types.ModuleType("numpy")
    numpy_mod.frombuffer = lambda buf, dtype=None: bytes(buf)
    numpy_mod.asarray = lambda seq, dtype=None: list(seq)
    numpy_mod.uint8 = "uint8"
    numpy_mod.float64 = "float64"
    snapshot = sys.modules.get("numpy")
    sys.modules["numpy"] = numpy_mod
    return snapshot


def _write_sample(pkg, name, ts_ms, obs_ms, images, state):
    sample_dir = Path(pkg, "frames", name)
    sample_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": 1,
        "timestamp_unix_ms": ts_ms,
        "observation_timestamp_unix_ms": obs_ms,
        "observation_timestamp_source": "header",
        "images": images,
        "state": state,
    }
    (sample_dir / "sample.json").write_text(json.dumps(doc))
    return sample_dir


def _jpeg(path, seed):
    (path).write_bytes(b"\xff\xd8\xff" + bytes([seed]) * 32)


def _state(ts_ms, joints_cur=None):
    arm = {
        "end_pose": [0.1, 0.2, 0.3, 0.0, 0.0, 0.0, 1.0],
        "gripper": 0.5,
        "joints_pos": [1, 2, 3, 4, 5, 6],
        "joints_vel": [0.1] * 6,
        "wrench_local": [1, 2, 3, 4, 5, 6],
    }
    if joints_cur is not None:
        arm["joints_cur"] = joints_cur
    return {"timestamp_unix_ms": ts_ms, "backend": "vendor_sdk",
            "timestamp_source": "header", "left": dict(arm), "right": dict(arm)}


def _images(front_ms, left_ms, right_ms):
    return {
        "camera_front": {"format": "jpeg", "frame_id": "head",
                         "timestamp_unix_ms": front_ms},
        "camera_left": {"format": "jpeg", "frame_id": "left",
                        "timestamp_unix_ms": left_ms},
        "camera_right": {"format": "jpeg", "frame_id": "right",
                         "timestamp_unix_ms": right_ms},
    }


class StandardBagExportTest(unittest.TestCase):
    def setUp(self):
        self._module_snapshot = {}
        self._store = _install_fake_rosbags(self._module_snapshot)
        self._numpy_snapshot = _install_fake_numpy()
        _FakeWriter.instances.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.pkg = self._tmp.name
        s1 = _write_sample(self.pkg, "sample-1000-000001", 1000, 1000,
                           _images(1001, 999, 1000), _state(1002))
        s2 = _write_sample(self.pkg, "sample-1100-000002", 1100, 1100,
                           _images(None, None, None), _state(1098))
        _jpeg(s1 / "camera_front.jpg", 1)
        _jpeg(s1 / "camera_left.jpg", 2)
        _jpeg(s1 / "camera_right.jpg", 3)
        _jpeg(s2 / "camera_front.jpg", 4)
        _jpeg(s2 / "camera_left.jpg", 5)
        _jpeg(s2 / "camera_right.jpg", 6)
        Path(self.pkg, "vla.log").write_text("hello vla log\n")
        Path(self.pkg, "robot_rpc.jsonl").write_text(
            json.dumps({"timestamp_unix_ms": 1005, "event": "a"}) + "\n"
            + json.dumps({"event": "no-ts"}) + "\n"
            + json.dumps({"timestamp_unix_ms": 1010, "event": "b"}) + "\n")
        Path(self.pkg, "vla_exit.json").write_text('{"rc": 0}')
        self.samples = [
            {"timestamp_unix_ms": 1000, "path": "frames/sample-1000-000001"},
            {"timestamp_unix_ms": 1100, "path": "frames/sample-1100-000002"},
        ]

    def tearDown(self):
        for key, value in self._module_snapshot.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
        if self._numpy_snapshot is None:
            sys.modules.pop("numpy", None)
        elif self._numpy_snapshot is not None:
            sys.modules["numpy"] = self._numpy_snapshot
        self._tmp.cleanup()

    def _build(self, **kwargs):
        params = dict(
            package_dir=self.pkg,
            task_id="run-test",
            instruction="pick the block",
            started_ms=900,
            samples=self.samples,
            episode={},
        )
        params.update(kwargs)
        return standard_bag.build_standard_bag(**params)

    def _writer(self):
        self.assertEqual(len(_FakeWriter.instances), 1)
        return _FakeWriter.instances[0]

    def _decoded(self, writer, topic):
        rows = []
        for conn, ns, raw in writer.writes:
            if conn == topic:
                rows.append((ns, json.loads(raw.decode("utf-8"))))
        return rows

    # 1. 完整导出：话题面/时间戳/tar 契约 -------------------------------------
    def test_full_export_topics_and_tar_contract(self):
        meta = self._build()
        self.assertTrue(meta["ok"], meta["error"])
        self.assertEqual(meta["bag_name"], "cerebellum_run-test")
        tar_path = Path(self.pkg, "cerebellum_run-test.tar")
        self.assertTrue(tar_path.is_file())
        with tarfile.open(tar_path) as archive:
            names = archive.getnames()
        self.assertTrue(any(n.startswith("cerebellum_run-test/") for n in names))

        writer = self._writer()
        expected = {
            "/camera_head_front/color/image_raw/compressed":
                "sensor_msgs/msg/CompressedImage",
            "/camera1/usb_cam1/image_raw/image_compressed":
                "sensor_msgs/msg/CompressedImage",
            "/camera3/usb_cam3/image_raw/image_compressed":
                "sensor_msgs/msg/CompressedImage",
            "/left_arm/state/end_pose": "geometry_msgs/msg/PoseStamped",
            "/right_arm/state/end_pose": "geometry_msgs/msg/PoseStamped",
            "/left_arm/state/joint": "sensor_msgs/msg/JointState",
            "/right_arm/state/joint": "sensor_msgs/msg/JointState",
            "/gripper/state/left": "std_msgs/msg/Float64",
            "/gripper/state/right": "std_msgs/msg/Float64",
            "/left_arm/wrench_ext_local": "geometry_msgs/msg/WrenchStamped",
            "/right_arm/wrench_ext_local": "geometry_msgs/msg/WrenchStamped",
            "/instruction_data": "std_msgs/msg/String",
        }
        for topic, msgtype in expected.items():
            self.assertEqual(writer.connections.get(topic), msgtype, topic)
        # 相机 header.stamp 用 images 元数据（1001ms），不是样本时刻（1000ms）。
        face = self._decoded(writer, "/camera_head_front/color/image_raw/compressed")
        self.assertEqual(len(face), 2)
        self.assertEqual(face[0][0], 1001 * 1_000_000)
        stamp = face[0][1]["header"]["stamp"]
        self.assertEqual(stamp["sec"], 1)
        self.assertEqual(stamp["nanosec"], 1_000_000)
        # 第二帧 images 时间戳缺失 → 回退样本观测时刻 1100ms。
        self.assertEqual(face[1][0], 1100 * 1_000_000)
        # pose/joint/gripper/wrench 数值与 state 一致。
        pose = self._decoded(writer, "/left_arm/state/end_pose")
        self.assertEqual(
            {k: pose[0][1]["pose"]["position"][k] for k in ("x", "y", "z")},
            {"x": 0.1, "y": 0.2, "z": 0.3})
        self.assertEqual(pose[0][0], 1002 * 1_000_000)
        joint = self._decoded(writer, "/left_arm/state/joint")
        self.assertEqual(joint[0][1]["position"], [1, 2, 3, 4, 5, 6])
        # Gap1：采样不设 joints_cur（上游客缺）→ effort 如实空，不伪造。
        self.assertEqual(joint[0][1]["effort"], [])
        wrench = self._decoded(writer, "/left_arm/wrench_ext_local")
        self.assertEqual(
            {k: wrench[0][1]["wrench"]["force"][k] for k in ("x", "y", "z")},
            {"x": 1.0, "y": 2.0, "z": 3.0})
        self.assertEqual(
            {k: wrench[0][1]["wrench"]["torque"][k] for k in ("x", "y", "z")},
            {"x": 4.0, "y": 5.0, "z": 6.0})
        grip = self._decoded(writer, "/gripper/state/left")
        self.assertEqual(grip[0][1]["data"], 0.5)
        # instruction 一次性、在 bag 起始处。
        inst = self._decoded(writer, "/instruction_data")
        self.assertEqual(len(inst), 1)
        self.assertEqual(inst[0][1]["data"], "pick the block")
        self.assertEqual(inst[0][0], 900 * 1_000_000)

    # 2. 日志随包：jsonl 逐行 + 时间戳提取 + 整文件 + 分片 --------------------
    def test_log_topics_streaming_and_chunking(self):
        meta = self._build()
        self.assertTrue(meta["ok"], meta["error"])
        writer = self._writer()
        rpc = self._decoded(writer, "/cerebellum/logs/robot_rpc")
        self.assertEqual(len(rpc), 3)
        # 无 ts 行按前一条 +1ms 保序：1005, 1006, 1010。
        self.assertEqual([ns for ns, _ in rpc],
                         [1005 * 1_000_000, 1006 * 1_000_000, 1010 * 1_000_000])
        vla = self._decoded(writer, "/cerebellum/logs/vla_log")
        self.assertEqual(len(vla), 1)
        self.assertIn("hello vla log", vla[0][1]["data"])
        exit_log = self._decoded(writer, "/cerebellum/logs/vla_exit")
        self.assertEqual(len(exit_log), 1)
        # 分片：把阈值压到 5 字节，vla.log 14 字符 → 3 片、+1ms 递增。
        original = standard_bag._LOG_CHUNK_BYTES
        standard_bag._LOG_CHUNK_BYTES = 5
        try:
            Path(self.pkg, "vla.log").write_text("abcdefghijklmn")
            _FakeWriter.instances.clear()
            meta = self._build()
            self.assertTrue(meta["ok"], meta["error"])
            writer = self._writer()
            chunks = self._decoded(writer, "/cerebellum/logs/vla_log")
            self.assertEqual([body["data"] for _, body in chunks],
                             ["abcde", "fghij", "klmn"])
            self.assertEqual(
                [ns for ns, _ in chunks],
                [chunks[0][0] + i * 1_000_000 for i in range(3)])
            self.assertEqual(meta["log_topics"]["/cerebellum/logs/vla_log"], 3)
        finally:
            standard_bag._LOG_CHUNK_BYTES = original

    # 3. mp4 兜底：JPEG 全无时从 mp4（stub _decode_mp4_frames）重建相机流 -----
    def test_mp4_fallback_rebuilds_camera_stream(self):
        for sample in Path(self.pkg, "frames").iterdir():
            for jpg in sample.glob("camera_*.jpg"):
                jpg.unlink()
        episode = {"cameras": {
            cam: {"t0_unix_ms": 1000, "fps": 10.0}
            for cam in ("front", "left", "right")}}
        # 出口检查是 mp4 文件存在；解码本体已被 stub，用空文件占位即可。
        for mp4 in ("front.mp4", "left.mp4", "right.mp4"):
            (Path(self.pkg, mp4)).write_bytes(b"")
        original = standard_bag._decode_mp4_frames
        standard_bag._decode_mp4_frames = (
            lambda path, t0, fps: [(b"\xff\xd8\xffAA", t0), (b"\xff\xd8\xffBB", t0 + 100)])
        try:
            meta = self._build(episode=episode)
        finally:
            standard_bag._decode_mp4_frames = original
        self.assertTrue(meta["ok"], meta["error"])
        writer = self._writer()
        for topic in ("/camera_head_front/color/image_raw/compressed",
                      "/camera1/usb_cam1/image_raw/image_compressed",
                      "/camera3/usb_cam3/image_raw/image_compressed"):
            rows = self._decoded(writer, topic)
            self.assertEqual(len(rows), 2, topic)
            self.assertEqual(rows[0][0], 1000 * 1_000_000)

    # 4. 降级路径：相机全缺 → error；rosbags 缺失 → error（收割不抛）-----------
    def test_no_camera_frames_is_error_not_exception(self):
        for sample in Path(self.pkg, "frames").iterdir():
            for jpg in sample.glob("camera_*.jpg"):
                jpg.unlink()
        meta = self._build()
        self.assertFalse(meta["ok"])
        self.assertIn("camera", meta["error"])

    def test_missing_rosbags_degrades(self):
        original = standard_bag._load_rosbags
        standard_bag._load_rosbags = lambda: None
        try:
            meta = self._build()
        finally:
            standard_bag._load_rosbags = original
        self.assertFalse(meta["ok"])
        self.assertIn("rosbags", meta["error"])


class StandardBagOptionalTopicsTest(unittest.TestCase):
    """Gap3: /instruction_runtime_event, /diversity_data, /take_over_data
    and the @TAKE_OVER_MODE@ naming marker (rosbag-parse
    docs/take_over_data_format.md v260908.01)."""

    def setUp(self):
        self._module_snapshot = {}
        self._store = _install_fake_rosbags(self._module_snapshot)
        self._numpy_snapshot = _install_fake_numpy()
        _FakeWriter.instances.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.pkg = self._tmp.name
        s1 = _write_sample(self.pkg, "sample-1000-000001", 1000, 1000,
                           _images(1001, 999, 1000), _state(1002))
        _jpeg(s1 / "camera_front.jpg", 1)
        _jpeg(s1 / "camera_left.jpg", 2)
        _jpeg(s1 / "camera_right.jpg", 3)
        self.samples = [
            {"timestamp_unix_ms": 1000, "path": "frames/sample-1000-000001"},
        ]

    def tearDown(self):
        for key, value in self._module_snapshot.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
        if self._numpy_snapshot is None:
            sys.modules.pop("numpy", None)
        elif self._numpy_snapshot is not None:
            sys.modules["numpy"] = self._numpy_snapshot
        self._tmp.cleanup()

    def _build(self, **kwargs):
        params = dict(
            package_dir=self.pkg,
            task_id="run-opt",
            instruction="pick the red cube",
            started_ms=900,
            samples=self.samples,
            episode={},
        )
        params.update(kwargs)
        return standard_bag.build_standard_bag(**params)

    def _decoded(self, topic):
        self.assertEqual(len(_FakeWriter.instances), 1)
        rows = []
        for conn, ns, raw in _FakeWriter.instances[0].writes:
            if conn == topic:
                rows.append((ns, json.loads(raw.decode("utf-8"))))
        return rows

    def test_instruction_runtime_event_covers_episode(self):
        meta = self._build()
        self.assertTrue(meta["ok"], meta["error"])
        events = self._decoded("/instruction_runtime_event")
        self.assertEqual(len(events), 1)
        payload = json.loads(events[0][1]["data"])
        self.assertEqual(payload["event_type"], "init_default")
        self.assertEqual(payload["instruction"], "pick the red cube")
        self.assertEqual(payload["effective_timestamp_ns"], 900 * 1_000_000)
        self.assertEqual(events[0][0], 900 * 1_000_000)

    def test_diversity_data_carries_business_tags(self):
        meta = self._build(metadata={
            "task": "grasp", "detail": "red", "operator_id": "op-7",
            "card_id": "", "grounding_id": None})
        self.assertTrue(meta["ok"], meta["error"])
        rows = self._decoded("/diversity_data")
        self.assertEqual(len(rows), 1)
        diversity = json.loads(rows[0][1]["data"])
        self.assertEqual(diversity["source"], "cerebellum")
        self.assertEqual(diversity["instruction"], "pick the red cube")
        self.assertEqual(diversity["task"], "grasp")
        self.assertEqual(diversity["detail"], "red")
        self.assertEqual(diversity["operator_id"], "op-7")
        self.assertNotIn("card_id", diversity)
        self.assertNotIn("grounding_id", diversity)
        self.assertNotIn("run_mode", diversity)

    def test_diversity_omitted_when_no_tags(self):
        meta = self._build(metadata={}, instruction="")
        self.assertTrue(meta["ok"], meta["error"])
        self.assertEqual(self._decoded("/diversity_data"), [])

    def _write_takeover(self):
        rows = [
            {"timestamp_unix_ms": 950, "task_id": "run-opt",
             "event": "takeover_requested", "session_id": "s1"},
            {"timestamp_unix_ms": 1200, "task_id": "run-opt",
             "event": "takeover_activated", "session_id": "s1",
             "active_at_unix_ms": 1200, "source": "native_quick"},
            {"timestamp_unix_ms": 1505, "task_id": "run-opt",
             "event": "takeover_resumed_model", "session_id": "s1",
             "teleop_stopped_at_unix_ms": 1500},
            # pending-but-cancelled: model never handed control; no segment.
            {"timestamp_unix_ms": 1600, "task_id": "run-opt",
             "event": "takeover_requested", "session_id": "s2"},
            {"timestamp_unix_ms": 1610, "task_id": "run-opt",
             "event": "takeover_cancelled", "session_id": "s2"},
        ]
        Path(self.pkg, "takeover.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n")

    def test_take_over_segments_and_naming_marker(self):
        self._write_takeover()
        meta = self._build(ended_ms=2000)
        self.assertTrue(meta["ok"], meta["error"])
        self.assertTrue(meta["bag_name"].endswith(
            standard_bag.TAKE_OVER_NAME_MARKER), meta["bag_name"])
        self.assertEqual(
            meta["take_over_sessions"],
            [{"begin_unix_ms": 1200, "end_unix_ms": 1500,
              "trigger_source": "native_quick"}])
        stream = [(json.loads(payload["data"]), ns)
                  for ns, payload in self._decoded("/take_over_data")]
        self.assertEqual(
            [item[0]["action"] for item in stream],
            ["start", "end", "start", "event", "end", "start", "end"])
        self.assertEqual(stream[0][0]["modeType"], "infer")
        self.assertEqual(stream[0][1], 900 * 1_000_000)
        self.assertEqual(stream[1][1], 1200 * 1_000_000)
        self.assertEqual(stream[2][0]["modeType"], "takeOver")
        self.assertEqual(stream[2][0]["triggerSource"], "native_quick")
        self.assertEqual(stream[2][1], 1200 * 1_000_000)
        self.assertEqual(stream[3][0]["eventType"], "human_take_over")
        self.assertEqual(stream[3][0]["result"], "entered_takeover")
        self.assertEqual(stream[4][1], 1500 * 1_000_000)
        self.assertEqual(stream[5][0]["modeType"], "infer")
        self.assertEqual(stream[5][1], 1500 * 1_000_000)
        self.assertEqual(stream[6][0]["modeType"], "infer")
        self.assertEqual(stream[6][1], 2000 * 1_000_000)

    def test_no_takeover_means_plain_naming(self):
        meta = self._build()
        self.assertTrue(meta["ok"], meta["error"])
        self.assertEqual(meta["bag_name"], "cerebellum_run-opt")
        self.assertNotIn("take_over_sessions", meta)
        self.assertEqual(self._decoded("/take_over_data"), [])

    def test_explicit_bag_name_not_renamed(self):
        self._write_takeover()
        meta = self._build(bag_name="custom-bag", ended_ms=2000)
        self.assertTrue(meta["ok"], meta["error"])
        self.assertEqual(meta["bag_name"], "custom-bag")
        self.assertTrue(self._decoded("/take_over_data"))

    def test_never_activated_sessions_yield_plain_bag(self):
        rows = [
            {"timestamp_unix_ms": 1100, "task_id": "run-opt",
             "event": "takeover_requested", "session_id": "s1"},
            {"timestamp_unix_ms": 1110, "task_id": "run-opt",
             "event": "takeover_failed", "session_id": "s1"},
        ]
        Path(self.pkg, "takeover.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n")
        meta = self._build(ended_ms=2000)
        self.assertTrue(meta["ok"], meta["error"])
        self.assertEqual(meta["bag_name"], "cerebellum_run-opt")
        self.assertEqual(self._decoded("/take_over_data"), [])

    def test_joints_cur_flows_to_joint_effort(self):
        # Gap1 outlet: sample states carrying joints_cur (recorded chain
        # now captures effort) must flow through to JointState.effort.
        s2 = _write_sample(
            self.pkg, "sample-1200-000003", 1200, 1200,
            _images(1200, 1200, 1200), _state(1200, joints_cur=[0.9] * 6))
        for i, cam in enumerate(("front", "left", "right")):
            _jpeg(s2 / ("camera_" + cam + ".jpg"), 10 + i)
        self.samples.append(
            {"timestamp_unix_ms": 1200, "path": "frames/sample-1200-000003"})
        meta = self._build()
        self.assertTrue(meta["ok"], meta["error"])
        joints = self._decoded("/left_arm/state/joint")
        self.assertEqual(joints[1][1]["effort"], [0.9] * 6)
        self.assertEqual(joints[1][1]["position"], [1, 2, 3, 4, 5, 6])


if __name__ == "__main__":
    unittest.main()


def test_standard_bag_keeps_source_provenance_without_duplicate_pixels(tmp_path):
    images = _images(1000, 1000, 1000)
    source_file = 'source_camera_front.rgb.lz4'
    images['camera_front'].update(source_file=source_file, source_format='rgb8+lz4',
                                  source_timestamp_unix_ns=1_000_000_123,
                                  optical_frame_id='front_optical')
    directory = _write_sample(tmp_path, 'sample-1000-000001', 1000, 1000, images, _state(1000))
    for camera in ('front', 'left', 'right'):
        _jpeg(directory / f'camera_{camera}.jpg', 1)
    (directory / source_file).write_bytes(b'not read by the standard bag')
    samples = [{'timestamp_unix_ms': 1000, 'path': 'frames/sample-1000-000001'}]

    messages, counts = standard_bag._collect_messages(str(tmp_path), samples, None)
    for _, topic, _, _ in standard_bag.CAMERA_SPECS:
        assert counts[topic] == 1
    assert not any(topic.startswith('/cerebellum/source/camera_') for topic in counts)
    source = next(payload for topic, _, payload in messages if topic == '/cerebellum/source/metadata')
    assert json.loads(source['data'])['images']['camera_front'] == images['camera_front']
    front = next(payload for topic, _, payload in messages if topic == standard_bag.CAMERA_SPECS[0][1])
    assert front['path'] == str(directory / 'camera_front.jpg')
    assert front['frame_id'] == 'front_optical'


def test_source_cdr_header_and_bag_time_preserve_nanoseconds(tmp_path):
    topic='/cerebellum/source/camera_front/image_raw'
    ns=1_000_000_123
    standard_bag._write_bag(str(tmp_path/'bag'),[(topic,1000,{'kind':'image','data':b'png',
        'format':'png','frame_id':'optical','timestamp_ns':ns})],'',0,_FakeTypestoreNs(),_FakeWriter)
    row=_FakeWriter.instances[-1].writes[0]
    assert row[1]==ns
    message=json.loads(row[2])
    assert message['header']['stamp']['sec']==1
    assert message['header']['stamp']['nanosec']==123
    assert message['format']=='png'


def test_archive_pacer_yields_between_work_batches():
    with (mock.patch.dict(os.environ, {"CEREBELLUM_FINALIZE_ARCHIVE_DUTY_CYCLE": "0.5"}),
          mock.patch.object(standard_bag.time, "monotonic", side_effect=[0, 0.01, 0.0625, 0.125]),
          mock.patch.object(standard_bag.time, "sleep") as sleep):
        pace = standard_bag.ArchivePacer()
        pace()
        sleep.assert_not_called()
        pace()
        sleep.assert_called_once_with(0.0625)


def test_bag_repair_defers_to_active_export(tmp_path):
    import standard_bag_repair

    with standard_bag.export_slot(tmp_path):
        repair = standard_bag_repair.repair_package(tmp_path, "run-busy")
    assert repair["action"] == "skip"
    assert "finalize active" in repair["detail"]
