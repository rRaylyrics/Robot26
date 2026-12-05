"""Focused regressions for the platform-local live preview capture.

These tests never open a device or media connection: a fake local service owns a
real ``Store``, and ``sample_jpeg`` records the exact ``Sample`` objects it was
asked to encode. They pin the narrow contract added to ``server_obs``:

* mixed WHEP receipt / RAP source clocks pair by preference and report
  ``receipt_only`` without relabeling either clock, and the resulting payload
  survives ``ObservationStreamCache`` as a displayable frame;
* the same source-clock skew and receipt-age bounds still fail explicitly;
* a frozen/unknown source timestamp is rejected before JPEG conversion even
  when its receipt is fresh;
* a local shared service never falls back to legacy ``GetObs``;
* a configured-but-unavailable shared platform fails closed;
* one-/two-camera descriptors keep their existing UI stream ids.
"""

import base64
import io
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import av
import numpy as np
import pytest
from PIL import Image

PLATFORM = Path(__file__).resolve().parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import server_obs  # noqa: E402
from cerebellum_robot import platform_observations as client  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from observation_cache import ObservationStreamCache  # noqa: E402
from observations.service import Service  # noqa: E402
from observations.store import SourceKey, Store  # noqa: E402

ADDRESS = "fixture:50055"


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _FakeService:
    """The smallest shared service surface camera_sources/Store need."""

    def __init__(self, cameras, *, clock):
        self.store = Store(clock=clock)
        self.description = pb.Description(
            protocol_version="2",
            runtime_id="preview-fixture",
            capabilities=[
                pb.CapabilityInstance(
                    instance_id=f"camera.{name}",
                    capability="rgb",
                    definition=pb.CapabilityDefinition(kind="observation"),
                )
                for name in cameras
            ],
        )
        self.epochs = {}
        self.ensure_calls = []
        self.jpeg_calls = []

    def describe(self, address, timeout=3):
        assert address == ADDRESS
        return self.description

    def ensure(self, address, target, timeout=3, *, rate_hz=None):
        key = SourceKey(address, target.instance_id, target.capability)
        if key not in self.epochs:
            self.epochs[key] = self.store.begin(key)
        self.ensure_calls.append(key)
        return key

    def sample_jpeg(self, sample, *, quality=95, max_dimension=0):
        self.jpeg_calls.append(sample)
        image = Image.new("RGB", (3, 2), (len(sample.identity) % 256, 10, 20))
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=80)
        return output.getvalue()

    def key(self, name):
        return SourceKey(ADDRESS, f"camera.{name}", "rgb")

    def publish(self, name, *, timestamp_ns, clock_id, timestamp_source, payload=b"sample"):
        key = self.key(name)
        epoch = self.epochs.setdefault(key, self.store.begin(key))
        sample = self.store.publish(
            key,
            epoch,
            payload,
            timestamp_ns=timestamp_ns,
            clock_id=clock_id,
            timestamp_source=timestamp_source,
            size=len(payload),
        )
        assert sample is not None
        return sample


def _install(monkeypatch, service, descriptors):
    monkeypatch.setattr(client, "_LOCAL", service)
    monkeypatch.delenv("CEREBELLUM_OBSERVATION_URL", raising=False)
    monkeypatch.setattr(
        server_obs,
        "_srv",
        lambda: SimpleNamespace(
            _system0_motion_addr=lambda: ADDRESS,
            _system0_camera_streams=lambda: descriptors,
            _CAMERA_VIEW_FIELDS=("camera_front", "camera_left", "camera_right"),
        ),
    )


def _forbidden_stub(*args, **kwargs):
    raise AssertionError("legacy GetObs must not run when the platform owns sources")


def _by_stream(payload):
    return {image["stream_id"]: image for image in payload["images"]}


