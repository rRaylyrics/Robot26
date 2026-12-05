"""Small synchronous OpenAI-compatible VLM transport for the standalone MCP."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence


_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _image_url(value: str) -> str:
    if value.startswith(("data:", "http://", "https://")):
        return value
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"VLM image does not exist: {path}")
    mime = _MIME_BY_SUFFIX.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"unsupported VLM image extension: {path.suffix}")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def query_vlm(
    *,
    model: str,
    prompt: str,
    images: Sequence[str] = (),
    base_url: str,
    api_key: str,
    max_tokens: int = 1024,
    temperature: float = 0.0,
    timeout_s: float = 120.0,
    chat_template_kwargs: Mapping[str, Any] | None = None,
) -> str:
    """Synchronously send one OpenAI-compatible chat-completions request."""
    if not model.strip():
        raise ValueError("VLM model is required; pass model or configure services.vlm.model")
    if not api_key:
        raise RuntimeError("VLM API key is missing from the configured environment variable")
    if images:
        content: str | list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": _image_url(image)}}
            for image in images
        ]
        content.append({"type": "text", "text": prompt})
    else:
        content = prompt

    endpoint = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
        "messages": [{"role": "user", "content": content}],
    }
    if chat_template_kwargs:
        payload["chat_template_kwargs"] = dict(chat_template_kwargs)
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout_s)) as response:
            body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:500]
        raise RuntimeError(f"VLM HTTP {exc.code}: {detail!r}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"VLM connection failed {endpoint}: {exc.reason}") from exc

    try:
        return str(body["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"invalid VLM response: {str(body)[:500]}") from exc
