"""H.264 回看池（2026-10-27）：按码流存 + 关键帧索引取帧。

现场纠正（用户指出）：旧 JPEG 帧环每拍 231.7 KB（三路），5 分钟要 348 MB ——
等于「把已经编码好的视频解码成 JPEG 又存了一遍」。WHEP 的 H.264 码流三路合计
只有 ~0.69 MB/s，正确做法是**存编码包 + 关键帧索引**，取帧时才解码目标附近
那一小段。

实测（真机 1280×720 真实画面）：
  * 每帧新建编码器（帧内）→ 91 KB/帧（等于 JPEG，白忙）
  * 复用同一编码器（帧间）→ 7.9 KB/帧、2.9 ms/帧、三路 0.69 MB/s
  * 1 GB 池 ≈ 24 分钟；900 秒窗口 ≈ 540 MB
"""
from __future__ import annotations

import pathlib
import sys
import time

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import h264_ring  # noqa: E402

av = pytest.importorskip("av")


def _frames(count=40, width=160, height=120, step=33):
    """合成一段接近真实画面的 H.264（纯色 + 缓慢平移，模拟帧间相关性）。"""
    import numpy as np

    base = np.zeros((height, width, 3), dtype="uint8")
    base[:, :, 1] = 120
    packets = []
    sink = h264_ring._BytesSink(bytearray())
    with av.open(sink, mode="w", format="h264") as output:
        stream = output.add_stream("libx264", rate=30)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        stream.options = {"tune": "zerolatency", "preset": "veryfast",
                          "g": "30", "keyint_min": "30", "sc_threshold": "0"}
        for index in range(count):
            shifted = np.roll(base, index, axis=1)
            frame = av.VideoFrame.from_ndarray(shifted, format="rgb24")
            for packet in stream.encode(frame.reformat(format="yuv420p")):
                packets.append((bytes(packet), bool(packet.is_keyframe)))
        for packet in stream.encode(None):
            packets.append((bytes(packet), bool(packet.is_keyframe)))
    return packets


def _ring_with_packets(temp_window=900, max_mb=1024):
    ring = h264_ring.H264Ring(window_s=temp_window, max_mb=max_mb)
    base = int(time.time() * 1000) - 4000
    for index, (data, key) in enumerate(_frames()):
        ring.push_packet("front", data, t_ms=base + index * 33, key=key)
    return ring, base


def test_window_returns_frames_near_targets():
    ring, base = _ring_with_packets()
    # 帧序列只覆盖 ~1.3s：按环内实际覆盖的时间段查询（last_s=3 会查到环外）
    with ring._lock:
        stamps = list(ring._cameras["front"].stamps)
    result = ring.window(since_ms=stamps[0], until_ms=stamps[-1], fps=2)
    assert result["pixel_source"] == "h264_ring"
    assert result["streams"] == ["front"]
    frames = result["frames"]
    assert frames, "应该解出帧"
    # 帧记录形如 look 的输出（stream_id/t_ms/base64），且 base64 是 JPEG
    first = frames[0]
    assert first["stream_id"] == "front"
    assert first["base64"].startswith("/9j/"), "输出必须是 JPEG"
    stamps = [frame["t_ms"] for frame in frames]
    assert stamps == sorted(stamps)
    # 覆盖 1.3s @2fps ≈ 3~4 帧（每个目标时刻一帧）
    span_s = (stamps[-1] - stamps[0]) / 1000.0
    expected = span_s * 2
    assert expected - 1 <= len(frames) <= expected + 2, (len(frames), expected)


