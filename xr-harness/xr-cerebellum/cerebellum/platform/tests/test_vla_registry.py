"""Registry v2 tests: upsert/delete/validation of VLA backends + probe.

Run standalone:  PYTHONPATH=..:. python3 tests/test_vla_registry.py
The suite isolates state by pointing VLA_BACKENDS_PATH at a temp file BEFORE
importing the platform server module.

拆分注记（Step 2/4）：注册表本体已平移 vla_registry.py，重绑型补丁必须打在
vla_registry 模块全局上（server 侧仅剩 import 别名，重绑 server.VLA_BACKENDS_PATH
不再影响注册表读路径）。_active 仍在 server（任务运行态），删除保护按端点同款
形态即时读取传入。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PLATFORM = HERE.parent

_SEED_DOCUMENT = {
    "version": 2,
    "default": "default-vla",
    "backends": [
        {
            "id": "default-vla",
            "label": "Example VLA（WebSocket）",
            # RFC 5737 TEST-NET：测试夹具不携带任何真实部署地址。
            "uri": "ws://192.0.2.10:1145",
            "env_override": "VLA_BACKEND_URI",
            "transport": "harrix-msgpack",
            "rtc": False,
            "image_passing_mode": "base64",
            "action_horizon": 32,
            "skip_first_step": True,
            "preset": "wallx-dual-arm",
        }
    ],
}
_seed_path = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
json.dump(_SEED_DOCUMENT, _seed_path)
_seed_path.close()
os.environ["VLA_BACKENDS_PATH"] = _seed_path.name

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import data_sources.vla_registry as vla_registry  # noqa: E402
import server  # noqa: E402


def _read_registry() -> dict:
    with open(_seed_path.name, "r", encoding="utf-8") as handle:
        return json.load(handle)


class RegistryTestCase(unittest.TestCase):
    """每个用例显式重绑 vla_registry 全局并重建夹具。

    unittest discovery 会先 import 全部测试模块；因此“在 import 前设置 env”
    并不足以隔离——server/vla_registry 可能早已被另一模块放进 sys.modules。
    这里直接 patch 已导入的 vla_registry 模块的路径常量并清缓存，测试顺序
    不再影响注册表。
    """

    def setUp(self):
        Path(_seed_path.name).write_text(
            json.dumps(_SEED_DOCUMENT), encoding="utf-8")
        old_path = vla_registry.VLA_BACKENDS_PATH
        old_active_backend = server._active.get("vla_backend")
        vla_registry.VLA_BACKENDS_PATH = _seed_path.name
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None

        def restore():
            vla_registry.VLA_BACKENDS_PATH = old_path
            server._active["vla_backend"] = old_active_backend
            with vla_registry._VLA_BACKENDS_LOCK:
                vla_registry._VLA_BACKENDS_CACHE["key"] = None
                vla_registry._VLA_BACKENDS_CACHE["data"] = None

        self.addCleanup(restore)


class UpsertTests(RegistryTestCase):
    def tearDown(self):
        # 每个用例后清掉自建条目，保持注册表 = 只有 default-vla。
        try:
            vla_registry.delete_vla_backend("lab-4090")
        except ValueError:
            pass

    def test_create_custom_backend(self):
        entry = vla_registry.upsert_vla_backend(
            {
                "id": "lab-4090",
                "label": "张三的 4090",
                "uri": "ws://192.168.1.10:8000",
                "profile": {
                    "views": [
                        {"key": "cam_high", "source": "camera_front"},
                        {"key": "cam_wrist_l", "source": "camera_left"},
                    ],
                    "state": {"pose": "quat_xyzw"},
                    "task_first_frame": {
                        "enabled": True,
                        "source": "camera_front",
                    },
                },
            }
        )
        self.assertEqual(entry["id"], "lab-4090")
        self.assertEqual(entry["transport"], "harrix-msgpack")
        self.assertEqual(entry["image_passing_mode"], "base64")
        options = vla_registry.vla_backends()["options"]
        self.assertIn("lab-4090", {item["id"] for item in options})
        document = _read_registry()
        self.assertEqual(document["version"], 2)
        saved = next(
            item for item in document["backends"] if item["id"] == "lab-4090"
        )
        self.assertEqual(saved["profile"]["state"]["pose"], "quat_xyzw")

    def test_merge_update_preserves_omitted_fields(self):
        vla_registry.upsert_vla_backend(
            {
                "id": "lab-4090",
                "label": "张三的 4090",
                "uri": "ws://192.168.1.10:8000",
                "profile": {"state": {"pose": "quat_xyzw"}},
                "notes": "现场 A",
                "description": "双臂实验端点",
                "version": "ckpt-a",
                "capabilities": ["dual-arm", "images"],
            }
        )
        updated = vla_registry.upsert_vla_backend(
            {"id": "lab-4090", "uri": "ws://192.168.1.11:8000"}
        )
        self.assertEqual(updated["label"], "张三的 4090")
        self.assertEqual(updated["uri"], "ws://192.168.1.11:8000")
        self.assertEqual(updated["profile"]["state"]["pose"], "quat_xyzw")
        self.assertEqual(updated["notes"], "现场 A")
        self.assertEqual(updated["description"], "双臂实验端点")
        self.assertEqual(updated["version"], "ckpt-a")
        self.assertEqual(updated["capabilities"], ["dual-arm", "images"])

    def test_create_only_cannot_overwrite_existing_id_or_label(self):
        entry = {"create_only": True, "label": "New WALL", "uri": "ws://192.0.2.20:1145"}
        saved = vla_registry.upsert_vla_backend(entry)
        self.assertEqual(saved["id"], "new-wall")
        self.assertNotIn("create_only", saved)
        before = _read_registry()
        for changes in ({"label": "New WALL"}, {"label": "New-WALL"}, {"id": "different"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "已被使用"):
                vla_registry.upsert_vla_backend({**entry, **changes, "uri": "ws://192.0.2.21:1145"})
        self.assertEqual(_read_registry(), before)

    def test_metadata_is_normalized_and_legacy_note_is_accepted(self):
        entry = vla_registry.upsert_vla_backend(
            {
                "id": "lab-4090",
                "label": "  张三的 4090  ",
                "uri": "ws://192.168.1.10:8000",
                "note": "  legacy wiring  ",
                "description": "  可见的服务说明  ",
                "version": 2,
                "capabilities": [" dual-arm ", "dual-arm", " images "],
            }
        )
        self.assertEqual(entry["notes"], "legacy wiring")
        self.assertNotIn("note", entry)
        self.assertEqual(entry["description"], "可见的服务说明")
        self.assertEqual(entry["version"], "2")
        self.assertEqual(entry["capabilities"], ["dual-arm", "images"])

    def test_metadata_empty_values_clear_on_merge(self):
        vla_registry.upsert_vla_backend(
            {
                "id": "lab-4090",
                "label": "x",
                "uri": "ws://192.168.1.10:8000",
                "notes": "keep",
                "description": "keep",
                "version": "v1",
                "capabilities": ["rtc"],
            }
        )
        updated = vla_registry.upsert_vla_backend(
            {
                "id": "lab-4090",
                "notes": "",
                "description": "",
                "version": "",
                "capabilities": [],
            }
        )
        for key in ("notes", "description", "version", "capabilities"):
            self.assertNotIn(key, updated)

    def test_auto_id_for_new_entry(self):
        entry = vla_registry.upsert_vla_backend(
            {"label": "lab 4090 node", "uri": "ws://192.168.1.10:8000"}
        )
        self.assertTrue(vla_registry.VLA_BACKEND_ID_RE.match(entry["id"]))
        vla_registry.delete_vla_backend(entry["id"])

    def test_validation_rejects_bad_documents(self):
        invalid = [
            ({"label": "x", "uri": "http://a:1"}, "非 ws uri"),
            ({"label": "x", "uri": "ws://a:1", "transport": "grpc"}, "未知 transport"),
            ({"label": "x", "uri": "ws://a:1", "preset": "nope"}, "未知 preset"),
            ({"label": "x", "uri": "ws://a:1", "profile": {"views": []}}, "空 views"),
            (
                {
                    "label": "x",
                    "uri": "ws://a:1",
                    "profile": {"state": {"pose": "rot6d"}},
                },
                "未知 pose",
            ),
            ({"label": "", "uri": "ws://a:1"}, "空 label"),
            (
                {"id": "BAD ID!", "label": "x", "uri": "ws://a:1"},
                "非法 id",
            ),
            ({"label": "x", "uri": "ws://a:1", "notes": ["bad"]}, "notes 类型"),
            ({"label": "x", "uri": "ws://a:1", "description": {"bad": 1}}, "description 类型"),
            ({"label": "x", "uri": "ws://a:1", "capabilities": "rtc"}, "capabilities 类型"),
            ({"label": "x", "uri": "ws://a:1", "capabilities": [""]}, "空 capability"),
        ]
        for body, why in invalid:
            with self.subTest(why=why):
                with self.assertRaises(ValueError):
                    vla_registry.upsert_vla_backend(body)


class RegistryNormalizationTests(RegistryTestCase):
    def test_builtin_vla_endpoint_requires_explicit_environment(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(vla_registry.builtin_vla_backends(), [])
        with mock.patch.dict(os.environ, {"VLA_BACKEND_URI": "ws://model.example.test:9000"}):
            backend, = vla_registry.builtin_vla_backends()
        self.assertEqual(backend["id"], "default-vla")
        self.assertEqual(backend["uri"], "ws://model.example.test:9000")

    def test_empty_file_is_authoritative_and_clears_stale_default(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        empty_path = Path(temp_dir.name) / "empty.json"
        empty_path.write_text(
            json.dumps({"version": 2, "default": "default-vla", "backends": []}),
            encoding="utf-8",
        )
        old_volume = vla_registry.VLA_BACKENDS_VOLUME_PATH
        old_baked = vla_registry.VLA_BACKENDS_BAKED_PATH
        vla_registry.VLA_BACKENDS_PATH = str(empty_path)
        vla_registry.VLA_BACKENDS_VOLUME_PATH = str(empty_path.parent / "missing-volume.json")
        vla_registry.VLA_BACKENDS_BAKED_PATH = str(empty_path.parent / "missing-baked.json")
        self.addCleanup(setattr, vla_registry, "VLA_BACKENDS_VOLUME_PATH", old_volume)
        self.addCleanup(setattr, vla_registry, "VLA_BACKENDS_BAKED_PATH", old_baked)
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None
        self.addCleanup(vla_registry._VLA_BACKENDS_CACHE.update,
                        key=None, data=None)

        resolved = vla_registry.vla_backends()
        self.assertEqual(resolved["default"], "")
        self.assertEqual(resolved["options"], [])
        document = vla_registry.load_vla_registry_document()
        self.assertEqual(document["default"], "")

    def test_default_ignores_entries_without_effective_uri(self):
        document = {
            "version": 2,
            "default": "missing-uri",
            "backends": [
                {"id": "missing-uri", "label": "bad", "uri": ""},
                {"id": "usable", "label": "ok", "uri": "ws://a:1"},
            ],
        }
        normalized = vla_registry._normalize_registry_document(document)
        self.assertEqual(normalized["default"], "usable")


class ControlSummaryTests(RegistryTestCase):
    def tearDown(self):
        try:
            vla_registry.delete_vla_backend("lab-4090")
        except ValueError:
            pass

    def test_control_view_exposes_bounded_metadata_and_no_phantom_default(self):
        vla_registry.upsert_vla_backend(
            {
                "id": "lab-4090",
                "label": "lab",
                "uri": "ws://192.0.2.20:8000",
                "notes": "  wiring A  ",
                "description": "双臂服务",
                "version": 3,
                "capabilities": {"views": ["front"], "rtc": False},
            }
        )
        payload = server._control_vla_payload()
        self.assertEqual(payload["default"], "default-vla")
        self.assertIn("metadata", payload)
        self.assertEqual(payload["metadata"]["lab-4090"]["notes"], "wiring A")
        self.assertEqual(payload["metadata"]["lab-4090"]["version"], "3")
        option = next(item for item in payload["options"] if item["id"] == "lab-4090")
        self.assertEqual(option["notes"], "wiring A")
        self.assertNotIn("note", option)

    def test_control_view_empty_registry_default_is_empty(self):
        empty_path = Path(tempfile.mkdtemp()) / "empty.json"
        empty_path.write_text(
            json.dumps({"version": 2, "default": "default-vla", "backends": []}),
            encoding="utf-8",
        )
        old_volume = vla_registry.VLA_BACKENDS_VOLUME_PATH
        old_baked = vla_registry.VLA_BACKENDS_BAKED_PATH
        vla_registry.VLA_BACKENDS_PATH = str(empty_path)
        vla_registry.VLA_BACKENDS_VOLUME_PATH = str(empty_path.parent / "missing-volume.json")
        vla_registry.VLA_BACKENDS_BAKED_PATH = str(empty_path.parent / "missing-baked.json")
        self.addCleanup(setattr, vla_registry, "VLA_BACKENDS_VOLUME_PATH", old_volume)
        self.addCleanup(setattr, vla_registry, "VLA_BACKENDS_BAKED_PATH", old_baked)
        with vla_registry._VLA_BACKENDS_LOCK:
            vla_registry._VLA_BACKENDS_CACHE["key"] = None
            vla_registry._VLA_BACKENDS_CACHE["data"] = None
        self.addCleanup(vla_registry._VLA_BACKENDS_CACHE.update,
                        key=None, data=None)
        payload = server._control_vla_payload()
        self.assertEqual(payload["default"], "")
        self.assertEqual(payload["options"], [])
        self.assertEqual(payload["metadata"], {})


class DeleteTests(RegistryTestCase):
    def test_delete_and_missing(self):
        entry = vla_registry.upsert_vla_backend(
            {"id": "lab-4090", "label": "x", "uri": "ws://a:1"}
        )
        outcome = vla_registry.delete_vla_backend(entry["id"])
        self.assertEqual(outcome["deleted"], "lab-4090")
        with self.assertRaises(ValueError):
            vla_registry.delete_vla_backend("lab-4090")

    def test_cannot_delete_last_backend(self):
        with self.assertRaises(ValueError):
            vla_registry.delete_vla_backend("default-vla")

    def test_cannot_delete_backend_in_use(self):
        vla_registry.upsert_vla_backend(
            {"id": "lab-4090", "label": "x", "uri": "ws://a:1"}
        )
        old = server._active.get("vla_backend")
        server._active["vla_backend"] = "lab-4090"
        try:
            with self.assertRaises(ValueError):
                # /vla/backends/delete 端点同款调用形态：即时读
                # _active["vla_backend"] 传入（注册表模块不持有运行态）。
                vla_registry.delete_vla_backend(
                    "lab-4090",
                    str(server._active.get("vla_backend") or ""),
                )
        finally:
            server._active["vla_backend"] = old
            vla_registry.delete_vla_backend("lab-4090")


class ProbeTests(RegistryTestCase):
    def test_uri_validation(self):
        with self.assertRaises(ValueError):
            vla_registry.probe_vla_endpoint("http://a:1", "harrix-msgpack")
        with self.assertRaises(ValueError):
            vla_registry.probe_vla_endpoint("", "harrix-msgpack")

    def test_tcp_unreachable_reports_error(self):
        result = vla_registry.probe_vla_endpoint(
            "ws://127.0.0.1:1", "harrix-msgpack", timeout_s=1.0
        )
        self.assertFalse(result["ok"])
        self.assertFalse(result["tcp"]["ok"])
        self.assertIn("TCP", result["error"])

    def test_handshake_against_mock_harrix(self):
        import asyncio

        import msgpack

        import websockets

        async def scenario() -> tuple[int, dict]:
            async def handler(websocket):
                await websocket.send(
                    msgpack.packb(
                        {
                            "batch_enabled": True,
                            "model": "wall-x-mock",
                            "action_horizon": 32,
                            "action_dim": 26,
                        },
                        use_bin_type=True,
                    )
                )
                await websocket.recv()  # 探针只读 metadata 后断开

            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                port = srv.sockets[0].getsockname()[1]
                result = await asyncio.to_thread(
                    vla_registry.probe_vla_endpoint,
                    f"ws://127.0.0.1:{port}",
                    "harrix-msgpack",
                    3.0,
                )
                return port, result

        _, result = asyncio.run(scenario())
        self.assertTrue(result["ok"])
        self.assertTrue(result["handshake"]["ok"])
        self.assertEqual(result["model"], "wall-x-mock")
        self.assertEqual(result["action_horizon"], 32)
        self.assertEqual(result["action_dim"], 26)

    def test_inference_probe_splits_server_and_network(self):
        import asyncio

        import msgpack

        import websockets

        # 观测构造依赖 cerebellum_robot/Pillow（本测试环境未必有）；
        # 用罐头观测替身，wire 行为（发送/回包/拆分）才是本用例的对象。
        canned = {
            "state": {"follow1_pos": [0.0] * 7, "follow2_pos": [0.0] * 7},
            "views": {"camera_front": "QUJD"},
            "instruction": "probe",
        }

        async def scenario() -> dict:
            async def handler(websocket):
                await websocket.send(
                    msgpack.packb({"model": "wall-x-mock"}, use_bin_type=True))
                request = await websocket.recv()  # 推理探针的观测
                self.assertEqual(
                    msgpack.unpackb(request, raw=False)["instruction"], "probe")
                await websocket.send(
                    msgpack.packb(
                        {
                            "pred": {"follow1_pos": [[0.0] * 7] * 33,
                                     "follow2_pos": [[0.0] * 7] * 33},
                            "server_timing": {"infer_ms": 61.0, "queue_ms": 1.0},
                        },
                        use_bin_type=True,
                    )
                )

            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                port = srv.sockets[0].getsockname()[1]
                old = vla_registry._probe_observation
                # 2026-09-18：_probe_observation 接 profile 参数（按草稿配置
                # 构造观测）；罐头替身保持同签名。
                vla_registry._probe_observation = lambda profile: (canned, None)
                try:
                    return await asyncio.to_thread(
                        vla_registry.probe_vla_endpoint,
                        f"ws://127.0.0.1:{port}",
                        "harrix-msgpack",
                        3.0,
                    )
                finally:
                    vla_registry._probe_observation = old

        result = asyncio.run(scenario())
        self.assertTrue(result["ok"])
        inference = result["inference"]
        self.assertTrue(inference["ok"])
        self.assertEqual(inference["server_infer_ms"], 61.0)
        self.assertEqual(inference["queue_ms"], 1.0)
        # 网络开销 = 往返 − 推理 − 排队；loopback 下应接近 0 且非负。
        self.assertGreaterEqual(inference["network_ms"], 0.0)
        self.assertLess(inference["network_ms"], 500.0)
        self.assertEqual(inference["action_count"], 32)

    def test_inference_probe_surfaces_server_error(self):
        """服务端拒绝（缺键）必须带出原始报错——不能绿灯了事（2026-09-18 修）。

        Wall-X 形态：{"action": {}, "error": "'instruction'"}。旧行为只看
        follow1_pos 行数、从不查 error 字段——配置跑不通也显示「已连通」。
        """
        import asyncio

        import msgpack

        import websockets

        canned = {
            "state": {"follow1_pos": [0.0] * 7, "follow2_pos": [0.0] * 7},
            "views": {"camera_front": "QUJD"},
            "prompt": "probe",
        }

        async def scenario() -> dict:
            async def handler(websocket):
                await websocket.send(
                    msgpack.packb({"model": "wall-x-mock"}, use_bin_type=True))
                await websocket.recv()
                await websocket.send(
                    msgpack.packb(
                        {"action": {}, "error": "'instruction'"},
                        use_bin_type=True,
                    )
                )

            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                port = srv.sockets[0].getsockname()[1]
                old = vla_registry._probe_observation
                vla_registry._probe_observation = lambda profile: (canned, None)
                try:
                    return await asyncio.to_thread(
                        vla_registry.probe_vla_endpoint,
                        f"ws://127.0.0.1:{port}",
                        "harrix-msgpack",
                        3.0,
                        # 模拟用户草稿把指令键改成了 prompt。
                        True,
                        {"instruction": {"key": "prompt"}},
                    )
                finally:
                    vla_registry._probe_observation = old

        result = asyncio.run(scenario())
        # 握手层 ok（连通没问题），推理层必须如实报错并带键名。
        self.assertTrue(result["ok"])
        self.assertTrue(result["handshake"]["ok"])
        inference = result["inference"]
        self.assertFalse(inference["ok"])
        self.assertIn("服务端返回错误", inference["error"])
        self.assertIn("'instruction'", inference["error"])
        self.assertEqual(inference["server_missing_key"], "instruction")

    def test_inference_probe_validates_response_against_profile(self):
        """回包按当前 profile 走生产解析器：容器/键名不符 = 配置不符，报错。"""
        # 门控（2026-09-19 F3 修）：本用例断言的「配置不符必报错」依赖生产
        # 解析器 parse_response（cerebellum_robot.vla）；解析器缺失时探针走
        # 手工回退档（只数 follow1_pos 行数、不报错），断言必然失真。显式调
        # _vla_profile_validator() 补足 robot/src 的 sys.path 副作用，再探
        # 一遍 import——不可用则 skip，不靠套件里先前用例（如
        # test_handshake_against_mock_harrix）捎带触发副作用才能跑通。下面
        # mismatch/ok 两个 scenario 都走同一 scenario() 构造探针，门控一次
        # 即覆盖全部探针路径。
        vla_registry._vla_profile_validator()
        try:
            import cerebellum_robot.vla  # noqa: F401
        except ImportError:
            self.skipTest("cerebellum_robot 不可用（解析校验探针需要）")

        import asyncio

        import msgpack

        import websockets

        canned = {
            "state": {"follow1_pos": [0.0] * 7, "follow2_pos": [0.0] * 7},
            "views": {"camera_front": "QUJD"},
            "instruction": "probe",
        }

        async def scenario(profile, response) -> dict:
            async def handler(websocket):
                await websocket.send(
                    msgpack.packb({"model": "wall-x-mock"}, use_bin_type=True))
                await websocket.recv()
                await websocket.send(
                    msgpack.packb(response, use_bin_type=True))

            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                port = srv.sockets[0].getsockname()[1]
                old = vla_registry._probe_observation
                vla_registry._probe_observation = lambda profile_arg: (
                    canned, None)
                try:
                    return await asyncio.to_thread(
                        vla_registry.probe_vla_endpoint,
                        f"ws://127.0.0.1:{port}",
                        "harrix-msgpack",
                        3.0,
                        True,
                        profile,
                    )
                finally:
                    vla_registry._probe_observation = old

        # 草稿声明严格响应容器 output（非 pred：pred 缺失会退回顶层）；
        # 服务端把动作放在顶层 → 按本配置解析必须失败。
        mismatch = asyncio.run(scenario(
            {"response": {"container": "output"}},
            {"follow1_pos": [[0.0] * 7] * 33, "follow2_pos": [[0.0] * 7] * 33},
        ))
        self.assertTrue(mismatch["ok"])
        self.assertFalse(mismatch["inference"]["ok"])
        self.assertIn("回包与当前配置不符", mismatch["inference"]["error"])

        # 默认 profile + 正确 pred 容器 → 解析成功，action_count 按生产语义
        # （skip_first_step=True：33 行 − 1 首帧回显 = 32）。
        ok = asyncio.run(scenario(
            None,
            {"pred": {"follow1_pos": [[0.0] * 7] * 33,
                      "follow2_pos": [[0.0] * 7] * 33}},
        ))
        self.assertTrue(ok["inference"]["ok"])
        self.assertEqual(ok["inference"]["action_count"], 32)
        # 元数据缺 action_horizon 时用推理实测步数兜底（真发一拍才知道的数）。
        self.assertEqual(ok["action_horizon"], 32)

    def test_rtc_supported_only_when_declared(self):
        """rtc_supported 只认握手元数据显式声明；未声明 = False（不编数据）。"""
        import asyncio

        import msgpack

        import websockets

        async def scenario(metadata) -> dict:
            async def handler(websocket):
                await websocket.send(
                    msgpack.packb(metadata, use_bin_type=True))
                await websocket.recv()  # 探针读 metadata 后按需继续

            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                port = srv.sockets[0].getsockname()[1]
                return await asyncio.to_thread(
                    vla_registry.probe_vla_endpoint,
                    f"ws://127.0.0.1:{port}",
                    "harrix-msgpack",
                    3.0,
                    False,  # probe_inference=False：只测握手层
                )

        declared = asyncio.run(scenario(
            {"model": "m", "rtc": True}))
        self.assertTrue(declared["ok"])
        self.assertTrue(declared["rtc_supported"])

        caps = asyncio.run(scenario(
            {"model": "m", "capabilities": ["dual-arm", "rtc"]}))
        self.assertTrue(caps["rtc_supported"])

        # 旧 Wall-X 形态：只有 batch_enabled/model/env，探测不出 RTC。
        silent = asyncio.run(scenario(
            {"batch_enabled": True, "model": "wall-x", "env": "x2robot"}))
        self.assertTrue(silent["ok"])
        self.assertFalse(silent["rtc_supported"])

        # 当前 Wall-X：rtc 是协议对象，cb_rtc.enabled 为真。这是声明，不是猜测。
        declared_object = asyncio.run(scenario({
            "model": "wall-x",
            "rtc": {
                "protocol": "x2robot_client_dev",
                "version": 1,
                "rtc_mode": "training_time",
            },
            "cb_rtc": {"enabled": True, "mode": "training_time"},
        }))
        self.assertTrue(declared_object["rtc_supported"])

        opted_out = asyncio.run(scenario({
            "model": "wall-x",
            "rtc": {"protocol": "x2robot_client_dev", "enabled": False},
        }))
        self.assertFalse(opted_out["rtc_supported"])

        disabled = asyncio.run(scenario(
            {"model": "m", "rtc": False, "capabilities": ["rtc"]}))
        self.assertFalse(disabled["rtc_supported"])

    def test_probe_observation_follows_profile(self):
        """带 profile 的观测构造：键名/视图/首帧按草稿，状态维度随 pose。"""
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow 不可用（观测构造探针需要）")
        vla_registry._vla_profile_validator()
        try:
            import cerebellum_robot.vla  # noqa: F401
        except ImportError:
            self.skipTest("cerebellum_robot 不可用")

        profile = {
            "state": {"left_key": "left_arm", "right_key": "right_arm",
                      "pose": "quat_xyzw"},
            "views": [{"key": "front_cam", "source": "camera_front"}],
            "task_first_frame": {"enabled": True, "key": "frozen"},
            "instruction": {"key": "prompt", "task_key": "goal",
                            "prompt_variant": False},
        }
        observation, unavailable = vla_registry._probe_observation(profile)
        self.assertIsNone(unavailable)
        self.assertEqual(sorted(observation["state"]), ["left_arm", "right_arm"])
        # quat_xyzw → 每臂 8 维。
        self.assertEqual(len(observation["state"]["left_arm"]), 8)
        self.assertEqual(sorted(observation["views"]), ["front_cam", "frozen"])
        # instruction 键按 profile 改名；prompt_variant=false 不发该字段。
        self.assertIn("prompt", observation)
        self.assertNotIn("instruction", observation)
        self.assertNotIn("prompt_variant", observation)


def test_policy_reference_validation_matches_without_robot_import(monkeypatch):
    import pytest
    from cerebellum_robot.vla_profile import resolve_profile
    monkeypatch.setattr(vla_registry, '_vla_profile_validator', lambda: None)
    for units in ('native', 'normalized_01'):
        profile = {'pose_reference': 'init_ee_pose', 'gripper_convention': units,
                   **({'gripper_calibration': {'encoding': 'linear_opening', 'direction': 'positive_opens',
                       'arms': [{'closed': 0, 'open': 1}, {'closed': 0, 'open': 1}]}} if units == 'native' else {})}
        resolve_profile(profile)
        vla_registry.validate_vla_profile_document({'profile': profile})
    for profile in ({'pose_reference': 'init_ee_pose'},
                    {'pose_reference': 'world_guess'},
                    {'pose_reference': 'init_ee_pose', 'gripper_convention': 'guess'},
                    {'pose_reference': 'native', 'gripper_convention': 'normalized_01'}):
        with pytest.raises(ValueError):
            resolve_profile(profile)
        with pytest.raises(ValueError):
            vla_registry.validate_vla_profile_document({'profile': profile})


def test_connection_probe_can_encode_explicit_policy_reference_without_device_reads():
    for units in ('native', 'normalized_01'):
        profile = {'pose_reference': 'init_ee_pose', 'gripper_convention': units,
                   **({'gripper_calibration': {'encoding': 'linear_opening', 'direction': 'positive_opens',
                       'arms': [{'closed': 0, 'open': 1}, {'closed': 0, 'open': 1}]}} if units == 'native' else {})}
        observation, unavailable = vla_registry._probe_observation(profile)
        assert unavailable is None
        assert observation['state']['follow1_pos'] == [.30, .15, .20, 0, 0, 0, .05]
        assert len(observation['views']) == 3


if __name__ == "__main__":
    unittest.main()
