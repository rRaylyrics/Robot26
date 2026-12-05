"""POST /run 纯验证段（run_request.parse_run_request）的直接单测。

背景（Step 3/4 拆分的前置约束）：tests/ 从不真正发起 POST /run——/run 的验证段
（settings 三态合并、REMOVED_RUN_FIELDS 400、409 group_closed、各字段带外 400）
在此前完全零覆盖。把这段 450 行从 server handler 搬进 run_request.py 之前，必须
先有直接单测锁住语义（迁移前先写、跑绿，再搬代码，搬完再跑）。

覆盖口径（与拆分契约一一对应）：
- 三态合并：保存默认（settings_snapshot）→ 显式请求值永远赢（含 False）→
  null/"" 视同未发；旧 Hz 键（有值）摘掉保存的统一间隔默认；
- REMOVED_RUN_FIELDS → 400（精确错误文案）；
- 409 group_closed（精确状态码 + group_id/group_closed 响应字段）；
- 代表性字段校验 400（缺指令 / run_mode / manual↔watcher / home_on_stop /
  judge_interval_s / mistake_confirm_n / vla_backend / task_id / memory_scope /
  Guard 退役参数 / 指令清单互斥 / 数采溯源对 card_id×operator_id 空缺 None 非法 400）；
- 成功路径：RunSpec 字段断言 + 冻结（FrozenInstanceError）。

隔离方式：GROUPS_ROOT 重绑到临时目录（模块全局，_group_path 调用时读取）；
_vla_backends 重绑为固定假注册表（不依赖仓库/部署的 vla_backends.json）；成功
路径的请求自带 vlm_base_url/vlm_model（出厂不内置判定端点，缺省必 400）。
"""

from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import run_request  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402


def _fake_vla_backends():
    # 只需 default/by_id 两个键（/run 校验读这两个）；值不被校验路径消费。
    return {
        "default": "sim",
        "by_id": {"sim": {}, "pi0": {}},
        "options": [{"id": "sim"}, {"id": "pi0"}],
    }


# 成功路径的基线请求：单指令 + 显式判定 VLM 配置（缺省 env 在测试机上为空，
# 不带这两项会在 missing-VLM 检查上 400）。监视模型三件套（2026-10 与判定
# 解耦）：Link 缺省 monitor=mid_term，故基线必须带齐 monitor_vlm_*，否则
# 在监视门上 400（judge vlm_* 不再救援）。
BASE_REQ = {
    "instruction": "把香蕉放进碗里",
    "vlm_base_url": "http://vlm.local:8000",
    "vlm_model": "kimi-vlm",
    "monitor_vlm_base_url": "http://monitor.local:8000",
    "monitor_vlm_model": "monitor-vlm",
}


class ParseRunRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        # 长程组注册表根重绑临时目录：409/命名归一化用例在这里落注册表文件。
        patcher = mock.patch.object(
            run_request, "GROUPS_ROOT", str(Path(self.tmpdir.name) / "_groups"))
        patcher.start()
        self.addCleanup(patcher.stop)
        # VLA 白名单重绑固定假注册表：不依赖部署/仓库的 vla_backends.json 内容。
        backend_patcher = mock.patch.object(
            run_request, "_vla_backends", _fake_vla_backends)
        backend_patcher.start()
        self.addCleanup(backend_patcher.stop)

    # ── 成功路径与 RunSpec 冻结 ────────────────────────────────────────────

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_output_language_and_link_prompt_follow_explicit_then_saved(self):
        from output_language import SUPPORTED_OUTPUT_LOCALES

        for locale in SUPPORTED_OUTPUT_LOCALES:
            with self.subTest(locale=locale):
                saved = {"output_locale": locale, "link_prompt_profile": "goal_check"}
                self.assertEqual(settings_store._sanitize_settings(saved), saved)
                inherited = self._parse(BASE_REQ, saved)
                self.assertEqual((inherited.output_locale, inherited.link_prompt_profile), (locale, "goal_check"))
        saved = {"output_locale": "en-US", "link_prompt_profile": "goal_check"}
        explicit = self._parse(dict(BASE_REQ, output_locale="zh-CN", link_prompt_profile="evidence_review"), saved)
        self.assertEqual((explicit.output_locale, explicit.link_prompt_profile), ("zh-CN", "evidence_review"))
        for key in saved:
            bad = self._parse(dict(BASE_REQ, **{key: "unsupported"}), saved)
            self.assertEqual(bad.status, 400)
            self.assertIn(key, bad.body["error"])

    def test_retired_output_language_falls_back_when_loading_defaults(self):
        with mock.patch.object(settings_store.json_store, "read_dict", return_value={"output_locale": "ja-JP"}):
            saved = settings_store._load_settings()
        self.assertEqual(self._parse(BASE_REQ, saved).output_locale, "zh-CN")
        self.assertEqual(self._parse(dict(BASE_REQ, output_locale="ja-JP"), saved).status, 400)
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"output_locale": "ja-JP"})

    def test_recording_mode_follows_settings_until_recording_is_turned_off(self):
        saved = settings_store._sanitize_settings({"recording": True, "recording_mode": "log"})
        self.assertEqual(self._parse(BASE_REQ, saved).req["recording_mode"], "log")
        off = self._parse(dict(BASE_REQ, recording=False), saved).req
        self.assertIs(off["recording"], False)
        self.assertNotIn("recording_mode", off)
        collection = self._parse(dict(BASE_REQ, recording_mode="collection"), saved).req
        self.assertEqual(collection["recording_mode"], "collection")
        self.assertEqual(self._parse(dict(BASE_REQ, recording_mode="invalid"), saved).status, 400)

    def test_success_path_spec_fields_and_frozen(self):
        spec = self._parse({
            **BASE_REQ,
            "task_id": "run-abc123",
            "cycles": 120,
            "execution_scheme": "model",
            "home_on_stop": False,
            "confirm_n": 3,
        })
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertNotIsInstance(spec, run_request.RequestError)
        self.assertEqual(spec.source, "大脑/接口")
        self.assertEqual(spec.instruction, "把香蕉放进碗里")
        self.assertEqual(spec.effective_instruction, "把香蕉放进碗里")
        self.assertEqual(spec.run_mode, "joint")
        self.assertEqual(spec.execution_scheme, "model")
        self.assertIs(spec.home_on_stop, False)
        self.assertEqual(spec.home_on_stop_triggers,
                         ("complete", "error", "terminate"))
        self.assertEqual(spec.confirm_n, 3)
        self.assertEqual(spec.vla_backend, "sim")  # 未显式带 → 注册表默认
        self.assertEqual(spec.watcher_type, "vlm")
        self.assertEqual(spec.watcher_backend, "kimi")
        self.assertEqual(spec.group_id, "")
        # 快照无 master_follow 默认：tri-state 回退成显式 False（不下发）。
        self.assertIs(spec.master_follow, False)
        self.assertEqual(spec.req["cycles"], 120)
        # 冻结 dataclass：字段槽不可再赋值（发射侧只能读）。
        with self.assertRaises(dataclasses.FrozenInstanceError):
            spec.instruction = "篡改"

    def test_wallbrain_scheme_validates_timeout_band(self):
        spec = self._parse({
            **BASE_REQ,
            "watcher_scheme": "wallbrain_choice",
            "watcher_type": "vlm",
            "watcher_params": {"wallbrain_timeout_s": 240},
        })
        self.assertNotIsInstance(spec, run_request.RequestError)
        self.assertEqual(spec.watcher_scheme, "link")
        self.assertEqual(spec.link_prompt_profile, "p12a_choice")
        self.assertEqual(spec.req["vlm_base_url"], BASE_REQ["vlm_base_url"])
        self.assertEqual(spec.watcher_params["wallbrain_timeout_s"], 240.0)
        for bad in (5, 999, "slow"):
            err = self._parse({
                **BASE_REQ,
                "watcher_scheme": "wallbrain_choice",
                "watcher_type": "vlm",
                "watcher_params": {"wallbrain_timeout_s": bad},
            })
            self.assertIsInstance(err, run_request.RequestError, msg=repr(bad))
            self.assertEqual(err.status, 400)

    def test_webui_source_label(self):
        spec = self._parse({**BASE_REQ, "source": "webui"})
        self.assertEqual(spec.source, "小脑测试平台")
        spec = self._parse({**BASE_REQ, "source": "CEREBELLUM-WEB"})
        self.assertEqual(spec.source, "小脑测试平台")

    # ── 三态合并：saved → 摘键 → explicit → update ─────────────────────────

    def test_saved_default_fills_unspecified_fields(self):
        spec = self._parse(BASE_REQ, {"cycles": 500, "rtc": True})
        self.assertEqual(spec.req["cycles"], 500)
        self.assertTrue(spec.rtc)  # rtc tri-state 回退读同一快照

    def test_explicit_request_value_beats_saved_default(self):
        spec = self._parse({**BASE_REQ, "cycles": 7}, {"cycles": 500})
        self.assertEqual(spec.req["cycles"], 7)

    def test_explicit_false_beats_saved_true(self):
        # 「显式请求值永远赢，包括 false」——不能因 falsy 就被保存默认顶掉。
        spec = self._parse({**BASE_REQ, "recording": False}, {"recording": True})
        self.assertIs(spec.req["recording"], False)

    def test_null_or_empty_means_unsent_saved_survives(self):
        # 大脑 JSON 客户端常把可选字段序列化成显式 null/""——视同未发。
        spec = self._parse({**BASE_REQ, "cycles": None, "run_mode": ""}, {"cycles": 500})
        self.assertEqual(spec.req["cycles"], 500)
        self.assertEqual(spec.run_mode, "joint")

    def test_valued_legacy_hz_drops_saved_interval_default(self):
        # 请求只带 judge_hz（有值）→ 保存的 judge_interval_s 被摘掉，换算分支生效。
        spec = self._parse({**BASE_REQ, "judge_hz": 5}, {"judge_interval_s": 2.0})
        self.assertNotIn("judge_interval_s", spec.req)
        self.assertAlmostEqual(spec.judge_interval_s, 0.2)

    def test_saved_interval_used_when_request_silent(self):
        spec = self._parse(BASE_REQ, {"judge_interval_s": 2.0})
        self.assertEqual(spec.judge_interval_s, 2.0)

    def test_null_legacy_hz_keeps_saved_interval(self):
        spec = self._parse({**BASE_REQ, "judge_hz": None}, {"judge_interval_s": 2.0})
        self.assertEqual(spec.judge_interval_s, 2.0)

    # ── 分方案确认次数（建制键；接口层字段化）─────────────────────────────

    def test_scheme_confirm_keys_defaults_and_instantiation(self):
        spec = self._parse(BASE_REQ)
        for field in ("human_confirm_n", "link_confirm_n",
                      "link_confirm_window"):
            self.assertEqual(getattr(spec, field), 0, f"{field} 未带 → 0 链默认")
        spec = self._parse({**BASE_REQ,
                            "human_confirm_n": 2, "link_confirm_n": 3,
                            "link_confirm_window": 8})
        self.assertEqual(spec.human_confirm_n, 2)
        self.assertEqual(spec.link_confirm_n, 3)
        self.assertEqual(spec.link_confirm_window, 8)

    def test_guard_retired_fields_400(self):
        # Guard V4/Shadow 已整链移除：四个 Guard 专属参数 ∈ REMOVED_RUN_FIELDS，
        # 显式带键 → 400 教学报错（settings 幽灵值由启动加载链清扫、不进 req）。
        for key, value in (("guard_uri", "ws://guard.local:8100"),
                           ("guard_confirm_n", 4),
                           ("input_interval_s", 0.1),
                           ("input_hz", 20)):
            err = self._parse({**BASE_REQ, key: value})
            self.assertEqual(getattr(err, "status", None), 400, f"{key} 应 400")
            self.assertIn("已移除", err.body["error"])
            self.assertIn(key, err.body["error"])
        # 旧 Guard backend 值同样当场 400（白名单外），不静默降级。
        err = self._parse({**BASE_REQ, "watcher_backend": "guard_v4"})
        self.assertEqual(err.status, 400)
        self.assertIn("未知 watcher_backend", err.body["error"])
        err = self._parse({**BASE_REQ, "watcher_scheme": "guard_shadow"})
        self.assertEqual(err.status, 400)
        self.assertIn("未知 watcher_scheme", err.body["error"])

    def test_scheme_confirm_keys_saved_defaults_merge(self):
        spec = self._parse(BASE_REQ, {"human_confirm_n": 3,
                                      "link_confirm_window": 7})
        self.assertEqual(spec.human_confirm_n, 3)
        self.assertEqual(spec.link_confirm_window, 7)
        # 显式赢过默认，含 null（视同未发回落默认）。
        spec = self._parse({**BASE_REQ, "human_confirm_n": 1},
                           {"human_confirm_n": 3})
        self.assertEqual(spec.human_confirm_n, 1)
        spec = self._parse({**BASE_REQ, "human_confirm_n": None},
                           {"human_confirm_n": 3})
        self.assertEqual(spec.human_confirm_n, 3)

    def test_scheme_confirm_keys_out_of_band_rejected(self):
        for key, bad_values in (
                ("human_confirm_n", (0, 11, True, 1.5)),
                ("link_confirm_n", (0, 11, True, 1.5)),
                ("link_confirm_window", (0, 21, True, 1.5))):
            for bad in bad_values:
                result = self._parse({**BASE_REQ, key: bad})
                self.assertEqual(getattr(result, "status", None), 400,
                                 f"{key}={bad} 应 400")

    def test_scheme_confirm_keys_settings_sanitize(self):
        self.assertEqual(settings_store._sanitize_settings(
            {"human_confirm_n": 2})["human_confirm_n"], 2)
        self.assertEqual(settings_store._sanitize_settings(
            {"link_confirm_window": 9})["link_confirm_window"], 9)
        self.assertNotIn("guard_confirm_n",
                         settings_store._sanitize_settings(
                             {"guard_confirm_n": None}))
        for key, bad in (("human_confirm_n", 0), ("link_confirm_n", 11),
                         ("link_confirm_window", 21)):
            with self.assertRaises(ValueError, msg=f"{key}={bad}"):
                settings_store._sanitize_settings({key: bad})

    def test_human_assist_saved_default_fills_silent_launchers(self):
        self.assertTrue(self._parse(BASE_REQ).human_assist)
        self.assertFalse(self._parse(BASE_REQ, {"human_assist": False}).human_assist)
        # human_assist 已提升为 settings 键：大脑派发/执行台不带键卡片这类
        # 不显式发 human_assist 的 run，经合并层继承保存的平台默认——修复
        # 「勾了人工辅助、run 起来操作台却消失」（这类 run 快照
        # active_human_assist 恒 false、/human-assist 全 409）。
        spec = self._parse(BASE_REQ, {"human_assist": True})
        self.assertTrue(spec.human_assist)
        # 显式 False 永远赢（本条 run 显式关了辅助，不容平台默认顶掉）。
        spec = self._parse({**BASE_REQ, "human_assist": False}, {"human_assist": True})
        self.assertFalse(spec.human_assist)
        # 显式 True 同理成立（兼容旧 WebUI 总是发送该键的形态）。
        spec = self._parse({**BASE_REQ, "human_assist": True})
        self.assertTrue(spec.human_assist)

    def test_takeover_on_error_saved_default_fills_silent_launchers(self):
        # takeover_on_error（失败转接管）已提升为 settings 键：大脑派发/执行台
        # 不带键卡片这类不显式发的 run 经合并层继承保存的平台默认。
        spec = self._parse(BASE_REQ, {"takeover_on_error": True})
        self.assertTrue(spec.takeover_on_error)
        # 缺省/未保存 = False（老 wire 行为不变：确认 error 照常自动结束）。
        spec = self._parse(BASE_REQ)
        self.assertFalse(spec.takeover_on_error)
        # 显式 False 永远赢（本条 run 显式关转接管，不容平台默认顶掉）。
        spec = self._parse({**BASE_REQ, "takeover_on_error": False}, {"takeover_on_error": True})
        self.assertFalse(spec.takeover_on_error)

    def test_takeover_on_error_rejected_for_human_watcher(self):
        # 失败转接管仅自动判定头（Link/Guard）：人工 Watcher 显式送 = 矛盾请求
        # 400 教学报错（与 correction 同款哲学）……
        err = self._parse({**BASE_REQ, "watcher_type": "human",
                           "takeover_on_error": True})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("takeover_on_error", err.body["error"])
        # ……但保存过平台默认的 run 不应被挡死：合并层静默丢弃。
        spec = self._parse({**BASE_REQ, "watcher_type": "human"},
                           {"takeover_on_error": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertFalse(spec.takeover_on_error)

    # ── REMOVED_RUN_FIELDS → 400 ────────────────────────────────────────────

    def test_judge_during_takeover_retired_field_400(self):
        # 接管期间 AI 判定已整链移除（接管就是接管，接管期恒只认人工判断）：
        # ∈ REMOVED_RUN_FIELDS，显式带键 → 400 教学报错（settings 幽灵值由
        # 启动加载链清扫、不进 req）。
        for value in (True, False):
            err = self._parse({**BASE_REQ, "judge_during_takeover": value})
            self.assertEqual(getattr(err, "status", None), 400)
            self.assertIn("已移除", err.body["error"])
            self.assertIn("judge_during_takeover", err.body["error"])

    def test_removed_run_field_rejected_400(self):
        err = self._parse({**BASE_REQ, "quick_takeover": True})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("已移除", err.body["error"])
        self.assertIn("quick_takeover", err.body["error"])

    def test_removed_run_fields_sorted_in_message(self):
        err = self._parse({**BASE_REQ, "vla_uri": "x", "control_dt_s": 1})
        self.assertEqual(err.status, 400)
        # 排序列出（control_dt_s 在 vla_uri 前），一次性全报。
        self.assertLess(
            err.body["error"].index("control_dt_s"),
            err.body["error"].index("vla_uri"))

    # ── 409 group_closed（状态码与响应体逐字保持） ──────────────────────────

    def _write_group(self, group_id, entry):
        root = Path(run_request.GROUPS_ROOT)
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{group_id}.json").write_text(
            json.dumps(entry, ensure_ascii=False), encoding="utf-8")

    def test_closed_group_rejected_409(self):
        gid = "grp-closed1234"
        self._write_group(gid, {
            "group_id": gid, "name": "日落任务", "closed_at": 1750000000.0,
            "members": ["run-old1"],
        })
        err = self._parse({**BASE_REQ, "group_id": gid})
        self.assertEqual(err.status, 409)
        self.assertEqual(err.body["group_id"], gid)
        self.assertIs(err.body["group_closed"], True)
        self.assertEqual(
            err.body["error"],
            "长程任务「日落任务」已由操作员结束，不能继续挂靠；如需同类任务请新建")

    def test_open_group_canonical_name_wins(self):
        gid = "grp-open123456"
        self._write_group(gid, {
            "group_id": gid, "name": "注册表名", "closed_at": None, "members": [],
        })
        spec = self._parse({**BASE_REQ, "group_id": gid, "group_name": "过时标签"})
        self.assertEqual(spec.group_id, gid)
        # 注册表名字是权威——调用方侧的陈旧/改名标签不会分叉历史。
        self.assertEqual(spec.group_name, "注册表名")

    def test_group_name_only_mints_group_id(self):
        spec = self._parse({**BASE_REQ, "group_name": "新故事线"})
        self.assertTrue(spec.group_id.startswith("grp-"))
        self.assertEqual(len(spec.group_id), len("grp-") + 10)
        self.assertEqual(spec.group_name, "新故事线")

    def test_invalid_group_id_400(self):
        err = self._parse({**BASE_REQ, "group_id": "../escape"})
        self.assertEqual(err.status, 400)
        self.assertIn("invalid group_id", err.body["error"])

    # ── 代表性字段校验 400 早退 ─────────────────────────────────────────────

    def test_missing_any_instruction_form_400(self):
        err = self._parse({k: v for k, v in BASE_REQ.items()
                           if k != "instruction"})
        self.assertEqual(err.status, 400)
        self.assertEqual(
            err.body["error"], "provide instruction, or task[/detail], or instructions[]")

    def test_task_detail_form_accepted(self):
        spec = self._parse({
            "task": "收拾桌面", "detail": "把杯子放到 rack 上层",
            "vlm_base_url": BASE_REQ["vlm_base_url"],
            "vlm_model": BASE_REQ["vlm_model"],
            "monitor_vlm_base_url": BASE_REQ["monitor_vlm_base_url"],
            "monitor_vlm_model": BASE_REQ["monitor_vlm_model"],
        })
        self.assertEqual(spec.effective_instruction, "把杯子放到 rack 上层")

    def test_run_mode_maps_only_to_explicit_observe_or_rejects(self):
        warnings = []
        spec = self._parse({**BASE_REQ, "run_mode": "watcher",
                            "_run_warnings": warnings})
        self.assertEqual(spec.execution_scheme, "observe")
        self.assertEqual(spec.run_mode, "watcher")
        self.assertEqual(warnings[0],
            "run_mode=watcher 已映射为 execution_scheme=observe：仅观察，不启动 VLA、遥操或回零。")
        for retired in ("vla", "joint", "turbo"):
            err = self._parse({**BASE_REQ, "run_mode": retired})
            self.assertIsInstance(err, run_request.RequestError)
            self.assertEqual(err.status, 400)
        conflict = self._parse({**BASE_REQ, "run_mode": "watcher",
                                "execution_scheme": "model"})
        self.assertIsInstance(conflict, run_request.RequestError)

    def test_observe_scheme_never_means_teleoperation(self):
        spec = self._parse({**BASE_REQ, "execution_scheme": "observe"})
        self.assertEqual(spec.run_mode, "watcher")
        self.assertEqual(spec.execution_scheme, "observe")

    def test_manual_scheme_derives_watcher_mode(self):
        # 选人工遥操即遥操:不再需要也不接受配套 run_mode 声明。
        spec = self._parse({**BASE_REQ, "execution_scheme": "manual"})
        self.assertEqual(spec.execution_scheme, "manual")
        self.assertEqual(spec.run_mode, "watcher")

    # ── 以遥操启动（start_teleop）────────────────────────────────────

    def test_start_teleop_defaults_off(self):
        spec = self._parse(BASE_REQ)
        self.assertIs(spec.start_teleop, False)

    def test_start_teleop_explicit_true_and_saved_default(self):
        spec = self._parse({**BASE_REQ, "start_teleop": True})
        self.assertIs(spec.start_teleop, True)
        # 保存默认铺底（大脑/卡片不带键的入口三态合并跟随）。
        spec = self._parse(BASE_REQ, {"start_teleop": True})
        self.assertIs(spec.start_teleop, True)
        # 显式 false 永远赢保存默认。
        spec = self._parse({**BASE_REQ, "start_teleop": False},
                           {"start_teleop": True})
        self.assertIs(spec.start_teleop, False)

    def test_start_teleop_must_be_bool(self):
        err = self._parse({**BASE_REQ, "start_teleop": "yes"})
        self.assertEqual(err.status, 400)
        self.assertIn("start_teleop", err.body["error"])

    def test_start_teleop_manual_explicit_true_400(self):
        # 语义冲突教学报错：manual 启动即人工遥操，无需「以遥操启动」。
        err = self._parse({**BASE_REQ, "execution_scheme": "manual",
                           "start_teleop": True})
        self.assertEqual(err.status, 400)
        self.assertIn("start_teleop", err.body["error"])

    def test_start_teleop_manual_saved_default_ignored(self):
        # 仅保存默认开着时：manual 不报错、开关也不生效（静默忽略）。
        spec = self._parse({**BASE_REQ, "execution_scheme": "manual"},
                           {"start_teleop": True})
        self.assertEqual(spec.execution_scheme, "manual")
        self.assertIs(spec.start_teleop, False)

    def test_home_on_stop_must_be_bool(self):
        err = self._parse({**BASE_REQ, "home_on_stop": "yes"})
        self.assertEqual(err.status, 400)
        self.assertIn("home_on_stop", err.body["error"])

    def test_home_on_stop_triggers_are_validated_and_preserve_empty(self):
        spec = self._parse({**BASE_REQ,
                            "home_on_stop_triggers": ["error", "error", "complete"]})
        self.assertEqual(spec.home_on_stop_triggers, ("error", "complete"))
        spec = self._parse({**BASE_REQ, "home_on_stop_triggers": []})
        self.assertEqual(spec.home_on_stop_triggers, ())
        err = self._parse({**BASE_REQ, "home_on_stop_triggers": ["budget"]})
        self.assertEqual(err.status, 400)
        self.assertIn("home_on_stop_triggers", err.body["error"])

    def test_home_duration_uses_the_run_override_or_saved_default(self):
        self.assertEqual(self._parse(BASE_REQ, {"home_duration_s": 2.0}).home_duration_s, 2.0)
        self.assertEqual(self._parse({**BASE_REQ, "home_duration_s": 3.4},
                                     {"home_duration_s": 2.0}).home_duration_s, 3.4)
        for value in (True, 0, 4.1, "invalid"):
            with self.subTest(value=value):
                err = self._parse({**BASE_REQ, "home_duration_s": value})
                self.assertEqual(err.status, 400)
                self.assertIn("home_duration_s", err.body["error"])

    def test_judge_interval_out_of_band_400(self):
        err = self._parse({**BASE_REQ, "judge_interval_s": 11.0})
        self.assertEqual(err.status, 400)
        self.assertIn("judge_interval_s", err.body["error"])

    def test_mistake_confirm_n_out_of_range_400(self):
        err = self._parse({**BASE_REQ, "mistake_confirm_n": 6})
        self.assertEqual(err.status, 400)
        self.assertIn("mistake_confirm_n", err.body["error"])

    def test_takeover_confirmations_removed_from_wire_400(self):
        # Guard 接管连判独立键已整链移除（本质重复「确认次数」——Guard 桥的接
        # 管防抖默认跟随 confirm_n，接管后果走接管设定那套）：显式送键 400。
        err = self._parse({**BASE_REQ, "takeover_confirmations": 2})
        self.assertEqual(err.status, 400)
        self.assertIn("已移除", err.body["error"])
        self.assertIn("takeover_confirmations", err.body["error"])

    def test_unknown_vla_backend_400(self):
        err = self._parse({**BASE_REQ, "vla_backend": "nope"})
        self.assertEqual(err.status, 400)
        self.assertIn("未知 VLA", err.body["error"])

    def test_manual_scheme_skips_vla_backend_whitelist(self):
        # 人工遥操(仅 Watcher)不起 VLA 进程：注册表为空也不能挡住判定-only run。
        with mock.patch.object(run_request, "_vla_backends",
                               lambda: {"default": "", "by_id": {}}):
            spec = self._parse({**BASE_REQ, "execution_scheme": "manual"})
        self.assertEqual(spec.vla_backend, "")

    def test_invalid_task_id_400(self):
        err = self._parse({**BASE_REQ, "task_id": "../escape"})
        self.assertEqual(err.status, 400)
        self.assertIn("invalid task_id", err.body["error"])

    def test_invalid_memory_scope_400(self):
        err = self._parse({**BASE_REQ, "memory_scope": "../escape"})
        self.assertEqual(err.status, 400)
        self.assertIn("invalid memory_scope", err.body["error"])

    def test_guard_watcher_rejected_whole_request(self):
        # 旧 Guard 调用的完整形态（backend + uri）：guard_uri 命中 REMOVED 先 400。
        err = self._parse({**BASE_REQ, "watcher_backend": "guard_v4",
                           "guard_uri": "ws://guard.local:8100"})
        self.assertEqual(err.status, 400)
        self.assertIn("已移除", err.body["error"])

    def test_missing_vlm_config_400_for_link_default(self):
        # 出厂不内置判定端点：Link（kimi）判定缺 vlm_base_url/vlm_model → 400。
        # VLM_BASE_URL_DEFAULT/VLM_MODEL_DEFAULT 是 env 快照常量——钉到空串，
        # 避免测试机恰好配置了 VLM_WATCHER_* 时用例翻车。
        with mock.patch.object(run_request, "VLM_BASE_URL_DEFAULT", ""), \
                mock.patch.object(run_request, "VLM_MODEL_DEFAULT", ""):
            err = self._parse({"instruction": BASE_REQ["instruction"]})
        self.assertEqual(err.status, 400)
        self.assertIn("模型判定需配置", err.body["error"])
        self.assertIn("vlm_base_url", err.body["error"])

    # ── 指令清单（§4.2） ────────────────────────────────────────────────────

    def test_instruction_list_accepted_and_joined(self):
        req = {k: v for k, v in BASE_REQ.items() if k != "instruction"}
        spec = self._parse({**req, "instructions": ["抓取香蕉", "放进碗里"]})
        self.assertEqual(spec.instructions, ["抓取香蕉", "放进碗里"])
        self.assertEqual(spec.instruction, "抓取香蕉 → 放进碗里")
        self.assertEqual(spec.effective_instruction, "抓取香蕉 → 放进碗里")

    def test_instruction_list_mutually_exclusive_with_detail(self):
        req = {k: v for k, v in BASE_REQ.items() if k != "instruction"}
        err = self._parse({**req, "instructions": ["a"], "detail": "b"})
        self.assertEqual(err.status, 400)
        self.assertIn("互斥", err.body["error"])

    def test_instruction_list_guard_backend_400(self):
        # Guard V4/Shadow 已整链移除：带 Guard backend 的多步清单请求当场 400
        # （未知 watcher_backend），不再放行。
        req = {k: v for k, v in BASE_REQ.items() if k != "instruction"}
        err = self._parse({**req,
                           "instructions": ["抓取香蕉", "放进碗里"],
                           "watcher_backend": "guard_v4"})
        self.assertEqual(err.status, 400)
        self.assertIn("未知 watcher_backend", err.body["error"])

    def test_step_meta_aligns_with_instructions_or_single_step(self):
        meta = {"expected_container": {"container": "grey bowl", "same_class_total": 2,
                                       "expected_count_when_complete": 1},
                "scene_notes": "two fruits on the table"}
        req = {k: v for k, v in BASE_REQ.items() if k != "instruction"}
        spec = self._parse({**req, "instructions": ["抓取香蕉", "放进碗里"], "step_meta": [{}, meta]})
        self.assertEqual(spec.step_meta[1]["scene_notes"], "two fruits on the table")
        self.assertEqual(spec.step_meta[1]["expected_container"]["remaining_allowed_outside"], 1)
        err = self._parse({**req, "instructions": ["抓取香蕉", "放进碗里"], "step_meta": [meta]})
        self.assertEqual(err.status, 400)
        # 单指令 run：恰好一项声明落到唯一的一步；多于一项 400
        spec = self._parse({**BASE_REQ, "detail": "把香蕉放进碗里", "step_meta": [meta]})
        self.assertEqual(spec.step_meta[0]["expected_container"]["container"], "grey bowl")
        err = self._parse({**BASE_REQ, "detail": "把香蕉放进碗里", "step_meta": [meta, meta]})
        self.assertEqual(err.status, 400)

    # 注：run_mode=vla 档位的清单 400 无法经 /run 触达——run_mode wire 键已退役
    # （由 execution_scheme 派生，仅 joint/watcher 两档），相关校验是遗留防线。

    # ── 数采溯源对（任务卡片批次 3b） ────────────────────────────────────────

    def test_provenance_pair_defaults_to_none(self):
        # 旧调用不带这对字段：None 语义（非数采 run），wire 形状零变化。
        spec = self._parse(dict(BASE_REQ))
        self.assertIsNone(spec.card_id)
        self.assertIsNone(spec.operator_id)

    def test_provenance_pair_accepted(self):
        spec = self._parse({
            **BASE_REQ,
            "card_id": "tc-0123456789abcdef",
            "operator_id": "linhai",
        })
        self.assertEqual(spec.card_id, "tc-0123456789abcdef")
        self.assertEqual(spec.operator_id, "linhai")

    def test_provenance_pair_whitespace_only_is_none(self):
        # 空白串视同未发（前端空输入框常见形态），不当非法值 400。
        spec = self._parse({**BASE_REQ, "card_id": "  ", "operator_id": ""})
        self.assertIsNone(spec.card_id)
        self.assertIsNone(spec.operator_id)

    def test_invalid_card_id_400(self):
        for bad in ("tc-short", "tc-0123456789ABCDEF", "run-abc123", "tc-0123456789abcdef0"):
            err = self._parse({**BASE_REQ, "card_id": bad})
            self.assertEqual(err.status, 400, msg=bad)
            self.assertIn("card_id", err.body["error"])

    def test_invalid_operator_id_400(self):
        for bad in ("带中文", "-leading-dash", "has space", "x" * 65):
            err = self._parse({**BASE_REQ, "operator_id": bad})
            self.assertEqual(err.status, 400, msg=bad)
            self.assertIn("operator_id", err.body["error"])

    def test_operator_id_whitelist_boundaries(self):
        # 与卡片 created_by 同一规则（task_cards.OPERATOR_RE）：字母数字开头、
        # . _ - 可续、≤64。
        spec = self._parse({
            **BASE_REQ,
            "operator_id": "a" + "." * 63,
            "card_id": "tc-fedcba9876543210",
        })
        self.assertEqual(spec.operator_id, "a" + "." * 63)
        self.assertEqual(spec.card_id, "tc-fedcba9876543210")

    # ── 判定状态圈选（watcher_states） ────────────────────────────────────

    def test_watcher_states_default_is_none(self):
        spec = self._parse(BASE_REQ)
        self.assertIsNone(spec.watcher_states)
        # Link + motion_monitor 预设（未声明 supported_states）= 全三态能力。
        self.assertEqual(spec.watcher_capability, ["complete", "mistake", "error"])

    def test_watcher_states_valid_selection(self):
        spec = self._parse({**BASE_REQ, "watcher_states": ["complete", "error"]})
        self.assertEqual(spec.watcher_states, ["complete", "error"])

    def test_watcher_states_unknown_state_400(self):
        err = self._parse({**BASE_REQ, "watcher_states": ["complet"]})
        self.assertEqual(err.status, 400)
        self.assertIn("未知判定状态", err.body["error"])

    def test_watcher_states_empty_400(self):
        err = self._parse({**BASE_REQ, "watcher_states": []})
        self.assertEqual(err.status, 400)
        self.assertIn("非空数组", err.body["error"])

    def test_watcher_states_over_capability_400(self):
        # mock 收窄能力上限（如某 Link 预设声明无 mistake；Guard 时代由引擎
        # 收窄，引擎已移除）——圈选越界 → 400 教学报错并点名。
        with mock.patch.object(run_request, "state_capability",
                               return_value=["complete", "error"]):
            err = self._parse({**BASE_REQ, "watcher_states": ["complete", "mistake"]})
        self.assertEqual(err.status, 400)
        self.assertIn("不支持", err.body["error"])
        self.assertIn("mistake", err.body["error"])

    def test_watcher_states_human_capability(self):
        spec = self._parse({**BASE_REQ, "watcher_type": "human"})
        self.assertEqual(spec.watcher_capability, ["complete", "mistake", "error"])

    def test_removed_retriever_scheme_is_rejected(self):
        err = self._parse({**BASE_REQ, "watcher_scheme": "retriever_pipeline"})
        self.assertEqual(err.status, 400)
        self.assertIn("watcher_scheme", err.body["error"])

    def test_old_saved_retriever_selection_does_not_block_link(self):
        spec = self._parse(BASE_REQ, snapshot={
            "watcher_scheme": "retriever_pipeline", "watcher_params": {"reward_hz": 2},
        })
        self.assertEqual(spec.watcher_scheme, "link")
        self.assertEqual(spec.watcher_params, {})

    @mock.patch("brain_vision.configured", return_value=True)
    def test_link_and_monitor_use_brain_when_both_lanes_are_unconfigured(self, _configured):
        spec = self._parse({"instruction": "观察"})
        self.assertEqual(spec.req["vlm_base_url"], "brain://default")
        self.assertEqual(spec.monitor_vlm_base_url, "brain://default")

    @mock.patch("brain_vision.configured", return_value=True)
    def test_independent_override_preserves_the_other_lanes_default(self, _configured):
        link_only = {k: v for k, v in BASE_REQ.items() if not k.startswith("monitor_")}
        spec = self._parse(link_only)
        self.assertEqual(spec.req["vlm_base_url"], BASE_REQ["vlm_base_url"])
        self.assertEqual(spec.monitor_vlm_base_url, "brain://default")
        spec = self._parse({k: v for k, v in BASE_REQ.items() if not k.startswith("vlm_")})
        self.assertEqual(spec.req["vlm_base_url"], "brain://default")
        self.assertEqual(spec.monitor_vlm_base_url, BASE_REQ["monitor_vlm_base_url"])

    @mock.patch("brain_vision.configured", return_value=True)
    def test_clearing_saved_overrides_uses_brain_for_this_run(self, _configured):
        req = {key: "" for key in BASE_REQ if key != "instruction"}
        spec = self._parse(req, snapshot=BASE_REQ)
        self.assertEqual(spec.req["vlm_base_url"], "brain://default")
        self.assertEqual(spec.monitor_vlm_base_url, "brain://default")

    def test_brain_source_preserves_inactive_overrides(self):
        spec = self._parse(
            {"vlm_source": "brain", "monitor_vlm_source": "brain"},
            snapshot={**BASE_REQ, "monitor_params": {"vlm_base_url": "http://old.test", "vlm_model": "old"}},
        )
        self.assertEqual(spec.req["vlm_base_url"], "brain://default")
        self.assertEqual(spec.monitor_vlm_base_url, "brain://default")
        self.assertNotIn("vlm_model", spec.monitor_params)

    def test_explicit_legacy_override_wins_over_saved_brain_source(self):
        spec = self._parse(BASE_REQ, snapshot={
            "vlm_source": "brain", "monitor_vlm_source": "brain",
        })
        self.assertEqual(spec.req["vlm_model"], BASE_REQ["vlm_model"])
        self.assertEqual(spec.monitor_vlm_model, BASE_REQ["monitor_vlm_model"])

    def test_p12a_accepts_brain_source(self):
        spec = self._parse({**BASE_REQ, "link_prompt_profile": "p12a_choice", "vlm_source": "brain"})
        self.assertEqual(spec.link_prompt_profile, "p12a_choice")
        self.assertEqual(spec.req["vlm_base_url"], "brain://default")

    def test_legacy_wallbrain_scheme_accepts_brain_source(self):
        spec = self._parse({**BASE_REQ, "watcher_scheme": "wallbrain_choice", "vlm_source": "brain"})
        self.assertEqual(spec.watcher_scheme, "link")
        self.assertEqual(spec.link_prompt_profile, "p12a_choice")
        self.assertEqual(spec.req["vlm_base_url"], "brain://default")

    @mock.patch("brain_vision.configured", return_value=True)
    def test_partial_overrides_require_configuration(self, _configured):
        for fields in ({"vlm_model": "partial"}, {"monitor_vlm_base_url": "http://example.test"},
                       {"watcher_scheme": "wallbrain_choice", "vlm_source": "independent"}):
            with self.subTest(fields=fields):
                err = self._parse({"instruction": "观察", **fields})
                self.assertEqual(err.status, 400)

    def test_explicit_correction_without_mistake_400(self):
        err = self._parse({**BASE_REQ, "correction": True,
                           "watcher_states": ["complete", "error"]})
        self.assertEqual(err.status, 400)
        self.assertIn("纠错依赖 mistake", err.body["error"])

    def test_saved_correction_silently_dropped_without_mistake(self):
        # 保存的默认 correction=true 遇上本次圈选无 mistake：静默丢弃（合并层哲学）。
        spec = self._parse(
            {"watcher_states": ["complete", "error"]},
            snapshot={**BASE_REQ, "correction": True})
        self.assertIsNone(spec.correction)
        self.assertEqual(spec.watcher_states, ["complete", "error"])

    def test_saved_incompatible_states_silently_dropped(self):
        # 保存的圈选含 mistake，本次能力上限不支持：静默丢弃默认（合并层哲学）。
        with mock.patch.object(run_request, "state_capability",
                               return_value=["complete", "error"]):
            spec = self._parse(
                BASE_REQ,
                snapshot={"watcher_states": ["complete", "mistake", "error"]})
        self.assertIsNone(spec.watcher_states)

    # ── 判定首帧来源（judge_initial_frame） ────────────────────────────────

    def test_initial_frame_absent_is_none(self):
        spec = self._parse(BASE_REQ)
        self.assertIsNone(spec.judge_initial_frame,
                          "未发 = 不下发 argv，watcher 走自己的 env 链")

    def test_initial_frame_accepts_legacy_boolean(self):
        # 旧前端/旧卡片发的是布尔：true = 历史默认那一档（指令开始帧）。
        self.assertEqual(
            self._parse({**BASE_REQ, "judge_initial_frame": True}).judge_initial_frame,
            "instruction")
        self.assertEqual(
            self._parse({**BASE_REQ, "judge_initial_frame": False}).judge_initial_frame,
            "off")

    def test_initial_frame_accepts_string_modes(self):
        for mode in ("off", "instruction", "task"):
            spec = self._parse({**BASE_REQ, "judge_initial_frame": mode})
            self.assertEqual(spec.judge_initial_frame, mode)

    def test_initial_frame_explicit_garbage_is_400(self):
        err = self._parse({**BASE_REQ, "judge_initial_frame": "whenever"})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("judge_initial_frame", err.body["error"])

    def test_initial_frame_saved_garbage_silently_dropped(self):
        # 保存的平台默认里是坏值：静默丢弃（回落到 watcher env 链），不挡发车。
        spec = self._parse(BASE_REQ, snapshot={"judge_initial_frame": "whenever"})
        self.assertIsNone(spec.judge_initial_frame)

    def test_initial_frame_saved_boolean_still_honoured(self):
        spec = self._parse(BASE_REQ, snapshot={"judge_initial_frame": False})
        self.assertEqual(spec.judge_initial_frame, "off")

    # ── 接管等效判定（takeover_judge_equivalent[_state]） ──────────────────

    def test_takeover_equivalent_defaults_off_mistake(self):
        spec = self._parse(BASE_REQ)
        self.assertIs(spec.takeover_judge_equivalent, False)
        self.assertEqual(spec.takeover_judge_equivalent_state, "mistake")

    def test_takeover_equivalent_on_enabled_target_accepted(self):
        spec = self._parse({**BASE_REQ, "takeover_judge_equivalent": True,
                            "takeover_judge_equivalent_state": "error"})
        self.assertIs(spec.takeover_judge_equivalent, True)
        self.assertEqual(spec.takeover_judge_equivalent_state, "error")

    def test_takeover_equivalent_bad_state_400(self):
        err = self._parse({**BASE_REQ, "takeover_judge_equivalent_state": "oops"})
        self.assertEqual(err.status, 400)
        self.assertIn("takeover_judge_equivalent_state", err.body["error"])

    def test_takeover_equivalent_non_bool_400(self):
        err = self._parse({**BASE_REQ, "takeover_judge_equivalent": "yes"})
        self.assertEqual(err.status, 400)

    def test_takeover_equivalent_target_not_selected_explicit_400(self):
        # 圈选只留 complete/error，显式开等效且目标 mistake（缺省）→ 400 教学。
        err = self._parse({**BASE_REQ,
                           "watcher_states": ["complete", "error"],
                           "takeover_judge_equivalent": True})
        self.assertEqual(err.status, 400)
        self.assertIn("接管等效目标", err.body["error"])
        self.assertIn("mistake", err.body["error"])

    def test_takeover_equivalent_target_over_capability_explicit_400(self):
        # mock 收窄能力上限（无 mistake）：显式等效 mistake 直接 400（方案没带该选项）。
        with mock.patch.object(run_request, "state_capability",
                               return_value=["complete", "error"]):
            err = self._parse({**BASE_REQ, "takeover_judge_equivalent": True})
        self.assertEqual(err.status, 400)
        self.assertIn("接管等效目标", err.body["error"])

    def test_takeover_equivalent_narrowed_error_target_ok(self):
        # 收窄能力（无 mistake）但带错误：等效 error 合法（按「方案带对应选项才可选」）。
        with mock.patch.object(run_request, "state_capability",
                               return_value=["complete", "error"]):
            spec = self._parse({**BASE_REQ,
                                "takeover_judge_equivalent": True,
                                "takeover_judge_equivalent_state": "error"})
        self.assertIs(spec.takeover_judge_equivalent, True)
        self.assertEqual(spec.takeover_judge_equivalent_state, "error")

    def test_takeover_equivalent_saved_conflict_silently_off(self):
        # 保存的默认「等效开+目标 mistake」遇上收窄能力：静默关等效，不挡发车。
        with mock.patch.object(run_request, "state_capability",
                               return_value=["complete", "error"]):
            spec = self._parse(
                BASE_REQ,
                snapshot={"takeover_judge_equivalent": True,
                          "takeover_judge_equivalent_state": "mistake"})
        self.assertIs(spec.takeover_judge_equivalent, False)

    def test_takeover_equivalent_off_still_validates_target_vocab(self):
        # 主开关关也照样校验目标词表（表单/卡片把非法词拦在入库前，请求层双保险）。
        err = self._parse({**BASE_REQ, "takeover_judge_equivalent": False,
                           "takeover_judge_equivalent_state": "oops"})
        self.assertEqual(err.status, 400)

    # ── 记忆层接入（memory_vlm_*）与长期记忆模式（long_memory_mode） ─────────

    def test_model_defaults_to_both_long_memory_sources(self):
        spec = self._parse(BASE_REQ)
        self.assertIs(spec.long_memory_bridge, True)
        self.assertIs(spec.long_memory_builtin, True)
        spec = self._parse({**BASE_REQ, "monitor": "none"})
        self.assertIs(spec.long_memory_bridge, True)
        self.assertIs(spec.long_memory_builtin, False)
        spec = self._parse(BASE_REQ, {"monitor": "none"})
        self.assertEqual(spec.monitor, "none")
        self.assertIs(spec.long_memory_builtin, False)
        spec = self._parse({**BASE_REQ, "long_memory_bridge": False})
        self.assertIs(spec.long_memory_bridge, False)
        self.assertIs(spec.long_memory_builtin, True)

    def test_memory_vlm_keys_silently_accepted(self):
        # memory_vlm_* 已随进程内记忆车道退役删除（2026-10）：/run 不再解析它
        # 们——老卡带着这些键照常 200（静默受理，不进 REMOVED_RUN_FIELDS），
        # 单给、成对给都不再触发「成对」校验。
        for extra in ({"memory_vlm_base_url": "http://mem:30000/v1"},
                      {"memory_vlm_model": "kimi-k3"},
                      {"memory_vlm_base_url": "http://mem:30000/v1",
                       "memory_vlm_model": "kimi-k3"}):
            self.assertIsInstance(self._parse({**BASE_REQ, **extra}),
                                  run_request.RunSpec)

    def test_long_memory_mode_vocabulary(self):
        err = self._parse({**BASE_REQ, "long_memory_mode": "shared"})
        self.assertEqual(err.status, 400)
        self.assertIn("bridge/builtin/off", err.body["error"])
        for ok, bridge, builtin in (("bridge", True, False), ("off", False, False)):
            spec = self._parse({**BASE_REQ, "long_memory_mode": ok})
            self.assertIs(spec.long_memory_bridge, bridge)
            self.assertIs(spec.long_memory_builtin, builtin)

    def test_long_memory_new_keys_independent(self):
        spec = self._parse({**BASE_REQ, "long_memory_bridge": False,
                            "long_memory_builtin": True})
        self.assertIs(spec.long_memory_bridge, False)
        self.assertIs(spec.long_memory_builtin, True)
        self.assertTrue(spec.long_lane_on)
        err = self._parse({**BASE_REQ, "long_memory_bridge": "yes"})
        self.assertEqual(err.status, 400)
        self.assertIn("需为布尔", err.body["error"])

    def test_builtin_requires_monitor(self):
        # 内置 = Monitor 叙述的定期压缩：显式 builtin + 显式关监视 = 400 教学
        # （不再是旧的「需开启中期层」——watcher 进程内中期车道已整链退役）。
        err = self._parse({**BASE_REQ, "long_memory_mode": "builtin",
                           "monitor": "none"})
        self.assertEqual(err.status, 400)
        self.assertIn("需要开启 Monitor", err.body["error"])
        err = self._parse({**BASE_REQ, "long_memory_builtin": True,
                           "monitor": "none"})
        self.assertEqual(err.status, 400)

    def test_builtin_maps_and_lane_echo(self):
        spec = self._parse({**BASE_REQ, "long_memory_mode": "builtin"})
        self.assertIs(spec.long_memory_builtin, True)
        self.assertIs(spec.long_memory_bridge, False)
        self.assertTrue(spec.long_lane_on)
        self.assertIs(spec.mid_lane_on, False)

    def test_new_and_legacy_long_keys_conflict_400(self):
        # 新开关与旧三档键同时显式 = 400 教学（单一事实源）；旧 long_lane 与
        # builtin 同给不再是矛盾——它控制的进程内车道已退役，显式给值静默无效。
        err = self._parse({**BASE_REQ, "long_memory_builtin": True,
                           "long_memory_mode": "bridge"})
        self.assertEqual(err.status, 400)
        self.assertIn("二选一", err.body["error"])
        spec = self._parse({**BASE_REQ, "long_memory_mode": "builtin",
                            "long_lane": False})
        self.assertIs(spec.long_memory_builtin, True)


class RulesSchemeParseTests(unittest.TestCase):
    """规则判定头（watcher_type=rules，2026-09 建制）的 /run 纯验证单测。

    建制语义（与 /run formatter 同一屋）：
    - 规则方案的判定来源 = 启用规则（当前唯一规则 = 归位判断）——全缺口径
      （显式关 + 缺省 + settings 显式关）恒 400 教学：全空启动 = 静默永判
      ongoing，与「未启用状态恒静默不判」的根本性区别；
    - 人工判定不提供规则兜底——显式 human+home_judge → 400；settings 冲突
      键随保存默认静默剥离（旧机器受的伤痊愈时自保）；
    - human_assist：用户定调放宽——规则是自动判定头的一档，与 Link 同款
      受理人工辅助（显式 true 直发生效、保存默认照常铺底）；
    - takeover_on_error / correction / 记忆层：档外键——显式矛盾请求恒
      400，保存默认静默剥离（全平台同一纪律）。
    """

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        patcher = mock.patch.object(
            run_request, "GROUPS_ROOT", str(Path(self.tmpdir.name) / "_groups"))
        patcher.start()
        self.addCleanup(patcher.stop)
        backend_patcher = mock.patch.object(
            run_request, "_vla_backends", _fake_vla_backends)
        backend_patcher.start()
        self.addCleanup(backend_patcher.stop)

    RULES_REQ = {
        "instruction": "把香蕉放进碗里",
        "watcher_type": "rules",
        "watcher_scheme": "rules",
        "home_judge": True,
    }

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_rules_baseline_ok_no_vlm_required(self):
        # 规则头不看模型配置端也合法（serv 侧 vlm_* 必填门仅 vlm wire 类型）。
        spec = self._parse(self.RULES_REQ)
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertEqual(spec.watcher_type, "rules")
        self.assertEqual(spec.watcher_scheme, "rules")
        self.assertIs(spec.human_assist, True)
        self.assertIs(spec.takeover_on_error, False)
        self.assertIs(spec.home_judge, True)

    def test_rules_without_home_judge_400_explicit_false(self):
        err = self._parse({**self.RULES_REQ, "home_judge": False})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("没有判定来源", err.body["error"])

    def test_rules_without_home_judge_400_absent(self):
        err = self._parse({"instruction": "把香蕉放进碗里",
                           "watcher_type": "rules"})
        self.assertEqual(err.status, 400)
        self.assertIn("home_judge", err.body["error"])

    def test_rules_home_judge_from_saved_default(self):
        # 裸接口发车不带键 → settings 保存的归位判断铺底，规则判定照常起步。
        spec = self._parse({"instruction": "把香蕉放进碗里",
                            "watcher_type": "rules"},
                           {"home_judge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.home_judge, True)

    def test_rules_explicit_human_assist_ok(self):
        # 用户定调放宽：规则头与 Link 同款受理人工辅助——显式 true 直发
        # 生效（规则票节奏里人可覆盖/推进/终局）。
        spec = self._parse({**self.RULES_REQ, "human_assist": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.human_assist, True)

    def test_rules_saved_human_assist_inherited(self):
        # 保存的平台默认照常铺底（与 Link 同一条三态合并链）。
        spec = self._parse(self.RULES_REQ, {"human_assist": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.human_assist, True)

    def test_rules_explicit_takeover_on_error_400_saved_dropped(self):
        err = self._parse({**self.RULES_REQ, "takeover_on_error": True})
        self.assertEqual(err.status, 400)
        self.assertIn("takeover_on_error", err.body["error"])
        spec = self._parse(self.RULES_REQ, {"takeover_on_error": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.takeover_on_error, False)

    def test_rules_explicit_correction_400(self):
        # 纠错是模型判定衍生（mistake 纠偏链）；规则判定头只表达 complete——
        # 显式 correction=true 走「纠错仅 Link/人工支持」既有闸 400 教学。
        err = self._parse({**self.RULES_REQ, "correction": True})
        self.assertEqual(err.status, 400)
        self.assertIn("纠错仅 Link", err.body["error"])

    def test_rules_saved_correction_dropped(self):
        # 保存过的 Link 纠错默认剪入规则方案 → 静默剥离（watcher_type != "vlm"
        # 既有条款），异常机器自愈。
        spec = self._parse(self.RULES_REQ, {"correction": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertFalse(spec.correction)

    def test_rules_explicit_builtin_memory_400_saved_dropped(self):
        # 中期/长期是模型概念：规则判定头不吃长期记忆。显式 builtin = 400 教学；
        # 保存的 builtin 默认静默降级关（车道键本就恒 False）。
        err = self._parse({**self.RULES_REQ, "long_memory_mode": "builtin"})
        self.assertEqual(err.status, 400)
        self.assertIn("仅 Link 自动判定头支持", err.body["error"])
        err = self._parse({**self.RULES_REQ, "long_memory_builtin": True})
        self.assertEqual(err.status, 400)
        spec = self._parse(self.RULES_REQ,
                           {"long_memory_mode": "builtin", "mid_lane": True,
                            "long_lane": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.long_memory_builtin, False)
        self.assertIs(spec.long_memory_bridge, False)
        self.assertIs(spec.mid_lane_on, False)
        self.assertIs(spec.long_lane_on, False)

    def test_rules_explicit_bridge_400_saved_dropped(self):
        # 通讯档桥 = 读大脑权威副本进判定上下文，仅 Link（vlm）头消费
        # （rules 不下发 argv；human_watcher parse_known_args 吞掉）：
        # 显式带桥（含 legacy mode=bridge）= 400 教学（RUN_API 口径）；
        # 保存的桥默认静默剥离——台账 long_lane 不再记骗人的 true。
        # 人工头同口径（RUN_API：规则/人工头显式带 = 400，保存默认静默剥离）。
        err = self._parse({**self.RULES_REQ, "long_memory_bridge": True})
        self.assertEqual(err.status, 400)
        self.assertIn("仅 Link 自动判定头支持", err.body["error"])
        err = self._parse({**self.RULES_REQ, "long_memory_mode": "bridge"})
        self.assertEqual(err.status, 400)
        err = self._parse({**BASE_REQ, "watcher_type": "human",
                            "long_memory_bridge": True})
        self.assertEqual(err.status, 400)
        spec = self._parse(self.RULES_REQ, {"long_memory_bridge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.long_memory_bridge, False)
        self.assertIs(spec.long_lane_on, False)
        spec = self._parse({**BASE_REQ, "watcher_type": "human"},
                            {"long_memory_bridge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.long_memory_bridge, False)

    def test_human_explicit_home_judge_400(self):
        err = self._parse({**BASE_REQ, "watcher_type": "human",
                           "home_judge": True})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("人工判定不需要规则兜底", err.body["error"])

    def test_human_saved_home_judge_dropped(self):
        # settings 幽灵值（旧版本曾允许人工+归位）——痊愈机器静默剥离即自愈。
        spec = self._parse({**BASE_REQ, "watcher_type": "human"},
                           {"home_judge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.home_judge, False)

    def test_rules_confirm_channel_uses_link_sliding_window_keys(self):
        # 规则票与 Link 票同一滑窗管道：link_confirm_* 透传进 spec。
        spec = self._parse({**self.RULES_REQ,
                            "link_confirm_n": 2, "link_confirm_window": 3})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertEqual(spec.link_confirm_n, 2)
        self.assertEqual(spec.link_confirm_window, 3)

    def test_rules_saved_link_cadence_silently_dropped(self):
        # 2026-09 v3：规则头内部固定 0.2s/拍采样——保存的 Link 判定间隔默认
        # （如 judge_interval_s=2.5 / 旧 Hz）在规则方案下静默剥离，否则老
        # settings 复活节奏、watcher 内部默认轮不上。
        spec = self._parse(self.RULES_REQ, {"judge_interval_s": 2.5})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertEqual(spec.judge_interval_s, 0.0)
        spec = self._parse(self.RULES_REQ, {"judge_hz": 5})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertEqual(spec.judge_interval_s, 0.0)

    def test_rules_explicit_cadence_honored_wire_compat(self):
        # 显式请求键照常用（wire 兼容保留，非面板参数）——band 校验同 Link。
        spec = self._parse({**self.RULES_REQ, "judge_interval_s": 0.5})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertAlmostEqual(spec.judge_interval_s, 0.5)
        err = self._parse({**self.RULES_REQ, "judge_interval_s": 40.0})
        self.assertEqual(err.status, 400)


class MonitorSchemeParseTests(unittest.TestCase):
    """Monitor 方案（2026-09 监视通道）的 /run 纯验证单测。

    建制语义：中期记忆唯一棚 = Monitor（独立监视进程，中期只走邮件、
    抄送自己 = watcher 判定上下文）。判定缺省映射承接现行行为（Link
    开中期、规则/人工关）；旧 mid_lane/memory 键按同义映射兼容，显式
    矛盾 400 教学；builtin 进程内记忆栈显式时点 = Monitor 让位。
    """

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        patcher = mock.patch.object(
            run_request, "GROUPS_ROOT", str(Path(self.tmpdir.name) / "_groups"))
        patcher.start()
        self.addCleanup(patcher.stop)
        backend_patcher = mock.patch.object(
            run_request, "_vla_backends", _fake_vla_backends)
        backend_patcher.start()
        self.addCleanup(backend_patcher.stop)

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_default_link_maps_to_mid_term_and_lanes_off(self):
        # 现行 Link 行为承接（中期记忆开着）——但来源已迁 Monitor：watcher
        # 进程内车道整链退役；长期缺省 = 通讯桥（老调用零变化，桥照发）。
        spec = self._parse(BASE_REQ)
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertEqual(spec.monitor, "mid_term")
        self.assertIs(spec.mid_lane_on, False)
        self.assertIs(spec.long_lane_on, True)

    def test_legacy_mid_lane_keys_map_ids(self):
        spec = self._parse(BASE_REQ)
        self.assertEqual(spec.monitor, "mid_term")
        spec = self._parse({**BASE_REQ, "mid_lane": False})
        self.assertEqual(spec.monitor, "none")
        spec = self._parse({**BASE_REQ, "mid_lane": True})
        self.assertEqual(spec.monitor, "mid_term")

    def test_explicit_monitor_none_disables_mid(self):
        spec = self._parse({**BASE_REQ, "monitor": "none"})
        self.assertEqual(spec.monitor, "none")
        self.assertIs(spec.mid_lane_on, False)

    def test_explicit_contradiction_400(self):
        err = self._parse({**BASE_REQ, "monitor": "none", "mid_lane": True})
        self.assertEqual(err.status, 400)
        self.assertIn("二选一", err.body["error"])
        err = self._parse({**BASE_REQ, "monitor": "mid_term", "mid_lane": False})
        self.assertEqual(err.status, 400)

    def test_monitor_vocabulary_and_params_validation(self):
        err = self._parse({**BASE_REQ, "monitor": "sidecar"})
        self.assertEqual(err.status, 400)
        self.assertIn("none/mid_term", err.body["error"])
        spec = self._parse({**BASE_REQ, "monitor_params": {
            "mid_term_s": 20, "mid_frames": 8, "report_level": 2,
            "alert_level": 1, "watch_rules": "看到小兔子要通知",
            "alert_cooldown_s": 30, "thinking_mid": False,
        }})
        self.assertEqual(spec.monitor_params["mid_term_s"], 20.0)
        self.assertEqual(spec.monitor_params["mid_frames"], 8)
        self.assertEqual(spec.monitor_params["report_level"], 2)
        # 观察窗口/节奏/细节图 2026-09 复核新增：各自成带，窗口大于节奏是重叠
        # （特性，不是错误），只有越界才 400。
        tuned = self._parse({**BASE_REQ, "monitor_params": {
            "mid_term_s": 10, "window_s": 30, "layout": "grid", "details": 2,
        }})
        self.assertEqual(tuned.monitor_params["window_s"], 30.0)
        self.assertEqual(tuned.monitor_params["layout"], "grid")
        self.assertEqual(tuned.monitor_params["details"], 2)
        for bad, key in (({"mid_term_s": 0.2}, "mid_term_s"),
                         ({"window_s": 999}, "window_s"),
                         ({"mid_frames": 999}, "mid_frames"),
                         ({"details": 11}, "details"),
                         ({"layout": "spiral"}, "layout"),
                         ({"report_level": 4}, "report_level"),
                         ({"thinking": "yes"}, "thinking")):
            err = self._parse({**BASE_REQ, "monitor_params": bad})
            self.assertEqual(err.status, 400, key)
            self.assertIn(f"monitor_params.{key}", err.body["error"])

    def test_monitor_needs_vlm_channel(self):
        # 人工判定头不吃主判定 VLM 门——此处触发的是 Monitor 自己的模型门。
        req = {"instruction": "收拾", "watcher_type": "human",
               "monitor": "mid_term"}
        err = self._parse(req)
        self.assertEqual(err.status, 400)
        self.assertIn("monitor_vlm_base_url", err.body["error"])
        # monitor_params 专属端点单给即可起。
        spec = self._parse({**req, "monitor_params": {
            "vlm_base_url": "http://mem.local:8000", "vlm_model": "k3"}})
        self.assertEqual(spec.monitor, "mid_term")

    def test_monitor_vlm_decoupled_from_judge(self):
        # 2026-10 用户定调：监视模型与判定完全解耦——判定 vlm_* / 部署 env
        # 都不救援（memory_vlm_* 已退役静默受理），没填就不能用（400 教学式）。
        req = {"instruction": "收拾", "watcher_type": "human",
               "monitor": "mid_term",
               "vlm_base_url": "http://vlm.local:8000", "vlm_model": "kimi-vlm",
               "memory_vlm_base_url": "http://mem.local:8000",
               "memory_vlm_model": "k3"}
        err = self._parse(req)
        self.assertEqual(err.status, 400)
        self.assertIn("monitor_vlm_model", err.body["error"])
        self.assertIn("monitor_vlm_base_url", err.body["error"])
        self.assertIn("monitor_vlm_model", err.body["error"])
        # 顶层三件套起。
        spec = self._parse({**req, "monitor_vlm_base_url":
                            "http://mon.local:8000",
                            "monitor_vlm_model": "mon-vlm"})
        self.assertEqual(spec.monitor_vlm_base_url, "http://mon.local:8000")
        self.assertEqual(spec.monitor_vlm_model, "mon-vlm")
        # 成对纪律：单给地址 400。
        err = self._parse({**req, "monitor_vlm_base_url":
                           "http://mon.local:8000"})
        self.assertEqual(err.status, 400)
        self.assertIn("成对给", err.body["error"])

    def test_monitor_vlm_settings_snapshot_fills(self):
        # 保存的平台默认（settings 层）铺底 monitor_vlm_*：请求未发即生效，
        # 显式请求恒赢；密钥永不来自 settings（settings=False）。
        req = {"instruction": "收拾", "watcher_type": "human",
               "monitor": "mid_term"}
        snapshot = {"monitor_vlm_base_url": "http://saved.local:8000",
                    "monitor_vlm_model": "saved-vlm"}
        spec = self._parse(req, snapshot)
        self.assertEqual(spec.monitor_vlm_base_url, "http://saved.local:8000")
        self.assertEqual(spec.monitor_vlm_model, "saved-vlm")
        spec2 = self._parse({**req, "monitor_vlm_base_url":
                             "http://req.local:8000",
                             "monitor_vlm_model": "req-vlm"}, snapshot)
        self.assertEqual(spec2.monitor_vlm_base_url, "http://req.local:8000")
        self.assertEqual(spec2.monitor_vlm_model, "req-vlm")
        # 快照只铺 url/model：密钥留在请求侧（卡片交付通道）。
        self.assertEqual(spec.monitor_vlm_api_key, "")

    def test_monitor_params_rejects_vlm_api_key(self):
        # run.json 会整包回显 monitor_params——密钥塞信封 = 落盘，400 教学。
        err = self._parse({**BASE_REQ, "monitor_params": {
            "vlm_api_key": "sk-leak"}})
        self.assertEqual(err.status, 400)
        self.assertIn("monitor_vlm_api_key", err.body["error"])

    def test_rules_default_none_explicit_monitor_ok(self):
        rules_req = {"instruction": "收", "watcher_type": "rules",
                     "watcher_scheme": "rules", "home_judge": True,
                     "vlm_base_url": "http://vlm.local:8000",
                     "vlm_model": "kimi-vlm"}
        spec = self._parse(rules_req)
        self.assertEqual(spec.monitor, "none")
        spec = self._parse({**rules_req, "monitor": "mid_term",
                           **{k: BASE_REQ[k] for k in
                              ("monitor_vlm_base_url", "monitor_vlm_model")}})
        self.assertEqual(spec.monitor, "mid_term")
        self.assertIs(spec.watcher_type, "rules")
        # 监视开 + 规则头：模型以 monitor（而非判定）身份被需要——2026-10 起
        # 与判定解耦，判定 vlm_* 不救援，monitor_vlm_* 缺失 400。
        err = self._parse({"instruction": "收", "watcher_type": "rules",
                           "home_judge": True, "monitor": "mid_term"})
        self.assertEqual(err.status, 400)

    def test_builtin_explicit_wins_monitor_silent_default(self):
        # 显式内置 = Monitor 叙述的定期压缩：监视（非显式）被拉起而非让位——
        # 2026-10 起内置跑在监视进程里，依赖在场。双向显式同给照常成立。
        spec = self._parse({**BASE_REQ, "long_memory_mode": "builtin"},
                           {"monitor": "none"})
        self.assertEqual(spec.monitor, "mid_term")
        self.assertIs(spec.long_memory_builtin, True)
        self.assertTrue(spec.long_lane_on)
        spec = self._parse({**BASE_REQ, "long_memory_mode": "builtin",
                           "monitor": "mid_term"},
                          {"mid_lane": False})
        self.assertEqual(spec.monitor, "mid_term")
        self.assertIs(spec.long_memory_builtin, True)

    def test_monitor_explicit_saved_builtin_survives(self):
        # monitor 显式 + 保存的 builtin：内置 = Monitor 叙述压缩，监视在场即
        # 成立——不再改派 bridge（互斥仲裁已随进程内车道一起退役）。
        spec = self._parse({**BASE_REQ, "monitor": "mid_term"},
                           {"long_memory_mode": "builtin", "mid_lane": False})
        self.assertEqual(spec.monitor, "mid_term")
        self.assertIs(spec.long_memory_builtin, True)
        self.assertIs(spec.long_memory_bridge, False)
        self.assertIs(spec.mid_lane_on, False)
        self.assertTrue(spec.long_lane_on)

    def test_both_from_saved_defaults_builtin_wins(self):
        # 双双保存默认（老 Link+builtin 机器的 settings 形态）：内置依赖监视
        # ——Monitor 被拉起，builtin 在监视进程里跑压缩（老的进程内压缩迁到
        # 监视进程，语义等价）。
        spec = self._parse(BASE_REQ,
                           {"long_memory_mode": "builtin", "mid_lane": True,
                            "long_lane": True})
        self.assertEqual(spec.monitor, "mid_term")
        self.assertIs(spec.long_memory_builtin, True)
        self.assertIs(spec.long_memory_bridge, False)
        self.assertTrue(spec.long_lane_on)
        self.assertIs(spec.mid_lane_on, False)

    def test_saved_mid_lane_default_maps_silently(self):
        # 老 settings 存过 mid_lane=true：显式请求无 monitor 时映射承接；显式
        # monitor=none 时保存的旧键不挡路（铺底不教学，与 cadence 同纪律）。
        spec = self._parse(BASE_REQ, {"mid_lane": True})
        self.assertEqual(spec.monitor, "mid_term")
        spec = self._parse({**BASE_REQ, "monitor": "none"}, {"mid_lane": True})
        self.assertEqual(spec.monitor, "none")

    def test_agent_mode_needs_no_vlm_and_drops_saved_monitor(self):
        spec = self._parse({
            "instruction": "只做一步",
            "watcher_scheme": "agent",
            "vla_backend": "sim",
        }, {"watcher_type": "vlm", "watcher_backend": "kimi",
            "monitor": "mid_term"})
        self.assertFalse(isinstance(spec, run_request.RequestError), spec)
        self.assertEqual((spec.watcher_scheme, spec.watcher_type),
                         ("agent", "agent"))
        self.assertEqual(spec.watcher_backend, "none")
        # No built-in judge/observation child is launched for agent runs.
        self.assertEqual(spec.monitor, "none")

    def test_agent_mode_rejects_explicit_monitor(self):
        err = self._parse({
            "instruction": "只做一步",
            "watcher_scheme": "agent",
            "monitor": "mid_term",
            "vla_backend": "sim",
        })
        self.assertEqual(err.status, 400)
        self.assertIn("monitor=none", err.body["error"])

    def test_none_mode_is_passive_and_rejects_multi_step(self):
        spec = self._parse({
            "instruction": "只做一步",
            "watcher_scheme": "none",
            "vla_backend": "sim",
        })
        self.assertFalse(isinstance(spec, run_request.RequestError), spec)
        self.assertEqual((spec.watcher_scheme, spec.monitor), ("none", "none"))
        err = self._parse({
            "instructions": ["第一步", "第二步"],
            "watcher_scheme": "none",
            "vla_backend": "sim",
        })
        self.assertEqual(err.status, 400)
        self.assertIn("被动执行", err.body["error"])


if __name__ == "__main__":
    unittest.main()
