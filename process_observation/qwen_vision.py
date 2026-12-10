"""OpenAI-compatible client for Qwen vision requests."""

import base64
from dataclasses import dataclass
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import socket
import ssl
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


MODEL = "qwen3.8-flash"
REASONING_EFFORT = "none"
DEFAULT_URL = "https://maas.qianwenaiapi.com/compatible-mode/v1"
ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
MAX_RESPONSE = 1024 * 1024


class QwenError(ValueError):
    """A configuration, network, or API response error safe to show in the terminal."""


@dataclass(frozen=True)
class QwenResponse:
    text: str
    elapsed_seconds: float
    has_reasoning: bool


@dataclass(frozen=True)
class LabeledImage:
    label: str
    mime_type: str
    data: bytes


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_dotenv(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise QwenError("无法读取项目根目录的 .env。") from None
    values = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, separator, value = line.partition("=")
        if separator and name.strip():
            value = value.strip()
            if len(value) >= 2 and value[0] in ("\"", "'") and value[-1] == value[0]:
                value = value[1:-1]
            values[name.strip()] = value
    return values


def completion_url(address):
    address = address.strip().rstrip("/")
    try:
        parts = urlsplit(address)
        valid = (parts.scheme == "https" and parts.hostname and parts.port != 0
                 and parts.username is None and parts.password is None
                 and not parts.query and not parts.fragment and not any(char.isspace() for char in address))
    except ValueError:
        valid = False
    if not valid:
        raise QwenError("QWEN_BASE_URL 须为有效的 HTTPS OpenAI 兼容地址。")
    if parts.path.endswith("/chat/completions"):
        return address
    return address + "/chat/completions"


def network_error_reason(error):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, TimeoutError):
        return "外部模型请求超时"
    if isinstance(reason, socket.gaierror):
        return "外部模型地址的 DNS 解析失败"
    if isinstance(reason, ssl.SSLError):
        return "外部模型 HTTPS 握手或证书验证失败"
    if isinstance(reason, ConnectionRefusedError):
        return "外部模型服务器拒绝连接"
    if isinstance(reason, (ConnectionError, HTTPException)):
        return "外部模型连接中断"
    code = getattr(reason, "winerror", None) or getattr(reason, "errno", None)
    return f"外部模型网络错误（{type(reason).__name__}，错误码 {code}）"


def http_error_reason(error):
    explanation = {
        401: "鉴权失败，检查 API Key",
        403: "当前账户无权调用此服务",
        404: "检查请求地址和模型是否对当前账户开放",
        429: "请求被限流或额度不足",
    }.get(error.code, "服务拒绝了请求" if error.code < 500 else "服务端异常")
    provider_code = None
    try:
        payload = json.loads(error.read(8192))
        provider_code = payload.get("error", {}).get("code")
    except (ValueError, AttributeError, OSError, HTTPException):
        pass
    if isinstance(provider_code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", provider_code):
        explanation += f"（服务错误码 {provider_code}）"
    return f"HTTP {error.code}，{explanation}"


class QwenVision:
    def __init__(self, address, api_key, timeout, *, opener=None):
        self.url = completion_url(address)
        self.api_key = api_key.strip()
        if not self.api_key:
            raise QwenError("请在项目根目录的 .env 填写 QWEN_API_KEY。")
        if not 0 < timeout <= 60:
            raise QwenError("QWEN_TIMEOUT_SECONDS 须大于 0 且不超过 60。")
        self.timeout = timeout
        self.opener = opener or build_opener(NoRedirect())

    @classmethod
    def from_environment(cls, path=ENV_PATH):
        values = load_dotenv(path)
        values.update({name: os.environ[name] for name in
                       ("QWEN_BASE_URL", "QWEN_API_KEY", "QWEN_TIMEOUT_SECONDS") if name in os.environ})
        try:
            timeout = float(values.get("QWEN_TIMEOUT_SECONDS", "30"))
        except ValueError:
            raise QwenError("QWEN_TIMEOUT_SECONDS 须为秒数。") from None
        return cls(values.get("QWEN_BASE_URL", DEFAULT_URL), values.get("QWEN_API_KEY", ""), timeout)

    def complete(self, prompt, images=(), *, system_prompt=None):
        content = [{"type": "text", "text": prompt}]
        for image in images:
            encoded = base64.b64encode(image.data).decode("ascii")
            content.append({"type": "text", "text": image.label})
            content.append({"type": "image_url", "image_url": {"url": f"data:{image.mime_type};base64,{encoded}"}})
        messages = [{"role": "user", "content": content}]
        if system_prompt is not None:
            messages.insert(0, {"role": "system", "content": system_prompt})
        body = json.dumps({
            "model": MODEL,
            "reasoning_effort": REASONING_EFFORT,
            "messages": messages,
            "max_tokens": 256,
        }).encode("utf-8")
        request = Request(self.url, data=body, headers={
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        })
        started = perf_counter()
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except HTTPError as error:
            with error:
                raise QwenError(http_error_reason(error)) from None
        except (URLError, OSError, HTTPException) as error:
            raise QwenError(network_error_reason(error)) from None
        elapsed = perf_counter() - started
        if len(raw) > MAX_RESPONSE:
            raise QwenError("外部模型响应过大。")
        try:
            payload = json.loads(raw)
            choice = payload["choices"][0]
            message = choice["message"]
            text = message["content"].strip()
            details = (payload.get("usage") or {}).get("completion_tokens_details") or {}
            has_reasoning = bool(message.get("reasoning_content") or details.get("reasoning_tokens"))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            raise QwenError("外部模型响应缺少可读取的回答。") from None
        if not text or choice.get("finish_reason") == "length":
            raise QwenError("外部模型回答为空或被截断。")
        return QwenResponse(text, elapsed, has_reasoning)
