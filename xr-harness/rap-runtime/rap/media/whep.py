"""Shared cached-JPEG to WHEP bridge.

The module is deliberately adapter-neutral and side-effect free on import. It
does not import a GPU, renderer, simulator, ROS, OpenCV, protobuf, or any
adapter. A camera getter is expected to be a pure, non-consuming cached
get-latest callable; this bridge only reads it after an explicit ``start()``.

Public availability is factual and fail-closed: a valid cached source, a live
owned encoder that published complete frames in this generation, and a ready
MediaMTX API path with a valid video track. Browser track/decoded-frame/fps
observations are optional acceptance evidence, never a prerequisite for
startup, restart, reset, switching, or public availability.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "BrowserObservationError",
    "ConfigurationError",
    "FrameValidationError",
    "WhepBridge",
    "WhepBridgeError",
    "build_ffmpeg_argv",
]

_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HOST_CLOCK = re.compile(r"^host:[^:]+:unix$")
_BROWSER_OBSERVATION_KIND = "whep_browser_observation"
_BROWSER_OBSERVATION_TIME_SOURCE = "browser_decoded_video_track"
_STDERR_TAIL_BYTES = 4096
_STDERR_TAIL_CHARS = 1024
_STDERR_TAIL_LINES = 8
_STDERR_LINE_CHARS = 256
_STDERR_URL = re.compile(r"\b(?:rtsps?|https?)://[^\s\"'<>]+", re.IGNORECASE)
_STDERR_USERINFO = re.compile(r"\b[A-Za-z0-9._~%+-]+:[^\s/@]+@")
_STDERR_SECRET = re.compile(
    r"(?i)\b(password|passwd|token|secret|authorization)\s*[=:]\s*\S+"
)


class WhepBridgeError(RuntimeError):
    """Base error for bridge configuration and lifecycle failures."""


class ConfigurationError(WhepBridgeError):
    """Invalid URL, path, identifier or numeric configuration."""


class FrameValidationError(WhepBridgeError):
    """A getter value is not a usable cached JPEG frame."""


class BrowserObservationError(WhepBridgeError):
    """A browser observation is malformed or does not match the bridge."""


class _SourceReconfigured(WhepBridgeError):
    """The source metadata changed; the encoder generation must be replaced."""


@dataclass(frozen=True)
class _Frame:
    data: bytes
    timestamp_unix_ns: int
    width: int
    height: int
    clock_id: str
    time_source: str
    source_id: str | None
    runtime_id: str | None
    capture_sequence: Any
    frame_id: str | None
    signature: tuple[Any, ...]
    config_key: tuple[Any, ...]


@dataclass
class _StderrCapture:
    """Bounded stderr tail for exactly one encoder generation."""

    process: Any
    generation: str
    stop: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    tail: bytearray = field(default_factory=bytearray)
    thread: threading.Thread | None = None

    def append(self, chunk: bytes) -> None:
        with self.lock:
            self.tail.extend(chunk)
            overflow = len(self.tail) - _STDERR_TAIL_BYTES
            if overflow > 0:
                del self.tail[:overflow]

    def snapshot(self) -> str:
        with self.lock:
            raw = bytes(self.tail)
        return _sanitize_stderr(raw)


@dataclass
class _CameraState:
    camera_id: str
    getter: Callable[[], Mapping[str, Any] | None]
    path: str
    rtsp_url: str
    endpoint: str
    port: int
    process_lock: threading.RLock = field(default_factory=threading.RLock)
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    process: Any | None = None
    reaped: bool = True
    barrier: bool = False
    generation: str = ""
    generation_published_count: int = 0
    encoder_pid: int | None = None
    encoder_started_unix_ns: int | None = None
    encoder_stopped_unix_ns: int | None = None
    encoder_stderr_tail: str = ""
    encoder_stderr_generation: str | None = None
    stderr_capture: _StderrCapture | None = None
    source_ok: bool = False
    api_ready: bool = False
    api_video_ready: bool = False
    api_tracks: tuple[str, ...] = ()
    api_error: str = ""
    browser_observation: dict[str, Any] | None = None
    browser_observation_recorded_unix_ns: int | None = None
    capture_count: int = 0
    duplicate_count: int = 0
    published_count: int = 0
    dropped_count: int = 0
    last_error: str = ""
    last_stop_reason: str = ""
    last_stop_unix_ns: int | None = None
    stop_count: int = 0
    last_capture_timestamp_unix_ns: int | None = None
    last_publish_unix_ns: int | None = None
    last_write_duration_ms: float | None = None
    max_write_duration_ms: float = 0.0
    last_write_backpressure_ms: float | None = None
    backpressure_wait_count: int = 0
    last_backpressure_wait_ms: float | None = None
    max_backpressure_wait_ms: float = 0.0
    last_signature: tuple[Any, ...] | None = None
    last_config_key: tuple[Any, ...] | None = None
    last_frame: _Frame | None = None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _jpeg_bytes(value: Any) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise FrameValidationError("data must be JPEG bytes")
    data = bytes(value)
    stripped = data.rstrip(b"\x00\r\n\t ")
    if len(stripped) < 4 or not stripped.startswith(_JPEG_SOI):
        raise FrameValidationError("data is not a JPEG (missing SOI)")
    if not stripped.endswith(_JPEG_EOI):
        raise FrameValidationError("data is not a JPEG (missing EOI)")
    return data


def _sanitize_stderr(raw: bytes) -> str:
    """Return a short failure tail with URLs and secrets removed."""
    text = raw.decode("utf-8", "replace").replace("\x00", "")
    text = _STDERR_URL.sub("<url>", text)
    text = _STDERR_USERINFO.sub("<credentials>@", text)
    text = _STDERR_SECRET.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    lines = [
        line.strip()[:_STDERR_LINE_CHARS]
        for line in text.splitlines()
        if line.strip()
    ]
    return "\n".join(lines[-_STDERR_TAIL_LINES:])[-_STDERR_TAIL_CHARS:]


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise FrameValidationError(f"{name} must be a non-empty string")
    return value


def _optional_text(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, name)


def _normalize_frame(
    value: Any, *, bridge_runtime_id: str
) -> _Frame:
    if not isinstance(value, Mapping):
        raise FrameValidationError("frame must be a mapping")
    try:
        encoding = value["encoding"]
        data = _jpeg_bytes(value["data"])
        timestamp = value["timestamp_unix_ns"]
        width = value["width"]
        height = value["height"]
        clock_id = value["clock_id"]
        time_source = value["time_source"]
    except KeyError as exc:
        raise FrameValidationError(f"frame missing field: {exc.args[0]}") from None
    if encoding != "jpeg":
        raise FrameValidationError("encoding must be 'jpeg'")
    if not _is_int(timestamp) or timestamp <= 0:
        raise FrameValidationError("timestamp_unix_ns must be a positive integer")
    if not _is_int(width) or width <= 0:
        raise FrameValidationError("width must be a positive integer")
    if not _is_int(height) or height <= 0:
        raise FrameValidationError("height must be a positive integer")
    clock_id = _required_text(clock_id, "clock_id")
    time_source = _required_text(time_source, "time_source")
    source_id = _optional_text(value.get("source_id"), "source_id")
    runtime_id = _optional_text(value.get("runtime_id"), "runtime_id")
    frame_id = _optional_text(value.get("frame_id"), "frame_id")
    sequence = value.get("capture_sequence")
    if sequence is not None:
        if isinstance(sequence, bool) or not isinstance(sequence, (int, str)):
            raise FrameValidationError(
                "capture_sequence must be an integer or string"
            )
        if isinstance(sequence, str) and not sequence:
            raise FrameValidationError("capture_sequence must not be empty")
    source_identity = (runtime_id or bridge_runtime_id, source_id or "")
    if sequence is not None:
        signature: tuple[Any, ...] = ("seq", *source_identity, sequence)
    else:
        signature = ("timestamp", *source_identity, timestamp)
    config_key = (
        width,
        height,
        clock_id,
        time_source,
        runtime_id or bridge_runtime_id,
        source_id,
        frame_id,
    )
    return _Frame(
        data=data,
        timestamp_unix_ns=timestamp,
        width=width,
        height=height,
        clock_id=clock_id,
        time_source=time_source,
        source_id=source_id,
        runtime_id=runtime_id,
        capture_sequence=sequence,
        frame_id=frame_id,
        signature=signature,
        config_key=config_key,
    )


def _format_rate(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def build_ffmpeg_argv(
    ffmpeg_path: str, rtsp_url: str, fps: float, *, keyframe_interval_s: float = 2.0,
    repeat_headers: bool = False, source_paced: bool = False,
) -> list[str]:
    """Build the CPU libx264 JPEG-pipe command; never uses a shell."""
    if not isinstance(ffmpeg_path, str) or not ffmpeg_path:
        raise ConfigurationError("ffmpeg_path must be a non-empty string")
    if not isinstance(rtsp_url, str) or not rtsp_url.startswith("rtsp://"):
        raise ConfigurationError("rtsp_url must be an rtsp:// URL")
    if not _is_number(fps) or not 0 < float(fps) <= 240:
        raise ConfigurationError("fps must be in (0, 240]")
    rate = _format_rate(float(fps))
    if not _is_number(keyframe_interval_s) or not 0 < float(keyframe_interval_s) <= 2:
        raise ConfigurationError("keyframe_interval_s must be in (0, 2]")
    if not isinstance(repeat_headers, bool):
        raise ConfigurationError("repeat_headers must be a boolean")
    gop = max(1, int(round(float(fps) * float(keyframe_interval_s))))
    return [
        ffmpeg_path,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-framerate",
        rate,
        # image2pipe otherwise assigns sequential PTS from -framerate, so a
        # slow getter or write backpressure shortens video time instead of
        # reflecting elapsed wall time. Stamp each frame when ffmpeg reads it
        # and pass the resulting VFR timeline through. -vsync (not -fps_mode)
        # is used because the deployment ffmpeg is 4.4.x.
        "-use_wallclock_as_timestamps",
        "1",
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "baseline",
        "-bf",
        "0",
        "-g",
        str(gop),
        *(["-force_key_frames", f"expr:gte(t,n_forced*{keyframe_interval_s:g})"] if source_paced else []),
        *(["-x264-params", "repeat-headers=1"] if repeat_headers else []),
        "-crf",
        "23",
        "-vsync",
        "vfr",
        "-f",
        "rtsp",
        "-rtsp_transport",
        "tcp",
        rtsp_url,
    ]


def _parse_service_url(
    name: str, value: str, schemes: tuple[str, ...], default_port: int
) -> tuple[urllib.parse.SplitResult, int]:
    if not isinstance(value, str) or not value:
        raise ConfigurationError(f"{name} must be a non-empty URL")
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ConfigurationError(f"{name} has an invalid port: {exc}") from None
    if parsed.scheme not in schemes:
        raise ConfigurationError(
            f"{name} scheme must be one of {', '.join(schemes)}"
        )
    if not parsed.hostname:
        raise ConfigurationError(f"{name} must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigurationError(f"{name} must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ConfigurationError(f"{name} must not contain a query or fragment")
    if port is None:
        port = default_port
    if not 1 <= port <= 65535:
        raise ConfigurationError(f"{name} port must be in [1, 65535]")
    return parsed, port


def _safe_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ConfigurationError(
            f"{name} must match {_SAFE_ID.pattern} (no slash or traversal)"
        )
    return value


def _video_track(value: str) -> bool:
    lowered = value.lower()
    return any(
        token in lowered
        for token in ("h264", "avc", "vp8", "vp9", "av1", "video")
    )


class WhepBridge:
    """Cached JPEG -> ffmpeg -> MediaMTX RTSP -> WHEP endpoint bridge."""

    def __init__(
        self,
        *,
        cameras: Mapping[str, Callable[[], Mapping[str, Any] | None]],
        runtime_id: str,
        rtsp_base_url: str,
        whep_base_url: str,
        api_url: str,
        ffmpeg_path: str = "ffmpeg",
        fps: float = 15.0,
        keyframe_interval_s: float = 2.0,
        repeat_headers: bool = False,
        source_paced: bool = False,
        write_timeout_s: float | None = None,
        close_timeout_s: float = 3.0,
    ):
        if not isinstance(cameras, Mapping):
            raise ConfigurationError("cameras must be a mapping")
        self.runtime_id = _safe_id(runtime_id, "runtime_id")
        if not isinstance(ffmpeg_path, str) or not ffmpeg_path:
            raise ConfigurationError("ffmpeg_path must be a non-empty string")
        if not _is_number(fps) or not 0 < float(fps) <= 240:
            raise ConfigurationError("fps must be in (0, 240]")
        if not _is_number(keyframe_interval_s) or not 0 < float(keyframe_interval_s) <= 2:
            raise ConfigurationError("keyframe_interval_s must be in (0, 2]")
        if not isinstance(repeat_headers, bool):
            raise ConfigurationError("repeat_headers must be a boolean")
        if write_timeout_s is None:
            write_timeout_s = max(0.25, 2.0 / float(fps))
        if not _is_number(write_timeout_s) or float(write_timeout_s) <= 0:
            raise ConfigurationError("write_timeout_s must be positive")
        if not _is_number(close_timeout_s) or float(close_timeout_s) <= 0:
            raise ConfigurationError("close_timeout_s must be positive")

        rtsp, _ = _parse_service_url(
            "rtsp_base_url", rtsp_base_url, ("rtsp", "rtsps"), 8554
        )
        whep, whep_port = _parse_service_url(
            "whep_base_url", whep_base_url, ("http", "https"), 80
        )
        _parse_service_url("api_url", api_url, ("http", "https"), 80)
        del rtsp, whep

        self.rtsp_base_url = rtsp_base_url.rstrip("/")
        self.whep_base_url = whep_base_url.rstrip("/")
        self.api_url = api_url.rstrip("/")
        self.ffmpeg_path = ffmpeg_path
        self.fps = float(fps)
        self.keyframe_interval_s = float(keyframe_interval_s)
        self.repeat_headers = repeat_headers
        self.source_paced = source_paced
        self.write_timeout_s = float(write_timeout_s)
        self.close_timeout_s = float(close_timeout_s)
        self.clock_id = f"host:{socket.gethostname()}:unix"
        self._api_checked_at_unix_ns: int | None = None
        self._service_reachable = False
        self._service_error = ""
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._started = False
        self._closed = False
        self._bridge_generation = uuid.uuid4().hex
        self._publisher_counter = 0
        self._cameras: dict[str, _CameraState] = {}
        for camera_id, getter in cameras.items():
            camera = _safe_id(camera_id, "camera id")
            if not callable(getter):
                raise ConfigurationError(f"camera {camera!r} getter must be callable")
            path = f"rap/{self.runtime_id}/{camera}"
            rtsp_url = f"{self.rtsp_base_url}/{path}"
            endpoint = f"{self.whep_base_url}/{path}/whep"
            self._cameras[camera] = _CameraState(
                camera_id=camera,
                getter=getter,
                path=path,
                rtsp_url=rtsp_url,
                endpoint=endpoint,
                port=whep_port,
            )

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> dict[str, Any]:
        """Start the API monitor and one publisher thread per camera."""
        with self._lock:
            if self._closed:
                raise WhepBridgeError("bridge is closed; create a new instance")
            if self._started:
                return self._diagnostics()
            self._started = True
            self._stop_event = threading.Event()
            threads = [
                threading.Thread(
                    target=self._monitor,
                    name=f"whep-api-{self.runtime_id}",
                    daemon=True,
                )
            ]
            for camera in self._cameras:
                threads.append(
                    threading.Thread(
                        target=self._publish_loop,
                        args=(camera,),
                        name=f"whep-publish-{self.runtime_id}-{camera}",
                        daemon=True,
                    )
                )
            try:
                for thread in threads:
                    thread.start()
            except BaseException:
                self._stop_event.set()
                for thread in threads:
                    if thread.ident is not None:
                        thread.join(timeout=self.close_timeout_s)
                self._started = False
                raise
            self._threads = threads
            return self._diagnostics()

    def close(self) -> dict[str, Any]:
        """Cooperatively stop threads and reap every owned encoder."""
        with self._lock:
            self._closed = True
            self._stop_event.set()
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=self.close_timeout_s)
        with self._lock:
            self._started = False
        unreaped: list[str] = []
        errors: list[str] = []
        camera_report: dict[str, Any] = {}
        for camera, state in self._cameras.items():
            if state.process is not None:
                if not self._stop_encoder(state):
                    unreaped.append(camera)
                    errors.append(
                        f"{camera}: {state.last_error or 'encoder not reaped'}"
                    )
            camera_report[camera] = {
                "closed": state.process is None,
                "reaped": state.reaped,
                "barrier": state.barrier,
            }
        alive = [thread.name for thread in threads if thread.is_alive()]
        if alive:
            errors.append("threads still alive: " + ", ".join(alive))
        return {
            "closed": self._closed and not unreaped and not alive,
            "runtime_id": self.runtime_id,
            "unreaped": unreaped,
            "threads_alive": alive,
            "errors": errors,
            "cameras": camera_report,
        }

    # ---------------------------------------------------------------- health
    def diagnostics(self) -> dict[str, Any]:
        """Return a state snapshot without sockets, process starts or captures."""
        with self._lock:
            return self._diagnostics()

    def health(self) -> dict[str, Any]:
        """Alias for diagnostics()."""
        return self.diagnostics()

    def candidate_descriptors(self) -> list[dict[str, Any]]:
        """Expose candidate endpoints and factual availability gates."""
        with self._lock:
            return [self._descriptor(state, candidate=True) for state in self._cameras.values()]

    def stream_descriptors(self) -> list[dict[str, Any]]:
        """Return public descriptors for factually available cameras."""
        with self._lock:
            result = []
            for state in self._cameras.values():
                available, _ = self._availability(state)
                if available:
                    result.append(self._descriptor(state, candidate=False))
            return result

    def record_browser_observation(self, observation: Mapping[str, Any]) -> dict[str, Any]:
        """Store optional actual-browser evidence; never affects availability."""
        if not isinstance(observation, Mapping):
            raise BrowserObservationError("browser observation must be a mapping")
        with self._lock:
            camera_id = observation.get("camera_id")
            state = self._cameras.get(camera_id) if isinstance(camera_id, str) else None
            if state is None:
                raise BrowserObservationError("browser observation camera_id is not configured")
            problem = self._observation_problem(state, observation)
            if problem:
                raise BrowserObservationError(problem)
            state.browser_observation = dict(observation)
            state.browser_observation_recorded_unix_ns = time.time_ns()
            return {
                "accepted": True,
                "camera_id": state.camera_id,
                "endpoint": state.endpoint,
                "publisher_generation": state.generation,
                "verification_scope": "actual_browser_track_decoded_frames_fps",
                "availability_changed": False,
            }

    # ---------------------------------------------------------------- publishing
    def _monitor(self) -> None:
        while not self._stop_event.is_set():
            self._probe_api()
            self._stop_event.wait(1.0)

    def _probe_api(self) -> None:
        checked_at = time.time_ns()
        try:
            request = urllib.request.Request(
                f"{self.api_url}/v3/paths/list",
                headers={"Accept": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=1.0) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, Mapping):
                raise ValueError("MediaMTX API response is not an object")
            items = payload.get("items", [])
            if not isinstance(items, list):
                raise ValueError("MediaMTX API items is not a list")
            paths = {
                str(item.get("name", "")): item
                for item in items
                if isinstance(item, Mapping)
            }
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._service_reachable = False
                self._service_error = message
                self._api_checked_at_unix_ns = checked_at
                for state in self._cameras.values():
                    state.api_ready = False
                    state.api_video_ready = False
                    state.api_tracks = ()
                    state.api_error = f"MediaMTX API unavailable: {message}"
            return
        with self._lock:
            self._service_reachable = True
            self._service_error = ""
            self._api_checked_at_unix_ns = checked_at
            for state in self._cameras.values():
                item = paths.get(state.path)
                if item is None:
                    state.api_ready = False
                    state.api_video_ready = False
                    state.api_tracks = ()
                    state.api_error = "MediaMTX path is not present"
                    continue
                raw_tracks = item.get("tracks", [])
                tracks = (
                    tuple(str(track) for track in raw_tracks)
                    if isinstance(raw_tracks, (list, tuple))
                    else ()
                )
                ready = bool(item.get("ready", False))
                video = any(_video_track(track) for track in tracks)
                state.api_ready = ready
                state.api_video_ready = video
                state.api_tracks = tracks
                if not ready:
                    state.api_error = "MediaMTX path is not ready"
                elif not video:
                    state.api_error = "MediaMTX path has no video track"
                else:
                    state.api_error = ""

    def _publish_loop(self, camera: str) -> None:
        state = self._cameras[camera]
        period = 1.0 / self.fps
        backoff = 0.0
        while not self._stop_event.is_set():
            began = time.monotonic()
            if state.barrier:
                self._withdraw(
                    state, state.last_error or "encoder not reaped; replacement blocked"
                )
                self._stop_event.wait(min(2.0, max(0.25, period)))
                continue
            try:
                value = state.getter()
            except Exception as exc:
                self._withdraw(
                    state, f"source getter failed: {type(exc).__name__}: {exc}"
                )
                self._stop_encoder(state)
                backoff = self._backoff(backoff)
                self._stop_event.wait(backoff)
                continue
            if value is None:
                self._withdraw(state, "source returned None (no cached frame)")
                self._stop_encoder(state)
                backoff = min(max(0.05, backoff), 0.5)
                self._stop_event.wait(period)
                continue
            try:
                frame, duplicate = self._observe_frame(state, value)
            except _SourceReconfigured:
                self._withdraw(
                    state, "source configuration changed; restarting encoder"
                )
                self._stop_encoder(state)
                with self._lock:
                    state.last_frame = None
                    state.last_signature = None
                    state.last_config_key = None
                    state.browser_observation = None
                    state.browser_observation_recorded_unix_ns = None
                backoff = self._backoff(backoff)
                self._stop_event.wait(backoff)
                continue
            except FrameValidationError as exc:
                self._withdraw(state, str(exc))
                self._stop_encoder(state)
                backoff = self._backoff(backoff)
                self._stop_event.wait(backoff)
                continue
            if self._stop_event.is_set():
                break
            running = self._encoder_running(state)
            if self.source_paced and duplicate and running and state.generation_published_count:
                self._stop_event.wait(period)
                continue
            if not running:
                if state.process is not None:
                    self._stop_encoder(state)
                if not self._start_encoder(state):
                    backoff = self._backoff(backoff)
                    self._stop_event.wait(backoff)
                    continue
            process = state.process
            if process is None:
                backoff = self._backoff(backoff)
                self._stop_event.wait(backoff)
                continue
            try:
                self._write_all(state, process, frame.data)
            except Exception as exc:
                with self._lock:
                    state.dropped_count += 1
                    state.last_error = (
                        f"encoder write failed: {type(exc).__name__}: {exc}; "
                        f"write_wait_ms={(state.last_write_backpressure_ms or 0):.3f}"
                    )
                self._stop_encoder(state)
                backoff = self._backoff(backoff)
                self._stop_event.wait(backoff)
                continue
            with self._lock:
                state.published_count += 1
                state.generation_published_count += 1
                state.last_publish_unix_ns = time.time_ns()
                state.source_ok = True
                state.last_error = ""
            backoff = 0.0
            delay = period - (time.monotonic() - began)
            if delay > 0:
                self._stop_event.wait(delay)

    def _observe_frame(
        self, state: _CameraState, value: Any
    ) -> tuple[_Frame, bool]:
        frame = _normalize_frame(value, bridge_runtime_id=self.runtime_id)
        with self._lock:
            if (
                state.last_config_key is not None
                and frame.config_key != state.last_config_key
            ):
                raise _SourceReconfigured("frame source configuration changed")
            if (
                state.last_signature is not None
                and frame.signature == state.last_signature
                and state.last_frame is not None
            ):
                state.duplicate_count += 1
                state.source_ok = True
                return state.last_frame, True
            state.capture_count += 1
            state.source_ok = True
            state.last_signature = frame.signature
            state.last_config_key = frame.config_key
            state.last_frame = frame
            state.last_capture_timestamp_unix_ns = frame.timestamp_unix_ns
            return frame, False

    def _start_encoder(self, state: _CameraState) -> bool:
        with state.process_lock:
            if self._closed or self._stop_event.is_set():
                return False
            if state.barrier:
                with self._lock:
                    state.last_error = (
                        "previous encoder was not reaped; replacement blocked"
                    )
                return False
            existing = state.process
            if existing is not None and existing.poll() is None:
                return True
            if existing is not None:
                if not self._stop_encoder(state):
                    return False
            executable = shutil.which(self.ffmpeg_path)
            if not executable:
                with self._lock:
                    state.source_ok = False
                    state.last_error = f"ffmpeg not found: {self.ffmpeg_path}"
                return False
            with self._lock:
                self._publisher_counter += 1
                generation = (
                    f"{self._bridge_generation}:{state.camera_id}:"
                    f"{self._publisher_counter}"
                )
            argv = build_ffmpeg_argv(executable, state.rtsp_url, self.fps,
                                    keyframe_interval_s=self.keyframe_interval_s,
                                    repeat_headers=self.repeat_headers, source_paced=self.source_paced)
            try:
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    shell=False,
                    close_fds=True,
                )
            except OSError as exc:
                with self._lock:
                    state.source_ok = False
                    state.last_error = (
                        f"cannot start ffmpeg: {type(exc).__name__}: {exc}"
                    )
                return False
            if process.stdin is None:
                self._terminate_unowned(process)
                with self._lock:
                    state.source_ok = False
                    state.last_error = "ffmpeg stdin pipe unavailable"
                return False
            try:
                os.set_blocking(process.stdin.fileno(), False)
            except OSError as exc:
                self._terminate_unowned(process)
                with self._lock:
                    state.source_ok = False
                    state.last_error = f"cannot configure ffmpeg stdin: {exc}"
                return False
            with self._lock:
                state.process = process
                state.reaped = False
                state.barrier = False
                state.generation = generation
                state.generation_published_count = 0
                state.encoder_pid = process.pid
                state.encoder_started_unix_ns = time.time_ns()
                state.encoder_stopped_unix_ns = None
                state.browser_observation = None
                state.browser_observation_recorded_unix_ns = None
                state.source_ok = False
                state.last_error = ""
            self._start_stderr_capture(state, process, generation)
            if self._closed or self._stop_event.is_set():
                self._stop_encoder(state)
                return False
            return True

    def _start_stderr_capture(
        self, state: _CameraState, process: Any, generation: str
    ) -> None:
        stream = getattr(process, "stderr", None)
        if stream is None:
            with self._lock:
                state.stderr_capture = None
            return
        capture = _StderrCapture(process=process, generation=generation)
        thread = threading.Thread(
            target=self._drain_stderr,
            args=(stream, capture),
            name=f"whep-stderr-{self.runtime_id}-{state.camera_id}",
            daemon=True,
        )
        capture.thread = thread
        with self._lock:
            state.stderr_capture = capture
        thread.start()

    @staticmethod
    def _drain_stderr(stream: Any, capture: _StderrCapture) -> None:
        """Drain ffmpeg stderr into a bounded tail without blocking writers."""
        try:
            try:
                fd = stream.fileno()
                os.set_blocking(fd, False)
            except (OSError, ValueError):
                return
            while not capture.stop.is_set():
                try:
                    readable, _, _ = select.select([fd], [], [], 0.1)
                except (OSError, ValueError):
                    break
                if not readable:
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                capture.append(chunk)
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _finish_stderr(self, state: _CameraState, process: Any) -> None:
        capture = state.stderr_capture
        if capture is None or capture.process is not process:
            return
        capture.stop.set()
        thread = capture.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.05, min(0.5, self.close_timeout_s)))
        if thread is None or not thread.is_alive():
            stream = getattr(process, "stderr", None)
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        tail = capture.snapshot()
        if tail:
            with self._lock:
                state.encoder_stderr_tail = tail
                state.encoder_stderr_generation = capture.generation

    def _stderr_snapshot(self, state: _CameraState) -> tuple[str, str] | None:
        capture = state.stderr_capture
        if capture is not None:
            tail = capture.snapshot()
            if tail:
                return capture.generation, tail
        if state.encoder_stderr_tail:
            return (
                state.encoder_stderr_generation or "",
                _sanitize_stderr(state.encoder_stderr_tail.encode("utf-8", "replace")),
            )
        return None

    def _write_all(self, state: _CameraState, process: Any, data: bytes) -> None:
        with state.write_lock:
            if state.process is not process:
                raise BrokenPipeError("encoder was replaced")
            stdin = process.stdin
            if stdin is None or stdin.closed:
                raise BrokenPipeError("encoder stdin is closed")
            fd = stdin.fileno()
            view = memoryview(data)
            deadline = time.monotonic() + self.write_timeout_s
            write_started = time.monotonic()
            wait_ms = 0.0
            try:
                with self._lock:
                    state.last_write_backpressure_ms = 0.0
                while view:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("encoder stopped consuming JPEG frames")
                    wait_started = time.monotonic()
                    try:
                        _, writable, _ = select.select([], [fd], [], remaining)
                    except InterruptedError:
                        continue
                    waited = (time.monotonic() - wait_started) * 1000
                    wait_ms += waited
                    with self._lock:
                        state.last_write_backpressure_ms = wait_ms
                    if waited >= 1.0:
                        with self._lock:
                            state.backpressure_wait_count += 1
                            state.last_backpressure_wait_ms = waited
                            state.max_backpressure_wait_ms = max(
                                state.max_backpressure_wait_ms, waited)
                    if not writable:
                        raise TimeoutError("encoder stopped consuming JPEG frames")
                    try:
                        written = os.write(fd, view)
                    except BlockingIOError:
                        continue
                    except OSError as exc:
                        raise BrokenPipeError(str(exc)) from None
                    if written <= 0:
                        raise BrokenPipeError("encoder stdin closed")
                    view = view[written:]
            finally:
                elapsed_ms = (time.monotonic() - write_started) * 1000
                with self._lock:
                    state.last_write_duration_ms = elapsed_ms
                    state.max_write_duration_ms = max(
                        state.max_write_duration_ms, elapsed_ms)

    def _stop_encoder(self, state: _CameraState, *, reason="") -> bool:
        with state.process_lock:
            process = state.process
            if process is None:
                return True
            if reason:
                state.last_stop_reason = reason
            else:
                state.last_stop_reason = state.last_error or "encoder stopped"
            state.last_stop_unix_ns = time.time_ns()
            state.stop_count += 1
            # The writer owns stdin while it holds write_lock. Closing the fd
            # underneath it can let another Popen reuse the number and receive
            # stale JPEG bytes, so stop must synchronize before close. A writer
            # blocked on a full pipe is woken by terminating the process; the
            # remaining budget still bounds shutdown.
            started = time.monotonic()
            acquired = state.write_lock.acquire(
                timeout=min(0.25, self.close_timeout_s)
            )
            if not acquired:
                try:
                    process.terminate()
                except OSError:
                    pass
                remaining = self.close_timeout_s - (time.monotonic() - started)
                acquired = state.write_lock.acquire(timeout=max(0.0, remaining))
            if not acquired:
                with self._lock:
                    state.source_ok = False
                    state.encoder_stopped_unix_ns = time.time_ns()
                    state.process = process
                    state.reaped = False
                    state.barrier = True
                    state.last_error = (
                        "encoder writer did not stop; stdin close deferred; "
                        "replacement blocked"
                    )
                self._finish_stderr(state, process)
                return False
            try:
                stdin = process.stdin
                if stdin is not None:
                    try:
                        stdin.close()
                    except (OSError, ValueError):
                        pass
            finally:
                state.write_lock.release()
            if process.poll() is None:
                graceful = self._wait(process, min(0.25, self.close_timeout_s))
                if not graceful:
                    try:
                        process.terminate()
                    except OSError:
                        pass
                    graceful = self._wait(process, self.close_timeout_s)
                if not graceful:
                    try:
                        process.kill()
                    except OSError:
                        pass
                    graceful = self._wait(process, self.close_timeout_s)
            else:
                graceful = self._wait(process, 0.1)
            self._finish_stderr(state, process)
            with self._lock:
                state.source_ok = False
                state.encoder_stopped_unix_ns = time.time_ns()
                if graceful:
                    state.process = None
                    state.reaped = True
                    state.barrier = False
                else:
                    state.process = process
                    state.reaped = False
                    state.barrier = True
                    state.last_error = (
                        "encoder process did not exit after kill; "
                        "replacement blocked"
                    )
                return graceful

    def _terminate_unowned(self, process: Any) -> bool:
        stdin = process.stdin
        if stdin is not None:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            if not self._wait(process, self.close_timeout_s):
                try:
                    process.kill()
                except OSError:
                    pass
                reaped = self._wait(process, self.close_timeout_s)
            else:
                reaped = True
        else:
            reaped = self._wait(process, 0.1)
        stderr = getattr(process, "stderr", None)
        if stderr is not None:
            try:
                stderr.close()
            except (OSError, ValueError):
                pass
        return reaped

    @staticmethod
    def _wait(process: Any, timeout: float) -> bool:
        try:
            process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
        except OSError:
            return False

    @staticmethod
    def _backoff(current: float) -> float:
        return min(5.0, max(0.2, current * 2 if current else 0.2))

    @staticmethod
    def _withdraw(state: _CameraState, reason: str) -> None:
        state.source_ok = False
        state.last_error = reason

    # ---------------------------------------------------------------- availability
    def _diagnostics(self) -> dict[str, Any]:
        cameras: dict[str, Any] = {}
        for state in self._cameras.values():
            running = self._encoder_running(state)
            ready, reason = self._availability(state)
            if not self._started:
                camera_state = "not_started"
            elif state.barrier:
                camera_state = "barrier"
            elif ready:
                camera_state = "available"
            elif not state.source_ok:
                camera_state = "source_unavailable"
            elif not running:
                camera_state = "encoder_unavailable"
            elif not (state.api_ready and state.api_video_ready):
                camera_state = "api_unavailable"
            else:
                camera_state = "available"
            frame = state.last_frame
            stderr = self._stderr_snapshot(state)
            cameras[state.camera_id] = {
                "state": camera_state,
                "ready": ready,
                "reason": reason,
                "source_ok": state.source_ok,
                "encoder_running": running,
                "barrier": state.barrier,
                "generation": state.generation or None,
                "generation_published_count": state.generation_published_count,
                "encoder_stderr_generation": stderr[0] if stderr else None,
                "encoder_stderr_tail": stderr[1] if stderr else "",
                "api_ready": state.api_ready,
                "api_video_ready": state.api_video_ready,
                "api_tracks": list(state.api_tracks),
                "api_error": state.api_error,
                "browser_observation": (
                    dict(state.browser_observation)
                    if state.browser_observation is not None
                    else None
                ),
                "browser_observation_recorded_unix_ns": (
                    state.browser_observation_recorded_unix_ns
                ),
                "capture_count": state.capture_count,
                "duplicate_count": state.duplicate_count,
                "published_count": state.published_count,
                "dropped_count": state.dropped_count,
                "last_error": state.last_error,
                "last_stop_reason": state.last_stop_reason,
                "last_stop_unix_ns": state.last_stop_unix_ns,
                "stop_count": state.stop_count,
                "last_capture_timestamp_unix_ns": (
                    state.last_capture_timestamp_unix_ns
                ),
                "last_publish_unix_ns": state.last_publish_unix_ns,
                "write_timeout_s": self.write_timeout_s,
                "last_write_duration_ms": state.last_write_duration_ms,
                "max_write_duration_ms": state.max_write_duration_ms,
                "last_write_backpressure_ms": state.last_write_backpressure_ms,
                "backpressure_wait_count": state.backpressure_wait_count,
                "last_backpressure_wait_ms": state.last_backpressure_wait_ms,
                "max_backpressure_wait_ms": state.max_backpressure_wait_ms,
                "endpoint": state.endpoint,
                "last_frame": (
                    {
                        "timestamp_unix_ns": frame.timestamp_unix_ns,
                        "clock_id": frame.clock_id,
                        "time_source": frame.time_source,
                        "width": frame.width,
                        "height": frame.height,
                        "source_id": frame.source_id,
                        "runtime_id": frame.runtime_id,
                        "capture_sequence": frame.capture_sequence,
                        "frame_id": frame.frame_id,
                    }
                    if frame is not None
                    else None
                ),
            }
        return {
            "runtime_id": self.runtime_id,
            "clock_id": self.clock_id,
            "verification": "untested",
            "started": self._started,
            "closed": self._closed,
            "service": {
                "api_url": self.api_url,
                "reachable": self._service_reachable,
                "error": self._service_error,
                "checked_at_unix_ns": self._api_checked_at_unix_ns,
            },
            "cameras": cameras,
        }

    def _encoder_running(self, state: _CameraState) -> bool:
        process = state.process
        return process is not None and process.poll() is None

    def _availability(self, state: _CameraState) -> tuple[bool, str]:
        if not state.source_ok:
            return False, state.last_error or "source_unavailable"
        if state.barrier:
            return False, "encoder_not_reaped"
        if not self._encoder_running(state):
            return False, "encoder_not_running"
        if state.generation_published_count <= 0:
            return False, "no_frame_published"
        if not state.api_ready:
            return False, state.api_error or "mediamtx_path_not_ready"
        if not state.api_video_ready:
            return False, "mediamtx_path_has_no_video_track"
        return True, "available"

    def _observation_problem(
        self, state: _CameraState, observation: Mapping[str, Any] | None
    ) -> str:
        if observation is None:
            return "browser observation is missing"
        if not isinstance(observation, Mapping):
            return "browser observation must be a mapping"
        if observation.get("kind") != _BROWSER_OBSERVATION_KIND:
            return "browser observation kind mismatch"
        if observation.get("runtime_id") != self.runtime_id:
            return "browser observation runtime_id mismatch"
        if observation.get("camera_id") != state.camera_id:
            return "browser observation camera_id mismatch"
        if observation.get("endpoint") != state.endpoint:
            return "browser observation endpoint mismatch"
        if not state.generation or observation.get("publisher_generation") != state.generation:
            return "browser observation publisher_generation mismatch"
        if observation.get("video_track") is not True:
            return "browser observation video_track must be true"
        decoded = observation.get("decoded_frames")
        if not _is_int(decoded) or decoded < 1:
            return "browser observation decoded_frames must be a positive integer"
        fps = observation.get("fps")
        if not _is_number(fps) or float(fps) <= 0:
            return "browser observation fps must be positive"
        observed = observation.get("observed_at_unix_ns")
        if not _is_int(observed) or observed <= 0:
            return "browser observation observed_at_unix_ns must be positive"
        clock_id = observation.get("clock_id")
        if not isinstance(clock_id, str) or not _HOST_CLOCK.fullmatch(clock_id):
            return "browser observation clock_id must be host:<host>:unix"
        if observation.get("time_source") != _BROWSER_OBSERVATION_TIME_SOURCE:
            return "browser observation time_source mismatch"
        return ""

    def _descriptor(
        self, state: _CameraState, *, candidate: bool
    ) -> dict[str, Any]:
        ready, reason = self._availability(state)
        descriptor: dict[str, Any] = {
            "instance_id": state.camera_id,
            "endpoint": state.endpoint,
            "port": state.port,
            "transport": "whep",
            "encoding": "h264",
            "media_type": "application/sdp",
            "max_rate_hz": self.fps,
            "codecs": list(state.api_tracks),
            "ready": ready,
            "verification": "untested",
            "publisher_generation": state.generation or None,
        }
        if candidate:
            stderr = self._stderr_snapshot(state)
            descriptor.update(
                {
                    "reason": reason,
                    "publisher_ready": (
                        state.source_ok and self._encoder_running(state)
                    ),
                    "source_ok": state.source_ok,
                    "encoder_running": self._encoder_running(state),
                    "api_ready": state.api_ready,
                    "api_video_ready": state.api_video_ready,
                    "api_tracks": list(state.api_tracks),
                    "browser_observation_recorded": (
                        state.browser_observation is not None
                    ),
                    "capture_count": state.capture_count,
                    "published_count": state.published_count,
                }
            )
            if stderr:
                descriptor["encoder_stderr"] = {
                    "generation": stderr[0],
                    "tail": stderr[1],
                }
        return descriptor
