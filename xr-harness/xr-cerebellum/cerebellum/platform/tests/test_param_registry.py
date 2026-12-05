"""参数注册表防漏测试（param_registry）——「新参数漏注册就红」的自动化。

四路对账，全部以**消费侧真实代码**为基准（不是另一份手写清单）：
1. 源码抽取：正则扫 run_request.py / settings_store.py / watcher_registry.py 里
   `req.get("x")`、`body.get("x")`、`"x" in body` 形式真实读取的键 —— 消费侧新
   写一个 req.get("new_switch") 而没进注册表，本测试当场红；
2. settings 基线：settings=True 键集 == settings_store.SETTINGS_KEYS 字面量
   （迁移期双向冻结：批次二翻依赖方向前，两边谁漂都红）；
3. watcher 注册表：WATCHER_REGISTRY 各方案 parameters ∪ 旧 Hz 别名 ⊆ 注册表；
4. 前端导出键 fixtures：RunForm.buildConfigGroups 现有导出键（手抄冻结基线，
   前端加导出键忘了注册此处会红——以注释指向源位置便于同步）。

另附结构不变量：secret ⇒ 不导出不落盘、panel 必在 PANEL_LABELS、键唯一。
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import param_registry  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402
from watcher_registry import WATCHER_REGISTRY  # noqa: E402

_PLATFORM = Path(__file__).resolve().parent.parent

# 源码抽取的忽略集：这些「键」不是 /run 运行参数（settings 的请求控制键、
# 循环变量形态等）。加新忽略必须写明理由。
_EXTRACT_IGNORE = {
    # /settings 处理器的请求控制键（不是运行参数）。
    "reset",
    # 乐观并发游标是写请求控制字段，不是运行参数。
    "expected_revision",
    # 画面轨迹标定（回放显示偏好）：settings_store 清洗 + display_settings 透
    # 出到 GET /settings——刻意不进快照/注册表：不是运行参数，不随 /run 合并。
    "trajectory_overlay",
    # watcher_registry 里的旧 Hz 换算循环用变量名拼键，抽取面外（键本身已注册）。
}

# run_request / settings_store 之外的消费形态补充：watcher_registry 的旧 Hz
# 姊妹键与 memory 别名出现在**元组字面量**里（不是 .get 调用），显式列出。
_EXTRA_CONSUMED = {"judge_hz", "memory"}

# 前端 RunForm.buildConfigGroups 的导出键冻结基线（web/src/components/
# RunForm.vue 的 buildConfigGroups/system0Group 分组；system0 组走独立端点不在
# 此列）。前端在此加键而注册表没有 → 此处红，提示同步注册。
_FRONTEND_EXPORT_KEYS = {
    # 运动执行方案（run_mode 字段已下线：档位由 execution_scheme 派生，不再注册）
    "execution_scheme", "cycles", "vla_backend", "vla_timeout_s", "rtc",
    "master_follow", "home_on_stop", "recording",
    "takeover_replay", "takeover_replay_speed_ratio",
    "takeover_parallel_reason", "takeover_reason_required",
    "takeover_judge_equivalent", "takeover_judge_equivalent_state",
    "error_reason_required", "complete_reason_required",
    "correction_reason_required",
    "takeover_dialog_toast", "takeover_voice_auto_begin",
    "takeover_voice_auto_send", "takeover_reason_toast",
    "takeover_reason_auto_send",
    # Watcher 方案
    "watcher_scheme", "watcher_type", "watcher_backend", "watcher_params",
    "watcher_states",
    "enforce_stop", "confirm_n", "judge_interval_s", "correction",
    "mistake_confirm_n", "correction_cycles", "max_corrections_per_step",
    "judge_initial_frame", "human_assist", "takeover_on_error",
    "home_judge", "home_judge_tolerance_deg",
    "motion_judge", "motion_judge_timeout_s",
    "thinking", "thinking_judge",
    "mid_lane", "long_lane", "long_memory_mode", "memory",
    "long_memory_bridge", "long_memory_builtin",
    "mid_term_s", "long_term_midterms",
    # Watcher VLM 接入
    "vlm_base_url", "vlm_model", "llm_base_url", "llm_model",
    # 大脑回邮目标由调用方随 /run 附带，不属于平台导出
    "group_name",
    # grounding / 录制 / ASR
    "grounding_prompt", "grounding_threshold", "recording",
    # 录制空窗口四类开关（RunForm 录制带子选项；2026-09）
    "record_skip_replay_adjust", "record_skip_reason_input",
    "record_skip_pause", "record_skip_vla_wait",
    "asr_url", "asr_enabled", "asr_recognize", "asr_streaming",
    "asr_delivery_mode", "asr_partial_mode", "asr_vad_backend",
    "asr_vad_max_end_silence_time", "asr_vad_max_start_silence_time",
    "asr_vad_max_single_segment_time", "asr_vad_speech_noise_thres",
    "asr_vad_sil_to_speech_time_thres", "asr_vad_speech_to_sil_time_thres",
    "asr_auto_stop_silence_ms", "asr_auto_stop_min_ms",
    "asr_auto_stop_rms_threshold",
    # 判定弹窗展示 / 语音交互偏好（运动执行方案导出组）
    "judge_dialog_toast", "judge_voice_auto_begin", "judge_voice_auto_send",
}

# 抽取模式：直接消费形态。req.get("x") / req["x"] / body.get("x") /
# ("x" in body) / value.get("x")（resolve 链上的 req 别名）。大小写敏感、只取
# 纯小写参数名（与 wire 键约定一致）。
_KEY_ACCESS = re.compile(
    r"""(?:req|body|request|effective_req|params|raw)\b[.\[]\s*(?:get\(\s*)?["']([a-z][a-z0-9_]{1,40})["']""")


def _extract_consumed_keys():
    keys = set(_EXTRA_CONSUMED)
    for module in ("run_request.py", "data_sources/settings_store.py", "watcher_registry.py"):
        text = (_PLATFORM / module).read_text(encoding="utf-8")
        for match in _KEY_ACCESS.finditer(text):
            key = match.group(1)
            if key not in _EXTRACT_IGNORE:
                keys.add(key)
    return keys


class RegistryCoverageTests(unittest.TestCase):
    def test_every_consumed_key_registered(self):
        consumed = _extract_consumed_keys()
        missing = sorted(consumed - set(param_registry.PARAM_REGISTRY))
        self.assertEqual(missing, [], "消费侧读了键但注册表没有——请补 param_registry 声明")

    def test_settings_keys_baseline(self):
        # 迁移期双向冻结：声明与手写白名单必须逐键一致，直到批次二把
        # settings_store.SETTINGS_KEYS 改为引用派生值为止。
        self.assertEqual(param_registry.settings_keys(), settings_store.SETTINGS_KEYS)

    def test_watcher_registry_parameters_covered(self):
        scheme_params = set()
        for entry in WATCHER_REGISTRY.values():
            scheme_params.update(entry.get("parameters") or ())
        missing = sorted(scheme_params - set(param_registry.PARAM_REGISTRY))
        self.assertEqual(missing, [], "WATCHER_REGISTRY 方案参数未注册")

    def test_frontend_export_keys_covered(self):
        missing = sorted(_FRONTEND_EXPORT_KEYS - set(param_registry.PARAM_REGISTRY))
        self.assertEqual(missing, [], "前端导出键未注册——请同步 param_registry 与冻结基线")


class RegistryStructureTests(unittest.TestCase):
    def test_secret_never_exported_or_persisted(self):
        """密钥纪律：可存平台默认，但只进机密侧文件、永不导出。

        2026-10-26 起 `vlm_api_key` / `monitor_vlm_api_key` 允许 settings=True
        （否则 MCP 自主发车每次都得在 overrides 里传密钥，缺了就 401 →
        watcher_unhealthy → 安全停）。随之而来的是更强的边界：
        * 绝不 export（卡片/导出明文外发）；
        * 落在 `<data_root>/cerebellum_settings_secrets.json`（0600），
          不进对外的 settings 快照/回执——回执只给 `*_set` + 尾号。
        """
        for spec in param_registry.PARAM_REGISTRY.values():
            if not spec.secret:
                continue
            self.assertFalse(spec.export, spec.key + " 密钥不得导出")
            if spec.settings:
                self.assertIn(spec.key, settings_store.SETTINGS_SECRET_KEYS,
                              spec.key + " 允许入平台默认，但必须登记为机密侧键")

    def test_panels_known_and_payload_shape(self):
        payload = param_registry.registry_payload()
        known = {p["id"] for p in payload["panels"]}
        for spec in param_registry.PARAM_REGISTRY.values():
            self.assertIn(spec.panel, known, spec.key + " 的 panel 未定义标签")
        # 派生 payload 的每条声明键唯一且可 JSON 化（tuple→list）。
        keys = [p["key"] for p in payload["params"]]
        self.assertEqual(len(keys), len(set(keys)))
        for p in payload["params"]:
            self.assertIn("label", p)
            self.assertNotIsInstance(p.get("band"), tuple)

    def test_export_panels_grouping(self):
        panels = param_registry.export_panels()
        by_id = {p["panel"]: p for p in panels}
        # 指令面板不进 groups（卡片 instruction 块承载）。
        self.assertNotIn("instruction", by_id)
        # 每个导出面板至少一键，且全部键 export=True。
        for panel in panels:
            self.assertTrue(panel["params"])
        exported = {p["key"] for panel in panels for p in panel["params"]}
        for key in exported:
            self.assertTrue(param_registry.PARAM_REGISTRY[key].export)
        # 密钥绝不出现。
        self.assertNotIn("vlm_api_key", exported)


class PageLayoutTests(unittest.TestCase):
    """页面任务提交栏布局（PAGE_SECTIONS / page_layout_payload）结构不变量：
    页面布局是 CLI/Agent「页面上现在怎么设的」的单一分组源——任何一个组键
    漂出注册表、页面分区顺序被改、或偏好影子白名单对不上，都该在这里红。"""

    def test_section_order_matches_runform(self):
        ids = [s[0] for s in param_registry.PAGE_SECTIONS]
        self.assertEqual(ids, ["draft", "system-settings", "motion",
                               "watcher", "xr-harness", "system0"])

    def test_settings_group_keys_registered_and_unique(self):
        seen = []
        for sec_id, _label, kind, groups in param_registry.PAGE_SECTIONS:
            self.assertIsInstance(sec_id, str)
            if kind != "settings-groups":
                continue
            for _gid, _glabel, keys in groups:
                self.assertTrue(keys, "空分组不该存在")
                seen.extend(keys)
        missing = sorted(set(seen) - set(param_registry.PARAM_REGISTRY))
        self.assertEqual(missing, [], "页面布局引用了未注册的键——先补 ParamSpec")
        self.assertEqual(len(seen), len(set(seen)), "同一键出现在两个页面分组里")

    def test_ui_pref_keys_have_layout_home(self):
        grouped = {key for sec_id, _label, kind, groups
                   in param_registry.PAGE_SECTIONS if kind == "settings-groups"
                   for _gid, _glabel, keys in groups for key in keys}
        for key in param_registry.UI_PREF_KEYS:
            self.assertIn(key, grouped, key + " 在偏好白名单但页面布局没有家")
            self.assertIsNotNone(param_registry.get_param(key), key)

    def test_page_layout_payload_shape(self):
        payload = param_registry.page_layout_payload()
        self.assertTrue(payload["ok"])
        self.assertEqual(sorted(payload["ui_pref_keys"]),
                         sorted(param_registry.UI_PREF_KEYS))
        for section in payload["sections"]:
            self.assertIn(section["kind"], ("draft", "settings-groups",
                                            "xr-harness", "system0"))
            if section["kind"] == "settings-groups":
                self.assertTrue(section["groups"])
            else:
                self.assertNotIn("groups", section)
        # 布局 payload 可 JSON 化（/page-layout 端点直出）。
        import json as _json
        _json.dumps(payload, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
