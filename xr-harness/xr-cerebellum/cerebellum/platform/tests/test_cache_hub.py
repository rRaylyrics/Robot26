"""统一缓存池读面：环形窗口 / snapshot+etag / 窗口与 bag 导出。

不连 RAP、不起采样线程：直接喂缓存 + 打桩 server 的只读面，钉住
「同一时间轴、revision 语义、bag 清单与视频帧来自 ring」这几条契约。
"""
from __future__ import annotations

import base64
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cache_hub  # noqa: E402


class FakePool:
    def __init__(self, items):
        self._items = items

    def snapshot(self):
        return {"ok": True, "inputs": [dict(item) for item in self._items]}


class FakeServer:
    def __init__(self, inputs=()):
        self._system0_inputs = FakePool(inputs)

    def _snapshot(self):
        return {"busy": True, "active_task_id": "task-1", "active_cycles": 5,
                "unrelated": {"big": "x" * 100}}

    def _system0_machines_payload(self):
        return {"ok": True, "machines": [{"id": "m1", "online": True}]}

    def _state_payload(self, *, display=False):
        return {"robot": {"timestamp_unix_ms": 1234, "left": {"gripper": 0.5}},
                "busy": True, "system0": "m1", "state_revision": 7}

    def _observation_stream(self):
        class _Stream:
            def stats(self):
                return {"sequence": 42, "age_ms": 12, "hz": 10.0}
        return _Stream()


class FakeRing:
    def __init__(self):
        self.frames = [
            {"stream_id": "camera_front", "t_ms": 1000,
             "jpeg": base64.b64encode(b"jpeg-front").decode(), "timestamp_source": "whep_abs"},
            {"stream_id": "camera_left", "t_ms": 1000,
             "jpeg": base64.b64encode(b"jpeg-left").decode(), "timestamp_source": "whep_abs"},
        ]

    def stats(self):
        return {"frames_total": 2, "bytes": 10}

    def window(self, **_kwargs):
        return {"frames": self.frames, "cached": self.stats()}


@pytest.fixture()
def hub(monkeypatch):
    monkeypatch.setattr(cache_hub, "_srv", lambda: FakeServer())
    monkeypatch.setattr(cache_hub, "ensure_started", lambda: None)
    monkeypatch.setattr(cache_hub, "_video_ring", lambda: FakeRing())
    cache_hub.reset_for_tests()
    status_ring, inputs_ring, robot_ring = cache_hub._rings()
    status_ring.push({"busy": True, "active_task_id": "task-1"}, t_wall_ms=1_000)
    status_ring.push({"busy": False, "active_task_id": None}, t_wall_ms=2_000)
    inputs_ring.push({"inputs": [{"system0_id": "m1", "streams": {"state": {"status": "streaming"}}}]},
                     t_wall_ms=1_500)
    robot_ring.push({"robot": {"timestamp_unix_ms": 1234}, "snapshot": {"system0": "m1"}},
                    t_wall_ms=1_600)
    return cache_hub


def test_ring_window_filters_by_time(hub):
    ring = cache_hub.Ring("t")
    ring.push({"n": 1}, t_wall_ms=1_000)
    ring.push({"n": 2}, t_wall_ms=2_000)
    ring.push({"n": 3}, t_wall_ms=3_000)
    assert [item["data"]["n"] for item in ring.window(since_ms=1_500)] == [2, 3]
    assert [item["data"]["n"] for item in ring.window(since_ms=1_000, until_ms=1_500)] == [1]
    assert ring.last()["data"]["n"] == 3
    assert ring.stats()["items"] == 3


def test_ring_drops_old_items_over_window(hub):
    ring = cache_hub.Ring("t", window_s=1.0, max_items=100)
    ring.push({"n": 1}, t_wall_ms=1_000)
    ring.push({"n": 2}, t_wall_ms=3_000)  # 2s > 1s 窗口 → 旧样本被淘汰
    assert [item["data"]["n"] for item in ring.window(since_ms=0)] == [2]


def test_timeline_stats_read_retention_without_starting_sampler(hub, monkeypatch):
    def unexpected_start():
        pytest.fail("reading timeline stats started the sampler")

    monkeypatch.setattr(hub, "ensure_started", unexpected_start)
    stats = hub.timeline_stats()
    assert set(stats) == {"status", "inputs", "robot"}
    assert stats["status"]["items"] == 2
    assert stats["status"]["newest_ms"] - stats["status"]["oldest_ms"] == 1000
    assert stats["status"]["window_s"] == 300.0
    assert stats["robot"]["newest_ms"] == 1600


def test_snapshot_is_thin_and_etag_is_stable(hub):
    first = hub.snapshot()
    assert first["ok"] is True
    # snapshot 取的是最后一个采样（ring 里后压入的 busy=False 那条）
    assert first["status"]["busy"] is False
    assert "unrelated" not in first["status"]
    assert first["machines"] == [{"id": "m1", "online": True}]
    # 能力清单不进 inputs（慢变数据走 /system0/machines）
    assert "capabilities" not in first["inputs"]["inputs"][0]
    assert first["robot"]["robot"]["timestamp_unix_ms"] == 1234
    assert first["obs"]["sequence"] == 42
    assert first["etag"].startswith('"') and first["etag"].endswith('"')
    second = hub.snapshot()
    assert second["etag"] == first["etag"]
    # revision 是变更信号，不受 etag 去重影响
    assert second["revision"] == first["revision"]


