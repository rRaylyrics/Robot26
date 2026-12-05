"""任务卡片域测试（task_cards）——整卡校验矩阵 / 导入去重 / 导出剥离 / LLM 标题链。

业务不变量（数采纪律）在本文件钉死：
- 卡片是数据：sanitize 后不含 runtime 与时间戳（服务端域）；secret=True 的
  密钥键可入卡（显式交付通道），export=False 的非密钥键仍拒；
- groups 只收 param_registry 里 export=True 的键（secret 密钥例外）——
  task_id/instructions 等逐任务数据进 groups 会被执行模式拍平进 /run，
  破坏「每轮铸造新采集包」；
- 导入去重：同 ID 同内容幂等（不重写文件）、不同内容覆盖且保留 created_at；
- LLM 链：req llm_* > settings llm_* > settings vlm_*，key 走 env 兜底。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data_sources.task_cards as task_cards  # noqa: E402

_VALID_CARD_ID = "tc-0123456789abcdef"
# vla_registry 最小合法条目：id/label/uri(ws://)；transport 走缺省。
_VALID_VLA_DEF = {"id": "card_backend", "label": "卡带后端",
                  "uri": "ws://127.0.0.1:9000/infer"}


def _card(**overrides):
    """最小合法整卡（数采卡片的典型形状：single 指令 + 两组参数 + 判定任务）。"""
    card = {
        "kind": "xr-cerebellum-task-card",
        "schema_version": 1,
        "card_id": _VALID_CARD_ID,
        "title": "叠毛巾单臂采集",
        "summary": "把毛巾叠成三等份并按压定型",
        "purpose": "collection",
        "created_by": "linhai",
        "instruction": {"mode": "single", "instruction": "把毛巾叠成三等份"},
        "groups": [
            {"panel": "motion", "params": {"run_mode": "joint", "cycles": 50}},
            {"panel": "watcher", "params": {"watcher_scheme": "link",
                                            "confirm_n": 2}},
        ],
        "collector_notes": "注意左手边起始",
    }
    card.update(overrides)
    return card


class CardRootTestCase(unittest.TestCase):
    """共用脚手架：临时卡片目录隔离（env 缺省指向 /data 数据卷，测试不可写）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_root = task_cards.CARDS_ROOT
        task_cards.CARDS_ROOT = self._tmp.name
        self.addCleanup(setattr, task_cards, "CARDS_ROOT", self._old_root)
        # env 密钥兜底可能把未配置场景悄悄变「已配置」，逐用例清掉。
        self._env = mock.patch.dict(
            os.environ, {}, clear=False)
        for name in ("VLM_WATCHER_API_KEY", "CEREBELLUM_VLM_API_KEY"):
            os.environ.pop(name, None)
        self._env.start()
        self.addCleanup(self._env.stop)


