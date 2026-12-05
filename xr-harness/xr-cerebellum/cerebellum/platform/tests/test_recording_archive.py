import hashlib
import io
import json
import os

import numpy as np
from PIL import Image
import pytest

from recording_archive import ArchiveWorker, prepare_source_previews


@pytest.mark.parametrize("policy, expected_size", [
    ({"max_dimension": 16, "jpeg_quality": 82}, (16, 8)),
    ({"max_dimension": 0, "jpeg_quality": 100}, (48, 24)),
])
def test_source_only_collection_retains_exact_pixels_and_defers_preview(tmp_path, policy, expected_size):
    pixels = np.random.default_rng(42).integers(0, 256, (24, 48, 3), dtype=np.uint8)
    sample = tmp_path / "frames" / "sample-1000-000001"
    sample.mkdir(parents=True)
    source = sample / "source_camera_front.rgb.lz4"
    worker = ArchiveWorker(tmp_path)
    try:
        encoded = worker.encode(pixels, policy, archive_paths=(str(source),), source_only=True)
    finally:
        worker.close()
    assert "jpeg" not in encoded and "pixel_sha256" not in encoded
    jpeg = sample / "camera_front.jpg"
    assert not jpeg.exists()
    index = sample / "sample.json"
    index.write_text(json.dumps({"recording_policy": policy, "images": {
        "camera_front": {"source_file": source.name, "source_format": "rgb8+lz4",
                         "source_width": 48, "source_height": 24,
                         "source_file_sha256": encoded["source_sha256"],
                         "source_timestamp_unix_ns": 1000000000, "preview_deferred": True}}}))
    rows = [{"path": str(sample.relative_to(tmp_path)), "source_preview_pending": True}]
    prepare_source_previews(tmp_path, rows)
    with Image.open(jpeg) as image:
        assert image.size == expected_size
        if policy["jpeg_quality"] == 100:
            assert all(set(table) == {1} for table in image.quantization.values())
    info = json.loads(index.read_text())["images"]["camera_front"]
    assert info["source_pixel_sha256"] == hashlib.sha256(pixels).hexdigest()
    assert info["source_timestamp_unix_ns"] == 1000000000
    assert info["file"] == jpeg.name and "preview_deferred" not in info
    inode = jpeg.stat().st_ino
    prepare_source_previews(tmp_path, rows)
    assert jpeg.stat().st_ino == inode


def test_worker_preserves_available_pixels_and_separates_preview_policy(tmp_path):
    pixels = np.random.default_rng(123).integers(0,256,(36,64,3),dtype=np.uint8)
    pixels.setflags(write=False)
    digest = hashlib.sha256(pixels).hexdigest()
    worker = ArchiveWorker(tmp_path)
    try:
        assert worker.process.pid != os.getpid()
        encoded = worker.encode(pixels, {'max_dimension':16, 'jpeg_quality':75})
        import lz4.frame
        restored = lz4.frame.decompress(encoded['source_rgb'])
        np.testing.assert_array_equal(np.frombuffer(restored, dtype=np.uint8).reshape(pixels.shape), pixels)
        with Image.open(io.BytesIO(encoded['jpeg'])) as image:
            assert max(image.size) <= 16
        assert encoded['pixel_sha256'] == digest == hashlib.sha256(pixels).hexdigest()
        assert encoded['source_sha256'] == hashlib.sha256(encoded['source_rgb']).hexdigest()
        slot = worker.memory.name
        worker.encode(pixels, {'max_dimension':0, 'jpeg_quality':95})
        assert worker.memory.name == slot
        path = tmp_path/'sample.png'
        worker.write(path, encoded['source_rgb'])
        assert path.read_bytes() == encoded['source_rgb']
        metadata = worker.encode(pixels, {'max_dimension':16, 'jpeg_quality':75},
                                 archive_paths=(str(tmp_path/'preview.jpg'), str(tmp_path/'source.rgb.lz4')))
        assert 'jpeg' not in metadata and 'source_rgb' not in metadata
        assert (tmp_path/'source.rgb.lz4').read_bytes() == encoded['source_rgb']
        assert (tmp_path/'preview.jpg').read_bytes() == encoded['jpeg']
        assert metadata['byte_length'] == len(encoded['jpeg'])
        with pytest.raises(ValueError, match='outside owned'):
            worker.write(tmp_path.parent/'foreign.png', b'x')
    finally:
        worker.close()
    assert not worker.process.is_alive() and worker.memory is None
    worker.close()


