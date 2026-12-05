"""未知配置键必须报错，不能静默 no-op（2026-10-27）。

背景：``_sanitize_settings`` 逐键清洗。一个键若**没有任何分支消费**，旧行为是
安静丢弃、调用方拿到 ``ok: true``——Agent 以为改了配置，实际什么都没发生。
这类事故在本仓库复发过四次（auto_upload / monitor_* / frame_ring_* / 以及本轮
扫出的六个 ``settings=True`` 却无消费分支的键），共同形态都是「接受但没落地」。

这里把纪律固化：
  * 拼错/未知的键 → ValueError（带最接近的合法键名建议）；
  * 「本次不覆盖」的两种写法（None / ""）→ 放过，这是三态合并的既定语义；
  * 退役字段与有意的「接受但按方案丢弃」→ 显式登记后放过，不误伤。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data_sources.settings_store as settings_store  # noqa: E402


class UnknownSettingsKeyTests(unittest.TestCase):
    def test_typo_is_rejected_with_suggestion(self):
        with self.assertRaises(ValueError) as ctx:
            settings_store._sanitize_settings({"judge_intervl_s": 0.5})
        message = str(ctx.exception)
        assert "judge_intervl_s" in message
        # 拼错要给出最接近的合法键，而不是只丢一句「未知」
        assert "judge_interval_s" in message

    def test_completely_unknown_key_is_rejected(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"no_such_key": 1})

    def test_known_key_still_sanitizes(self):
        out = settings_store._sanitize_settings({"judge_interval_s": 0.5})
        self.assertEqual(out["judge_interval_s"], 0.5)

    def test_none_means_not_sent(self):
        # 三态合并：None = 本次不覆盖，不能算未知键
        self.assertEqual(settings_store._sanitize_settings({"frame_ring_window_s": None}), {})

    def test_empty_string_means_not_sent(self):
        self.assertEqual(settings_store._sanitize_settings({"frame_ring_window_s": ""}), {})

    def test_retired_keys_are_ignored_not_rejected(self):
        # quick_takeover / brain_url 等已退役键：大脑与旧前端可能还在发，
        # 静默丢弃是有意设计，不能报错打断整批保存。
        for body in ({"quick_takeover": True},
                     {"brain_url": "http://brain.example/mail"},
                     {"brain_id": "brain-01"},
                     {"run_mode": "joint"}):
            self.assertEqual(settings_store._sanitize_settings(dict(body)), {})

    def test_passthrough_key_with_varic_value_is_not_unknown(self):
        # 键合法、值被词表校验丢掉 → 保持旧值（既定语义），不是未知键
        assert settings_store._sanitize_settings(
            {"takeover_judge_equivalent_state": "oops"}) == {}

    def test_mixed_valid_and_invalid_rejects_whole_batch(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"notify_mcp": True, "bogus": 1})


class PreviouslyUnwiredKeyTests(unittest.TestCase):
    """六个「param_registry 声明 settings=True、清洗侧却无分支」的键。

    它们的症状是：保存返回 200，但值从不落进快照——重启后读回还是空，
    而 settings_ui / run_launch 确实在读这份默认值。这里锁死"真的能存"。
    """

    def test_grounding_prompt_persists(self):
        out = settings_store._sanitize_settings({"grounding_prompt": "红色方块"})
        self.assertEqual(out["grounding_prompt"], "红色方块")

    def test_grounding_threshold_band(self):
        assert settings_store._sanitize_settings(
            {"grounding_threshold": 0.3})["grounding_threshold"] == 0.3
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"grounding_threshold": 1.5})

    def test_mail_identity_persists(self):
        out = settings_store._sanitize_settings({
            "mail_identity_addr": "http://a/mail", "mail_identity_name": "A机"})
        self.assertEqual(out["mail_identity_addr"], "http://a/mail")
        self.assertEqual(out["mail_identity_name"], "A机")

    def test_takeover_parallel_reason_persists(self):
        assert settings_store._sanitize_settings(
            {"takeover_parallel_reason": True})["takeover_parallel_reason"] is True

    def test_window_s_band(self):
        self.assertEqual(settings_store._sanitize_settings({"window_s": 30})["window_s"], 30.0)
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"window_s": 9999})

    def test_grounding_prompt_length_cap(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"grounding_prompt": "x" * 1001})


class RegistryAlignmentTests(unittest.TestCase):
    def test_every_settings_key_is_consumed_or_declared(self):
        """SETTINGS_KEYS 里每个键都必须要么被清洗，要么显式声明为透传/瞬态。

        这条是本次兜底的结构性保证：新增 settings 键却忘了写清洗分支时，
        这里会直接失败，而不是等到现场发现"保存没反应"。
        """
        allowed = (settings_store._SETTINGS_TRANSIENT_KEYS
                   | settings_store._SETTINGS_PASSTHROUGH_KEYS
                   | settings_store._removed_run_fields())
        unwired = sorted(set(settings_store.SETTINGS_KEYS) - allowed
                         - _probe_consumed())
        self.assertFalse(unwired, f"这些 settings 键没有清洗分支也没有声明：{unwired}")


def _probe_consumed():
    """探测法：给每个键喂一个类型代表性的值，看它是否真的落进 out。"""
    sentinels = (True, 0.5, 1, "x", ["complete"], {"v": 1})
    consumed = set()
    for key in settings_store.SETTINGS_KEYS:
        for value in sentinels:
            try:
                out = settings_store._sanitize_settings({key: value})
            except Exception:  # noqa: BLE001 — 拒绝也说明有分支在管它
                consumed.add(key)
                break
            if key in out:
                consumed.add(key)
                break
    return consumed


if __name__ == "__main__":
    unittest.main()