def test_mixed_whep_and_rap_clocks_use_exact_shared_samples(monkeypatch):
    clock = _Clock()
    service = _FakeService(["front", "right"], clock=clock)
    # Both source stamps are fresh UNIX wall time, so the source-time gate and
    # ObservationStreamCache can accept the envelope. Only the clocks differ.
    now_ns = time.time_ns()
    front_stamp = now_ns
    right_stamp = now_ns - 20_000_000
    front = service.publish(
        "front",
        timestamp_ns=front_stamp,
        clock_id="platform.receipt",
        timestamp_source="receive_wallclock",
    )
    right = service.publish(
        "right",
        timestamp_ns=right_stamp,
        clock_id="desktop:unix",
        timestamp_source="header",
    )
    _install(
        monkeypatch,
        service,
        [
            {"id": "camera_front", "stream_id": "camera_front", "role": "head"},
            {"id": "camera_right", "stream_id": "camera_right", "role": "right_wrist"},
        ],
    )
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)

    payload = server_obs._capture_obs_payload()

    assert payload["error"] == ""
    assert payload["source"] == "platform_shared"
    assert payload["alignment_quality"] == "receipt_only"
    # Existing snapshot bounds stay in force; the advertised budget names only
    # the store wait, not nested JPEG conversion.
    assert payload["max_age_ms"] == 500
    assert payload["max_skew_ms"] == 100
    assert payload["source_timestamp_max_age_ms"] == 500
    assert "deadline_ms" not in payload
    assert 0 < payload["snapshot_wait_budget_ms"] <= 3000
    images = _by_stream(payload)
    assert set(images) == {"camera_front", "camera_right"}
    expected = {
        "camera_front": (front, "platform.receipt", "receive_wallclock"),
        "camera_right": (right, "desktop:unix", "header"),
    }
    for stream_id, (sample, clock_id, source) in expected.items():
        image = images[stream_id]
        assert image["frame_id"] == sample.identity
        assert image["timestamp_unix_ms"] == sample.timestamp_ns // 1_000_000
        assert image["clock_id"] == clock_id
        assert image["timestamp_source"] == source
        with Image.open(io.BytesIO(base64.b64decode(image["base64"]))) as decoded:
            assert decoded.format == "JPEG"
            assert decoded.size == (3, 2)
    # Pixels were encoded from those exact store samples, in descriptor order.
    assert [sample.identity for sample in service.jpeg_calls] == [
        front.identity, right.identity,
    ]
    assert service.jpeg_calls[0] is front
    assert service.jpeg_calls[1] is right

    # The same envelope must remain displayable through the cache the UI reads.
    cache = ObservationStreamCache(
        server_obs._capture_obs_payload, hz=1, max_age_s=0.75, enabled=False)
    cached = cache.get(force_fresh=True)
    assert cached["error"] == ""
    assert cached["cache"]["stale"] is False
    assert cached["cache"]["source"] == "direct_capture"
    assert cached["cache"]["age_ms"] < 750
    cached_images = _by_stream(cached)
    assert set(cached_images) == {"camera_front", "camera_right"}
    assert cached_images["camera_front"]["frame_id"] == front.identity
    assert cached_images["camera_right"]["frame_id"] == right.identity


def test_same_source_clock_skew_is_not_hidden_by_receipt_fallback(monkeypatch):
    clock = _Clock()
    service = _FakeService(["front", "right"], clock=clock)
    now_ns = time.time_ns()
    service.publish(
        "front",
        timestamp_ns=now_ns,
        clock_id="desktop:unix",
        timestamp_source="header",
    )
    service.publish(
        "right",
        # Both are fresh, but 200 ms apart exceeds the existing 100 ms skew.
        timestamp_ns=now_ns - 200_000_000,
        clock_id="desktop:unix",
        timestamp_source="header",
    )
    _install(
        monkeypatch,
        service,
        [
            {"id": "camera_front", "stream_id": "camera_front"},
            {"id": "camera_right", "stream_id": "camera_right"},
        ],
    )
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)
    # A failed alignment must fail on this attempt, not wait out the preview
    # deadline; production keeps the bounded deadline.
    monkeypatch.setattr(server_obs, "_LOCAL_PREVIEW_SNAPSHOT_TIMEOUT_S", 0.0)

    payload = server_obs._capture_obs_payload()

    assert payload["observation_id"] is None
    assert payload["images"] == []
    assert "alignment_unavailable" in payload["error"]
    assert service.jpeg_calls == []


