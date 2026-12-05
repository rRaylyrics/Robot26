"""Thread-safe JSONL audit logging for every MCP tool invocation."""

from __future__ import annotations

from contextlib import contextmanager
import functools
import hashlib
import inspect
import json
import logging
import math
import shutil
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypeVar


_F = TypeVar("_F", bound=Callable[..., Any])
_SENSITIVE_PARTS = ("api_key", "password", "secret", "token")


def _timestamp(timestamp: float) -> str:
    value = datetime.fromtimestamp(timestamp)
    return value.strftime("%Y-%m-%d %H:%M:%S.") + f"{value.microsecond // 1000:03d}"


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    """Make a compact JSON-safe representation without image/array payloads."""
    if depth >= 4:
        return f"<{type(value).__name__}>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value if len(value) <= 2048 else value[:2048] + "...<truncated>"
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": type(value).__name__, "length": len(value)}
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        converted = model_dump()
        if isinstance(converted, Mapping):
            return _safe_value(converted, depth=depth)
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if any(part in name.lower() for part in _SENSITIVE_PARTS):
                output[name] = "<redacted>"
            else:
                output[name] = _safe_value(item, depth=depth + 1)
        return output
    if isinstance(value, Sequence):
        length = len(value)
        if length <= 32:
            return [_safe_value(item, depth=depth + 1) for item in value]
        return {
            "type": type(value).__name__,
            "length": length,
            "first": _safe_value(value[0], depth=depth + 1),
            "last": _safe_value(value[-1], depth=depth + 1),
        }
    shape = getattr(value, "shape", None)
    dtype = getattr(value, "dtype", None)
    if shape is not None:
        return {
            "type": type(value).__name__,
            "shape": [int(item) for item in shape],
            "dtype": str(dtype),
        }
    return repr(value)[:512]


