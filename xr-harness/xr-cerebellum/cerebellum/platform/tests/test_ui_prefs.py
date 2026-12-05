"""浏览器偏好影子端点(GET/POST /ui-prefs、GET /ui-config 并入)语义。

纯 WebUI 偏好键的页面真值托管:浏览器把 localStorage 现行值防抖 POST,
平台只托管不消费(与 plan-draft 同款账本纪律);写入清洗白名单以
param_registry.UI_PREF_KEYS 为单一声明,类型/取值带取注册表——unknown 键
与非法值静默丢弃、数值钳带,不 4xx 打扰操作员。

Run:  python3 -m unittest tests.test_ui_prefs -v   (from cerebellum/platform/)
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

import param_registry  # noqa: E402
import server  # noqa: E402


class UiPrefsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "ui_prefs.json")
        patcher = mock.patch.object(server, "UI_PREFS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_post_roundtrip_and_disk_ledger(self):
        reply, code = server._post_ui_prefs({"prefs": {
            "asr_enabled": True,
            "asr_auto_stop_silence_ms": 2000,
            "judge_dialog_toast": False,
            "asr_url": " http://10.0.0.9:8501 ",
        }})
        self.assertEqual(code, 200)
        snap = server._ui_prefs_snapshot()
        self.assertEqual(snap["prefs"]["asr_enabled"], True)
        self.assertEqual(snap["prefs"]["asr_auto_stop_silence_ms"], 2000)
        self.assertEqual(snap["prefs"]["judge_dialog_toast"], False)
        self.assertEqual(snap["prefs"]["asr_url"], "http://10.0.0.9:8501")
        self.assertGreater(reply["updated_at_unix_ms"], 0)
        on_disk = json.loads(Path(self.path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["prefs"]["asr_url"], "http://10.0.0.9:8501")

    def test_post_merges_keys_keeps_untouched(self):
        server._post_ui_prefs({"prefs": {"asr_enabled": True, "judge_dialog_toast": True}})
        server._post_ui_prefs({"prefs": {"judge_dialog_toast": False}})
        snap = server._ui_prefs_snapshot()
        self.assertEqual(snap["prefs"]["asr_enabled"], True)
        self.assertEqual(snap["prefs"]["judge_dialog_toast"], False)

    def test_unknown_keys_and_bad_values_dropped(self):
        reply, code = server._post_ui_prefs({"prefs": {
            "evil_key": 1,
            "asr_enabled": "yes-please",   # 非 bool 丢弃
            "asr_auto_stop_silence_ms": float("inf"),
            "takeover_dialog_toast": None,
        }})
        self.assertEqual(code, 200)
        self.assertEqual(reply["prefs"], {})  # 全丢:账本无写入行

    def test_numbers_clamped_int_floored(self):
        reply, _ = server._post_ui_prefs({"prefs": {
            "asr_auto_stop_silence_ms": 99999,     # 带上 10000
            "asr_auto_stop_min_ms": 1,             # 带下 1000
            "asr_auto_stop_silence_ms_x": 1,
            "asr_auto_stop_rms_threshold": 0.002,  # 带下 0.005
        }})
        prefs = reply["prefs"]
        self.assertEqual(prefs["asr_auto_stop_silence_ms"], 10000)
        self.assertEqual(prefs["asr_auto_stop_min_ms"], 1000)
        self.assertEqual(prefs["asr_auto_stop_rms_threshold"], 0.005)
        reply, _ = server._post_ui_prefs({"prefs": {"asr_auto_stop_silence_ms": 1500.9}})
        self.assertEqual(reply["prefs"]["asr_auto_stop_silence_ms"], 1501)  # int round

    def test_bad_shape_is_400(self):
        for body in ({"prefs": ["not-a-dict"]}, {"no_prefs": 1}, ["x"]):
            reply, code = server._post_ui_prefs(body)
            self.assertEqual(code, 400)
            self.assertFalse(reply["ok"])

    def test_snapshot_missing_file_is_empty(self):
        snap = server._ui_prefs_snapshot()
        self.assertEqual(snap, {"prefs": {}, "updated_at_unix_ms": 0})

    def test_ui_config_aggregates_ui_prefs(self):
        server._post_ui_prefs({"prefs": {"asr_enabled": True}})
        payload = server._ui_config_payload()
        self.assertEqual(payload["ui_prefs"]["prefs"]["asr_enabled"], True)

    def test_whitelist_is_page_layout_subset(self):
        # 白名单键必须已注册、且在页面布局的 settings 分区里有家——新偏好键
        # 忘了登记布局/注册表,Agent 的 page 读口会拿到无归宿的键。
        layout_keys = set()
        for sec_id, _label, kind, groups in param_registry.PAGE_SECTIONS:
            if kind != "settings-groups":
                continue
            for _gid, _glabel, keys in groups:
                layout_keys.update(keys)
        for key in param_registry.UI_PREF_KEYS:
            self.assertIsNotNone(param_registry.get_param(key), key)
            self.assertIn(key, layout_keys, key)


if __name__ == "__main__":
    unittest.main()
