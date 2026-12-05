"""「平台设置」页的平台级设置块（2026-10-27）。

背景：`frame_ring_window_s` / `frame_ring_max_mb` / `frame_ring_hz` 三个回看
缓存键早就注册成了 `settings=True`，但**页面没有入口**，用户当场问「回看缓存
在哪里配」。查下来是两层缺口：

1. **清洗分支漏登（既存 bug）**：`_sanitize_settings` 没有这三个键的分支 →
   POST /settings 静默 no-op、刷新即回默认值。「加大回看窗口」这类调参永远
   存不下去（与 2026-09-16 的 auto_upload、2026-10 的 monitor 同款事故，这是
   第三次复发）。本测试钉住「注册成 settings=True 就必须收得进」。
2. **页面无入口（本轮修复）**：`param_registry.PLATFORM_SETTINGS_PANELS` 是
   平台设置页的键面单一声明源，`GET /platform-settings` 下发分组/控件/取值带，
   前端据此渲染——不再硬编码第二份。

另外钉 `_look_ring()` 会按当前设置热配 H.264 池：改了窗口/上限必须立刻生效，
不能等重启（否则用户会以为又没保存上）。
"""

from __future__ import annotations

import sys
import json
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
import param_registry  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402


class FrameRingSettingsPersistTests(unittest.TestCase):
    """第一层缺口：三个回看缓存键必须真的存得下去。"""

    def test_registered_as_settings_keys(self):
        for key in ("frame_ring_window_s", "frame_ring_max_mb", "frame_ring_hz"):
            self.assertIn(key, param_registry.PARAM_REGISTRY)
            self.assertTrue(param_registry.PARAM_REGISTRY[key].settings, key)
            self.assertIn(key, settings_store.SETTINGS_KEYS)

    def test_sanitize_keeps_values(self):
        """漏登清洗分支的回归：以前这里返回 {}，保存 = 静默 no-op。"""
        out = settings_store._sanitize_settings({
            "frame_ring_window_s": 1800,
            "frame_ring_max_mb": 2048,
            "frame_ring_hz": 5,
        })
        self.assertEqual(out.get("frame_ring_window_s"), 1800.0)
        self.assertEqual(out.get("frame_ring_max_mb"), 2048.0)
        self.assertEqual(out.get("frame_ring_hz"), 5.0)

    def test_sanitize_rejects_out_of_band(self):
        for key, bad in (("frame_ring_window_s", 5),      # < 30s
                         ("frame_ring_window_s", 7200),   # > 3600s
                         ("frame_ring_max_mb", 16),       # < 64MB
                         ("frame_ring_hz", 60),           # > 30Hz
                         ("frame_ring_max_mb", "很多")):
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(ValueError):
                    settings_store._sanitize_settings({key: bad})

    def test_empty_string_means_not_sent(self):
        """三态合并纪律："" 视同未发，不落盘、不报错。"""
        out = settings_store._sanitize_settings({"frame_ring_window_s": ""})
        self.assertNotIn("frame_ring_window_s", out)