class SanitizeCardTests(CardRootTestCase):
    def test_minimal_card_normalized(self):
        out = task_cards.sanitize_card(_card())
        self.assertEqual(out["card_id"], _VALID_CARD_ID)
        self.assertEqual(out["purpose"], "collection")
        # 注入的服务端域字段一律剥离：时间戳重打、runtime 只由 save_card 写入。
        dirty = _card(created_at_unix_ms=1, updated_at_unix_ms=2,
                      runtime={"vla_backend_installed": "x"})
        out = task_cards.sanitize_card(dirty)
        self.assertNotIn("runtime", out)
        self.assertNotIn("created_at_unix_ms", out)
        self.assertNotIn("updated_at_unix_ms", out)
        # 判定任务预设层已取消：卡片不再携带 watcher_task（判据 = Link 内置）。
        self.assertNotIn("watcher_task", out)

    def test_minimal_fields_required(self):
        for key in ("kind", "schema_version", "card_id", "title",
                    "instruction"):
            body = _card()
            body.pop(key)
            with self.assertRaises(ValueError, msg=key):
                task_cards.sanitize_card(body)
        # 新卡片以 tags 为唯一分类入口；旧的 purpose/card_type 只补稳定兼容默认值。
        tag_first = _card()
        tag_first.pop("purpose", None)
        tag_first.pop("card_type", None)
        normalized = task_cards.sanitize_card(tag_first)
        self.assertEqual(normalized["purpose"], "collection")
        self.assertEqual(normalized["card_type"], "experience")
        with self.assertRaises(ValueError):
            task_cards.sanitize_card(_card(kind="something-else"))
        with self.assertRaises(ValueError):
            task_cards.sanitize_card(_card(schema_version=2))
        with self.assertRaises(ValueError):
            task_cards.sanitize_card("not a dict")

    def test_card_id_rules(self):
        # 粘贴导入必须自带 ID。
        with self.assertRaisesRegex(ValueError, "card_id 缺失"):
            task_cards.sanitize_card(_card(card_id=""))
        # 新建允许缺省由服务端铸造。
        out = task_cards.sanitize_card(_card(card_id=""), allow_missing_id=True)
        self.assertRegex(out["card_id"], r"^tc-[0-9a-f]{16}$")
        for bad in ("TC-0123456789abcdef", "tc-0123456789abcde",
                    "tc-0123456789abcdefg", "tc-0123456789ABCDEF"):
            with self.assertRaisesRegex(ValueError, "card_id 不合法", msg=bad):
                task_cards.sanitize_card(_card(card_id=bad))

    def test_text_field_caps(self):
        with self.assertRaisesRegex(ValueError, "title 不能为空"):
            task_cards.sanitize_card(_card(title="   "))
        with self.assertRaisesRegex(ValueError, "title 过长"):
            task_cards.sanitize_card(_card(title="字" * 121))
        with self.assertRaisesRegex(ValueError, "summary 过长"):
            task_cards.sanitize_card(_card(summary="字" * 601))
        with self.assertRaisesRegex(ValueError, "collector_notes 过长"):
            task_cards.sanitize_card(_card(collector_notes="字" * 2001))
        # purpose 归一大小写后校验词表（四档：collection/evaluation/demo/debug）。
        self.assertEqual(task_cards.sanitize_card(_card(purpose="Evaluation"))["purpose"],
                         "evaluation")
        self.assertEqual(task_cards.sanitize_card(_card(purpose="Demo"))["purpose"], "demo")
        self.assertEqual(task_cards.sanitize_card(_card(purpose="DEBUG"))["purpose"], "debug")
        with self.assertRaisesRegex(ValueError, "purpose"):
            task_cards.sanitize_card(_card(purpose="smoke-test"))

    def test_created_by_whitelist(self):
        for bad in ("带空格 x", "a b", "x" * 65, "-leading-dash", "带中文"):
            with self.assertRaisesRegex(ValueError, "created_by 不合法", msg=bad):
                task_cards.sanitize_card(_card(created_by=bad))
        # 可缺省（POST /cards 由服务端从 operator 补）。
        out = task_cards.sanitize_card(_card(created_by=""))
        self.assertNotIn("created_by", out)

    def test_instruction_single(self):
        with self.assertRaisesRegex(ValueError, "至少其一非空"):
            task_cards.sanitize_card(
                _card(instruction={"mode": "single"}))
        with self.assertRaisesRegex(ValueError, "instruction.instruction 过长"):
            task_cards.sanitize_card(_card(instruction={
                "mode": "single", "instruction": "字" * 201}))
        with self.assertRaisesRegex(ValueError, "detail 过长"):
            task_cards.sanitize_card(_card(instruction={
                "mode": "single", "instruction": "ok", "detail": "字" * 501}))
        # task 形态等价；空串键不落盘。
        out = task_cards.sanitize_card(_card(instruction={
            "mode": "single", "task": "叠毛巾", "detail": ""}))
        self.assertEqual(out["instruction"], {"mode": "single", "task": "叠毛巾"})

    def test_instruction_list_reuses_plan_rules(self):
        with self.assertRaisesRegex(ValueError, "instruction.steps"):
            task_cards.sanitize_card(_card(instruction={
                "mode": "instruction-list", "steps": ["第一步", "  "]}))
        with self.assertRaisesRegex(ValueError, "instruction.steps"):
            task_cards.sanitize_card(_card(instruction={
                "mode": "instruction-list", "steps": [f"第{i}步" for i in range(21)]}))
        out = task_cards.sanitize_card(_card(instruction={
            "mode": "instruction-list", "steps": [" 取毛巾 ", "叠三等份"]}))
        self.assertEqual(out["instruction"]["steps"], ["取毛巾", "叠三等份"])
        # Plan 的总目标属于指令块本身，导出/导入不能只保留步骤而丢 episode 上下文。
        out = task_cards.sanitize_card(_card(instruction={
            "mode": "instruction-list", "task": "整理整张桌面",
            "steps": ["取走杯子", "擦拭桌面"]}))
        self.assertEqual(out["instruction"]["task"], "整理整张桌面")
        with self.assertRaisesRegex(ValueError, "instruction.task 过长"):
            task_cards.sanitize_card(_card(instruction={
                "mode": "instruction-list", "task": "字" * 201,
                "steps": ["一步"]}))
        with self.assertRaisesRegex(ValueError, "instruction.mode"):
            task_cards.sanitize_card(_card(instruction={"mode": "plan"}))

    def test_groups_registry_discipline(self):
        # 未注册键拒绝。
        with self.assertRaisesRegex(ValueError, "不可入卡片.*new_switch"):
            task_cards.sanitize_card(_card(groups=[
                {"panel": "motion", "params": {"new_switch": True}}]))
        # 注册了但 export=False 的键同样拒绝：task_id 会破坏每轮新采集包，
        # judge_hz 是旧 wire 别名（卡片只该带 judge_interval_s）。
        for key in ("task_id", "instructions", "judge_hz", "input_hz",
                    "memory_scope"):
            with self.assertRaisesRegex(ValueError, "不可入卡片.*" + key, msg=key):
                task_cards.sanitize_card(_card(groups=[
                    {"panel": "watcher", "params": {key: "x"}}]))
        # secret=True 的密钥键例外放行：卡片是显式交付通道（「用了谁，导出
        # 谁」——VLM 方案组才带密钥）；密钥仍不落平台默认（/settings 侧）。
        out = task_cards.sanitize_card(_card(groups=[
            {"panel": "watcher_vlm", "params": {"vlm_api_key": "k3-secret"}}]))
        self.assertEqual(out["groups"][0]["params"]["vlm_api_key"], "k3-secret")
        # system0 组例外：独立端点域的键集，卡片只透传。
        out = task_cards.sanitize_card(_card(groups=[
            {"panel": "system0", "params": {"system0_anything": 1}}]))
        self.assertEqual(out["groups"][0]["panel"], "System0执行层")
        # 面板重复与形状错误。
        with self.assertRaisesRegex(ValueError, "面板重复"):
            task_cards.sanitize_card(_card(groups=[
                {"panel": "motion", "params": {}},
                {"panel": "motion", "params": {}}]))
        with self.assertRaisesRegex(ValueError, "必须是数组"):
            task_cards.sanitize_card(_card(groups={"panel": "motion"}))
        # 可缺省（= 数采机用本机平台默认）。
        self.assertNotIn("groups", task_cards.sanitize_card(_card(groups=None)))

    def test_funasr_group_roundtrips_and_validates_ranges(self):
        params = {
            "asr_url": "https://infer.example/infer/instance",
            "asr_enabled": True,
            "asr_delivery_mode": "realtime",
            "asr_partial_mode": "ed",
            "asr_vad_backend": "fsmn",
            "asr_vad_max_end_silence_time": 800,
            "asr_vad_max_start_silence_time": 3000,
            "asr_vad_max_single_segment_time": 60000,
            "asr_vad_speech_noise_thres": 0.5,
            "asr_vad_sil_to_speech_time_thres": 150,
            "asr_vad_speech_to_sil_time_thres": 150,
        }
        out = task_cards.sanitize_card(_card(groups=[
            {"panel": "asr", "params": params},
        ]))
        by_panel = {group["panel"]: group["params"] for group in out["groups"]}
        self.assertEqual(by_panel["系统设置"], params)
        bad = dict(params, asr_vad_speech_noise_thres=1.5)
        with self.assertRaises(ValueError):
            task_cards.sanitize_card(_card(groups=[
                {"panel": "asr", "params": bad},
            ]))
        for invalid_params in (
            {"asr_enabled": "true"},
            {"asr_url": 123},
        ):
            with self.subTest(invalid_params=invalid_params):
                with self.assertRaises(ValueError):
                    task_cards.sanitize_card(_card(groups=[
                        {"panel": "asr", "params": invalid_params},
                    ]))

    def test_legacy_auxiliary_groups_fold_into_six_section_taxonomy(self):
        out = task_cards.sanitize_card(_card(groups=[
            {"panel": "指令与 Plan", "params": {
                "mode": "instruction-list", "task": "整理桌面",
                "plan_queue": ["拿起杯子", "放进收纳盒"],
            }},
            {"panel": "Watcher 方案", "params": {
                "watcher_scheme": "link",
                "watcher_params": {
                    "judge_interval_s": 1,
                    "vlm_base_url": "http://duplicate/v1",
                    "vlm_model": "duplicate",
                },
            }},
            {"panel": "Watcher VLM 接入（K3）", "params": {
                "vlm_base_url": "http://watcher/v1", "vlm_model": "judge",
            }},
            {"panel": "ASR 语音输入", "params": {
                "asr_enabled": True,
            }},
            {"panel": "平台基座模型", "params": {
                "llm_base_url": "http://platform/v1", "llm_model": "writer",
            }},
        ]))
        by_panel = {group["panel"]: group["params"] for group in out["groups"]}
        # instruction is canonical at card top-level; the legacy mirrored
        # group is accepted for paste compatibility but removed on save/export.
        self.assertNotIn("指令（队列）文本", by_panel)
        watcher = by_panel["Watcher 方案"]
        self.assertEqual(watcher["vlm_base_url"], "http://watcher/v1")
        self.assertEqual(watcher["vlm_model"], "judge")
        self.assertNotIn("vlm_base_url", watcher["watcher_params"])
        self.assertNotIn("vlm_model", watcher["watcher_params"])
        self.assertTrue(by_panel["系统设置"]["asr_enabled"])
        self.assertNotIn("平台基座模型", by_panel)
        self.assertNotIn("Watcher VLM 接入（K3）", by_panel)

    def test_watcher_task_field_is_dropped(self):
        # 预设层取消后，卡片上残留的 watcher_task 一律剥除（不报错：旧卡还要能导入）。
        out = task_cards.sanitize_card(_card(
            watcher_task={"name": "x", "judge_prompt": "p"}))
        self.assertNotIn("watcher_task", out)

    def test_vla_backend_def_shape(self):
        with self.assertRaisesRegex(ValueError, "uri"):
            task_cards.sanitize_card(_card(vla_backend_def={
                "id": "b", "label": "L", "uri": "http://not-ws"}))
        out = task_cards.sanitize_card(_card(vla_backend_def=_VALID_VLA_DEF))
        self.assertEqual(out["vla_backend_def"], _VALID_VLA_DEF)
        # Registry entries are forward-compatible: connector-specific fields
        # must survive card validation/export even when this server does not
        # interpret them (the WebUI snapshots the same shape).
        extended = {
            **_VALID_VLA_DEF,
            "headers": {"X-Model": "wallx"},
            "params": {"timeout_ms": 1800, "temperature": 0.0},
            "timeout": 2.5,
        }
        self.assertEqual(
            task_cards.sanitize_card(_card(vla_backend_def=extended))["vla_backend_def"],
            extended,
        )
        self.assertNotIn("vla_backend_def",
                         task_cards.sanitize_card(_card(vla_backend_def=None)))

    def test_motion_group_accepts_vla_audit_snapshot_without_making_it_a_default(self):
        snapshot = {
            **_VALID_VLA_DEF,
            "transport": "harrix-msgpack",
            "params": {"timeout_ms": 1800, "temperature": 0.0},
            "profile": {"state": {"left_key": "follow1_pos"}},
        }
        out = task_cards.sanitize_card(_card(groups=[
            {"panel": "运动执行方案", "params": {
                "execution_scheme": "model",
                "vla_backend": "card_backend",
                "vla_backend_config": snapshot,
            }},
        ], vla_backend_def=snapshot))
        motion = out["groups"][0]["params"]
        self.assertEqual(motion["vla_backend_config"], snapshot)
        # The audit copy is exportable metadata, never a settings default.
        import param_registry
        self.assertFalse(param_registry.PARAM_REGISTRY["vla_backend_config"].settings)

    def test_motion_vla_snapshot_can_supply_missing_top_level_definition(self):
        snapshot = {**_VALID_VLA_DEF, "transport": "harrix-msgpack"}
        out = task_cards.sanitize_card(_card(
            groups=[{"panel": "运动执行方案", "params": {
                "execution_scheme": "model",
                "vla_backend": "card_backend",
                "vla_backend_config": snapshot,
            }}],
            vla_backend_def=None,
        ))
        self.assertEqual(out["vla_backend_def"], snapshot)