def test_failed_process_cannot_silently_fall_back_to_main_process(tmp_path):
    worker = ArchiveWorker(tmp_path)
    worker.process.terminate()
    worker.process.join(2)
    try:
        with pytest.raises(RuntimeError, match='unavailable'):
            worker.encode(np.zeros((8,8,3),dtype=np.uint8), {})
    finally:
        worker.close()
    assert worker.memory is None


def test_h264_preview_recovers_committed_gop_prefix_and_ignores_ready_frames(tmp_path):
    from queue import Queue
    from types import SimpleNamespace

    import av
    from observations.h264_source import DecoderQueueTap

    encoder = av.CodecContext.create('libx264', 'w')
    encoder.width = 48
    encoder.height = 24
    encoder.pix_fmt = 'yuv420p'
    from fractions import Fraction
    encoder.time_base = Fraction(1, 30)
    encoder.options = {'tune': 'zerolatency', 'x264-params': 'repeat-headers=1:keyint=30'}
    queue = Queue()
    tap = DecoderQueueTap(queue)
    codec = SimpleNamespace(mimeType='video/H264')
    packets = []
    for sequence in range(1, 4):
        pixels = np.full((24, 48, 3), 30 * sequence, dtype=np.uint8)
        frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
        frame.pts = sequence
        packet, = encoder.encode(frame)
        item = (codec, SimpleNamespace(data=bytes(packet), timestamp=sequence))
        tap.put(item)
        assert tap.get() is item
        packets.append(tap.take(sequence))
    assert packets[0].independent and not packets[1].independent
    assert packets[2].previous is packets[1]

    def create(units, *, pending):
        first, last = units[0], units[-1]
        directory = tmp_path / 'frames' / f'sample-1000-{last.sequence:06d}'
        directory.mkdir(parents=True)
        path = directory / 'source_camera_front.h264'
        data = b''.join(unit.data for unit in units)
        path.write_bytes(data)
        index = directory / 'sample.json'
        entry = {'source_file': path.name, 'source_format': 'h264-annex-b',
                 'source_width': 48, 'source_height': 24,
                 'source_file_sha256': hashlib.sha256(data).hexdigest(),
                 'source_sequence': last.sequence, 'source_stream_epoch': 'a',
                 'source_gop_start': first.independent, 'preview_deferred': pending,
                 'source_timestamp_unix_ns': 1_000_000_000 + last.sequence}
        if len(units) > 1:
            entry['source_unit_lengths'] = [len(unit.data) for unit in units]
        index.write_text(json.dumps({'images': {'camera_front': entry}}))
        return {'path': str(directory.relative_to(tmp_path)), 'source_preview_pending': True}, index

    first, _ = create(packets[:1], pending=False)
    later, target = create(packets[1:], pending=True)
    prepare_source_previews(tmp_path, [first, later])
    entry = json.loads(target.read_text())['images']['camera_front']
    assert entry['source_timestamp_unix_ns'] == 1_000_000_003
    jpeg = target.parent / entry['file']
    with Image.open(jpeg) as image:
        assert image.size == (48, 24) and 85 <= image.getpixel((1, 1))[0] <= 95
    inode = jpeg.stat().st_ino
    # A bag-only repeat must not even open access units with existing JPEGs.
    (tmp_path / first['path'] / 'source_camera_front.h264').unlink()
    prepare_source_previews(tmp_path, [first, later])
    assert jpeg.stat().st_ino == inode


def test_planar_startup_fallback_preserves_visible_pixels(tmp_path):
    import av
    from recording_archive import archive_yuv420, _read_source_yuv420
    from observations.service import _rgb_array

    rgb = np.random.default_rng(42).integers(0, 256, (30, 50, 3), dtype=np.uint8)
    frame = av.VideoFrame.from_ndarray(rgb, format='rgb24').reformat(format='yuv420p')
    frame.color_range = 1
    frame.colorspace = 1
    path = tmp_path / 'source_camera_front.yuv420.lz4'
    entry = archive_yuv420(frame, path)
    restored = _read_source_yuv420(path, entry)
    assert restored.color_range == frame.color_range and restored.colorspace == frame.colorspace
    np.testing.assert_array_equal(_rgb_array(restored), _rgb_array(frame))
