"""FunASRNano URL、typed-v1/VAD 参数及兼容偏好的 settings 持久化测试。

URL 可用实例根、Demo 或 websocket 形态，落盘时归一为 HTTP(S) 实例根；会话参数
按 SDK 公布的枚举/数值范围清洗。空 URL 仍表示清除 settings 档并回落 env。
模块隔离手法同 test_execution_scheme_settings.py（SETTINGS_PATH 打补丁 + 锁内清表）。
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
# settings 加载/清洗/保存链已平移到同级 settings_store.py：全部引用改指该模块。
import data_sources.settings_store as settings_store  # noqa: E402


class AsrUrlSanitizeTests(unittest.TestCase):
    """_sanitize_settings 的 asr_url 归一化矩阵（不落盘的纯清洗层）。"""

    def test_bare_host_port_gets_http_scheme(self):
        self.assertEqual(
            settings_store._sanitize_settings({"asr_url": "10.0.0.1:8501"})["asr_url"],
            "http://10.0.0.1:8501",
        )

    def test_strips_trailing_slash_and_asr_suffix_case_insensitive(self):
        self.assertEqual(
            settings_store._sanitize_settings({"asr_url": "http://x:1/asr/"})["asr_url"],
            "http://x:1",
        )
        # 大小写不敏感：/ASR 末尾同样剥掉；服务根尾斜杠也归一。
        self.assertEqual(
            settings_store._sanitize_settings({"asr_url": "HTTPS://x:1/ASR/"})["asr_url"],
            "https://x:1",
        )
        # 反向代理前缀路径保留（/api/asr → /api），与转发链归一化同一形态。
        self.assertEqual(
            settings_store._sanitize_settings({"asr_url": "http://x:1/api/asr/"})["asr_url"],
            "http://x:1/api",
        )

    def test_accepts_demo_and_websocket_forms(self):
        root = "https://inference.example.org/infer/instance"
        self.assertEqual(
            settings_store._sanitize_settings({"asr_url": root + "/demo/#/"})["asr_url"],
            root,
        )
        self.assertEqual(
            settings_store._sanitize_settings({
                "asr_url": "wss://inference.example.org/infer/instance/v1/ws",
            })["asr_url"],
            root,
        )

    def test_strips_whitespace_and_clamps_length(self):
        self.assertEqual(
            settings_store._sanitize_settings({"asr_url": "  10.0.0.1:8501  "})["asr_url"],
            "http://10.0.0.1:8501",
        )

    def test_empty_string_means_clear(self):
        # 空串允许入库：清除先前保存的平台默认（转发链对它再回落 env）。
        out = settings_store._sanitize_settings({"asr_url": ""})
        self.assertEqual(out["asr_url"], "")
        self.assertEqual(settings_store._sanitize_settings({"asr_url": "   "})["asr_url"], "")

    def test_rejects_non_http_scheme(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"asr_url": "ftp://10.0.0.1:8501"})

    def test_rejects_url_without_host(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"asr_url": "http://"})

    def test_null_means_unsent(self):
        # null 视同未发（合并层约定）：不进清洗结果，平台默认保持原值不动。
        out = settings_store._sanitize_settings({"asr_url": None})
        self.assertNotIn("asr_url", out)


class AsrSettingsPersistTests(unittest.TestCase):
    """_post_settings 全流程：归一化入库、布尔键落盘、清除语义、快照只放行注册键。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "settings.json")
        patcher = mock.patch.object(settings_store, "SETTINGS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()

    def test_keys_registered(self):
        for key in ("asr_url", "asr_enabled", "asr_streaming"):
            self.assertIn(key, settings_store.SETTINGS_KEYS)

    def test_auto_stop_keys_registered(self):
        for key in ("asr_auto_stop_silence_ms", "asr_auto_stop_min_ms",
                    "asr_auto_stop_rms_threshold"):
            self.assertIn(key, settings_store.SETTINGS_KEYS)

    def test_funasr_keys_registered_and_persist(self):
        values = {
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
        for key in values:
            self.assertIn(key, settings_store.SETTINGS_KEYS)
        payload, code = settings_store._post_settings(values)
        self.assertEqual(code, 200)
        for key, value in values.items():
            self.assertEqual(payload["settings"][key], value)
        self.assertEqual(json.loads(Path(self.path).read_text()), values)

    def test_funasr_invalid_options_are_rejected(self):
        for bad in (
            {"asr_delivery_mode": "warp"},
            {"asr_partial_mode": "draft"},
            {"asr_vad_backend": "browser"},
            {"asr_vad_max_end_silence_time": 10001},
            {"asr_vad_max_start_silence_time": True},
            {"asr_vad_speech_noise_thres": 1.1},
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                settings_store._sanitize_settings(bad)

    def test_auto_stop_numbers_persist_with_bands(self):
        payload, code = settings_store._post_settings({
            "asr_auto_stop_silence_ms": 2000,
            "asr_auto_stop_min_ms": 4000,
            "asr_auto_stop_rms_threshold": 0.06,
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["settings"]["asr_auto_stop_silence_ms"], 2000)
        self.assertEqual(payload["settings"]["asr_auto_stop_min_ms"], 4000)
        self.assertEqual(payload["settings"]["asr_auto_stop_rms_threshold"], 0.06)
        on_disk = json.loads(Path(self.path).read_text())
        self.assertEqual(on_disk["asr_auto_stop_silence_ms"], 2000)
        self.assertEqual(on_disk["asr_auto_stop_rms_threshold"], 0.06)

    def test_auto_stop_out_of_band_rejected_without_writing(self):
        for bad in ({"asr_auto_stop_silence_ms": 100},
                    {"asr_auto_stop_silence_ms": 20000},
                    {"asr_auto_stop_min_ms": 500},
                    {"asr_auto_stop_min_ms": "abc"},
                    {"asr_auto_stop_rms_threshold": 0.001},
                    {"asr_auto_stop_rms_threshold": 2.0}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                settings_store._sanitize_settings(bad)
        # bool 不冒充 int（True == 1 会过 int() 但低于带下限，同样拒）。
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"asr_auto_stop_min_ms": True})

    def test_url_normalized_on_save_and_persisted(self):
        payload, code = settings_store._post_settings({"asr_url": "10.0.0.1:8501"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        # 入库 / 快照 / 落盘三处都是归一化后的服务根形态。
        self.assertEqual(payload["settings"]["asr_url"], "http://10.0.0.1:8501")
        self.assertEqual(settings_store._settings_snapshot()["asr_url"], "http://10.0.0.1:8501")
        on_disk = json.loads(Path(self.path).read_text())
        self.assertEqual(on_disk["asr_url"], "http://10.0.0.1:8501")

    def test_bool_keys_persist(self):
        payload, code = settings_store._post_settings(
            {"asr_enabled": True, "asr_streaming": False}
        )
        self.assertEqual(code, 200)
        self.assertIs(payload["settings"]["asr_enabled"], True)
        self.assertIs(payload["settings"]["asr_streaming"], False)
        on_disk = json.loads(Path(self.path).read_text())
        self.assertIs(on_disk["asr_enabled"], True)
        self.assertIs(on_disk["asr_streaming"], False)

    def test_saving_empty_url_clears_previous_default(self):
        _, code = settings_store._post_settings({"asr_url": "http://x:1/asr"})
        self.assertEqual(code, 200)
        payload, code = settings_store._post_settings({"asr_url": ""})
        self.assertEqual(code, 200)
        self.assertEqual(payload["settings"]["asr_url"], "")
        self.assertEqual(settings_store._settings_snapshot()["asr_url"], "")

    def test_invalid_url_rejected_without_writing(self):
        payload, code = settings_store._post_settings({"asr_url": "ftp://10.0.0.1:8501"})
        self.assertEqual(code, 400)
        self.assertFalse(payload["ok"])
        self.assertNotIn("asr_url", settings_store._settings_snapshot())
        self.assertFalse(Path(self.path).exists())

    def test_nulls_leave_saved_defaults_untouched(self):
        _, code = settings_store._post_settings(
            {"asr_url": "10.0.0.1:8501", "asr_enabled": True}
        )
        self.assertEqual(code, 200)
        payload, code = settings_store._post_settings(
            {"asr_url": None, "asr_enabled": None, "asr_streaming": None}
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["settings"]["asr_url"], "http://10.0.0.1:8501")
        self.assertIs(payload["settings"]["asr_enabled"], True)
        self.assertNotIn("asr_streaming", payload["settings"])

    def test_reset_clears_asr_defaults(self):
        settings_store._post_settings({"asr_url": "10.0.0.1:8501", "asr_streaming": True})
        payload, code = settings_store._post_settings({"reset": True})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        snap = settings_store._settings_snapshot()
        self.assertNotIn("asr_url", snap)
        self.assertNotIn("asr_streaming", snap)


if __name__ == "__main__":
    unittest.main()
