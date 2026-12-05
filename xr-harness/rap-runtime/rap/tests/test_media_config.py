"""Direct regression for the public WHEP config loader.

These tests read local JSON files only. They do not start MediaMTX, ffmpeg, a
publisher, a network probe or a browser, and they are not video acceptance.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from rap.media.config import MediaConfigLoad, load_media_config
from rap.media.whep import WhepBridge

SECRET = "s3cr3t-token-do-not-echo"
BASE = {
    "rtsp_base_url": "rtsp://127.0.0.1:19520",
    "mediamtx_api_url": "http://127.0.0.1:19620",
    "whep_base_url": "http://127.0.0.1:19580",
}
DEPLOYMENT_KEYS = {
    "rtsp_base_url",
    "whep_base_url",
    "api_url",
    "ffmpeg_path",
    "fps",
}


def config_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = dict(BASE)
    payload.update(overrides)
    return payload


def write_json(tmp_path: Path, payload: object, name: str = "media.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def load_payload(tmp_path: Path, payload: object) -> MediaConfigLoad:
    return load_media_config(write_json(tmp_path, payload))


def test_absent_or_empty_environment_is_unconfigured() -> None:
    assert load_media_config(environ={}) == MediaConfigLoad(None, None)
    assert load_media_config(environ={"RAP_MEDIA_CONFIG": ""}) == MediaConfigLoad(
        None, None
    )
    assert load_media_config("", environ={}) == MediaConfigLoad(None, None)


def test_disabled_json_is_unconfigured_without_validation(tmp_path: Path) -> None:
    path = write_json(
        tmp_path,
        {"enabled": False, "runtime_id": SECRET, "rtsp_base_url": f"rtsp://{SECRET}"},
    )
    assert load_media_config(path) == MediaConfigLoad(None, None)


def test_default_environment_path_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_json(tmp_path, config_payload())
    monkeypatch.setenv("RAP_MEDIA_CONFIG", str(path))
    loaded = load_media_config()
    assert loaded.diagnostic is None
    assert loaded.config is not None


def test_path_argument_wins_over_environment(tmp_path: Path) -> None:
    environment_path = write_json(
        tmp_path, config_payload(enabled=False), name="environment.json"
    )
    argument_path = write_json(
        tmp_path,
        config_payload(whep_base_url="http://127.0.0.1:19581"),
        name="argument.json",
    )
    loaded = load_media_config(
        argument_path, environ={"RAP_MEDIA_CONFIG": str(environment_path)}
    )
    assert loaded.config is not None
    assert loaded.config.whep_base_url == "http://127.0.0.1:19581"

    missing = tmp_path / "missing.json"
    loaded = load_media_config(
        missing, environ={"RAP_MEDIA_CONFIG": str(environment_path)}
    )
    assert loaded.config is None
    assert loaded.diagnostic


def test_valid_config_matches_actual_constructor_without_starting_publisher(
    tmp_path: Path,
) -> None:
    path = write_json(
        tmp_path,
        config_payload(ffmpeg_path="/usr/bin/ffmpeg", fps=12),
    )
    loaded = load_media_config(path)
    assert loaded.diagnostic is None
    config = loaded.config
    assert config is not None

    kwargs = config.bridge_kwargs()
    parameters = inspect.signature(WhepBridge.__init__).parameters
    assert set(kwargs) == DEPLOYMENT_KEYS
    assert set(kwargs) <= set(parameters)
    assert "runtime_id" not in kwargs
    assert "cameras" not in kwargs
    assert kwargs["rtsp_base_url"] == "rtsp://127.0.0.1:19520"
    assert kwargs["whep_base_url"] == "http://127.0.0.1:19580"
    assert kwargs["api_url"] == "http://127.0.0.1:19620"
    assert kwargs["ffmpeg_path"] == "/usr/bin/ffmpeg"
    assert kwargs["fps"] == 12.0

    bridge = WhepBridge(
        runtime_id="adapter-owned-runtime",
        cameras={"camera.front": lambda: None},
        **kwargs,
    )
    try:
        assert bridge.rtsp_base_url == "rtsp://127.0.0.1:19520"
        assert bridge.api_url == "http://127.0.0.1:19620"
        assert bridge.whep_base_url == "http://127.0.0.1:19580"
        assert bridge.ffmpeg_path == "/usr/bin/ffmpeg"
        assert bridge.fps == 12.0
        assert bridge.diagnostics()["started"] is False
    finally:
        bridge.close()


def test_minimal_config_uses_constructor_defaults(tmp_path: Path) -> None:
    loaded = load_payload(tmp_path, config_payload(enabled=True))
    assert loaded.config is not None
    assert loaded.config.bridge_kwargs() == {
        "rtsp_base_url": "rtsp://127.0.0.1:19520",
        "whep_base_url": "http://127.0.0.1:19580",
        "api_url": "http://127.0.0.1:19620",
        "ffmpeg_path": "ffmpeg",
        "fps": 15.0,
    }


def test_loader_does_not_resolve_ffmpeg_or_touch_network(tmp_path: Path) -> None:
    loaded = load_payload(
        tmp_path,
        config_payload(ffmpeg_path="/definitely/not/an/installed/ffmpeg"),
    )
    assert loaded.config is not None
    assert loaded.config.ffmpeg_path == "/definitely/not/an/installed/ffmpeg"


def test_missing_and_unreadable_files_are_sanitized(tmp_path: Path) -> None:
    missing = tmp_path / f"{SECRET}.json"
    loaded = load_media_config(missing)
    assert loaded.config is None
    assert loaded.diagnostic
    assert SECRET not in loaded.diagnostic
    assert str(missing) not in loaded.diagnostic

    directory = tmp_path / "directory.json"
    directory.mkdir()
    loaded = load_media_config(directory)
    assert loaded.config is None
    assert loaded.diagnostic
    assert str(directory) not in loaded.diagnostic


def test_invalid_json_is_sanitized(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text(
        f'{{"rtsp_base_url": "rtsp://user:{SECRET}@127.0.0.1:19520", "fps":',
        encoding="utf-8",
    )
    loaded = load_media_config(path)
    assert loaded.config is None
    assert loaded.diagnostic
    assert SECRET not in loaded.diagnostic
    assert "rtsp://" not in loaded.diagnostic
    assert str(path) not in loaded.diagnostic


@pytest.mark.parametrize("text", ["[]", "null", '"configuration"', "42"])
def test_non_object_json_is_rejected(tmp_path: Path, text: str) -> None:
    path = tmp_path / "media.json"
    path.write_text(text, encoding="utf-8")
    loaded = load_media_config(path)
    assert loaded.config is None
    assert loaded.diagnostic


@pytest.mark.parametrize(
    "key", ["runtime_id", "cameras", "token", SECRET]
)
def test_unknown_keys_are_rejected_without_echoing_values(
    tmp_path: Path, key: str
) -> None:
    loaded = load_payload(tmp_path, config_payload(**{key: SECRET}))
    assert loaded.config is None
    assert loaded.diagnostic
    assert SECRET not in loaded.diagnostic


@pytest.mark.parametrize("enabled", [0, 1, "true", "false", None])
def test_enabled_must_be_a_boolean(tmp_path: Path, enabled: object) -> None:
    loaded = load_payload(tmp_path, config_payload(enabled=enabled))
    assert loaded.config is None
    assert loaded.diagnostic
    assert "enabled" in loaded.diagnostic


@pytest.mark.parametrize("missing", [name for name, _ in BASE.items()])  # type: ignore[attr-defined]
def test_each_essential_url_is_required(tmp_path: Path, missing: str) -> None:
    payload = config_payload()
    del payload[missing]
    loaded = load_payload(tmp_path, payload)
    assert loaded.config is None
    assert loaded.diagnostic
    assert missing in loaded.diagnostic


def _invalid_url_cases() -> list[tuple[str, object]]:
    return [
        ("rtsp_base_url", "http://127.0.0.1:19520"),
        ("whep_base_url", "rtsp://127.0.0.1:19580"),
        ("mediamtx_api_url", f"http://user:{SECRET}@127.0.0.1:19620"),
        ("whep_base_url", f"http://127.0.0.1:19580/live?token={SECRET}"),
        ("mediamtx_api_url", "http://127.0.0.1:19620/#fragment"),
        ("whep_base_url", "http://127.0.0.1:19580/#"),
        ("mediamtx_api_url", "http://127.0.0.1:19620?"),
        ("rtsp_base_url", "rtsp://"),
        ("whep_base_url", "http://127.0.0.1:99999"),
        ("mediamtx_api_url", 19620),
        ("rtsp_base_url", "rtsp://127.0.0.1:19520/a b"),
        ("rtsp_base_url", ""),
    ]


@pytest.mark.parametrize(("field", "value"), _invalid_url_cases())
def test_invalid_urls_fail_closed_without_leaking(
    tmp_path: Path, field: str, value: object
) -> None:
    loaded = load_payload(tmp_path, config_payload(**{field: value}))
    assert loaded.config is None
    assert loaded.diagnostic
    assert SECRET not in loaded.diagnostic
    assert "127.0.0.1" not in loaded.diagnostic
    if isinstance(value, str) and value:
        assert value not in loaded.diagnostic


@pytest.mark.parametrize("value", ["", None, 15, [], {"path": "ffmpeg"}])
def test_ffmpeg_path_must_be_a_non_empty_string(
    tmp_path: Path, value: object
) -> None:
    loaded = load_payload(tmp_path, config_payload(ffmpeg_path=value))
    assert loaded.config is None
    assert loaded.diagnostic
    assert "ffmpeg_path" in loaded.diagnostic


@pytest.mark.parametrize("value", [0, -1, True, "15", [], {"fps": 15}])
def test_fps_must_be_a_number(tmp_path: Path, value: object) -> None:
    loaded = load_payload(tmp_path, config_payload(fps=value))
    assert loaded.config is None
    assert loaded.diagnostic
    assert "fps" in loaded.diagnostic


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e400", "0", "-1"])
def test_fps_must_be_finite_and_positive(tmp_path: Path, token: str) -> None:
    path = tmp_path / "media.json"
    path.write_text(
        json.dumps(config_payload())[:-1] + f', "fps": {token}}}', encoding="utf-8"
    )
    loaded = load_media_config(path)
    assert loaded.config is None
    assert loaded.diagnostic
    assert "fps" in loaded.diagnostic


@pytest.mark.parametrize("fps", [0.5, 15])
def test_fps_accepts_finite_positive_values_below_constructor_bound(
    tmp_path: Path, fps: float
) -> None:
    loaded = load_payload(tmp_path, config_payload(fps=fps))
    assert loaded.diagnostic is None
    assert loaded.config is not None
    assert loaded.config.fps == float(fps)


def test_fps_boundary_matches_existing_whepbridge_constructor(tmp_path: Path) -> None:
    loaded = load_payload(tmp_path, config_payload(fps=240))
    assert loaded.diagnostic is None
    assert loaded.config is not None

    bridge = WhepBridge(
        runtime_id="adapter-owned-runtime",
        cameras={"camera.front": lambda: None},
        **loaded.config.bridge_kwargs(),
    )
    try:
        assert bridge.fps == 240.0
        assert bridge.diagnostics()["started"] is False
    finally:
        bridge.close()


@pytest.mark.parametrize("fps", [240.0001, 300, 1000])
def test_fps_above_existing_constructor_bound_is_rejected(
    tmp_path: Path, fps: float
) -> None:
    loaded = load_payload(tmp_path, config_payload(fps=fps))
    assert loaded.config is None
    assert loaded.diagnostic
    assert "fps" in loaded.diagnostic
    assert "240" in loaded.diagnostic
    assert str(fps) not in loaded.diagnostic
    assert SECRET not in loaded.diagnostic


def test_write_timeout_is_an_explicit_bounded_deployment_option(tmp_path: Path) -> None:
    loaded = load_payload(tmp_path, config_payload(fps=30, write_timeout_s=1.0))
    assert loaded.diagnostic is None
    assert loaded.config is not None
    kwargs = loaded.config.bridge_kwargs()
    assert kwargs["write_timeout_s"] == 1.0
    bridge = WhepBridge(runtime_id="rt", cameras={"cam": lambda: None}, **kwargs)
    assert bridge.write_timeout_s == 1.0
    assert bridge.fps == 30.0


@pytest.mark.parametrize("value", [0, -1, 10.01, True, None, "1", [], float("nan"), float("inf")])
def test_write_timeout_rejects_unbounded_or_invalid_values(tmp_path: Path, value: object) -> None:
    loaded = load_payload(tmp_path, config_payload(write_timeout_s=value))
    assert loaded.config is None
    assert loaded.diagnostic is not None
    assert "write_timeout_s" in loaded.diagnostic


def test_bridge_kwargs_are_copied_and_cannot_inject_identity(tmp_path: Path) -> None:
    loaded = load_payload(tmp_path, config_payload())
    assert loaded.config is not None
    config = loaded.config

    with pytest.raises(FrozenInstanceError):
        config.fps = 1.0  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        loaded.config = None  # type: ignore[misc]

    first = config.bridge_kwargs()
    first["runtime_id"] = "injected"  # type: ignore[assignment]
    first["cameras"] = {"camera.front": lambda: None}  # type: ignore[assignment]
    first["fps"] = 1.0

    second = config.bridge_kwargs()
    assert set(second) == DEPLOYMENT_KEYS
    assert second["fps"] == 15.0
    assert "runtime_id" not in second
    assert "cameras" not in second


def test_invalid_path_or_environment_value_never_raises() -> None:
    assert load_media_config(123).diagnostic  # type: ignore[arg-type]
    loaded = load_media_config(environ={"RAP_MEDIA_CONFIG": 123})  # type: ignore[dict-item]
    assert loaded.config is None
    assert loaded.diagnostic
    assert "123" not in loaded.diagnostic
