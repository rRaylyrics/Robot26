"""Compatibility validators for persisted speech configuration and task cards."""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


DEFAULT_ASR_CONFIG = {
    "asr_delivery_mode": "realtime",
    "asr_partial_mode": "ed",
    "asr_vad_backend": "fsmn",
    "asr_vad_max_end_silence_time": 800,
    "asr_vad_max_start_silence_time": 3000,
    "asr_vad_max_single_segment_time": 60000,
    "asr_vad_speech_noise_thres": 0.5,
    "asr_vad_sil_to_speech_time_thres": 150,
    "asr_vad_speech_to_sil_time_thres": 150,
}

ASR_CONFIG_KEYS = frozenset(DEFAULT_ASR_CONFIG)
_INT_BANDS = {
    "asr_vad_max_end_silence_time": (0, 10000),
    "asr_vad_max_start_silence_time": (0, 60000),
    "asr_vad_max_single_segment_time": (0, 300000),
    "asr_vad_sil_to_speech_time_thres": (0, 1000),
    "asr_vad_speech_to_sil_time_thres": (0, 1000),
}


class AsrConfigError(ValueError):
    """Invalid legacy speech configuration."""


def normalize_instance_url(raw: object) -> str | None:
    """Return a canonical HTTP(S) instance root.

    Operators commonly paste the demo URL shown in a browser, while SDK users
    paste ``wss://.../v1/ws``.  Both forms identify the same instance.
    """
    value = str(raw or "").strip()
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "ws", "wss") or not parsed.hostname:
        return None
    http_scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    path = parsed.path.rstrip("/")
    lowered = path.lower()
    for suffix in ("/demo", "/v1/ws", "/v1/capabilities"):
        if lowered.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    # Legacy cards may still carry the old HTTP endpoint form.
    if path.lower().endswith("/asr"):
        path = path[:-4].rstrip("/")
    return urlunsplit((http_scheme, parsed.netloc, path, "", ""))


def normalize_asr_config(raw: dict | None) -> dict:
    """Validate and fill the card/settings configuration sent to the SDK."""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise AsrConfigError("ASR 配置必须是 JSON 对象")
    unknown = sorted(set(raw) - ASR_CONFIG_KEYS)
    if unknown:
        raise AsrConfigError("ASR 配置含未知字段：" + "、".join(unknown))
    out = dict(DEFAULT_ASR_CONFIG)
    out.update({key: value for key, value in raw.items() if value is not None})

    delivery = str(out["asr_delivery_mode"]).strip().lower()
    if delivery not in ("realtime", "offline"):
        raise AsrConfigError("asr_delivery_mode 必须是 realtime 或 offline")
    out["asr_delivery_mode"] = delivery

    partial = str(out["asr_partial_mode"]).strip().lower()
    if partial not in ("ed", "ctc", "off"):
        raise AsrConfigError("asr_partial_mode 必须是 ed、ctc 或 off")
    out["asr_partial_mode"] = partial

    backend = str(out["asr_vad_backend"]).strip().lower()
    if backend not in ("fsmn", "tenvad", "none"):
        raise AsrConfigError("asr_vad_backend 必须是 fsmn、tenvad 或 none")
    out["asr_vad_backend"] = backend

    for key, (lo, hi) in _INT_BANDS.items():
        value = out[key]
        if isinstance(value, bool):
            raise AsrConfigError(f"{key} 必须是 [{lo}, {hi}] 内的整数")
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AsrConfigError(f"{key} 必须是 [{lo}, {hi}] 内的整数") from exc
        if isinstance(value, float) and value != parsed or not lo <= parsed <= hi:
            raise AsrConfigError(f"{key} 必须是 [{lo}, {hi}] 内的整数")
        out[key] = parsed

    noise = out["asr_vad_speech_noise_thres"]
    if isinstance(noise, bool):
        raise AsrConfigError("asr_vad_speech_noise_thres 必须是 [0, 1] 内的数值")
    try:
        noise = float(noise)
    except (TypeError, ValueError) as exc:
        raise AsrConfigError(
            "asr_vad_speech_noise_thres 必须是 [0, 1] 内的数值"
        ) from exc
    if not 0.0 <= noise <= 1.0:
        raise AsrConfigError("asr_vad_speech_noise_thres 必须是 [0, 1] 内的数值")
    out["asr_vad_speech_noise_thres"] = noise
    return out
