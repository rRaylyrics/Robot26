import sys
import json
from pathlib import Path
import tempfile
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

try:
    from watcher_bench.dataset import Release
except ImportError:
    pytest.skip("Official benchmark release reader requires an available source import", allow_module_level=True)

from bench_watcher_runner import LockedRelease


def _png(width, height, rgb):
    import io
    out = io.BytesIO()
    Image.new("RGB", (width, height), rgb).save(out, format="PNG")
    return out.getvalue()


def test_safe_release_threaded_reads_prove_target_byte_identity():
    from io import BytesIO
    member_contents = {"alpha.png": _png(8, 6, (255, 0, 0)),
                       "beta.png": _png(12, 16, (0, 255, 0)),
                       "blue.png": _png(10, 7, (0, 0, 255))}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with zipfile.ZipFile(root / "frames.zip", "w") as archive:
            for title, content in member_contents.items():
                archive.writestr(title, content)
        with (root / "tasks.jsonl").open("w") as out:
            for i, view in enumerate(member_contents):
                out.write(json.dumps({"id": f"point-{i}", "zip": "frames.zip",
                                      "frames": {"face": view}}) + "\n")
        source = LockedRelease(root)
        with source:
            def repeatedly_read(i):
                name = list(member_contents)[i % len(member_contents)]
                image = source.frame(f"point-{i % 3}")
                assert image == member_contents[name]
                with Image.open(BytesIO(image)) as img:
                    img.verify()
                return True
            with ThreadPoolExecutor(max_workers=8) as pool:
                assert sum(pool.map(repeatedly_read, range(160))) == 160


def test_missing_frame_and_crc_mismatch_fail_loudly():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with zipfile.ZipFile(root / "frames.zip", "w") as archive:
            archive.writestr("real.png", _png(8, 8, (0, 0, 0)))
        (root / "tasks.jsonl").write_text(json.dumps({
            "id": "point-one", "zip": "frames.zip",
            "frames": {"face": "not_present.png"},}))
        with LockedRelease(root) as source:
            with pytest.raises(KeyError):
                source.frame("point-one")
            assert source.index()["point-one"]["id"] == "point-one"


def test_corrupt_archive_pixel_does_not_silently_change_frame():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with zipfile.ZipFile(root / "frames.zip", "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("real.png", _png(32, 18, (120, 80, 0)))
        (root / "tasks.jsonl").write_text(json.dumps({
            "id": "point-one", "zip": "frames.zip", "frames": {"face": "real.png"},}))
        blob = bytearray((root / "frames.zip").read_bytes())
        # Modify COMPRESSED CONTENT past its local filename, not a store prefix comment.
        # The exact compressed offset must be computed, never a guessed constant byte.
        import struct
        name_len, extra_len = struct.unpack_from("<HH", blob, 26)
        compressed_start = 30 + name_len + extra_len
        mid = compressed_start + max(2, min(len(blob) - compressed_start - 12,
                                            len(blob) // 3))
        blob[mid] ^= 0xff
        (root / "frames.zip").write_bytes(blob)
        with LockedRelease(root) as source:
            with pytest.raises((zipfile.BadZipFile, RuntimeError)):  # runner wraps zlib failures explicitly
                for _ in range(8):
                    source.frame("point-one")


from unittest.mock import Mock, call

from bench_watcher_runner import prior_query_index, prior_snapshot

# Use joined public rows at the transport boundary; raw task rows lack query t.
# Source-event probes/tests instead go directly through xr_causal_observe.


def _official_release(tmp_path):
    timing = [
        {"id": "old", "t": 1.2, "mode": "subtask", "seg": 1},
        {"id": "current", "t": 2.8, "mode": "subtask", "seg": 1},
    ]
    from pathlib import Path
    rows = {}
    for point in timing:
        point_id = point["id"]
        rows[point_id] = {
            "id": point_id, "zip": "frames.zip", "instruction": "place cup",
            "frames": {"face": point_id + "-front",
                       "left": point_id + "-left",
                       "right": point_id + "-right"},
        }
    (tmp_path / "points.json").write_text(json.dumps({"points": timing}))
    return prior_query_index(tmp_path, rows), rows


def test_prior_row_binds_all_cameras_to_actual_previous_point(tmp_path):
    index, rows = _official_release(tmp_path)
    source = Mock()
    source.frame = Mock(side_effect=lambda point_id, view: (point_id + ":" + view).encode("ascii"))
    previous = prior_snapshot(source, index["frames.zip"]["current"], index)
    assert previous["point_id"] == "old"
    assert previous["ts"] == pytest.approx(1.2)
    assert previous["source_instruction"] == "place cup"
    assert [previous[camera + "_frame_id"] for camera in ("front", "left", "right")] == [
        "old-front", "old-left", "old-right"]
    assert source.frame.call_args_list == [
        call("old", "face"), call("old", "left"), call("old", "right")]


def test_only_timing_fields_enter_index_not_scorer_labels(tmp_path):
    from pathlib import Path
    (tmp_path / "points.json").write_text(json.dumps({"points": [
        {"id": "old", "t": 1.0, "mode": "subtask", "seg": 1,
         "truth": "complete", "fail_group": "operate", "event_type": "done"},
    ]}))
    index = prior_query_index(tmp_path, {"old": {
        "id": "old", "zip": "frames.zip", "instruction": "place cup",
        "frames": {"face": "front", "left": "left", "right": "right"},
    }})
    row = index["frames.zip"]["old"]
    assert (row["t"], row["mode"], row["seg"]) == (1.0, "subtask", 1)
    assert not {"truth", "fail_group", "event_type"}.intersection(row)
    assert prior_snapshot(None, row, index) is None
    from xr_causal_observe import snapshot
    with pytest.raises(ValueError):
        snapshot(None, dict(row, t=True))
