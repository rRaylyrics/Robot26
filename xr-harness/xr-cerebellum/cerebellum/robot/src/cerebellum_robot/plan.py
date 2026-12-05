"""Safe multipart adapter for the Wall-X robot-task planning VLM."""

from __future__ import annotations

import json
import random
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from PIL import Image, UnidentifiedImageError


_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_TASK_CHARS = 2_000
_MAX_PREVIOUS_SUBTASK_CHARS = 500
_ALLOWED_IMAGE_FORMATS = {
    "JPEG": ("image/jpeg", ".jpg"),
    "PNG": ("image/png", ".png"),
}
_OBSERVATION_KEYS = {
    "frame_index",
    "face_image",
    "left_image",
    "right_image",
}


class PlanError(RuntimeError):
    """Stable public error raised by the plan adapter."""


@dataclass(frozen=True)
class _ImagePart:
    field: str
    path: Path
    mime: str
    extension: str


def _invalid(message: str) -> PlanError:
    return PlanError(f"INVALID_INPUT: {message}")


def _is_within(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _validate_image(
    raw_path: Any,
    *,
    label: str,
    field: str,
    roots: Sequence[Path],
) -> _ImagePart:
    if not isinstance(raw_path, str) or not raw_path:
        raise _invalid(f"{label} must be a non-empty absolute path")
    supplied = Path(raw_path).expanduser()
    if not supplied.is_absolute():
        raise _invalid(f"{label} must be an absolute path")
    resolved = supplied.resolve()
    if not roots:
        raise PlanError(
            "PLAN_NOT_CONFIGURED: WALLX_VLM_ALLOWED_IMAGE_ROOTS is empty"
        )
    if not _is_within(resolved, roots):
        raise _invalid(f"{label} is outside the configured image roots")
    if not resolved.is_file():
        raise _invalid(f"{label} does not exist or is not a regular file")
    size = resolved.stat().st_size
    if size <= 0:
        raise _invalid(f"{label} is empty")
    if size > _MAX_IMAGE_BYTES:
        raise _invalid(f"{label} exceeds the 10 MiB limit")
    try:
        with Image.open(resolved) as image:
            image_format = str(image.format or "").upper()
            image.verify()
    except (OSError, UnidentifiedImageError) as exc:
        raise _invalid(f"{label} is not a valid JPEG or PNG image") from exc
    media = _ALLOWED_IMAGE_FORMATS.get(image_format)
    if media is None:
        raise _invalid(f"{label} must contain JPEG or PNG data")
    return _ImagePart(field, resolved, media[0], media[1])


def _validate_request(
    *,
    task: str,
    observations: Sequence[Mapping[str, Any]],
    previous_subtask: str,
    language: str,
    predict_time: bool,
    max_new_tokens: int,
    roots: Sequence[Path],
) -> tuple[list[int], list[_ImagePart], list[str]]:
    if not isinstance(task, str) or not task.strip():
        raise _invalid("task must be a non-empty string")
    if len(task) > _MAX_TASK_CHARS:
        raise _invalid("task exceeds 2000 characters")
    if not isinstance(previous_subtask, str):
        raise _invalid("previous_subtask must be a string")
    if len(previous_subtask) > _MAX_PREVIOUS_SUBTASK_CHARS:
        raise _invalid("previous_subtask exceeds 500 characters")
    if language not in {"en", "zh"}:
        raise _invalid("language must be en or zh")
    if not isinstance(predict_time, bool):
        raise _invalid("predict_time must be a boolean")
    if isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int):
        raise _invalid("max_new_tokens must be an integer in 1..512")
    if not 1 <= max_new_tokens <= 512:
        raise _invalid("max_new_tokens must be in 1..512")
    if isinstance(observations, (str, bytes)) or not isinstance(
        observations, Sequence
    ):
        raise _invalid("observations must be an array")
    if len(observations) not in {1, 3}:
        raise _invalid("observations must contain exactly 1 or 3 time points")

    frame_indices: list[int] = []
    view_presence: dict[str, list[bool]] = {"left_image": [], "right_image": []}
    for index, item in enumerate(observations):
        if not isinstance(item, Mapping):
            raise _invalid(f"observations[{index}] must be an object")
        unknown = set(item) - _OBSERVATION_KEYS
        if unknown:
            raise _invalid(
                f"observations[{index}] contains unsupported fields: "
                + ", ".join(sorted(str(value) for value in unknown))
            )
        frame_index = item.get("frame_index")
        if isinstance(frame_index, bool) or not isinstance(frame_index, int):
            raise _invalid(f"observations[{index}].frame_index must be an integer")
        if "face_image" not in item:
            raise _invalid(f"observations[{index}].face_image is required")
        frame_indices.append(frame_index)
        for view in view_presence:
            view_presence[view].append(view in item)

    if any(
        newer <= older
        for older, newer in zip(frame_indices, frame_indices[1:])
    ):
        raise _invalid("frame_index values must be unique and strictly increasing")
    for view, presence in view_presence.items():
        if any(presence) and not all(presence):
            raise _invalid(f"{view} must be present at every time point or none")

    parts: list[_ImagePart] = []
    field_for_view = {
        "face_image": "face",
        "left_image": "left",
        "right_image": "right",
    }
    for index, item in enumerate(observations):
        for view, field in field_for_view.items():
            if view in item:
                parts.append(
                    _validate_image(
                        item[view],
                        label=f"observations[{index}].{view}",
                        field=field,
                        roots=roots,
                    )
                )

    warnings: list[str] = []
    if len(frame_indices) == 3:
        intervals = [
            frame_indices[index + 1] - frame_indices[index]
            for index in range(2)
        ]
        if intervals != [8, 8]:
            warnings.append(
                "Three time points are accepted, but 8-frame intervals are recommended."
            )
    return frame_indices, parts, warnings