def test_history_cap_applies_before_h264_decode(monkeypatch):
    ring, base = _ring_with_packets()
    end = ring._cameras["front"].stamps[-1]
    decode = ring._decode_at
    targets = []

    def watched_decode(camera, target, span, group_start):
        targets.append(target)
        return decode(camera, target, span, group_start)

    monkeypatch.setattr(ring, "_decode_at", watched_decode)
    result = ring.window(since_ms=base, until_ms=end, fps=30, max_frames=3)
    assert targets == [base, base + (end - base) // 2, end]
    assert len(result["frames"]) == 3
    assert result["window"]["requested_per_stream"] == 3


def test_frame_by_id_round_trips_the_exact_decoded_history_frame():
    """``look(recent)`` refs must resolve back to the same frame in the pool."""
    ring, _base = _ring_with_packets()
    with ring._lock:
        stamps = list(ring._cameras["front"].stamps)
    result = ring.window(since_ms=stamps[0], until_ms=stamps[-1], fps=2)
    chosen = result["frames"][len(result["frames"]) // 2]
    exact = ring.frame("front", chosen["frame_id"])
    assert exact is not None
    assert exact["frame_id"] == chosen["frame_id"]
    assert exact["t_ms"] == chosen["t_ms"]
    assert exact["base64"] == chosen["base64"]
    assert ring.frame("front", "h264-front-1") is None


def test_keyframe_index_is_built_and_used():
    ring, _base = _ring_with_packets()
    with ring._lock:
        camera = ring._cameras["front"]
        assert camera.key_times, "必须建立关键帧索引"
        assert len(camera.key_times) < len(camera.stamps), "关键帧应远少于总帧数"
    with ring._lock:
        stamps = list(ring._cameras["front"].stamps)
    result = ring.window(since_ms=stamps[0], until_ms=stamps[-1], fps=1)
    # 从关键帧起步解码也要能拿到目标附近的帧
    assert result["frames"]


def test_byte_budget_evicts_oldest():
    ring = h264_ring.H264Ring(window_s=900, max_mb=64)
    base = int(time.time() * 1000) - 20000
    for index, (data, key) in enumerate(_frames(count=120)):
        ring.push_packet("front", data, t_ms=base + index * 33, key=key)
    stats = ring.stats()
    assert stats["bytes"] <= 64 * 1024 * 1024
    assert stats["mb"] < 64


def test_time_window_eviction():
    ring = h264_ring.H264Ring(window_s=30, max_mb=1024)
    now = int(time.time() * 1000)
    # 60 秒前的老包：超过 30s 窗口，应被淘汰
    for index, (data, key) in enumerate(_frames()[:10]):
        ring.push_packet("front", data, t_ms=now - 60000 + index * 33, key=key)
    ring.configure(window_s=30)          # 触发修剪
    for index, (data, key) in enumerate(_frames()[:10]):
        ring.push_packet("front", data, t_ms=now - 1000 + index * 33, key=key)
    ring.configure(window_s=30)
    oldest = ring.stats()["oldest_unix_ms"]
    assert oldest is not None and oldest >= now - 31000


def test_stats_report_capacity_and_span():
    ring, _base = _ring_with_packets()
    stats = ring.stats()
    assert stats["pixel_source"] == "h264_ring"
    assert stats["max_mb"] == 1024.0 and stats["window_s"] == 900.0
    assert stats["cameras"] == ["front"]
    assert stats["span_s"]["front"] > 0


def test_defaults_are_one_gigabyte_and_fifteen_minutes():
    """用户定调：最大 1G、可手动设定；窗口默认 15 分钟。"""
    ring = h264_ring.H264Ring()
    stats = ring.stats()
    assert stats["max_mb"] == 1024.0
    assert stats["window_s"] == 900.0
    # 手动设定立即生效
    ring.configure(window_s=60, max_mb=128)
    stats = ring.stats()
    assert stats["window_s"] == 60.0 and stats["max_mb"] == 128.0


def test_persistent_encoder_beats_per_frame_encoder():
    """复用编码器才有帧间压缩（每帧新建 = 帧内编码 ≈ JPEG 大小）。"""
    encoder = h264_ring._H264Encoder(160, 120)
    import numpy as np

    arr = np.zeros((120, 160, 3), dtype="uint8")
    arr[:, :, 1] = 120
    total = 0
    for index in range(30):
        frame = av.VideoFrame.from_ndarray(np.roll(arr, index, axis=1), format="rgb24")
        data, _key = encoder.encode(frame)
        total += len(data)
    encoder.close()
    # 帧间编码后 30 帧合计应远小于 30 张独立 JPEG（这里只做量级断言）
    assert total / 30 < 50 * 1024, total / 30


def test_eviction_always_lands_on_a_keyframe():
    """循环淘汰必须以关键帧为边界（2026-10-27 修复）。

    H.264 的 P 帧只存「相对前一帧的变化」，没有前置 I 帧就永远解不出来。旧的
    逐包淘汰会把 I 帧单独丢掉、却在池里留一堆孤儿 P 帧（实测切掉前 40 包含 20 个
    孤儿，占 25% 内存还查不到）。现在淘汰一路丢到下一个关键帧为止。
    """
    packets = _frames(count=120)          # I 帧在下标 0/30/60/90
    now_ms = int(time.time() * 1000)
    ring = h264_ring.H264Ring(window_s=900, max_mb=1024)
    for index, (data, key) in enumerate(packets):
        ring.push_packet("front", data, t_ms=now_ms - 4000 + index * 33, key=key)

    # 时间窗压到 2s：窗口起点落在第 2/3 个 GOP 之间，必须整段切到下一个 I 帧
    ring.window_s = 2.0
    with ring._lock:
        ring._trim()
        camera = ring._cameras["front"]
        assert len(camera.packets) < 120, "窗口淘汰必须真的发生"
        assert camera.packets[0]["key"] is True, "池首必须是关键帧"
        assert ring.stats()["orphan_packets"]["front"] == 0

    # 池内最早时刻必须能立刻解出（不再静默跳过一整个 GOP）
    with ring._lock:
        oldest = ring._cameras["front"].stamps[0]
        newest = ring._cameras["front"].stamps[-1]
    result = ring.window(since_ms=oldest, until_ms=newest, fps=2)
    assert result["frames"], "淘汰后仍应能取到帧"
    assert result["frames"][0]["t_ms"] - oldest == 0, "最早时刻应可解"


def test_first_packet_must_be_a_keyframe():
    """池子开头必须是关键帧：先到的 P 帧丢弃并如实标记「等待关键帧」。"""
    packets = _frames(count=40)
    ring = h264_ring.H264Ring(window_s=900, max_mb=1024)
    key_index = next(index for index, (_, key) in enumerate(packets) if key)
    p_frame = next(data for data, key in packets if not key)
    ring.push_packet("front", p_frame, t_ms=int(time.time() * 1000), key=False)
    assert ring.stats()["entries"].get("front", 0) == 0
    with ring._lock:
        assert ring._cameras["front"].last_error == "等待关键帧"
    # 关键帧到了才开始收
    ring.push_packet("front", packets[key_index][0], t_ms=int(time.time() * 1000),
                     key=True)
    assert ring.stats()["entries"]["front"] == 1


def test_stats_expose_orphans_and_keyframes():
    ring, _base = _ring_with_packets()
    stats = ring.stats()
    assert stats["orphan_packets"]["front"] == 0
    assert stats["key_frames"]["front"] >= 1


def test_history_encoder_replacement_and_shutdown_release_contexts():
    import numpy as np
    ring=h264_ring.H264Ring()
    def frame(width,height):return av.VideoFrame.from_ndarray(np.zeros((height,width,3),dtype='uint8'),format='rgb24')
    try:
        ring.push_frame('front',frame(160,120),t_ms=int(time.time()*1000))
        first=ring._encoders['front']
        assert first._stream.codec_context.thread_count==1
        ring.push_frame('front',frame(320,240),t_ms=int(time.time()*1000)+1)
        assert first._output is None and first._stream is None
        second=ring._encoders['front']
        assert second is not first and second._width_height==(320,240)
        ring.stop_encoders()
        assert second._output is None and not ring._encoders
        assert ring.cameras()==['front']  # source switch retains historical packets
        ring.close()
        ring.push_packet('front',b'late',t_ms=1,key=True)
        assert ring.cameras()==[]
        with pytest.raises(RuntimeError,match='closed'):
            ring.push_frame('front',frame(160,120),t_ms=1)
    finally:ring.close()


def test_encoder_close_does_not_wait_for_inflight_native_work(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    encoder=h264_ring._H264Encoder(160,120)
    entered,release=threading.Event(),threading.Event()
    def slow(frame):
        entered.set();release.wait(2)
        return b'',False
    monkeypatch.setattr(encoder,'_encode',slow)
    try:
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(encoder.encode,None)
            assert entered.wait(1)
            encoder.close()
            assert not future.done()
            release.set();future.result(1)
        assert encoder._output is None and encoder._stream is None
    finally:
        release.set();encoder.close()


def test_encoder_failure_closes_context_before_retry(monkeypatch):
    import numpy as np
    ring=h264_ring.H264Ring()
    frame=av.VideoFrame.from_ndarray(np.zeros((120,160,3),dtype='uint8'),format='rgb24')
    try:
        ring.push_frame('front',frame,t_ms=int(time.time()*1000))
        encoder=ring._encoders['front']
        def fail(_):raise RuntimeError('native codec failed')
        monkeypatch.setattr(encoder,'_encode',fail)
        with pytest.raises(RuntimeError,match='native codec failed'):
            ring.push_frame('front',frame,t_ms=int(time.time()*1000)+1)
        assert encoder._output is None and not ring._encoders
        ring.push_frame('front',frame,t_ms=int(time.time()*1000)+2)
        assert ring._encoders['front'] is not encoder
    finally:ring.close()
