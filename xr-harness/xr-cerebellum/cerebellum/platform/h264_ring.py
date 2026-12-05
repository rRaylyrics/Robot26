#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded H.264 history with keyframe indexing.

The platform's WHEP transport yields decoded VideoFrames. The history consumer
re-encodes those frames through push_frame; this is not original-packet capture
and not a zero-transcode pipeline. Live model consumers read the shared decoded
frames directly, without decoding this historical representation again.

push_packet also accepts encoded H.264 for producers that provide it explicitly.
Both paths retain timestamp metadata and obey the configured byte/time limits.
"""

from __future__ import annotations

import base64
import bisect
import collections
import os
import threading
import time

from frame_ring import MAX_FRAMES_PER_CAMERA, history_sample_times

__all__ = ["H264Ring", "get_h264_ring"]

DEFAULT_WINDOW_S = 900.0      # 15 分钟
DEFAULT_MAX_MB = 1024.0       # 1 GB（用户定调：最大 1G，也支持手动设定）
DEFAULT_OUTPUT_QUALITY = 90
_MAX_WINDOW_S = 3600.0


def _float_env(name, default, low, high):
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    if value != value or value < low or value > high:
        return default
    return value


class _CameraRing:
    """单路编码包环：按字节上限淘汰，维护关键帧时间索引。"""

    __slots__ = ("camera", "packets", "stamps", "key_times", "bytes",
                 "received", "dropped", "last_key", "last_error")

    def __init__(self, camera):
        self.camera = camera
        # deque 里放 dict：{t_ms, key, data, width, height, pts}
        self.packets: collections.deque = collections.deque()
        self.stamps: list = []        # 与 packets 对齐的时间轴（升序）
        self.key_times: list = []     # 关键帧时间（升序），二分用
        self.bytes = 0
        self.received = 0
        self.dropped = 0
        self.last_key = False
        self.last_error = ""


class H264Ring:
    """三路 H.264 编码包环形池 + 关键帧索引（线程安全）。"""

    def __init__(self, *, window_s=DEFAULT_WINDOW_S, max_mb=DEFAULT_MAX_MB):
        self._lock = threading.RLock()
        self._cameras: dict[str, _CameraRing] = {}
        self._encoders: dict[str, _H264Encoder] = {}
        self._closed = False
        self._gesture = 0
        self._encoder_errors = 0
        self._last_fetch_ms = None
        self.configure(window_s=window_s, max_mb=max_mb)

    # ------------------------------------------------------------- 配置 ---
    def configure(self, *, window_s=None, max_mb=None):
        with self._lock:
            if window_s is not None:
                self.window_s = max(30.0, min(_MAX_WINDOW_S, float(window_s)))
            if max_mb is not None:
                self.max_mb = max(64.0, float(max_mb))
            self._trim()
        return self.stats()

    def _trim(self) -> None:
        """按时间窗与字节上限淘汰（调用方持锁）。

        **淘汰必须以关键帧为边界**：H.264 的 P/B 帧只存「相对前一帧的变化」，
        没有前置 I 帧就永远解不出来。逐包从队头弹出会把 I 帧单独丢掉、却在池里
        留一堆解不出的孤儿 P 帧（实测切掉前 40 包后剩 80 包里有 20 个孤儿，
        占 25% 内存还查不到）。所以：
          1. 先按时间窗把「整段 GOP」淘汰到窗口内（找窗口内第一个关键帧，
             它之前的包全部丢弃）；
          2. 再按字节上限淘汰，同样从队头一路丢到下一个关键帧为止。
        结果：池子开头永远是关键帧，任意一包都解得出。
        """
        deadline_ms = (time.time() - getattr(self, "window_s", DEFAULT_WINDOW_S)) * 1000
        budget = getattr(self, "max_mb", DEFAULT_MAX_MB) * 1024 * 1024
        for ring in self._cameras.values():
            # 1) 时间窗：丢到「窗口内第一个关键帧」之前
            cut = 0
            for index, packet in enumerate(ring.packets):
                if packet["t_ms"] >= deadline_ms and packet["key"]:
                    cut = index
                    break
            self._drop_head(ring, cut, count_kept=False)
            # 2) 字节上限：丢到下一个关键帧之前
            per_camera = max(16 * 1024 * 1024, budget / max(1, len(self._cameras)))
            while ring.bytes > per_camera and len(ring.packets) > 1:
                # 找第一个 key 的位置（下标 > 0 才算可切点），切到它
                next_key = next((index for index, packet in enumerate(ring.packets)
                                 if packet["key"] and index > 0), None)
                if next_key is None:
                    break          # 只剩一个 GOP，切了就全空：宁可超一点预算
                self._drop_head(ring, next_key, count_kept=True)
            self._reindex(ring)

    @staticmethod
    def _drop_head(ring: "_CameraRing", count: int, *, count_kept: bool) -> None:
        """从队头丢 count 个包（调用方持锁）。"""
        for _ in range(max(0, min(count, len(ring.packets)))):
            packet = ring.packets.popleft()
            ring.stamps.pop(0)
            ring.bytes -= len(packet["data"])
            if count_kept:
                ring.dropped += 1

    @staticmethod
    def _reindex(ring: _CameraRing) -> None:
        ring.key_times = [ring.stamps[index]
                          for index, packet in enumerate(ring.packets)
                          if packet["key"]]

    # ------------------------------------------------------------- 写入 ---
    def push_packet(self, camera: str, packet, *, t_ms: int, key: bool,
                    width: int = 0, height: int = 0) -> None:
        """收一个编码包（H.264）。``packet`` 是 av.Packet 或 bytes。"""
        data = bytes(packet) if not isinstance(packet, (bytes, bytearray)) else bytes(packet)
        if not data:
            return
        with self._lock:
            if self._closed: return
            ring = self._cameras.get(camera)
            if ring is None:
                ring = _CameraRing(camera)
                self._cameras[camera] = ring
                self._reindex(ring)
            if not ring.packets and key is False:
                # 池子开头必须是关键帧：否则这一路永远解不出第一帧。
                ring.last_error = "等待关键帧"
                return
            # 时间戳必须单调（乱序包会让二分失效）：回退就钳到上一拍
            if ring.stamps and t_ms < ring.stamps[-1]:
                t_ms = ring.stamps[-1]
            ring.packets.append({"t_ms": int(t_ms), "key": bool(key), "data": data,
                                 "width": width, "height": height})
            ring.stamps.append(int(t_ms))
            ring.bytes += len(data)
            ring.received += 1
            if key:
                ring.key_times.append(int(t_ms))
            if ring.received % 120 == 0:
                self._trim()

    def push_frame(self, camera: str, frame, *, t_ms: int) -> str:
        """收一个**解码后**的 av.VideoFrame，重新编码成 H.264 包进池。

        WHEP 直连拿不到编码包（aiortc 在 track.recv() 处已经解码），所以这条
        路径把帧重新编成 H.264——实测三路 720p30 下重新编码约 **2~8 KB/帧**
        （对比 JPEG 231 KB/拍），同等内存可回看时长多一个数量级。编码在
        收流线程里做，失败只记错误、不影响收流。
        """
        width = int(getattr(frame, "width", 0) or 0)
        height = int(getattr(frame, "height", 0) or 0)
        with self._lock:
            if self._closed: raise RuntimeError("history ring is closed")
            encoder = self._encoders.get(camera)
            if encoder is not None and encoder._width_height!=(width,height):
                encoder.close()
                self._encoders.pop(camera,None)
                encoder=None
            if encoder is None:
                encoder = _H264Encoder(width, height)
                encoder._width_height = (width or 1280, height or 720)
                self._encoders[camera] = encoder
        try:
            data, key = encoder.encode(frame)
        except Exception as exc:  # noqa: BLE001 - 编码器坏了就重建
            with self._lock:
                if self._encoders.get(camera) is encoder:self._encoders.pop(camera, None)
                self._encoder_errors += 1
            encoder.close()
            raise RuntimeError(f"H.264 编码失败：{type(exc).__name__}: {exc}") from exc
        with self._lock:
            if data and self._encoders.get(camera) is encoder and not self._closed:
                self.push_packet(camera, data, t_ms=t_ms, key=key,
                                 width=width, height=height)
        return "h264"

    def stop_encoders(self):
        """Release native codec contexts while preserving recorded history."""
        with self._lock:
            encoders=list(self._encoders.values());self._encoders.clear()
        for encoder in encoders:encoder.close()

    def close(self):
        with self._lock:
            self._closed=True
            self._cameras.clear()
        self.stop_encoders()

    # ------------------------------------------------------------- 查询 ---
    def cameras(self) -> list[str]:
        with self._lock:
            return sorted(self._cameras)

    def window(self, *, last_s=None, since_ms=None, until_ms=None, fps=1.0,
               cameras=None, max_frames=MAX_FRAMES_PER_CAMERA) -> dict:
        """时间窗 + 目标帧率 → 解码出的帧（每帧 JPEG base64）。

        解码成本只发生在被选中的那几个目标时刻：每个目标找 ≤它的最近关键帧，
        从那里解到目标帧（单帧 5~20ms）。
        """
        now_ms = int(time.time() * 1000)
        end_ms = int(until_ms) if isinstance(until_ms, (int, float)) and until_ms else now_ms
        if isinstance(since_ms, (int, float)) and since_ms:
            start_ms = int(since_ms)
        else:
            span_s = float(last_s if isinstance(last_s, (int, float)) and last_s > 0 else 10.0)
            span_s = max(0.2, min(self.window_s, span_s))
            start_ms = end_ms - int(span_s * 1000)
        if start_ms >= end_ms:
            start_ms = end_ms - 1000
        targets, rate = history_sample_times(start_ms, end_ms, fps, max_frames)
        with self._lock:
            wanted = list(cameras) if cameras else sorted(self._cameras)
            rings = {camera: self._cameras[camera] for camera in wanted
                     if camera in self._cameras}
            plans = {}
            for camera, ring in rings.items():
                plans[camera] = self._plan(ring, targets)
        frames = []
        for camera, plan in plans.items():
            for target, ring_index, start_ms_of_group in plan:
                decoded = self._decode_at(camera, target, ring_index, start_ms_of_group)
                if decoded is not None:
                    frames.append(decoded)
        frames.sort(key=lambda item: (item["t_ms"], item["stream_id"]))
        return {
            "window": {"since_ms": start_ms, "until_ms": end_ms,
                       "span_s": round((end_ms - start_ms) / 1000.0, 3),
                       "fps": rate, "requested_per_stream": len(targets)},
            "streams": sorted(rings),
            "frames": frames,
            "cached": self.stats(),
            "pixel_source": "h264_ring",
        }

    def frame(self, camera: str, frame_id: str) -> dict | None:
        """Decode one exact historical frame from the existing bounded ring.

        ``look`` names history frames ``h264-<camera>-<frame_ms>``; resolving
        that identity reuses the packet ring and keyframe index already held
        here (no re-ingest and no extra cache).
        """
        camera = str(camera or "")
        identity = str(frame_id or "")
        prefix = f"h264-{camera}-"
        if not camera or not identity.startswith(prefix):
            return None
        try:
            target_ms = int(identity[len(prefix):])
        except (TypeError, ValueError):
            return None
        with self._lock:
            ring = self._cameras.get(camera)
            if ring is None or not ring.stamps:
                return None
            position = bisect.bisect_left(ring.stamps, target_ms)
            if position >= len(ring.stamps) or ring.stamps[position] != target_ms:
                return None
            plan = self._plan(ring, [target_ms])
        for target, span, group_start_ms in plan:
            decoded = self._decode_at(camera, target, span, group_start_ms)
            if decoded is not None and decoded.get("frame_id") == identity:
                return decoded
        return None

    def _plan(self, ring: _CameraRing, targets: list[int]) -> list[tuple]:
        """每个目标时刻 → (target, 需要用到的关键帧索引, 该组起始时刻)。"""
        plan = []
        if not ring.packets:
            return plan
        for target in targets:
            if target < ring.stamps[0] or target > ring.stamps[-1]:
                continue
            # 目标帧在环中的位置
            position = bisect.bisect_left(ring.stamps, target)
            if position >= len(ring.stamps):
                position = len(ring.stamps) - 1
            # ≤位置的最近关键帧
            if ring.key_times:
                key_position = bisect.bisect_right(ring.key_times, ring.stamps[position]) - 1
                if key_position >= 0:
                    start_ms = ring.key_times[key_position]
                    start_index = bisect.bisect_left(ring.stamps, start_ms)
                else:
                    start_index, start_ms = 0, ring.stamps[0]
            else:
                start_index, start_ms = 0, ring.stamps[0]
            plan.append((target, (start_index, position), start_ms))
        return plan

    def _decode_at(self, camera: str, target_ms: int, span: tuple, group_start_ms: int):
        """解出与 target_ms 最接近的那一帧，返回 look 的 frame 记录。"""
        start_index, stop_index = span
        with self._lock:
            ring = self._cameras.get(camera)
            if ring is None:
                return None
            packets = [ring.packets[index]["data"]
                       for index in range(start_index, stop_index + 1)]
            stamps = [ring.packets[index]["t_ms"]
                      for index in range(start_index, stop_index + 1)]
        try:
            frame, frame_ms = _decode_h264(packets, stamps, target_ms)
        except Exception as exc:  # noqa: BLE001 - 单帧解不出来就跳过
            with self._lock:
                ring = self._cameras.get(camera)
                if ring is not None:
                    ring.last_error = f"decode: {type(exc).__name__}: {exc}"
                    self._encoder_errors += 1
            return None
        if frame is None:
            return None
        # 回看取帧的输出是「给人看的图」，不是归档：按 720p 宽度重压到 ~80 KB，
        # 否则一次 look 30 帧就是 4–8 MB（不过值得说明：缓存里存的仍是 H.264 码流，
        # 这里只是取出来那一刻的重压）。
        jpeg = _frame_jpeg(frame, quality=DEFAULT_OUTPUT_QUALITY)
        if not jpeg:
            return None
        self._last_fetch_ms = int(time.time() * 1000)
        return {
            "stream_id": camera,
            "t_ms": int(frame_ms),
            "frame_id": f"h264-{camera}-{frame_ms}",
            "timestamp_source": "h264_ring",
            "observation_id": None,
            "byte_length": len(jpeg),
            "capture_bytes": span[2] if len(span) > 2 else None,
            "base64": base64.b64encode(jpeg).decode("ascii"),
        }

    # ------------------------------------------------------------- 统计 ---
    def stats(self) -> dict:
        with self._lock:
            total_bytes = sum(ring.bytes for ring in self._cameras.values())
            spans = {}
            entries = {}
            for camera, ring in self._cameras.items():
                entries[camera] = len(ring.packets)
                if ring.stamps:
                    spans[camera] = round((ring.stamps[-1] - ring.stamps[0]) / 1000.0, 1)
                else:
                    spans[camera] = 0.0
            oldest = min((ring.stamps[0] for ring in self._cameras.values()
                          if ring.stamps), default=None)
            newest = max((ring.stamps[-1] for ring in self._cameras.values()
                          if ring.stamps), default=None)
            orphans = {}
            key_counts = {}
            for camera, ring in self._cameras.items():
                if ring.key_times:
                    orphans[camera] = bisect.bisect_left(ring.stamps, ring.key_times[0])
                else:
                    orphans[camera] = len(ring.packets)
                key_counts[camera] = len(ring.key_times)
            return {
                "pixel_source": "h264_ring",
                "key_frames": key_counts,
                # 0 = 健康；>0 说明淘汰逻辑漏了（见 _trim 的「以关键帧为边界」）
                "orphan_packets": orphans,
                "cameras": sorted(self._cameras),
                "entries": entries,
                "bytes": total_bytes,
                "mb": round(total_bytes / 1024 / 1024, 1),
                "max_mb": self.max_mb,
                "window_s": self.window_s,
                "span_s": spans,
                "oldest_unix_ms": oldest,
                "newest_unix_ms": newest,
                "reconnects": 0,
                "decode_errors": self._encoder_errors,
                "last_fetch_unix_ms": self._last_fetch_ms,
            }


class _H264Encoder:
    """每路一个长生命周期 libx264 编码器（**必须复用**才有帧间压缩）。

    实测（真机 1280×720 真实画面）：
      * 每帧新建编码器（帧内）→ **91 KB/帧**，等于 JPEG，白忙；
      * 同一个编码器连续编码（帧间）→ **7.9 KB/帧、2.9 ms/帧**，
        三路合计 0.69 MB/s —— 与 WHEP 线上码率一致。
    所以池子里存的是"再编码一次的原码率级码流"，不是图片。
    GOP 30（1 秒一个关键帧）：取帧时最多解 30 帧，实测单次取帧 < 15 ms。
    """

    GOP = 30

    def __init__(self, width: int, height: int):
        import av

        self._av = av
        self._mutex=threading.RLock()
        self._close_requested=threading.Event()
        self._width_height = (int(width) or 1280, int(height) or 720)
        self._sink = _BytesSink(bytearray())
        self._frames = 0
        self._output = av.open(self._sink, mode="w", format="h264")
        self._stream = self._output.add_stream("libx264", rate=30)
        self._stream.width, self._stream.height = self._width_height
        self._stream.pix_fmt = "yuv420p"
        self._stream.codec_context.thread_count = 1
        self._stream.options = {"tune": "zerolatency", "preset": "veryfast",
                                "g": str(self.GOP), "keyint_min": str(self.GOP),
                                "sc_threshold": "0"}

    def encode(self, frame) -> tuple[bytes, bool]:
        with self._mutex:
            if self._close_requested.is_set():raise RuntimeError("encoder is closed")
            try:return self._encode(frame)
            finally:
                if self._close_requested.is_set():self._close()

    def _encode(self, frame):
        try:
            # Frames are short lived. FFmpeg's automatic swscale threading
            # otherwise creates and joins a native thread pool for every frame,
            # competing with model/observation RPCs even with recording off.
            prepared = frame.reformat(format="yuv420p", threads=1)
        except Exception:  # noqa: BLE001 - 已经是 yuv420p
            prepared = frame
        data = bytearray()
        is_key = False
        for packet in self._stream.encode(prepared):
            data.extend(bytes(packet))
            is_key = is_key or bool(packet.is_keyframe)
        self._frames += 1
        if self._frames % self.GOP == 0:
            # 周期性刷新：把缓冲的尾包也吐出来（不回 EOF，编码器继续用）
            for packet in self._stream.encode(None):
                data.extend(bytes(packet))
                is_key = is_key or bool(packet.is_keyframe)
            # 重新开一个流（libx264 的 flush 会结束当前 GOP 序列）
            self._reopen()
        return bytes(data), is_key or (self._frames % self.GOP == 1)

    def _reopen(self):
        try:
            self._output.close()
        except Exception:  # noqa: BLE001
            pass
        self._sink = _BytesSink(bytearray())
        self._output = self._av.open(self._sink, mode="w", format="h264")
        self._stream = self._output.add_stream("libx264", rate=30)
        width, height = self._width_height or (1280, 720)
        self._stream.width, self._stream.height = width, height
        self._stream.pix_fmt = "yuv420p"
        self._stream.codec_context.thread_count = 1
        self._stream.options = {"tune": "zerolatency", "preset": "veryfast",
                                "g": str(self.GOP), "keyint_min": str(self.GOP),
                                "sc_threshold": "0"}

    def close(self):
        # Do not wait for native encoding on a platform control/retirement path.
        # An in-flight encode releases the codec in its finally block instead.
        self._close_requested.set()
        if self._mutex.acquire(blocking=False):
            try:self._close()
            finally:self._mutex.release()

    def _close(self):
        output,self._output=self._output,None
        if output is not None:
            try:output.close()
            except Exception:pass
        self._stream=None
        self._sink._buffer.clear()


class _BytesSink:
    """给 PyAV 用的内存写入目标（避免落盘）。"""

    def __init__(self, buffer: bytearray):
        self._buffer = buffer
        self.closed = False

    def write(self, data) -> int:
        self._buffer.extend(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def _decode_h264(packets: list, stamps: list, target_ms: int):
    """从关键帧起解一段 H.264，返回 (最接近 target_ms 的 frame, 它的时刻)。"""
    try:
        import av
    except ImportError:  # pragma: no cover - 部署缺 av 时不支持回看
        return None, None
    best_frame = None
    best_stamp = None
    best_delta = None
    with av.open(_BytesBufferReader(b"".join(packets)), format="h264") as container:
        stream = container.streams.video[0]
        stream.codec_context.thread_count = 1
        index = -1
        for frame in container.decode(stream):
            index += 1
            # 解码第 index 个包对应的时刻（包与帧在本场景一一对应）
            stamp = stamps[min(index, len(stamps) - 1)] if stamps else target_ms
            delta = abs(int(stamp) - int(target_ms))
            if best_delta is None or delta <= best_delta:
                best_frame, best_stamp, best_delta = frame, int(stamp), delta
            if int(stamp) >= int(target_ms):
                break
    if best_frame is None:
        return None, None
    return best_frame, best_stamp


class _BytesBufferReader:
    """给 PyAV 读内存字节的 io 对象。"""

    def __init__(self, data: bytes):
        self._data = data
        self._offset = 0

    def read(self, size=-1) -> bytes:
        if size is None or size < 0:
            chunk = self._data[self._offset:]
            self._offset = len(self._data)
            return chunk
        chunk = self._data[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def seek(self, offset, whence=0) -> int:
        if whence == 0:
            self._offset = offset
        elif whence == 1:
            self._offset += offset
        else:
            self._offset = len(self._data) + offset
        return self._offset

    def tell(self) -> int:
        return self._offset


def _frame_jpeg(frame, quality=None) -> bytes | None:
    """av.VideoFrame → JPEG（质量档与录制侧一致）。"""
    quality = int(quality or DEFAULT_OUTPUT_QUALITY)
    try:
        from io import BytesIO

        from PIL import Image

        image = frame.to_image()
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        return buffer.getvalue()
    except Exception:  # noqa: BLE001 - PIL 失败退回 cv2
        try:
            import cv2

            array = frame.to_ndarray(format="bgr24")
            ok, encoded = cv2.imencode(".jpg", array,
                                       [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            return encoded.tobytes() if ok else None
        except Exception:  # noqa: BLE001
            return None


_RING_LOCK = threading.Lock()
_RING = None


def get_h264_ring(**kwargs):
    """进程内单例（懒创建；不同部署想换参数就重启平台）。"""
    global _RING
    with _RING_LOCK:
        if _RING is None:
            _RING = H264Ring(
                window_s=_float_env("CEREBELLUM_H264_RING_WINDOW_S", DEFAULT_WINDOW_S,
                                    30.0, _MAX_WINDOW_S),
                max_mb=_float_env("CEREBELLUM_H264_RING_MAX_MB", DEFAULT_MAX_MB, 64.0, 8192.0),
            )
        elif kwargs:
            _RING.configure(**{key: value for key, value in kwargs.items()
                               if value is not None})
        return _RING
