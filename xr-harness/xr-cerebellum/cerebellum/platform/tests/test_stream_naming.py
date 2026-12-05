"""流名统一（`camera_*`）与**历史清单兼容读**的契约测试（M2 2026-09-17）。

背景：2026-09 之前，观测载荷与 grounding 清单用的是 `front_rgb` /
`left_wrist_rgb` / `right_wrist_rgb`。统一到规范流名之后，**已经落盘的历史
grounding 目录必须仍然读得出来**——所以纪律是「写侧只写规范名、读侧在唯一入口
归一」。本文件就是这条纪律的物证：

1. `normalize_manifest_streams()`：旧名 → 规范名、未知名原样保留、**不改入参**；
2. `grounding_manifest()`：从盘上读一份**旧格式**清单，返回的已是规范名；
3. `validate_grounding_submission()`：浏览器回传旧名（缓存里的老 capture）也能过，
   且输出统一是规范名；
4. `grounding_prompt()`：旧清单也能生成提示词，且用的是规范名；
5. 三张表（`STREAM_ORDER` / `_GROUNDING_IMAGE_FILES` / 通道层 `RGB_STREAMS`）
   的成员必须一致——少一路或多一路在这里就红。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path


PLATFORM_DIR = Path(__file__).resolve().parents[1]
CEREBELLUM_DIR = PLATFORM_DIR.parent
for path in (str(PLATFORM_DIR), str(CEREBELLUM_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

import grounding  # noqa: E402
from bindings import vendor_camera  # noqa: E402


def _legacy_manifest():
    """2026-09 之前落盘的清单形状（旧 stream_id）。"""
    return {
        "schema_version": 1,
        "grounding_id": "grd-legacy000001",
        "observation_id": "obs-legacy",
        "captured_at_unix_ms": 111,
        "status": "ready",
        "coordinate_convention": dict(grounding.COORDINATE_CONVENTION),
        "views": [
            {
                "stream_id": legacy,
                "frame_id": f"frame-{legacy}",
                "timestamp_unix_ms": 111,
                "image_file": filename,
                "width": 1920,
                "height": 1080,
                "annotations": [{
                    "target_id": "target-1",
                    "type": "point",
                    "role": "interaction_point",
                    "pixel": [10, 20],
                    "coord_1000": [5, 19],
                }],
            }
            for legacy, filename in (("left_wrist_rgb", "left.jpg"),
                                     ("front_rgb", "front.jpg"),
                                     ("right_wrist_rgb", "right.jpg"))
        ],
    }


class StreamNameContractTests(unittest.TestCase):
    def test_stream_order_members_match_camera_layer(self):
        self.assertEqual(set(grounding.STREAM_ORDER), set(vendor_camera.RGB_STREAMS))

    def test_stream_order_is_left_front_right(self):
        """图序/提示词行序必须稳定（VLM 按这个顺序理解三张图）。"""
        self.assertEqual(grounding.STREAM_ORDER,
                         ("camera_left", "camera_front", "camera_right"))

    def test_image_file_table_covers_exactly_stream_order(self):
        import server  # noqa: PLC0415 - server 侧的表是落盘文件名的唯一来源

        self.assertEqual(set(server._GROUNDING_IMAGE_FILES),
                         set(grounding.STREAM_ORDER))

    def test_camera_view_fields_match_stream_order_members(self):
        import server  # noqa: PLC0415

        self.assertEqual(set(server._CAMERA_VIEW_FIELDS),
                         set(grounding.STREAM_ORDER))

    def test_camera_view_fields_are_derived_and_keep_payload_order(self):
        """载荷 `images[]` 的顺序 = 通道层 `RGB_STREAMS`（M4：不许再手写一份）。

        顺序是注册过的观测契约（WebUI/VLA 按 front/left/right 认图），所以既要
        "值来自 bindings"，也要"顺序照 bindings"——只比 set 会掩盖顺序漂移。
        """
        import server  # noqa: PLC0415

        self.assertEqual(server._CAMERA_VIEW_FIELDS, vendor_camera.RGB_STREAMS)
        self.assertEqual(server._CAMERA_VIEW_FIELDS,
                         ("camera_front", "camera_left", "camera_right"))
        self.assertEqual(server._CAMERA_VIEW_FIELDS_ERROR, "")


class NormalizeManifestTests(unittest.TestCase):
    def test_legacy_ids_are_rewritten_to_canonical(self):
        result = grounding.normalize_manifest_streams(_legacy_manifest())
        self.assertEqual([view["stream_id"] for view in result["views"]],
                         ["camera_left", "camera_front", "camera_right"])
        # 顺序按原清单，不重排（归一不改图序）
        self.assertEqual([view["image_file"] for view in result["views"]],
                         ["left.jpg", "front.jpg", "right.jpg"])

    def test_input_manifest_is_not_mutated(self):
        """归一必须返回副本：原清单（可能是 json_store 的缓存对象）不许被改。"""
        original = _legacy_manifest()
        before = json.dumps(original, sort_keys=True, ensure_ascii=False)
        result = grounding.normalize_manifest_streams(original)
        self.assertIsNot(result, original)
        self.assertEqual(json.dumps(original, sort_keys=True, ensure_ascii=False), before)
        self.assertEqual([view["stream_id"] for view in result["views"]],
                         ["camera_left", "camera_front", "camera_right"])
        # 视图 dict 也是副本（不是共享同一个对象再改字段）
        self.assertIsNot(result["views"][0], original["views"][0])

    def test_canonical_manifest_is_returned_unchanged(self):
        manifest = _legacy_manifest()
        for index, stream in enumerate(grounding.STREAM_ORDER):
            manifest["views"][index]["stream_id"] = stream
        self.assertIs(grounding.normalize_manifest_streams(manifest), manifest)

    def test_unknown_stream_name_is_preserved(self):
        manifest = {"views": [{"stream_id": "some_third_cam"}]}
        result = grounding.normalize_manifest_streams(manifest)
        self.assertEqual(result["views"][0]["stream_id"], "some_third_cam")

    def test_view_without_stream_id_is_preserved(self):
        manifest = {"views": [{"image_file": "x.jpg"}]}
        result = grounding.normalize_manifest_streams(manifest)
        self.assertEqual(result["views"][0], {"image_file": "x.jpg"})

    def test_non_dict_and_non_list_shapes_pass_through(self):
        self.assertIsNone(grounding.normalize_manifest_streams(None))
        self.assertEqual(grounding.normalize_manifest_streams({"views": "x"}),
                         {"views": "x"})
        self.assertEqual(grounding.normalize_manifest_streams([]), [])


class ManifestReadCompatTests(unittest.TestCase):
    def test_grounding_manifest_normalizes_on_read(self):
        """盘上是旧格式 ⇒ 读出来必须是规范名（历史目录仍可用）。"""
        with tempfile.TemporaryDirectory() as root:
            original_root = grounding.GROUNDINGS_ROOT
            grounding.GROUNDINGS_ROOT = root
            try:
                grounding_id = "grd-abcdef123456"
                directory = Path(root) / grounding_id
                directory.mkdir(parents=True)
                (directory / "manifest.json").write_text(
                    json.dumps(_legacy_manifest()), encoding="utf-8")
                manifest = grounding.grounding_manifest(grounding_id)
                self.assertEqual([view["stream_id"] for view in manifest["views"]],
                                 ["camera_left", "camera_front", "camera_right"])
                # 只读视图 /run 校验链也要拿到规范名
                ready, path = grounding.ready_grounding(grounding_id)
                self.assertEqual(ready["views"][0]["stream_id"], "camera_left")
                self.assertTrue(path.endswith("manifest.json"))
            finally:
                grounding.GROUNDINGS_ROOT = original_root

    def test_legacy_manifest_still_yields_a_prompt(self):
        prompt = grounding.grounding_prompt(_legacy_manifest())
        for stream in grounding.STREAM_ORDER:
            self.assertIn(f"{stream}: ", prompt)
        self.assertNotIn("front_rgb", prompt)

    def test_missing_manifest_is_still_none(self):
        self.assertIsNone(grounding.grounding_manifest("grd-000000000000"))


class LegacySubmissionCompatTests(unittest.TestCase):
    def _legacy_capture(self):
        capture = _legacy_manifest()
        capture["status"] = "captured"
        for view in capture["views"]:
            view.pop("annotations")
        return capture

    def _legacy_submission(self):
        return {"views": [
            {"stream_id": view["stream_id"], "frame_id": view["frame_id"],
             "width": 1920, "height": 1080,
             "annotations": ([{"target_id": "t1", "type": "point",
                               "role": "interaction_point",
                               "pixel": [10, 20], "coord_1000": [5, 19]}]
                             if view["stream_id"] == "front_rgb" else [])}
            for view in _legacy_manifest()["views"]
        ]}

    def test_legacy_capture_and_payload_are_accepted(self):
        """浏览器缓存里的老 capture 回传旧名 ⇒ 仍能通过校验。"""
        result = grounding.validate_grounding_submission(
            self._legacy_capture(), self._legacy_submission())
        self.assertEqual([view["stream_id"] for view in result["views"]],
                         list(grounding.STREAM_ORDER))

    def test_mixed_legacy_and_canonical_ids_are_accepted(self):
        payload = self._legacy_submission()
        payload["views"][1]["stream_id"] = "camera_front"   # 前端已是新版本
        result = grounding.validate_grounding_submission(
            self._legacy_capture(), payload)
        self.assertEqual([view["stream_id"] for view in result["views"]],
                         list(grounding.STREAM_ORDER))

    def test_duplicate_after_normalization_is_rejected(self):
        """旧名与新名指同一路 ⇒ 归一后重复，必须拒（不能悄悄覆盖）。"""
        payload = self._legacy_submission()
        payload["views"][0]["stream_id"] = "camera_left"     # 旧名 left_wrist_rgb 的规范名
        payload["views"][2]["stream_id"] = "camera_left"     # 又指回左路 ⇒ 重复
        with self.assertRaisesRegex(grounding.GroundingError, "invalid or duplicated"):
            grounding.validate_grounding_submission(
                self._legacy_capture(), payload)

    def test_unknown_stream_id_is_rejected(self):
        payload = self._legacy_submission()
        payload["views"][0]["stream_id"] = "some_third_cam"
        with self.assertRaisesRegex(grounding.GroundingError, "invalid or duplicated"):
            grounding.validate_grounding_submission(
                self._legacy_capture(), payload)


if __name__ == "__main__":
    unittest.main()
