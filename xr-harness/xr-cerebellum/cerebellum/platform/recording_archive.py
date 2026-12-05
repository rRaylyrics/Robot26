"""Bounded recorder-owned process: source-preserving encoding and archive IO.

No device, model or motion client is imported here. Pixels cross via one reused
shared-memory slot; only compressed derivatives and small commands use the pipe.
"""
from __future__ import annotations

from cpu_accounting import add_cpu_time

import hashlib
import io
import multiprocessing
from multiprocessing import shared_memory
import os
from pathlib import Path
import threading
import time

ARCHIVE_JPEG_QUALITY = 100
MAX_BYTES = 64 * 1024 * 1024


def _inside(root, path):
    result = Path(path).resolve()
    if not result.is_relative_to(root):
        raise ValueError('archive path outside owned package')
    return result


def _worker(pipe, root):
    for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ[key] = '1'
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    import numpy as np
    from PIL import Image
    import lz4.frame
    root = Path(root).resolve()
    pipe.send(('ok', os.getpid(), time.process_time_ns()))
    try:
        while True:
            command, value = pipe.recv()
            if command == 'close':
                pipe.send(('ok', None, time.process_time_ns()))
                return
            try:
                if command in ('encode', 'archive', 'source', 'archive_source', 'preview', 'archive_preview'):
                    name, shape, quality, maximum, paths = value
                    source_only = command in ('source', 'archive_source')
                    preview_only = command in ('preview', 'archive_preview')
                    if paths:
                        paths = tuple(_inside(root, path) for path in paths)
                        if len(paths) != (1 if source_only or preview_only else 2) or len(set(paths)) != len(paths):
                            raise ValueError('invalid archive paths')
                    if (len(shape) != 3 or shape[2] != 3 or any(type(n) is not int or n <= 0 for n in shape)
                            or shape[0] * shape[1] * 3 > MAX_BYTES or not 1 <= quality <= 100 or maximum < 0):
                        raise ValueError('invalid recorder image policy')
                    memory = shared_memory.SharedMemory(name=name)
                    try:
                        array = np.ndarray(shape, dtype=np.uint8, buffer=memory.buf)
                        array.setflags(write=False)
                        # Fast lossless block compression preserves the exact
                        # available RGB pixels without PNG's expensive filtering.
                        # It cannot undo any upstream H.264/JPEG loss.
                        started = time.monotonic()
                        result = {}
                        if not preview_only:
                            source = lz4.frame.compress(array, compression_level=0,
                                content_checksum=True, store_size=True)
                            result.update(source_rgb=source,
                                          source_width=shape[1], source_height=shape[0],
                                          source_sha256=hashlib.sha256(source).hexdigest())
                        if not source_only:
                            if not preview_only:
                                result['pixel_sha256'] = hashlib.sha256(array).hexdigest()
                            result['jpeg'] = _jpeg(Image.fromarray(array), quality, maximum)
                        result['encode_ms'] = (time.monotonic() - started) * 1000
                        if paths:
                            # Keep large compressed images in this process.
                            # A direct archive needs only metadata back, rather
                            # than copying blobs out and back for a later write.
                            started = time.monotonic()
                            if not source_only:
                                result['byte_length'] = paths[0].write_bytes(result.pop('jpeg'))
                            if not preview_only:
                                result['source_byte_length'] = paths[-1].write_bytes(result.pop('source_rgb'))
                            result['write_ms'] = (time.monotonic() - started) * 1000
                        del array
                    finally:
                        memory.close()
                elif command == 'write':
                    path, data = value
                    if len(data) > MAX_BYTES:
                        raise ValueError('archive write exceeds bound')
                    result = _inside(root, path).write_bytes(data)
                else:
                    raise ValueError('unknown archive command')
                pipe.send(('ok', result, time.process_time_ns()))
            except Exception as exc:
                pipe.send(('error', f'{type(exc).__name__}: {exc}', time.process_time_ns()))
    except (EOFError, BrokenPipeError):
        return
    finally:
        pipe.close()


def _jpeg(image, quality, maximum):
    from PIL import Image
    if maximum and max(image.size) > maximum:
        image.thumbnail((maximum, maximum), Image.Resampling.LANCZOS)
    preview = io.BytesIO()
    image.save(preview, format='JPEG', quality=quality)
    return preview.getvalue()


