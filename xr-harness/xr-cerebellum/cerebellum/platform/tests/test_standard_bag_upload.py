#!/usr/bin/env python3
"""standard bag 上传通道（platform/standard_bag_upload.py）单测。

钉死 Gap2 决策面：

1. 厂商上传队列不认非自家 bag（实证）→ 自研通道读独立配置；
2. 未配置 → ok=False + 明确报错（501 语义，路由层区分）；
3. tar 缺失 → ok=False（导出/上传两段独立失败）；
4. presigned_url_template：{bag_name} 替换 + urllib 流式 PUT + 状态码语义；
5. oss 模式未装 oss2 → ImportError 路径明确报错；
6. 每次尝试落 standard_bag_upload.jsonl 审计（含失败）。
"""

import io
import json
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import standard_bag_upload as upload  # noqa: E402


class _FakeResponse:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body

    def read(self, limit=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class StandardBagUploadTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self._tmp.name)
        (self.pkg / "cerebellum_run-x.tar").write_bytes(b"tar-bytes-123")

    def tearDown(self):
        self._tmp.cleanup()

    def _env_config(self, value):
        return mock.patch.dict(
            "os.environ",
            {"CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG": value}, clear=False)

    def _audit_rows(self):
        path = self.pkg / "standard_bag_upload.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in
                path.read_text().splitlines() if line.strip()]

    def test_missing_tar_is_error_not_exception(self):
        with self._env_config("/nonexistent/none.json"):
            result = upload.upload_standard_bag(str(self.pkg), "no-such-bag")
        self.assertFalse(result["ok"])
        self.assertIn("missing", result["error"])
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["bag_name"], "no-such-bag")

    def test_unconfigured_is_explicit_error(self):
        with self._env_config(""), mock.patch.object(upload.os.path, "isfile") as probe:
            self.assertEqual(upload.resolve_upload_config(), (None, ""))
            probe.assert_not_called()
        with self._env_config(str(self.pkg / "missing.json")), mock.patch(
                "urllib.request.urlopen") as network:
            result = upload.upload_standard_bag(str(self.pkg), "cerebellum_run-x")
            network.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("未配置", result["error"])
        self.assertEqual(self._audit_rows()[-1]["transport"], "")

    def test_blank_template_does_not_contact_a_service(self):
        template = Path(__file__).resolve().parents[2] / "configs" / "standard_bag.json.example"
        self.assertTrue(all(value == "" for value in json.loads(template.read_text()).values()))
        with self._env_config(str(template)), mock.patch("urllib.request.urlopen") as network:
            result = upload.upload_standard_bag(str(self.pkg), "cerebellum_run-x")
            network.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("未配置", result["error"])

    def test_oss_key_uses_only_the_configured_prefix(self):
        file_name = "cerebellum_run-x.tar"
        self.assertEqual(upload._oss_key({}, file_name), file_name)
        self.assertEqual(upload._oss_key({"prefix": "/my/project/"}, file_name),
                         "my/project/" + file_name)

    def test_invalid_mode_is_config_error(self):
        cfg_path = self.pkg / "cfg.json"
        cfg_path.write_text(json.dumps({"mode": "carrier-pigeon"}))
        with self._env_config(str(cfg_path)):
            result = upload.upload_standard_bag(
                str(self.pkg), "cerebellum_run-x")
        self.assertFalse(result["ok"])
        self.assertIn("mode", result["error"])

    def test_invalid_json_config_is_error(self):
        cfg_path = self.pkg / "cfg.json"
        cfg_path.write_text("{ not json")
        with self._env_config(str(cfg_path)):
            result = upload.upload_standard_bag(
                str(self.pkg), "cerebellum_run-x")
        self.assertFalse(result["ok"])
        self.assertIn("无效", result["error"])

    def test_presigned_url_streams_and_substitutes(self):
        cfg = {"mode": "presigned_url_template",
               "url_template": "https://cloud.example/private-marker/{bag_name}?signature=test-marker"}
        seen = {}

        def fake_urlopen(request, timeout=0):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["length"] = request.headers.get("Content-length")
            data = request.data
            seen["body"] = data.read() if hasattr(data, "read") else bytes(data)
            return _FakeResponse(200, b"OK")

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = upload.upload_standard_bag(
                str(self.pkg), "cerebellum_run-x", config=cfg)
        self.assertTrue(result["ok"], result)
        self.assertEqual(seen["url"],
                         "https://cloud.example/private-marker/cerebellum_run-x?signature=test-marker")
        self.assertEqual(seen["method"], "PUT")
        self.assertEqual(seen["length"], "13")
        self.assertEqual(seen["body"], b"tar-bytes-123")
        self.assertEqual(result["status"], 200)
        row = self._audit_rows()[-1]
        self.assertTrue(row["ok"])
        self.assertEqual(row["transport"], "presigned_url")
        self.assertEqual(result["remote"], "https://cloud.example")
        self.assertEqual(row["remote"], result["remote"])
        self.assertNotIn("private-marker", json.dumps(row))
        self.assertNotIn("test-marker", json.dumps(row))

    def test_presigned_http_error_surfaces_status(self):
        cfg = {"mode": "presigned_url_template",
               "url_template": "https://cloud.example/{bag_name}"}
        import urllib.error

        def fake_urlopen(request, timeout=0):
            raise urllib.error.HTTPError(
                request.full_url, 403, "Forbidden", None, io.BytesIO(request.full_url.encode()))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = upload.upload_standard_bag(
                str(self.pkg), "cerebellum_run-x", config=cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 403)
        self.assertEqual(result["error"], "http 403")
        self.assertNotIn("cerebellum_run-x", result["error"])
        self.assertEqual(self._audit_rows()[-1]["error"], "http 403")

    def test_oss_without_sdk_is_clear_failure(self):
        cfg = {"mode": "oss", "endpoint": "https://oss-cn-x.aliyuncs.com",
               "bucket": "b", "access_key_id": "a", "access_key_secret": "s"}
        with mock.patch.dict(sys.modules, {"oss2": None}):
            result = upload.upload_standard_bag(
                str(self.pkg), "cerebellum_run-x", config=cfg)
        # sys.modules["oss2"] = None 触发 import 报 ModuleNotFoundError；
        # 其余环境无外网连接，任何失败路径都落在清晰 error 上。
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"])
        self.assertEqual(result["transport"], "oss")

    def test_oss_missing_fields_rejected_before_import(self):
        cfg = {"mode": "oss", "endpoint": "", "bucket": "b"}
        result = upload.upload_standard_bag(
            str(self.pkg), "cerebellum_run-x", config=cfg)
        self.assertFalse(result["ok"])
        self.assertIn("endpoint", result["error"])


