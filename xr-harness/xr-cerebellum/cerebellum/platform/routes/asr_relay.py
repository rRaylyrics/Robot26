#!/usr/bin/env python3
"""Persist task audio and recording markers for XR Brain voice input."""

import array
import json
import math
import os
import re
import sys
import threading
import time
from typing import Any

import asr_bridge

__all__ = [
    '_asr_audio_retain',
    '_asr_audio_retain_info',
    '_retained_audio_names',
    '_asr_capabilities_payload',
    '_asr_log_write',
    '_asr_marker_payload',
    '_asr_payload',
    '_asr_url',
    '_asr_used_write',
    '_normalize_asr_url',
]

# 语音调用台账的写入锁：本域自持（此前在 server.py 里只被这一族使用）。
_asr_log_lock = threading.Lock()

# 近乎无声的留存门槛（F13，2026-09-12 实测）：开麦首段录音的 PCM RMS 只有
# ~466/660（音频图还没接好就开录），正常说话 ~5k–10k。这种「录到了但没人说话」
# 的字节留着只会让回放多出一段听不出内容的录音（还会被识别成「嗯。」这类幻觉
# 文本），所以不落盘——台账里照记 level/silent，排障看得到。
_SILENT_PCM_RMS = 800
# 同一段说话的重复留存判定：两段录音的采集窗（按接收钟与时长倒推）重叠超过较短
# 那段的一半 → 同一次说话录了两遍（双标签页/双开麦各录一份），只保存一份。
_DUP_OVERLAP_RATIO = 0.5
# 已归属（被某条接管理由引用）的留存音频仍在盘上——归属判定读 run.json。
_RETAIN_TS_RE = re.compile(r"^asr_(\d+)\.(wav|webm|ogg|opus|mp3|m4a)$")


def _srv() -> Any:
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _asr_url():
    """Legacy UI setting. Transcription uses XR Brain."""
    return ""


def _normalize_asr_url(raw):
    return asr_bridge.normalize_instance_url(raw)


def _asr_capabilities_payload(url_override=None):
    return ({"ok": False, "error": "Use XR Brain Voice Input"}, 410)


def _asr_payload(audio, content_type, path="/asr", url_override=None, config_override=None):
    return ({"ok": False, "error": "Use XR Brain Voice Input"}, 410)