class PlatformSettingsPanelsTests(unittest.TestCase):
    """第二层缺口：页面入口的键面声明。"""

    def setUp(self):
        self.payload = param_registry.platform_settings_payload()
        self.by_id = {group["id"]: group for group in self.payload["groups"]}

    def test_platform_setting_copy_has_english_translations(self):
        catalog = json.loads((ROOT.parents[1] / "web/src/i18n/en.json").read_text())
        for group in self.payload["groups"]:
            copy = [group["label"]]
            for field in group["fields"]:
                copy.extend([field["label"], field["note"], field["unit"]])
            for text in copy:
                if text and any("\u3400" <= char <= "\u9fff" for char in text):
                    self.assertIn(" ".join(text.split()), catalog)

    def test_payload_ok(self):
        self.assertTrue(self.payload["ok"])

    def test_camera_preview_fps_defaults_to_30_and_accepts_15(self):
        field, = self.by_id["camera_preview"]["fields"]
        self.assertEqual((field["key"], field["default"], field["min"], field["max"]),
                         ("camera_preview_fps", 30, 5, 30))
        with patch.dict(settings_store._settings, {}, clear=True):
            self.assertEqual(settings_store.camera_preview_fps(), 30)
            settings_store._settings.update(settings_store._sanitize_settings(
                {"camera_preview_fps": 15}))
            self.assertEqual(settings_store.camera_preview_fps(), 15)
        for value in (True, 4, 31, 15.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                settings_store._sanitize_settings({"camera_preview_fps": value})

    def test_frame_ring_group_present(self):
        group = self.by_id.get("look")
        self.assertIsNotNone(group, "平台设置页必须能配回看缓存")
        keys = {field["key"] for field in group["fields"]}
        self.assertEqual(keys, {"frame_ring_window_s", "frame_ring_max_mb",
                                "frame_ring_hz"})

    def test_numeric_fields_carry_band(self):
        for field in self.by_id["look"]["fields"]:
            self.assertEqual(field["control"], "number")
            self.assertIsNotNone(field["min"])
            self.assertIsNotNone(field["max"])
            self.assertGreater(field["max"], field["min"])
            self.assertTrue(field["note"])

    def test_watcher_vlm_group_is_gone(self):
        """判定模型不是平台设置（用户 2026-10-27 定调）：每个 Watcher 方案自己
        要用就自己填，设置页不再开一块重复它的入口。vlm_* 键本身照旧在注册表里
        （发车表单/卡片要用），只是不进平台设置面板。"""
        for group in self.payload["groups"]:
            keys = {field["key"] for field in group["fields"]}
            self.assertNotIn("vlm_api_key", keys, group["id"])
            self.assertNotIn("vlm_base_url", keys, group["id"])
            self.assertNotIn("vlm_model", keys, group["id"])
        # 但它们仍是合法注册键（别误删）
        for key in ("vlm_base_url", "vlm_model", "vlm_api_key"):
            self.assertIn(key, param_registry.PARAM_REGISTRY)

    def test_follow_live_toggle_declared(self):
        """2026-10-27：用户要一个「平台设置是实时联动还是本机草稿优先」的开关。"""
        group = self.by_id.get("console")
        self.assertIsNotNone(group, "平台设置页应有「控制台行为」组")
        field = next(f for f in group["fields"] if f["key"] == "settings_follow_live")
        self.assertEqual(field["control"], "toggle")

    def test_notify_controls_declared(self):
        """2026-10-27：MCP 通知开关 + 吐司皮肤（follow/light/dark）。"""
        group = self.by_id["console"]
        by_key = {f["key"]: f for f in group["fields"]}
        self.assertEqual(by_key["notify_mcp"]["control"], "toggle")
        style = by_key["notify_style"]
        self.assertEqual(style["control"], "choice")
        self.assertEqual(style["options"], ["follow", "light", "dark"])
        self.assertEqual(style["default"], "follow")

    def test_notify_settings_persist(self):
        """注册即清洗（auto_upload/monitor/frame_ring 三次事故后的规矩）。"""
        out = settings_store._sanitize_settings(
            {"notify_mcp": False, "notify_style": "dark"})
        self.assertIs(out["notify_mcp"], False)
        self.assertEqual(out["notify_style"], "dark")

    def test_notify_style_rejects_unknown(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"notify_style": "neon"})

    def test_card_model_fields_are_absent_from_general_settings(self):
        keys = {field["key"] for group in self.payload["groups"] for field in group["fields"]}
        self.assertTrue(keys.isdisjoint({"llm_base_url", "llm_model", "llm_api_key"}))

    def test_no_duplicate_group_labels(self):
        """曾出现两个「平台基座模型」块（旧手写块 + 面板块）——钉住不重复。"""
        labels = [group["label"] for group in self.payload["groups"]]
        self.assertEqual(len(labels), len(set(labels)), labels)

    def test_declared_keys_are_registered_settings(self):
        """声明漂移会渲染出空块或存不进去的键——逐键对注册表钉死。"""
        for group in self.payload["groups"]:
            for field in group["fields"]:
                key = field["key"]
                with self.subTest(key=key):
                    spec = param_registry.PARAM_REGISTRY.get(key)
                    self.assertIsNotNone(spec, f"{key} 未在注册表声明")
                    self.assertTrue(spec.settings, f"{key} 不是平台设置键")
                    self.assertEqual(spec.secret, bool(field["secret"]))

    def test_platform_panel_ids_exist_in_panel_labels(self):
        """新面板 id 必须进 PANEL_LABELS（/params 与导出分组共用这张表）。"""
        self.assertIn("look", param_registry.PANEL_LABELS)
        for group in self.payload["groups"]:
            self.assertIn(group["id"], param_registry.PANEL_LABELS, group["id"])

    def test_frame_ring_not_in_run_form_sections(self):
        """回看缓存是平台级容量配置，不该混进 /run 发车表单的分组表。"""
        run_form_keys = set()
        for section in param_registry.PAGE_SECTIONS:
            for _gid, _label, keys in (section[3] or []):
                run_form_keys.update(keys)
        for key in ("frame_ring_window_s", "frame_ring_max_mb", "frame_ring_hz"):
            self.assertNotIn(key, run_form_keys)


class LookRingHotConfigTests(unittest.TestCase):
    """_look_ring() 必须按当前设置热配：改设置立刻生效、不用重启。"""

    def test_configure_called_with_settings(self):
        from unittest import mock

        import h264_ring
        import server_obs

        ring = mock.MagicMock()
        ring.stats.return_value = {"cameras": []}
        server = mock.MagicMock()
        server._settings_snapshot.return_value = {
            "frame_ring_window_s": 1800.0, "frame_ring_max_mb": 512.0}
        with mock.patch.object(h264_ring, "get_h264_ring", return_value=ring), \
                mock.patch.object(server_obs, "_srv", return_value=server):
            got = server_obs._look_ring()
        self.assertIs(got, ring)
        ring.configure.assert_called_once_with(window_s=1800.0, max_mb=512.0)

    def test_configure_failure_does_not_break_lookup(self):
        from unittest import mock

        import h264_ring
        import server_obs

        ring = mock.MagicMock()
        ring.configure.side_effect = RuntimeError("boom")
        server = mock.MagicMock()
        server._settings_snapshot.return_value = {"frame_ring_window_s": 900.0}
        with mock.patch.object(h264_ring, "get_h264_ring", return_value=ring), \
                mock.patch.object(server_obs, "_srv", return_value=server):
            self.assertIs(server_obs._look_ring(), ring)


if __name__ == "__main__":
    unittest.main()
