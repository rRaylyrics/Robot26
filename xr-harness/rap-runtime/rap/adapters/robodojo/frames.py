"""Bounded shared raw-frame ring. Only the Isaac owner publishes; readers copy.

POSIX byte-range locks protect copies, never encoding or socket I/O. A busy
slot is skipped instead of stalling physics. Sequence gaps are visible to video.
"""
import fcntl
import json
import mmap
import pickle
import struct


SLOTS = 8
SLOT_BYTES = 16 * 1024 * 1024
SIZE = SLOTS * SLOT_BYTES
HEADER = struct.Struct("QQ")
HEALTH_BYTES = 4096


class Frames:
    def __init__(self, fd):
        self.fd = fd
        self.memory = mmap.mmap(fd, SIZE)
        self.sequence = self.latest()

    def latest(self):
        return max(HEADER.unpack_from(self.memory, i * SLOT_BYTES)[0] for i in range(SLOTS))

    def publish(self, snapshot):
        # Isaac supplies strided RGB views of RGBA buffers. Store each color
        # plane once so a WHEP reader copies only its camera, without depth.
        import numpy as np
        planes = {}
        chunks = []
        size = 0
        for camera, rgb in snapshot.get("rgb", {}).items():
            if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3:
                raise ValueError("expected RGB8 camera pixels")
            data = memoryview(np.ascontiguousarray(rgb)).cast("B")
            planes[camera] = (size, rgb.shape[0], rgb.shape[1])
            chunks.append(data)
            size += len(data)
        metadata = pickle.dumps(dict(snapshot, rgb={}) if planes else snapshot, protocol=5)
        chunks.append(metadata)
        size += len(metadata)
        if size > SLOT_BYTES - HEADER.size - HEALTH_BYTES:
            raise ValueError("raw snapshot exceeds 16 MiB")
        env = snapshot.get('env') or {}
        health = json.dumps({'ready': env.get('ready') is True,
            'error': str(env.get('error') or '')[:256], 'episode_id': str(env.get('episode_id') or '')[:128],
            'camera_error': str(snapshot.get('camera_error') or '')[:256],
            **{key: env.get(key) for key in ('physics_steps', 'physics_dt_s', 'decimation', 'simulation_time_s')},
            'timestamp_unix_ns': str(snapshot.get('timestamp_unix_ns', 0)),
            'rgb_planes': planes, 'metadata_size': len(metadata)},
            ensure_ascii=False, separators=(',', ':')).encode()
        if len(health) > HEALTH_BYTES - 4:
            raise ValueError('capture health metadata exceeds cache budget')
        self.sequence += 1
        offset = (self.sequence % SLOTS) * SLOT_BYTES
        try:
            fcntl.lockf(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
        except BlockingIOError:
            return False
        try:
            self.memory[offset:offset + HEADER.size] = HEADER.pack(0, 0)
            start = offset + HEADER.size
            self.memory[start:start+4] = struct.pack('I',len(health))
            self.memory[start+4:start+4+len(health)] = health
            start += HEALTH_BYTES
            for data in chunks:
                self.memory[start:start + len(data)] = data
                start += len(data)
            self.memory[offset:offset + HEADER.size] = HEADER.pack(self.sequence, size)
        finally:
            fcntl.lockf(self.fd, fcntl.LOCK_UN, 1, offset)
        return True

    def _header(self, offset):
        start = offset + HEADER.size
        size = struct.unpack_from('I', self.memory, start)[0]
        if not 0 < size <= HEALTH_BYTES - 4:
            raise ValueError('invalid capture health metadata')
        return json.loads(self.memory[start+4:start+4+size])

    def read(self, sequence=None, *, camera=None):
        sequence = self.latest() if sequence is None else sequence
        if not sequence:
            raise RuntimeError("waiting for simulator capture")
        offset = (sequence % SLOTS) * SLOT_BYTES
        fcntl.lockf(self.fd, fcntl.LOCK_SH, 1, offset)
        try:
            actual, size = HEADER.unpack_from(self.memory, offset)
            if actual != sequence:
                raise LookupError("capture overwritten")
            start = offset + HEADER.size + HEALTH_BYTES
            header = self._header(offset)
            planes = header['rgb_planes']
            def pixels(name):
                pos, height, width = planes[name]
                pos += start
                return self.memory[pos:pos + height * width * 3], height, width
            if camera is not None:
                if not header['ready'] or header['camera_error'] or camera not in planes:
                    raise RuntimeError('preview capture unavailable')
                return int(header['timestamp_unix_ns']), pixels(camera)
            rgb = {}
            if planes:
                import numpy as np
            for name in planes:
                data, height, width = pixels(name)
                rgb[name] = np.frombuffer(data, np.uint8).reshape(height, width, 3)
            end = start + size
            data = self.memory[end - header['metadata_size']:end]
        finally:
            fcntl.lockf(self.fd, fcntl.LOCK_UN, 1, offset)
        snapshot = pickle.loads(data)
        if rgb:
            snapshot["rgb"] = rgb
        return sequence, snapshot

    def health(self):
        """Nonblocking metadata-only cache read; never unpickle pixel arrays."""
        sequence = self.latest()
        if not sequence:
            return {'ready': False, 'error': 'capture cache warming'}
        offset = (sequence % SLOTS) * SLOT_BYTES
        try:
            fcntl.lockf(self.fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, offset)
        except BlockingIOError:
            return {'ready': False, 'error': 'capture cache being published'}
        try:
            actual, _ = HEADER.unpack_from(self.memory, offset)
            if actual != sequence:
                return {'ready': False, 'error': 'capture cache changed'}
            result = self._header(offset)
            del result['rgb_planes'], result['metadata_size']
            return result
        except ValueError:
            return {'ready': False, 'error': 'invalid capture health metadata'}
        finally:
            fcntl.lockf(self.fd, fcntl.LOCK_UN, 1, offset)

    def close(self):
        self.memory.close()
