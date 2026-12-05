"""手眼自动标定：纯函数层单测（Kabsch/网格/插值/钳速/检测）。

免 gRPC 生成件直跑：本文件只 import hand_eye_calibration（无 motion_pb2）。
cv2/PIL 依赖的用例在无 cv2 环境自动 skip——容器内（真运行时）全跑。
"""
import math
import unittest

import numpy as np

import hand_eye_calibration as hec


def _intr():
    return hec.Intrinsics(fx=577.03, fy=576.44, cx=321.27, cy=236.95)


def _ground_truth_matrix():
    """已知桌面安装位姿：绕 z 缓的 180° 偏航 + 平移（相机在基座后上方俯视）。"""
    ang = math.radians(178.0)
    c, s = math.cos(ang), math.sin(ang)
    return np.array([
        [c, -s, 0.0, 0.35],
        [s, c, 0.0, -0.05],
        [0.0, 0.0, 1.0, 0.62],
        [0.0, 0.0, 0.0, 1.0],
    ])


class KabschTests(unittest.TestCase):
    def test_recovers_known_transform_with_noise(self):
        truth = _ground_truth_matrix()
        rng = np.random.default_rng(7)
        # 12 个网格内均匀点 + 2mm 相机系噪声（≈ RealSense 视中距量级）。
        neutral = [np.array([x, y, z]) for x in (0.06, 0.20, 0.30)
                   for y in (-0.13, 0.13) for z in (-0.10, 0.05)]
        camera = [truth[:3, :3] @ p + truth[:3, 3]
                  + rng.normal(0.0, 0.002, size=3) for p in neutral]
        mat = hec.solve_camera_from_neutral(
            [(tuple(p), tuple(q)) for p, q in zip(neutral, camera)], _intr())
        # 平移回收 < 1cm、旋转回收 < 0.5°。
        err_t = np.linalg.norm(mat[:3, 3] - truth[:3, 3])
        err_r = np.rad2deg(np.arccos(
            min(1.0, max(-1.0, (np.trace(mat[:3, :3].T @ truth[:3, :3]) - 1) / 2))))
        self.assertLess(err_t, 0.01)
        self.assertLess(err_r, 0.5)

    def test_rejects_degenerate_inputs(self):
        # 少于 3 点。
        with self.assertRaises(ValueError):
            hec.solve_camera_from_neutral([((0, 0, 0), (0, 0, 1)),
                                           ((1, 0, 0), (1, 0, 1))], _intr())

    def test_pixel_residuals_zero_on_clean_roundtrip(self):
        intra = _intr()
        truth = _ground_truth_matrix()
        neutral = [(0.05, -0.12, -0.10), (0.30, 0.12, 0.05), (0.15, 0.0, -0.02)]
        # 用真值把点投到像素，残差应 ≈ 0。
        pairs_px = []
        for p in neutral:
            q = truth[:3, :] @ np.array([*p, 1.0])
            u = intra.fx * q[0] / q[2] + intra.cx
            v = intra.fy * q[1] / q[2] + intra.cy
            pairs_px.append((p, (u, v)))
        residues = hec.pixel_residuals(
            [float(x) for x in truth.reshape(4, 4).ravel()], pairs_px, intra)
        self.assertTrue(np.allclose(residues, 0.0, atol=1e-6))

    def test_solve_and_project_flat16(self):
        truth = _ground_truth_matrix()
        neutral = [np.array([x, y, z]) for x in (0.06, 0.28)
                   for y in (-0.13, 0.13) for z in (-0.10, 0.05)]
        camera = [truth[:3, :3] @ p + truth[:3, 3] for p in neutral]
        flat = hec.solve_and_project(
            [(tuple(p), tuple(q)) for p, q in zip(neutral, camera)], _intr())
        self.assertEqual(len(flat), 16)
        np.testing.assert_allclose(np.array(flat).reshape(4, 4), truth, atol=1e-9)


class WaypointPlanTests(unittest.TestCase):
    def test_grid_shape_snake_and_margins(self):
        ws_lo = (-0.08, -0.20, -0.18)
        ws_hi = (0.35, 0.20, 0.15)
        pts = hec.build_waypoints(ws_lo, ws_hi, count_xyz=(3, 2, 2))
        self.assertEqual(len(pts), 12)
        # 全部内缩 margin 内。
        for p in pts:
            for i in range(3):
                self.assertGreaterEqual(p[i], ws_lo[i] + hec._BOX_MARGIN_M - 1e-9)
                self.assertLessEqual(p[i], ws_hi[i] - hec._BOX_MARGIN_M + 1e-9)
        # 蛇形：相邻点欧氏距全 ≤ 单轴步长（不跨层跳）。
        for a, b in zip(pts, pts[1:]):
            self.assertLessEqual(hec._dist(a, b), 0.35)

    def test_too_small_workspace_yields_empty(self):
        # 每轴 < 2·margin+0.05 → 空（拒单路径由 controller 版险这里只验平面）。
        pts = hec.build_waypoints((0, 0, 0), (0.05, 0.05, 0.05))
        self.assertEqual(pts, [])

    def test_lerp_pose_holds_orientation(self):
        start = (0.1, 0.0, 0.2, 1.0, 0.0, 0.0, 0.0)
        mid = hec.lerp_pose(start, (0.2, 0.1, 0.0), 0.5)
        self.assertAlmostEqual(mid[0], 0.15)
        self.assertAlmostEqual(mid[1], 0.05)
        self.assertAlmostEqual(mid[2], 0.10)
        self.assertEqual(mid[3:], start[3:])


