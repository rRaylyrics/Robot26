"""task_card_cli 的 params/check 子命令护航（无网络：request 打桩）。

Run:  python3 -m unittest tests.test_task_card_cli -v   (from cerebellum/platform/)

CLI 本体在 cerebellum/scripts/task_card_cli.py（零依赖）。本文件用
mock.patch.object(task_card_cli, "request") 截住网络层，钉三件事：

1. `params` 无 --panel 原样打印 GET /params 的注册表 JSON；
2. `params --panel X` 只打印该面板的参数；未命中任何参数时把 panels 清单打印
   出来并 exit 2（操作员看到可选面板后重试）；
3. `check FILE|-` 把 load_json 的卡片 POST 到 /cards/validate，打印服务端应答，
   exit 0 当且仅当 ok（校验失败时服务端应答也要完整打印，供 Agent 复读）。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CEREBELLUM = Path(__file__).resolve().parents[2]
SCRIPTS = CEREBELLUM / "scripts"
sys.path.insert(0, str(SCRIPTS))

import task_card_cli  # noqa: E402


_PARAMS_PAYLOAD = {
    "panels": [
        {"id": "motion", "label": "运动执行方案"},
        {"id": "watcher", "label": "Watcher 判定方案"},
    ],
    "params": [
        {"key": "cycles", "kind": "int", "panel": "motion"},
        {"key": "run_mode", "kind": "enum", "panel": "motion"},
        {"key": "enforce_stop", "kind": "bool", "panel": "watcher"},
    ],
}


def _run_cli(argv, request_payload=None):
    """跑一遍 main()：request 打桩回 request_payload，捕获 stdout/stderr 与
    实际请求台账。返回 (exit_code, stdout, stderr, calls)。"""
    calls = []

    def fake_request(base, method, path, body=None, insecure=False):
        calls.append({"base": base, "method": method, "path": path,
                      "body": body, "insecure": insecure})
        return request_payload

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(task_card_cli, "request", side_effect=fake_request):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = task_card_cli.main(argv)
    return code, out.getvalue(), err.getvalue(), calls


class CliParamsTests(unittest.TestCase):
    def test_params_dumps_registry_verbatim(self):
        code, out, _, calls = _run_cli(["params"], _PARAMS_PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), _PARAMS_PAYLOAD)
        self.assertEqual(calls, [{
            "base": task_card_cli.DEFAULT_URL, "method": "GET",
            "path": "/params", "body": None, "insecure": False,
        }])

    def test_params_panel_filters_to_that_panel(self):
        code, out, _, _ = _run_cli(["params", "--panel", "watcher"],
                                   _PARAMS_PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [_PARAMS_PAYLOAD["params"][2]])

    def test_params_unknown_panel_lists_panels_and_exits_2(self):
        code, out, err, _ = _run_cli(["params", "--panel", "nope"],
                                     _PARAMS_PAYLOAD)
        self.assertEqual(code, 2)
        # 可用面板清单打印在 stdout（供脚本消费），提示行在 stderr。
        self.assertEqual(json.loads(out), _PARAMS_PAYLOAD["panels"])
        self.assertIn("nope", err)

    def test_params_odd_payload_is_defensive(self):
        # params 字段异形（服务端变体/旧版）：按空表处理，--panel 必不中 →
        # 打印 panels 清单 + exit 2；不带 --panel 则原样打印。
        odd = {"panels": [{"id": "motion", "label": "运动执行方案"}],
               "params": "not-a-list"}
        code, out, _, _ = _run_cli(["params", "--panel", "motion"], odd)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out), odd["panels"])
        code, out, _, _ = _run_cli(["params"], odd)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), odd)

    def test_params_honours_url_flag(self):
        code, _, _, calls = _run_cli(["--url", "http://10.0.0.9:5006", "params"],
                                     _PARAMS_PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["base"], "http://10.0.0.9:5006")


class CliCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.card = {
            "kind": "xr-cerebellum-task-card",
            "schema_version": 1,
            "card_id": "tc-0123456789abcdef",
            "title": "叠毛巾单臂采集",
            "purpose": "collection",
            "instruction": {"mode": "single", "instruction": "把毛巾叠成三等份"},
        }
        self.card_path = Path(self.tmp.name) / "card.json"
        self.card_path.write_text(
            json.dumps(self.card, ensure_ascii=False), encoding="utf-8")

    def test_check_ok_posts_to_validate_and_exits_0(self):
        payload = {"ok": True, "card": {**self.card, "summary": ""}}
        code, out, _, calls = _run_cli(
            ["check", str(self.card_path)], payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), payload)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(calls[0]["path"], "/cards/validate")
        # 卡片文本原样上行（服务端做权威校验，CLI 不复刻规则）。
        self.assertEqual(calls[0]["body"], self.card)

    def test_check_not_ok_prints_server_result_and_exits_1(self):
        payload = {"ok": False, "error": "title 不能为空（卡片在列表/飞书里靠它区分）"}
        code, out, _, _ = _run_cli(["check", str(self.card_path)], payload)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), payload)

    def test_check_reads_stdin_dash(self):
        payload = {"ok": True, "card": self.card}
        with mock.patch.object(sys, "stdin",
                               io.StringIO(json.dumps(self.card))):
            code, out, _, calls = _run_cli(["check", "-"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["body"], self.card)
        self.assertEqual(json.loads(out), payload)


class CliCardRunPayloadTests(unittest.TestCase):
    """The terminal run path must preserve the same Plan context as WebUI."""

    def test_plan_goal_is_sent_with_steps(self):
        card = {
            "card_id": "tc-plan-cli",
            "instruction": {
                "mode": "instruction-list",
                "task": "把桌面整理成可验收状态",
                "steps": ["拿起红块", "放进黄色区域"],
            },
        }
        payload = task_card_cli.card_run_payload(card, "operator")
        self.assertEqual(payload["task"], "把桌面整理成可验收状态")
        self.assertEqual(payload["instructions"], ["拿起红块", "放进黄色区域"])

    def test_blank_plan_goal_is_omitted(self):
        card = {
            "card_id": "tc-plan-cli-empty",
            "instruction": {"mode": "instruction-list", "steps": ["一步"]},
        }
        payload = task_card_cli.card_run_payload(card, "operator")
        self.assertNotIn("task", payload)


_FINISHED = {"task_id": "run-abc123", "active": False, "verdict": "complete",
             "loop_rc": 0, "watcher_state": "complete", "watcher_progress": "3/3",
             "recording": None}


class CliOpsSurfaceTests(unittest.TestCase):
    """平台全操作面子命令护航(request 打桩):读面全开放;写面 --yes 门;
    /stop 安全通道恒免确认;watch 退出码判终态。"""

    def test_settings_get_forwards(self):
        code, out, _, calls = _run_cli(["settings"], {"ok": True, "settings": {"cycles": 50}})
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["path"], "/settings")

    def test_settings_set_refuses_without_yes(self):
        with self.assertRaises(SystemExit) as ctx:
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["settings", "set", "cycles", "60"])
        self.assertIn("--yes", str(ctx.exception))
        req.assert_not_called()

    def test_settings_set_with_yes_posts_typed_value(self):
        code, _, _, calls = _run_cli(["--yes", "settings", "set", "cycles", "60"], {"ok": True})
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["body"], {"cycles": 60})
        code, _, _, calls = _run_cli(["--yes", "settings", "set", "watch_enabled", "false"], {"ok": True})
        self.assertEqual(calls[0]["body"], {"watch_enabled": False})
        code, _, _, calls = _run_cli(["--yes", "settings", "set", "label", "桌面整理"], {"ok": True})
        self.assertEqual(calls[0]["body"], {"label": "桌面整理"})

    def test_state_forwards(self):
        code, _, _, calls = _run_cli(["state"], {"ok": True, "busy": False})
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("GET", "/state"))

    def test_runs_limit_and_card_filter(self):
        payload = {"tasks": [
            {"task_id": "run-1", "card_id": "tc-aaa"},
            {"task_id": "run-2", "card_id": "tc-bbb"},
            {"task_id": "run-3", "card_id": "tc-aaa"},
        ]}
        code, out, _, _ = _run_cli(["runs", "--card-id", "tc-aaa", "--limit", "1"], payload)
        self.assertEqual(code, 0)
        self.assertEqual([t["task_id"] for t in json.loads(out)["tasks"]], ["run-1"])

    def test_logs_tail_and_missing(self):
        payload = {"missing": False, "offset": 30, "data": "l1\nl2\nl3\n", "truncated": False}
        code, out, _, calls = _run_cli(["logs", "run-abc123", "--tail", "2"], payload)
        self.assertEqual((code, out.strip()), (0, "l2\nl3"))
        self.assertIn("/logs?task_id=run-abc123&stream=watch", calls[0]["path"])
        code, out, err, _ = _run_cli(["logs", "run-abc123"], {"missing": True, "offset": 0, "data": ""})
        self.assertEqual(code, 2)

    def test_mail_tail(self):
        payload = {"missing": False, "offset": 10, "data": '{"event":"task_result"}\n', "truncated": False}
        code, out, _, calls = _run_cli(["mail", "--tail", "1"], payload)
        self.assertEqual(code, 0)
        self.assertIn("/mail", calls[0]["path"])

    def test_watch_complete_exits_0_and_prints_progress(self):
        code, out, _, _ = _run_cli(
            ["watch", "run-abc123", "--interval", "0.01", "--timeout", "2"],
            {"tasks": [_FINISHED]})
        self.assertEqual(code, 0)
        self.assertIn('"verdict": "complete"', out)

    def test_watch_error_exits_1(self):
        bad = {**_FINISHED, "verdict": "error", "loop_rc": 1}
        code, _, _, _ = _run_cli(
            ["watch", "run-abc123", "--interval", "0.01", "--timeout", "2"],
            {"tasks": [bad]})
        self.assertEqual(code, 1)

    def test_watch_missing_exits_3(self):
        code, _, err, _ = _run_cli(
            ["watch", "run-nope", "--interval", "0.01", "--timeout", "2"],
            {"tasks": []})
        self.assertEqual(code, 3)

    def test_run_control_stop_skips_yes(self):
        code, _, _, calls = _run_cli(["run-control", "stop"], {"ok": True})
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("POST", "/stop"))

    def test_run_control_pause_requires_yes(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["run-control", "pause"])
        req.assert_not_called()

    def test_watcher_lists_schemes(self):
        # 判据恒为 Link 内置（预设层取消）：该子命令现在只列判定方案。
        code, _, _, calls = _run_cli(["watcher", "schemes"], {"schemes": []})
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["path"], "/watcher-schemes")

    def test_memory_forwards_scope(self):
        code, _, _, calls = _run_cli(["memory", "admin"], {"text": "s", "seq": 3})
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]),
                         ("GET", "/memory/long?scope=admin"))

    def test_takeover_refuses_without_yes(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["takeover", "toggle"])
        req.assert_not_called()

    def test_takeover_with_yes_posts_action(self):
        code, _, _, calls = _run_cli(["--yes", "takeover", "toggle"], {"ok": True})
        self.assertEqual((calls[0]["method"], calls[0]["path"], calls[0]["body"]),
                         ("POST", "/takeover", {}))
        code, _, _, calls = _run_cli(["--yes", "takeover", "cancel"], {"ok": True})
        self.assertEqual(calls[0]["body"], {"action": "cancel"})

    def test_plan_draft_write_requires_yes(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["plan-draft", "append", "新的一步"])
        req.assert_not_called()

    def test_plan_draft_append_merges_then_posts(self):
        payload = {"ok": True, "draft": {
            "mode": "instruction-list", "task": "收拾桌面",
            "instruction": "", "detail": "", "steps": ["把香蕉放到盘子里"],
        }}
        code, out, _, calls = _run_cli(["--yes", "plan-draft", "append", "把苹果放到碗里"], payload)
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("GET", "/plan-draft"))
        self.assertEqual((calls[1]["method"], calls[1]["path"]), ("POST", "/plan-draft"))
        self.assertEqual(calls[1]["body"]["steps"], ["把香蕉放到盘子里", "把苹果放到碗里"])
        self.assertEqual(calls[1]["body"]["task"], "收拾桌面")

    def test_plan_draft_clear_posts_empty(self):
        payload = {"ok": True, "draft": {"mode": "instruction-list", "task": "t",
                                         "instruction": "", "detail": "", "steps": ["a"]}}
        code, _, _, calls = _run_cli(["--yes", "plan-draft", "clear"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(calls[1]["body"],
                         {"mode": "single", "task": "", "instruction": "", "detail": "", "steps": []})

    def test_plan_draft_set_overlays_named_fields(self):
        payload = {"ok": True, "draft": {"mode": "single", "task": "old",
                                         "instruction": "", "detail": "", "steps": ["a"]}}
        code, _, _, calls = _run_cli(
            ["--yes", "plan-draft", "set",
             "mode=instruction-list", "task=新任务",
             "steps_json=[\"一步\", \"两步\"]"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(calls[1]["body"]["mode"], "instruction-list")
        self.assertEqual(calls[1]["body"]["task"], "新任务")
        self.assertEqual(calls[1]["body"]["steps"], ["一步", "两步"])

    def test_plan_draft_set_rejects_unknown_fields(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["--yes", "plan-draft", "set", "card_id=tc-x"])
        req.assert_not_called()

    def test_vla_backends_reads_config_slice(self):
        payload = {"vla_default": "default-vla",
                   "vla_options": [{"id": "default-vla"}], "other": 1}
        code, out, _, calls = _run_cli(["vla", "backends"], payload)
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("GET", "/config"))
        self.assertEqual(json.loads(out), {"vla_default": "default-vla",
                                           "vla_options": [{"id": "default-vla"}]})


def _run_cli_routed(argv, routes):
    """按 URL path 分派应答的打桩变体：page/xr-harness/system0 这类多请求
    聚合命令需要每个端点回各自形状。"""
    calls = []

    def fake_request(base, method, path, body=None, insecure=False):
        calls.append({"base": base, "method": method, "path": path,
                      "body": body, "insecure": insecure})
        for prefix in sorted(routes, key=len, reverse=True):
            if path.startswith(prefix):
                payload = routes[prefix]
                return payload.copy() if isinstance(payload, dict) else payload
        raise AssertionError(f"未打桩的路径:{path}")

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(task_card_cli, "request", side_effect=fake_request):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = task_card_cli.main(argv)
    return code, out.getvalue(), err.getvalue(), calls


_PAGE_LAYOUT = {
    "ok": True,
    "sections": [
        {"id": "draft", "label": "任务提交草稿（浏览器表单）", "kind": "draft"},
        {"id": "system-settings", "label": "系统设置", "kind": "settings-groups",
         "groups": [{"id": "base", "label": "平台运行偏好",
                     "keys": ["recording", "home_on_stop"]}]},
        {"id": "motion", "label": "运动执行方案", "kind": "settings-groups",
         "groups": [{"id": "exec", "label": "执行方案与动作模型",
                     "keys": ["execution_scheme", "cycles", "vla_backend"]}]},
        {"id": "watcher", "label": "Watcher 方案", "kind": "settings-groups",
         "groups": [{"id": "common", "label": "共用设置",
                     "keys": ["confirm_n", "human_assist"]}]},
        {"id": "xr-harness", "label": "XR-Harness 配置", "kind": "xr-harness",
         "fields": [{"key": "auto_launch", "label": "Agent 联动"},
                    {"key": "api_key", "label": "API Key（永不回明文）"}]},
        {"id": "system0", "label": "System 0 执行层", "kind": "system0",
         "fields": [{"key": "selected", "label": "执行层选择"},
                    {"key": "gripper_reverse", "label": "夹爪方向反转"},
                    {"key": "master_follow", "label": "主从跟随"}]},
    ],
    "ui_pref_keys": ["recording", "confirm_n"],
}

_PAGE_ROUTES = {
    "/settings": {"ok": True, "settings": {"cycles": 500, "recording": True,
                                           "master_follow": True}},
    "/params": {"panels": [], "params": [
        {"key": "cycles", "kind": "int", "label": "控制周期数",
         "panel": "motion", "default": 50, "secret": False},
        {"key": "recording", "kind": "bool", "label": "录制数据包",
         "panel": "recording", "default": None, "secret": False},
    ]},
    "/page-layout": _PAGE_LAYOUT,
    "/ui-prefs": {"ok": True, "prefs": {"recording": False},
                  "updated_at_unix_ms": 42},
    "/plan-draft": {"ok": True, "draft": {"mode": "instruction-list",
                                          "task": "收拾桌面", "steps": ["a"]}},
    "/config": {"vla_default": "default-vla", "vla_options": [{"id": "default-vla"}]},
    "/xr-harness": {"ok": True, "config": {"auto_launch": True,
                                           "model_base_url": "http://m/v1",
                                           "model_name": "kimi-k3",
                                           "api_key_set": True,
                                           "api_key_tail": "abcd"}},
    "/system0": {"ok": True, "selected": "dual-arm-master-slave",
                 "selected_profile": {"id": "dual-arm-master-slave"},
                 "gripper_reverse": False,
                 "options": [{"id": "dual-arm-master-slave"}],
                 "updated_at": 1.0},
}


class CliPageTests(unittest.TestCase):
    """page 命令：页面任务提交栏五大分区一一对应读口（布局取服务端
    /page-layout，值三层合并 ui-prefs>settings>账本，每行带 source）。"""

    def test_page_aggregates_all_sections_in_page_order(self):
        code, out, _, calls = _run_cli_routed(["page"], _PAGE_ROUTES)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual([s["id"] for s in payload["sections"]],
                         ["draft", "system-settings", "motion",
                          "watcher", "xr-harness", "system0"])
        self.assertEqual(payload["ui_prefs_updated_at_unix_ms"], 42)
        # 布局结构从 /page-layout 拿（CLI 不自带分组表）。
        self.assertIn("/page-layout", [c["path"] for c in calls])
        # 草稿直出（页面正在填的队列）。
        self.assertEqual(payload["sections"][0]["draft"]["task"], "收拾桌面")
        # 平台默认键的注册表元数据照常落行。
        motion = payload["sections"][2]
        rows = {p["key"]: p
                for g in motion["groups"] for p in g["params"]}
        self.assertEqual(rows["cycles"]["value"], 500)
        self.assertEqual(rows["cycles"]["label"], "控制周期数")
        self.assertEqual(rows["cycles"]["source"], "platform")
        self.assertEqual(motion["vla_default"], "default-vla")
        # System 0 面板含平台侧 master_follow 默认值。
        system0 = payload["sections"][-1]
        fields = {f["key"]: f for f in system0["fields"]}
        self.assertEqual(fields["master_follow"]["value"], True)
        # API Key 永不回明文。
        xrh = payload["sections"][4]
        keys = {f["key"]: f for f in xrh["fields"]}
        self.assertIn("尾号 abcd", keys["api_key"]["value"])

    def test_browser_shadow_overrides_platform_default(self):
        # recording:settings 存 True,但浏览器影子里是 False（页面真值）——
        # 页面读口必须以影子为准并标 source=browser。
        code, out, _, _ = _run_cli_routed(["page", "system-settings"], _PAGE_ROUTES)
        self.assertEqual(code, 0)
        rows = {p["key"]: p
                for g in json.loads(out)["groups"] for p in g["params"]}
        self.assertEqual(rows["recording"]["value"], False)
        self.assertEqual(rows["recording"]["source"], "browser")
        self.assertEqual(rows["home_on_stop"]["source"], "platform")

    def test_page_layout_missing_gives_actionable_error(self):
        routes = dict(_PAGE_ROUTES)
        routes.pop("/page-layout")

        def fail(base, method, path, body=None, insecure=False):
            if path.startswith("/page-layout"):
                raise SystemExit("HTTP 404: not found")
            for prefix in sorted(routes, key=len, reverse=True):
                if path.startswith(prefix):
                    return routes[prefix]
            raise AssertionError(path)

        with mock.patch.object(task_card_cli, "request", side_effect=fail):
            with self.assertRaises(SystemExit) as ctx:
                task_card_cli.main(["page"])
        self.assertIn("配套平台", str(ctx.exception))

    def test_page_section_filter_and_unknown(self):
        code, out, _, _ = _run_cli_routed(["page", "watcher"], _PAGE_ROUTES)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["id"], "watcher")
        code, _, err, _ = _run_cli_routed(["page", "nope"], _PAGE_ROUTES)
        self.assertEqual(code, 2)
        self.assertIn("nope", err)

    def test_page_unknown_settings_key_renders_defensively(self):
        # 注册表里没有的键（新键未同步/旧服务端）：按原样 key 展示，不丢。
        routes = {**_PAGE_ROUTES, "/params": {"panels": [], "params": []}}
        code, out, _, _ = _run_cli_routed(["page", "motion"], routes)
        self.assertEqual(code, 0)
        rows = {p["key"]: p for g in json.loads(out)["groups"] for p in g["params"]}
        self.assertEqual(rows["cycles"]["value"], 500)
        self.assertIsNone(rows["cycles"]["label"])


class CliXrHarnessTests(unittest.TestCase):
    def test_get_and_probe(self):
        code, out, _, calls = _run_cli_routed(["xr-harness"], _PAGE_ROUTES)
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("GET", "/xr-harness"))
        routes = {**_PAGE_ROUTES, "/xr-harness/probe": {"ok": True, "models": ["kimi-k3"]}}
        code, out, _, calls = _run_cli_routed(["xr-harness", "probe"], routes)
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]),
                         ("POST", "/xr-harness/probe"))

    def test_set_requires_yes_and_whitelists_keys(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["xr-harness", "set", "auto_launch=true"])
        req.assert_not_called()
        with self.assertRaises(SystemExit) as ctx:
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["--yes", "xr-harness", "set", "evil=1"])
        self.assertIn("未知键", str(ctx.exception))
        req.assert_not_called()
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request"):
                task_card_cli.main(["--yes", "xr-harness", "set", "auto_launch=maybe"])

    def test_set_posts_typed_updates_key_clear_passthrough(self):
        routes = {**_PAGE_ROUTES, "/xr-harness": {"ok": True}}
        code, _, _, calls = _run_cli_routed(
            ["--yes", "xr-harness", "set", "auto_launch=true",
             "model_base_url=http://m/v1", "model_api_key="], routes)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["body"],
                         {"auto_launch": True,
                          "model_base_url": "http://m/v1",
                          "model_api_key": ""})


class CliSystem0Tests(unittest.TestCase):
    def test_get_and_selftest(self):
        code, _, _, calls = _run_cli_routed(["system0"], _PAGE_ROUTES)
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("GET", "/system0"))
        routes = {**_PAGE_ROUTES, "/system0/selftest": {"ok": True, "overall": "pass"}}
        code, _, _, calls = _run_cli_routed(
            ["system0", "selftest", "dual-arm-master-slave"], routes)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0]["body"], {"system0": "dual-arm-master-slave"})

    def test_master_follow_requires_yes(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["system0", "master-follow", "on"])
        req.assert_not_called()
        routes = {**_PAGE_ROUTES, "/master_follow": {"ok": True, "enabled": True}}
        code, _, _, calls = _run_cli_routed(
            ["--yes", "system0", "master-follow", "off"], routes)
        self.assertEqual(code, 0)
        self.assertEqual((calls[0]["method"], calls[0]["path"], calls[0]["body"]),
                         ("POST", "/master_follow", {"enabled": False}))

    def test_set_requires_yes_and_reuses_selected_for_gripper_only(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(task_card_cli, "request") as req:
                task_card_cli.main(["system0", "set", "gripper_reverse=true"])
        req.assert_not_called()
        code, _, _, calls = _run_cli_routed(
            ["--yes", "system0", "set", "gripper_reverse=true"], _PAGE_ROUTES)
        self.assertEqual(code, 0)
        # GET /system0 沿当前选中项，再 POST 完整体。
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("GET", "/system0"))
        self.assertEqual(calls[1]["body"], {"gripper_reverse": True,
                                            "system0": "dual-arm-master-slave"})


if __name__ == "__main__":
    unittest.main()