class StsModeTests(unittest.TestCase):
    """sts 通道（2026-09-16 打通厂商同款临时凭证）：fetch 契约、多格式解析、
    进程内缓存与 upload_standard_bag 的 mode 分派。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self.tmp.name) / "pkg"
        self.pkg.mkdir()
        (self.pkg / "cerebellum_run-x.tar").write_bytes(b"z" * 64)
        # 每例独立缓存（模块级 _STS_CACHE 会跨例残留）。
        upload._STS_CACHE.update({"sig": None, "auth": None, "refresh_after": 0.0})

    def tearDown(self):
        upload._STS_CACHE.update({"sig": None, "auth": None, "refresh_after": 0.0})
        self.tmp.cleanup()

    def test_parse_expiration_formats(self):
        self.assertGreater(
            upload._parse_sts_expiration("2026-09-16T12:00:00Z"),
            1789000000)
        self.assertIsNone(upload._parse_sts_expiration("garbage"))
        self.assertIsNone(upload._parse_sts_expiration(""))

    def test_fetch_sts_auth_parses_multiformat_and_caches(self):
        calls = []

        class _FakeResp:
            status = 200

            def read(self):
                return json.dumps({
                    "AccessKeyId": "ak", "AccessKeySecret": "sk",
                    "SecurityToken": "tok",
                    "Expiration": "2099-01-01T00:00:00Z"}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append(json.loads(req.data.decode()))
            return _FakeResp()

        cfg = {"endpoint": "https://oss.example", "bucket": "b",
               "sts_service_url": "http://sts/x",
               "role_access_key_id": "rak", "role_access_key_secret": "rsk"}
        # 开发机无 oss2：注入最小 StsAuth 替身（只验契约与缓存，不触网络 SDK）。
        import types as _types
        fake_oss2 = _types.SimpleNamespace(
            StsAuth=lambda ak, sk, tok: ("sts-auth", ak, tok))
        with mock.patch.dict(sys.modules, {"oss2": fake_oss2}), \
             mock.patch.object(urllib.request, "urlopen",
                               side_effect=fake_urlopen):
            auth1 = upload._fetch_sts_auth(cfg)
            auth2 = upload._fetch_sts_auth(cfg)
        # 契约对齐厂商 sts_credentials_fetcher：body 是 access_key_id/secret。
        self.assertEqual(calls[0],
                         {"access_key_id": "rak", "access_key_secret": "rsk"})
        self.assertIs(auth1, auth2)  # 未过期直接用进程内缓存
        self.assertEqual(len(calls), 1)

    def test_fetch_sts_auth_requires_full_config(self):
        with self.assertRaises(ValueError):
            upload._fetch_sts_auth({"endpoint": "e", "bucket": "b"})

    def test_fetch_sts_auth_rejects_missing_credentials(self):
        class _FakeResp:
            def read(self):
                return json.dumps({"code": 200, "data": {}}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        cfg = {"endpoint": "https://oss.example", "bucket": "b",
               "sts_service_url": "http://sts/x",
               "role_access_key_id": "rak", "role_access_key_secret": "rsk"}
        with mock.patch.object(urllib.request, "urlopen",
                               return_value=_FakeResp()):
            with self.assertRaises(ValueError) as ctx:
                upload._fetch_sts_auth(cfg)
        self.assertIn("missing credentials", str(ctx.exception))

    def test_upload_dispatches_sts_transport(self):
        cfg = {"mode": "sts", "endpoint": "https://oss.example", "bucket": "b",
               "sts_service_url": "http://sts/x",
               "role_access_key_id": "rak", "role_access_key_secret": "rsk",
               "prefix": "cerebellum/"}
        with mock.patch.object(upload, "_fetch_sts_auth",
                               return_value=object()) as fetch, \
             mock.patch.object(upload, "_oss_upload",
                               return_value={"ok": True, "status": 200,
                                             "oss_key": "cerebellum/cerebellum_run-x.tar"}):
            result = upload.upload_standard_bag(
                str(self.pkg), "cerebellum_run-x", config=cfg)
        fetch.assert_called_once_with(cfg)
        self.assertTrue(result["ok"])
        self.assertEqual(result["transport"], "sts")
        self.assertEqual(result["remote"],
                         "oss://b/cerebellum/cerebellum_run-x.tar")


class MultipartUploadTests(unittest.TestCase):
    """自写分片循环（替代 oss2.resumable_upload）：厂商 STS 不授 ListParts，
    resumable 第一步对账就 403——本路径不得调 list_parts/依赖对账。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tar = Path(self.tmp.name) / "bag.tar"
        self.tar.write_bytes(bytes(range(256)) * 4096)  # 1MB

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_oss2_modules(self):
        """无 oss2 的开发机：注入最小 oss2.models.PartInfo 替身。"""
        import types as _types
        oss2_mod = _types.ModuleType("oss2")
        models = _types.ModuleType("oss2.models")

        class PartInfo:
            def __init__(self, part_number, etag):
                self.part_number, self.etag = part_number, etag

        models.PartInfo = PartInfo
        oss2_mod.models = models
        return mock.patch.dict(sys.modules,
                               {"oss2": oss2_mod, "oss2.models": models})

    def _fake_bucket(self, log):
        class _Part:
            def __init__(self, upload_id):
                self.upload_id = upload_id

        class _Result:
            etag = "etag"

        class _Bucket:
            def init_multipart_upload(self, key):
                log.append(("init", key))
                return _Part("uid-1")

            def upload_part(self, key, uid, number, chunk):
                log.append(("part", number, len(chunk)))
                return _Result()

            def complete_multipart_upload(self, key, uid, parts):
                log.append(("complete", len(parts)))

            def abort_multipart_upload(self, key, uid):
                log.append(("abort",))

            def put_object(self, key, fh, **kwargs):
                log.append(("put",))

        return _Bucket()

    def test_small_file_single_put(self):
        log = []
        upload._oss_multipart_upload(
            self._fake_bucket(log), None, "k", str(self.tar),
            part_size=2 * 1024 * 1024)
        self.assertEqual([op[0] for op in log], ["put"])

    def test_large_file_parts_with_progress(self):
        log = []
        seen = []
        with self._fake_oss2_modules():
            upload._oss_multipart_upload(
                self._fake_bucket(log), None, "k", str(self.tar),
                part_size=256 * 1024, progress_cb=lambda c, t: seen.append((c, t)))
        ops = [op[0] for op in log]
        self.assertEqual(ops[0], "init")
        self.assertEqual(ops[-1], "complete")
        self.assertEqual(ops.count("part"), 4)  # 1MB / 256KB
        self.assertEqual(seen[-1], (self.tar.stat().st_size,
                                    self.tar.stat().st_size))
        self.assertTrue(all(c <= t for c, t in seen))

    def test_failure_returns_state_with_partial_ledger(self):
        """中途失败：不抛异常，返回 ok=False + 已完成分片账本（供续传）；
        不再 abort（STS 策略拒之，孤儿分片由 OSS 生命周期收敛）。"""
        log = []
        etag = [0]

        class _Failing:
            def init_multipart_upload(self, key):
                return type("U", (), {"upload_id": "u"})()

            def upload_part(self, key, uid, number, chunk):
                etag[0] += 1
                if number == 2:
                    raise RuntimeError("boom")
                return type("R", (), {"etag": f"e{number}"})()

            def abort_multipart_upload(self, *a, **k):
                log.append("abort")

        with self._fake_oss2_modules():
            state = upload._oss_multipart_upload(
                _Failing(), None, "k", str(self.tar), part_size=256 * 1024)
        self.assertFalse(state["ok"])
        self.assertFalse(state["cancelled"])
        self.assertIn("boom", state["error"])
        self.assertEqual(state["upload_id"], "u")
        self.assertEqual(state["parts"], [[1, "e1"]])   # 已传分片留在账本
        self.assertEqual(log, [])                        # 不 abort

    def test_cancel_check_stops_at_part_boundary(self):
        gate = {"cancel": False}

        class _Bucket:
            def init_multipart_upload(self, key):
                return type("U", (), {"upload_id": "u"})()

            def upload_part(self, key, uid, number, chunk):
                if number == 3:
                    gate["cancel"] = True   # 第 3 片边界用户取消
                return type("R", (), {"etag": f"e{number}"})()

        with self._fake_oss2_modules():
            state = upload._oss_multipart_upload(
                _Bucket(), None, "k", str(self.tar), part_size=256 * 1024,
                cancel_check=lambda: gate["cancel"])
        self.assertTrue(state["cancelled"])
        self.assertFalse(state["ok"])
        # 第 3 片传完置位 → 第 4 片边界停：账本 1-3 片。
        self.assertEqual(state["parts"],
                         [[1, "e1"], [2, "e2"], [3, "e3"]])
        self.assertEqual(state["consumed_bytes"], 3 * 256 * 1024)

    def test_resume_ledger_skips_done_parts(self):
        uploads = []

        class _Bucket:
            def init_multipart_upload(self, key):
                uploads.append(("init", key))
                return type("U", (), {"upload_id": "u2"})()

            def upload_part(self, key, uid, number, chunk):
                uploads.append(("part", number))
                return type("R", (), {"etag": f"e{number}"})()

            def complete_multipart_upload(self, key, uid, parts):
                uploads.append(("complete", len(parts.part_info if hasattr(parts, 'part_info') else parts)))

        # 1/4 两片已有账本：只传 3/4，complete 带全量 4 片。
        with self._fake_oss2_modules():
            state = upload._oss_multipart_upload(
                _Bucket(), None, "k", str(self.tar), part_size=256 * 1024,
                resume={"upload_id": "u1", "parts": [[1, "e1-old"], [2, "e2-old"]]})
        self.assertTrue(state["ok"])
        self.assertEqual(state["upload_id"], "u1")       # 复用原 upload_id
        self.assertNotIn(("init", "k"), uploads)         # 不重新 init
        self.assertEqual([n for op, n in uploads if op == "part"], [3, 4])
        self.assertEqual(state["parts"],
                         [[1, "e1-old"], [2, "e2-old"], [3, "e3"], [4, "e4"]])