def test_stale_receipt_age_is_explicit(monkeypatch):
    clock = _Clock()
    service = _FakeService(["front", "right"], clock=clock)
    now_ns = time.time_ns()
    service.publish(
        "front",
        timestamp_ns=now_ns,
        clock_id="platform.receipt",
        timestamp_source="receive_wallclock",
    )
    service.publish(
        "right",
        timestamp_ns=now_ns,
        clock_id="platform.receipt",
        timestamp_source="receive_wallclock",
    )
    _install(
        monkeypatch,
        service,
        [
            {"id": "camera_front", "stream_id": "camera_front"},
            {"id": "camera_right", "stream_id": "camera_right"},
        ],
    )
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)
    # The fake clock cannot advance the store's real condition wait, so make
    # the already-expired deadline immediate.
    monkeypatch.setattr(server_obs, "_LOCAL_PREVIEW_SNAPSHOT_TIMEOUT_S", 0.0)
    clock.advance(server_obs._LOCAL_PREVIEW_MAX_AGE_S + 0.25)

    payload = server_obs._capture_obs_payload()

    assert payload["observation_id"] is None
    assert payload["images"] == []
    assert "stale_or_no_new_sample" in payload["error"]
    assert service.jpeg_calls == []


@pytest.mark.parametrize("frozen_ns", [
    time.time_ns() - 2_000_000_000,
    0,
])
def test_frozen_source_timestamp_with_fresh_receipt_fails_before_jpeg(
        monkeypatch, frozen_ns):
    # The synthetic receipt clock never advances. Source freshness now waits
    # inside Store; use its zero-budget path for this rejection/encoding test.
    monkeypatch.setattr(server_obs, "_LOCAL_PREVIEW_SNAPSHOT_TIMEOUT_S", 0.0)
    clock = _Clock()
    service = _FakeService(["front", "right"], clock=clock)
    now_ns = time.time_ns()
    # The receipt clock is fresh (fake store clock does not advance), but one
    # source timestamp is old/unknown. This must not be relabeled or encoded.
    service.publish(
        "front",
        timestamp_ns=frozen_ns,
        clock_id="platform.receipt",
        timestamp_source="receive_wallclock",
    )
    service.publish(
        "right",
        timestamp_ns=now_ns,
        clock_id="desktop:unix",
        timestamp_source="header",
    )
    _install(
        monkeypatch,
        service,
        [
            {"id": "camera_front", "stream_id": "camera_front"},
            {"id": "camera_right", "stream_id": "camera_right"},
        ],
    )
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)

    payload = server_obs._capture_obs_payload()

    assert payload["observation_id"] is None
    assert payload["images"] == []
    assert "stale_source_timestamp" in payload["error"]
    assert service.jpeg_calls == []


def test_partial_descriptor_keeps_only_its_stream_id(monkeypatch):
    clock = _Clock()
    # The device exposes three sources; the selected descriptor owns one. The
    # preview must not add the two extra images the UI does not know about.
    service = _FakeService(["front", "left", "right"], clock=clock)
    sample = service.publish(
        "front",
        timestamp_ns=time.time_ns(),
        clock_id="desktop:unix",
        timestamp_source="header",
    )
    _install(
        monkeypatch,
        service,
        [{"id": "camera_front", "stream_id": "front_rgb", "role": "head"}],
    )
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)

    payload = server_obs._capture_obs_payload()

    assert payload["error"] == ""
    assert payload["alignment_quality"] == "source"
    assert len(payload["images"]) == 1
    image = payload["images"][0]
    assert image["stream_id"] == "front_rgb"
    assert image["frame_id"] == sample.identity
    assert image["clock_id"] == "desktop:unix"


