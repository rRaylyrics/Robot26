"""Monitor 方案平台默认的保存链：monitor + monitor_params 进 SETTINGS_KEYS 且
经 _sanitize_settings 落盘（2026-10 合并补漏——曾与 2026-09-16 的 auto_upload
同款漏登清洗分支：前端发、注册表登记、水合读，唯独 sanitize 不收，保存静默
no-op、刷新即回关）。密钥纪律：monitor_params.vlm_api_key 走信封 = 400，
密钥只随顶层 monitor_vlm_api_key 走 /run（卡交付，不落盘）。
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
import data_sources.settings_store as settings_store  # noqa: E402


class MonitorSettingsTests(unittest.TestCase):
    def test_monitor_and_envelope_persist(self):
        out = settings_store._sanitize_settings({
            "monitor": "mid_term",
            "monitor_params": {"mid_term_s": 20, "window_s": 45,
                               "thinking": True, "watch_rules": "看到小兔子要通知"},
        })
        self.assertEqual(out.get("monitor"), "mid_term")
        self.assertEqual(out.get("monitor_params"),
                         {"mid_term_s": 20, "window_s": 45,
                          "thinking": True, "watch_rules": "看到小兔子要通知"})

    def test_monitor_none_persists(self):
        out = settings_store._sanitize_settings({"monitor": "none"})
        self.assertEqual(out.get("monitor"), "none")

    def test_monitor_rejects_unknown_scheme(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"monitor": "always"})

    def test_monitor_params_rejects_non_object(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"monitor_params": [1, 2]})

    def test_envelope_rejects_smuggled_api_key(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({
                "monitor": "mid_term",
                "monitor_params": {"vlm_api_key": "sk-secret"},
            })

    def test_monitor_keys_are_registered_settings_keys(self):
        # 保存的键必须同时落在 SETTINGS_KEYS 里，否则 GET /settings 的键过滤
        # 会把落盘值藏起来（注册表 settings=True 是两道闸的前一道）。
        self.assertIn("monitor", settings_store.SETTINGS_KEYS)
        self.assertIn("monitor_params", settings_store.SETTINGS_KEYS)


class MonitorPairDisciplineTests(unittest.TestCase):
    """_post_settings 全流程：监视模型成对 XOR 门在合并结果层把关——
    半对落盘会把后续每次合并了平台默认的 /run 打成 400「需成对给」
    （run_request 的成对校验不看 raw_keys、先于 monitor 方案解析），
    毒在保存时就拦。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "settings.json")
        patcher = mock.patch.object(settings_store, "SETTINGS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()

    def test_full_pair_persists(self):
        payload, code = settings_store._post_settings({
            "monitor_vlm_base_url": "http://mon.test/v1",
            "monitor_vlm_model": "mon",
        })
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["settings"]["monitor_vlm_model"], "mon")

    def test_half_pair_rejected_both_directions(self):
        for half in ({"monitor_vlm_base_url": "http://mon.test/v1"},
                     {"monitor_vlm_model": "mon"}):
            payload, code = settings_store._post_settings(half)
            self.assertEqual(code, 400, payload)
            self.assertIn("成对给", payload["error"])
            self.assertFalse(Path(self.path).exists())

    def test_patch_one_side_over_existing_pair_ok(self):
        self.assertEqual(settings_store._post_settings({
            "monitor_vlm_base_url": "http://mon.test/v1",
            "monitor_vlm_model": "mon",
        })[1], 200)
        # 只改一边、另一边已落盘：合并结果是全对——放行（存的是合并层）。
        payload, code = settings_store._post_settings({
            "monitor_vlm_base_url": "http://mon2.test/v1",
        })
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["settings"]["monitor_vlm_base_url"],
                         "http://mon2.test/v1")

    def test_clearing_one_side_of_existing_pair_rejected(self):
        self.assertEqual(settings_store._post_settings({
            "monitor_vlm_base_url": "http://mon.test/v1",
            "monitor_vlm_model": "mon",
        })[1], 200)
        # 单清一边 = 落半对：400 教学（成对清才合法，与表单双空串清同款）。
        payload, code = settings_store._post_settings({
            "monitor_vlm_model": "",
        })
        self.assertEqual(code, 400, payload)
        self.assertIn("成对给", payload["error"])
        # 盘上仍是原全对（毒写没落）。
        self.assertEqual(json.loads(Path(self.path).read_text())["monitor_vlm_model"],
                         "mon")


if __name__ == "__main__":
    unittest.main()
