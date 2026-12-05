"""运动执行方案持久默认：execution_scheme 进 SETTINGS_KEYS —— 保存后每个未显式
指定的 /run（大脑/接口也不例外）经合并层继承保存值（与 cycles 等同一套平台默认机制）。

run_mode 字段已下线（链路档位由 execution_scheme 在 /run 时派生：model=联合、
manual=仅 Watcher）——wire/保存里的 run_mode 键一律静默丢弃，不再有任何
manual↔watcher 配对校验。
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
# settings 加载/清洗/保存链已平移到同级 settings_store.py（Step 3/4 拆分）：本文件
# 覆盖保存侧，全部引用改指新模块；该模块不依赖 motion_pb2，无需再追加 motion 路径。
import data_sources.settings_store as settings_store  # noqa: E402


class ExecutionSchemeSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "settings.json")
        patcher = mock.patch.object(settings_store, "SETTINGS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()

    def test_retired_watcher_settings_are_removed_when_loaded(self):
        Path(self.path).write_text(json.dumps({
            "watcher_scheme": "retriever_pipeline",
            "watcher_params": {"reward_hz": 2},
            "cycles": 50,
        }))
        self.assertEqual(settings_store._load_settings(), {"cycles": 50})
        payload, code = settings_store._post_settings({"watcher_scheme": "retriever_pipeline"})
        self.assertEqual(code, 400)
        self.assertIn("watcher_scheme", payload["error"])

    def test_sanitize_accepts_both_schemes_case_insensitive(self):
        self.assertEqual(
            settings_store._sanitize_settings({"execution_scheme": "manual"})["execution_scheme"],
            "manual",
        )
        self.assertEqual(
            settings_store._sanitize_settings({"execution_scheme": "MODEL"})["execution_scheme"],
            "model",
        )
        # null 视同未发（合并层约定），不进持久默认
        self.assertNotIn(
            "execution_scheme",
            settings_store._sanitize_settings({"execution_scheme": None}),
        )

    def test_observe_scheme_persists(self):
        payload, code = settings_store._post_settings({"execution_scheme": "observe"})
        self.assertEqual(code, 200)
        self.assertEqual(payload["settings"]["execution_scheme"], "observe")

    def test_sanitize_rejects_unknown_scheme(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"execution_scheme": "remote"})

    def test_save_manual_persists_no_pairing_required(self):
        # 选人工遥操即遥操:manual 不再要求配套 run_mode=watcher,单键保存直接落。
        payload, code = settings_store._post_settings({"execution_scheme": "manual"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        on_disk = json.loads(Path(self.path).read_text())
        self.assertEqual(on_disk["execution_scheme"], "manual")
        self.assertNotIn("run_mode", on_disk)

    def test_takeover_reason_required_sanitizes_and_persists(self):
        # 「接管理由必须填写」持久默认：清洗布尔化、落盘、且进 SETTINGS_KEYS
        # （_settings_snapshot 只放行注册键）。
        payload, code = settings_store._post_settings({"takeover_reason_required": True})
        self.assertEqual(code, 200)
        self.assertTrue(payload["settings"]["takeover_reason_required"])
        self.assertIs(settings_store._settings_snapshot()["takeover_reason_required"], True)
        on_disk = json.loads(Path(self.path).read_text())
        self.assertIs(on_disk["takeover_reason_required"], True)
        # null 视同未发（合并层约定），不进持久默认
        self.assertNotIn(
            "takeover_reason_required",
            settings_store._sanitize_settings({"takeover_reason_required": None}),
        )

    def test_takeover_judge_equivalent_sanitizes_and_persists(self):
        # 「接管等效判定」主开关：布尔清洗、落盘、进 SETTINGS_KEYS（保存后每个
        # 未显式指定的 /run 经合并层继承——接管等效语义跨 run 生效）。
        payload, code = settings_store._post_settings(
            {"takeover_judge_equivalent": True})
        self.assertEqual(code, 200)
        self.assertTrue(payload["settings"]["takeover_judge_equivalent"])
        self.assertIs(
            settings_store._settings_snapshot()["takeover_judge_equivalent"],
            True)
        self.assertIs(
            json.loads(Path(self.path).read_text())[
                "takeover_judge_equivalent"], True)
        self.assertNotIn(
            "takeover_judge_equivalent",
            settings_store._sanitize_settings(
                {"takeover_judge_equivalent": None}))

    def test_takeover_judge_equivalent_state_vocab_washed(self):
        # 等效目标词表（complete/mistake/error）洗白名单+小写；非法词不入库。
        out = settings_store._sanitize_settings(
            {"takeover_judge_equivalent_state": " ERROR "})
        self.assertEqual(out["takeover_judge_equivalent_state"], "error")
        self.assertNotIn("takeover_judge_equivalent_state",
                         settings_store._sanitize_settings(
                             {"takeover_judge_equivalent_state": "oops"}))
        self.assertNotIn("takeover_judge_equivalent_state",
                         settings_store._sanitize_settings(
                             {"takeover_judge_equivalent_state": None}))

    def test_human_assist_sanitizes_and_persists(self):
        # 「人工辅助判定」提升为可保存的平台默认（settings=True）：清洗布尔化、
        # 落盘、且进 SETTINGS_KEYS——大脑派发/不带键卡片发车这类不显式发
        # human_assist 的 /run 由此经合并层继承保存值，运行时人工判定操作台
        # 不再静默消失（此前此键非 settings，恒落 false）。
        payload, code = settings_store._post_settings({"human_assist": True})
        self.assertEqual(code, 200)
        self.assertTrue(payload["settings"]["human_assist"])
        self.assertIs(settings_store._settings_snapshot()["human_assist"], True)
        on_disk = json.loads(Path(self.path).read_text())
        self.assertIs(on_disk["human_assist"], True)
        # null 视同未发（合并层约定），不进持久默认
        self.assertNotIn(
            "human_assist",
            settings_store._sanitize_settings({"human_assist": None}),
        )

    def test_takeover_on_error_sanitizes_and_persists(self):
        # 「失败转接管」提升为可保存的平台默认（settings=True）：清洗布尔化、
        # 落盘、且进 SETTINGS_KEYS——大脑派发/不带键卡片发车的 run 经合并层
        # 继承保存值（AI 判定确认 error 转接管，静默入口不再恒落 false）。
        payload, code = settings_store._post_settings({"takeover_on_error": True})
        self.assertEqual(code, 200)
        self.assertTrue(payload["settings"]["takeover_on_error"])
        self.assertIs(settings_store._settings_snapshot()["takeover_on_error"], True)
        on_disk = json.loads(Path(self.path).read_text())
        self.assertIs(on_disk["takeover_on_error"], True)
        # null 视同未发（合并层约定），不进持久默认
        self.assertNotIn(
            "takeover_on_error",
            settings_store._sanitize_settings({"takeover_on_error": None}),
        )

    def test_run_mode_key_silently_dropped(self):
        # 字段下线:客户端照常发 run_mode 不影响保存,也不进内存快照/落盘,
        # 即便 manual 之下塞个"与之矛盾"的档位也不拦(档位运行时刻由方案派生)。
        payload, code = settings_store._post_settings(
            {"execution_scheme": "manual", "run_mode": "joint"}
        )
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        snap = settings_store._settings_snapshot()
        self.assertEqual(snap["execution_scheme"], "manual")
        self.assertNotIn("run_mode", snap)
        on_disk = json.loads(Path(self.path).read_text())
        self.assertNotIn("run_mode", on_disk)

    def test_legacy_quick_takeover_setting_is_ignored(self):
        # 旧双扳机快速接管已整链移除：_sanitize_settings 不再接受该键，保存后
        # 既不进内存快照也不落盘（不再是「恒归一为 false」而是整键消失）。
        payload, code = settings_store._post_settings({
            "execution_scheme": "model",
            "quick_takeover": True,
            "master_follow": False,
        })
        self.assertEqual(code, 200)
        self.assertNotIn("quick_takeover", payload["settings"])
        self.assertNotIn("quick_takeover", settings_store._settings_snapshot())

    def test_load_migrates_away_ghost_run_mode(self):
        # 旧 settings.json 里的 run_mode 在加载时被一次性剥除(与 quick_takeover
        # 同款迁移)——之后任何保存都不会再把幽灵键写回盘。
        Path(self.path).write_text(json.dumps({
            "execution_scheme": "manual", "run_mode": "watcher", "cycles": 42}))
        loaded = settings_store._load_settings()
        self.assertEqual(loaded["execution_scheme"], "manual")
        self.assertEqual(loaded["cycles"], 42)
        self.assertNotIn("run_mode", loaded)

    def test_reset_clears_saved_scheme(self):
        settings_store._post_settings({"execution_scheme": "manual"})
        payload, code = settings_store._post_settings({"reset": True})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertNotIn("execution_scheme", settings_store._settings_snapshot())

    def test_brain_callback_target_is_never_a_platform_default(self):
        # 回邮地址由调用方随 /run 附带；旧客户端把它 POST 到 /settings 时静默忽略，
        # 不能污染平台默认或在后续运行中被错误继承。
        self.assertEqual(
            settings_store._sanitize_settings({
                "brain_url": "http://brain.example/mail",
                "brain_id": "brain-01",
            }),
            {},
        )
        payload, code = settings_store._post_settings({
            "brain_url": "http://brain.example/mail",
            "brain_id": "brain-01",
        })
        self.assertEqual(code, 200)
        self.assertNotIn("brain_url", payload["settings"])
        self.assertNotIn("brain_id", payload["settings"])
        self.assertNotIn("brain_url", settings_store._settings_snapshot())
        self.assertNotIn("brain_id", settings_store._settings_snapshot())


class TrajectoryOverlaySettingsTests(unittest.TestCase):
    """画面轨迹标定（显示偏好）：清洗/清除/持久化 + 运行参数快照隔离。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "settings.json")
        patcher = mock.patch.object(settings_store, "SETTINGS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()

    def _valid(self):
        return {
            "camera_from_neutral": [
                1, 0, 0, 0.1, 0, 1, 0, 0.2, 0, 0, 1, 0.3, 0, 0, 0, 1],
            "fx": 577.03, "fy": 576.44, "cx": 321.27, "cy": 236.95,
            "width": 640, "height": 480,
            "calibrated_at": "2026-08-31 14:00", "note": "手眼标定 v1",
        }

    def test_sanitize_accepts_valid_overlay(self):
        out = settings_store._sanitize_settings(
            {"trajectory_overlay": self._valid()})["trajectory_overlay"]
        self.assertEqual(out["camera_from_neutral"][3], 0.1)
        self.assertEqual(out["fx"], 577.03)
        self.assertEqual(out["width"], 640)
        self.assertEqual(out["note"], "手眼标定 v1")
        # 矩阵元素超界/非有限：拒单（半成品标定上线比「未标定」更糟）。
        bad = self._valid()
        bad["camera_from_neutral"] = [0.0] * 15
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"trajectory_overlay": bad})
        bad = self._valid()
        bad["fx"] = -1
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"trajectory_overlay": bad})
        bad = self._valid()
        bad["width"] = 0
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"trajectory_overlay": bad})

    def test_null_clears_overlay(self):
        payload, code = settings_store._post_settings(
            {"trajectory_overlay": self._valid()})
        self.assertEqual(code, 200)
        self.assertEqual(settings_store.display_settings()[
            "trajectory_overlay"]["fy"], 576.44)
        payload, code = settings_store._post_settings(
            {"trajectory_overlay": None})
        self.assertEqual(code, 200)
        # 清除后展示层不再透出（= 未标定态，回放开关禁用）。
        self.assertEqual(settings_store.display_settings(), {})
        # 持久化落盘里键仍在但为 null（重启加载后同样视为未标定）。
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()
        loaded = settings_store._load_settings()
        self.assertIsNone(loaded.get("trajectory_overlay"))

    def test_overlay_never_enters_run_snapshot(self):
        # 显示偏好不是运行参数：保存后 _settings_snapshot（/run 合并用）里没有
        # 它——run.json/卡片导出都不该背这块标定数据。
        settings_store._post_settings({"trajectory_overlay": self._valid()})
        self.assertNotIn("trajectory_overlay",
                         settings_store._settings_snapshot())
        self.assertIn("trajectory_overlay", settings_store.display_settings())


if __name__ == "__main__":
    unittest.main()
