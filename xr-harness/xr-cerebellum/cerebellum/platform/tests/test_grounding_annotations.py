import sys
import unittest
from pathlib import Path


PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

from grounding import GroundingError, _coord1000, grounding_prompt, validate_grounding_submission  # noqa: E402


def capture():
    return {
        "schema_version": 1,
        "grounding_id": "grd-abc123",
        "observation_id": "obs-123",
        "captured_at_unix_ms": 123,
        "status": "captured",
        "views": [
            {
                "stream_id": stream,
                "frame_id": f"frame-{stream}",
                "timestamp_unix_ms": 123,
                "image_file": f"{stream}.jpg",
                "width": 1920,
                "height": 1080,
            }
            for stream in ("camera_left", "camera_front", "camera_right")
        ],
    }


def submission():
    views = []
    for stream in ("camera_left", "camera_front", "camera_right"):
        views.append({
            "stream_id": stream,
            "frame_id": f"frame-{stream}",
            "width": 1920,
            "height": 1080,
            "annotations": [],
        })
    views[1]["annotations"] = [
        {"target_id": "target-1", "type": "point", "role": "interaction_point", "pixel": [960, 540], "coord_1000": [500, 500]},
        {"target_id": "target-1", "type": "bbox", "pixel": [0, 0, 1920, 1080], "coord_1000": [0, 0, 1000, 1000]},
    ]
    return {"views": views}


class GroundingTests(unittest.TestCase):
    def test_validates_and_preserves_original_dimensions(self):
        result = validate_grounding_submission(capture(), submission())
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["views"][1]["width"], 1920)
        self.assertEqual(result["views"][1]["annotations"][0]["coord_1000"], [500, 500])

    def test_rejects_relative_coordinates_that_do_not_match_pixels(self):
        payload = submission()
        payload["views"][1]["annotations"][0]["coord_1000"] = [501, 500]
        with self.assertRaisesRegex(GroundingError, "does not match"):
            validate_grounding_submission(capture(), payload)

    def test_rejects_dimensions_that_do_not_match_frozen_jpeg(self):
        payload = submission()
        payload["views"][1]["width"] = 960
        with self.assertRaisesRegex(GroundingError, "dimensions do not match"):
            validate_grounding_submission(capture(), payload)

    def test_point_and_bbox_have_different_pixel_boundaries(self):
        payload = submission()
        payload["views"][1]["annotations"][0]["pixel"] = [1920, 540]
        with self.assertRaisesRegex(GroundingError, "outside"):
            validate_grounding_submission(capture(), payload)
        payload = submission()
        payload["views"][1]["annotations"][1]["pixel"] = [0, 0, 1921, 1080]
        with self.assertRaisesRegex(GroundingError, "outside"):
            validate_grounding_submission(capture(), payload)

    def test_prompt_uses_canonical_relative_coordinates(self):
        result = validate_grounding_submission(capture(), submission())
        prompt = grounding_prompt(result)
        self.assertIn("camera_front", prompt)
        self.assertIn("point=[500, 500]", prompt)
        self.assertIn("bbox=[0, 0, 1000, 1000]", prompt)


class Coord1000FrontendParityTests(unittest.TestCase):
    """钉住服务端 _coord1000 与前端 JS Math.round 的半数进位(half-up)对齐。

    服务端对客户端提交的 coord_1000 逐值强校验(不等即 400), 而前端
    web/src/grounding.ts 用 JS Math.round 归一化。Python 内建 round 是银行家
    舍入(round(12.5)=12), 偶数宽相机(如 1280)下 pixel=16 → 16/1280*1000=12.5
    这类边界双端必然分歧。期望值由 node 以 Math.round(pixel / dim * 1000)
    实跑生成, 是真正的跨端 golden, 服务端一旦偏离 half-up 立即失败。
    """

    # 1280 宽: pixel ≡ 16 (mod 32) 时积恰为 x.5(16→12.5, 80→62.5...), 是双端分歧高发点
    GOLDEN_X_1280 = [
        (0, 0), (1, 1), (16, 13), (48, 38), (80, 63), (112, 88),
        (624, 488), (640, 500), (1264, 988), (1279, 999),
    ]
    # 720 高: pixel ≡ 9 (mod 18) 时积恰为 x.5(9→12.5, 45→62.5...)
    GOLDEN_Y_720 = [(0, 0), (9, 13), (27, 38), (45, 63), (63, 88), (360, 500), (719, 999)]

    def test_half_up_boundaries_match_frontend_math_round(self):
        self.assertEqual(
            _coord1000([pixel for pixel, _ in self.GOLDEN_X_1280], [1280] * len(self.GOLDEN_X_1280)),
            [expected for _, expected in self.GOLDEN_X_1280],
        )
        self.assertEqual(
            _coord1000([pixel for pixel, _ in self.GOLDEN_Y_720], [720] * len(self.GOLDEN_Y_720)),
            [expected for _, expected in self.GOLDEN_Y_720],
        )

    def _capture_1280x720(self):
        cap = capture()
        for view in cap["views"]:
            view["width"] = 1280
            view["height"] = 720
        return cap

    def test_frontend_computed_submission_is_accepted_on_even_width(self):
        # 端到端回归: 1280x720 下 pixel=[16,9] 前端算得 coord_1000=[13,13];
        # 旧实现(银行家舍入)期望 [12,12] 会把这份提交以 400 拒绝, half-up 后必须原样通过。
        payload = submission()
        for view in payload["views"]:
            view["width"] = 1280
            view["height"] = 720
        payload["views"][1]["annotations"] = [
            {"target_id": "target-1", "type": "point", "role": "object_point",
             "pixel": [16, 9], "coord_1000": [13, 13]},
            {"target_id": "target-2", "type": "bbox",
             "pixel": [16, 9, 1264, 719], "coord_1000": [13, 13, 988, 999]},
        ]
        result = validate_grounding_submission(self._capture_1280x720(), payload)
        annotations = result["views"][1]["annotations"]
        self.assertEqual(annotations[0]["coord_1000"], [13, 13])
        self.assertEqual(annotations[1]["coord_1000"], [13, 13, 988, 999])


if __name__ == "__main__":
    unittest.main()
