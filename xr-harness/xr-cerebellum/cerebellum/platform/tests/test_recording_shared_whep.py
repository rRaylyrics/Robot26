"""录制复用常驻 WHEP：fan-out 消费者 + 录制器选路（2026-11）。

不连真机、不起网络：直接构造 _WhepStreams 并调用 _publish 模拟收流；
录制器侧用假常驻流验证「同一组 URL → 订阅共享消费者、不再自建 3 路会话」。
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import platform_recording as rec  # noqa: E402


def _producer() -> "rec.WhepStreams":  # type: ignore[name-defined]
    return rec._WhepStreams({"front": "http://h:1/live/1/whep",
                             "left": "http://h:1/live/0/whep",
                             "right": "http://h:1/live/2/whep"})


def _payload(camera: str, stamp: int) -> dict:
    return {"camera": camera, "timestamp_unix_ms": stamp,
            "timestamp_source": "whep_abs_capture_time", "frame": object()}


def test_fan_out_delivers_to_all_consumers_without_blocking():
    producer = _producer()
    fast = producer.subscribe("record:fast")
    slow = producer.subscribe("record:slow", maxlen=2)
    for index in range(5):
        producer._publish("front", _payload("front", 1000 + index))
    # 两个消费者各自收到全部帧（fast 默认 96 深）；slow 只留最后 2 帧并记账丢弃。
    assert fast.received == 5 and slow.received == 5
    assert len(fast.frames) == 5
    assert len(slow.frames) == 2 and slow.dropped == 3
    assert fast.take(0.1)["camera"] == "front"
    # 慢消费者丢弃不影响生产者计数/其它消费者
    assert producer.received == 5 and len(fast.frames) == 4


def test_consumer_stop_only_unsubscribes():
    producer = _producer()
    consumer = producer.subscribe("record:x")
    consumer.stop()
    assert not producer._consumers
    producer._publish("front", _payload("front", 1))
    assert consumer.received == 0  # 已退订，不再收帧
    assert producer.received == 1  # 常驻流本身没被停


def test_consumer_readiness_helpers():
    producer = _producer()
    consumer = producer.subscribe("record:ready")
    assert consumer.wait_ready(0.05) >= 0  # 没帧时超时返回，不死等
    for camera in ("front", "left", "right"):
        producer._publish(camera, _payload(camera, 1))
    started = time.monotonic()
    consumer.wait_ready(1.0)
    assert time.monotonic() - started < 0.5
    assert consumer.ready == {"front", "left", "right"}
    consumer.discard_pending()
    assert len(consumer.frames) == 0


class _FakeConsumer:
    def __init__(self):
        self.whep_urls = {}
        self.ready = {"front", "left", "right"}
        self.closed = False

    def wait_some(self, timeout):
        return 0.0

    def wait_ready(self, timeout):
        return 0.0

    def discard_pending(self):
        return 0

    def stop(self):
        self.closed = True

    def take(self, timeout):
        return None

    def stats(self):
        return {"received": 0, "pending": 0, "dropped": 0,
                "cameras_ready": ["front", "left", "right"],
                "transport": "whep_shared"}


class _FakeResident:
    def __init__(self, urls):
        self.whep_urls = dict(urls)
        self.stop_event = threading.Event()
        self.consumer = _FakeConsumer()

    def subscribe(self, name, maxlen=96):
        self.consumer.whep_urls = dict(self.whep_urls)
        return self.consumer


def _recorder(tmp_path) -> "rec.PlatformRecorder":  # type: ignore[name-defined]
    recorder = rec.PlatformRecorder(
        "task-shared", "127.0.0.1:50055", str(tmp_path),
        media_stream_base="http://h:1")
    recorder._read_state = lambda: None  # 不连 motion
    recorder._run = lambda: None          # 不起录制线程，只测选路
    return recorder


def test_recorder_reuses_resident_stream_for_same_media_base(tmp_path, monkeypatch):
    urls = {"front": "http://h:1/live/1/whep", "left": "http://h:1/live/0/whep",
            "right": "http://h:1/live/2/whep"}
    resident = _FakeResident(urls)
    monkeypatch.setattr(rec, "resident_streams", lambda: resident)
    monkeypatch.setattr(rec, "_shared_whep_enabled", lambda: True)

    def _forbidden(*args, **kwargs):
        raise AssertionError("共享路径不应再自建 WHEP 流")

    monkeypatch.setattr(rec, "_WhepStreams", _forbidden)
    recorder = _recorder(tmp_path)
    assert recorder._whep_urls() == urls
    recorder.start()
    try:
        assert recorder.whep is resident.consumer
        assert recorder.policy["transport"] == "whep_shared"
        assert recorder.policy["whep_shared"] is True
    finally:
        recorder.stop()


def test_recorder_falls_back_to_own_stream_when_no_resident(tmp_path, monkeypatch):
    monkeypatch.setattr(rec, "resident_streams", lambda: None)
    monkeypatch.setattr(rec, "_shared_whep_enabled", lambda: True)
    created = {}

    class _OwnStream:
        def __init__(self, urls):
            created["urls"] = dict(urls)
            self.whep_urls = dict(urls)
            self.ready = set(urls)
            self.dropped = 0

        def start(self):
            self.ready = set(self.whep_urls)
            return self

        def wait_some(self, timeout):
            return 0.0

        def wait_ready(self, timeout):
            return 0.0

        def discard_pending(self):
            return 0

        def take(self, timeout):
            return None

        def stop(self):
            pass

        def stats(self):
            return {}

    monkeypatch.setattr(rec, "_WhepStreams", _OwnStream)
    recorder = _recorder(tmp_path)
    recorder.start()
    try:
        assert created["urls"] == recorder._whep_urls()
        assert recorder.policy["transport"] == "whep"
        assert recorder.policy.get("whep_shared") is None
    finally:
        recorder.stop()


def test_observer_only_transport_does_not_keep_a_second_frame_pool():
    seen=[]
    producer=rec._WhepStreams({'front':'http://h/live/whep'},
                             frame_observer=lambda camera,payload:seen.append(payload),
                             retain_frames=False)
    consumer=producer.subscribe('explicit',maxlen=2)
    for i in range(5):producer._publish('front',_payload('front',i))
    assert len(seen)==5
    assert not producer.frames and producer.dropped==0
    assert producer.received==5 and producer.ready=={'front'}
    assert len(consumer.frames)==2
    producer.stop()
    assert consumer.closed and not consumer.frames
    producer._publish('front',_payload('front',6))
    assert len(seen)==5 and producer.received==5