def _asr_log_write(task_id: str, name: str, record: dict) -> None:
    """逐 run 追加一行语音链路日志（best-effort：写失败只打印，不影响语音功能）。"""
    if not task_id or not _srv()._valid_task_id(task_id):
        return
    try:
        os.makedirs(_srv()._run_dir(task_id), exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _asr_log_lock:
            with open(_srv()._run_file(task_id, name), "a",
                      encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
    except OSError as exc:
        print(f"[asr-log] run {task_id}: {name} write failed: {exc}",
              flush=True)


def _asr_marker_payload(req, headers):
    """POST /asr/marker — 录音窗口边界上送（前端 voiceInput begin/end 各一次）。

    server 墙钟是主钟（客户端戳仅参考留档）：浏览器时钟不可信，回放对齐只认
    平台钟域。task_id 缺省取当前活动 run（纠偏/接管理由弹窗都只对活动任务开）。"""
    phase = str((req or {}).get("phase") or "").strip()
    if phase not in ("begin", "end"):
        return ({"ok": False,
                 "error": "phase 必须是 begin 或 end"}, 400)
    task_id = str((req or {}).get("task_id")
                  or headers.get("X-Task-Id", "") or "").strip()
    if not task_id:
        with _srv()._state_lock:
            task_id = str(_srv()._active.get("task_id") or "").strip()
    if not task_id or not _srv()._valid_task_id(task_id):
        return ({"ok": False, "error": "无法定位录音所属任务（无 task_id 且无活动 run）"}, 400)
    try:
        client_ms = int(float((req or {}).get("client_unix_ms") or 0))
    except (TypeError, ValueError, OverflowError):
        # 1e999/超长整数 → float inf → int(inf) 抛 OverflowError（既非
        # TypeError 也非 ValueError 子类）：畸形 client 戳同样只降级留档。
        client_ms = 0
    now_ms = int(time.time() * 1000)
    _asr_log_write(task_id, "asr_markers.jsonl", {
        "schema_version": 1,
        "timestamp_unix_ms": now_ms,
        "task_id": task_id,
        "phase": phase,
        "client_unix_ms": client_ms or None,
    })
    return ({"ok": True, "task_id": task_id, "phase": phase}, 200)


def _wav_pcm_stats(audio):
    """16bit PCM WAV → (时长秒, RMS)，其余形态 → None。

    只认最常见的 16bit PCM（前端留存与 FunASRNano 都走这个形态）；认不出的
    一律不猜——按原样留存，静音/重复判定不生效。"""
    if len(audio) < 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None
    pos = 12
    fmt = None
    data_off = None
    data_size = None
    while pos + 8 <= len(audio):
        chunk_id = audio[pos:pos + 4]
        size = int.from_bytes(audio[pos + 4:pos + 8], "little")
        body = pos + 8
        if chunk_id == b"fmt " and size >= 16 and body + 16 <= len(audio):
            fmt = (int.from_bytes(audio[body:body + 2], "little"),
                   int.from_bytes(audio[body + 2:body + 4], "little"),
                   int.from_bytes(audio[body + 4:body + 8], "little"),
                   int.from_bytes(audio[body + 14:body + 16], "little"))
        elif chunk_id == b"data":
            data_size = min(size, max(0, len(audio) - body))
            data_off = body
            break
        pos = body + size + (size & 1)
    if fmt is None or data_off is None or data_size is None:
        return None
    audio_format, channels, rate, bits = fmt
    if audio_format != 1 or bits != 16 or channels < 1 or rate <= 0:
        return None
    frames = data_size // (2 * channels)
    if frames <= 0:
        return None
    samples = array.array("h")
    samples.frombytes(audio[data_off:data_off + frames * 2 * channels])
    if sys.byteorder == "big":
        samples.byteswap()
    total = 0
    for value in samples:
        total += value * value
    return frames / float(rate), math.sqrt(total / float(len(samples)))


def _retained_audio_index(task_id, near_end_s=None, window_s=60.0):
    """本 run 已留存的音频 → [(name, end_s, seconds, rms)]（最好的努力，读失败=空）。

    near_end_s 给了就只看文件名时刻在 ±window_s 内的那些——只有采集时间挨得近的
    才可能重叠，没必要为一次上传把整个 run 的录音都读一遍。"""
    out = []
    try:
        audio_dir = os.path.join(_srv()._run_dir(task_id), "audio")
        names = sorted(os.listdir(audio_dir))
    except (OSError, ValueError):
        return out
    for name in names:
        match = _RETAIN_TS_RE.match(name)
        if not match:
            continue
        end_s = int(match.group(1)) / 1000.0
        if near_end_s is not None and abs(end_s - near_end_s) > window_s:
            continue
        stats = None
        try:
            with open(os.path.join(audio_dir, name), "rb") as handle:
                stats = _wav_pcm_stats(handle.read())
        except OSError:
            stats = None
        seconds, rms = stats if stats else (None, None)
        out.append((name, end_s, seconds, rms))
    return out


def _retained_audio_names(task_id, limit=40):
    """本 run 留存音频的文件名（新→旧）——接管理由挂靠音频用（不读内容）。"""
    try:
        audio_dir = os.path.join(_srv()._run_dir(task_id), "audio")
        names = [name for name in os.listdir(audio_dir)
                 if _RETAIN_TS_RE.match(name)]
    except (OSError, ValueError):
        return []
    names.sort(key=lambda name: int(_RETAIN_TS_RE.match(name).group(1)),
               reverse=True)
    return names[:limit]


def _duplicate_capture(task_id, received_ms, seconds):
    """找同一段说话的已留存录音（采集窗重叠 ≥ 较短那段的一半）→ (name, end_s)。

    双标签页/双开麦会让同一次说话被两个会话各录一份、各传一次；只保存一份。"""
    end_s = received_ms / 1000.0
    start_s = end_s - seconds
    best = None
    for name, peer_end, peer_seconds, peer_rms in _retained_audio_index(
            task_id, near_end_s=end_s):
        if not peer_seconds or peer_rms is None:
            continue
        overlap = min(end_s, peer_end) - max(start_s, peer_end - peer_seconds)
        shorter = min(seconds, peer_seconds)
        if shorter <= 0 or overlap / shorter < _DUP_OVERLAP_RATIO:
            continue
        if best is None or peer_end > best[1]:
            best = (name, peer_end)
    return best


def _asr_audio_retain_info(task_id, audio, content_type, received_ms):
    """留存决策 + 元信息：{"file", "level", "silent", "deduped"}。

    - 近乎无声（16bit PCM RMS < _SILENT_PCM_RMS）→ 不落盘（silent=True）；
    - 与已留存的另一份采集窗重叠（同一次说话录了两遍）→ 复用那份（deduped=名字），
      不再写第二份文件。"""
    info = {"file": None, "level": None, "silent": False, "deduped": None}
    if not task_id or not _srv()._valid_task_id(task_id) or not audio:
        return info
    if len(audio) > _srv().ASR_MAX_BYTES:
        return info  # 超过识别上限的体量不悄悄留存（与 413 语义同一把尺）
    ext = ".wav" if "wav" in str(content_type or "").lower() else ".webm"
    stats = _wav_pcm_stats(audio) if ext == ".wav" else None
    if stats is not None:
        seconds, rms = stats
        info["level"] = round(rms, 1)
        if rms < _SILENT_PCM_RMS:
            info["silent"] = True
            print(f"[asr-log] run {task_id}: 近乎无声的留存跳过"
                  f"（rms={rms:.0f} < {_SILENT_PCM_RMS}，{seconds:.1f}s）",
                  flush=True)
            return info
        peer = _duplicate_capture(task_id, received_ms, seconds)
        if peer is not None:
            info["file"] = f"audio/{peer[0]}"
            info["deduped"] = peer[0]
            print(f"[asr-log] run {task_id}: 同一次说话的重复留存复用 "
                  f"{peer[0]}（{seconds:.1f}s 采集窗重叠）", flush=True)
            return info
    name = f"asr_{int(received_ms)}{ext}"
    try:
        audio_dir = os.path.join(_srv()._run_dir(task_id), "audio")
        os.makedirs(audio_dir, exist_ok=True)
        with open(os.path.join(audio_dir, name), "wb") as handle:
            handle.write(audio)
        info["file"] = f"audio/{name}"
    except (OSError, ValueError) as exc:
        print(f"[asr-log] run {task_id}: audio retain failed: {exc}",
              flush=True)
    return info


def _asr_audio_retain(task_id, audio, content_type, received_ms):
    """原始录音字节原样落盘（与 ASR 服务是否配置/识别成败解耦——音频即数据，
    留存后可离线再处理）。返回包内相对名 audio/<file>，失败/超限 → None。

    只在批量 /asr 落盘：流式会话的切片是识别协议内部字节（无头 PCM 碎段，
    不是可播文件），整段音频由前端收尾后以「仅留存」形态再传一份（同样走
    /asr）。best-effort：写失败只打印，绝不影响识别主链路。

    F13：近乎无声的、以及同一次说话重复录制的，不写第二份（见
    _asr_audio_retain_info）；调用方要元信息时用后者。"""
    return _asr_audio_retain_info(task_id, audio, content_type, received_ms)["file"]


def _asr_used_write(task_id, *, path, audio_bytes, payload, code,
                    received_ms, returned_ms, audio_file=None, retained=False,
                    level=None, silent=False, deduped=None):
    """一次 /asr* 透传的台账行：识别结果、留存文件名与两端的平台时刻。

    audio_file = 留存音频的包内相对名（audio/xxx.wav，可经
    /recordings/<task>/audio/<file> 取回）；retained = 前端「识别关/未配
    地址」时只留存不识别的请求（ok=True 但无 text 是预期，不是失败）。
    level/silent = 16bit PCM 的 RMS 与「近乎无声未留存」标记；deduped = 本次
    与哪份已留存音频判为同一次说话（复用了它，没写第二份）。"""
    try:
        duration_ms = int(returned_ms - received_ms)
    except TypeError:
        duration_ms = None
    _asr_log_write(task_id, "asr_used.jsonl", {
        "schema_version": 1,
        "timestamp_unix_ms": returned_ms,
        "task_id": task_id,
        "path": path,
        "audio_bytes": int(audio_bytes or 0),
        "ok": bool(payload.get("ok")),
        "text": (payload.get("text") or None),
        "language": (payload.get("language") or None),
        "error": (payload.get("error") or None),
        "audio_file": audio_file,
        "retained": bool(retained),
        "http_status": int(code),
        "duration_ms": duration_ms,
        "level": level,
        "silent": bool(silent),
        "deduped": deduped,
    })