def _as_mapping(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    for method_name in ("model_dump", "dict"):
        method = getattr(value, method_name, None)
        if not callable(method):
            continue
        converted = method()
        if isinstance(converted, Mapping):
            return converted
    return None


def _input_summary(tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    if tool == "policy_run":
        supplied = arguments.get("arguments")
        supplied_mapping = supplied if isinstance(supplied, Mapping) else {}
        return {
            "name": _safe_value(arguments.get("name")),
            "argument_keys": sorted(str(key) for key in supplied_mapping),
        }
    if tool == "plan":
        observations = arguments.get("observations")
        items = (
            observations
            if isinstance(observations, Sequence)
            and not isinstance(observations, (str, bytes))
            else ()
        )
        frame_indices = []
        view_counts = {"face": 0, "left": 0, "right": 0}
        for item in items:
            observation = _as_mapping(item)
            if observation is None:
                continue
            if isinstance(observation.get("frame_index"), int):
                frame_indices.append(observation["frame_index"])
            for view, key in (
                ("face", "face_image"),
                ("left", "left_image"),
                ("right", "right_image"),
            ):
                view_counts[view] += int(bool(observation.get(key)))
        task = arguments.get("task")
        previous = arguments.get("previous_subtask")
        return {
            "task_length": len(task) if isinstance(task, str) else None,
            "previous_subtask_length": (
                len(previous) if isinstance(previous, str) else None
            ),
            "time_nodes": len(items),
            "frame_indices": frame_indices,
            "view_counts": view_counts,
            "language": _safe_value(arguments.get("language")),
            "predict_time": _safe_value(arguments.get("predict_time")),
            "max_new_tokens": _safe_value(arguments.get("max_new_tokens")),
        }
    result = {
        str(key): (
            "<redacted>"
            if any(part in str(key).lower() for part in _SENSITIVE_PARTS)
            else _safe_value(value)
        )
        for key, value in arguments.items()
    }
    actions = arguments.get("actions")
    if isinstance(actions, Sequence) and not isinstance(actions, (str, bytes)):
        result["actions"] = {
            "action_count": len(actions),
            "first_action": _safe_value(actions[0]) if actions else None,
            "last_action": _safe_value(actions[-1]) if actions else None,
        }
    return result


def _copy_fields(source: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
    return {
        name: _safe_value(source[name])
        for name in names
        if name in source
    }


def _result_summary(tool: str, result: Any) -> dict[str, Any]:
    if isinstance(result, list):
        return {
            "result_type": "list",
            "result_count": len(result),
            "first_result": _safe_value(result[0]) if result else None,
        }
    if not isinstance(result, Mapping):
        return {"result": _safe_value(result)}

    summary = _copy_fields(
        result,
        (
            "ok",
            "found",
            "score",
            "backend",
            "model",
            "image_count",
            "executed",
            "requires_confirmation",
            "action_count",
            "requested_steps",
            "interpolated_steps",
            "executed_steps",
            "elapsed_ms",
            "deduplicated",
            "error",
            "message",
            "mask_path",
            "mask_shape",
            "mask_pixels",
            "depth_path",
            "rgb_paths",
            "timestamp_unix_ms",
            "latency_seconds",
            "time_nodes",
            "frame_indices",
            "request_id",
            "upstream_request_id",
            "requested_rounds",
            "completed_rounds",
            "warnings",
        ),
    )

    if tool.startswith("vla_") or tool == "run_vla":
        vla = result.get("vla", result)
        if isinstance(vla, Mapping):
            summary["inferred_action_count"] = int(vla.get("action_count", 0))
            summary.update(
                _copy_fields(vla, ("request_id", "roundtrip_ms", "uri"))
            )
            alignment = vla.get("execution_alignment")
            if isinstance(alignment, Mapping):
                summary["alignment"] = _copy_fields(
                    alignment,
                    (
                        "enabled",
                        "arms",
                        "original_action_count",
                        "start_index",
                        "discarded_action_count",
                        "remaining_action_count",
                        "closest_score",
                        "closest_position_error_m",
                        "closest_orientation_error_rad",
                    ),
                )
        motion = result.get("motion")
        if isinstance(motion, Mapping):
            summary["motion"] = _copy_fields(
                motion,
                (
                    "ok",
                    "request_id",
                    "requested_steps",
                    "interpolated_steps",
                    "executed_steps",
                    "elapsed_ms",
                    "deduplicated",
                    "stop_reason",
                    "error",
                ),
            )

    if tool == "toolset_health":
        summary["services"] = _safe_value(result)
    elif tool == "robot_get_state":
        summary["busy"] = bool(result.get("busy", False))
    return summary


class ToolAuditLogger:
    """Append start/end/error events for MCP tools to one JSONL file."""

    def __init__(
        self,
        path: str | Path,
        *,
        plan_image_dir: str | Path | None = None,
        plan_allowed_image_roots: Sequence[str | Path] = (),
    ):
        self.path = Path(path).expanduser().resolve()
        self.plan_image_dir = (
            Path(plan_image_dir).expanduser().resolve()
            if plan_image_dir is not None
            else None
        )
        self.plan_allowed_image_roots = tuple(
            Path(root).expanduser().resolve()
            for root in plan_allowed_image_roots
        )
        self._lock = threading.Lock()

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _attach_plan_images(
        self,
        call_id: str,
        arguments: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        if self.plan_image_dir is None:
            return []
        if (
            not call_id
            or len(call_id) > 128
            or any(
                not (character.isalnum() or character in "-._")
                for character in call_id
            )
        ):
            raise ValueError("call_id is not a safe attachment directory name")
        observations = arguments.get("observations")
        if not isinstance(observations, Sequence) or isinstance(
            observations, (str, bytes)
        ):
            return []

        output: list[dict[str, Any]] = []
        query_dir = self.plan_image_dir / call_id
        for time_node, item in enumerate(observations):
            observation = _as_mapping(item)
            if observation is None:
                continue
            frame_index = observation.get("frame_index")
            for view, key in (
                ("face", "face_image"),
                ("left", "left_image"),
                ("right", "right_image"),
            ):
                raw_path = observation.get(key)
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                attachment: dict[str, Any] = {
                    "time_node": time_node,
                    "frame_index": _safe_value(frame_index),
                    "view": view,
                    "source_path": raw_path,
                }
                try:
                    source = Path(raw_path).expanduser().resolve(strict=True)
                    if not source.is_file():
                        raise ValueError("input image is not a regular file")
                    if self.plan_allowed_image_roots and not any(
                        source.is_relative_to(root)
                        for root in self.plan_allowed_image_roots
                    ):
                        raise ValueError("input image is outside allowed roots")
                    suffix = source.suffix.lower()
                    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                        suffix = ".img"
                    destination = query_dir / f"{time_node:02d}-{view}{suffix}"
                    query_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
                    attachment.update(
                        {
                            "attachment_path": str(destination),
                            "size_bytes": destination.stat().st_size,
                            "sha256": self._sha256(destination),
                        }
                    )
                except Exception as exc:
                    attachment["attachment_error"] = str(exc)
                output.append(attachment)
        return output

    def _write(self, event: str, **payload: Any) -> None:
        now = time.time()
        record = {
            "timestamp": _timestamp(now),
            "timestamp_unix_ms": int(now * 1000),
            "event": event,
            **payload,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
        except OSError:
            # Summary logging must not block Stop or change an executed action's outcome.
            logging.getLogger(__name__).exception("Audit write failed: %s", self.path)

    def log_plan_image_backfill(
        self,
        call_id: str,
        observations: Sequence[Any],
        *,
        source: str = "historical_backfill",
    ) -> list[dict[str, Any]]:
        """Append image attachments for an existing Plan call without rewriting it."""
        attachments = self._attach_plan_images(
            call_id,
            {"observations": observations},
        )
        self._write(
            "plan_input_images_backfill",
            call_id=call_id,
            tool="plan",
            source=source,
            input_images=attachments,
        )
        return attachments

    def tool(self, name: str) -> Callable[[_F], _F]:
        def decorate(function: _F) -> _F:
            signature = inspect.signature(function)

            @contextmanager
            def recorded(args, kwargs):
                call_id = str(uuid.uuid4())
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                started = time.perf_counter()
                arguments = _input_summary(name, bound.arguments)
                if name == "plan" and self.plan_image_dir is not None:
                    arguments["input_images"] = self._attach_plan_images(
                        call_id,
                        bound.arguments,
                    )
                self._write(
                    "tool_start",
                    call_id=call_id,
                    tool=name,
                    arguments=arguments,
                )
                try:
                    results = []
                    yield results
                    result = results[0]
                except BaseException as exc:
                    self._write(
                        "tool_error",
                        call_id=call_id,
                        tool=name,
                        elapsed_ms=(time.perf_counter() - started) * 1000.0,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    raise
                self._write(
                    "tool_end",
                    call_id=call_id,
                    tool=name,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    result=_result_summary(name, result),
                )

            if inspect.iscoroutinefunction(function):
                @functools.wraps(function)
                async def wrapped(*args: Any, **kwargs: Any) -> Any:
                    with recorded(args, kwargs) as results:
                        result = await function(*args, **kwargs)
                        results.append(result)
                        return result
            else:
                @functools.wraps(function)
                def wrapped(*args: Any, **kwargs: Any) -> Any:
                    with recorded(args, kwargs) as results:
                        result = function(*args, **kwargs)
                        results.append(result)
                        return result

            return wrapped  # type: ignore[return-value]

        return decorate


__all__ = ["ToolAuditLogger"]
