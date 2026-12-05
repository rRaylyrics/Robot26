"""任务卡片 HTTP 端点护航（数采模式批次二接线）：/params /cards /cards/<id> /
/cards/import /cards/suggest-title。

test_task_cards.py 钉的是卡片域的业务不变量（校验/去重/LLM 链），本文件钉
**路由层**的形状：状态码契约（404/400/502/200）、幂等导入的 imported 布尔。
手法同 test_http_range.py：真实 Handler + 随机端口回环监听；卡片目录逐用例
重定向到临时目录（env 缺省指 /data 数据卷，测试不可写）。

判定任务预设层已取消（2026-09）：/watcher-tasks 的安装/碰撞/?full 用例随接口
一起退场。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent

# env 重定向必须在 import server 之前生效（两侧 root 常量都是 import 时求值）。
_ROOTS = tempfile.TemporaryDirectory()
os.environ["CEREBELLUM_RUNS_ROOT"] = str(Path(_ROOTS.name) / "runs")
os.environ["CEREBELLUM_RECORDINGS_ROOT"] = str(Path(_ROOTS.name) / "packages")

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import param_registry  # noqa: E402
import server  # noqa: E402
from client.maintenance import Maintenance  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402
import data_sources.task_cards as task_cards  # noqa: E402

_CARD_ID = "tc-0123456789abcdef"


def _card(**overrides):
    """最小合法整卡（形状同 test_task_cards._card，路由测试自持一份副本）。"""
    card = {
        "kind": "xr-cerebellum-task-card",
        "schema_version": 1,
        "card_id": _CARD_ID,
        "title": "叠毛巾单臂采集",
        "summary": "把毛巾叠成三等份并按压定型",
        "purpose": "collection",
        "created_by": "linhai",
        "instruction": {"mode": "single", "instruction": "把毛巾叠成三等份"},
    }
    card.update(overrides)
    return card


def _task(**overrides):
    spec = {
        "name": "route_probe",
        "description": "路由测试用判定任务",
        "judge_prompt": "判断是否完成。$instruction",
    }
    spec.update(overrides)
    return spec


class CardsEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        from client.maintenance import Maintenance

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.maintenance = Maintenance(cls.httpd)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._log.stop()

    def setUp(self):
        # 卡片目录逐用例重定向（判定任务库随预设层退场，不再需要隔离）。
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Card installation writes explicit settings groups to the platform
        # defaults. Keep that side effect inside this case's temporary tree.
        self._settings_path = settings_store.SETTINGS_PATH
        settings_store.SETTINGS_PATH = str(Path(self.tmp.name) / "settings.json")
        self.addCleanup(setattr, settings_store, "SETTINGS_PATH", self._settings_path)
        self._cards = task_cards.CARDS_ROOT
        task_cards.CARDS_ROOT = self.tmp.name
        self.addCleanup(setattr, task_cards, "CARDS_ROOT", self._cards)
        # 密钥 env 兜底清干净：suggest-title 的「未配置 → 400」分支不能被
        # 本机 env 悄悄变已配置。
        for var in ("VLM_WATCHER_API_KEY", "CEREBELLUM_VLM_API_KEY"):
            self._env_patcher = mock.patch.dict(os.environ, {var: ""})
            self._env_patcher.start()
            self.addCleanup(self._env_patcher.stop)
        # settings 平台默认（llm_*/vlm_*）逐用例清空——suggest-title 400 分支
        # 依赖「平台也没配 LLM」。
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()

    def _get(self, path):
        request = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def _post(self, path, body):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    # ── /params：注册表单一声明源的只读倾倒 ──

    def test_params_dumps_panels_and_registry(self):
        code, body = self._get("/params")
        self.assertEqual(code, 200)
        self.assertTrue(body["panels"])
        keys = {p["key"] for p in body["params"]}
        self.assertIn("cycles", keys)
        self.assertIn("llm_base_url", keys)
        # 密钥声明在场但永不导出（flag 真值性在注册表测试里钉）。2026-10-27
        # 起 llm_api_key 可存平台默认（用户定调「基座模型也要能填 key」），所以
        # settings=True；仍旧 export=False，明文只在机密侧文件里。
        llm_key = next(p for p in body["params"] if p["key"] == "llm_api_key")
        self.assertTrue(llm_key["secret"])
        self.assertTrue(llm_key["settings"])
        self.assertFalse(llm_key["export"])

    # ── /cards：列表 / 单条 / 404 ──

    def test_create_without_id_mints_one_and_lists(self):
        card = _card()
        card.pop("card_id")
        code, body = self._post("/cards", card)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        minted = body["card"]["card_id"]
        self.assertRegex(minted, r"^tc-[0-9a-f]{16}$")
        self.assertEqual(body["card"]["created_at_unix_ms"] > 0, True)

        code, listing = self._get("/cards")
        self.assertEqual(code, 200)
        self.assertEqual([c["card_id"] for c in listing["cards"]], [minted])

        code, one = self._get(f"/cards/{minted}")
        self.assertEqual(code, 200)
        self.assertEqual(one["card"]["card_id"], minted)

    def test_get_missing_card_is_404(self):
        code, body = self._get(f"/cards/{_CARD_ID}")
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])

    def test_create_rejects_bad_card_with_400(self):
        code, body = self._post("/cards", {"kind": "not-a-card"})
        self.assertEqual(code, 400)
        self.assertIn("kind", body["error"])

    def _delete(self, path):
        request = urllib.request.Request(self.base + path, method="DELETE")
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    # ── DELETE /cards/<id>：专业模式卡片库管理 ──

    def test_delete_existing_card_is_200_and_gone(self):
        code, body = self._post("/cards", _card())
        self.assertEqual(code, 200)
        code, body = self._delete(f"/cards/{_CARD_ID}")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        code, _gone = self._get(f"/cards/{_CARD_ID}")
        self.assertEqual(code, 404)
        # 幂等视角：再删一次 = 已不存在 → 404（前端把它当「删除成功」收敛）。
        code, body = self._delete(f"/cards/{_CARD_ID}")
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])

    def test_delete_bad_card_id_is_400(self):
        code, body = self._delete("/cards/not-a-card")
        self.assertEqual(code, 400)
        self.assertIn("card_id", body["error"])

    # ── /cards/import：幂等布尔 ──

    def test_import_reports_idempotent_noop(self):
        card = _card()
        code, first = self._post("/cards/import", card)
        self.assertEqual(code, 200)
        self.assertTrue(first["imported"])
        code, second = self._post("/cards/import", card)
        self.assertEqual(code, 200)
        self.assertFalse(second["imported"])
        # 幂等 no-op 返回库内副本（含服务端打的 runtime/时间戳）。
        self.assertIn("created_at_unix_ms", second["card"])

    def test_import_applies_explicit_platform_settings_groups(self):
        card = _card(groups=[
            {"panel": "motion", "params": {
                "execution_scheme": "model", "cycles": 17,
            }},
            {"panel": "watcher", "params": {
                "watcher_scheme": "link", "confirm_n": 3,
            }},
        ])
        code, body = self._post("/cards/import", card)
        self.assertEqual(code, 200)
        self.assertEqual(
            body["card"]["runtime"]["platform_settings_applied"],
            ["confirm_n", "cycles", "execution_scheme", "watcher_scheme"],
        )
        snapshot = settings_store._settings_snapshot()
        self.assertEqual(snapshot["execution_scheme"], "model")
        self.assertEqual(snapshot["cycles"], 17)
        self.assertEqual(snapshot["watcher_scheme"], "link")
        self.assertEqual(snapshot["confirm_n"], 3)
        # A subsequent card omitting a key must not erase the target default.
        second = dict(card)
        second["card_id"] = "tc-fedcba9876543210"
        second["groups"] = [{"panel": "motion", "params": {"cycles": 9}}]
        code, _ = self._post("/cards/import", second)
        self.assertEqual(code, 200)
        snapshot = settings_store._settings_snapshot()
        self.assertEqual(snapshot["cycles"], 9)
        self.assertEqual(snapshot["confirm_n"], 3)

    def test_import_requires_card_id(self):
        card = _card()
        card.pop("card_id")
        code, body = self._post("/cards/import", card)
        self.assertEqual(code, 400)
        self.assertIn("card_id", body["error"])

    def test_workbench_card_writes_defer_device_and_platform_defaults(self):
        for route in ("/cards", "/cards/import", f"/cards/{_CARD_ID}"):
            with self.subTest(route=route):
                card = _card(groups=[
                    {"panel": "system0", "params": {"system0": "offline-card-device"}},
                    {"panel": "motion", "params": {"cycles": 37}},
                ], apply_platform_defaults=False)
                before = settings_store._settings_snapshot()
                with mock.patch.object(server, "_system0_save_payload") as activate:
                    code, body = self._post(route, card)
                self.assertEqual(code, 200, body)
                activate.assert_not_called()
                self.assertEqual(settings_store._settings_snapshot(), before)
                self.assertTrue(body["card"]["runtime"]["platform_defaults_deferred"])
                self.assertIsNone(body["card"]["runtime"]["system0_installed"])
                self.assertNotIn("apply_platform_defaults", body["card"])

    def test_card_write_rejects_ambiguous_default_policy(self):
        code, _ = self._post("/cards/import", _card(apply_platform_defaults="false"))
        self.assertEqual(code, 400)

    # ── /cards/validate：干跑校验只回规范化、绝不落库 ──

    def test_validate_ok_returns_sanitized_without_saving(self):
        card = _card()
        card.pop("card_id")
        code, body = self._post("/cards/validate", card)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        # 缺省铸造与填充照走（与 POST /cards 同一条权威链路）……
        self.assertRegex(body["card"]["card_id"], r"^tc-[0-9a-f]{16}$")
        self.assertEqual(body["card"]["title"], card["title"])
        self.assertNotIn("runtime", body["card"])
        # ……但绝不落库：卡片目录仍空，铸造出的 ID 也查无此卡。
        self.assertEqual(os.listdir(self.tmp.name), [])
        code, missing = self._get(f"/cards/{body['card']['card_id']}")
        self.assertEqual(code, 404)

    def test_validate_with_full_envelope_keeps_card_id(self):
        code, body = self._post("/cards/validate", _card())
        self.assertEqual(code, 200)
        self.assertEqual(body["card"]["card_id"], _CARD_ID)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_validate_invalid_is_400_and_no_file(self):
        code, body = self._post("/cards/validate", {"kind": "not-a-card"})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("kind", body["error"])
        code, body = self._post("/cards/validate", _card(title="  "))
        self.assertEqual(code, 400)
        self.assertIn("title", body["error"])
        # 干跑失败同样不落任何文件（含依赖安装副作用）。
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_card_ai_endpoints_follow_brain_and_ignore_old_model_fields(self):
        import brain_vision

        fixtures = [
            ("/cards/suggest-title", {"instruction": "Fold a towel"}, {"title": "Fold a towel"}),
            ("/cards/assist", {"user_brief": "Fold a towel"}, {"instruction": "Fold a towel"}),
        ]
        for path, draft, output in fixtures:
            with self.subTest(path=path):
                with mock.patch.object(brain_vision, "request", return_value={
                    "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
                }) as model:
                    code, body = self._post(path, {
                        **draft, "llm_base_url": "http://old.invalid", "llm_model": "old",
                        "llm_api_key": "legacy-test-only",
                    })
                self.assertEqual(code, 200, body)
                self.assertTrue(body["ok"])
                model.assert_called_once()
                self.assertTrue(model.call_args.kwargs["text_only"])
                self.assertNotIn("legacy-test-only", json.dumps(model.call_args.args[0]))

    def test_suggest_title_unavailable_brain_is_502_with_guidance(self):
        import brain_vision
        with mock.patch.object(brain_vision, "request", side_effect=OSError("offline")):
            code, body = self._post("/cards/suggest-title", {"instruction": "Fold a towel"})
        self.assertEqual(code, 502)
        self.assertIn("XR Brain", body["error"])

    def test_suggest_title_empty_instruction_is_400(self):
        code, body = self._post("/cards/suggest-title", {
            "instruction": "  ",
            "llm_base_url": "http://k3.invalid", "llm_model": "k3-test"})
        self.assertEqual(code, 400)
        self.assertIn("instruction", body["error"])

    # ── /cards/assist：只返回文字建议，开关不得被服务端改写 ──

    def test_assist_returns_reviewable_text_suggestion(self):
        suggestion = {
            "schema_version": 1, "source": "xr-harness-ai", "mode": "single",
            "instruction": "把红杯放入白筐", "task": "整理红杯", "detail": "",
            "steps": [], "title": "红杯入筐", "summary": "验证抓取放置",
            "collector_notes": "确认安全", "purpose": "collection",
            "warnings": ["AI 只生成文字建议；运动、安全和 Watcher 开关仍需人工确认。"],
        }
        with mock.patch.object(task_cards, "suggest_fill", return_value=suggestion) as assist:
            code, body = self._post("/cards/assist", {
                "user_brief": "做一个抓取演示",
                "mode": "single",
                "groups": [{"panel": "motion", "params": {"recording": True}}],
            })
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["suggestion"]["instruction"], "把红杯放入白筐")
        assist.assert_called_once()

    def test_assist_invalid_json_is_400(self):
        request = urllib.request.Request(
            self.base + "/cards/assist", data=b"not-json",
            headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(ctx.exception.code, 400)

    # ── 判定任务预设层已取消：/watcher-tasks 读口与装口都不再存在 ──

    def test_watcher_tasks_route_is_gone(self):
        """The removed JSON contract stays removed; the SPA fallback is separate.

        Two independent things can answer an unknown GET on this server: the API
        router returns 404 JSON, or _serve_static serves the SPA entry so that
        client-side routes survive a page refresh.  The regression worth
        guarding is "the removed watcher-task JSON endpoint is back", so the
        assertion is about the payload, not the status code: a GET may be 404
        or text/html, but it must never return the removed JSON document.
        POST has no static fallback and must stay 404.
        """
        request = urllib.request.Request(self.base + "/watcher-tasks", method="GET")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                status = response.status
                content_type = response.headers.get("Content-Type", "")
                body = response.read()
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404, "GET /watcher-tasks")
        else:
            self.assertEqual(status, 200, "GET /watcher-tasks")
            self.assertIn("text/html", content_type, "GET /watcher-tasks")
            self.assertNotIn(b'"schemes"', body, "removed JSON payload must not be served")

        post = urllib.request.Request(
            self.base + "/watcher-tasks", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(post, timeout=10)
        self.assertEqual(ctx.exception.code, 404, "POST /watcher-tasks")

    def test_watcher_schemes_route_still_serves_the_registry(self):
        code, body = self._get("/watcher-schemes")
        self.assertEqual(code, 200)
        self.assertEqual([s["id"] for s in body["schemes"]],
                         ["link", "human", "rules"])


if __name__ == "__main__":
    unittest.main()
