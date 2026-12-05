"""Unit tests for the motion_loop SAM3 grounding helpers (three-camera views).

Run:  python3 -m unittest tests.test_grounding -v   (from cerebellum/platform/)

The cycle-level wiring needs the vendor cerebellum_robot layout; the pure helpers
(box picking, dir pruning, per-view detection, annotation, JSON sidecar, error
containment) do not.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import motion_loop  # noqa: E402

try:
    from PIL import Image
except ImportError:  # annotation tests skip on hosts without Pillow
    Image = None


def _fake_bridge(results_by_image=None, raises=None):
    """results_by_image: {substr-of-image-path: sam3 result dict}."""

    class _FakeBridge:
        def __init__(self):
            self.calls = []

        def sam3_detect(self, image_path, prompt, threshold):
            self.calls.append((image_path, prompt, threshold))
            if raises is not None:
                raise raises
            for key, result in (results_by_image or {}).items():
                if key in image_path:
                    return result
            return {"count": 0, "boxes": [], "scores": []}

    return _FakeBridge()


def _make_jpeg(path: Path, size=(64, 48)) -> str:
    if Image is None:
        raise unittest.SkipTest("Pillow unavailable")
    image = Image.new("RGB", size, (24, 48, 96))
    image.save(path, "JPEG")
    return str(path)


class PickTopBoxTests(unittest.TestCase):
    def test_highest_score_wins(self):
        result = {
            "boxes": [[0, 0, 10, 10], [20, 20, 40, 40], [5, 5, 6, 6]],
            "scores": [0.4, 0.9, 0.55],
        }
        box, score = motion_loop._pick_top_box(result)
        self.assertEqual(box, [20.0, 20.0, 40.0, 40.0])
        self.assertAlmostEqual(score, 0.9)

    def test_no_boxes(self):
        box, score = motion_loop._pick_top_box({"boxes": [], "scores": []})
        self.assertIsNone(box)
        self.assertIsNone(score)

    def test_boxes_without_scores_falls_back_to_first(self):
        box, score = motion_loop._pick_top_box({"boxes": [[1, 2, 3, 4]]})
        self.assertEqual(box, [1.0, 2.0, 3.0, 4.0])
        self.assertIsNone(score)


class RunGroundingTests(unittest.TestCase):
    def _observation(self, root: Path | None = None):
        if root is None:
            return {
                "rgb_paths": {
                    camera: f"/tmp/fake/{camera}.jpg"
                    for camera in motion_loop.GROUNDING_CAMERAS
                }
            }
        return {
            "rgb_paths": {
                camera: _make_jpeg(root / f"{camera}.jpg")
                for camera in motion_loop.GROUNDING_CAMERAS
            }
        }

    def test_all_views_grounded_concurrently(self):
        if Image is None:
            self.skipTest("Pillow unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            observation = self._observation(root)
            bridge = _fake_bridge(
                {
                    "camera_front": {
                        "count": 2,
                        "boxes": [[4, 4, 20, 20], [1, 1, 3, 3]],
                        "scores": [0.91, 0.3],
                        "image_size": [64, 48],
                        "inference_ms": 87,
                    },
                    "camera_left": {
                        "count": 1,
                        "boxes": [[2, 2, 8, 8]],
                        "scores": [0.77],
                        "image_size": [64, 48],
                        "inference_ms": 65,
                    },
                    # camera_right: no match -> default empty result
                }
            )
            payload = motion_loop._run_grounding(
                bridge, observation, "red cup", 0.5, root, 3
            )
            self.assertEqual(payload["prompt"], "red cup")
            views = payload["views"]
            self.assertEqual(set(views), set(motion_loop.GROUNDING_CAMERAS))
            front = views["camera_front"]
            self.assertTrue(front["found"])
            self.assertEqual(front["count"], 2)
            self.assertEqual(front["box"], [4.0, 4.0, 20.0, 20.0])
            self.assertAlmostEqual(front["score"], 0.91)
            self.assertEqual(front["image_size"], [64, 48])
            self.assertTrue(front["annotated"].startswith("grounding-front-0003-"))
            self.assertTrue((root / front["annotated"]).is_file())
            left = views["camera_left"]
            self.assertTrue(left["found"])
            self.assertTrue((root / left["annotated"]).is_file())
            right = views["camera_right"]
            self.assertFalse(right["found"])
            self.assertEqual(right["count"], 0)
            self.assertEqual(right["annotated"], "")
            # every view went to SAM3 with prompt + threshold verbatim
            self.assertEqual(len(bridge.calls), 3)
            self.assertTrue(all(c[1:] == ("red cup", 0.5) for c in bridge.calls))
            # latest.json carries the per-view structure
            latest = json.loads((root / "latest.json").read_text())
            self.assertEqual(latest["cycle"], 3)
            self.assertEqual(latest["prompt"], "red cup")
            self.assertTrue(latest["views"]["camera_front"]["found"])
            self.assertFalse(latest["views"]["camera_right"]["found"])

    def test_missing_view_is_contained_per_camera(self):
        observation = {"rgb_paths": {"camera_front": "/tmp/fake/camera_front.jpg"}}
        bridge = _fake_bridge(
            {
                "camera_front": {
                    "count": 1,
                    "boxes": [[0, 0, 5, 5]],
                    "scores": [0.6],
                }
            }
        )
        payload = motion_loop._run_grounding(bridge, observation, "cup", 0.5, None, 1)
        views = payload["views"]
        self.assertTrue(views["camera_front"]["found"])
        self.assertFalse(views["camera_left"]["found"])
        self.assertIn("camera_left", views["camera_left"]["error"])

    def test_bridge_error_is_contained_per_view(self):
        bridge = _fake_bridge(raises=ConnectionError("refused"))
        payload = motion_loop._run_grounding(bridge, self._observation(), "cup", 0.5, None, 1)
        for camera in motion_loop.GROUNDING_CAMERAS:
            view = payload["views"][camera]
            self.assertFalse(view["found"])
            self.assertIn("ConnectionError", view["error"])

    def test_prune_caps_annotated_frames(self):
        if Image is None:
            self.skipTest("Pillow unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(motion_loop.MAX_GROUNDING_IMAGES + 5):
                (root / f"grounding-front-{i:04d}-0.jpg").write_bytes(b"x")
            motion_loop._prune_grounding_dir(root)
            remaining = sorted(root.glob("grounding-*.jpg"))
            self.assertEqual(len(remaining), motion_loop.MAX_GROUNDING_IMAGES)
            # oldest names dropped
            self.assertEqual(remaining[0].name, "grounding-front-0005-0.jpg")


if __name__ == "__main__":
    unittest.main()
