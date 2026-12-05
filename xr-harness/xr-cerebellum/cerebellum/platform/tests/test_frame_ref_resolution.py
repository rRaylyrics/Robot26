"""Exact frame-reference resolution for MCP attachment (2026-11-09 QA).

Reproduces the field failure where an unknown ``attachment://frame/...`` id
returned success plus the unrelated latest frame.  Exact resolution must only
use bounded structures that already exist and must fail actionably when the
identity is absent/expired.
"""
from __future__ import annotations

import base64
import pathlib
import sys
from types import SimpleNamespace

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import server_obs  # noqa: E402


class _Cache:
    def __init__(self, payload=None, error=None):
        self.payload = payload or {}
        self.error = error
        self.calls = []

    def frame_bytes(self, stream_id, *, frame_id=None, force_fresh=False):
        self.calls.append((stream_id, frame_id, force_fresh))
        if self.error:
            raise LookupError(self.error)
        return b"\xff\xd8exact-jpeg", self.payload


class _Ring:
    def __init__(self, frames=None):
        self.frames = frames or {}
        self.calls = []

    def frame(self, camera, frame_id):
        self.calls.append((camera, frame_id))
        found = self.frames.get((camera, frame_id))
        if found is None:
            candidate = self.frames.get(camera)
            if isinstance(candidate, dict) and candidate.get("frame_id") == frame_id:
                found = candidate
        return found


def _payload(stream_id="camera_front", frame_id="epoch:7"):
    return {
        "observation_id": "obs-1",
        "images": [{"stream_id": stream_id, "frame_id": frame_id,
                    "timestamp_unix_ms": 1234,
                    "timestamp_source": "header",
                    "media_type": "image/jpeg"}],
    }


@pytest.fixture(autouse=True)
def _no_shared_store(monkeypatch):
    """Keep unit tests off any resident local service/store."""
    from cerebellum_robot import platform_observations

    monkeypatch.setattr(platform_observations, "local_service", lambda: None)


def test_exact_live_frame_round_trips_without_force_fresh(monkeypatch):
    cache = _Cache(payload=_payload())
    monkeypatch.setattr(server_obs, "_observation_stream", lambda: cache)
    monkeypatch.setattr(server_obs, "_look_ring", lambda: None)
    monkeypatch.setattr(server_obs, "_frame_ring", lambda: None)

    resolved = server_obs._resolve_frame_ref("front", "epoch:7")
    assert resolved["stream_id"] == "camera_front"
    assert resolved["frame_id"] == "epoch:7"
    assert resolved["source"] == "observation_cache"
    assert resolved["jpeg"] == b"\xff\xd8exact-jpeg"
    assert resolved["timestamp_unix_ms"] == 1234
    assert cache.calls == [("camera_front", "epoch:7", False)]


def test_exact_h264_ref_decodes_existing_pool(monkeypatch):
    ref = "h264-front-1000"
    ring = _Ring({"front": {"stream_id": "front", "frame_id": ref,
                            "t_ms": 1000, "timestamp_source": "h264_ring",
                            "base64": base64.b64encode(b"\xff\xd8hist").decode()}})
    monkeypatch.setattr(server_obs, "_observation_stream",
                        lambda: _Cache(error="frame not available"))
    monkeypatch.setattr(server_obs, "_look_ring", lambda: ring)
    monkeypatch.setattr(server_obs, "_frame_ring", lambda: None)

    resolved = server_obs._resolve_frame_ref("camera_front", ref)
    assert resolved["stream_id"] == "camera_front"
    assert resolved["frame_id"] == ref
    assert resolved["source"] == "h264_ring"
    assert resolved["jpeg"] == b"\xff\xd8hist"
    assert ring.calls == [("front", ref)]


def test_unknown_exact_ref_is_not_found_never_latest(monkeypatch):
    monkeypatch.setattr(server_obs, "_observation_stream",
                        lambda: _Cache(error="frame not available"))
    monkeypatch.setattr(server_obs, "_look_ring", lambda: None)
    monkeypatch.setattr(server_obs, "_frame_ring", lambda: None)

    with pytest.raises(server_obs.FrameRefError) as error:
        server_obs._resolve_frame_ref("camera_front", "does-not-exist")
    assert error.value.code == "frame_not_found"
    assert error.value.status == 404
    assert "does-not-exist" in str(error.value)
    assert "look(what=\"current\")" in str(error.value)
    assert "latest" in str(error.value)  # explicit opt-in, not an implicit fallback


def test_evicted_h264_ref_is_expired(monkeypatch):
    monkeypatch.setattr(server_obs, "_observation_stream",
                        lambda: _Cache(error="frame not available"))
    monkeypatch.setattr(server_obs, "_look_ring", lambda: _Ring())
    monkeypatch.setattr(server_obs, "_frame_ring", lambda: None)

    with pytest.raises(server_obs.FrameRefError) as error:
        server_obs._resolve_frame_ref("camera_front", "h264-front-1")
    assert error.value.code == "frame_expired"
    assert error.value.status == 410
    assert "frame_ring_window_s" in str(error.value)


def test_jpeg_history_ring_exact_round_trip(monkeypatch):
    ref = "camera_front-1"
    ring = _Ring({"camera_front": {"stream_id": "camera_front",
                                   "frame_id": ref, "t_ms": 1000,
                                   "timestamp_source": "frame_header",
                                   "base64": base64.b64encode(b"\xff\xd8ring").decode()}})
    monkeypatch.setattr(server_obs, "_observation_stream",
                        lambda: _Cache(error="frame not available"))
    monkeypatch.setattr(server_obs, "_look_ring", lambda: None)
    monkeypatch.setattr(server_obs, "_frame_ring", lambda: ring)

    resolved = server_obs._resolve_frame_ref("camera_front", ref)
    assert resolved["source"] == "jpeg_frame_ring"
    assert resolved["jpeg"] == b"\xff\xd8ring"


def test_shared_store_exact_identity_reuses_cached_derivative(monkeypatch):
    """Immediate current-frame round-trip still works after the cache advances."""
    from cerebellum_robot import platform_observations
    from observations import consumer as consumer_mod

    class _Sample:
        identity = "epoch:9"
        timestamp_ns = 1234_000_000
        timestamp_source = "header"

    calls = []

    class _Store:
        def sample_by_identity(self, identity, *, key=None):
            calls.append(("lookup", identity, key))
            return _Sample() if identity == "epoch:9" else None

    class _Service:
        store = _Store()

        def sample_jpeg(self, sample):
            calls.append(("jpeg", sample.identity))
            return b"\xff\xd8store"

    service = _Service()
    monkeypatch.setattr(platform_observations, "local_service", lambda: service)
    monkeypatch.setattr(consumer_mod, "camera_sources",
                        lambda _service, _address: {"front": object()})
    monkeypatch.setattr(server_obs, "_srv", lambda: SimpleNamespace(
        _system0_motion_addr=lambda: "mock:1"))
    monkeypatch.setattr(server_obs, "_observation_stream",
                        lambda: _Cache(error="frame not available"))
    monkeypatch.setattr(server_obs, "_look_ring", lambda: None)
    monkeypatch.setattr(server_obs, "_frame_ring", lambda: None)

    resolved = server_obs._resolve_frame_ref("camera_front", "epoch:9")
    assert resolved["source"] == "shared_store"
    assert resolved["jpeg"] == b"\xff\xd8store"
    assert calls[0][0] == "lookup" and calls[0][1] == "epoch:9"
    assert calls[1] == ("jpeg", "epoch:9")