def _multipart_body(
    fields: Mapping[str, str],
    images: Sequence[_ImagePart],
) -> tuple[bytes, str]:
    boundary = f"robot-toolset-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                (
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                ).encode("ascii"),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )
    counters = {"face": 0, "left": 0, "right": 0}
    for image in images:
        sequence = counters[image.field]
        counters[image.field] += 1
        filename = f"{image.field}-{sequence}{image.extension}"
        with image.path.open("rb") as stream:
            payload = stream.read(_MAX_IMAGE_BYTES + 1)
        if len(payload) > _MAX_IMAGE_BYTES:
            raise _invalid(f"{image.field} image changed and now exceeds 10 MiB")
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                (
                    "Content-Disposition: form-data; "
                    f'name="{image.field}"; filename="{filename}"\r\n'
                ).encode("ascii"),
                f"Content-Type: {image.mime}\r\n\r\n".encode("ascii"),
                payload,
                b"\r\n",
            ]
        )
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), boundary


class WallxPlanClient:
    """One synchronous, queue-bounded client shared by all ``plan`` calls."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float,
        allowed_image_roots: Sequence[Path],
        max_concurrency: int = 1,
        max_pending: int = 4,
    ):
        if max_concurrency < 1:
            raise ValueError("plan max_concurrency must be at least 1")
        if max_pending < max_concurrency:
            raise ValueError("plan max_pending must be >= max_concurrency")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = float(timeout_s)
        self.allowed_image_roots = tuple(
            Path(root).expanduser().resolve() for root in allowed_image_roots
        )
        self._inference = threading.BoundedSemaphore(max_concurrency)
        self._capacity = threading.BoundedSemaphore(max_pending)

    def infer(
        self,
        *,
        task: str,
        observations: Sequence[Mapping[str, Any]],
        previous_subtask: str = "",
        language: str = "zh",
        predict_time: bool = False,
        max_new_tokens: int = 256,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise PlanError("PLAN_NOT_CONFIGURED: Wall-X VLM base URL is missing")
        parsed = urllib.parse.urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise PlanError("PLAN_NOT_CONFIGURED: Wall-X VLM base URL is invalid")
        if parsed.username or parsed.password:
            raise PlanError("PLAN_NOT_CONFIGURED: credentials are not allowed in base URL")
        if not self.api_key:
            raise PlanError(
                "PLAN_NOT_CONFIGURED: WALLX_VLM_API_KEY is missing from the MCP environment"
            )

        if not self.model:
            raise PlanError("PLAN_NOT_CONFIGURED: set WALLX_VLM_MODEL or services.plan.model")

        frame_indices, image_parts, warnings = _validate_request(
            task=task,
            observations=observations,
            previous_subtask=previous_subtask,
            language=language,
            predict_time=predict_time,
            max_new_tokens=max_new_tokens,
            roots=self.allowed_image_roots,
        )
        fields = {
            "task": task.strip(),
            "previous_subtask": previous_subtask.strip(),
            "language": language,
            "predict_time": str(bool(predict_time)).lower(),
            "frame_indices": ",".join(str(value) for value in frame_indices),
            "max_new_tokens": str(max_new_tokens),
        }
        body, boundary = _multipart_body(fields, image_parts)
        local_request_id = str(uuid.uuid4())
        endpoint = self.base_url + "/v1/infer"
        request = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "X-Request-ID": local_request_id,
            },
        )

        if not self._capacity.acquire(blocking=False):
            raise PlanError("UPSTREAM_BUSY: plan request queue is full")
        started = time.perf_counter()
        try:
            if not self._inference.acquire(timeout=self.timeout_s):
                raise PlanError("UPSTREAM_TIMEOUT: timed out waiting for the plan queue")
            try:
                response_body, upstream_request_id = self._post_with_retry(request)
            finally:
                self._inference.release()
        finally:
            self._capacity.release()

        try:
            prediction = response_body["prediction"]
            if not isinstance(prediction, str):
                raise TypeError("prediction is not a string")
        except (KeyError, TypeError) as exc:
            raise PlanError(
                "UPSTREAM_INFERENCE_FAILED: upstream returned an invalid response"
            ) from exc
        return {
            "ok": True,
            "model": str(response_body.get("model") or self.model),
            "prediction": prediction,
            "latency_seconds": float(
                response_body.get("latency_seconds")
                or round(time.perf_counter() - started, 3)
            ),
            "language": language,
            "time_nodes": len(frame_indices),
            "frame_indices": frame_indices,
            "upstream_request_id": (
                response_body.get("request_id") or upstream_request_id or None
            ),
            "request_id": local_request_id,
            "warnings": warnings,
        }

    def _post_with_retry(
        self, request: urllib.request.Request
    ) -> tuple[Mapping[str, Any], str | None]:
        for attempt in range(2):
            try:
                with urllib.request.urlopen(
                    request, timeout=self.timeout_s
                ) as response:
                    payload = response.read()
                    request_id = response.headers.get("X-Request-ID")
                decoded = json.loads(payload)
                if not isinstance(decoded, Mapping):
                    raise TypeError("response root is not an object")
                return decoded, request_id
            except urllib.error.HTTPError as exc:
                if exc.code == 503 and attempt == 0:
                    time.sleep(0.2 + random.random() * 0.2)
                    continue
                if exc.code in {400, 422}:
                    category = "INVALID_INPUT"
                elif exc.code == 401:
                    category = "UPSTREAM_AUTH_FAILED"
                elif exc.code == 503:
                    category = "UPSTREAM_UNAVAILABLE"
                else:
                    category = "UPSTREAM_INFERENCE_FAILED"
                raise PlanError(f"{category}: Wall-X VLM request failed") from exc
            except (TimeoutError, socket.timeout) as exc:
                if attempt == 0:
                    time.sleep(0.2 + random.random() * 0.2)
                    continue
                raise PlanError("UPSTREAM_TIMEOUT: Wall-X VLM request timed out") from exc
            except urllib.error.URLError as exc:
                if attempt == 0:
                    time.sleep(0.2 + random.random() * 0.2)
                    continue
                reason = exc.reason
                category = (
                    "UPSTREAM_TIMEOUT"
                    if isinstance(reason, (TimeoutError, socket.timeout))
                    else "UPSTREAM_UNAVAILABLE"
                )
                raise PlanError(f"{category}: Wall-X VLM connection failed") from exc
            except (json.JSONDecodeError, TypeError) as exc:
                raise PlanError(
                    "UPSTREAM_INFERENCE_FAILED: upstream returned invalid JSON"
                ) from exc
        raise AssertionError("unreachable")


__all__ = ["PlanError", "WallxPlanClient"]