def read_source_rgb(source_path, width, height, file_hash):
    """Read and verify one bounded source frame using its admission digest."""
    if (type(width) is not int or type(height) is not int or width <= 0
            or height <= 0 or width * height * 3 > MAX_BYTES):
        raise ValueError('invalid source image dimensions')
    return _read_lossless_block(source_path, width * height * 3, file_hash)


def _read_lossless_block(source_path, size, file_hash):
    import lz4.frame

    with open(source_path, 'rb') as source:
        encoded = source.read(MAX_BYTES + 65537)
    if len(encoded) > MAX_BYTES + 65536:
        raise ValueError('source image file exceeds bound')
    if hashlib.sha256(encoded).hexdigest() != file_hash:
        raise ValueError('source image checksum mismatch')
    decoder = lz4.frame.LZ4FrameDecompressor()
    raw = decoder.decompress(encoded, max_length=size + 1)
    if len(raw) != size or not decoder.eof or decoder.unused_data:
        raise ValueError('source image size mismatch')
    return raw


_PLANAR_FORMATS = ('yuv420p', 'yuvj420p')
_COLOR_FIELDS = ('colorspace', 'color_range', 'color_primaries', 'color_trc')


def archive_yuv420(frame, path):
    """Keep exact decoded planes while waiting for the next decodable H.264 GOP."""
    import lz4.frame
    import numpy as np

    fmt = getattr(getattr(frame, 'format', None), 'name', None)
    if (fmt not in _PLANAR_FORMATS or frame.width % 2 or frame.height % 2
            or frame.width * frame.height * 3 > MAX_BYTES):
        return None
    visible = [np.ndarray((p.height, p.line_size), dtype=np.uint8, buffer=p)[:, :p.width].tobytes()
               for p in frame.planes]
    data = lz4.frame.compress(b''.join(visible), content_checksum=True, store_size=True)
    path.write_bytes(data)
    return {'source_file': path.name, 'source_format': 'yuv420+lz4',
            'source_width': frame.width, 'source_height': frame.height,
            'source_byte_length': len(data), 'source_file_sha256': hashlib.sha256(data).hexdigest(),
            'source_plane_format': fmt,
            'source_color': {key: int(getattr(frame, key)) for key in _COLOR_FIELDS if hasattr(frame, key)}}