class SettingsPrefixOverrideTest(unittest.TestCase):
    """系统设置「上传目标目录」覆盖链（2026-09-16 建制）：
    非空设置只覆盖 config["prefix"]（桶/凭证永远来自配置文件）；
    未设置时使用文件 prefix，二者皆空时上传到桶根。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _write_config(self, cfg):
        path = Path(self._tmp.name) / "cfg.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)

    def _env_config(self, value):
        return mock.patch.dict(
            "os.environ",
            {"CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG": value}, clear=False)

    def test_override_replaces_prefix_keeps_bucket_and_mode(self):
        path = self._write_config({"mode": "sts", "bucket": "b",
                                   "prefix": "file_prefix/"})
        with self._env_config(path), mock.patch.object(
                upload, "_settings_prefix_override", return_value="ui/dir/"):
            config, _ = upload.resolve_upload_config()
        self.assertEqual(config["prefix"], "ui/dir/")
        self.assertEqual(config["bucket"], "b")
        self.assertEqual(config["mode"], "sts")

    def test_empty_setting_keeps_file_prefix(self):
        path = self._write_config({"mode": "oss", "prefix": "file_prefix/"})
        with self._env_config(path), mock.patch.object(
                upload, "_settings_prefix_override", return_value=None):
            config, _ = upload.resolve_upload_config()
        self.assertEqual(config["prefix"], "file_prefix/")

    def test_settings_read_failure_silently_falls_back(self):
        # settings_store 导入被掐（sys.modules 置 None → ImportError）→ 不干预。
        with mock.patch.dict(sys.modules, {"data_sources.settings_store": None}):
            self.assertIsNone(upload._settings_prefix_override())

    def test_settings_value_normalized_or_empty(self):
        fake = mock.Mock()
        fake._settings_snapshot.return_value = {"upload_prefix": " a/b/ "}
        with mock.patch.dict(sys.modules, {"data_sources.settings_store": fake}), \
                mock.patch("data_sources.settings_store", fake):
            self.assertEqual(upload._settings_prefix_override(), "a/b/")
        fake._settings_snapshot.return_value = {"upload_prefix": ""}
        with mock.patch.dict(sys.modules, {"data_sources.settings_store": fake}), \
                mock.patch("data_sources.settings_store", fake):
            self.assertIsNone(upload._settings_prefix_override())
        fake._settings_snapshot.side_effect = RuntimeError("boom")
        with mock.patch.dict(sys.modules, {"data_sources.settings_store": fake}), \
                mock.patch("data_sources.settings_store", fake):
            self.assertIsNone(upload._settings_prefix_override(),
                              "快照爆炸也要静默回落，上传链路不被设置面拖死")


if __name__ == "__main__":
    unittest.main()
