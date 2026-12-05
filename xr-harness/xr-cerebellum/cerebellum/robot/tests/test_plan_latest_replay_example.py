from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "plan_latest_replay.py"
)
SPEC = importlib.util.spec_from_file_location("plan_latest_replay", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class PlanLatestReplayExampleTest(unittest.TestCase):
    def test_extracts_three_views_and_prefers_eight_frame_intervals(self):
        with tempfile.TemporaryDirectory() as value:
            output_dir = Path(value)
            timestamps = (1_000, 1_200, 1_400, 1_600, 1_800)
            records = []
            videos = {}
            for camera in MODULE.CAMERAS:
                stream = bytearray()
                for sample_index, timestamp in enumerate(timestamps):
                    payload = f"{camera}-{sample_index}".encode()
                    records.append(
                        {
                            "sample_index": sample_index,
                            "camera": camera,
                            "timestamp_unix_ms": timestamp,
                            "format": "jpeg",
                            "byte_offset": len(stream),
                            "encoded_size": len(payload),
                        }
                    )
                    stream.extend(payload)
                stream_path = output_dir / f"{camera}.mjpeg"
                stream_path.write_bytes(stream)
                videos[camera] = {"mjpeg_path": str(stream_path)}

            frames_path = output_dir / "frames.jsonl"
            frames_path.write_text(
                "\n".join(json.dumps(record) for record in records) + "\n",
                encoding="utf-8",
            )
            observations = MODULE.extract_observations(
                {
                    "output_dir": str(output_dir),
                    "frames_path": str(frames_path),
                    "videos": videos,
                }
            )

            self.assertEqual(
                [item["frame_index"] for item in observations], [0, 8, 16]
            )
            for ordinal, observation in enumerate(observations):
                for camera, key in (
                    ("camera_front", "face_image"),
                    ("camera_left", "left_image"),
                    ("camera_right", "right_image"),
                ):
                    self.assertEqual(
                        Path(observation[key]).read_bytes(),
                        f"{camera}-{ordinal * 2}".encode(),
                    )

    def test_requires_three_complete_samples(self):
        with self.assertRaisesRegex(RuntimeError, "three are required"):
            MODULE._select_sample_indices({0: 1_000, 1: 1_400})


if __name__ == "__main__":
    unittest.main()
