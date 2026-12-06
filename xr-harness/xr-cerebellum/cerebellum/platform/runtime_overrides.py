#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run-local, compare-and-swap runtime overrides.

The platform starts a motion loop and one watcher process for a task.  Restarting
those processes merely to change a model endpoint or a judge prompt creates a
large and avoidable hand-off window.  This module is the tiny file contract
shared by the HTTP server and the child processes instead:

* the server owns the document and writes it atomically under a side-car flock;
* readers reload it at cycle/judge boundaries;
* every update carries a monotonic ``revision`` and may use CAS;
* values are deliberately transport-neutral.  The server validates registry
  ids and capability-specific fields; child processes only consume the fields
  they understand and ignore the rest.

No server, robot, or third-party imports are required, so a motion/watcher
subprocess can safely import this module in the minimal runtime image.
"""

from __future__ import annotations

import contextlib
import copy
import file_lock
import json
import os
import tempfile
import time


RUNTIME_SCHEMA_VERSION = 1
MAX_RUNTIME_TEXT = 500
MAX_RUNTIME_PROFILE_BYTES = 64 * 1024


class RuntimeOverrideError(ValueError):
    """Malformed or unsafe runtime override."""


class RuntimeRevisionConflict(RuntimeOverrideError):
    """CAS mismatch while editing a run-local override document."""

    def __init__(self, expected, actual):
        self.expected = int(expected)
        self.actual = int(actual)
        super().__init__(
            f"runtime override revision conflict: expected {self.expected}, "
            f"current {self.actual}"
        )


def lock_path(path) -> str:
    value = os.fspath(path)
    return value[:-5] + ".lock" if value.endswith(".json") else value + ".lock"


@contextlib.contextmanager
def locked(path):
    sidecar = lock_path(path)
    parent = os.path.dirname(os.path.abspath(sidecar))
    os.makedirs(parent, exist_ok=True)
    with open(sidecar, "a", encoding="utf-8") as handle:
        file_lock.flock(handle, file_lock.LOCK_EX)
        try:
            yield
        finally:
            file_lock.flock(handle, file_lock.LOCK_UN)


def _read_unlocked(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def load(path):
    """Best-effort reader.  Corrupt/missing files return ``None``."""
    value = _read_unlocked(path)
    if not isinstance(value, dict):
        return None
    try:
        schema = int(value.get("schema_version", RUNTIME_SCHEMA_VERSION))
    except (TypeError, ValueError):
        return None
    if schema != RUNTIME_SCHEMA_VERSION:
        return None
    try:
        value["revision"] = max(0, int(value.get("revision") or 0))
    except (TypeError, ValueError):
        value["revision"] = 0
    return value


def revision(document) -> int:
    try:
        return max(0, int(document.get("revision") or 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _write_unlocked(path, document):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".runtime-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _clean_text(value, name, limit=MAX_RUNTIME_TEXT):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise RuntimeOverrideError(f"{name} 必须是字符串")
    text = value.strip()
    if len(text) > limit:
        raise RuntimeOverrideError(f"{name} 过长（≤{limit} 字符）")
    return text


def _clean_bool(value, name):
    if not isinstance(value, bool):
        raise RuntimeOverrideError(f"{name} 必须是布尔值")
    return value


def _clean_states(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",") if part.strip()]
    if not isinstance(value, (list, tuple)):
        raise RuntimeOverrideError("watcher_states 必须是字符串数组")
    result = []
    for item in value:
        text = _clean_text(item, "watcher_states[]", 32).lower()
        if text and text not in result:
            result.append(text)
    if len(result) > 8:
        raise RuntimeOverrideError("watcher_states 最多 8 项")
    return result or None


def _clean_profile(value):
    if value in (None, ""):
        return None
    if not isinstance(value, dict):
        raise RuntimeOverrideError("vla_profile 必须是 JSON 对象")
    # JSON round-trip both bounds nested values and detaches caller-owned data.
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise RuntimeOverrideError("vla_profile 不是合法 JSON") from exc
    if len(encoded.encode("utf-8")) > MAX_RUNTIME_PROFILE_BYTES:
        raise RuntimeOverrideError(
            f"vla_profile 过大（≤{MAX_RUNTIME_PROFILE_BYTES} bytes）"
        )
    return json.loads(encoded)


def sanitize_patch(patch, *, base=None, task_id=None, updated_by="runtime-api"):
    """Normalize a flat patch and merge it into ``base``.

    The accepted names intentionally mirror ``POST /run`` and the control-plane
    envelope.  A nested ``vla``/``watcher`` object is accepted as a convenience,
    but is flattened to the canonical keys in the persisted document.  Unknown
    keys are retained under ``metadata`` only when explicitly supplied there;
    this keeps future clients forward-compatible without letting arbitrary keys
    silently become executable settings.
    """
    if not isinstance(patch, dict):
        raise RuntimeOverrideError("runtime patch 必须是 JSON 对象")
    output = copy.deepcopy(base) if isinstance(base, dict) else {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "revision": 0,
    }
    output["schema_version"] = RUNTIME_SCHEMA_VERSION
    if task_id is not None:
        output["task_id"] = _clean_text(task_id, "task_id", 128)
    if updated_by is not None:
        output["updated_by"] = _clean_text(str(updated_by), "updated_by", 128) or "runtime-api"

    merged = dict(patch)
    for section in ("vla", "watcher"):
        nested = merged.pop(section, None)
        if nested is not None:
            if not isinstance(nested, dict):
                raise RuntimeOverrideError(f"{section} 必须是 JSON 对象")
            merged.update(nested)

    aliases = {
        "backend": "vla_backend",
        "backend_id": "vla_backend",
        "uri": "vla_uri",
        "profile": "vla_profile",
        "watcher": "watcher_scheme",
        "scheme": "watcher_scheme",
        "backend_scheme": "watcher_backend",
        "states": "watcher_states",
    }
    for source, target in aliases.items():
        if source in merged and target not in merged:
            merged[target] = merged[source]

    text_fields = {
        "vla_backend": 128,
        "vla_uri": 2048,
        "vla_transport": 64,
        "vla_image_passing_mode": 64,
        "watcher_scheme": 128,
        "watcher_backend": 64,
        "watcher_type": 32,
        "vlm_base_url": 2048,
        "vlm_model": 256,
    }
    for key, limit in text_fields.items():
        if key in merged:
            value = merged[key]
            # null explicitly clears an override; all other values are strict.
            output[key] = "" if value is None else _clean_text(value, key, limit)

    if "vla_profile" in merged:
        output["vla_profile"] = _clean_profile(merged["vla_profile"])
    if "watcher_params" in merged:
        params = merged["watcher_params"]
        if params is None:
            output["watcher_params"] = {}
        elif not isinstance(params, dict):
            raise RuntimeOverrideError("watcher_params 必须是 JSON 对象")
        else:
            try:
                encoded = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise RuntimeOverrideError("watcher_params 不是合法 JSON") from exc
            if len(encoded.encode("utf-8")) > MAX_RUNTIME_PROFILE_BYTES:
                raise RuntimeOverrideError("watcher_params 过大")
            output["watcher_params"] = json.loads(encoded)
    if "watcher_states" in merged:
        output["watcher_states"] = _clean_states(merged["watcher_states"])
    for key in ("skip_first_step", "rtc", "thinking", "thinking_judge",
                "enforce_stop"):
        if key in merged:
            output[key] = None if merged[key] is None else _clean_bool(merged[key], key)
    for key in ("judge_interval_s", "confirm_n"):
        if key not in merged or merged[key] is None:
            continue
        try:
            value = float(merged[key]) if key != "confirm_n" else int(merged[key])
        except (TypeError, ValueError) as exc:
            raise RuntimeOverrideError(f"{key} 必须是数字") from exc
        if key == "judge_interval_s" and not 0.1 <= value <= 30:
            raise RuntimeOverrideError("judge_interval_s 必须在 [0.1, 30]")
        if key == "confirm_n" and not 1 <= value <= 20:
            raise RuntimeOverrideError("confirm_n 必须在 [1, 20]")
        output[key] = value
    if "metadata" in merged:
        metadata = merged["metadata"]
        if metadata is None:
            output["metadata"] = {}
        elif not isinstance(metadata, dict):
            raise RuntimeOverrideError("metadata 必须是 JSON 对象")
        else:
            output["metadata"] = copy.deepcopy(metadata)

    output["updated_at"] = time.time()
    return output


def create(path, *, task_id, initial=None, updated_by="server"):
    """Create/reset a run-local document and persist it at revision 1."""
    document = sanitize_patch(initial or {}, task_id=task_id, updated_by=updated_by)
    document["revision"] = 0
    with locked(path):
        document["revision"] = 1
        document["updated_at"] = time.time()
        _write_unlocked(path, document)
    return document


def mutate(path, patch, *, expected_revision=None, task_id=None,
           updated_by="runtime-api"):
    """Atomically merge ``patch`` and return ``(document, changed)``."""
    with locked(path):
        current = _read_unlocked(path)
        if current is None or int(current.get("schema_version", 0)) != RUNTIME_SCHEMA_VERSION:
            return None, False
        actual = revision(current)
        if expected_revision is not None and int(expected_revision) != actual:
            raise RuntimeRevisionConflict(expected_revision, actual)
        merged = sanitize_patch(
            patch, base=current, task_id=task_id or current.get("task_id"),
            updated_by=updated_by,
        )
        # A semantically empty patch is still a valid no-op and must not cause
        # an infinite watcher reload loop.
        comparable_old = {k: v for k, v in current.items()
                          if k not in {"revision", "updated_at", "updated_by"}}
        comparable_new = {k: v for k, v in merged.items()
                          if k not in {"revision", "updated_at", "updated_by"}}
        if comparable_old == comparable_new:
            return current, False
        merged["revision"] = actual + 1
        merged["updated_at"] = time.time()
        _write_unlocked(path, merged)
        return merged, True
