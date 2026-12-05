from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from PIL import Image

from robot_toolset_mcp.plan import PlanError, WallxPlanClient


class _Response:
    def __init__(self, value: dict, request_id: str = "upstream-1"):
        self.payload = json.dumps(value).encode("utf-8")
        self.headers = {"X-Request-ID": request_id}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class WallxPlanClientTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name).resolve()
        self.images: dict[str, Path] = {}
        for name, color in (
            ("face", (255, 0, 0)),
            ("left", (0, 255, 0)),
            ("right", (0, 0, 255)),
        ):
            path = self.root / f"{name}.png"
            Image.new("RGB", (8, 6), color).save(path)
            self.images[name] = path
        self.client = WallxPlanClient(
            base_url="http://wallx.test:1144",
            api_key="private-key",
            model="example-wallx-vlm",
            timeout_s=3,
            allowed_image_roots=[self.root],
        )

    def _observation(self, frame_index: int = 100) -> dict:
        return {
            "frame_index": frame_index,
            "face_image": str(self.images["face"]),
            "left_image": str(self.images["left"]),
            "right_image": str(self.images["right"]),
        }

    def test_builds_multipart_and_normalizes_response(self):
        upstream = {
            "model": "example-wallx-vlm",
            "prediction": "当前接近杯子，然后抓取杯子。",
            "latency_seconds": 3.02,
        }
        with mock.patch(
            "urllib.request.urlopen", return_value=_Response(upstream)
        ) as urlopen:
            result = self.client.infer(
                task="拿起蓝色杯子",
                observations=[self._observation()],
                language="zh",
                predict_time=True,
            )

        request = urlopen.call_args.args[0]
        body = request.data
        self.assertEqual(request.full_url, "http://wallx.test:1144/v1/infer")
        self.assertEqual(request.get_header("Authorization"), "Bearer private-key")
        self.assertIn(b'name="task"', body)
        self.assertIn("拿起蓝色杯子".encode("utf-8"), body)
        self.assertEqual(body.count(b'name="face"'), 1)
        self.assertEqual(body.count(b'name="left"'), 1)
        self.assertEqual(body.count(b'name="right"'), 1)
        self.assertEqual(result["prediction"], upstream["prediction"])
        self.assertEqual(result["time_nodes"], 1)
        self.assertEqual(result["upstream_request_id"], "upstream-1")
        self.assertNotIn("instruction_for_model", result)

    def test_three_frames_warn_when_not_eight_frames_apart(self):
        observations = [
            self._observation(84),
            self._observation(93),
            self._observation(100),
        ]
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_Response({"prediction": "prediction"}),
        ):
            result = self.client.infer(task="task", observations=observations)
        self.assertEqual(result["frame_indices"], [84, 93, 100])
        self.assertEqual(len(result["warnings"]), 1)

    def test_rejects_two_time_points_before_reading_images(self):
        with self.assertRaisesRegex(
            PlanError, "observations must contain exactly 1 or 3"
        ):
            self.client.infer(
                task="task",
                observations=[self._observation(1), self._observation(2)],
            )

    def test_rejects_inconsistent_views(self):
        observations = [self._observation(1), self._observation(9), self._observation(17)]
        del observations[1]["left_image"]
        with self.assertRaisesRegex(PlanError, "left_image must be present"):
            self.client.infer(task="task", observations=observations)

    def test_rejects_allowlist_escape(self):
        outside = Path(self.tempdir.name).parent / "outside-plan-image.png"
        Image.new("RGB", (2, 2)).save(outside)
        self.addCleanup(outside.unlink, missing_ok=True)
        observation = self._observation()
        observation["face_image"] = str(outside)
        with self.assertRaisesRegex(PlanError, "outside the configured image roots"):
            self.client.infer(task="task", observations=[observation])

    def test_maps_auth_error_without_returning_server_body(self):
        error = urllib.error.HTTPError(
            "http://wallx.test:1144/v1/infer",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b"secret traceback"),
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(PlanError, "UPSTREAM_AUTH_FAILED") as raised:
                self.client.infer(task="task", observations=[self._observation()])
        self.assertNotIn("secret traceback", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
