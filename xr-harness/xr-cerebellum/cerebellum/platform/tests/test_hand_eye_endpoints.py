"""手眼自动标定（F9）：平台中转层契约。

钉三件事：
1. 内参未配置 → start 就地 409（不失态地把 RPC 打到运动侧）；
2. motion busy/invalid 拒单理由原样透传 + HTTP 映射；
3. 求解完成 → status 响应里 view/运算结果齐全，且 settings.trajectory_overlay
   被 merge 写库（内参/width/height 保留，矩阵/note/calibrated_at 刷新）；
   旧内参被覆盖 = 事故，测试钉住「保留」行为。
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
ROOTS = tempfile.TemporaryDirectory()

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402


class _Reply(SimpleNamespace):
    """手眼 RPC 桩返回（proto wire 形状的 .accepted/.busy/.solved/...）。"""


def _settings_env(fn):
    """把 settings 的落盘路径与键表重定向到临时目录（进程级单测免 /data）。"""
    def wrapper(self, *a, **kw):
        patcher = mock.patch.object(
            settings_store, "SETTINGS_PATH",
            str(Path(ROOTS.name) / "settings.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        # 每次用例清干净手眼键——测试之间不串味（模块级 _settings 是全局）。
        with settings_store.SETTINGS_LOCK:
            server._settings.pop("trajectory_overlay", None)
        return fn(self, *a, **kw)
    return wrapper


class HandEyeStartTests(unittest.TestCase):
    @_settings_env
    def test_start_rejects_when_intrinsics_missing(self):
        payload, code = server._hand_eye_start({"arm": "right"})
        self.assertEqual(code, 409)
        self.assertIn("内参未配置", payload["error"])

    @_settings_env
    def test_start_passes_intrinsics_to_motion(self):
        with settings_store.SETTINGS_LOCK:
            server._settings["trajectory_overlay"] = {
                "camera_from_neutral": [1, 0, 0, 0] * 4,
                "fx": 1.0, "fy": 2.0, "cx": 3.0, "cy": 4.0,
                "width": 640, "height": 480,
            }
        captured = {}

        def fake_rpc(method_name, request, timeout):
            captured["args"] = (request.fx, request.fy, request.cx, request.cy)
            captured["arm"] = request.arm
            captured["color"] = request.marker_color
            return _Reply(accepted=True, reason="", error="", message="ok")

        with mock.patch.object(server, "_hand_eye_rpc", fake_rpc):
            payload, code = server._hand_eye_start(
                {"arm": "left", "marker_color": "blue",
                 "request_id": "t-1"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(captured["args"], (1.0, 2.0, 3.0, 4.0))
        self.assertEqual(captured["arm"], "left")
        self.assertEqual(captured["color"], "blue")

    @_settings_env
    def test_busy_rejection_maps_to_409(self):
        with settings_store.SETTINGS_LOCK:
            server._settings["trajectory_overlay"] = {
                "camera_from_neutral": [1, 0, 0, 0] * 4,
                "fx": 1.0, "fy": 2.0, "cx": 3.0, "cy": 4.0,
                "width": 640, "height": 480,
            }

        def fake_rpc(method_name, request, timeout):
            return _Reply(accepted=False, reason="busy",
                          error="a motion operation is active", message="")

        with mock.patch.object(server, "_hand_eye_rpc", fake_rpc):
            payload, code = server._hand_eye_start({"arm": "right"})
        self.assertEqual(code, 409)
        self.assertEqual(payload["reason"], "busy")


class HandEyeStatusStoreTests(unittest.TestCase):
    def _matrix(self):
        # 行主序 4×4：绕 z 微旋 + 平移（可辨识非单位阵）。
        return [0.9998, -0.0175, 0.0, 0.35,
                0.0175, 0.9998, 0.0, -0.05,
                0.0, 0.0, 1.0, 0.62,
                0.0, 0.0, 0.0, 1.0]

    @_settings_env
    def test_solved_status_merges_into_settings_and_preserves_intrinsics(self):
        with settings_store.SETTINGS_LOCK:
            server._settings["trajectory_overlay"] = {
                "camera_from_neutral": [9] * 16,   # 旧值要被覆盖
                "fx": 577.03, "fy": 576.44,
                "cx": 321.27, "cy": 236.95,
                "width": 640, "height": 480,
                "calibrated_at": "old", "note": "操作员备注",
            }

        def fake_rpc(method_name, request, timeout):
            return _Reply(
                busy=False, arm="right", marker_color="red",
                applied_speed_mps=0.01, done=12, sampled=12,
                points=[], active_waypoint=-1, error="", solved=True,
                camera_from_neutral=self._matrix(), rms_px=1.42,
                pairs_used=12, pairs_rejected=0)

        with mock.patch.object(server, "_hand_eye_rpc", fake_rpc):
            payload, code = server._hand_eye_status()
        self.assertEqual(code, 200)
        self.assertTrue(payload["solved"])
        self.assertEqual(payload["result"]["rms_px"], 1.42)

        # settings 已更新（白名单合并：内参保留、矩阵覆盖、note 追加）。
        with settings_store.SETTINGS_LOCK:
            overlay = server._settings["trajectory_overlay"]
        self.assertEqual(overlay["fx"], 577.03)
        self.assertEqual(overlay["width"], 640)
        self.assertAlmostEqual(overlay["camera_from_neutral"][0], 0.9998)
        self.assertIn("操作员备注", overlay["note"])
        self.assertIn("手眼自动标定", overlay["note"])
        self.assertNotEqual(overlay["calibrated_at"], "old")

    @_settings_env
    def test_busy_status_is_readonly(self):
        def fake_rpc(method_name, request, timeout):
            return _Reply(busy=True, arm="right", marker_color="red",
                          applied_speed_mps=0.01, done=3, sampled=5,
                          points=[], active_waypoint=5, error="",
                          solved=False, camera_from_neutral=[],
                          rms_px=0.0, pairs_used=0, pairs_rejected=0)

        with mock.patch.object(server, "_hand_eye_rpc", fake_rpc):
            payload, code = server._hand_eye_status()
        self.assertEqual(code, 200)
        self.assertTrue(payload["busy"])
        self.assertFalse(payload["solved"])
        with settings_store.SETTINGS_LOCK:
            self.assertNotIn("trajectory_overlay", server._settings)


class HandEyeCancelTests(unittest.TestCase):
    @_settings_env
    def test_cancel_forwards_request_id(self):
        captured = {}

        def fake_rpc(method_name, request, timeout):
            captured["request_id"] = request.request_id
            return _Reply(ok=True, message="t-9")

        with mock.patch.object(server, "_hand_eye_rpc", fake_rpc):
            payload, code = server._hand_eye_cancel({"request_id": "t-9"})
        self.assertTrue(payload["ok"])
        self.assertEqual(captured["request_id"], "t-9")


if __name__ == "__main__":
    unittest.main()