def test_real_shared_service_encodes_the_chosen_samples(monkeypatch):
    front_pixels = np.arange(4 * 5 * 3, dtype=np.uint8).reshape(4, 5, 3)
    right_pixels = np.flip(front_pixels, axis=1).copy()
    front_frame = av.VideoFrame.from_ndarray(front_pixels, format="rgb24")
    right_frame = av.VideoFrame.from_ndarray(right_pixels, format="rgb24")
    receivers = []

    class Media:
        def __init__(self, urls, frame_observer):
            self.observer = frame_observer
            self.ready = set()
            receivers.append(self)

        def start(self):
            self.observer("camera.front", {
                "frame": front_frame,
                # Fresh receipt/source wall time; only the clock id is mixed.
                "timestamp_unix_ms": time.time_ns() // 1_000_000,
                "clock_id": "platform.receipt",
                "timestamp_source": "receive_wallclock",
            })
            self.ready.add("camera.front")

        def wait_some(self, timeout):
            return 0

        def stop(self):
            pass

    description = pb.Description(protocol_version="2", runtime_id="preview-fixture", capabilities=[
        pb.CapabilityInstance(instance_id="camera.front", capability="rgb",
                              definition=pb.CapabilityDefinition(kind="observation")),
        pb.CapabilityInstance(instance_id="camera.right_wrist", capability="rgb",
                              definition=pb.CapabilityDefinition(kind="observation")),
    ])
    device = SimpleNamespace(
        describe=lambda timeout: description,
        channel=SimpleNamespace(close=lambda: None),
    )
    service = Service(
        allowed=lambda: [ADDRESS],
        device_factory=lambda _: device,
        media_factory=Media,
        idle_timeout_s=30,
    )
    service._media_url = lambda key, capability: (
        "http://camera/whep" if key.instance == "camera.front" else None
    )
    right_key = SourceKey(ADDRESS, "camera.right_wrist", "rgb")
    right_epoch = service.store.begin(right_key)
    # Own the RAP source in the common store without opening a second reader.
    service.workers[right_key] = SimpleNamespace(join=lambda timeout: None)
    right_sample = service.store.publish(
        right_key,
        right_epoch,
        {"frame": right_frame},
        timestamp_ns=time.time_ns() - 20_000_000,
        clock_id="desktop:unix",
        timestamp_source="header",
    )
    assert right_sample is not None

    _install(
        monkeypatch,
        service,
        [
            {"id": "camera_front", "stream_id": "camera_front", "role": "head"},
            {"id": "camera_right", "stream_id": "camera_right", "role": "right_wrist"},
        ],
    )
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)
    try:
        payload = server_obs._capture_obs_payload()
        front_source = service.store.sources[SourceKey(ADDRESS, "camera.front", "rgb")]
        front_sample = front_source.samples[-1]
    finally:
        service.close()

    assert payload["error"] == ""
    assert payload["alignment_quality"] == "receipt_only"
    assert len(receivers) == 1
    assert service.stats["upstream_reads"] == 0
    images = _by_stream(payload)
    front_image = images["camera_front"]
    right_image = images["camera_right"]
    assert front_image["clock_id"] == "platform.receipt"
    assert front_image["timestamp_source"] == "receive_wallclock"
    assert front_image["timestamp_unix_ms"] == front_sample.timestamp_ns // 1_000_000
    assert front_image["frame_id"] == front_sample.identity
    assert right_image["frame_id"] == right_sample.identity
    assert right_image["clock_id"] == "desktop:unix"
    assert right_image["timestamp_source"] == "header"
    for image, frame in ((front_image, front_frame), (right_image, right_frame)):
        with Image.open(io.BytesIO(base64.b64decode(image["base64"]))) as decoded:
            assert decoded.format == "JPEG"
            assert decoded.size == (frame.width, frame.height)


