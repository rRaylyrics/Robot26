"""XR-Harness(大脑)接入配置端点(GET/POST /xr-harness、POST /xr-harness/probe)语义。

账本两层:平台 JSON(持久;GET 只回 Key 尾号不回明文)+ 拉起器 env 文件
(三个 XR_MODEL_* 键同步,其余行不动)。总开关打开要求 URL/模型名齐备;
probe 是探测动作不是资源:探不通也 200(ok=False + 可读原因)。

保存会把模型配置增量同步到 XR-Harness v2 settings；setUp 一律打桩，
测试绝不能碰开发机或生产机上真实的 v2 服务。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT.parent / "motion"))

import server  # noqa: E402


class XrHarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.config_path = str(Path(self.tmpdir.name) / "xr_harness.json")
        self.env_path = str(Path(self.tmpdir.name) / "brain-launcher.env")
        # v2 runtime settings 桩:默认「成功」;所有保存用例因此零网络。
        self.runtime_stub = mock.MagicMock(
            return_value={"ok": True, "mode": "v2-settings",
                          "brain_running": True, "bridge_running": True}
        )
        patchers = [
            mock.patch.object(server, "XRH_CONFIG_PATH", self.config_path),
            mock.patch.object(server, "XRH_ENV_PATH", self.env_path),
            mock.patch.object(server, "_xr_harness_apply_runtime", self.runtime_stub),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _save(self, **body):
        payload, code = server._post_xr_harness(body)
        return code, payload

    def test_save_persists_and_syncs_env(self):
        code, payload = self._save(
            auto_launch=True,
            model_base_url="http://sz-infer.example/v1",
            model_name="kimi-k3",
            model_api_key="sk-abcdef99",
        )
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        # 账本落盘
        cfg = server._xr_harness_load()
        self.assertTrue(cfg["auto_launch"])
        self.assertEqual(cfg["model_api_key"], "sk-abcdef99")
        # env 同步三键,600 权限
        env_text = Path(self.env_path).read_text(encoding="utf-8")
        self.assertIn("XR_MODEL_BASE_URL=http://sz-infer.example/v1", env_text)
        self.assertIn("XR_MODEL_NAME=kimi-k3", env_text)
        self.assertIn("XR_MODEL_API_KEY=sk-abcdef99", env_text)

    def test_public_never_returns_plain_key(self):
        self._save(model_api_key="sk-secret-1234")
        public = server._xr_harness_public(server._xr_harness_load())
        self.assertTrue(public["api_key_set"])
        self.assertEqual(public["api_key_tail"], "1234")
        self.assertNotIn("sk-secret-1234", json.dumps(public))

    def test_env_sync_preserves_other_lines_and_updates(self):
        Path(self.env_path).write_text(
            "# 拉起器环境\nXR_MODEL_BASE_URL=http://old/v1\nXR_CEREBELLUM_URL=https://127.0.0.1:5006\nexport XR_MODEL_API_KEY=sk-old\n",
            encoding="utf-8",
        )
        self._save(model_base_url="http://new/v1", model_name="kimi-k3")
        env_text = Path(self.env_path).read_text(encoding="utf-8")
        # 旧键被替换、其余行原样保留、export 前缀归一为裸 KEY=VALUE
        self.assertIn("XR_MODEL_BASE_URL=http://new/v1", env_text)
        self.assertNotIn("http://old/v1", env_text)
        self.assertIn("XR_CEREBELLUM_URL=https://127.0.0.1:5006", env_text)
        # 未提交的键不动:旧 Key 行保留(缺省=保持,不替操作员清空)
        self.assertIn("XR_MODEL_API_KEY=sk-old", env_text)

    def test_omitted_key_is_kept_empty_string_clears(self):
        self._save(model_api_key="sk-keep-me-7777")
        self._save(model_name="other-model")  # 未带 key 字段
        self.assertEqual(server._xr_harness_load()["model_api_key"], "sk-keep-me-7777")
        self._save(model_api_key="")  # 显式空串=清除
        self.assertEqual(server._xr_harness_load()["model_api_key"], "")
        self.assertFalse(server._xr_harness_public(server._xr_harness_load())["api_key_set"])

    def test_validate_rejects_auto_launch_without_url_or_name(self):
        code, payload = self._save(auto_launch=True)
        self.assertEqual(code, 400)
        self.assertIn("URL", payload["error"])
        code, payload = self._save(auto_launch=True, model_base_url="http://x/v1")
        self.assertEqual(code, 400)
        self.assertIn("模型名", payload["error"])
        # 关掉开关时允许留空(先存配置再决定启用)
        code, payload = self._save(auto_launch=False, model_base_url="not-a-url")
        self.assertEqual(code, 400)  # URL 形不对仍拒
        code, _payload = self._save(auto_launch=False, model_base_url="", model_name="")
        self.assertEqual(code, 200)

    def test_files_inherit_volume_dir_ownership(self):
        # 平台在容器里是 root:写出的账本/env 必须 chown 回数据卷属主,
        # 否则拉起器(宿主机 xr 用户)读不动自己的 brain-launcher.env。
        import os

        self._save(model_name="kimi-k3", model_api_key="sk-owner-1")
        dir_st = os.stat(self.tmpdir.name)
        for path in (self.config_path, self.env_path):
            f_st = os.stat(path)
            if os.geteuid() == 0 or os.stat(path).st_uid == dir_st.st_uid:
                self.assertEqual(f_st.st_uid, dir_st.st_uid, path)
                self.assertEqual(f_st.st_gid, dir_st.st_gid, path)

    def test_probe_unreachable_is_200_with_readable_error(self):
        self._save(model_base_url="http://127.0.0.1:1/v1", model_api_key="sk-x")
        payload, code = server._xr_harness_probe(timeout_s=2)
        self.assertEqual(code, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("不可达", payload["error"])

    def test_probe_reports_model_listed(self):
        import http.server
        import threading as th

        paths = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                body = json.dumps({"data": [{"id": "kimi-k3"}]}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = th.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self._save(
            model_base_url=(f"http://127.0.0.1:{httpd.server_port}"
                            "/v1/chat/completions/"),
            model_name="kimi-k3",
        )
        payload, code = server._xr_harness_probe(timeout_s=2)
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["model_listed"], True)
        self.assertEqual(paths[-1], "/v1/models")
        self._save(model_name="typo-model")
        payload, _ = server._xr_harness_probe(timeout_s=2)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["model_listed"], False)

    def test_probe_falls_back_to_chat_when_models_route_is_unsupported(self):
        import http.server
        import threading as th

        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(("GET", self.path, None))
                body = b"models route unsupported"
                self.send_response(400)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                size = int(self.headers.get("content-length", "0"))
                payload = json.loads(self.rfile.read(size))
                requests.append(("POST", self.path, payload))
                body = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = th.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self._save(
            model_base_url=f"http://127.0.0.1:{httpd.server_port}/v1",
            model_name="kimi-k3",
        )

        payload, code = server._xr_harness_probe(timeout_s=2)

        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["model_listed"])
        self.assertEqual(payload["probe"], "chat_completion")
        self.assertEqual(requests[0][:2], ("GET", "/v1/models"))
        self.assertEqual(requests[1][:2], ("POST", "/v1/chat/completions"))
        self.assertEqual(requests[1][2]["model"], "kimi-k3")
        self.assertEqual(requests[1][2]["max_tokens"], 1)

    # ── 保存 → v2 settings 联动(在线进程即时生效)──────────────────────

    def test_save_with_auto_launch_reports_runtime_as_reload(self):
        code, payload = self._save(
            auto_launch=True,
            model_base_url="http://sz-infer.example/v1",
            model_name="kimi-k3",
        )
        self.assertEqual(code, 200)
        self.runtime_stub.assert_called_once()
        self.assertEqual(
            payload["reload"], {"ok": True, "mode": "v2-settings",
                                "brain_running": True, "bridge_running": True}
        )
        self.assertEqual(payload["runtime"], payload["reload"])

    def test_save_without_auto_launch_still_syncs_runtime_but_omits_reload_alias(self):
        # 联动开关关着也允许操作员为独立嵌入页更新模型；只是没有 reload 兼容别名。
        code, payload = self._save(auto_launch=False, model_name="kimi-k3")
        self.assertEqual(code, 200)
        self.runtime_stub.assert_called_once()
        self.assertTrue(payload["runtime"]["ok"])
        self.assertNotIn("reload", payload)

    def test_reload_failure_does_not_block_save(self):
        # best-effort:重载失败(拉起器没起/超时)不阻断保存,结果如实进 reload 块。
        self.runtime_stub.return_value = {"ok": False, "error": "XR-Harness v2 不可达: timed out"}
        code, payload = self._save(
            auto_launch=True,
            model_base_url="http://sz-infer.example/v1",
            model_name="kimi-k3",
        )
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["reload"]["ok"])


class RuntimeSettingsTests(unittest.TestCase):
    """平台模型面板通过标准 DSH settings RPC 增量更新 v2。"""

    def test_complete_endpoint_and_selected_model_are_written_without_replacing_route(self):
        calls = []
        described = {
            "namespaces": [
                {
                    "ns": "llm-pi-ai",
                    "revision": 4,
                    "value": {"providers": {"xr": {
                        "displayName": "XR Base Model",
                        "baseURL": "http://old/v1",
                        "models": [{"id": "kimi-k3", "name": "Kimi K3"}],
                    }}},
                },
                {
                    "ns": "agent-default-model",
                    "revision": 2,
                    "value": {"provider": "old", "model": "old-model"},
                },
            ]
        }

        def rpc(method, args, timeout_s):
            calls.append((method, args, timeout_s))
            if method == "settings/describe":
                return described
            return {"ns": args["ns"], "revision": 5}

        cfg = {
            "model_base_url": "http://gateway.example/v1/chat/completions",
            "model_name": "kimi-k3",
        }
        with mock.patch.object(server, "_xrh_rpc", side_effect=rpc):
            out = server._xrh_apply_settings_once(cfg, timeout_s=6)

        self.assertTrue(out["ok"])
        llm = calls[1][1]
        self.assertEqual(llm["ns"], "llm-pi-ai")
        self.assertEqual(llm["expectedRevision"], 4)
        self.assertEqual(llm["ops"], [{
            "op": "set", "path": ["providers", "xr", "baseURL"],
            "value": "http://gateway.example/v1/chat/completions",
        }])
        default = calls[2][1]
        self.assertEqual(default["ops"], [
            {"op": "set", "path": ["provider"], "value": "xr"},
            {"op": "set", "path": ["model"], "value": "kimi-k3"},
        ])

    def test_new_model_is_appended_to_existing_xr_catalog(self):
        calls = []
        described = {
            "namespaces": [
                {
                    "ns": "llm-pi-ai", "revision": 0,
                    "value": {"providers": {"xr": {
                        "baseURL": "http://gateway/v1",
                        "models": [{"id": "kimi-k3", "name": "Kimi K3"}],
                    }}},
                },
                {
                    "ns": "agent-default-model", "revision": 0,
                    "value": {"provider": "xr", "model": "kimi-k3"},
                },
            ]
        }

        def rpc(method, args, timeout_s):
            calls.append((method, args, timeout_s))
            return described if method == "settings/describe" else {"revision": 1}

        with mock.patch.object(server, "_xrh_rpc", side_effect=rpc):
            server._xrh_apply_settings_once({
                "model_base_url": "http://gateway/v1",
                "model_name": "next-model",
            }, timeout_s=6)

        llm_ops = calls[1][1]["ops"]
        models_op = next(op for op in llm_ops if op["path"][-1] == "models")
        self.assertEqual([model["id"] for model in models_op["value"]],
                         ["kimi-k3", "next-model"])
        self.assertEqual(calls[2][1]["ops"], [
            {"op": "set", "path": ["model"], "value": "next-model"},
        ])


class ReloadLauncherTests(unittest.TestCase):
    """_xr_harness_reload_launcher 本体:URL/方法/鉴权形状与错误映射(真函数,
    urlopen 打桩;绝不打真拉起器)。"""

    def setUp(self):
        # 测试文件里 reload 桩只挂在 XrHarnessTests;这里走真函数 + urlopen 桩。
        self._real = server._xr_harness_reload_launcher

    def _fake_urlopen(self, response=None, error=None):
        captured = {}

        class _Resp:
            def __init__(self, body):
                self._body = body

            def read(self, *_args):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def urlopen(req, timeout=None):
            captured["req"] = req
            captured["timeout"] = timeout
            if error is not None:
                raise error
            return _Resp(json.dumps(response or {}).encode())

        return captured, urlopen

    def test_request_shape_and_no_token_by_default(self):
        import os

        captured, urlopen = self._fake_urlopen(
            response={"ok": True, "brain": {"running": True}, "bridge": {"running": True}}
        )
        env = {"CEREBELLUM_BRAIN_CTL_URL": "http://127.0.0.1:1", "CEREBELLUM_BRAIN_CTL_TOKEN": ""}
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen):
            out = self._real(timeout_s=7)
        req = captured["req"]
        self.assertEqual(req.full_url, "http://127.0.0.1:1/reload")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, b"{}")
        self.assertEqual(req.headers.get("Content-type"), "application/json")
        # 回环控制面默认免 token:不设 CEREBELLUM_BRAIN_CTL_TOKEN 就不带 Bearer。
        self.assertNotIn("Authorization", req.headers)
        self.assertEqual(captured["timeout"], 7)
        self.assertEqual(out, {"ok": True, "brain_running": True, "bridge_running": True})

    def test_ctl_token_attaches_bearer(self):
        import os

        captured, urlopen = self._fake_urlopen(response={"ok": True, "brain": {}, "bridge": {}})
        env = {
            "CEREBELLUM_BRAIN_CTL_URL": "http://127.0.0.1:1/",
            "CEREBELLUM_BRAIN_CTL_TOKEN": "ctl-secret",
        }
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen):
            self._real()
        # 根 URL 带尾斜杠也要归一;token 走 Bearer(拉起器同样认 ?token=,取一即可)。
        self.assertEqual(captured["req"].full_url, "http://127.0.0.1:1/reload")
        self.assertEqual(captured["req"].headers.get("Authorization"), "Bearer ctl-secret")

    def test_error_paths_map_to_readable_reasons(self):
        import urllib.error

        import os

        env = {"CEREBELLUM_BRAIN_CTL_URL": "http://127.0.0.1:1", "CEREBELLUM_BRAIN_CTL_TOKEN": ""}
        # 拉起器拒绝(非 2xx)→ HTTP 码
        captured, urlopen = self._fake_urlopen(
            error=urllib.error.HTTPError(
                "url", 500, "boom", {}, None  # type: ignore[arg-type]
            )
        )
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen):
            out = self._real()
        self.assertFalse(out["ok"])
        self.assertIn("500", out["error"])
        # 探不到(连接拒绝/超时)→ 不可达
        captured, urlopen = self._fake_urlopen(error=OSError("refused"))
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen):
            out = self._real()
        self.assertFalse(out["ok"])
        self.assertIn("不可达", out["error"])
        # 2xx 但 ok:false → 拒绝重载 + 原因
        captured, urlopen = self._fake_urlopen(
            response={"ok": False, "error": "前端快照缺失"}
        )
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen):
            out = self._real()
        self.assertFalse(out["ok"])
        self.assertIn("前端快照缺失", out["error"])


if __name__ == "__main__":
    unittest.main()