class ImportAndStoreTests(CardRootTestCase):
    def test_import_new_card_persists_with_timestamps(self):
        card, imported = task_cards.import_card(_card())
        self.assertTrue(imported)
        self.assertIn("created_at_unix_ms", card)
        self.assertIn("updated_at_unix_ms", card)
        again = task_cards.load_card(_VALID_CARD_ID)
        self.assertEqual(again["title"], "叠毛巾单臂采集")

    def test_load_missing_returns_none(self):
        self.assertIsNone(task_cards.load_card("tc-ffffffffffffffff"))

    def test_import_same_content_idempotent(self):
        task_cards.import_card(_card())
        before = json.dumps(task_cards.load_card(_VALID_CARD_ID),
                            ensure_ascii=False, sort_keys=True)
        card, imported = task_cards.import_card(_card())
        self.assertFalse(imported, "同 ID 同内容必须幂等 no-op")
        after = json.dumps(task_cards.load_card(_VALID_CARD_ID),
                           ensure_ascii=False, sort_keys=True)
        self.assertEqual(before, after, "幂等导入不得重写文件（updated_at 不刷新）")
        # 返回库内副本（含 runtime/时间戳），不是裸 sanitize 结果。
        self.assertIn("created_at_unix_ms", card)

    def test_import_changed_content_overwrites_preserving_created_at(self):
        # 手工落一张「旧卡」：created_at 很早，内容不同。
        old = _card(title="旧标题")
        task_cards.save_card(old)
        stored = task_cards.load_card(_VALID_CARD_ID)
        stored["created_at_unix_ms"] = 1000
        stored["updated_at_unix_ms"] = 1000
        with open(os.path.join(self._tmp.name, f"{_VALID_CARD_ID}.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(stored, fh, ensure_ascii=False)
        card, imported = task_cards.import_card(_card(title="新标题"))
        self.assertTrue(imported)
        self.assertEqual(card["title"], "新标题")
        self.assertEqual(card["created_at_unix_ms"], 1000, "同 ID 覆盖保留 created_at")
        self.assertGreater(card["updated_at_unix_ms"], 1000, "覆盖刷新 updated_at")

    def test_export_text_strips_runtime_and_roundtrips(self):
        _, _ = task_cards.import_card(_card())
        task_cards.save_card(
            task_cards.sanitize_card(_card()),
            runtime={"vla_backend_installed": "fold_towel-abc12345"})
        text = task_cards.export_text(task_cards.load_card(_VALID_CARD_ID))
        self.assertNotIn("runtime", text)
        # 复制→粘贴的完整闭环：导出文本再导入，同 ID 同内容幂等。
        _, imported = task_cards.import_card(json.loads(text))
        self.assertFalse(imported, "导出文本再导入应判定为同内容")

    def test_mint_card_id_shape(self):
        ids = {task_cards.mint_card_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        for card_id in ids:
            self.assertRegex(card_id, r"^tc-[0-9a-f]{16}$")

    def test_list_cards_summary(self):
        task_cards.import_card(_card())
        other = _card(card_id="tc-ffffffffffffffff", title="测评卡",
                      purpose="evaluation",
                      instruction={"mode": "instruction-list",
                                   "steps": ["一", "二"]})
        task_cards.import_card(other)
        summaries = task_cards.list_cards()
        self.assertEqual(len(summaries), 2)
        by_id = {s["card_id"]: s for s in summaries}
        first = by_id[_VALID_CARD_ID]
        # 摘要字段：分组拍平出的关键值 + 指令形态（判定任务名随预设层退场）。
        # run_mode 字段已下线:存量卡残留的 run_mode 键被静默剥除,摘要不再带它。
        self.assertNotIn("run_mode", first)
        self.assertEqual(first["watcher_scheme"], "link")
        self.assertEqual(first["instruction_mode"], "single")
        self.assertNotIn("watcher_task_name", first)
        self.assertFalse(first["has_vla_backend_def"])
        self.assertEqual(by_id["tc-ffffffffffffffff"]["purpose"], "evaluation")
        # updated_at 倒序（后导入的在前，时间戳同毫秒时保持稳定排序不崩）。
        stamps = [s["updated_at_unix_ms"] for s in summaries]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_list_cards_empty_root(self):
        self.assertEqual(task_cards.list_cards(), [])

    def test_global_search_covers_nested_instruction_and_model_metadata(self):
        task_cards.import_card(_card(
            title="衣物整理经验",
            tags=["整理衣物", "双臂"],
            instruction={"mode": "instruction-list", "task": "整理衬衫",
                         "steps": ["展开衣物", "对齐袖口"]},
            vla_backend_def={
                **_VALID_VLA_DEF,
                "id": "fold-vla-v2",
                "label": "FoldMaster Kimi",
                "version": "2.1",
                "capabilities": ["衣物整理", "双臂协调"],
            },
        ))
        # Search is global across nested card content, not title-only.
        self.assertEqual(len(task_cards.list_cards(query="FoldMaster")), 1)
        self.assertEqual(len(task_cards.list_cards(query="袖口")), 1)
        self.assertEqual(len(task_cards.list_cards(query="整理 kimi")), 1)
        self.assertEqual(task_cards.list_cards(query="不存在"), [])


def _fake_k3_call(text):
    """构造假的 k3_call：记录调用参数、返回固定文本。"""
    calls = []

    def fake(base_url, model, key, content, **kw):
        calls.append({"base_url": base_url, "model": model, "key": key,
                      "content": content, **kw})
        return text, 0.5, "stop"

    return fake, calls


class SuggestTitleTests(CardRootTestCase):
    _SETTINGS_LLM = {"llm_base_url": "http://k3:8000/v1", "llm_model": "k3-v3"}
    _SETTINGS_VLM = {"vlm_base_url": "http://k3:8000/v1", "vlm_model": "k3-v3"}
    _REPLY = '{"title": "毛巾三等份折叠采集", "summary": "单臂叠毛巾并按压，两轮确认判定。"}'

    def test_unconfigured_raises_with_guidance(self):
        with self.assertRaisesRegex(ValueError, "平台基座模型未配置"):
            task_cards.suggest_title({}, {})

    def test_requires_instruction(self):
        with self.assertRaisesRegex(ValueError, "instruction 不能为空"):
            task_cards.suggest_title({}, self._SETTINGS_LLM)

    def test_user_brief_alone_satisfies_instruction_gate(self):
        # 「需求速记」有内容但表单指令还空着：速记即任务要求，闸门放行。
        fake, calls = _fake_k3_call(self._REPLY)
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_title(
                {"user_brief": "初始demo：VLA执行，纯人工判断，可打断接管"},
                self._SETTINGS_LLM)
        self.assertEqual(out["title"], "毛巾三等份折叠采集")
        self.assertIn("初始demo：VLA执行", calls[0]["content"])
        self.assertIn("表单未填写", calls[0]["content"])

    def test_user_brief_in_prompt_as_highest_priority(self):
        # 速记与任务要求并存：prompt 里两者都出现，且速记被标为最高优先级。
        fake, calls = _fake_k3_call(self._REPLY)
        with mock.patch("memory_lane.k3_call", fake):
            task_cards.suggest_title(
                {"instruction": "把毛巾叠成三等份",
                 "user_brief": "给大家演示平台用法，任务随便想的用于测试"},
                self._SETTINGS_LLM)
        content = calls[0]["content"]
        self.assertIn("任务要求：把毛巾叠成三等份", content)
        self.assertIn("最高优先级", content)
        self.assertIn("给大家演示平台用法", content)
        self.assertIn("主轴", content)

    def test_suggest_purpose_decided_by_llm_with_vocabulary_gate(self):
        # AI 判定的用途：词表内直接采用（扩档的四用途都认）。
        fake, _ = _fake_k3_call(
            '{"title": "平台初体验演示", "summary": "演示作业链路。", '
            '"purpose": "demo"}')
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_title(
                {"user_brief": "初始demo用VLA执行，给大家展示平台用法"},
                self._SETTINGS_LLM)
        self.assertEqual(out["purpose"], "demo")
        # 词表外/缺省回落请求档位（不给 uses 传 purpose 时请求档= collection）。
        fake2, _ = _fake_k3_call(
            '{"title": "t", "summary": "s", "purpose": "smoke-test"}')
        with mock.patch("memory_lane.k3_call", fake2):
            out = task_cards.suggest_title(
                {"instruction": "叠毛巾", "purpose": "evaluation"},
                self._SETTINGS_LLM)
        self.assertEqual(out["purpose"], "evaluation")

    def test_no_user_brief_prompt_marks_absent(self):
        # 速记为空：prompt 明示「（无）」，走原有「仅按要求与配置生成」口径。
        fake, calls = _fake_k3_call(self._REPLY)
        with mock.patch("memory_lane.k3_call", fake):
            task_cards.suggest_title({"instruction": "把毛巾叠成三等份"},
                                     self._SETTINGS_LLM)
        self.assertIn("用户需求速记（用户自然语言/语音转写的任务背景与意图；"
                      "非空 = 最高优先级，与配置推断冲突时以速记为准，但改不动"
                      "配置本身，莫写成「已配置」）：（无）", calls[0]["content"])

    def test_vlm_settings_do_not_fallback(self):
        # 平台基座模型留空 = 未配置：判定模型 settings（vlm_*）不再被借用。
        with self.assertRaisesRegex(ValueError, "平台基座模型未配置"):
            task_cards.suggest_title({"instruction": "把毛巾叠成三等份"},
                                     self._SETTINGS_VLM)

    def test_generates_title_with_settings_llm(self):
        fake, calls = _fake_k3_call(self._REPLY)
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_title(
                {"instruction": "把毛巾叠成三等份"}, self._SETTINGS_LLM)
        self.assertEqual(out["title"], "毛巾三等份折叠采集")
        self.assertEqual(calls[0]["base_url"], "http://k3:8000/v1")
        self.assertEqual(calls[0]["model"], "k3-v3")
        # 文案生成：thinking 关、JSON 模式、20s 超时。
        self.assertFalse(calls[0]["thinking"])
        self.assertTrue(calls[0]["json_object"])
        self.assertEqual(calls[0]["timeout"], 20)

    def test_req_llm_wins_over_settings(self):
        fake, calls = _fake_k3_call(self._REPLY)
        req = {"instruction": "t", "llm_base_url": "http://llm:9/v1",
               "llm_model": "gpt-small"}
        with mock.patch("memory_lane.k3_call", fake):
            task_cards.suggest_title(req, self._SETTINGS_LLM)
        self.assertEqual(calls[0]["base_url"], "http://llm:9/v1")
        self.assertEqual(calls[0]["model"], "gpt-small")

    def test_env_key_fallback(self):
        fake, calls = _fake_k3_call(self._REPLY)
        with mock.patch.dict(os.environ, {"VLM_WATCHER_API_KEY": "env-secret"}), \
                mock.patch("memory_lane.k3_call", fake):
            task_cards.suggest_title(
                {"instruction": "t"}, self._SETTINGS_LLM)
        self.assertEqual(calls[0]["key"], "env-secret")

    def test_tolerates_fenced_json_and_truncates(self):
        fenced = "```json\n" + json.dumps(
            {"title": "长" * 200, "summary": "s" * 700}, ensure_ascii=False) + "\n```"
        fake, _ = _fake_k3_call(fenced)
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_title({"instruction": "t"}, self._SETTINGS_LLM)
        self.assertLessEqual(len(out["title"]), task_cards.GENERATED_TITLE_MAX)
        self.assertLessEqual(len(out["summary"]), task_cards.SUMMARY_MAX)

    def test_unparseable_reply_raises(self):
        fake, _ = _fake_k3_call("模型自由发挥没有 JSON")
        with mock.patch("memory_lane.k3_call", fake):
            with self.assertRaisesRegex(RuntimeError, "不可解析"):
                task_cards.suggest_title({"instruction": "t"}, self._SETTINGS_LLM)

    def test_empty_title_raises(self):
        fake, _ = _fake_k3_call('{"title": "", "summary": "s"}')
        with mock.patch("memory_lane.k3_call", fake):
            with self.assertRaisesRegex(RuntimeError, "title 为空"):
                task_cards.suggest_title({"instruction": "t"}, self._SETTINGS_LLM)

    def test_prompt_carries_params_digest(self):
        fake, calls = _fake_k3_call(self._REPLY)
        req = {"instruction": "把毛巾叠成三等份", "purpose": "evaluation",
               "groups": [{"panel": "watcher",
                           "params": {"watcher_scheme": "link", "confirm_n": 2}}]}
        with mock.patch("memory_lane.k3_call", fake):
            task_cards.suggest_title(req, self._SETTINGS_LLM)
        content = calls[0]["content"]
        self.assertIn("watcher_scheme=link", content)
        self.assertIn("confirm_n=2", content)
        self.assertIn("evaluation", content)


class SuggestFillTests(CardRootTestCase):
    _SETTINGS_LLM = {"llm_base_url": "http://k3:8000/v1", "llm_model": "k3-v3"}

    def test_generates_reviewable_single_draft_without_touching_switches(self):
        reply = json.dumps({
            "mode": "single", "instruction": "把红杯放入抽屉",
            "task": "整理红杯", "detail": "记录完整过程",
            "title": "红杯入抽屉", "summary": "验证抓取与放置流程",
            "collector_notes": "开始前确认画面", "purpose": "evaluation",
        }, ensure_ascii=False)
        fake, calls = _fake_k3_call(reply)
        req = {
            "user_brief": "评估右臂抓取红杯并放入抽屉",
            "mode": "single", "instruction": "",
            "groups": [{"panel": "watcher", "params": {
                "watcher_scheme": "link", "vlm_api_key": "DO-NOT-SEND",
            }}],
        }
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_fill(req, self._SETTINGS_LLM)
        self.assertEqual(out["mode"], "single")
        self.assertEqual(out["instruction"], "把红杯放入抽屉")
        self.assertEqual(out["purpose"], "evaluation")
        self.assertIn("运动、安全和 Watcher", out["warnings"][0])
        self.assertNotIn("DO-NOT-SEND", calls[0]["content"])
        self.assertIn("watcher_scheme=link", calls[0]["content"])
        self.assertIn("<已配置>", calls[0]["content"])

    def test_empty_model_plan_falls_back_to_valid_current_steps(self):
        fake, _ = _fake_k3_call('{"mode":"instruction-list","steps":[]}')
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_fill({
                "user_brief": "按两步整理桌面",
                "mode": "instruction-list",
                "steps": ["拿起红杯", "放入白筐"],
            }, self._SETTINGS_LLM)
        self.assertEqual(out["mode"], "instruction-list")
        self.assertEqual(out["steps"], ["拿起红杯", "放入白筐"])
        self.assertEqual(out["instruction"], "")

    def test_generated_title_is_capped_for_card_list_readability(self):
        reply = json.dumps({
            "mode": "single",
            "instruction": "把红杯放入抽屉",
            "title": "很长的标题" * 30,
        }, ensure_ascii=False)
        fake, _ = _fake_k3_call(reply)
        with mock.patch("memory_lane.k3_call", fake):
            out = task_cards.suggest_fill({
                "user_brief": "把红杯放入抽屉",
                "mode": "single",
            }, self._SETTINGS_LLM)
        self.assertLessEqual(len(out["title"]), task_cards.GENERATED_TITLE_MAX)

    def test_requires_some_user_text(self):
        with self.assertRaisesRegex(ValueError, "需求速记、指令"):
            task_cards.suggest_fill({}, self._SETTINGS_LLM)


if __name__ == "__main__":
    unittest.main()