def test_configured_shared_platform_without_local_service_fails_closed(monkeypatch):
    monkeypatch.setattr(client, "_LOCAL", None)
    monkeypatch.setenv("CEREBELLUM_OBSERVATION_URL", "http://127.0.0.1:1/observations")
    monkeypatch.setattr(server_obs, "_stub", _forbidden_stub)
    monkeypatch.setattr(
        server_obs, "_srv", lambda: pytest.fail("must not discover a private device")
    )

    payload = server_obs._capture_obs_payload()

    assert payload["observation_id"] is None
    assert payload["images"] == []
    assert "configured" in payload["error"]
    assert payload["source"] == "platform_shared"


def test_legacy_capture_only_when_platform_is_truly_unconfigured(monkeypatch):
    monkeypatch.setattr(client, "_LOCAL", None)
    monkeypatch.delenv("CEREBELLUM_OBSERVATION_URL", raising=False)
    image = SimpleNamespace(
        data=b"\x89PNG\r\n\x1a\nlegacy",
        frame_id="legacy-frame",
        timestamp_unix_ms=1234,
    )
    observation = SimpleNamespace(
        timestamp_unix_ms=1234,
        error="",
        camera_front=image,
    )
    stub = SimpleNamespace(GetObs=lambda request, timeout: observation)
    monkeypatch.setattr(server_obs, "_stub", lambda *args, **kwargs: (stub, 5.0))
    monkeypatch.setattr(
        server_obs,
        "_srv",
        lambda: SimpleNamespace(
            _system0_camera_streams=lambda: [{"id": "camera_front"}],
            _CAMERA_VIEW_FIELDS=("camera_front",),
        ),
    )

    payload = server_obs._capture_obs_payload()

    assert payload["observation_id"]
    assert payload["captured_at_unix_ms"] == 1234
    assert payload["images"] == [{
        "stream_id": "camera_front",
        "media_type": "image/png",
        "base64": base64.b64encode(image.data).decode("ascii"),
        "byte_length": len(image.data),
        "frame_id": "legacy-frame",
        "timestamp_unix_ms": 1234,
    }]


@pytest.mark.parametrize(('code','detail','loading'), [
    ('device_suspended','environment reset',True),
    ('device_reset_failed','environment reset failed',False),
    ('device_suspended','maintenance',False),
])
def test_only_inflight_reset_is_a_loading_envelope(monkeypatch, code, detail, loading):
    from observations.store import ObservationError
    monkeypatch.setattr(client, '_LOCAL', object())
    def fail(*args): raise ObservationError(code, detail)
    monkeypatch.setattr(server_obs, '_capture_platform_obs_payload', fail)
    payload = server_obs._capture_obs_payload()
    assert (payload.get('state') == 'loading') is loading
    assert bool(payload['error']) is (not loading)
    assert payload['images'] == [] and payload['observation_id'] is None

@pytest.mark.parametrize('code,detail,loading', [
    ('device_suspended', 'environment reset', True),
    ('device_reset_failed', 'environment reset failed', False),
    ('device_suspended', 'other ownership fence', False),
])
def test_robot_state_distinguishes_expected_reset_from_failures(monkeypatch, code, detail, loading):
    from observations.store import ObservationError
    def unavailable(*args, **kwargs):
        raise ObservationError(code, detail)
    host = SimpleNamespace(_snapshot=lambda: {}, _system0_execution_id=lambda: 'sim')
    monkeypatch.setattr(server_obs, '_srv', lambda: host)
    monkeypatch.setattr(server_obs, 'read_source', lambda host: None)
    monkeypatch.setattr(server_obs, '_stub', lambda: (SimpleNamespace(GetState=unavailable), 3))
    result = server_obs._state_payload()
    assert result['robot'] is None
    assert bool(result.get('robot_loading')) is loading
    assert bool(result.get('robot_error')) is not loading