def test_metadata_shares_machine_reads_within_one_sampling_tick(hub, monkeypatch):
    server = FakeServer()
    with mock.patch.object(server, "_system0_machines_payload",
                           wraps=server._system0_machines_payload) as machines:
        monkeypatch.setattr(hub, "_srv", lambda: server)
        first = hub.snapshot_metadata()
        assert hub.snapshot()["etag"] == first["etag"]
        assert hub.snapshot_metadata() is first
        machines.assert_called_once()
        hub._sample_once()
        assert hub.snapshot_metadata()["etag"] != first["etag"]
        assert machines.call_count == 2


def test_sse_only_notifies_when_metadata_etag_changes(hub, monkeypatch):
    from routes import get_dispatch_mixin

    timeline = iter([
        {"revision": 1, "etag": "first"},
        {"revision": 2, "etag": "first"},
        {"revision": 3, "etag": "next"},
    ])
    now = iter([10, 11, 12, 13])
    sleeps = 0

    def sleep(_seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 3:
            raise OSError("client closed")

    monkeypatch.setattr(hub, "snapshot_metadata", lambda: next(timeline))
    monkeypatch.setattr(get_dispatch_mixin, "time", SimpleNamespace(
        time=lambda: next(now), sleep=sleep))
    handler = mock.Mock(wfile=io.BytesIO())
    get_dispatch_mixin._stream_cache_hub(handler)
    events = handler.wfile.getvalue().decode()
    assert events.count("event: revision") == 2
    assert '"revision": 2' not in events
    assert '"revision": 3' in events
    assert "event: robot" in events


def test_window_has_unified_clock_and_streams(hub):
    payload = hub.window(last_s=10, fps=1)
    assert payload["clock"]["source"] == "platform_wall"
    assert payload["clock"]["video_source"] == "whep_abs_capture_time"
    assert len(payload["status"]) == 2
    assert len(payload["inputs"]) == 1
    assert len(payload["robot"]) == 1
    assert len(payload["video"]["frames"]) == 2


def test_bag_zip_contains_manifest_streams_and_frames(hub):
    blob = hub.bag(seconds=10, fps=1)
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format"] == "xr-cache-bag/1"
        assert manifest["clock"]["video_source"] == "whep_abs_capture_time"
        assert manifest["streams"] == {"status": 2, "inputs": 1, "robot": 1,
                                       "video_frames": 2}
        assert {"manifest.json", "status.jsonl", "inputs.jsonl", "video/index.json"} <= names
        index = json.loads(archive.read("video/index.json"))
        assert [item["path"] for item in index] == [
            "video/camera_front/1000.jpg", "video/camera_left/1000.jpg"]
        assert archive.read("video/camera_front/1000.jpg") == b"jpeg-front"
        assert archive.read("status.jsonl").count(b"\n") == 1


def test_bag_span_is_clamped(hub):
    with zipfile.ZipFile(io.BytesIO(hub.bag(seconds=99999, fps=1))) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["span_s"] == cache_hub.BAG_MAX_SECONDS


def test_robot_sample_carries_current_robot_error(monkeypatch):
    class FakeState:
        def __init__(self, payload):
            self.payload = payload

        def _state_payload(self, *, display=False):
            return self.payload

    error = "TimeoutError: platform observation deadline exceeded"
    monkeypatch.setattr(
        cache_hub, "_srv",
        lambda: FakeState({"robot": None, "robot_error": error}))
    sample = cache_hub._robot_sample()
    assert sample["robot"] is None
    assert sample["robot_error"] == error

    monkeypatch.setattr(
        cache_hub, "_srv",
        lambda: FakeState({"robot": {"timestamp_unix_ms": 5}}))
    sample = cache_hub._robot_sample()
    assert sample["robot"] == {"timestamp_unix_ms": 5}
    # Recovery must be explicit, so the UI can clear the stale banner.
    assert sample["robot_error"] is None


def test_robot_sample_turns_sampler_exception_into_visible_error(monkeypatch):
    class Broken:
        def _state_payload(self, *, display=False):
            raise TimeoutError("platform observation deadline exceeded")

    monkeypatch.setattr(cache_hub, "_srv", lambda: Broken())
    sample = cache_hub._robot_sample()
    assert sample["robot"] is None
    assert "platform observation deadline exceeded" in sample["robot_error"]


def test_robot_sample_ignores_unrelated_payload_error(monkeypatch):
    class FakeState:
        def _state_payload(self, *, display=False):
            # Generic snapshot errors are not robot-state failures.
            return {"robot": {"timestamp_unix_ms": 5},
                    "error": "some other subsystem failed"}

    monkeypatch.setattr(cache_hub, "_srv", lambda: FakeState())
    sample = cache_hub._robot_sample()
    assert sample["robot"] == {"timestamp_unix_ms": 5}
    assert sample["robot_error"] is None


def test_robot_snapshot_carries_robot_error(hub):
    _status_ring, _inputs_ring, robot_ring = cache_hub._rings()
    error = "TimeoutError: platform observation deadline exceeded"
    robot_ring.push({"robot": None, "robot_error": error}, t_wall_ms=2_000)
    assert hub.robot_snapshot()["robot_error"] == error


def test_robot_loading_reaches_shared_sample_and_snapshot(monkeypatch, hub):
    from types import SimpleNamespace
    monkeypatch.setattr(hub, '_srv', lambda: SimpleNamespace(_state_payload=lambda **kwargs: {
        'robot': None, 'robot_loading': '场景切换中'}))
    sample = hub._robot_sample()
    assert sample['robot_loading'] == '场景切换中'
    assert sample['robot_error'] is None
    hub._rings()[2].push(sample, t_wall_ms=2000)
    assert hub.robot_snapshot()['robot_loading'] == '场景切换中'
