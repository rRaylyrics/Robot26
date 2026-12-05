"""Strict, side-effect-free loader for shared WHEP deployment configuration.

The loader only reads one explicit JSON file. It never imports an adapter, GPU,
renderer, simulator or SDK, and it never starts MediaMTX, ffmpeg, a publisher,
a socket probe or a configuration reload. Deployment identity (``runtime_id``)
and camera getters stay adapter-owned and are deliberately not accepted here.

Missing/disabled configuration is not an error: it returns no config and no
diagnostic. Invalid explicit configuration fails closed with a sanitized
diagnostic that never contains paths, URLs, credentials or document contents.
"""

from __future__ import annotations

import json
import math
import os
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

__all__ = ["MediaConfig", "MediaConfigLoad", "load_media_config"]

_ENV_KEY = "RAP_MEDIA_CONFIG"
_ALLOWED_KEYS = frozenset(
    {
        "enabled",
        "rtsp_base_url",
        "mediamtx_api_url",
        "whep_base_url",
        "ffmpeg_path",
        "fps",
        "write_timeout_s",
    }
)
_REQUIRED_URLS = (
    ("rtsp_base_url", ("rtsp", "rtsps")),
    ("mediamtx_api_url", ("http", "https")),
    ("whep_base_url", ("http", "https")),
)
_DEFAULT_FFMPEG_PATH = "ffmpeg"
_DEFAULT_FPS = 15.0
# Existing WhepBridge accepts 0 < fps <= 240; the loader must not admit a file
# that the real constructor would later reject.
_WHEP_MAX_FPS = 240.0


@dataclass(frozen=True)
class MediaConfig:
    """Validated deployment values for the existing ``WhepBridge`` options.

    Optional JSON fields are materialized with the constructor's own defaults;
    ``bridge_kwargs()`` always returns the full deployment subset. Runtime and
    camera values are not part of this object or its kwargs.
    """

    rtsp_base_url: str
    mediamtx_api_url: str
    whep_base_url: str
    ffmpeg_path: str = _DEFAULT_FFMPEG_PATH
    fps: float = _DEFAULT_FPS
    write_timeout_s: float | None = None

    def bridge_kwargs(self) -> dict[str, str | float]:
        """Return a fresh copy of the real deployment kwargs for ``WhepBridge``.

        Omit the optional write budget when it is absent so older deployments
        retain the bridge's own bounded default. This is never an unbounded wait.
        """
        result: dict[str, str | float] = {
            "rtsp_base_url": self.rtsp_base_url,
            "whep_base_url": self.whep_base_url,
            "api_url": self.mediamtx_api_url,
            "ffmpeg_path": self.ffmpeg_path,
            "fps": self.fps,
        }
        if self.write_timeout_s is not None:
            result["write_timeout_s"] = self.write_timeout_s
        return result


@dataclass(frozen=True)
class MediaConfigLoad:
    """A loaded config, or a sanitized media-only diagnostic."""

    config: MediaConfig | None
    diagnostic: str | None


def _load(config: MediaConfig | None, diagnostic: str | None) -> MediaConfigLoad:
    return MediaConfigLoad(config=config, diagnostic=diagnostic)


def _unconfigured() -> MediaConfigLoad:
    return _load(None, None)


def _invalid(message: str) -> MediaConfigLoad:
    return _load(None, f"media config: {message}")


def _url_problem(name: str, value: object, schemes: tuple[str, ...]) -> str | None:
    if not isinstance(value, str) or not value:
        return f"{name} must be a non-empty URL string"
    if any(character.isspace() or ord(character) < 0x20 for character in value):
        return f"{name} must be a URL without whitespace"
    try:
        parsed = urllib.parse.urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        username = parsed.username
        password = parsed.password
    except ValueError:
        return f"{name} must be a valid URL"
    if parsed.scheme not in schemes:
        allowed = " or ".join(f"{scheme}://" for scheme in schemes)
        return f"{name} must use {allowed}"
    if not host:
        return f"{name} must include a host"
    if username is not None or password is not None:
        return f"{name} must not contain credentials"
    if parsed.query or parsed.fragment or "?" in value or "#" in value:
        return f"{name} must not contain a query or fragment"
    if port is not None and not 1 <= port <= 65535:
        return f"{name} port must be in [1, 65535]"
    return None


def _parse_fps(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        fps = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(fps) or not 0 < fps <= _WHEP_MAX_FPS:
        return None
    return fps


def _parse_write_timeout(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        timeout = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(timeout) or not 0 < timeout <= 10:
        return None
    return timeout


def _parse(payload: dict[str, object]) -> MediaConfigLoad:
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        return _invalid("enabled must be a boolean")
    if not enabled:
        return _unconfigured()

    unknown = set(payload) - _ALLOWED_KEYS
    if unknown:
        allowed = ", ".join(sorted(_ALLOWED_KEYS))
        return _invalid(f"unknown configuration key (allowed: {allowed})")

    urls: dict[str, str] = {}
    for name, schemes in _REQUIRED_URLS:
        if name not in payload:
            return _invalid(f"{name} is required")
        problem = _url_problem(name, payload[name], schemes)
        if problem is not None:
            return _invalid(problem)
        urls[name] = cast(str, payload[name])

    ffmpeg_path = payload.get("ffmpeg_path", _DEFAULT_FFMPEG_PATH)
    if not isinstance(ffmpeg_path, str) or not ffmpeg_path:
        return _invalid("ffmpeg_path must be a non-empty string")

    fps = _parse_fps(payload.get("fps", _DEFAULT_FPS))
    if fps is None:
        return _invalid(
            "fps must be a finite number in (0, 240] "
            "(existing WhepBridge compatibility bound)"
        )

    timeout = None
    if "write_timeout_s" in payload:
        timeout = _parse_write_timeout(payload["write_timeout_s"])
        if timeout is None:
            return _invalid("write_timeout_s must be a finite number in (0, 10] seconds")

    return _load(
        MediaConfig(
            rtsp_base_url=urls["rtsp_base_url"],
            mediamtx_api_url=urls["mediamtx_api_url"],
            whep_base_url=urls["whep_base_url"],
            ffmpeg_path=ffmpeg_path,
            fps=fps,
            write_timeout_s=timeout,
        ),
        None,
    )


def load_media_config(
    path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> MediaConfigLoad:
    """Load ``path`` or ``$RAP_MEDIA_CONFIG`` without raising into control startup.

    An explicitly supplied ``path`` always wins over the environment. An absent
    environment variable, an empty path, or ``{"enabled": false}`` means
    "media not configured" and yields ``config=None``/``diagnostic=None``.
    Every missing-file, read, JSON, schema, type or URL problem yields
    ``config=None`` plus a sanitized diagnostic.
    """
    if path is None:
        source = os.environ if environ is None else environ
        try:
            value = source.get(_ENV_KEY)
        except Exception:
            return _invalid("RAP_MEDIA_CONFIG could not be read")
        if value is None or value == "":
            return _unconfigured()
        if not isinstance(value, str):
            return _invalid("RAP_MEDIA_CONFIG must be a path string")
        path = value
    elif isinstance(path, str) and path == "":
        return _unconfigured()

    try:
        config_path = Path(path)
    except (TypeError, ValueError):
        return _invalid("path must be a string or path")

    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _invalid("configuration file not found")
    except (OSError, UnicodeError):
        return _invalid("configuration file could not be read")

    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return _invalid("configuration file is not valid JSON")
    if not isinstance(payload, dict):
        return _invalid("configuration JSON must be an object")

    return _parse(payload)
