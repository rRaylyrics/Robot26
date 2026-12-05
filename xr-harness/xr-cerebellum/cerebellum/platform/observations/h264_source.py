"""Retain the encoded access unit that produced a decoded WHEP frame."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
import time

from cpu_accounting import add_cpu_time

MAX_ACCESS_UNIT_BYTES = 4 * 1024 * 1024
MAX_GOP_FRAMES = 120
MAX_GOP_BYTES = 8 * 1024 * 1024
_NAL_START = re.compile(rb'\x00\x00\x00?\x01')


@dataclass(frozen=True, slots=True)
class AccessUnit:
    data: bytes
    sequence: int
    independent: bool
    received_mono: float
    previous: AccessUnit | None


class DecoderQueueTap:
    """Observe completed H.264 units on one peer's aiortc decoder queue.

    aiortc's decoded VideoFrame carries the same mapped PTS as JitterFrame.
    The existing decoder still receives and owns every queue item.
    """

    def __init__(self, queue, *, retain_encoded=True):
        self.queue = queue
        self.retain_encoded = retain_encoded
        self._decode_started = None
        self.pending = OrderedDict()
        self.pending_bytes = 0
        self.sequence = 0
        self.previous = None
        self.gop_start = 0
        self.gop_bytes = 0

    def get(self):
        # This method runs on the dedicated decoder thread. The interval
        # between retrieval and the next get covers decoding and frame delivery.
        if self._decode_started is not None:
            add_cpu_time("camera_decode", time.thread_time_ns() - self._decode_started)
        item = self.queue.get()
        self._decode_started = time.thread_time_ns() if item is not None else None
        return item

    def put(self, item):
        if self.retain_encoded and item is not None:
            codec, encoded = item
            if codec.mimeType.lower() == 'video/h264':
                self.sequence += 1
                data = encoded.data
                if isinstance(data, bytes) and 0 < len(data) <= MAX_ACCESS_UNIT_BYTES:
                    # An IDR with its own SPS/PPS can be decoded after an
                    # admission boundary, a pause, a packet gap or a reconnect.
                    types = {data[m.end()] & 31 for m in _NAL_START.finditer(data)
                             if m.end() < len(data)}
                    old = self.pending.pop(encoded.timestamp, None)
                    if old is not None:
                        self.pending_bytes -= len(old.data)
                    independent = {5, 7, 8} <= types
                    if independent:
                        self.previous = None
                        self.gop_start = self.sequence
                        self.gop_bytes = 0
                    previous = self.previous
                    if (self.sequence - self.gop_start >= MAX_GOP_FRAMES
                            or self.gop_bytes + len(data) > MAX_GOP_BYTES
                            or (previous is not None and previous.sequence != self.sequence - 1)):
                        previous = None
                    unit = AccessUnit(data, self.sequence, independent, time.monotonic(), previous)
                    self.previous = unit
                    self.gop_bytes += len(data)
                    self.pending[encoded.timestamp] = unit
                    self.pending_bytes += len(data)
                    while self.pending_bytes > 2 * MAX_ACCESS_UNIT_BYTES or len(self.pending) > 64:
                        _, stale = self.pending.popitem(last=False)
                        self.pending_bytes -= len(stale.data)
        return self.queue.put(item)

    def take(self, pts):
        unit = self.pending.pop(pts, None)
        if unit is not None:
            self.pending_bytes -= len(unit.data)
        return unit


def attach(receiver, *, retain_encoded=True):
    # aiortc has no public encoded receive hook. Bind only when the installed
    # receiver has the expected queue, before its decoder thread starts.
    name = '_RTCRtpReceiver__decoder_queue'
    queue = getattr(receiver, name, None)
    if queue is None:
        return None
    tap = DecoderQueueTap(queue, retain_encoded=retain_encoded)
    setattr(receiver, name, tap)
    return tap