class SpeedClampTests(unittest.TestCase):
    def test_build_speed_clamp_band(self):
        # 构造 _SPEED 常量名不依赖私有名（合理公开常量断言带内）。
        self.assertLessEqual(hec._SPEED_MIN_MPS, hec._SPEED_DEFAULT_MPS)
        self.assertLessEqual(hec._SPEED_DEFAULT_MPS, hec._SPEED_MAX_MPS)
        self.assertLessEqual(hec._SPEED_MAX_MPS, 0.08)


try:
    import cv2  # noqa: F401
    _HAS_CV2 = True
except ImportError:
    _HAS_CV2 = False


@unittest.skipUnless(_HAS_CV2, "OpenCV 仅在容器/SDK 环境（本用例宿主机跳过）")
class DetectionTests(unittest.TestCase):
    """合成帧：黑底 + 一颗实心红色圆 → 检测应给出质心≈圆心 + 深度≈设定值。"""

    def _synthetic(self):
        import cv2
        img = np.full((480, 640, 3), 30, dtype=np.uint8)
        cv2.circle(img, (320, 240), 14, (0, 0, 240), -1)   # BGR 红
        ok, png_rgb = cv2.imencode(".png", img)
        self.assertTrue(ok)
        depth_mm = np.full((480, 640), 650, dtype=np.uint16)  # 全 0.65m
        depth_mm[100:120, 100:120] = 0                       # 一角无深度
        ok, png_d = cv2.imencode(".png", depth_mm)
        self.assertTrue(ok)
        return png_rgb.tobytes(), png_d.tobytes()

    def test_decode_depth_units_and_nodata(self):
        _rgb, png_d = self._synthetic()
        depth = hec.decode_depth_m(png_d)
        self.assertIsNotNone(depth)
        self.assertAlmostEqual(float(depth[240, 320]), 0.650, places=3)
        self.assertEqual(float(depth[110, 110]), 0.0)

    def test_detect_synthetic_red_blob(self):
        png_rgb, png_d = self._synthetic()
        depth = hec.decode_depth_m(png_d)
        hit = hec.detect_marker(png_rgb, depth, "red", _intr())
        self.assertIsNotNone(hit)
        self.assertIsNone(hit["reason"])
        self.assertAlmostEqual(hit["u"], 320.0, delta=2.0)
        self.assertAlmostEqual(hit["v"], 240.0, delta=2.0)
        self.assertAlmostEqual(hit["depth_m"], 0.650, delta=0.01)
        # 反投影 ≈ 光轴正前。
        x, y, z = hit["camera_xyz"]
        self.assertAlmostEqual(x, 0.0, delta=0.005)
        self.assertAlmostEqual(y, 0.0, delta=0.005)
        self.assertAlmostEqual(z, 0.650, delta=0.01)

    def test_failure_reasons(self):
        import cv2
        # 黑图 → 看不见球。
        img = np.full((480, 640, 3), 30, dtype=np.uint8)
        _, png_rgb = cv2.imencode(".png", img)
        depth = np.full((480, 640), 650, dtype=np.uint16)
        _, png_d = cv2.imencode(".png", depth)
        hit = hec.detect_marker(png_rgb.tobytes(), hec.decode_depth_m(png_d.tobytes()),
                                "red", _intr())
        self.assertEqual(hit["reason"], "marker_not_found")
        # 有球但深度全 0 → 有团无深度。
        cv2.circle(img, (320, 240), 14, (0, 0, 240), -1)
        _, png_rgb2 = cv2.imencode(".png", img)
        depth0 = np.zeros((480, 640), dtype=np.uint16)
        _, png_d0 = cv2.imencode(".png", depth0)
        hit = hec.detect_marker(png_rgb2.tobytes(),
                                hec.decode_depth_m(png_d0.tobytes()),
                                "red", _intr())
        self.assertEqual(hit["reason"], "no_depth_on_blob")


if __name__ == "__main__":
    unittest.main()
