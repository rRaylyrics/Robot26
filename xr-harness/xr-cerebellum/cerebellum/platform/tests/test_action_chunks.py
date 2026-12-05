"""Action-chunk contract: validation, hashing, diff and short-term storage.

The validation rules mirror ``bridge._actions`` exactly (non-empty, each row
exactly 14 finite floats).  Both layers must produce the same sentence for the
same bad input, otherwise an Agent that hits one and then the other sees two
different explanations of one mistake.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))

import action_chunks  # noqa: E402


def _row(value=0.0):
    return [value] * action_chunks.ACTION_DIMENSIONS


class ActionChunkValidationTests(unittest.TestCase):
    def test_accepts_a_well_formed_chunk(self):
        rows = action_chunks.validate_action_chunks([[0, 1, 2] + [0] * 11])
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 14)
        self.assertTrue(all(isinstance(value, float) for value in rows[0]))

    def test_rejects_empty_and_non_lists(self):
        for value in ([], None, "nope", {}):
            with self.assertRaises(ValueError):
                action_chunks.validate_action_chunks(value)

    def test_rejects_wrong_arity(self):
        with self.assertRaises(ValueError) as caught:
            action_chunks.validate_action_chunks([_row()[:-1]])
        self.assertIn("exactly 14", str(caught.exception))

    def test_rejects_non_numeric_and_non_finite(self):
        with self.assertRaises(ValueError):
            action_chunks.validate_action_chunks([["x"] * 14])
        for bad in (float("inf"), float("-inf"), float("nan")):
            row = _row()
            row[3] = bad
            with self.assertRaises(ValueError) as caught:
                action_chunks.validate_action_chunks([row])
            self.assertIn("non-finite", str(caught.exception))

    def test_matches_robot_bridge_wording(self):
        """The robot side's frozen message must not drift from this module."""
        robot_src = (PLATFORM.parent / "robot" / "src" /
                     "cerebellum_robot" / "bridge.py")
        if not robot_src.is_file():  # pragma: no cover - robotless image
            self.skipTest("robot package not present")
        text = robot_src.read_text(encoding="utf-8")
        self.assertIn("must contain exactly 14 values", text)


class ActionChunkHashAndDiffTests(unittest.TestCase):
    def test_hash_is_stable_and_content_sensitive(self):
        first = action_chunks.chunks_sha256([_row(1.0)])
        self.assertEqual(first, action_chunks.chunks_sha256([[1.0] * 14]))
        self.assertNotEqual(first, action_chunks.chunks_sha256([_row(1.5)]))

    def test_diff_reports_edited_rows(self):
        original = [_row(0.0), _row(0.1), _row(0.2)]
        edited = [_row(0.0), _row(0.5), _row(0.2)]
        report = action_chunks.diff(original, edited)
        self.assertTrue(report["edited"])
        self.assertEqual(report["changed_rows"], 1)
        self.assertEqual(report["changed_indices"], [1])
        self.assertAlmostEqual(report["max_abs_delta"], 0.4, places=6)
        self.assertEqual(report["original_count"], 3)
        self.assertEqual(report["action_count"], 3)

    def test_diff_reports_length_changes(self):
        report = action_chunks.diff([_row()], [_row(), _row()])
        self.assertTrue(report["edited"])
        self.assertEqual(report["changed_rows"], 0)
        self.assertEqual(report["action_count"], 2)

    def test_identical_chunks_are_not_edited(self):
        rows = [_row(0.3), _row(0.4)]
        report = action_chunks.diff(rows, list(rows))
        self.assertFalse(report["edited"])
        self.assertEqual(report["original_sha256"], report["chunks_sha256"])


class ActionChunkStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="action-chunks-")
        self._patch = mock.patch.object(
            action_chunks, "CHUNKS_ROOT", self._tmp.name)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def _record(self):
        return {"action_id": action_chunks.new_action_id(),
                "outputs": {"actions": [_row(0.1)]}}

    def test_save_and_load_roundtrip(self):
        record = self._record()
        self.assertEqual(action_chunks.save(record), record["action_id"])
        loaded = action_chunks.load(record["action_id"])
        self.assertIsNotNone(loaded)
        self.assertGreater(loaded["expires_at_unix_ms"],
                           loaded["stored_at_unix_ms"])

    def test_rejects_bad_ids(self):
        for value in ("act-xyz", "", None, "act-" + "f" * 31):
            self.assertFalse(action_chunks.valid_action_id(value))
            self.assertIsNone(action_chunks.load(value))

    def test_expired_records_are_pruned_on_read(self):
        record = self._record()
        action_chunks.save(record)
        path = Path(self._tmp.name) / f"{record['action_id']}.json"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace('"expires_at_unix_ms": ', '"expires_at_unix_ms": 1, "x": '),
                        encoding="utf-8")
        self.assertIsNone(action_chunks.load(record["action_id"]))
        self.assertFalse(path.exists())

    def test_sweep_removes_only_expired(self):
        fresh = self._record()
        stale = self._record()
        action_chunks.save(fresh)
        action_chunks.save(stale)
        stale_path = Path(self._tmp.name) / f"{stale['action_id']}.json"
        stale_path.write_text(
            '{"action_id": "%s", "expires_at_unix_ms": 1}' % stale["action_id"],
            encoding="utf-8")
        self.assertEqual(action_chunks.sweep(), 1)
        self.assertIsNotNone(action_chunks.load(fresh["action_id"]))

    def test_prune_removes_artifact_directory(self):
        record = self._record()
        action_chunks.save(record)
        directory = Path(action_chunks.artifact_dir(record["action_id"]))
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "camera_front.jpg").write_bytes(b"jpeg")
        action_chunks.prune(record["action_id"])
        self.assertFalse(directory.exists())
        self.assertIsNone(action_chunks.load(record["action_id"]))

    def test_ttl_floor_and_env_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_ACTION_CHUNK_TTL_S", None)
            self.assertEqual(action_chunks.chunk_ttl_s(),
                             action_chunks.DEFAULT_TTL_S)
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_ACTION_CHUNK_TTL_S": "5"}):
            self.assertEqual(action_chunks.chunk_ttl_s(), 60.0)
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_ACTION_CHUNK_TTL_S": "120"}):
            self.assertEqual(action_chunks.chunk_ttl_s(), 120.0)
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_ACTION_CHUNK_TTL_S": "abc"}):
            self.assertEqual(action_chunks.chunk_ttl_s(),
                             action_chunks.DEFAULT_TTL_S)


if __name__ == "__main__":
    unittest.main()
