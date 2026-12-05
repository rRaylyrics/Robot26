"""Internal client for XR Brain's default model."""
from __future__ import annotations

import http.client
import json
import os
import urllib.error
from urllib.parse import urlsplit

BRAIN_VISION_URL = "brain://default"
BRAIN_VISION_MODEL = "brain-default"
BRAIN_TEXT_URL = "brain://text"


def configured():
    return bool(os.environ.get("XR_VISION_BRIDGE_TOKEN"))


def request(body=None, *, timeout, text_only=False):
    from domains.brain_proxy import _xrh_bridge_url

    mode = "text" if text_only else "vision"
    token = os.environ.get("XR_VISION_BRIDGE_TOKEN")
    target = urlsplit(_xrh_bridge_url())
    if not token or target.scheme != "http" or target.hostname not in ("127.0.0.1", "::1"):
        raise urllib.error.URLError("XR Brain's internal model service requires a managed local connection")
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    headers = {"Authorization": "Bearer " + token}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        conn.request("POST" if body is not None else "GET", f"/xr-cerebellum/internal/{mode}",
                     body=json.dumps(body).encode() if body is not None else None, headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                raise urllib.error.HTTPError(BRAIN_TEXT_URL if text_only else BRAIN_VISION_URL, response.status, response.reason, response.headers, None)
            return json.load(response)
    except http.client.HTTPException as exc:
        raise urllib.error.URLError("XR Brain's internal model service did not return a valid response") from exc
    finally:
        conn.close()


def readiness_error():
    """Return an actionable admission error if Brain cannot resolve an image model."""
    try:
        model = request(timeout=5)
        if not isinstance(model, dict) or not model.get("model") or not model.get("provider"):
            raise ValueError("invalid Brain vision readiness response")
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            return "Brain 的默认模型不支持图像输入。请在 Brain 的模型设置中选择视觉模型，或为 Link / Monitor 填写独立的 VLM 地址和模型。"
        return "Brain 的默认视觉模型暂不可用。请检查 Brain 的默认模型及服务状态，或填写独立 VLM。"
    except (OSError, ValueError):
        return "无法连接 Brain 的视觉模型服务。请检查 XR Harness 的运行状态，或填写独立 VLM。"
    return None