def _read_source_yuv420(path, entry):
    import av
    import numpy as np

    width, height = entry['source_width'], entry['source_height']
    fmt = entry['source_plane_format']
    if (type(width) is not int or type(height) is not int or width < 2 or height < 2
            or width % 2 or height % 2 or width * height * 3 > MAX_BYTES
            or fmt not in _PLANAR_FORMATS):
        raise ValueError('invalid source image dimensions or plane format')
    raw = _read_lossless_block(path, width * height * 3 // 2, entry['source_file_sha256'])
    frame = av.VideoFrame(width, height, fmt)
    for key, value in entry.get('source_color', {}).items():
        if key in _COLOR_FIELDS and hasattr(frame, key):
            setattr(frame, key, int(value))
    offset = 0
    for plane in frame.planes:
        size = plane.width * plane.height
        rows = np.zeros((plane.height, plane.line_size), dtype=np.uint8)
        rows[:, :plane.width] = np.frombuffer(raw, dtype=np.uint8, count=size, offset=offset).reshape(
            plane.height, plane.width)
        plane.update(rows)
        offset += size
    return frame


class _H264Preview:
    """Build JPEGs from a GOP and resume safely after a partial finalization."""

    def __init__(self):
        self.previous = None
        self.history = []
        self.decoder = None

    def _decode(self, path, entry):
        import av
        from observations.h264_source import MAX_ACCESS_UNIT_BYTES, MAX_GOP_BYTES, MAX_GOP_FRAMES

        with path.open('rb') as handle:
            data = handle.read(MAX_GOP_BYTES + 1)
        lengths = entry.get('source_unit_lengths', [len(data)])
        if (not 0 < len(data) <= MAX_GOP_BYTES
                or hashlib.sha256(data).hexdigest() != entry['source_file_sha256']
                or not 0 < len(lengths) <= MAX_GOP_FRAMES
                or any(not isinstance(n, int) or not 0 < n <= MAX_ACCESS_UNIT_BYTES for n in lengths)
                or sum(lengths) != len(data)):
            raise ValueError('encoded source image checksum/size mismatch')
        offset = 0
        frame = None
        sequence = entry['source_sequence'] - len(lengths) + 1
        for size in lengths:
            packet = av.Packet(data[offset:offset + size])
            packet.pts = sequence
            frames = self.decoder.decode(packet)
            if len(frames) != 1 or frames[0].pts != sequence:
                raise ValueError('encoded source image has no matching decoded picture')
            frame = frames[0]
            sequence += 1
            offset += size
        return frame

    def frame(self, path, entry, *, needed):
        from observations.h264_source import MAX_GOP_FRAMES

        epoch = entry['source_stream_epoch']
        sequence = entry['source_sequence']
        if entry['source_gop_start']:
            self.__init__()
        elif self.previous != (epoch, sequence - len(entry.get('source_unit_lengths', [0]))):
            raise ValueError('recorded H264 source has a discontinuous GOP')
        if len(self.history) >= MAX_GOP_FRAMES:
            raise ValueError('recorded H264 source exceeds GOP bound')
        self.previous = (epoch, sequence)
        if self.decoder is None and not needed:
            self.history.append((path, entry))
            return None
        if self.decoder is None:
            import av
            self.decoder = av.CodecContext.create('h264', 'r')
            self.decoder.thread_count = 1
            for previous_path, previous_entry in self.history:
                self._decode(previous_path, previous_entry)
            self.history.clear()
        return self._decode(path, entry)


def prepare_source_previews(package_dir, samples):
    """Derive JPEGs and RGB digests once in the bounded finalization worker."""
    from PIL import Image
    from data_sources import json_store
    root = Path(package_dir).resolve()
    streams = {}
    pending_rows = ((index, row) for index, row in enumerate(samples) if row.get('source_preview_pending'))
    for _, row in sorted(pending_rows, key=lambda pair: pair[1].get('source_record_sequence', pair[0])):
        sample_dir = _inside(root, root / row['path'])
        index = sample_dir / 'sample.json'
        document = json_store.read_dict(index)
        if not document:
            raise ValueError('missing source preview sample metadata')
        policy = document.get('recording_policy') or {}
        changed = False
        for camera in ('front', 'left', 'right'):
            entry = (document.get('images') or {}).get('camera_' + camera) or {}
            pending = bool(entry.get('preview_deferred'))
            source_format = entry.get('source_format')
            if source_format == 'h264-annex-b':
                filename = f'source_camera_{camera}.h264'
                if entry.get('source_file') != filename:
                    raise ValueError('unexpected encoded preview archive')
                if camera not in streams:
                    streams[camera] = _H264Preview()
                frame = streams[camera].frame(_inside(sample_dir, sample_dir / filename),
                                              entry, needed=pending)
                if not pending:
                    continue
                width, height = entry['source_width'], entry['source_height']
                if (frame.width, frame.height) != (width, height) or width * height * 3 > MAX_BYTES:
                    raise ValueError('encoded source image dimensions mismatch')
                from observations.service import _rgb_array
                array = _rgb_array(frame)
                raw = array.tobytes()
                image = Image.fromarray(array)
            else:
                if entry.get('source_file') or entry.get('file'):
                    streams.pop(camera, None)
                if not pending:
                    continue
                if source_format == 'yuv420+lz4':
                    filename = f'source_camera_{camera}.yuv420.lz4'
                    if entry.get('source_file') != filename:
                        raise ValueError('unexpected planar preview archive')
                    from observations.service import _rgb_array
                    array = _rgb_array(_read_source_yuv420(_inside(sample_dir, sample_dir / filename), entry))
                    raw, image = array.tobytes(), Image.fromarray(array)
                else:
                    filename = f'source_camera_{camera}.rgb.lz4'
                    if entry.get('source_file') != filename or source_format != 'rgb8+lz4':
                        raise ValueError('unexpected source preview archive')
                    width, height = entry['source_width'], entry['source_height']
                    raw = read_source_rgb(_inside(sample_dir, sample_dir / filename),
                                          width, height, entry['source_file_sha256'])
                    image = Image.frombytes('RGB', (width, height), raw)
            quality = int(policy.get('jpeg_quality') or ARCHIVE_JPEG_QUALITY)
            maximum = int(policy.get('max_dimension') or 0)
            jpeg = _jpeg(image, quality, maximum)
            name = f'camera_{camera}.jpg'
            target = sample_dir / name
            temporary = _inside(sample_dir, target.with_suffix('.jpg.tmp'))
            temporary.write_bytes(jpeg)
            os.replace(temporary, target)
            entry.update(file=name, byte_length=len(jpeg),
                         source_pixel_sha256=hashlib.sha256(raw).hexdigest())
            entry.pop('preview_deferred')
            changed = True
        if changed:
            json_store.write_json(index, document)


class ArchiveWorker:
    """One serial worker and one reusable pixel slot per active recorder."""
    def __init__(self, root, *, timeout=5):
        self.root = Path(root).resolve()
        self.timeout = timeout
        self.lock = threading.Lock()
        self.memory = None
        self.closed = False
        self.error = ''
        self.jobs = 0
        self.cpu_time_ns = 0
        ctx = multiprocessing.get_context('spawn')
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=_worker, args=(child, str(self.root)),
                                   name='recording-archive', daemon=True)
        self.process.start()
        child.close()
        try:
            self._receive()
        except BaseException:
            self.close()
            raise

    def _receive(self):
        if not self.pipe.poll(self.timeout):
            raise TimeoutError('recording archive worker timed out')
        previous_cpu = self.cpu_time_ns
        status, result, self.cpu_time_ns = self.pipe.recv()
        add_cpu_time("recording", self.cpu_time_ns - previous_cpu)
        if status != 'ok':
            raise RuntimeError(result)
        return result

    def _call(self, command, value):
        if self.closed or self.error or not self.process.is_alive():
            raise RuntimeError(self.error or 'recording archive worker unavailable')
        try:
            self.pipe.send((command, value))
            result = self._receive()
            self.jobs += 1
            return result
        except BaseException as exc:
            self.error = f'{type(exc).__name__}: {exc}'
            raise

    def encode(self, array, policy, *, archive_paths=None, source_only=False, preview_only=False):
        import numpy as np
        if array.dtype != np.uint8 or array.ndim != 3 or array.shape[2] != 3 or not 0 < array.nbytes <= MAX_BYTES:
            raise ValueError('archive requires bounded uint8 RGB pixels')
        with self.lock:
            if self.memory is None or self.memory.size < array.nbytes:
                self._release_memory()
                self.memory = shared_memory.SharedMemory(create=True, size=array.nbytes)
            target = np.ndarray(array.shape, dtype=np.uint8, buffer=self.memory.buf)
            np.copyto(target, array)
            del target
            command = ('archive_source' if archive_paths else 'source') if source_only else (
                'archive' if archive_paths else 'encode')
            if preview_only:
                command = 'archive_preview' if archive_paths else 'preview'
            return self._call(command,
                (self.memory.name, array.shape, int(policy.get('jpeg_quality') or ARCHIVE_JPEG_QUALITY),
                 int(policy.get('max_dimension') or 0), archive_paths))

    def write(self, path, data):
        _inside(self.root, path)
        with self.lock:
            return self._call('write', (str(path), data))

    def status(self):
        return {'mode': 'process_shared_memory', 'pid': self.process.pid,
                'alive': self.process.is_alive(), 'closed': self.closed,
                'error': self.error, 'jobs': self.jobs,
                'shared_memory_bytes': self.memory.size if self.memory else 0}

    def _release_memory(self):
        if self.memory is not None:
            self.memory.close()
            self.memory.unlink()
            self.memory = None

    def close(self):
        if self.closed:
            return
        self.closed = True
        # finish calls close only after the capture thread has stopped. A failed
        # child is terminated before releasing memory that it may still read.
        if self.process.is_alive() and not self.error:
            try:
                self.pipe.send(('close', None))
                self._receive()
            except Exception as exc:
                self.error = str(exc)
        self.process.join(timeout=1)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(timeout=2)
        if self.process.is_alive():
            raise RuntimeError('recording archive worker did not exit')
        self.pipe.close()
        self._release_memory()
