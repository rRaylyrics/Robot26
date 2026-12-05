#!/usr/bin/env python3
"""Standalone MCP adapter for the XR Cerebellum control plane.

This module is deliberately *not* part of the robot/hardware server.  It is a
small protocol adapter which talks to the platform's HTTP ``/control-plane``
surface (and a handful of read-only HTTP endpoints).  Consequently an XR
Harness, a different Harness, or a headless Agent can use the same tools while
the platform and the hardware process remain independently deployable.

The HTTP client has no third-party dependencies.  The MCP layer is optional:
``mcp>=1.27,<2`` is imported only when :func:`build_mcp` is called.  This keeps
the platform's normal server and its unit tests usable in a minimal Python
image.  When installed, both MCP transports supported by the official SDK are
available: ``stdio`` and ``streamable-http``.

Safety notes
------------

* Read tools never call the motion RPC.
* ``platform_run`` refuses to send ``POST /run`` unless the caller explicitly
  passes ``confirm=True``.  ``platform_run_control(stop)`` remains the safe
  stop path; pause/resume/hold/etc. require confirmation in the platform
  control-plane contract.
* Secrets are never written to an adapter log (there is no request log), and
  returned values are recursively redacted.  The one exception is the opaque
  configuration-lock token returned by ``platform_lock(acquire|renew)``: an
  Agent must be able to pass that token to a later write.  It is kept only in
  the in-memory MCP response and is never persisted here.
* The adapter identifies itself as ``actor=agent`` by default so the platform's
  persistent ``agent_mutations_locked`` policy can block autonomous writes.
  Trusted operator sessions may explicitly choose ``--actor operator`` when
  launching the adapter.  Tool-call ``actor`` arguments are never trusted: the
  role is bound at the transport entry so a remote MCP caller cannot self-
  assert ``operator``.

Run directly (after installing the optional dependency)::

    python3 cerebellum/platform/platform_mcp.py \
      --url https://127.0.0.1:5006 --insecure --transport stdio

For a shared local endpoint use ``--transport streamable-http``.  FastMCP
serves its standard ``/mcp`` endpoint; bind to localhost unless a trusted
reverse proxy/authentication layer is in front of it.
"""

from __future__ import annotations

import argparse
import collections
import copy
from dataclasses import dataclass
import json
from contextvars import ContextVar
from contextlib import contextmanager
import os
from pathlib import Path
import re
import ssl
import sys
import threading
import time
import uuid
import warnings
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

# Direct execution (``python cerebellum/platform/platform_mcp.py``) runs this
# file as ``__main__``.  ``mcp_wire`` resolves the core callables with
# ``import platform_mcp``; without this alias that import creates a second
# module instance whose ``_DEFAULT_CLIENT`` is still unbound, so the first
# tools/call fails even though the script's own build_mcp() ran.  Import
# module invocation and normal ``import platform_mcp`` keep their identity.
if __name__ == "__main__":
    sys.modules.setdefault("platform_mcp", sys.modules[__name__])

import mcp_wire
import mcp_toolsets


DEFAULT_URL = os.environ.get("CEREBELLUM_URL", "https://127.0.0.1:5006").rstrip("/")
DEFAULT_OWNER = os.environ.get("XR_CONTROL_OWNER", "mcp-agent")
# MCP is an Agent-facing surface by default.  The platform can therefore
# disable autonomous writes without also blocking an explicitly operator-
# classified MCP session (``--actor operator``).
DEFAULT_ACTOR = os.environ.get("CEREBELLUM_MCP_ACTOR", "agent")

MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def _decode_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"ok": False, "error": "平台返回了非 JSON 响应"}


def _header_value(response: Any, name: str) -> str:
    try:
        headers = getattr(response, "headers", None) or getattr(response, "info", lambda: None)()
        value = headers.get(name) if headers is not None else None
    except Exception:  # noqa: BLE001 - diagnostics only
        value = None
    return str(value or "")


class PlatformMcpError(RuntimeError):
    """Base error raised by the dependency-free HTTP adapter."""


def _safe_error_text(value: Any) -> str:
    """Bound and redact transport error text before exposing it to an Agent."""
    text = str(value or "")
    # urllib/socket errors occasionally echo the complete endpoint.  Keep the
    # useful exception class/phrase while removing path/query credentials.
    text = re.sub(r"https?://[^\s]+", "<endpoint>", text, flags=re.IGNORECASE)
    text = re.sub(
        r"(?i)(api[_-]?key|password|passwd|secret|token|authorization|cookie)"
        r"\s*[=:]\s*[^\s,;]+",
        r"\1=***",
        text,
    )
    return text[:500] or "HTTP error"


class PlatformHttpError(PlatformMcpError):
    """An HTTP error with a JSON-safe response body."""

    def __init__(self, status: int, payload: Any, *, url: str = ""):
        self.status = int(status)
        self.payload = payload
        # Do not include the URL in the public message: a caller may have put
        # credentials in an accidental query string and URLs are unnecessary
        # for an Agent to recover from a platform error.
        if isinstance(payload, Mapping):
            detail = _safe_error_text(
                payload.get("error") or payload.get("message") or "HTTP error"
            )
        else:
            detail = _safe_error_text(payload or "HTTP error")
        super().__init__(f"platform HTTP {self.status}: {detail}")


def _finite_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout_s must be a number") from exc
    if timeout <= 0 or timeout != timeout or timeout in (float("inf"), float("-inf")):
        raise ValueError("timeout_s must be finite and > 0")
    return min(timeout, 600.0)


def _env_timeout() -> float:
    raw = os.environ.get("CEREBELLUM_MCP_TIMEOUT_S", "30")
    try:
        return _finite_timeout(raw)
    except ValueError:
        return 30.0


DEFAULT_TIMEOUT_S = _env_timeout()


def _normalise_base_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("platform URL must not be empty")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("platform URL must be an http:// or https:// URL")
    # An MCP adapter must never silently send a secret embedded in a URL.  A
    # path prefix is fine (reverse proxies commonly use one), but query and
    # fragment components are not part of the base endpoint contract.
    if parsed.username or parsed.password:
        raise ValueError("platform URL must not contain username/password")
    if parsed.query or parsed.fragment:
        raise ValueError("platform URL must not contain a query or fragment")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


_SECRET_KEY_RE = re.compile(
    r"(?:^|[_-])(api[_-]?key|password|passwd|secret|authorization|cookie|"
    r"private[_-]?key|access[_-]?token|refresh[_-]?token|recording[_-]?token|"
    r"lock[_-]?token)(?:$|[_-])",
    re.IGNORECASE,
)


def redact_secrets(value: Any, *, preserve_lock_token: bool = False, key: str = "") -> Any:
    """Return a JSON-safe copy with obvious credentials removed.

    The server already redacts ``/control-plane`` snapshots.  Redacting again
    here protects the adapter when it calls a legacy endpoint or when a future
    server response accidentally echoes a write payload.  Unknown fields are
    retained so this adapter does not make the control-plane schema brittle.
    """

    lowered = str(key or "").strip().lower().replace("-", "_")
    if lowered in {"api_key_set", "key_set", "token_set"}:
        return bool(value)
    if _SECRET_KEY_RE.search(lowered) or lowered in {"token", "secret"}:
        if preserve_lock_token and lowered in {"token", "lock_token", "config_lock_token"}:
            return value
        return "***" if value not in (None, "") else ""
    if isinstance(value, Mapping):
        return {
            str(item_key): redact_secrets(
                item_value,
                preserve_lock_token=preserve_lock_token,
                key=str(item_key),
            )
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            redact_secrets(item, preserve_lock_token=preserve_lock_token, key=key)
            for item in value
        ]
    # JSON serialization below handles ordinary primitives.  Convert a few
    # useful Python-only values defensively instead of letting MCP fail while
    # formatting an error response.
    if isinstance(value, Path):
        return str(value)
    return value


@dataclass(frozen=True)
class PlatformMcpConfig:
    """Resolved adapter settings; no secret fields are stored here."""

    url: str = DEFAULT_URL
    insecure: bool = False
    ca_file: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_S
    owner: str = DEFAULT_OWNER
    actor: str = DEFAULT_ACTOR
    lock_token: str = ""

    def client(self) -> "ControlPlaneClient":
        return ControlPlaneClient(
            self.url,
            insecure=self.insecure,
            ca_file=self.ca_file,
            timeout_s=self.timeout_s,
            owner=self.owner,
            actor=self.actor,
            lock_token=self.lock_token,
        )


class ControlPlaneClient:
    """Small stdlib HTTP client for the platform control-plane contract."""

    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        *,
        insecure: bool = False,
        ca_file: str | os.PathLike[str] | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        owner: str = DEFAULT_OWNER,
        actor: str = DEFAULT_ACTOR,
        lock_token: str = "",
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = _normalise_base_url(base_url)
        self.insecure = bool(insecure)
        self.ca_file = str(ca_file or "").strip()
        self.timeout_s = _finite_timeout(timeout_s)
        self.owner = str(owner or "").strip()
        self.actor = str(actor or "").strip()
        self.lock_token = str(lock_token or "").strip()
        # Injectable for tests and for hosts which use a custom urllib opener.
        self._opener = opener or urlopen

    def _ssl_context(self):
        if not self.base_url.startswith("https://"):
            return None
        if self.insecure:
            return ssl._create_unverified_context()
        if self.ca_file:
            return ssl.create_default_context(cafile=self.ca_file)
        return ssl.create_default_context()

    def _url(self, path: str, query: Mapping[str, Any] | None = None) -> str:
        raw_path = str(path or "")
        if not raw_path.startswith("/"):
            raw_path = "/" + raw_path
        # ``base_url`` may contain a reverse-proxy path prefix.  Keep it while
        # preventing accidental double slashes.
        url = self.base_url + raw_path
        if query:
            pairs: list[tuple[str, str]] = []
            for key, value in query.items():
                if value is None or value == "":
                    continue
                if isinstance(value, (list, tuple)):
                    pairs.extend((str(key), str(item)) for item in value)
                else:
                    pairs.append((str(key), str(value)))
            if pairs:
                url += "?" + urlencode(pairs)
        return url

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        redact: bool = True,
        timeout_s: float | None = None,
        raw_response: bool = False,
        include_default_owner: bool = True,
    ) -> Any:
        """Perform one JSON request and return decoded JSON.

        ``PlatformHttpError.payload`` is already redacted.  The raw body is
        never included in an exception string, and no request body is logged.

        ``timeout_s`` overrides the client default for slow calls (motion
        budgets, RAP actions); ``raw_response`` returns base64 bytes for
        attachment reads instead of trying to parse JSON.
        """

        url = self._url(path, query)
        encoded = None
        if body is not None:
            encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "xr-cerebellum-mcp/1",
        }
        if self.owner and include_default_owner:
            request_headers["X-Control-Owner"] = self.owner
        if self.lock_token:
            request_headers["X-Control-Lock"] = self.lock_token
        if self.actor:
            request_headers["X-Control-Actor"] = self.actor
        if headers:
            request_headers.update({str(k): str(v) for k, v in headers.items()})
        request = Request(url, data=encoded, method=str(method).upper(), headers=request_headers)
        context = self._ssl_context()
        try:
            response = self._opener(request, timeout=timeout_s or self.timeout_s, context=context)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status_value = getattr(response, "status", None)
            if status_value is None:
                status_value = response.getcode()
            status = int(status_value)
        except HTTPError as exc:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
            status = int(exc.code)
        except (URLError, TimeoutError, OSError) as exc:
            # Keep network diagnostics useful but never echo a URL or headers.
            reason = getattr(exc, "reason", None) or str(exc)
            raise PlatformMcpError(
                f"无法连接具身联调平台：{_safe_error_text(reason)}"
            ) from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PlatformMcpError("平台响应超过 MCP 安全上限（16 MiB）")
        if status < 200 or status >= 300:
            raise PlatformHttpError(
                status,
                redact_secrets(_decode_json(raw)),
            )
        if raw_response:
            import base64 as _base64

            return {
                "ok": True,
                "status": status,
                "bytes": len(raw),
                "content_type": _header_value(response, "Content-Type") if status < 400 else "",
                "base64": _base64.b64encode(raw).decode("ascii") if raw else "",
            }
        text = raw.decode("utf-8", "replace") if raw else ""
        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError:
            payload = {"ok": False, "error": "平台返回了非 JSON 响应"}
        return redact_secrets(payload) if redact else payload

    # ── Discovery/read operations ────────────────────────────────────────

    def snapshot(self, domains: str | Sequence[str] = "", *, include_robot: bool = False) -> Any:
        query: dict[str, Any] = {}
        if domains:
            query["domains"] = ",".join(str(item) for item in domains) if not isinstance(domains, str) else domains
        if include_robot:
            query["include_robot"] = "1"
        return self.request("GET", "/control-plane", query=query)

    def schema(self) -> Any:
        return self.request("GET", "/control-plane/schema")

    def lock_status(self) -> Any:
        return self.request("GET", "/control-plane/lock")

    def policy(self) -> Any:
        """Read the durable autonomous-Agent mutation policy."""
        return self.get("/control-plane/policy")

    def set_policy(
        self,
        locked: bool,
        *,
        owner: str = "",
        actor: str = "operator",
    ) -> Any:
        """Enable/disable the model-write lock; server enforces operator-only."""
        body = {
            "operation": "set",
            "agent_mutations_locked": bool(locked),
            "owner": str(owner or self.owner or "mcp-agent"),
            "actor": str(actor or "operator"),
        }
        return self.request(
            "POST",
            "/control-plane/policy",
            body=body,
            headers=self._control_headers(owner, "", actor),
        )

    def get(self, path: str, *, query: Mapping[str, Any] | None = None) -> Any:
        return self.request("GET", path, query=query)

    def _control_headers(
        self,
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
        *,
        default_owner: bool = True,
    ) -> dict[str, str]:
        """Build ownership headers without ever exposing their values in logs."""
        selected_owner = str(owner or (self.owner if default_owner else "") or "").strip()
        selected_token = str(lock_token or self.lock_token or "").strip()
        headers: dict[str, str] = {}
        if selected_owner:
            headers["X-Control-Owner"] = selected_owner
        if selected_token:
            headers["X-Control-Lock"] = selected_token
        selected_actor = str(actor or self.actor or "").strip()
        if selected_actor:
            headers["X-Control-Actor"] = selected_actor
        return headers

    def page_layout(self) -> Any:
        return self.get("/page-layout")

    def ui_config(self) -> Any:
        return self.get("/ui-config")

    def plan_draft(self) -> Any:
        return self.get("/plan-draft")

    def ui_prefs(self) -> Any:
        return self.get("/ui-prefs")

    def set_plan_draft(
        self,
        draft: Mapping[str, Any],
        *,
        owner: str = "",
        lock_token: str = "",
    ) -> Any:
        return self.request(
            "POST",
            "/plan-draft",
            body=copy.deepcopy(dict(draft or {})),
            headers=self._control_headers(owner, lock_token),
        )

    def set_ui_prefs(
        self,
        prefs: Mapping[str, Any],
        *,
        owner: str = "",
        lock_token: str = "",
    ) -> Any:
        return self.request(
            "POST",
            "/ui-prefs",
            body={"prefs": copy.deepcopy(dict(prefs or {}))},
            headers=self._control_headers(owner, lock_token),
        )

    # ── Unified write operation ──────────────────────────────────────────

    def lock(
        self,
        operation: str,
        *,
        owner: str = "",
        actor: str = "",
        domains: str | Sequence[str] = "",
        ttl_s: float | None = None,
        lock_token: str = "",
        force: bool = False,
    ) -> Any:
        op = str(operation or "get").strip().lower()
        body: dict[str, Any] = {"operation": op}
        # Acquire needs an owner.  Renew/release are authorized by the opaque
        # token and must not silently attach this client's default owner: a
        # caller that supplies only the token (or an owner different from the
        # adapter default) still has to be able to renew/release its lease.
        selected_owner = str(owner or "").strip()
        if not selected_owner and op in {"acquire", "lock", "take"}:
            selected_owner = str(self.owner or "mcp-agent")
        if selected_owner:
            body["owner"] = selected_owner
        selected_actor = str(actor or self.actor or "").strip()
        if selected_actor:
            body["actor"] = selected_actor
        if domains:
            body["domains"] = ",".join(str(item) for item in domains) if not isinstance(domains, str) else domains
        if ttl_s is not None:
            body["ttl_s"] = ttl_s
        token = str(lock_token or self.lock_token or "").strip()
        if token:
            body["lock_token"] = token
        if force:
            body["force"] = True
        # Preserve the opaque token only for acquire/renew responses.  A GET
        # or release response must remain safe even if an older platform build
        # accidentally includes a token in its JSON shape.
        preserve_token = op in {
            "acquire", "lock", "take", "renew", "refresh",
        }
        keep_owner = bool(selected_owner) or op not in {
            "renew", "refresh", "release", "unlock", "drop",
        }
        value = self.request(
            "POST",
            "/control-plane/lock",
            body=body,
            headers=self._control_headers(
                selected_owner, lock_token, actor,
                default_owner=keep_owner,
            ),
            redact=not preserve_token,
            include_default_owner=keep_owner,
        )
        return redact_secrets(value, preserve_lock_token=preserve_token)

    def call(
        self,
        domain: str,
        operation: str = "get",
        payload: Mapping[str, Any] | None = None,
        *,
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
        confirm: bool = False,
        timeout_s: float | None = None,
    ) -> Any:
        body_payload = copy.deepcopy(dict(payload or {}))
        # The platform checks confirm inside the envelope's payload (not just
        # at the top level); putting it here also keeps CLI/HTTP/MCP identical.
        if confirm:
            body_payload["confirm"] = True
        body: dict[str, Any] = {
            "domain": str(domain or "").strip(),
            "operation": str(operation or "get").strip(),
            "payload": body_payload,
        }
        selected_owner = str(owner or self.owner or "").strip()
        selected_token = str(lock_token or self.lock_token or "").strip()
        if selected_owner:
            body["owner"] = selected_owner
        if selected_token:
            body["lock_token"] = selected_token
        selected_actor = str(actor or self.actor or "").strip()
        if selected_actor:
            body["actor"] = selected_actor
        return self.request(
            "POST",
            "/control-plane",
            body=body,
            headers=self._control_headers(owner, lock_token, actor),
            timeout_s=timeout_s,
        )

    # Read helpers use the unified endpoint where possible.  Keeping these
    # methods tiny makes them straightforward to expose as MCP tools and easy
    # for another Agent/client to call without importing platform internals.
    def settings(self) -> Any:
        return self.call("settings", "get")

    def watcher(self, *, full: bool = True) -> Any:
        return self.call("watcher", "get", {"full": bool(full)})

    def vla(self) -> Any:
        return self.call("vla", "get")

    def system0(self) -> Any:
        return self.call("system0", "get")

    def xr_harness(self) -> Any:
        return self.call("xr", "get")

    def cards(self) -> Any:
        return self.call("cards", "list")

    def card_search(self, *, query: str = "", tags: Sequence[str] | None = None,
                    card_type: str = "", purpose: str = "", match: str = "all",
                    limit: int = 20) -> Any:
        payload: dict[str, Any] = {"query": query, "tags": list(tags or []),
                                   "card_type": card_type, "purpose": purpose,
                                   "match": match, "limit": int(limit)}
        return self.call("cards", "search", payload)

    def card_resolve(self, **criteria: Any) -> Any:
        return self.call("cards", "resolve", dict(criteria))

    def card(self, card_id: str) -> Any:
        return self.call("cards", "get", {"card_id": str(card_id)})

    def runtime_plan(self, task_id: str = "") -> Any:
        query = {"task_id": task_id} if str(task_id or "").strip() else None
        return self.get("/plan", query=query)

    # ── Atomic action primitives ────────────────────────────────────────
    # 推理与执行是两个原子操作：infer 只推理（绝不发车），execute 执行外部
    # 给定的 chunks。两者都走 /api/v1/action/*，与 HTTP 客户端共享同一实现。
    def action_infer(
        self,
        instruction: str = "",
        *,
        task: str = "",
        task_id: str = "",
        backend: str = "",
        return_images: str = "inline",
        save_artifacts: bool = True,
        timeout_s: float = 0,
        image_quality: int = 0,
        skip_first_step: bool = True,
        max_action_steps: int = 32,
    ) -> Any:
        body: dict[str, Any] = {
            "instruction": instruction,
            "task": task,
            "return_images": return_images,
            "save_artifacts": bool(save_artifacts),
            "skip_first_step": bool(skip_first_step),
            "max_action_steps": int(max_action_steps),
        }
        for key, value in (
            ("task_id", task_id), ("backend", backend),
            ("timeout_s", timeout_s), ("image_quality", image_quality),
        ):
            if value not in (None, "", 0):
                body[key] = value
        return self.request("POST", "/api/v1/action/infer", body=body)

    def action_execute(
        self,
        *,
        action_id: str = "",
        chunks: Sequence[Sequence[float]] | None = None,
        edited: bool = False,
        reason: str = "",
        target: Mapping[str, Any] | None = None,
        control_dt_s: float = 0,
        interpolation: int = 0,
        interpolation_mode: str = "linear",
        confirm: bool = False,
        request_id: str = "",
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
    ) -> Any:
        body: dict[str, Any] = {
            "action_id": str(action_id or ""),
            "confirm": bool(confirm),
            "edited": bool(edited),
            "interpolation": int(interpolation),
            "interpolation_mode": interpolation_mode,
        }
        if chunks is not None:
            body["chunks"] = [list(row) for row in chunks]
        if reason:
            body["reason"] = reason
        if target:
            body["target"] = dict(target)
        if control_dt_s:
            body["control_dt_s"] = float(control_dt_s)
        if request_id:
            body["request_id"] = request_id
        return self.request(
            "POST", "/api/v1/action/execute", body=body,
            headers=self._control_headers(owner, lock_token, actor),
        )

    def action_record(self, action_id: str) -> Any:
        return self.get(f"/api/v1/action/{quote(str(action_id or ''), safe='')}")

    def ui_snapshot(self, *, task_id: str = "", include_frames: str = "refs",
                    budget_ms: float = 0) -> Any:
        """/ui-snapshot 聚合：状态 + 计划 + 运行覆盖 + 观测帧 + 队列。

        一次调用把「人现在在页面上看到的东西」整包给 Agent，省掉十几轮
        platform_* 读工具。
        """
        query: dict[str, Any] = {"frames": include_frames}
        if task_id:
            query["task_id"] = task_id
        if budget_ms:
            query["budget_ms"] = budget_ms
        return self.get("/ui-snapshot", query=query)

    def action_log(self, task_id: str = "", *, stream: str = "action",
                   offset: int = 0) -> Any:
        """Incremental read of one run's action/watcher event stream.

        ``stream="action"`` maps to the wire name ``vla``——`docs/SYSTEM_EVENTS.md`
        已定调：显示名 Action，wire 名保留 vla（改名会打断已部署的消费端）。
        """
        wire = {"action": "vla", "vla": "vla", "watch": "watch",
                "watcher": "watch"}.get(str(stream or "action").lower())
        if wire is None:
            raise ValueError("stream 必须是 action 或 watch")
        query: dict[str, Any] = {"stream": wire, "offset": int(offset or 0)}
        if str(task_id or "").strip():
            query["task_id"] = str(task_id).strip()
        return self.get("/logs", query=query)

    # ── Canonical per-run authority / watcher API ───────────────────────
    # These helpers intentionally call the resource-shaped HTTP endpoints;
    # they never inspect runtime files.  CLI, MCP and XR-Harness therefore
    # share exactly the same revision/epoch fencing semantics.
    def runtime_state(self, task_id: str) -> Any:
        task_id = str(task_id or "").strip()
        if not task_id: raise ValueError("run_id is required")
        encoded = quote(task_id, safe="")
        return self.get(f"/api/v1/runs/{encoded}")

    def runtime_events(self, task_id: str, *, limit: int = 500) -> Any:
        task_id = str(task_id or "").strip()
        if not task_id: raise ValueError("run_id is required")
        encoded = quote(task_id, safe="")
        return self.get(f"/api/v1/runs/{encoded}/events", query={"limit": max(1, min(int(limit), 5000))})

    def _runtime_post(self, task_id: str, operation: str, payload: Mapping[str, Any] | None = None) -> Any:
        task_id = str(task_id or "").strip()
        if not task_id: raise ValueError("run_id is required")
        encoded = quote(task_id, safe="")
        return self.request("POST", f"/api/v1/runs/{encoded}/{operation}", body=copy.deepcopy(dict(payload or {})))

    def runtime_action(self, task_id: str, command: Mapping[str, Any], *, source: str = "ai",
                       authority_epoch: int | None = None, execution_id: str = "",
                       idempotency_key: str = "", expected_revision: int | None = None) -> Any:
        body: dict[str, Any] = {"source": source, "command": dict(command or {})}
        if authority_epoch is not None: body["authority_epoch"] = int(authority_epoch)
        if execution_id: body["execution_id"] = execution_id
        if idempotency_key: body["idempotency_key"] = idempotency_key
        if expected_revision is not None: body["expected_revision"] = int(expected_revision)
        return self._runtime_post(task_id, "action", body)

    def runtime_watcher(self, task_id: str, state: str, *, source: str = "ai", reason: str = "",
                        step: int | None = None, authority_epoch: int | None = None,
                        execution_id: str = "", expected_revision: int | None = None) -> Any:
        body: dict[str, Any] = {"source": source, "state": state}
        if reason: body["reason"] = reason
        if step is not None: body["step"] = int(step)
        if authority_epoch is not None: body["authority_epoch"] = int(authority_epoch)
        if execution_id: body["execution_id"] = execution_id
        if expected_revision is not None: body["expected_revision"] = int(expected_revision)
        return self._runtime_post(task_id, "watcher", body)

    def runtime_correction(self, task_id: str, instruction: str = "", *, source: str = "human",
                           reason: str = "", authority_epoch: int | None = None,
                           expected_revision: int | None = None) -> Any:
        body: dict[str, Any] = {"source": source, "instruction": instruction}
        if reason: body["reason"] = reason
        if authority_epoch is not None: body["authority_epoch"] = int(authority_epoch)
        if expected_revision is not None: body["expected_revision"] = int(expected_revision)
        return self._runtime_post(task_id, "correction", body)

    def runtime_correction_complete(self, task_id: str, *, source: str = "human", reason: str = "",
                                    authority_epoch: int | None = None,
                                    expected_revision: int | None = None) -> Any:
        body: dict[str, Any] = {"source": source}
        if reason: body["reason"] = reason
        if authority_epoch is not None: body["authority_epoch"] = int(authority_epoch)
        if expected_revision is not None: body["expected_revision"] = int(expected_revision)
        return self._runtime_post(task_id, "correction-complete", body)

    def runtime_takeover(self, task_id: str, *, reason: str = "", require_confirmation: bool = False,
                         expected_revision: int | None = None) -> Any:
        body: dict[str, Any] = {"source": "human", "require_confirmation": bool(require_confirmation)}
        if reason: body["reason"] = reason
        if expected_revision is not None: body["expected_revision"] = int(expected_revision)
        return self._runtime_post(task_id, "takeover", body)

    def runtime_release(self, task_id: str, *, reason: str = "", expected_revision: int | None = None) -> Any:
        body: dict[str, Any] = {"source": "human"}
        if reason: body["reason"] = reason
        if expected_revision is not None: body["expected_revision"] = int(expected_revision)
        return self._runtime_post(task_id, "release", body)

    def runtime_overrides(self, task_id: str = "") -> Any:
        """Read the run-local VLA/Watcher override document and revision."""
        query = {"task_id": task_id} if str(task_id or "").strip() else None
        return self.get("/runtime", query=query)

    def runtime_override_edit(
        self,
        *,
        task_id: str,
        patch: Mapping[str, Any],
        expected_revision: int | None = None,
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
    ) -> Any:
        """CAS-edit a run-local VLA/Watcher override without restarting it."""
        body: dict[str, Any] = {
            "task_id": str(task_id).strip(),
            "patch": copy.deepcopy(dict(patch or {})),
        }
        if expected_revision is not None:
            body["expected_revision"] = int(expected_revision)
        headers = self._control_headers(owner, lock_token, actor)
        encoded_task = quote(str(task_id).strip(), safe="")
        # Newer servers expose the task-id route; the query form keeps this
        # client compatible with a staged deployment where only /runtime is
        # available.  Retry only method/path errors, never a rejected mutation.
        paths = [
            ("/tasks/" + encoded_task + "/runtime", None),
            ("/runtime", {"task_id": str(task_id).strip()}),
        ]
        last: PlatformHttpError | None = None
        for index, (path, query) in enumerate(paths):
            try:
                return self.request("PATCH", path, query=query, body=body, headers=headers)
            except PlatformHttpError as exc:
                last = exc
                if exc.status not in {404, 405, 501}:
                    raise
                try:
                    return self.request("POST", path, query=query, body=body, headers=headers)
                except PlatformHttpError as post_exc:
                    last = post_exc
                    if post_exc.status not in {404, 405, 501}:
                        raise
            if index == len(paths) - 1 and last is not None:
                raise last
        raise PlatformMcpError("runtime override endpoint unavailable")

    def runtime_plan_edit(
        self,
        *,
        task_id: str = "",
        operation: str = "replace",
        instruction: str = "",
        instructions: Sequence[str] | None = None,
        step_id: str = "",
        expected_revision: int | None = None,
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
    ) -> Any:
        body: dict[str, Any] = {"operation": str(operation or "replace").strip()}
        if task_id:
            body["task_id"] = str(task_id).strip()
        if instruction:
            body["instruction"] = str(instruction)
        if instructions is not None:
            body["instructions"] = [str(item) for item in instructions]
        if step_id:
            body["step_id"] = str(step_id)
        if expected_revision is not None:
            body["expected_revision"] = int(expected_revision)
        # PATCH is the canonical hot-edit verb.  Older platform builds expose
        # the same contract on POST; a method-not-allowed response is safe to
        # retry because no mutation was accepted.
        path = "/plan"
        if task_id:
            path = "/tasks/" + quote(str(task_id).strip(), safe="") + "/plan"
        request_headers = self._control_headers(owner, lock_token, actor)
        try:
            return self.request("PATCH", path, body=body, headers=request_headers)
        except PlatformHttpError as exc:
            if exc.status not in {404, 405, 501}:
                raise
            return self.request("POST", path, body=body, headers=request_headers)

    def run(
        self,
        request_payload: Mapping[str, Any],
        *,
        confirm: bool = False,
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
    ) -> Any:
        """Submit one run only after an explicit adapter-side confirmation."""
        if confirm is not True:
            return {
                "ok": False,
                "code": "confirmation_required",
                "error": "platform_run 会启动真实任务；请显式传 confirm=true",
            }
        body = copy.deepcopy(dict(request_payload or {}))
        body["confirm"] = True
        request_headers = self._control_headers(owner, lock_token, actor)
        return self.request("POST", "/run", body=body, headers=request_headers)

    def gripper_zero_calibrate(
        self,
        *,
        confirm: bool = False,
        owner: str = "",
        lock_token: str = "",
        actor: str = "",
    ) -> Any:
        """抓夹零点校准（独立维护操作；厂商 auto-zero 把双侧夹爪压上硬止点，
        全程 ~20-30s）——与发车同款：适配器侧强制显式 confirm=true，避免
        Agent 把探查误变成实体动作。raw POST：本端点不在统一 control-plane
        operation 表内。"""
        if confirm is not True:
            return {
                "ok": False,
                "code": "confirmation_required",
                "error": ("抓夹零点校准会让双侧夹爪压上硬止点（爪内不得有物体）；"
                          "请显式传 confirm=true"),
            }
        request_headers = self._control_headers(owner, lock_token, actor)
        return self.request("POST", "/gripper-zero/calibrate", body={},
                            headers=request_headers)


def _failure_envelope(payload: Any, *, fallback_code: str, status: int = 0,
                      error: str = "") -> dict:
    """Normalize one failed platform response without losing its motion identity.

    A request id is mandatory even when the platform/transport fails before it
    can return one: an Agent must be able to correlate a retry with the action
    that may or may not have been dispatched.
    """
    detail = payload if isinstance(payload, Mapping) else {}
    nested = detail.get("result") if isinstance(detail.get("result"), Mapping) else {}
    request_id = (
        str(detail.get("request_id") or nested.get("request_id") or "").strip()
        or uuid.uuid4().hex
    )
    code = str(
        detail.get("code") or nested.get("code") or fallback_code
        or "platform_error"
    )
    dispatched = detail.get("dispatched", nested.get("dispatched"))
    outcome = detail.get("outcome", nested.get("outcome"))
    if outcome is None:
        outcome = "unknown" if status >= 500 else "not_dispatched"
    body = {
        "ok": False,
        "status": (detail.get("status") if isinstance(detail.get("status"), int)
                   else (status or None)),
        "code": code,
        "error": error or str(detail.get("error") or nested.get("error")
                              or code),
        "request_id": request_id,
        "dispatched": bool(dispatched) if dispatched is not None else None,
        "outcome": str(outcome),
        "terminal": bool(detail.get("terminal", nested.get("terminal", False))),
    }
    if "executed" in detail or "executed" in nested:
        # None is meaningful here: a dispatched-but-unconfirmed action must not
        # be flattened into "executed: false".
        body["executed"] = detail.get("executed", nested.get("executed"))
    # Keep the original error body (already redacted by the HTTP client) and
    # any recovery hint additively; older MCP callers only read ok/error.
    if detail:
        body["details"] = redact_secrets(detail, preserve_lock_token=False)
    for key in ("next", "fix", "retry", "issues", "expected_groups",
                "target_group"):
        value = detail.get(key, nested.get(key))
        if value is not None:
            body[key] = value
    return {key: value for key, value in body.items()
            if value is not None or key == "executed"}


def _tool_result(fn: Callable[[], Any], *, preserve_lock_token: bool = False) -> Any:
    """Convert adapter errors into stable MCP JSON rather than traceback text."""

    try:
        value = fn()
        return redact_secrets(value, preserve_lock_token=preserve_lock_token)
    except PlatformHttpError as exc:
        return _failure_envelope(
            exc.payload, fallback_code=f"http_{exc.status}",
            status=exc.status, error=str(exc))
    except PlatformMcpError as exc:
        # The request may have reached the platform before the socket failed;
        # never claim it was not dispatched.
        return _failure_envelope(
            {}, fallback_code="transport_unavailable", status=0,
            error=str(exc)) | {"outcome": "unknown"}
    except (ValueError, TypeError) as exc:
        return _failure_envelope(
            {"code": "validation_failed", "outcome": "not_dispatched",
             "dispatched": False}, fallback_code="validation_failed",
            error=str(exc))


MCP_INSTRUCTIONS = """你是具身联调平台（XR Cerebellum）的具身 Agent。平台与 XR-Harness、VLA、Watcher、
RAP 运行时解耦；默认只暴露 5 个 wire 工具，每个工具内部按 op 覆盖一整片能力：
**一次调用就该拿到你要的东西**，不要为了探路连打十几个读。

## 五个 wire 工具
platform(op, params)  平台唯一入口：snapshot / run_context / read / write / control / cards / attachment /
                      recording_start / recording_stop / recording_status
motion(op, params)    run（队列/推理/执行，等价旧 motion_run）或 action（RAP 原子动作）
look(...)             看现场、最近 N 秒、任意时间窗；像素直接作为 MCP 图片块返回
rap(...)              RAP 能力入口；设备派生 rap_<capability> 若启用会与这五个并存
pipeline(steps, ...)  多步编排；子步骤用 {tool,arguments}，旧 {op,...} 写法仍可用，各步独立鉴权

工具名以 tools/list 和本任务授权为准。旧细粒度名（platform_read、platform_write、
motion_run 等）只是服务端实现和 v1 冻结 profile 的兼容契约；本会话没有广告它们
就不要当作备用入口。instruction/description 不改变权限、默认值、确认标志或安全停。

## 访问/连通：一次 snapshot，先不取像素
用户问能不能访问机器人、平台是否连通或画面是否可读时，先且只做一次
platform(op="snapshot")（无参数；默认帧 refs，不要 inline）。它已带运行状态、
System0 连接/健康、RAP、相机与运动就绪摘要。只有用户明确要像素或额外状态时才扩展读取。要现场图片和状态，
同一次 snapshot 传 params={"include_frames":"inline"}。还要任务上下文时，一次调用
platform(op="read", params={"sections":"snapshot,run_context,frames","include_frames":"inline"})。
不要因为一句连通性询问去读 cards/registries/settings/mail。
回报时把「平台可达、状态/画面可读」与「有权限控制、当前允许发车」分开说：
snapshot 能读不等于能控制；控制仍受 profile 权限、当前服务端准入与 confirm 约束。

## 显式队列任务：直接一次 queue
用户明确要求把任务交给平台队列执行时，用
motion(op="run", params={"mode": "queue", "instruction": "…"})
（多步用 plan=[...]；等价旧 motion_run(mode="queue", ...)）。
用户已授权就直接带 confirm=true 提交一次；只有用户要求预览、授权不明确或客户端
策略要求时才先不带 confirm（服务器回 requires_confirmation 预览），确认后再提交。
用户说「只跑 N 圈/cycles」时，在同一个 params 里带 **cycles=N**（1–2000）；旧版
显式 rounds=N 会归一为同一个 cycles，cycles/rounds/overrides.cycles 若同时出现必须
一致，非整数或越界直接拒绝且不发车。不要为本次预算去改全局 settings.cycles。
回执里的 effective.cycles 就是实际交给 worker 的预算；Human Watcher 的
watcher_backend 为 null（没有模型后端），不要把它读成 Kimi 判定。
不要先跑 mode="infer"/独立 VLA 推理做预检，也不要因队列请求去改 cards/registries/
全局 settings；卡片或覆盖项只在用户明确指定时使用。
队列发车即返回，结果走邮件/事件流；仍以当前服务端受理/准入为准。发车状态未知
（dispatched/outcome=unknown 或传输失败）时，先按回执里的 task_id/run 回执核对，
再决定是否重试；不要盲目重试。execute/action 等直接驱动动作仍按原有 dry_run/confirm 语义；
直接驱动/只推理的 rounds 仍是每轮执行/预演次数，与队列 cycles 不是同一个字段。

## 改配置：写
platform(op="write", params={"changes": [{"path": "settings.judge_interval_s", "value": 0.5}]})
—— 多域变更在一次自动租约内提交，失败参数级回滚；你不需要自己 platform_lock。
写前想校验就加 validate_only=true。密钥只回 set 与尾号，永远不要写出明文密钥。

## 独立录制（不依赖 run）
platform(op="recording_status") 读当前设备时间段的独立录制状态；
platform(op="recording_start", params={"skip_action_wait": true}) 开始
（默认 true=只录动作窗口，显式 false=连续录制；name 可选）；
platform(op="recording_stop", params={"session_id": "rec-…"}) 停止
（session_id 可省略，只停录制）。scope 是当前设备时间段、可跨 run/Agent，
不启动或停止 run、VLA、机器人。motion(op="action", params={"action":
"record_start|record_stop"}) 是 RAP 设备录像，不是平台独立录制。

## 运动原语
motion(op="run", params={"mode": "infer", ...}) 只推理不动；
motion(op="run", params={"mode": "execute", "chunks": [...], "confirm": true}) 才执行；
motion(op="action", params={"action": "home"}) 走 RAP 原子动作；stop 是安全通道。

## 判定方式：每个 run 自己选
- 省略 watcher_scheme 或沿用 link/human/rules：使用配置的模型、人工或规则判定。旧 wallbrain_choice 自动映射到 link 的 P12a 提示词。
- motion mode=queue 顶层可带 watcher_scheme（也接受等价的 overrides.watcher_scheme）：
  motion(op="run", params={"mode":"queue","plan":["拿起杯子"],"watcher_scheme":"agent"})
  平台不启动内置 VLM 判定，/run 回执的 watcher.credential 是该 run 唯一一次返回的 scoped 凭据。
  观察：platform(op="run_context", params={"task_id": "run-…"}) 的 watcher 块给
  mode/status/authority/authority_epoch/revision/step；也可用 look 或 read 的
  events/mail（since 游标）。
  提交：platform(op="control", params={"domain":"watcher","operation":"judge",
  "payload":{"task_id":"run-…","watcher_token":"<credential>",
  "state":"complete|error|mistake|ongoing","expected_revision":N,
  "expected_step":K,"decision_id":"unique-id","reason":"…"}})。凭据不进快照/事件/日志；
  只有该 run 的 agent 模式接受，迟到/过期/重复/跨 run 判定在副作用前被拒绝。
- watcher_scheme="none"：被动执行，只跑任务与邮件/事件，不产生任何 verdict。
- Agent 也可对平台/人工 run 只读观察；不会因此取得判定权。

## 安全纪律（不可协商）
- 直接驱动机械臂（execute/action）必须 confirm=true；stop 永远免确认且不被锁阻塞
  （platform(op="control", params={"domain": "run", "operation": "stop"})）。
- 队列是否先预览按上面的规则：只有预览/授权不明确/客户端策略要求时才省略 confirm；
  任何 confirm=true 都表示用户已授权，按原语义提交一次。
- chunks 的含义以回执 layout 为准：Desktop 是绝对末端位姿；RoboDojo joint14 是左右各 6 个
  关节角（rad）加夹爪目标，40 ms/行，不是 XYZ。
- 推理失败 ≠ 运动失败：code=inference_failed 表示没有动作被执行；code=motion_failed 才是机械臂侧失败。
- 有一个 run 在跑时，独立动作执行会 409：先停/接管，或改用 queue 模式。
- 任务冻结后不会因为 compact wire 而扩大授权：op、公开参数与 pipeline 子步骤都必须
  落在原始 groups 里；伪造嵌套 actor/owner/lock、改 mode 或跳确认都会在副作用前被拒绝。

## RAP 与附件
rap(op="profiles") 看设备能力；其余能力用 rap(op="call", params={"targets": [...]})，
默认 dry_run 只校验，confirm=true 才执行。rap(op="state"/"obs") 读位姿与观测。
读面和动作结果默认只给帧引用；要像素用 platform(op="attachment", params={"ref": "...", "format": "jpeg"})。
大日志/长历史用 since/offset/limit 增量取，或用 budget_bytes 让平台按预算降级（降级写 warnings）。
""".strip()


# ------------------------------------------------- 三块内核的 HTTP 方法 -------
#
# 客户端只做「把 Agent 语义翻译成平台端点」，不含业务规则：读=GET /agent-surface，
# 写=POST /agent-surface/write，动作=POST /api/v1/action/run|infer|execute，
# RAP=POST /control-plane(domain=rap)，附件=既有只读端点。每个方法都接受
# ``timeout_s``，因为 motion/RAP 的同步等待远超默认 30s。


def _client_look(self: "ControlPlaneClient", params: Mapping[str, Any], *,
                 actor: str = "", timeout_s: float | None = None) -> Any:
    """看现场（当前帧 / 时间窗多帧 / 指定帧率抽帧）→ /agent-surface?sections=frames。"""
    query = {key: value for key, value in (params or {}).items()
             if value not in (None, "", [], {})}
    return self.request("GET", "/agent-surface", query=query,
                        headers=self._control_headers(actor=actor),
                        timeout_s=timeout_s)


def _client_read(self: "ControlPlaneClient", params: Mapping[str, Any], *,
                 actor: str = "", owner: str = "", timeout_s: float | None = None) -> Any:
    query = {key: value for key, value in (params or {}).items()
             if value not in (None, "", [], {})}
    return self.request("GET", "/agent-surface", query=query,
                        headers=self._control_headers(owner=owner, actor=actor),
                        timeout_s=timeout_s)


def _client_recording_status(self: "ControlPlaneClient", *, machine_id: str | None = None,
                             actor: str = "",
                             timeout_s: float | None = None) -> Any:
    """平台独立录制状态：当前设备时间段（不是某个 run 的录像）。"""
    query = {} if machine_id is None else {"machine_id": machine_id}
    return self.request("GET", "/recordings/independent", query=query,
                        headers=self._control_headers(actor=actor),
                        timeout_s=timeout_s or 60.0)


def _client_recording_start(self: "ControlPlaneClient", *, skip_action_wait: bool = True,
                            name: str = "", machine_id: str | None = None,
                            actor: str = "",
                            timeout_s: float | None = None,
                            recording_mode: str | None = None,
                            brain_session_id: str | None = None) -> Any:
    """启动独立录制；默认跳过 Action 等待，与旧 RAP record_start 无关。"""
    body: dict[str, Any] = {
        "skip_action_wait": True if skip_action_wait is None else skip_action_wait,
    }
    selected_name = str(name or "").strip()
    if selected_name:
        body["name"] = selected_name
    if machine_id is not None:
        body["machine_id"] = machine_id
    if recording_mode is not None:
        body["recording_mode"] = recording_mode
    if brain_session_id is not None:
        body["brain_session_id"] = brain_session_id
    return self.request("POST", "/recordings/independent/start", body=body,
                        headers=self._control_headers(actor=actor),
                        timeout_s=timeout_s or 120.0)


def _client_recording_stop(self: "ControlPlaneClient", *, session_id: str = "",
                           machine_id: str | None = None,
                           actor: str = "", timeout_s: float | None = None) -> Any:
    """只停独立录制会话；不调用 motion/RAP，也不停止 run/VLA/机器人。"""
    body: dict[str, Any] = {}
    selected_session = str(session_id or "").strip()
    if selected_session:
        body["session_id"] = selected_session
    if machine_id is not None:
        body["machine_id"] = machine_id
    return self.request("POST", "/recordings/independent/stop", body=body,
                        headers=self._control_headers(actor=actor),
                        timeout_s=timeout_s or 120.0)


def _client_write(self: "ControlPlaneClient", body: Mapping[str, Any], *, actor: str = "",
                  owner: str = "", lock_token: str = "",
                  timeout_s: float | None = None) -> Any:
    # With an explicit lease token, an omitted owner means "authorize by token"
    # rather than silently attaching this adapter's default owner.  That keeps
    # a token acquired by a different owner usable for platform_write while
    # still validating an owner when the caller provides one.
    keep_default_owner = not lock_token or bool(owner)
    return self.request(
        "POST", "/agent-surface/write", body=dict(body or {}),
        headers=self._control_headers(
            owner=owner, lock_token=lock_token, actor=actor,
            default_owner=keep_default_owner),
        timeout_s=timeout_s,
        include_default_owner=keep_default_owner,
    )


def _client_motion_run(self: "ControlPlaneClient", body: Mapping[str, Any], *,
                       actor: str = "", timeout_s: float | None = None) -> Any:
    path = "/api/v1/action/run"
    return self.request("POST", path, body=dict(body or {}),
                        headers=self._control_headers(actor=actor),
                        timeout_s=timeout_s or 1800.0)


def _queue_effective(payload: Mapping[str, Any]) -> dict:
    """The config this run actually landed with (from the /run acceptance reply).

    Agent 需要知道「平台自动搭配了什么」——执行方案、Watcher、后端、真实
    cycles——这不是额外查询，`/run` 的受理回执里就带着。

    A human Watcher has no model backend.  The legacy REST field keeps its
    historical populated value, but the compact receipt reports the fact that
    actually applies: ``watcher_backend=null`` for human judging.
    """
    keys = ("execution_scheme", "watcher_scheme", "watcher_backend", "run_mode",
            "cycles", "vla_backend", "master_follow", "quick_takeover", "takeover_replay",
            "group_id", "group_name", "instruction", "monitor", "monitor_params")
    effective = {key: payload[key] for key in keys if key in payload}
    if "watcher_backend_effective" in payload:
        effective["watcher_backend"] = payload["watcher_backend_effective"]
    elif effective.get("watcher_scheme") == "human":
        effective["watcher_backend"] = None
    return effective


def _run_context_hint(task_id: str) -> str:
    return (f'platform(op="run_context", params={{"task_id": '
            f'"{task_id}"}})')


def _mail_cursor_literal(value: Any) -> str:
    """Quote an opaque mail cursor exactly as the canonical schema expects."""
    return json.dumps(str(value), ensure_ascii=False)


def _mail_hint(task_id: str, *, since: Any = None, scope: str = "run") -> str:
    if since not in (None, ""):
        return (f'platform(op="read", params={{"sections":"mail",'
                f'"task_id":"{task_id}","scope":"{scope}",'
                f'"since":{_mail_cursor_literal(since)},"wait_s":25}})')
    return (f'platform(op="read", params={{"sections":"mail",'
            f'"task_id":"{task_id}","scope":"{scope}"}})')


def _events_hint(task_id: str) -> str:
    return (f'platform(op="read", params={{"sections":"events",'
            f'"task_id":"{task_id}"}})')


def _watcher_mode(scheme: Any) -> str:
    scheme = str(scheme or "").strip().lower()
    if scheme == "agent":
        return "agent"
    if scheme == "none":
        return "none"
    if scheme == "human":
        return "human"
    return "platform"


def _watcher_receipt(payload: Mapping[str, Any], task_id: str) -> dict[str, Any]:
    """Chosen/effective watcher mode + only the hints that mode needs.

    The credential (when present) is copied from the one-time /run receipt and
    is never persisted by this module.  Omitted fields preserve existing
    platform watchers; no global default is changed.
    """
    scheme = str(payload.get("watcher_scheme") or "").strip().lower() or None
    mode = _watcher_mode(scheme)
    backend = payload.get("watcher_backend")
    if "watcher_backend_effective" in payload:
        backend = payload["watcher_backend_effective"]
    elif mode == "human":
        # A human Watcher has no model backend.  The REST field keeps its
        # historical populated value; this receipt matches effective.
        backend = None
    receipt: dict[str, Any] = {
        "mode": mode,
        "scheme": scheme,
        "backend": backend,
    }
    if mode == "agent":
        allowed = (payload.get("ok", True) is not False
                   and payload.get("accepted", True) is not False
                   and not payload.get("error")
                   and payload.get("started") is not False)
        agent = (payload.get("agent_watcher")
                 if isinstance(payload.get("agent_watcher"), Mapping) else {})
        credential = (str(agent.get("credential") or "").strip()
                      if allowed else "")
        receipt["credential"] = credential or None
        receipt["credential_type"] = agent.get("credential_type") if allowed else None
        receipt["scopes"] = list(agent.get("scopes") or []) if allowed else []
        receipt["judge"] = (
            'platform(op="control", params={"domain":"watcher",'
            '"operation":"judge","payload":{"task_id":"' + task_id +
            '","watcher_token":"<watcher.credential>",'
            '"state":"complete|error|mistake|ongoing",'
            '"expected_revision":<watcher.revision>,'
            '"expected_step":<watcher.step>,'
            '"authority_epoch":<watcher.authority_epoch>,'
            '"decision_id":"<unique>"}})')
        receipt["note"] = ("只有携带 /run 回执 watcher.credential 的调用方能提交；"
                           "先 run_context 取 revision/step，再 judge。未提交终局时"
                           "平台只报告 incomplete/error，不伪造成功。")
        if not allowed:
            receipt["judge"] = None
            receipt["note"] = ("执行链未确认启动：本次不发判定凭据；"
                               "先用 run_context/robot_status 核实后再重新发车。")
    elif mode == "none":
        receipt["judge"] = None
        receipt["note"] = ("被动执行：没有判定进程，也不会产生 complete/error；"
                           "结果只反映执行链自身结束状态。")
    else:
        receipt["judge"] = None
        receipt["note"] = ("平台/人工判定由既有判定头负责；Agent 只用 run_context/"
                           "事件/邮件观察，不取得判定权。")
    return receipt


def _drop_watcher_credential(result: dict) -> None:
    """A startup failure must not hand the caller a usable-looking token."""
    watcher = result.get("watcher")
    if not isinstance(watcher, dict) or watcher.get("mode") != "agent":
        return
    watcher["credential"] = None
    watcher["credential_type"] = None
    watcher["scopes"] = []
    watcher["judge"] = None
    watcher["note"] = ("执行链未确认启动：本次不发判定凭据；"
                       "请先用 run_context/robot_status 核实后再重新发车。")


#: 队列发车后「等执行链真正进入 running」的上限（秒）。这只等启动、不等终局：
#: 平台自主执行，终局由邮件/事件送达。
QUEUE_START_CONFIRM_S = 10.0

#: Run 的终局相位（到了就说明启动窗口结束，无论成功失败）。
_TERMINAL_PHASES = {"complete", "completed", "error", "terminated", "stopped",
                    "failed", "cancelled"}


def _confirm_started(client: "ControlPlaneClient", task_id: str,
                     *, budget_s: float | None = None) -> dict:
    """Wait (bounded) until the run phase is ``running``, not until it ends.

    平台开了 fast-accept 时 `/run` 立刻回 202 + `startup_state=starting`：受理 ≠ 真跑起来。
    Agent 要能说「已在跑」，所以这里短轮询 runtime 相位（默认 ≤10s）：running 立即返回；
    终局则如实报失败；超时仍未知就回 `started:null`，绝不把「还在起」说成「已在跑」。
    """
    import time as _time

    if not task_id:
        return {"started": None, "phase": None, "startup_state": "unknown"}
    budget = QUEUE_START_CONFIRM_S if budget_s is None else float(budget_s)
    try:
        budget = float(os.environ.get("CEREBELLUM_MCP_QUEUE_START_WAIT_S", budget))
    except ValueError:
        pass
    deadline = _time.monotonic() + max(0.0, min(budget, 60.0))
    phase = None
    while True:
        try:
            snapshot = client.read({"sections": "runtime", "task_id": task_id,
                                    "detail": "summary"}) or {}
            runtime = (((snapshot.get("sections") or {}).get("runtime") or {})
                       .get("runtime") or {})
            phase = str(runtime.get("phase") or "").lower() or None
        except PlatformMcpError:
            phase = None
        if phase == "running":
            return {"started": True, "phase": phase, "startup_state": "running"}
        if phase in _TERMINAL_PHASES:
            return {"started": False, "phase": phase, "startup_state": "failed",
                    "error": f"执行链在启动阶段结束（phase={phase}）"}
        if _time.monotonic() >= deadline:
            return {"started": None, "phase": phase, "startup_state": "starting"}
        _time.sleep(0.25)

#: 队列发车回执里「结果怎么收」的提示：有 webhook 订阅就走推送，否则给游标订阅。


def _subscription_hint(client: "ControlPlaneClient", task_id: str) -> dict:
    """Tell the caller how THIS run result will reach them.

    两条通道二选一，不猜：有启用中的 webhook 订阅就报 webhook；否则给出当前 outbox
    游标，让 Agent 直接用 platform_read(sections="mail", since=<cursor>) 订阅。
    读不到邮件面也不影响发车，只是提示降级为「稍后用 mail 读」。
    """
    try:
        info = client.request("GET", "/mails", query={"scope": "all"}) or {}
    except Exception as exc:  # noqa: BLE001 - hint 失败绝不拖垮发车回执
        return {"mode": "unknown", "task_id": task_id or None,
                "error": f"{type(exc).__name__}: {exc}",
                "next": 'platform(op="read", params={"sections":"mail","scope":"all"})'}
    if not isinstance(info, dict):
        info = {}
    cursor = info.get("cursor")
    subscribers = [item for item in (info.get("subscribers") or [])
                   if isinstance(item, dict) and item.get("enabled", True)]
    if task_id:
        next_hint = _mail_hint(task_id, since=cursor)
    elif cursor not in (None, ""):
        next_hint = (f'platform(op="read", params={{"sections":"mail",'
                     f'"scope":"all","since":{_mail_cursor_literal(cursor)},'
                     f'"wait_s":25}})')
    else:
        next_hint = ('platform(op="read", params={"sections":"mail",'
                     '"scope":"all","wait_s":25})')
    if subscribers:
        return {
            "mode": "webhook",
            "task_id": task_id or None,
            "subscribers": [{"id": item.get("id"), "name": item.get("name"),
                             "events": item.get("events") or []}
                            for item in subscribers],
            "cursor": cursor,
            "note": ("平台会把这次 run 的 task_result/task_step 推送到上述订阅地址；"
                     "推送失败进重试队列，仍可用 cursor 补读。"),
            "fallback": next_hint,
        }
    return {
        "mode": "cursor",
        "task_id": task_id or None,
        "cursor": cursor,
        "note": ("没有注册 webhook 订阅：保存 cursor，用 platform(op=\"read\") 的 "
                 "mail.since 长轮询收取本次结果（有新件立即返回，不需要邮件系统）。"),
        "next": next_hint,
    }

def _client_queue_run(self: "ControlPlaneClient", request: Mapping[str, Any], *,
                      wait_s: float = 0, confirm: bool = False, actor: str = "",
                      timeout_s: float | None = None) -> Any:
    """Submit a queue run through ``/run`` and return as soon as it is running.

    **队列是平台自主执行**：一旦平台受理并确认执行链起来了，MCP 就该立刻返回，
    不需要挂到终局——任务结果由平台自己的邮件（`task_result`）和事件流送达。
    所以默认 `wait_s=0`：拿到 `accepted/started` 就回，附带落地配置与「怎么收结果」。

    `wait_s>0` 是给「确实要同步等终局」的调用方的可选阻塞（脚本/一次性任务），
    不是队列模式的默认姿势。
    """
    if not confirm:
        # 与旧 platform_run 同款：未确认不发车，但给出「将要发生什么」的预览。
        preview = dict(request or {})
        return {
            "ok": True,
            "accepted": False,
            "preview": True,
            "requires_confirmation": True,
            "request": preview,
            "message": ("未发车：这是预览。确认后带 confirm=true 再调用一次；"
                        "平台会按本次请求/卡片/平台默认选择判定方式，并回传"
                        "实际 watcher 模式与凭据（若选择 agent）。"),
            "note": ("队列是平台自主执行：发车后本调用立即返回，不必等跑完；"
                     "结果走邮件与事件流。"),
        }
    payload = self.request("POST", "/run", body=dict(request or {}),
                           headers=self._control_headers(actor=actor),
                           timeout_s=timeout_s or 180.0)
    payload = payload if isinstance(payload, Mapping) else {}
    task_id = str(payload.get("task_id") or "").strip()
    started = payload.get("started")
    accepted = bool(payload.get("accepted", True))
    watcher = _watcher_receipt(payload, task_id)
    result: dict = {
        "ok": bool(payload.get("ok", True)),
        "accepted": accepted,
        "started": started,
        "startup_state": payload.get("startup_state"),
        "task_id": task_id or None,
        "effective": _queue_effective(payload),
        "watcher": watcher,
        # Canonical compact-wire calls, not the retired flat tool names.  One
        # hint per destination; the Agent receipt itself stays free of copies.
        "observe": {
            "context": _run_context_hint(task_id),
            "mail": _mail_hint(task_id),
            "events": _events_hint(task_id),
            "stop": 'platform(op="control", params={"domain":"run","operation":"stop"})',
        },
    }
    mode = watcher["mode"]
    if mode == "agent":
        result["note"] = ("Agent 异步判定已选择：平台不启动内置判定进程；保存 "
                          "watcher.credential，先用 run_context 取 revision/step，"
                          "再用 watcher.judge 提交终局。未提交终局时结果为 "
                          "incomplete/error，脚本断连不会伪造成功。")
    elif mode == "none":
        result["note"] = ("被动执行已选择：平台不启动判定，也不会产生 complete/"
                          "error；只报告执行链自身结束状态。")
    else:
        result["note"] = ("队列已交给平台自主执行：既有判定头负责 verdict，"
                          "结果经邮件与事件流送达；本调用不等待终局。")
    # 「结果怎么收」提前告诉调用方：有 webhook 走推送，否则给游标订阅位点。
    result["subscription"] = _subscription_hint(self, task_id)
    if payload.get("error"):
        result["error"] = payload["error"]
    if started is False:
        result["ok"] = False
        result["error"] = payload.get("error") or "执行链未能启动"
        _drop_watcher_credential(result)
    # fast-accept 时 /run 只表示「受理」，这里短等执行链真正 running（最多 ~10s），
    # 让回执里的 started 可信：true=已在跑 / false=启动失败 / null=仍在起。
    if not (wait_s and float(wait_s) > 0) and task_id:
        if started is None or result.get("startup_state") == "starting":
            confirm = _confirm_started(self, task_id)
            result.update(confirm)
            if confirm.get("started") is False:
                result["ok"] = False
                _drop_watcher_credential(result)
    if not wait_s or float(wait_s) <= 0 or not task_id:
        return result
    # 可选：显式要求同步等终局（脚本/一次性任务），才在这里阻塞。
    terminal = _wait_for_terminal(self, task_id, wait_s=float(wait_s))
    return {**result, "waited": True, "terminal": terminal}


def _wait_for_terminal(client: "ControlPlaneClient", task_id: str, *, wait_s: float) -> dict:
    """Poll the run until a terminal phase or the wait budget expires."""
    import time as _time

    deadline = _time.monotonic() + max(1.0, min(wait_s, 3600.0))
    last: dict = {}
    while True:
        try:
            last = client.read({"sections": "runtime", "task_id": task_id, "detail": "summary"}) or {}
        except PlatformMcpError as exc:
            return {"ok": False, "task_id": task_id, "error": str(exc), "last": last}
        runtime = (((last.get("sections") or {}).get("runtime") or {}).get("runtime") or {})
        phase = str(runtime.get("phase") or "").lower()
        if phase in {"complete", "completed", "error", "terminated", "stopped", "failed"}:
            return {"ok": phase in {"complete", "completed"}, "task_id": task_id,
                    "phase": phase, "result": last}
        if _time.monotonic() >= deadline:
            return {"ok": False, "task_id": task_id, "phase": phase or "running",
                    "timeout": True, "result": last}
        _time.sleep(2.0)


def _client_motion_action(self: "ControlPlaneClient", action: str,
                          params: Mapping[str, Any] | None = None,
                          *, dry_run: bool = False, confirm: bool = False,
                          actor: str = "", timeout_s: float | None = None) -> Any:
    action = str(action or "").strip().lower()
    body = dict(params or {})
    if dry_run:
        body["dry_run"] = True
    if confirm:
        body["confirm"] = True
    # RAP 原子动作走统一控制面（rap 域 / ops 域），执行路径与 /run 共用 run 闸。
    # 语义动作 → rap 域 `action`（域内先按当前 runtime 能力清单判「有没有这项能力」，
    # 有才拼 targets；没有就回 capability_unavailable 且不发 RPC）。
    # 2026-10-26 现场评估发现旧映射把这些动作用成了 rap(op="call")——call 要求
    # 原始 targets，于是 motion_action(action="home") 直接 400「call 需要
    # targets=...」；stop/夹爪零点/关节归零仍各走自己的安全通道。
    mapping = {
        "home": ("rap", "action"),
        "grippers": ("rap", "action"),
        "set_trajectory_targets": ("rap", "action"),
        "pause": ("rap", "action"),
        "cancel": ("rap", "action"),
        "record_start": ("rap", "action"),
        "record_stop": ("rap", "action"),
        "record_status": ("rap", "action"),
        "stop": ("run", "stop"),
        "action_status": ("rap", "action_status"),
        "gripper_baseline": ("rap", "action"),
        "calibrate_gripper_zero": ("ops", "gripper_zero"),
        "joint_zero": ("ops", "joint_zero"),
    }
    domain, operation = mapping.get(action, ("rap", action or "profiles"))
    # The typed tool argument owns the semantic action.  A stale/malicious
    # params.action must not turn a reviewable home preview into a stop or a
    # different motion route.
    body["action"] = action
    return self.call(domain, operation, body, actor=actor, confirm=confirm,
                     timeout_s=timeout_s or 120.0)


def _client_rap(self: "ControlPlaneClient", op: str, params: Mapping[str, Any], *,
                actor: str = "", timeout_s: float | None = None) -> Any:
    body = dict(params or {})
    body.setdefault("op", op)
    body.setdefault("operation", op)
    return self.call("rap", op, body, actor=actor, timeout_s=timeout_s or 120.0)


def _client_attachment(self: "ControlPlaneClient", ref: str, *, format: str = "meta",
                       inline: bool = False, actor: str = "",
                       timeout_s: float | None = None) -> Any:
    """Resolve an attachment reference into metadata or bytes.

    References are generated by the read/motion surfaces.  Live camera refs map
    to existing read-only endpoints; exact ``rap-observation`` refs resolve from
    this adapter's bounded, expiring sample cache and never fall back to a newer
    camera frame.
    """
    import base64

    ref = str(ref or "").strip()
    fmt = str(format or "meta").strip().lower()
    if fmt not in {"meta", "jpeg", "jpg", "png", "json", "text", "zip"}:
        raise ValueError("format 必须是 meta / jpeg / json / text / zip")
    local_rap = _rap_observation_attachment(ref, fmt)
    if local_rap is not None:
        return local_rap
    kind, _, rest = ref.partition("://")
    if not _:
        kind, _, rest = ref.partition(":")
    kind = kind.strip().lower()
    if kind in {"attachment", "frame", "rap"}:
        parts = [part for part in rest.split("/") if part]
        # frame:<stream>/<id> 这种写法没有 "frame/" 前缀，补一个统一处理。
        if kind == "frame" and parts and parts[0] not in {"frame", "frames"}:
            parts = ["frames", *parts]
        # 接受三种帧引用写法（读面自己回的是第一种）：
        #   attachment://frame/<stream_id>/<frame_id>
        #   frame:<stream_id>/<frame_id>
        #   rap://frames/<stream_id>/<frame_id>
        if parts and parts[0] in {"frame", "frames"}:
            if len(parts) < 3:
                raise ValueError(
                    "帧引用需要 stream_id 与 frame_id：attachment://frame/<stream_id>/<frame_id>"
                    "（stream_id = camera_front / camera_left / camera_right；"
                    f"收到 {ref!r}）。历史精确帧请用 rec:<task_id>/<asset> 或录制包。")
            stream_id, frame_id = parts[1], parts[2]
            # Exact refs must never silently become "latest".  Only an explicit
            # latest/current token keeps the compatibility endpoint; every
            # other id goes through exact bounded-cache/history resolution.
            latest_ref = str(frame_id).strip().lower() in {"latest", "current", "now"}
            if latest_ref:
                path = f"/frames/latest/{quote(str(stream_id), safe='')}"
                note = ("显式最新帧引用：返回该路当前最新画面；frame_id=latest 仅作"
                        "调用方标记。要某一张历史帧请用 look 返回的精确 frame_id。")
            else:
                path = (f"/frames/frame/{quote(str(stream_id), safe='')}/"
                        f"{quote(str(frame_id), safe='')}")
                note = ("返回请求的精确帧；若该帧已不在观测缓存/有界历史窗口内，"
                        "会返回 frame_not_found / frame_expired，不会回退成最新帧。")
            try:
                fetched = self.request("GET", path,
                                       headers=self._control_headers(actor=actor),
                                       timeout_s=timeout_s, raw_response=True)
            except PlatformHttpError as exc:
                details = exc.payload if isinstance(exc.payload, Mapping) else {}
                code = str(details.get("code") or
                           ("frame_expired" if exc.status == 410 else "frame_not_found"))
                result = {
                    "ok": False, "status": exc.status, "ref": ref, "kind": "frame",
                    "stream_id": stream_id, "frame_id": frame_id,
                    "code": code, "error": str(exc),
                    "hint": ("用 look(what=\"current\") 重取当前帧，或用 "
                             "look(what=\"recent\"/\"window\") 取历史；确实要最新帧时"
                             "请显式使用 attachment://frame/<stream_id>/latest。"),
                }
                if details:
                    result["details"] = details
                return result
            fetched = fetched if isinstance(fetched, dict) else {}
            if fmt == "meta":
                return {
                    "ok": True, "ref": ref, "kind": "frame",
                    "stream_id": stream_id, "frame_id": frame_id,
                    "exact": not latest_ref,
                    "content_type": fetched.get("content_type") or "image/jpeg",
                    "byte_length": int(fetched.get("bytes") or 0),
                    "note": note,
                }
            return {
                "ok": True, "ref": ref, "kind": "frame",
                "stream_id": stream_id, "frame_id": frame_id,
                "exact": not latest_ref,
                "content_type": fetched.get("content_type") or "image/jpeg",
                "base64": fetched.get("base64") or "",
                "byte_length": int(fetched.get("bytes") or 0),
                "note": note,
            }
        raise ValueError(
            f"无法解析附件引用：{ref!r}。可用形式：attachment://frame/<stream_id>/<frame_id>、"
            "act:<action_id>、rec:<task_id>/<asset>、log:<task_id>/<stream>、"
            "judge:<task_id>/<seq>/<cam>")
    if kind == "act":
        action_id = rest.split("/")[0]
        return self.request("GET", f"/api/v1/action/{action_id}",
                            headers=self._control_headers(actor=actor),
                            timeout_s=timeout_s)
    if kind == "rec":
        task_id, _, asset = rest.partition("/")
        asset = asset or "manifest"
        return self.request("GET", f"/recordings/{task_id}/{asset}",
                            headers=self._control_headers(actor=actor),
                            timeout_s=timeout_s)
    if kind == "log":
        task_id, _, stream = rest.partition("/")
        return self.request("GET", "/logs", query={"task_id": task_id,
                                                   "stream": stream or "vla"},
                            headers=self._control_headers(actor=actor),
                            timeout_s=timeout_s)
    if kind == "judge":
        task_id, _, tail = rest.partition("/")
        seq, _, cam = tail.partition("/")
        return self.request("GET", f"/runs/{task_id}/judge_frames/seq{seq}_{cam}.jpg",
                            headers=self._control_headers(actor=actor),
                            timeout_s=timeout_s)
    raise ValueError(
        "不支持的附件引用：可用 rap://frames/<id>、act:<action_id>、rec:<task_id>/<asset>、"
        "log:<task_id>/<stream>、judge:<task_id>/<seq>/<cam>")


def _install_core_methods(cls: type) -> None:
    """Attach the Agent-surface client methods to :class:`ControlPlaneClient`.

    They live outside the class body so the historical methods above stay
    readable in one block; the names are stable and tested through the class.
    """
    for name, function in {
        "read": _client_read,
        "write": _client_write,
        "motion_run": _client_motion_run,
        "queue_run": _client_queue_run,
        "motion_action": _client_motion_action,
        "rap": _client_rap,
        "attachment": _client_attachment,
        "look": _client_look,
        "recording_start": _client_recording_start,
        "recording_stop": _client_recording_stop,
        "recording_status": _client_recording_status,
    }.items():
        setattr(cls, name, function)


_install_core_methods(ControlPlaneClient)



# =============================================================================
# Agent 面（2026-11 compact wire）：5 个默认工具 + RAP 动态工具 + legacy 兼容层。
#
# 设计要点（为什么这样切）：
#
# 1. 工具数就是上下文预算。旧面 61 个工具里 12 个重复/失效，Agent 每次都要在
#    「用 snapshot 还是 state」「用 settings_get 还是 config」里做无效选择。新面
#    按**动作语义**切成 5 个：platform/motion/look/rap/pipeline——每个工具
#    内部用 op/sections/mode 参数覆盖整片能力，调用次数从 10+ 降到 1~2。
# 2. 「所有页面可见信息」= platform_read 的 18 个 section。逐面板做工具会让工具数
#    随 UI 增长而爆炸；分 section 聚合让 UI 加一个面板只需加一个 handler。
# 3. 「所有页面可改配置」= platform_write 的 path DSL + 服务端一次租约事务。
#    Agent 不再需要理解 lock token 的生命周期。
# 4. RAP 能力是**设备的**，不是平台的：tools/list 必须跟随 Describe 变化，因此
#    动态注册 ≤8 个 rap_<capability> 工具；其余能力走 rap(op="call") 通用通道。
# =============================================================================


#: 工具函数默认使用的客户端。模块级函数（platform_read 等）自身不持有连接，
#: 由 build_mcp 在注册时注入；这样既能让 FastMCP 用普通函数注册工具，也让
#: 测试可以直接替身客户端，而不必为一个工具另造一层包装类。
_DEFAULT_CLIENT = None
_CONTEXT_CLIENT = ContextVar("platform_mcp_client", default=None)
_PIPELINE_RAW_IMAGES = ContextVar("pipeline_raw_images", default=False)
_CONTEXT_RESULT_VIEW = ContextVar("platform_mcp_result_view", default=None)
_CONTEXT_MANIFEST = ContextVar("platform_mcp_manifest", default=None)
_CONTEXT_BRAIN_SESSION_ID = ContextVar("platform_mcp_brain_session_id", default=None)

@contextmanager
def request_client(client, manifest=None, result_view=None, *, brain_session_id=None):
    token = _CONTEXT_CLIENT.set(client)
    manifest_token = _CONTEXT_MANIFEST.set(manifest)
    view_token = _CONTEXT_RESULT_VIEW.set(result_view)
    brain_token = _CONTEXT_BRAIN_SESSION_ID.set(brain_session_id)
    try:
        yield
    finally:
        _CONTEXT_BRAIN_SESSION_ID.reset(brain_token)
        _CONTEXT_RESULT_VIEW.reset(view_token)
        _CONTEXT_MANIFEST.reset(manifest_token)
        _CONTEXT_CLIENT.reset(token)

def _client():
    local = _CONTEXT_CLIENT.get()
    if local is not None: return local
    if _DEFAULT_CLIENT is None:
        raise RuntimeError("MCP 客户端未初始化：请先 build_mcp() 或绑定 _DEFAULT_CLIENT")
    return _DEFAULT_CLIENT


def _object_schema(properties: dict[str, Any], *, required: tuple[str, ...] = (),
                   description: str = "") -> dict[str, Any]:
    """Minimal JSON Schema for one tool input (MCP hosts show the description)."""
    schema: dict[str, Any] = {"type": "object", "properties": properties,
                              "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    if description:
        schema["description"] = description
    return schema


_S_STR = {"type": "string"}
_S_BOOL = {"type": "boolean"}
_S_INT = {"type": "integer"}
_S_NUM = {"type": "number"}
_S_ANY = {}


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int, *, low: int = 0, high: int | None = None) -> int:
    try:
        number = int(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise ValueError(f"需要整数：{value!r}") from None
    number = max(low, number)
    return min(high, number) if high is not None else number


def _tool_actor(_actor: str = "") -> str:
    """Return the transport-bound actor, never a tool-argument actor.

    An MCP tool argument is caller-controlled.  Treating it as an actor class
    let any HTTP/stdio MCP client claim ``operator`` and bypass the persistent
    ``agent_mutations_locked`` policy.  The role is bound once at the transport
    entry (``--actor`` / ``CEREBELLUM_MCP_ACTOR`` / an in-process caller); the
    per-tool ``actor`` field is retained only for wire-schema compatibility and
    is deliberately ignored here.  Returning ``""`` makes the client use its
    configured actor.
    """
    return ""


# --------------------------------------------------------------- 读 ---------

READ_TOOL_SECTIONS = (
    "overview", "frames", "actions", "settings", "params", "layout", "ui",
    "registries", "cards", "plan", "runtime", "events", "logs", "mail",
    "tasks", "ops", "rap", "robot", "policy", "lock",
)


def platform_read(
    sections: str = "overview",
    detail: str = "summary",
    include_frames: str = "refs",
    keys: str = "",
    task_id: str = "",
    since: str = "",
    wait_s: float = 0,
    limit: int = 50,
    offset: int = 0,
    budget_bytes: int = 0,
    scope: str = "",
    rap_full: bool = False,
    actor: str = "",
    owner: str = "",
) -> dict[str, Any]:
    """一次调用读全「页面上能看到的一切」。

    sections（逗号分隔，默认 overview；all/* = 全部 20 个分区）：
      overview   运行状态+当前 Plan/runtime+Action/Watcher 注册摘要+队列告警计数+帧 refs
      frames     **只回帧 + busy/当前步骤**（轻量看现场；overview 带 140 个参数约 0.5MB，
                 想省上下文时用这个，include_frames 在此分区同样生效）
      actions    直驱动作台账（最近 N 条 motion_run infer/execute：action_id/指令/
                 是否执行/executed_steps/首末命令墙钟；直驱没有 run 生命周期，
                 这是它唯一的对账面）
      settings   140 个平台参数（当前生效值 + 类型/取值域/标签/面板/密钥只回 set+尾号）
      params     /params 参数注册表元数据；layout 页面分区↔键
      ui         页面当前表单值、任务草稿、浏览器偏好影子
      registries Action 模型方案 / Watcher 方案 / Monitor 方案 / System0 / XR-Harness
      cards      任务卡片摘要（keys="cards.tc-<id>" 取单卡全文）
      plan/runtime 指定 task（缺省=活动任务）的 Plan 与运行时覆盖（含 reviews）
      events     /events 统一事件流（10 源，since 增量）
      logs       当前 run 的 vla/watch 原始日志增量
      mail       收发两箱（scope="all" 取本机全部）；带 since=<cursor> 即订阅：
                 只回新邮件，wait_s>0 时最多等这么久（长轮询，有新件立即返回）
      tasks      任务历史（offset/limit 分页）
      ops        运维台：健康/监视/上传队列/收尾队列/录制包/遥操状态
      rap        已注册 RAP runtime + 能力目录 + 动态工具投递状态
      robot      机械臂实时位姿（会打一次 motion RPC，默认不读）
      policy/lock 写策略与租约状态

    include_frames（取帧口径；对 sections 里带帧的分区生效——overview / frames）：
      refs   默认，只给帧 id/时间戳/attachment 句柄（最省上下文；要像素再附一次）
      inline **看实时现场用这个**：每一路相机一个 MCP 原生图片块（几路就几张图，
             不拼图、不假设视角数量），JSON 里保留每帧来源与时间戳；总量超 3MB 降级 refs
      none   完全不取帧
    budget_bytes>0 时超预算自动降级并写 warnings（从不静默截断）。
    """
    params: dict[str, Any] = {"detail": detail, "include_frames": include_frames,
                              "limit": limit, "offset": offset}
    if sections:
        params["sections"] = sections
    if keys:
        params["keys"] = keys
    if task_id:
        params["task_id"] = task_id
    if since:
        params["since"] = since
    if wait_s:
        params["wait_s"] = wait_s
    if budget_bytes:
        params["budget_bytes"] = budget_bytes
    if scope:
        params["scope"] = scope
    if rap_full:
        params["rap_full"] = True
    return _tool_result(lambda: _client().read(params, actor=_tool_actor(actor), owner=owner))


# --------------------------------------------------------------- 写 ---------

WRITE_PATHS = (
    "settings.<key>", "settings.<k>.<sub>（merge=对象则浅合并）",
    "ui.prefs.<key>", "ui.draft",
    "vla.upsert|delete|probe",
    "watcher.select",
    "system0.select|activate|gripper_reverse|reset",
    "xr.set|probe",
    "cards.save|import|delete|validate",
    "runtime.override（VLA/Watcher 热切换，applies=next_cycle/next_judge）",
    "plan.append|replace|replace_pending（运行中热改步骤）",
    "rap.register|unregister|dynamic_tools|refresh",
    "grounding.save",
)


def platform_write(
    changes: list[dict[str, Any]],
    task_id: str = "",
    validate_only: bool = False,
    expected_revision: int | None = None,
    actor: str = "",
    owner: str = "",
    lock_token: str = "",
) -> dict[str, Any]:
    """一次调用改任意平台配置：多域变更在一个自动租约内提交，失败参数级回滚。

    changes 形如 [{"path": "settings.judge_interval_s", "value": 0.5},
                  {"path": "cards.save", "value": {...完整卡片...}},
                  {"path": "plan.append", "value": "把杯子放回托盘"}]。
    值域/类型校验走平台原生 _sanitize_settings / parse_run_request，不在这里复刻。
    validate_only=true 只校验不落盘。返回 changed[{path,before,after,applies}]，
    applies ∈ now | next_cycle | next_judge | next_run。

    expected_revision 是来自 platform_read 的 revisions.settings 的 CAS 令牌：
    与当前设置修订不一致时整笔写回 409 revision_conflict，不落盘、不推进修订。
    单个 change 也可带 expected_revision（settings/watcher 路径按同一基线校验；
    plan/runtime 路径交由其原生版本校验并在后续失败时回滚）。
    """
    body: dict[str, Any] = {"changes": changes}
    if task_id:
        body["task_id"] = task_id
    if validate_only:
        body["validate_only"] = True
    if expected_revision is not None:
        body["expected_revision"] = expected_revision
    return _tool_result(lambda: _client().write(body, actor=_tool_actor(actor), owner=owner,
                                            lock_token=lock_token))


# --------------------------------------------------------------- 控 ---------

def platform_control(
    domain: str,
    operation: str = "get",
    payload: dict[str, Any] | None = None,
    confirm: bool = False,
    owner: str = "",
    lock_token: str = "",
    actor: str = "",
) -> dict[str, Any]:
    """统一控制面入口：执行类/生命周期类操作（读面请用 platform_read）。

    domain=run     | stop(免确认) / pause / resume / hold / terminate / takeover /
                   cancel-takeover / plan / runtime / queue
    domain=human   | verdict / assist / correction / dialog
    domain=watcher | observe（只读 run_context）/ judge（仅 agent run，需
                   /run 回执里的 run-scoped watcher_token；先读 revision/step）
    domain=ops     | teleop_start|stop|status / hand_eye_* / joint_zero / shutdown /
                   tasks_delete / master_follow / home_judge_calibrate / replay_axis
    domain=policy  | agent_mutations_locked 开关
    domain=lock    | acquire / renew / release / get（一般不需要：platform_write 自动取）
    domain=cards   | 卡片域操作（等价 platform_write 的 cards.*）
    domain=vla     | rtc-check（只读自检，payload.backend 可选；返回热态实测、有效上限、原因与同步降级决定）
    运动类操作需要 confirm=true；stop 是安全通道，永远免确认且不被锁阻塞。
    """
    body = dict(payload or {})
    # Actor is a transport-bound role, not a payload field.  Drop it even when
    # a caller nests it in the operation payload so it cannot override the
    # already-bound client actor at the platform dispatcher.
    body.pop("actor", None)
    if str(domain or "").strip().lower() == "lock":
        op = str(operation or "get").strip().lower()
        token = str(
            lock_token or body.get("lock_token") or body.get("config_lock_token") or ""
        ).strip()
        selected_owner = owner or str(body.get("owner") or "")
        refresh = op in {"acquire", "lock", "take", "renew", "refresh"}
        return _tool_result(
            lambda: _client().lock(
                op,
                owner=selected_owner,
                actor=_tool_actor(actor),
                domains=body.get("domains"),
                ttl_s=body.get("ttl_s"),
                lock_token=token,
                force=bool(body.get("force")),
            ),
            # Only the private acquire/renew caller receives the opaque token.
            preserve_lock_token=refresh,
        )
    payload_value = _tool_result(lambda: _client().call(
        domain, operation, body, owner=owner, lock_token=lock_token,
        actor=_tool_actor(actor), confirm=confirm))
    if (str(domain or "").strip().lower() == "rap"
            and str(operation or "").strip().lower().replace("-", "_")
            in {"obs", "observation"}):
        mode = str(body.get("return_mode") or "refs")
        payload_value = _shape_rap_observation(payload_value, mode)
    return payload_value


# ------------------------------------------------------- 平台独立录制 --------
#
#: These are core direct aliases, not new wire ops and not RAP atomic actions.
#: They are reachable by their exact names through the existing
#: ``CORE_TOOL_SPECS`` dispatcher (the same path a v1 frozen profile uses).
#: The default compact five tools/list and the System1 profile presets keep
#: their existing frozen grants; this registration does not widen them.
#: ``motion_action(record_*)`` stays RAP device recording and is never reused
#: here.

def recording_start(skip_action_wait: bool | None = None, name: str = "",
                    machine_id: str | None = None,
                    actor: str = "", recording_mode: str | None = None) -> dict[str, Any]:
    """启动平台独立录制（固定当前设备时间段，可跨 run/Agent）。

    这不是 RAP 设备录像，也不启动 run/VLA/机器人动作。
    采集模式默认连续录制；日志和旧模式默认只录动作窗口。
    name 可选，仅作本次会话标签；machine_id 可选，显式 pin 注册目标；
    省略时按 native next-context default > 现 legacy selected。
    """
    brain_session_id = _CONTEXT_BRAIN_SESSION_ID.get()
    return _tool_result(lambda: _client().recording_start(
        skip_action_wait=(recording_mode != "collection" if skip_action_wait is None else skip_action_wait),
        name=name, machine_id=machine_id, actor=_tool_actor(actor),
        **{key: value for key, value in (
            ("recording_mode", recording_mode), ("brain_session_id", brain_session_id))
           if value is not None}))


def recording_stop(session_id: str = "", machine_id: str | None = None,
                   actor: str = "") -> dict[str, Any]:
    """停止平台独立录制（只停录制，不停止 run/VLA/机器人）。

    session_id 可选：省略时停当前会话；传入旧 generation 时由平台拒绝。
    """
    return _tool_result(lambda: _client().recording_stop(
        session_id=session_id, machine_id=machine_id,
        actor=_tool_actor(actor)))


def recording_status(machine_id: str | None = None,
                     actor: str = "") -> dict[str, Any]:
    """读取平台独立录制状态（当前设备时间段，不按 run_id 过滤）。"""
    return _tool_result(lambda: _client().recording_status(
        machine_id=machine_id, actor=_tool_actor(actor)))


# ------------------------------------------------------------- 运动执行 -----

#: ``POST /run`` accepts 1..2000 cycles (same bounds as the saved platform
#: default).  Queue-mode MCP calls are validated here *before* any HTTP
#: request, so a bad/contradictory budget can never start a worker.
QUEUE_CYCLES_MIN = 1
QUEUE_CYCLES_MAX = 2000


def _queue_cycle_budget(cycles: Any = None, rounds: Any = None, *,
                        rounds_given: bool = False,
                        overrides: Mapping[str, Any] | None = None) -> int | None:
    """Resolve the one queue budget from ``cycles`` / legacy ``rounds``.

    ``cycles`` is the canonical queue field.  An explicitly supplied legacy
    ``rounds`` (and the existing ``overrides.cycles`` channel) is accepted only
    when all supplied values agree; the caller rejects the call otherwise
    instead of silently picking one and ignoring the user's stated limit.
    """
    candidates: list[tuple[str, Any]] = []
    if cycles is not None:
        candidates.append(("cycles", cycles))
    if rounds_given:
        candidates.append(("rounds", rounds))
    if isinstance(overrides, Mapping) and overrides.get("cycles") is not None:
        candidates.append(("overrides.cycles", overrides.get("cycles")))
    if not candidates:
        return None
    values: list[int] = []
    for label, value in candidates:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"队列预算 {label} 必须是 [{QUEUE_CYCLES_MIN}, "
                f"{QUEUE_CYCLES_MAX}] 的整数（收到 {value!r}）；本次未受理")
        if not QUEUE_CYCLES_MIN <= value <= QUEUE_CYCLES_MAX:
            raise ValueError(
                f"队列预算 {label}={value} 超出 [{QUEUE_CYCLES_MIN}, "
                f"{QUEUE_CYCLES_MAX}]；本次未受理")
        values.append(value)
    if len(set(values)) > 1:
        explicit = "、".join(f"{label}={value}" for label, value in candidates)
        raise ValueError(
            f"队列预算冲突（{explicit}）：多个显式值必须一致；本次未受理")
    return values[0]


def motion_run(
    mode: str = "action",
    instruction: str = "",
    task: str = "",
    plan: list[str] | None = None,
    card_id: str = "",
    overrides: dict[str, Any] | None = None,
    execution_scheme: str = "",
    monitor: str = "",
    run_mode: str = "",
    wait_s: float = 0,
    backend: str = "",
    rounds: int | None = None,
    cycles: int | None = None,
    preview_runs: int = 0,
    execute: bool = True,
    collect: list[str] | None = None,
    return_images: str = "inline",
    chunks: list[list[float]] | None = None,
    action_id: str = "",
    request_id: str = "",
    control_dt_s: float = 0,
    interpolation: int = 0,
    interpolation_mode: str = "linear",
    dry_run: bool = False,
    confirm: bool = False,
    reason: str = "",
    actor: str = "",
    watcher_scheme: str = "",
) -> dict[str, Any]:
    """运动执行唯一入口（两种模式：平台自主队列 / Agent 直接指挥动作模型）。

    mode="queue"（全自主，Agent 与平台解耦）
      plan=["拿起杯子","放进托盘"] + card_id（省略=平台运行默认配置）。平台自动
      搭配 Watcher 判定、按配置寄邮件。**发车即返回**：受理且执行链确认启动
      （accepted/started/startup_state）就回，不等跑完——队列本来就自主运行，
      结果由平台邮件（task_result）与事件流送达，用 observe 里给的调用去取。
      wait_s>0 仅用于「确实要同步等终局」的脚本；默认 0。
      watcher_scheme 是顶层快捷写法（与 overrides 里的同名键等价），例如
      watcher_scheme="agent" 或 "none"；省略保持平台默认判定方式。
      热改步骤用 platform_write(changes=[{"path":"plan.append",...}])。
      overrides 直接并入 /run 请求：例如平台默认没存 VLM 密钥时，用
      overrides={"watcher_params": {"vlm_base_url": ..., "vlm_model": ...,
      "vlm_api_key": ...}} 传本次判定凭据（link 判定必需；缺了判定会连续 401
      并声明 watcher_unhealthy，平台随后安全停）。
      只跑有限圈数时在同一个 request 里带 **cycles=N**（1–2000）。旧版显式
      rounds=N 会安全归一为同一个 cycles；cycles/rounds/overrides.cycles 若同时
      出现必须一致，非整数或越界直接拒绝（不发车）。缺省不带则沿用平台默认，
      不要把「本次只跑 N 圈」写成全局 settings.cycles。
      受理回执的 effective.cycles 就是实际交给 worker 的预算。
      execution_scheme="observe" 只跑 Watcher/Monitor，绝不启动 VLA、遥操、
      主臂跟随或结束回零；旧 run_mode="watcher" 映射 observe，其他退役模式拒绝。
      monitor="mid_term" 打开独立 Monitor 中期记忆，默认使用已保存的监视配置。

    mode="action"（Agent 直接指挥，执行预算）
      rounds=N、execute=true（默认）：每轮「观测→推理→执行」，返回**每轮**使用的全部
      输入（三路帧 id/时间戳+位姿+prompt）与模型输出的全部 chunks。collect 可裁剪：
      chunks/frames_input/frames_after/pose_end/state/timing/prompts/warnings；
      collect=["chunks","timing"] = 只回结束提示。必须 confirm=true 才动机械臂。

    mode="infer" 或 execute=false（只推理，绝不动）
      **并行预演**：同一份当前信息（同一批图 / 同一份状态 / 同一句 prompt）让 VLA
      推理 N 次，N 份 chunks 全部打包返回。preview_runs（=rounds，默认 1）取 1–8。
      N>1 时模型采样随机性就摊开了：variants 给每份 sha256 + 相对基准的首/末行最大
      偏差，跨样本 summary 给逐时间步标准差；Agent 据此决定「直接用哪份 / 改一改 /
      再采一次」。返回同时带模型看到的图（**默认内联三路原生图片块**，N 份共用只出
      一份）、prompt、状态、observation_id（只报一次）。确实不需要像素时显式
      return_images="refs"（只给 frame_id/attachment 句柄）或 "none"。之后用
      mode="execute" 把（改过的）chunks 发回来执行。

    mode="execute"（执行 Agent 给的 chunks）
      action_id（取回原 chunks，自动给 diff）或 chunks（Agent 自己构造的 14 维绝对末端
      位姿轨迹）。dry_run=true 只回预览；confirm=true 真执行并回 pose_end/结束帧。
      action_id 默认就是幂等键：同一 action_id 的成功/失败/不确定回执会直接重放，
      不会再次下发运动；要在同一 action_id 上**有意**再执行一次，请给新的
      request_id（它优先作为幂等键）。chunks-only 且不给 request_id 时保持旧语义
      （每次都是新的执行）。
      chunks 以回执 layout 为准（Desktop 末端位姿；RoboDojo joint14 关节角），按 control_dt_s 下发——平台会回
      semantics_warning 提醒。
    """
    rounds_given = rounds is not None
    if rounds is None:
        # Keep the long-standing direct-action/infer default.  Queue mode does
        # not read ``rounds`` as a loop count; only an explicitly supplied one
        # is normalized into cycles below.
        rounds = 1
    mode = str(mode or "action").strip().lower()
    if mode not in {"queue", "action", "infer", "execute"}:
        raise ValueError("mode 必须是 queue / action / infer / execute")
    if mode == "queue":
        base_request: dict[str, Any] = {}
        if plan:
            base_request["instructions"] = [str(item) for item in plan][:20]
        elif instruction:
            base_request["instruction"] = instruction
        if card_id:
            base_request["card_id"] = card_id

        def _submit_queue() -> Any:
            request = dict(base_request)
            if overrides:
                request.update(overrides)
            brain_session_id = _CONTEXT_BRAIN_SESSION_ID.get()
            if brain_session_id is not None:
                request["brain_session_id"] = brain_session_id
            for key, value in (("execution_scheme", execution_scheme),
                               ("monitor", monitor), ("run_mode", run_mode)):
                if value and key not in request:
                    request[key] = value
            run_mode_alias = str(request.get("run_mode") or "").strip().lower()
            if run_mode_alias and run_mode_alias != "watcher":
                raise ValueError("run_mode 仅支持 watcher（observe 兼容别名）；其他模式请用 execution_scheme")
            if run_mode_alias == "watcher":
                if request.get("execution_scheme") not in (None, "", "observe"):
                    raise ValueError("run_mode=watcher 只能映射 execution_scheme=observe")
                request["execution_scheme"] = "observe"
                request.pop("run_mode", None)
            if request.get("execution_scheme") == "observe" and "cycles" in request:
                raise ValueError("observe 是持续观察，不接受 VLA cycles 预算")
            if watcher_scheme:
                # Top-level shortcut (documented form) wins over an overrides copy.
                request["watcher_scheme"] = str(watcher_scheme).strip().lower()
            budget = _queue_cycle_budget(
                cycles, rounds, rounds_given=rounds_given, overrides=overrides)
            if budget is not None:
                request["cycles"] = budget
            return _client().queue_run(
                request, wait_s=wait_s, confirm=confirm, actor=_tool_actor(actor))

        # Validation runs inside _tool_result so a rejected budget is a stable
        # ``validation_failed / not_dispatched`` receipt and no HTTP call is made.
        return _tool_result(_submit_queue)
    body: dict[str, Any] = {"mode": mode, "rounds": rounds, "execute": execute,
                            "return_images": return_images,
                            "interpolation_mode": interpolation_mode}
    for key, value in (("instruction", instruction), ("task", task), ("backend", backend),
                       ("action_id", action_id), ("request_id", request_id),
                       ("reason", reason)):
        if value:
            body[key] = value
    if preview_runs:
        body["preview_runs"] = preview_runs
    if collect is not None:
        body["collect"] = collect
    if chunks is not None:
        body["chunks"] = chunks
    if control_dt_s:
        body["control_dt_s"] = control_dt_s
    if interpolation:
        body["interpolation"] = interpolation
    if dry_run:
        body["dry_run"] = True
    if confirm:
        body["confirm"] = True
    # 直驱闭环默认不回 8KB chunks（Agent 闭环时用不上、纯占上下文）；要看/改
    # 模型输出时显式传 collect=["chunks", ...] 或用 mode="infer"。
    if (str(body.get("mode") or "").strip().lower() == "action"
            and body.get("collect") is None):
        body["collect"] = ["timing", "frames_after", "pose_end", "state", "warnings",
                           "contact"]
    return _tool_result(lambda: _client().motion_run(body, actor=_tool_actor(actor)))


def motion_action(
    action: str,
    params: dict[str, Any] | None = None,
    dry_run: bool = False,
    confirm: bool = False,
    actor: str = "",
) -> dict[str, Any]:
    """RAP 原子机械动作（来自设备 Describe 的能力，平台已校验可用性）。

    home（双回零）| grippers（双侧夹爪）| stop（安全停，免确认）|
    pause（暂停/恢复在飞动作）| cancel |
    action_status（查一次动作的执行状态：params={"action_id": ...} 或 {"request_id": ...}，
                  返回 RAP State.GetStatus 的 status/executed_sequence/executed_steps）|
    gripper_baseline（采空载基线：只读位姿不动机器人；爪全开静止时调用一次，
                  之后 motion_run 的 contact 判定才会用「相对基线倍数」而不是相对增量）|
    record_start / record_stop / record_status（设备侧录像）|
    calibrate_gripper_zero（夹爪零点，压止点会夹碎物体）|
    set_trajectory_targets（原始 RAP targets：instance_id+capability+action）。

    home/grippers 的高层计划来自**所选 runtime 的 Describe**：平台会补全声明的
    完整目标组（Desktop home 精确四臂）、只保留 schema 声明的设备字段（传输
    timeout 不进入 Desktop 动作载荷）。预览绝不发运动 RPC；确认后沿用同一计划
    和规范执行归属。home 预览回 target_group/targets/action/request_id，可直接
    用 motion_action(action="home", confirm=true) 执行，不需要 RAP ID。
    能力不存在 → code=capability_unavailable 且不发 RPC；校验失败 →
    validation/schema/invalid_target_group；执行结果用 dispatched/outcome
    （not_dispatched/unknown/terminal）区分，失败也带 request_id。
    其余需 confirm=true。
    """
    return _tool_result(lambda: _client().motion_action(action, params or {},
                                                     dry_run=dry_run, confirm=confirm,
                                                     actor=_tool_actor(actor)))


# --------------------------------------------------------------- RAP --------

def rap(
    op: str = "profiles",
    params: dict[str, Any] | None = None,
    confirm: bool = False,
    dry_run: bool = False,
    return_mode: str = "refs",
    actor: str = "",
) -> dict[str, Any]:
    """RAP 注册机与能力转发（RAP 协议本身就是 MCP 形态的具身能力协议）。

    op=profiles  已注册 RAP runtime + 逐能力 profile/kind/semantics/verification +
                 会作为 MCP 工具投递的能力清单（其余走 call 通用通道）
    op=describe  原样 Describe（能力定义保真，不裁剪）
    op=status    healthy/busy/逐能力 availability
    op=state     GetState（params.targets=[{instance_id,capability}]）
    op=obs       GetObs；return_mode=refs（默认，只回 attachment 引用）/ none（去像素）
                 / inline（原生图片块，JSON 不再重复 base64）。大图可按引用再取。
    op=call      通用调用 params.targets=[{instance_id,capability,action}]；
                 默认 dry_run（只校验 schema/归属），confirm=true 才执行
    op=register|unregister|dynamic_tools|refresh  投递策略与能力目录刷新
    """
    body = dict(params or {})
    if dry_run:
        body["dry_run"] = True
    if confirm:
        body["confirm"] = True
    body.setdefault("return_mode", return_mode)
    op_key = str(op or "").strip().lower().replace("-", "_")
    mode = str(body.get("return_mode") or return_mode or "refs").strip().lower()
    if op_key in {"obs", "observation"} and mode not in {
            "refs", "none", "inline", "images", "image", "return_images"}:
        return {"ok": False, "code": "invalid_arguments",
                "error": "return_mode 必须是 refs / none / inline",
                "path": "$.return_mode", "value": mode}
    payload = _tool_result(lambda: _client().rap(op, body, actor=_tool_actor(actor)))
    if op_key in {"obs", "observation"}:
        payload = _shape_rap_observation(payload, mode)
    return payload


# ----------------------------------------------------------------- look -----

def look(
    streams: str = "",
    what: str = "current",
    last_s: float = 0,
    since_ms: int = 0,
    until_ms: int = 0,
    fps: float = 0,
    max_frames: int = 12,
    return_images: str = "inline",
    actor: str = "",
) -> dict[str, Any]:
    """看画面：当前三路 / 最近 N 秒按指定帧率抽帧 / 任意时间段回查。

    具身联调平台在后台维持一个**帧环形缓存**（平台设置可调，默认最近 5 分钟、
    5Hz 采样、字节上限 256MB），所以「刚才那几秒发生了什么」随时能回查，不必
    提前录制。

    what（看什么）：
      current  当前一帧（缺省）
      recent   最近 last_s 秒（默认 10）按 fps 抽帧；fps 缺省 1 → 每路 10 张
      window   指定时间段 [since_ms, until_ms)（绝对毫秒墙钟）按 fps 抽帧
      minutes  最近 last_s 秒的低帧率缩略（等价 recent + fps=1/5）
    streams（看哪几路）：逗号分隔的 stream_id，如 "camera_front,camera_left"；
      缺省 = 三路全看。1 路 3 帧就回 3 张图，3 路 10 帧就回 30 张。
    fps：目标取样帧率（recent/window/minutes 用）；max_frames：每路上限（默认 12）。
    return_images：inline（默认，每帧一个原生图片块）| refs | none。

    返回：{ok, what, streams, frames[{stream_id,t_ms,frame_id,timestamp_source,
    observation_id}], images[...], window{...}, cached{...}}——像素以 MCP 原生图片块
    返回，JSON 里只留元数据（不塞 base64）。只读，不动机器人。
    """
    params: dict[str, Any] = {"sections": "frames", "detail": "summary",
                              "include_frames": return_images or "inline",
                              "what": what or "current"}
    if streams:
        params["streams"] = streams
    if last_s:
        params["last_s"] = last_s
    if since_ms:
        params["since_ms"] = since_ms
    if until_ms:
        params["until_ms"] = until_ms
    if fps:
        params["fps"] = fps
    if max_frames:
        params["max_frames"] = max_frames
    return _tool_result(lambda: _client().look(params, actor=_tool_actor(actor)))


def _core_look(streams: str = "", what: str = "current", last_s: float = 0,
               since_ms: int = 0, until_ms: int = 0, fps: float = 0,
               max_frames: int = 12, return_images: str = "inline",
               actor: str = ""):
    payload = look(streams=streams, what=what, last_s=last_s, since_ms=since_ms,
                   until_ms=until_ms, fps=fps, max_frames=max_frames,
                   return_images=return_images, actor=actor)
    return _with_frame_images(payload)


# ---------------------------------------------------------- 附件/二进制 -----

def attachment(
    ref: str,
    format: str = "meta",
    inline: bool = False,
    actor: str = "",
) -> dict[str, Any]:
    """按引用取附件（录制包/日志/单个资产）。ref 直接复制 read/motion/look 结果里的 refs。

    看画面（当前帧 / 回看 / 抽帧）用 `look`；这里只按引用取单个资产：

    帧引用：``attachment://frame/<stream_id>/<frame_id>``（= 读面返回的形态，也接受
    ``rap://frames/<stream_id>/<frame_id>``）。frame_id 会精确解析到观测缓存 /
    有界回看历史中的同一帧；找不到或已过期时返回 ``frame_not_found`` /
    ``frame_expired``，**不会**回退成该路最新帧。只有显式
    ``attachment://frame/<stream_id>/latest`` 才取当前最新帧。
    完整 ref 家族：帧 / ``act:<action_id>`` / ``rec:<task_id>/<asset>`` /
    ``log:<task_id>/<vla|watch>`` / ``judge:<task_id>/<seq>/<cam>``。

    图片类（format=jpeg/png）返回 MCP 原生 ImageContent，host 直接内联渲染；
    其余 format 返回 JSON 元数据。

    它**不是**「看画面」的入口：看现场/回看请用 `look`（当前帧、最近 N 秒按指定
    帧率抽帧、任意时间段回查，几路 × 几帧一次拿全）。attachment 只负责「按引用取
    一个重要资产」——某个 action 的完整记录、某个录制包、某段日志、某张判定帧。

    完整 ref 家族：帧 ``attachment://frame/<stream_id>/<frame_id>``（或
    ``rap://frames/<stream_id>/<frame_id>``）、``act:<action_id>``、
    ``rec:<task_id>/<asset>``（manifest/frame/video/watcher_input/download）、
    ``log:<task_id>/<vla|watch>``、``judge:<task_id>/<seq>/<cam>``。
    format=meta 只回类型/大小/摘要；jpeg 回内联图片（≤3MB）；text/json 回文本。
    """
    return _tool_result(lambda: _client().attachment(ref, format=format, inline=inline,
                                                  actor=_tool_actor(actor)))


# ------------------------------------------------- RAP 动态工具（设备派生） ---

def _rap_tool_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Per-capability input schema with a oneOf of exact instance contracts."""
    variants = []
    definitions = {}
    for index, instance in enumerate(tool.get("instances") or []):
        name = f"RapAction{index}"
        # Older platforms supplied one shared schema. New catalogues declare
        # each instance independently; an explicitly empty schema is meaningful.
        contract = instance.get("input_schema", tool.get("input_schema"))
        schema = json.loads(json.dumps(contract if contract is not None else {"type": "object"}))
        schema["$id"] = f"urn:platform-mcp:rap-input:{index}"
        definitions[name] = schema
        variants.append({
            "type": "object",
            "additionalProperties": False,
            "required": ["instance_id", "capability", "action"],
            **{f"x-rap-{key.replace('_', '-')}": instance[key]
               for key in ("profile", "semantics", "contract", "binding_digest", "availability",
                           "availability_reason") if instance.get(key)},
            "properties": {
                "instance_id": {"const": instance["instance_id"], "type": "string"},
                "capability": {"const": tool["capability"], "type": "string"},
                "action": {"$ref": "#/$defs/" + name},
            },
        })
    schema = {
        "type": "object",
        "properties": {
            "targets": {"type": "array", "minItems": 1,
                        "items": {"oneOf": variants}},
            "confirm_motion": {"type": "boolean",
                               "description": "默认 false = 只预览；true 才真的驱动机械臂"},
            "request_id": {"type": "string"},
        },
        "required": ["targets"],
        "$defs": definitions,
    }
    return schema


#: How long the adapter waits for the platform when the MCP server starts before
#: deciding that no RAP tools exist. The platform is usually managed by the
#: harness itself and may still be booting when a session opens its stdio MCP
#: server, so a single failed probe would silently cost the device tools until
#: the next restart.
RAP_CATALOG_WAIT_S = 15.0


def _rap_catalog_with_wait(client: "ControlPlaneClient") -> list:
    """Fetch the delivered RAP tool list, tolerating a platform that is booting.

    Retries until ``CEREBELLUM_MCP_RAP_WAIT_S`` (default 15s) elapses. Only the
    *startup probe* waits; ordinary calls stay fail-fast so a dead platform never
    turns into a 15-second stall on every tool call.
    """
    import time

    try:
        budget = max(0.0, float(os.environ.get("CEREBELLUM_MCP_RAP_WAIT_S", RAP_CATALOG_WAIT_S)))
    except ValueError:
        budget = RAP_CATALOG_WAIT_S
    deadline = time.monotonic() + budget
    last_error = None
    while True:
        try:
            catalog = client.rap("dynamic_tools", {})
            return list((catalog or {}).get("tools") or [])
        except Exception as exc:  # noqa: BLE001 - surfaced after the budget
            last_error = exc
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    _warn_once(
        f"RAP 动态工具不可用（等待 {budget:g}s 后放弃）：{last_error}；"
        "仍然可以用 rap(op=\"call\") 通用通道，或让平台就绪后重启 harness")
    return []


def _register_rap_tools(mcp: Any, client: "ControlPlaneClient", *, actor: str = "", result_view=None) -> list[str]:
    """Register one tool per delivered RAP action capability (≤ limit)."""
    tools = _rap_catalog_with_wait(client)
    registered: list[str] = []
    seen: set[str] = set()
    for tool in tools:
        name = str(tool.get("name") or "")
        if not name.startswith("rap_") or name in seen:
            # 平台已按工具名去重；这里再挡一次，防止旧平台/多 runtime 下重复注册。
            continue
        seen.add(name)
        schema = _rap_tool_schema(tool)
        description = (
            f"RAP 能力 {tool.get('capability')}（{tool.get('profile')}）："
            f"{tool.get('summary')}。targets 每项 instance_id+capability+action，"
            "同一 HTTP 调用即一个同步批次；默认只预览，confirm_motion=true 才执行。"
        )
        function = _make_rap_handler(client, name, tool, actor=actor, input_schema=schema)
        if result_view is not None:
            function = result_view.wrap(function, name)
        try:
            mcp.add_tool(function, name=name, description=description)
        except TypeError:  # pragma: no cover - older FastMCP signature
            mcp.add_tool(function, name=name)
        # FastMCP 由函数签名推导 inputSchema；RAP 能力契约来自设备 Describe，
        # 必须原样发布（targets 的 oneOf + 每能力 action schema），否则 Agent
        # 只能看到 {"type": "object"}，等于把契约丢了。
        try:
            registered_tool = mcp._tool_manager.get_tool(name)  # type: ignore[attr-defined]
            if registered_tool is not None:
                registered_tool.parameters = schema
        except Exception as exc:  # noqa: BLE001 - schema publishing is best effort
            _warn_once(f"RAP 工具 {name} 的 schema 发布失败：{exc}")
        registered.append(name)
    return registered


def _make_rap_handler(client: "ControlPlaneClient", name: str, tool: dict[str, Any], *,
                      actor: str = "", input_schema: dict | None = None):
    def handler(targets: list[dict[str, Any]], confirm_motion: bool = False,
                request_id: str = "") -> dict[str, Any]:
        # FastMCP validates its Python signature; its advertised oneOf is
        # device-derived. Use the same contract check as the HTTP dispatcher.
        if input_schema is not None:
            from agent_mcp import _argument_error
            problem = _argument_error(name, input_schema, {
                "targets": targets, "confirm_motion": confirm_motion, "request_id": request_id})
            if problem is not None:
                return problem
        body = {
            "runtime": tool.get("runtime"),
            "targets": targets,
            "dry_run": not confirm_motion,
            "confirm": bool(confirm_motion),
        }
        if request_id:
            body["request_id"] = request_id
        return _tool_result(lambda: client.rap("call", body, actor=actor))

    handler.__name__ = name
    handler.__qualname__ = name
    handler.__doc__ = f"RAP {tool.get('capability')}（{tool.get('profile')}）"
    return handler





#: Errors seen while building optional surfaces; printed once to stderr so an MCP
#: host operator can explain a missing tool without reading adapter source.
_WARNED: set[str] = set()


def _warn_once(message: str) -> None:
    if message in _WARNED:
        return
    _WARNED.add(message)
    print(f"[platform-mcp] {message}", file=sys.stderr, flush=True)


def _preview_only_spec(tool: dict) -> dict:
    """Advertise execute_action as preview-only on the unprofiled stdio surface.

    The write confirmation is removed from the advertised schema, so a client
    that follows the schema cannot even ask for confirmed motion; the
    /robot-tools/call admission gate still rejects a rogue confirm_motion.
    """
    if tool.get("name") != "execute_action":
        return tool
    tool = dict(tool)
    schema = copy.deepcopy(tool.get("inputSchema") or {})
    properties = schema.get("properties")
    if isinstance(properties, dict):
        properties.pop("confirm_motion", None)
    required = schema.get("required")
    if isinstance(required, list):
        schema["required"] = [key for key in required if key != "confirm_motion"]
    tool["inputSchema"] = schema
    tool["description"] = (tool.get("description") or "").strip() + (
        "\n\nNo tool profile is bound to this adapter, so this tool is advertised "
        "as PREVIEW ONLY: confirm_motion is not part of its schema here and "
        "confirmed motion is rejected. Bind CEREBELLUM_TOOL_PROFILE=system1-tools-<hash> (or a named System1 "
        "profile) to enable confirmed execution.")
    return tool


def _manifest_profile():
    """Load the explicit stdio tool profile once, failing clearly on any problem."""
    profile = os.environ.get("CEREBELLUM_TOOL_PROFILE", "").strip()
    if not profile:
        return None, None
    from system1_tool_profiles import load_manifest
    try:
        manifest = load_manifest(profile)
    except (ValueError, OSError, RuntimeError) as exc:
        raise RuntimeError(
            f"CEREBELLUM_TOOL_PROFILE={profile} 无法加载，拒绝静默丢弃工具：{exc}"
        ) from exc
    return profile, manifest


def robot_tool_specs(client) -> list[dict]:
    """Live schemas from the embedded upstream gateway (also used by /mcp).

    The in-process /mcp profile manifest is authoritative for Agent sessions.
    This helper is the opt-in stdio proxy:

    * with ``CEREBELLUM_TOOL_PROFILE`` set, the frozen names/schemas are
      served; a stale or malformed manifest fails clearly at startup instead
      of silently dropping the whole robot surface;
    * without a profile, only what an unprofiled caller may actually invoke
      is advertised: callable Robot reads and safety tools, plus a clearly
      preview-only ``execute_action`` with no write confirmation schema.
    """
    _, manifest = _manifest_profile()
    try:
        payload = client.get("/robot-tools")
        tools = []
        for row in payload.get("tools", []):
            if not row.get("exposed") or not row.get("inputSchema"):
                continue
            if manifest is None and (row.get("status") != "ready" or not row.get("preview")):
                continue
            tools.append({"name": row["name"], "description": row["description"],
                          "inputSchema": row["inputSchema"]})
        if manifest is not None:
            allowed = {item["name"]: item for item in manifest.get("specs", [])}
            tools = [dict(allowed[t["name"]]) for t in tools if t["name"] in allowed]
        else:
            tools = [_preview_only_spec(tool) for tool in tools]
        return tools
    except (PlatformMcpError, OSError, AttributeError, TypeError, ValueError):
        return []


def call_robot_tool(client, name: str, arguments: dict) -> dict:
    headers = {}
    profile = os.environ.get("CEREBELLUM_TOOL_PROFILE", "").strip()
    if profile:
        headers["X-Tool-Profile"] = profile
    return client.request("POST", "/robot-tools/call",
                          body={"name": name, "arguments": arguments},
                          headers=headers, timeout_s=600)


_PROFILE_UNSET = object()


def _schema_signature(schema: dict, *, omit_defaults: bool = False):
    """Build the FastMCP-facing signature for a frozen JSON Schema.

    With ``omit_defaults`` every optional field gets a private sentinel so the
    proxy can drop it again: FastMCP materializes model defaults before calling
    the function, while the HTTP profile path only forwards caller arguments.
    """
    import inspect
    properties = schema.get("properties") if isinstance(schema, dict) else {}
    required = schema.get("required") if isinstance(schema, dict) else ()
    required = set(required) if isinstance(required, list) else set()
    parameters = []
    for key, value in (properties or {}).items():
        value = value if isinstance(value, dict) else {}
        if key in required:
            default = inspect.Parameter.empty
        elif omit_defaults:
            default = _PROFILE_UNSET
        else:
            default = value.get("default", None)
        parameters.append(inspect.Parameter(
            key, inspect.Parameter.KEYWORD_ONLY, annotation=Any, default=default))
    return inspect.Signature(parameters)


def _tool_from_schema(proxy, spec: dict, schema: dict, *, omit_defaults: bool = False):
    import warnings

    from mcp.server.fastmcp.tools import Tool
    proxy.__name__ = spec["name"]
    proxy.__qualname__ = spec["name"]
    proxy.__signature__ = _schema_signature(schema, omit_defaults=omit_defaults)
    with warnings.catch_warnings():
        if omit_defaults:
            warnings.simplefilter("ignore")
        tool = Tool.from_function(proxy, description=spec.get("description") or "")
    tool.parameters = copy.deepcopy(schema)
    return tool


def _robot_proxy_tools(client):
    """FastMCP proxy functions with the exact upstream JSON Schema."""
    from mcp.types import CallToolResult
    tools = []
    for spec in robot_tool_specs(client):
        def make_proxy(tool_spec):
            async def proxy(**kwargs):
                import asyncio
                payload = await asyncio.to_thread(call_robot_tool, client, tool_spec["name"], kwargs)
                return CallToolResult.model_validate(payload)
            return _tool_from_schema(proxy, tool_spec, tool_spec["inputSchema"])
        tools.append(make_proxy(spec))
    return tools


def _profile_tools(client, manifest: dict):
    """Publish exactly the frozen profile: selected robot and platform specs.

    Version 1 manifests are served with their exact original names/schemas.
    Version 2 manifests use the compact wire vocabulary; each wire call is
    translated back to the frozen legacy function and authorized against the
    old grant groups before it can touch the platform.
    """
    import asyncio
    from mcp.types import CallToolResult
    core = {spec["name"]: spec for spec in CORE_TOOL_SPECS}
    groups = manifest.get("groups") or {}
    robot_names = set(groups.get("robot") or [])
    version = manifest.get("version", 1)
    tools = []
    for spec in manifest.get("specs") or []:
        name = str(spec.get("name") or "")
        schema = spec.get("inputSchema")
        if not name or not isinstance(schema, dict):
            continue
        if version >= 2 and name in mcp_wire.WIRE_TOOL_NAMES:
            def make_wire_proxy(tool_spec, tool_schema):
                async def proxy(**kwargs):
                    import agent_mcp
                    import agent_tool_profiles
                    kwargs = {key: value for key, value in kwargs.items()
                              if value is not _PROFILE_UNSET}
                    try:
                        agent_tool_profiles.operation_allowed(
                            tool_spec["name"], kwargs, groups)
                        problem = agent_mcp._argument_error(
                            tool_spec["name"], tool_spec.get("inputSchema") or {}, kwargs)
                        if problem is not None:
                            return CallToolResult.model_validate(agent_mcp._result(problem))

                        def invoke():
                            with request_client(client, manifest):
                                return mcp_wire.call(tool_spec["name"], kwargs)

                        payload = await asyncio.to_thread(invoke)
                        return CallToolResult.model_validate(agent_mcp._result(payload))
                    except Exception as exc:  # noqa: BLE001 - MCP errors are data
                        return CallToolResult.model_validate({
                            "content": [{"type": "text",
                                         "text": f"{type(exc).__name__}: {exc}"}],
                            "isError": True})
                return _tool_from_schema(proxy, tool_spec, tool_schema, omit_defaults=True)
            tools.append(make_wire_proxy(spec, schema))
        elif name in core:
            def make_platform_proxy(tool_spec, function, tool_schema):
                async def proxy(**kwargs):
                    import agent_mcp
                    import agent_tool_profiles
                    # Drop defaults FastMCP materialized but the caller omitted:
                    # identity/runtime fields must never look caller-supplied.
                    kwargs = {key: value for key, value in kwargs.items()
                              if value is not _PROFILE_UNSET}
                    try:
                        agent_tool_profiles.operation_allowed(
                            tool_spec["name"], kwargs, groups)
                        problem = agent_mcp._argument_error(
                            tool_spec["name"], tool_spec.get("inputSchema") or {}, kwargs)
                        if problem is not None:
                            return CallToolResult.model_validate(agent_mcp._result(problem))
                        with request_client(client, manifest):
                            payload = await asyncio.to_thread(function, **kwargs)
                        return CallToolResult.model_validate(agent_mcp._result(payload))
                    except Exception as exc:  # noqa: BLE001 - MCP errors are data
                        return CallToolResult.model_validate({
                            "content": [{"type": "text",
                                         "text": f"{type(exc).__name__}: {exc}"}],
                            "isError": True})
                return _tool_from_schema(proxy, tool_spec, tool_schema, omit_defaults=True)
            tools.append(make_platform_proxy(spec, core[name]["fn"], schema))
        elif name in robot_names:
            def make_robot_proxy(tool_spec, tool_schema):
                async def proxy(**kwargs):
                    kwargs = {key: value for key, value in kwargs.items()
                              if value is not _PROFILE_UNSET}
                    payload = await asyncio.to_thread(
                        call_robot_tool, client, tool_spec["name"], kwargs)
                    return CallToolResult.model_validate(payload)
                return _tool_from_schema(proxy, tool_spec, tool_schema, omit_defaults=True)
            tools.append(make_robot_proxy(spec, schema))
    return tools


def build_mcp(
    client: ControlPlaneClient,
    *,
    http_host: str = "127.0.0.1",
    http_port: int = 8010,
    compat: bool = False,
    rap_tools: bool = True,
    robot_tools: bool = False,
    result_detail: str = "full",
    receipt_dir: str = "",
    toolset_lookup=None,
):
    """Build the optional FastMCP application around ``client``.

    Importing this module never requires ``mcp``.  A clear installation hint is
    raised only when a caller actually asks to build the MCP server.

    ``compat=True`` additionally registers the historical 61 tool names, all
    forwarding to the same new core (see ``_register_compat_tools``).
    ``rap_tools=False`` skips the device-derived ``rap_<capability>`` tools.
    ``robot_tools`` is opt-in: the authoritative, profile-filtered robot surface
    is the in-process ``/mcp`` endpoint, and silently adding all robot writes to
    an unprofiled stdio session would bypass that authority.  ``toolset_lookup``
    optionally injects the shared trusted toolset lookup; by default it reads
    the existing unified extension profile.
    """
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover - depends on host image
        raise RuntimeError(
            "MCP adapter 需要可选依赖 mcp>=1.27,<2；请先 `python -m pip install mcp>=1.27,<2`"
        ) from exc

    if result_detail not in {"full", "compact"}:
        raise ValueError("result_detail must be full or compact")
    result_view = None
    instructions = MCP_INSTRUCTIONS
    if result_detail == "compact":
        from mcp_result_view import ModelResultView, COMPACT_INSTRUCTIONS
        result_view = ModelResultView(receipt_dir)
        instructions += COMPACT_INSTRUCTIONS

    global _DEFAULT_CLIENT
    _DEFAULT_CLIENT = client
    _, profile_manifest = _manifest_profile()
    if profile_manifest is not None:
        # An explicit profile is the whole authority: no unfiltered core 10,
        # no device-derived RAP tools and no legacy alias names are added.
        profile_tools = _profile_tools(client, profile_manifest)
        if compat:
            _warn_once("--compat is ignored while CEREBELLUM_TOOL_PROFILE is set; "
                       "tools/list stays exactly the frozen profile")
        mcp = FastMCP(
            "xr-cerebellum",
            tools=profile_tools,
            instructions=instructions,
            host=http_host,
            port=http_port,
            stateless_http=True,
            json_response=True,
        )
        registered = [t.name for t in profile_tools]
        try:
            mcp.registered_tool_names = registered  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - diagnostics only
            pass
        return mcp

    robot_proxies = _robot_proxy_tools(client) if robot_tools else []
    mcp = FastMCP(
        "xr-cerebellum",
        tools=robot_proxies,
        instructions=instructions,
        host=http_host,
        port=http_port,
        stateless_http=True,
        json_response=True,
    )

    registered: list[str] = [t.name for t in robot_proxies]

    def publish(function, *, name: str, description: str = "", schema: dict | None = None):
        """Register one tool under an explicit public name.

        FastMCP 用函数名做工具名；我们把实现写成 ``_core_*`` 再挂公开名，
        这样测试可以直接函数级调用，不受装饰器收集时机影响。
        """
        function.__name__ = name
        function.__qualname__ = name
        if schema is not None:
            _TOOL_SCHEMAS[name] = schema
        if result_view is not None:
            function = result_view.wrap(function, name)
        if name == "pipeline":
            from functools import wraps
            pipeline_function = function

            @wraps(pipeline_function)
            def run_pipeline(*args, **kwargs):
                import agent_mcp
                from mcp.types import CallToolResult

                with request_client(client, result_view=result_view):
                    payload = pipeline_function(*args, **kwargs)
                envelope = payload[-1] if isinstance(payload, list) and payload else payload
                if isinstance(envelope, dict) and envelope.get("ok") is False:
                    return CallToolResult.model_validate(agent_mcp._result(payload))
                return payload

            function = run_pipeline
        mcp.add_tool(function, name=name, description=description or (function.__doc__ or ""))
        if schema is not None:
            # FastMCP derives a schema from the Python signature.  The compact
            # wire tools deliberately publish a smaller, op-specific schema, so
            # install that exact contract for tools/list as RAP tools already do.
            try:
                registered_tool = mcp._tool_manager.get_tool(name)  # type: ignore[attr-defined]
                if registered_tool is not None:
                    registered_tool.parameters = copy.deepcopy(schema)
            except Exception as exc:  # noqa: BLE001 - best-effort for older FastMCP
                _warn_once(f"工具 {name} 的 schema 发布失败：{exc}")
        registered.append(name)
        return function

    # The three non-multiplexed wire tools used to bind the legacy ``_core_*``
    # functions directly, which skipped the wire-only projections (the look
    # envelope's hidden-name hint, rap profiles' platform-local registry
    # path).  Routing every published wire surface through ``mcp_wire.call``
    # keeps one adaptation exit; the legacy functions themselves stay
    # untouched for v1 frozen clients and direct callers.
    wire_functions = {
        "platform": mcp_wire.platform_tool,
        "motion": mcp_wire.motion_tool,
        "look": mcp_wire.look_tool,
        "rap": mcp_wire.rap_tool,
        "pipeline": mcp_wire.pipeline_tool,
    }
    for _spec in mcp_wire.wire_specs():
        publish(wire_functions[_spec["name"]], name=_spec["name"],
                description=_spec["description"], schema=_spec["inputSchema"])

    # Trusted MCP toolsets: the exact same provider and candidate catalog as
    # the in-process /mcp endpoint.  Off by default; a frozen profile already
    # returned above, so this cannot widen an explicit Agent task.  In the
    # resident process the runtime injects the lookup built from its one boot
    # ExtensionRegistry.  A standalone process cannot share that object, so it
    # calls the same ``build_registry`` rule exactly once here (never a second
    # profile parser); the lookup is reused by every tools/list and tools/call.
    lookup = toolset_lookup
    if lookup is None and str(
            os.environ.get(mcp_toolsets.PROFILE_ENV) or "").strip():
        lookup = mcp_toolsets.registry_lookup()
    toolset_provider = None
    if lookup is not None:
        toolset_provider = mcp_toolsets.provider(lookup=lookup)
        mcp_toolsets.report_diagnostics(toolset_provider.diagnostics)
    try:
        mcp.toolset_diagnostics = tuple(
            toolset_provider.diagnostics if toolset_provider else ())  # type: ignore[attr-defined]
        mcp.toolset_registry = getattr(lookup, "registry", None)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - diagnostics only
        pass
    for _spec in (toolset_provider.specs() if toolset_provider else ()):
        def make_toolset_handler(spec, selected=toolset_provider):
            def handler(**arguments):
                # FastMCP materializes schema defaults before calling.  Drop the
                # private sentinel so stdio forwards exactly the caller's
                # arguments, matching the HTTP /mcp tools/call path.
                arguments = {key: value for key, value in arguments.items()
                             if value is not _PROFILE_UNSET}
                return selected.call(spec["name"], arguments)
            handler.__name__ = spec["name"]
            handler.__qualname__ = spec["name"]
            # FastMCP derives its validation model from the signature; publish
            # the trusted schema exactly instead of a generic **kwargs shape.
            handler.__signature__ = _schema_signature(
                spec["inputSchema"], omit_defaults=True)
            return handler

        _name = _spec["name"]
        _handler = make_toolset_handler(_spec)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            mcp.add_tool(_handler, name=_name,
                         description=_spec.get("description") or "")
        try:
            registered_tool = mcp._tool_manager.get_tool(_name)  # type: ignore[attr-defined]
            if registered_tool is not None:
                registered_tool.parameters = copy.deepcopy(_spec["inputSchema"])
                # FastMCP's generated pydantic model ignores unknown fields by
                # default.  The trusted toolset schema is closed
                # (additionalProperties=false), so a request with extra keys
                # must fail instead of being silently dropped before the
                # provider's own schema check.
                registered_tool.fn_metadata.arg_model.model_config[
                    "extra"] = "forbid"
                registered_tool.fn_metadata.arg_model.model_rebuild(force=True)
        except Exception as exc:  # noqa: BLE001 - schema publishing is best effort
            _warn_once(f"工具集 {_name} 的 schema 发布失败：{exc}")
        registered.append(_name)

    if rap_tools:
        for name in _register_rap_tools(mcp, client, **({"result_view": result_view} if result_view else {})):
            registered.append(name)

    if compat:
        registered.extend(_register_compat_tools(mcp, client))

    try:
        mcp.registered_tool_names = registered  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - diagnostics only
        pass
    return mcp


# MCP 原生图片内容（不是 base64 文本）：这样任何 MCP host 都能直接内联渲染，
# Agent 端不用「解码 → 落盘 → 再读一张图」三步。Image 只在真正要返回图片时才
# 导入，保持模块在没装 mcp 的环境里可导入。


def _image_block(payload: dict):
    """Convert an adapter payload with ``base64`` into an MCP Image, or None."""
    if _PIPELINE_RAW_IMAGES.get() or not isinstance(payload, dict) or not payload.get("base64"):
        return None
    content_type = str(payload.get("content_type") or payload.get("media_type") or "image/jpeg").lower()
    if not content_type.startswith("image/"):
        return None
    from mcp_result_view import is_archived_binary

    if is_archived_binary(payload["base64"]):
        # A compact projection placeholder is metadata, never decodable pixels.
        return None
    try:
        import base64 as _base64

        from mcp.server.fastmcp import Image

        return Image(data=_base64.b64decode(payload["base64"]),
                     format=content_type.split("/", 1)[1])
    except Exception:  # noqa: BLE001 - fall back to the JSON payload
        return None


def _strip_base64(payload):
    """Drop the base64 blob but keep everything an Agent needs to reason about it."""
    if not isinstance(payload, dict):
        return payload
    return {key: value for key, value in payload.items() if key != "base64"}


def _with_image(payload):
    """Return ``[ImageContent, TextContent]`` when payload carries an image."""
    image = _image_block(payload)
    if image is None:
        return payload
    return [image, _strip_base64(payload)]


def _with_round_images(payload):
    """motion_run(action) 的 rounds[*].frames_after.images → MCP 图片块。

    现场评估：Agent 为拿「执行后画面」每轮都要再读一次 sections="frames"（25 轮
    多 15 次调用）。frames_after 支持 inline 后，这里把像素转原生图片块并从 JSON
    去掉 base64。
    """
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    rounds = payload.get("rounds")
    if not isinstance(rounds, list):
        return payload
    blocks = []
    for item in rounds:
        frames_after = item.get("frames_after") if isinstance(item, dict) else None
        images = frames_after.get("images") if isinstance(frames_after, dict) else None
        if not isinstance(images, list):
            continue
        kept = []
        for image in images:
            block = _image_block(image) if isinstance(image, dict) else None
            if block is not None:
                blocks.append(block)
                kept.append(_strip_base64(image))
            else:
                kept.append(image)
        frames_after["images"] = kept
    if not blocks:
        return payload
    return [*blocks, payload]


def _with_input_images(payload):
    """motion_run(infer/preview) 的 inputs.views[*].inline_base64 → MCP 图片块。

    「模型看到什么」必须能直接给 Agent 看：每路相机一个原生图片块（几路就几张），
    JSON 里保留 frame_id / 时间戳 / sha256，只去掉 base64。
    """
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    blocks = []
    views_list = []
    top = payload.get("inputs")
    if isinstance(top, dict) and isinstance(top.get("views"), dict):
        views_list.append(top["views"])
    runs = payload.get("runs")
    if isinstance(runs, list):
        for run in runs:
            views = ((run or {}).get("inputs") or {}).get("views")
            if isinstance(views, dict):
                views_list.append(views)
    seen = set()
    for views in views_list:
        for source, info in list(views.items()):
            if not isinstance(info, dict):
                continue
            raw = info.get("inline_base64")
            if not raw:
                continue
            key = (source, info.get("frame_id"), info.get("t_frame_unix_ms"))
            block = _image_block({"base64": raw,
                                  "content_type": info.get("media_type") or "image/jpeg"})
            if block is None:
                # Optional SDK absent: keep inline_base64 so the platform's own
                # /mcp encoder can still emit the pixels as a native block.
                continue
            info.pop("inline_base64", None)
            if key in seen:
                # 预演的 N 份共用同一批图：只出一份图片块，其余只留元数据。
                info["image_block"] = "shared"
                continue
            seen.add(key)
            blocks.append(block)
            info["image_block"] = True
    if not blocks:
        return payload
    return [*blocks, payload]


def _with_frame_images(payload):
    """Turn every inline camera frame into its own MCP image block.

    一次调用返回 **N 张图**：当前帧调用是「相机路数」，look 的多帧回看是
    「路数 × 帧数」（例：3 路 × 每路 10 帧 = 30 张）。不做拼图、不假设固定视角。
    JSON 里保留每帧的 stream_id/frame_id/时间戳，去掉 base64（像素已经作为图片块
    给到模型，不重复占上下文）。
    """
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    blocks = []
    for section in (payload.get("sections") or {}).values():
        frames = section.get("frames") if isinstance(section, dict) else None
        images = frames.get("images") if isinstance(frames, dict) else None
        if not isinstance(images, list) or not images:
            continue
        kept = []
        for image in images:
            if not isinstance(image, dict):
                continue
            block = _image_block(image)
            if block is not None:
                blocks.append(block)
                kept.append(_strip_base64(image))
            else:
                kept.append(image)
        frames["images"] = kept
    if not blocks:
        return payload
    return [*blocks, payload]


#: Exact RAP-observation refs are resolved by the adapter that produced them.
#: This cache is deliberately separate from the live camera observation/history
#: pools: a RAP read must not pollute the camera timeline, and the live stores do
#: not necessarily retain these bytes.  Limits are per adapter process.
RAP_OBS_REF_SCHEME = "rap-observation"
RAP_OBS_CACHE_TTL_S = 300.0
RAP_OBS_CACHE_MAX_ITEMS = 64
RAP_OBS_CACHE_MAX_BYTES = 24 * 1024 * 1024
RAP_OBS_CACHE_MAX_SAMPLE_BYTES = 8 * 1024 * 1024
RAP_OBS_TOMBSTONE_MAX = 512

_RAP_OBS_CACHE: "collections.OrderedDict[str, dict]" = collections.OrderedDict()
_RAP_OBS_TOMBSTONES: "collections.OrderedDict[str, float]" = collections.OrderedDict()
_RAP_OBS_CACHE_BYTES = 0
_RAP_OBS_CACHE_LOCK = threading.RLock()


def _rap_observation_media_type(sample: dict) -> str:
    encoding = str(sample.get("encoding") or "").strip().lower()
    if encoding.startswith("image/"):
        return encoding
    if encoding in {"png", "jpeg", "jpg", "webp"}:
        return "image/" + ("jpeg" if encoding == "jpg" else encoding)
    raw = str(sample.get("data") or "")
    if raw.startswith("iVBOR"):
        return "image/png"
    if raw.startswith("/9j/"):
        return "image/jpeg"
    if raw.startswith("UklGR"):
        return "image/webp"
    return "application/octet-stream"


def _rap_obs_tombstone(token: str, now: float) -> None:
    _RAP_OBS_TOMBSTONES[token] = now
    _RAP_OBS_TOMBSTONES.move_to_end(token)
    while len(_RAP_OBS_TOMBSTONES) > RAP_OBS_TOMBSTONE_MAX:
        _RAP_OBS_TOMBSTONES.popitem(last=False)


def _rap_obs_prune(now: float) -> None:
    global _RAP_OBS_CACHE_BYTES
    for token, entry in list(_RAP_OBS_CACHE.items()):
        if float(entry.get("expires_at") or 0) > now:
            continue
        _RAP_OBS_CACHE.pop(token, None)
        _RAP_OBS_CACHE_BYTES = max(0, _RAP_OBS_CACHE_BYTES - len(entry.get("data") or b""))
        _rap_obs_tombstone(token, now)
    cutoff = now - max(RAP_OBS_CACHE_TTL_S * 4, 3600.0)
    while _RAP_OBS_TOMBSTONES:
        token, stamp = next(iter(_RAP_OBS_TOMBSTONES.items()))
        if float(stamp) >= cutoff:
            break
        _RAP_OBS_TOMBSTONES.popitem(last=False)


def _rap_obs_cache_store(raw: str, media_type: str, *, frame_id: str = "",
                         target: dict | None = None, timestamp_unix_ns=None):
    """Store one RAP sample in the adapter's bounded cache; return (token, error, meta)."""
    global _RAP_OBS_CACHE_BYTES
    import base64

    try:
        data = base64.b64decode(str(raw or ""), validate=True)
    except Exception:  # noqa: BLE001 - malformed payload gets an actionable reason
        return "", 'RAP 样本不是合法 base64，无法生成精确引用；请重新执行 rap(op="obs")', {}
    if not data:
        return "", "RAP 样本为空，无法生成精确引用", {}
    if not str(media_type or "").startswith("image/"):
        return "", (f"不支持的媒体类型 {media_type or 'unknown'}；"
                    "只有 image/* 的 RAP 样本会生成可解码引用"), {}
    if len(data) > RAP_OBS_CACHE_MAX_SAMPLE_BYTES:
        return "", (f"RAP 样本 {len(data)} 字节超过单样本上限 "
                    f"{RAP_OBS_CACHE_MAX_SAMPLE_BYTES}；请缩小取样/质量后重试"), {}
    if len(data) > RAP_OBS_CACHE_MAX_BYTES:
        return "", (f"RAP 样本 {len(data)} 字节超过缓存总上限 "
                    f"{RAP_OBS_CACHE_MAX_BYTES}"), {}
    now = time.monotonic()
    with _RAP_OBS_CACHE_LOCK:
        _rap_obs_prune(now)
        while _RAP_OBS_CACHE and (
                len(_RAP_OBS_CACHE) >= RAP_OBS_CACHE_MAX_ITEMS
                or _RAP_OBS_CACHE_BYTES + len(data) > RAP_OBS_CACHE_MAX_BYTES):
            token, entry = _RAP_OBS_CACHE.popitem(last=False)
            _RAP_OBS_CACHE_BYTES = max(0, _RAP_OBS_CACHE_BYTES
                                       - len(entry.get("data") or b""))
            _rap_obs_tombstone(token, now)
        if (len(_RAP_OBS_CACHE) >= RAP_OBS_CACHE_MAX_ITEMS
                or _RAP_OBS_CACHE_BYTES + len(data) > RAP_OBS_CACHE_MAX_BYTES):
            return "", ("RAP 观测缓存已满且无法腾出空间；"
                        "请稍后重试或减少一次读取的样本数"), {}
        token = os.urandom(16).hex()
        expires_at = now + RAP_OBS_CACHE_TTL_S
        entry = {
            "data": data,
            "content_type": str(media_type),
            "frame_id": str(frame_id or ""),
            "target": copy.deepcopy(target or {}),
            "timestamp_unix_ns": timestamp_unix_ns,
            "stored_at": now,
            "expires_at": expires_at,
            "expires_at_unix_ms": int(time.time() * 1000 + RAP_OBS_CACHE_TTL_S * 1000),
        }
        _RAP_OBS_CACHE[token] = entry
        _RAP_OBS_CACHE_BYTES += len(data)
        meta = {"expires_at_unix_ms": entry["expires_at_unix_ms"],
                "ttl_s": RAP_OBS_CACHE_TTL_S}
        return token, "", meta


def _rap_obs_cache_lookup(token: str):
    """Return (entry, state) where state is ok / expired / missing."""
    now = time.monotonic()
    with _RAP_OBS_CACHE_LOCK:
        _rap_obs_prune(now)
        entry = _RAP_OBS_CACHE.get(str(token or ""))
        if entry is not None:
            return entry, "ok"
        if str(token or "") in _RAP_OBS_TOMBSTONES:
            return None, "expired"
        return None, "missing"


def _rap_observation_token(ref: str) -> str:
    text = str(ref or "").strip()
    lower = text.lower()
    attachment_prefix = f"attachment://{RAP_OBS_REF_SCHEME}/"
    scheme_prefix = f"{RAP_OBS_REF_SCHEME}://"
    colon_prefix = f"{RAP_OBS_REF_SCHEME}:"
    if lower.startswith(attachment_prefix):
        return text[len(attachment_prefix):].split("/", 1)[0]
    if lower.startswith(scheme_prefix):
        return text[len(scheme_prefix):].split("/", 1)[0]
    if lower.startswith(colon_prefix):
        return text[len(colon_prefix):].lstrip("/").split("/", 1)[0]
    return ""


def _rap_observation_attachment(ref: str, fmt: str):
    """Resolve an exact RAP sample ref locally; None means "not this namespace"."""
    token = _rap_observation_token(ref)
    if not token:
        return None
    entry, state = _rap_obs_cache_lookup(token)
    if entry is None:
        expired = state == "expired"
        return {
            "ok": False,
            "status": 410 if expired else 404,
            "code": "rap_observation_expired" if expired else "rap_observation_not_found",
            "ref": str(ref), "kind": "rap_observation", "id": token,
            "error": (f"RAP 观测引用已过期（TTL {RAP_OBS_CACHE_TTL_S:g}s）：{token}"
                      if expired else f"找不到 RAP 观测引用：{token}"),
            "hint": ('重新执行 rap(op="obs", return_mode="refs") 获取新引用；'
                     '该引用只由生成本次 RAP 响应的 adapter 进程解析，'
                     '不会回退到相机最新帧。'),
            "limits": {"ttl_s": RAP_OBS_CACHE_TTL_S,
                       "max_items": RAP_OBS_CACHE_MAX_ITEMS,
                       "max_bytes": RAP_OBS_CACHE_MAX_BYTES,
                       "max_sample_bytes": RAP_OBS_CACHE_MAX_SAMPLE_BYTES},
        }
    body = {
        "ok": True, "ref": str(ref), "kind": "rap_observation",
        "id": token, "exact": True,
        "content_type": entry["content_type"],
        "byte_length": len(entry["data"]),
        "frame_id": entry.get("frame_id") or None,
        "target": copy.deepcopy(entry.get("target") or {}),
        "timestamp_unix_ns": entry.get("timestamp_unix_ns"),
        "expires_at_unix_ms": entry.get("expires_at_unix_ms"),
        "note": ("RAP 原始样本的精确引用；过期/不存在会返回 "
                 "rap_observation_expired / rap_observation_not_found，"
                 "不会回退成相机最新帧。"),
    }
    if fmt == "meta":
        return body
    import base64

    body["base64"] = base64.b64encode(entry["data"]).decode("ascii")
    return body


def _shape_rap_observation(payload: Any, return_mode: str = "refs") -> Any:
    """Honor ``rap(op="obs")`` return_mode without leaking raw pixels into text.

    ``refs`` / ``none`` always remove the protobuf ``data`` field.  ``refs``
    stores the exact bytes in this adapter's separate bounded RAP-observation
    cache and emits ``attachment://rap-observation/<opaque-id>``; it never
    fabricates a live-camera frame ref.  ``none`` only keeps timing/target
    metadata.  ``inline`` converts image samples to native MCP Image blocks when
    the optional ``mcp`` package is available and then strips the duplicate
    base64 from the JSON text.
    """
    if not isinstance(payload, dict) or not payload.get("ok") or payload.get("op") != "obs":
        return payload
    mode = str(return_mode or "refs").strip().lower()
    mode = {"images": "inline", "image": "inline", "return_images": "inline"}.get(mode, mode)
    if mode not in {"refs", "none", "inline"}:
        raise ValueError("return_mode 必须是 refs / none / inline")
    frame = payload.get("frame")
    samples = frame.get("samples") if isinstance(frame, dict) else None
    if not isinstance(samples, list):
        payload["return_mode"] = mode
        return payload

    prepared = []
    for index, sample in enumerate(samples):
        if not isinstance(sample, dict):
            continue
        raw = sample.get("data")
        if not isinstance(raw, str) or not raw:
            continue
        prepared.append((index, sample, raw, _rap_observation_media_type(sample)))
    payload["return_mode"] = mode
    if not prepared:
        return payload

    def _metadata(sample: dict, raw: str, media_type: str) -> None:
        sample.pop("data", None)
        sample["media_type"] = media_type
        try:
            import base64 as _base64
            sample["byte_length"] = len(_base64.b64decode(raw, validate=True))
        except Exception:  # noqa: BLE001 - malformed bytes should not hide metadata
            sample["byte_length"] = len(raw) * 3 // 4

    if mode == "inline":
        image_rows = [(index, sample, raw, media) for index, sample, raw, media in prepared
                      if media.startswith("image/")]
        if image_rows:
            blocks = []
            for _index, _sample, raw, media in image_rows:
                blocks.append(_image_block({"base64": raw, "content_type": media}))
            for _index, sample, raw, media in prepared:
                _metadata(sample, raw, media)
                if media.startswith("image/"):
                    sample["image_block"] = True
                else:
                    sample["data_omitted"] = "binary observation (inline: no image block)"
            if all(block is not None for block in blocks):
                return [*blocks, payload]
            # ``mcp`` is optional.  Return a neutral carrier that the platform's
            # own /mcp encoder (agent_mcp) can turn into image blocks without
            # importing the SDK.  Raw base64 never remains in the JSON payload.
            return {
                "_rap_inline_images": [
                    {"base64": raw, "mimeType": media, "frame_id": sample.get("frame_id")}
                    for _index, sample, raw, media in image_rows
                ],
                "_rap_payload": payload,
            }
        for _index, sample, raw, media in prepared:
            _metadata(sample, raw, media)
            sample["data_omitted"] = "binary observation (inline: no image block)"
        return payload

    for _index, sample, raw, media in prepared:
        _metadata(sample, raw, media)
        if mode == "none":
            sample["pixels_omitted"] = True
            continue
        token, reason, ref_meta = _rap_obs_cache_store(
            raw, media, frame_id=str(sample.get("frame_id") or ""),
            target=sample.get("target") if isinstance(sample.get("target"), dict) else {},
            timestamp_unix_ns=sample.get("timestamp_unix_ns"))
        if token:
            sample["ref"] = f"attachment://{RAP_OBS_REF_SCHEME}/{token}"
            sample["ref_kind"] = "rap_observation"
            sample["ref_expires_at_unix_ms"] = ref_meta.get("expires_at_unix_ms")
            sample["ref_note"] = (
                f"RAP 原始样本的精确引用（TTL {RAP_OBS_CACHE_TTL_S:g}s；"
                f"上限 {RAP_OBS_CACHE_MAX_ITEMS} 条 / {RAP_OBS_CACHE_MAX_BYTES} 字节）；"
                "过期或不存在会返回 rap_observation_expired / "
                "rap_observation_not_found，不会回退成相机最新帧。")
        else:
            sample["ref"] = None
            sample["ref_unavailable"] = reason or "RAP 样本无法生成精确引用"
    return payload


# ----------------------------------------------------------------- cards ---


def _cards_dispatch_execute_result(payload: Any, dispatch_id: str) -> dict:
    """Normalize the execute/confirm receipt into one stable error contract.

    ``/api/v1/cards/dispatches/<id>/execute`` can return HTTP 200 with a useful
    dispatch receipt while the nested dispatch status is ``failed``.  That must
    not look successful at the MCP tool boundary.  Keep the receipt, but make
    the failure explicit; pending/confirmation states stay distinguishable.
    """
    if not isinstance(payload, dict):
        return {
            "ok": False, "isError": True, "code": "dispatch_invalid_response",
            "error": "dispatch execute 返回了非对象响应", "dispatch_id": dispatch_id,
        }
    dispatch = payload.get("dispatch") if isinstance(payload.get("dispatch"), dict) else {}
    run = payload.get("run") if isinstance(payload.get("run"), dict) else None
    if run is None and isinstance(dispatch.get("run"), dict):
        run = dispatch["run"]
    status = str(dispatch.get("status") or payload.get("status") or "").strip().lower()
    failed_statuses = {"failed", "error", "cancelled", "canceled"}
    failed = (status in failed_statuses
              or payload.get("started") is False
              or (isinstance(run, dict) and run.get("ok") is False
                  and payload.get("ok") is not False))
    if failed:
        message = ""
        for source in (run or {}, dispatch, payload):
            for key in ("error", "message", "reason"):
                value = source.get(key) if isinstance(source, dict) else None
                if value:
                    message = str(value)
                    break
            if message:
                break
        if not message:
            message = f"dispatch {dispatch_id} 执行失败（status={status or 'failed'}）"
        result = dict(payload)
        result.update({
            "ok": False,
            "isError": True,
            "code": "dispatch_failed",
            "error": message,
            "dispatch_id": dispatch_id,
            "dispatch_status": status or "failed",
            "retryable": bool(payload.get("retryable")),
        })
        if isinstance(payload.get("dispatch"), dict):
            result["dispatch"] = payload["dispatch"]
        if run is not None:
            result["run"] = run
        return result
    if status in {"pending_confirmation", "preempt_pending", "pending"}:
        result = dict(payload)
        result.update({
            "ok": True,
            "pending": True,
            "code": "dispatch_pending",
            "dispatch_id": dispatch_id,
            "dispatch_status": status,
        })
        return result
    return payload


#: cards 工具支持的操作 → 背后真正执行的那一个核心能力。
CARDS_OPS = ("list", "get", "validate", "save", "delete",
             "dispatch", "dispatch_list", "dispatch_get", "dispatch_execute",
             "dispatch_cancel")


def cards(op: str = "list", card_id: str = "", card: dict | None = None,
          dispatch_id: str = "", query: str = "", tags: str = "",
          card_type: str = "", purpose: str = "", limit: int = 20,
          auto_execute: bool = False, operator_id: str = "",
          instructions: list | None = None, instruction: str = "",
          task: str = "", detail: str = "", confirm: bool = False,
          actor: str = "") -> dict[str, Any]:
    """任务卡片：查 / 校验 / 存 / 删 / 派发（把三处拆散的卡片操作收成一个入口）。

    卡片是「可复用的执行配置 + 指令」，也支持派发给数采员确认后起跑（dispatch），
    派发记录可查询/执行/取消。op：

      list             列出卡片（query/tags/card_type/purpose/limit 过滤）
      get              读一张卡（card_id）
      validate         只校验不落盘（card）
      save             新建或更新（card；card_id 缺省时自动生成）
      delete           删除（card_id）
      dispatch         派发（card_id；可带 instructions/instruction 覆盖指令，
                       auto_execute=true 直接起跑，否则等数采员确认）
      dispatch_list    列出派发记录
      dispatch_get     读一条派发（dispatch_id）
      dispatch_execute 确认执行一条待确认派发（dispatch_id + operator_id；会起机械臂，需 confirm）
      dispatch_cancel  取消一条待确认派发（dispatch_id）

    「想直接按某张卡的配置跑一趟、不建派发」→ 直接用
    motion_run(mode="queue", card_id="tc-…", plan=[…])，这是最短路径。
    """
    key = str(op or "").strip().lower()
    if key not in CARDS_OPS:
        raise ValueError(f"不支持的 op={op}（可用：{', '.join(CARDS_OPS)}）")
    actor = _tool_actor(actor)
    client = _client()
    if key == "list":
        return _core_read(sections="cards", detail="summary",
                          keys=query, limit=limit, actor=actor)
    if key == "get":
        if not card_id:
            raise ValueError("get 需要 card_id")
        payload = _core_read(sections="cards", detail="full",
                             keys=f"cards.{card_id}", actor=actor)
        picked = (((payload.get("sections") or {}).get("cards") or {}).get("picked")
                  if isinstance(payload, dict) else None)
        card_body = picked.get(card_id) if isinstance(picked, dict) else None
        if (isinstance(card_body, dict)
                and str(card_body.get("error") or "") == "card not found"):
            return {"ok": False, "code": "card_not_found",
                    "error": f"card not found: {card_id}", "card_id": card_id,
                    "details": {"picked": picked}}
        return payload
    if key == "validate":
        return _core_write(changes=[{"path": "cards.validate",
                                     "value": card if isinstance(card, dict) else {}}],
                           actor=actor)
    if key == "save":
        if not isinstance(card, dict):
            raise ValueError("save 需要 card（完整卡片对象）")
        payload = dict(card)
        if card_id and not payload.get("card_id"):
            payload["card_id"] = card_id
        return _core_write(changes=[{"path": "cards.save", "value": payload}], actor=actor)
    if key == "delete":
        if not card_id:
            raise ValueError("delete 需要 card_id")
        return _core_write(changes=[{"path": "cards.delete", "value": card_id}], actor=actor)
    if key == "dispatch":
        if not card_id:
            raise ValueError("dispatch 需要 card_id")
        body: dict[str, Any] = {"card_id": card_id,
                                "auto_execute": bool(auto_execute)}
        if instructions:
            body["instructions"] = list(instructions)
        for name, value in (("instruction", instruction), ("task", task),
                            ("detail", detail), ("operator_id", operator_id)):
            if value:
                body[name] = value
        return client.request("POST", "/api/v1/cards/dispatch", body=body,
                              headers=client._control_headers(actor=actor), timeout_s=60)
    if key == "dispatch_list":
        return client.request("GET", "/api/v1/cards/dispatches",
                              headers=client._control_headers(actor=actor), timeout_s=30)
    if key == "dispatch_get":
        if not dispatch_id:
            raise ValueError("dispatch_get 需要 dispatch_id")
        return client.request("GET", f"/api/v1/cards/dispatches/{dispatch_id}",
                              headers=client._control_headers(actor=actor), timeout_s=30)
    if key == "dispatch_execute":
        if not dispatch_id:
            raise ValueError("dispatch_execute 需要 dispatch_id")
        if not confirm:
            # 执行派发会真起一趟任务（动机械臂）：与其余运动入口同一纪律。
            return {"ok": False, "isError": True, "code": "confirmation_required",
                    "needs_confirmation": True, "status": "confirmation_required",
                    "error": "dispatch_execute 会真起任务：确认后带 confirm=true 再调用",
                    "dispatch_id": dispatch_id}
        body = {k: v for k, v in ({"collector_id": operator_id,
                                   "operator_id": operator_id} if operator_id else {}).items()}
        payload = client.request("POST", f"/api/v1/cards/dispatches/{dispatch_id}/execute",
                                 body=body, headers=client._control_headers(actor=actor),
                                 timeout_s=120)
        return _cards_dispatch_execute_result(payload, dispatch_id)
    # dispatch_cancel
    if not dispatch_id:
        raise ValueError("dispatch_cancel 需要 dispatch_id")
    return client.request("POST", f"/api/v1/cards/dispatches/{dispatch_id}/cancel",
                          body={}, headers=client._control_headers(actor=actor),
                          timeout_s=60)


def _core_cards(op: str = "list", card_id: str = "", card: dict | None = None,
                dispatch_id: str = "", query: str = "", tags: str = "",
                card_type: str = "", purpose: str = "", limit: int = 20,
                auto_execute: bool = False, operator_id: str = "",
                instructions: list | None = None, instruction: str = "",
                task: str = "", detail: str = "", confirm: bool = False,
                actor: str = ""):
    return cards(op=op, card_id=card_id, card=card, dispatch_id=dispatch_id,
                 query=query, tags=tags, card_type=card_type, purpose=purpose,
                 limit=limit, auto_execute=auto_execute, operator_id=operator_id,
                 instructions=instructions, instruction=instruction, task=task,
                 detail=detail, confirm=confirm, actor=actor)


# --------------------------------------------------------------- pipeline ---

_PIPELINE_MAX_STEPS = 20
_PIPELINE_MAX_IMAGES = 24


def _pipeline_resolve(value, outputs):
    """把 "$N.path.to.value" / "{{N.path}}" / 嵌套结构里的引用换成前面步骤的真实值。

    步骤编号是 **1 起的**（`$1` = 第 1 步，`$2` = 第 2 步…），与 Agent 看到
    ``steps: [{...}]`` 的顺序一致；``$0`` 也接受（= 第 1 步）以照顾 0 起习惯。

    只做「取子字段」，不执行表达式（安全）；引用不存在的步骤或路径 → 抛错，
    让 Agent 立刻看到脚本写错了，而不是静默传 None 下去执行动作。
    """
    import re as _re

    if isinstance(value, dict):
        return {key: _pipeline_resolve(item, outputs)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_pipeline_resolve(item, outputs) for item in value]
    if not isinstance(value, str):
        return value
    text = value.strip()
    match = mcp_wire.PIPELINE_REFERENCE.fullmatch(text)
    if not match:
        return value
    number = int(match.group(1) or match.group(3))
    path = (match.group(2) or match.group(4) or "").strip(".")
    # 1 起编号（$1 = 第 1 步）；$0 视为第 1 步
    index = number - 1 if number >= 1 else 0
    if index >= len(outputs) or index < 0:
        raise ValueError(f"步骤引用 $#{number} 不可用（已完成的步骤：1..{len(outputs)}）")
    node = outputs[index]
    for part in [item for item in _re.split(r"\.", path) if item]:
        # 每段可以是 key、key[0]、[0] 或 key[0][1] 的组合（这里用的是 _re 别名）
        key_match = _re.match(r"^([^\[]*)", part)
        key = (key_match.group(1) if key_match else "").strip()
        if key:
            # 列表上也接受数字键（"runs.0.action_id" 与 "runs[0].action_id" 等价）
            lookup = int(key) if (isinstance(node, list) and key.isdigit()) else key
            if not isinstance(node, (dict, list)) or (
                    isinstance(node, dict) and lookup not in node) or (
                    isinstance(node, list) and (not isinstance(lookup, int) or lookup >= len(node))):
                raise ValueError(f"步骤引用 {text} 路径不存在：{part}")
            node = node[lookup]
        for index_text in _re.findall(r"\[([^\]]*)\]", part):
            try:
                node = node[int(index_text)]
            except (IndexError, ValueError, TypeError):
                raise ValueError(f"步骤引用 {text} 下标不可用：{part}") from None
    return node


def _pipeline_truthy(value) -> bool:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"", "false", "0", "null", "none", "no"}:
            return False
        return True
    return bool(value)


@dataclass
class _PipelineImage:
    """Native HTTP image block when the optional FastMCP SDK is unavailable."""
    data: str
    mimeType: str

    def to_image_content(self):
        return self


def _pipeline_image_rows(payload):
    """Yield native image metadata in the same order as the direct tool."""
    if isinstance(payload.get("base64"), str) and str(payload.get("content_type", "")).startswith("image/"):
        yield payload, "base64", None
    sections = payload.get("sections")
    for section in sections.values() if isinstance(sections, dict) else ():
        frames = section.get("frames") if isinstance(section, dict) else None
        if isinstance(frames, dict) and isinstance(frames.get("images"), list):
            for row in frames["images"]:
                yield row, "base64", None
    rounds = payload.get("rounds")
    for item in rounds if isinstance(rounds, list) else ():
        frames = item.get("frames_after") if isinstance(item, dict) else None
        if isinstance(frames, dict) and isinstance(frames.get("images"), list):
            for row in frames["images"]:
                yield row, "base64", None
    runs = payload.get("runs")
    for item in [payload, *(runs if isinstance(runs, list) else ())]:
        inputs = item.get("inputs") if isinstance(item, dict) else None
        views = inputs.get("views") if isinstance(inputs, dict) else None
        if isinstance(views, dict):
            for source, row in views.items():
                if isinstance(row, dict):
                    key = (source, row.get("frame_id"), row.get("t_frame_unix_ms"))
                    yield row, "inline_base64", key


def _pipeline_collect_images(result, blocks, limit):
    from mcp_result_view import is_archived_binary

    if isinstance(result, list):
        # A full receipt may itself be an ordinary JSON list. Only unpack a
        # mixed SDK carrier, whose final item is its JSON envelope.
        if not result or not isinstance(result[-1], dict) or not any(
                not isinstance(item, (type(None), str, int, float, dict, list)) for item in result[:-1]):
            return result
        blocks.extend(result[:-1][:max(0, limit - len(blocks))])
        result = result[-1]
    if not isinstance(result, dict):
        return result

    def append_image(raw, mime):
        if len(blocks) >= limit or not isinstance(raw, str) or not raw or is_archived_binary(raw):
            return None
        index = len(blocks)
        block = _image_block({"base64": raw, "content_type": mime})
        blocks.append(block if block is not None else _PipelineImage(raw, mime))
        return index

    if isinstance(result.get("_rap_inline_images"), list):
        samples = (result.get("_rap_payload", {}).get("frame") or {}).get("samples") or []
        samples = (row for row in samples if isinstance(row, dict) and row.get("image_block") is True)
        for image, sample in zip(result["_rap_inline_images"], samples):
            index = append_image(image.get("base64"), image.get("mimeType") or "image/jpeg")
            if index is None:
                sample["image_block"] = "omitted"
            else:
                sample["image_index"] = index
        return result["_rap_payload"]

    shared = {}
    for row, field, key in _pipeline_image_rows(result):
        if not isinstance(row, dict) or field not in row:
            continue
        raw = row.pop(field)
        if key is not None and key in shared:
            row.update(image_index=shared[key], image_block="shared")
            continue
        mime = row.get("content_type") or row.get("media_type") or "image/jpeg"
        index = append_image(raw, mime)
        if index is None:
            row["image_block"] = "omitted"
        else:
            row.update(image_index=index, image_block=True)
            if key is not None:
                shared[key] = index
    return result


def _pipeline_motion_needs_confirmation(name, args):
    if name == "motion":
        name = mcp_wire.MOTION_OP_TARGET.get(str(args.get("op") or "").strip(), "motion")
        args = args.get("params") or {}
        if not isinstance(args, dict) or name == "motion":
            return True
    if name == "motion_action":
        return str(args.get("action") or "").strip().lower() != "stop"
    if name == "motion_run":
        return (str(args.get("mode") or "").strip().lower() != "infer"
                and args.get("execute") is not False and args.get("dry_run") is not True)
    return False


def _pipeline_confirmed(name, args, confirm):
    motion_args = args.get("params") if name == "motion" else args
    return (confirm is True or (isinstance(motion_args, dict) and motion_args.get("confirm") is True)
            or not _pipeline_motion_needs_confirmation(name, args))


def _pipeline_call(name, args, native, blocks, limit):
    import agent_mcp
    import agent_tool_profiles

    manifest = _CONTEXT_MANIFEST.get()
    if manifest:
        # References are already resolved, including any objects they supplied.
        agent_tool_profiles.operation_allowed(name, args, manifest["groups"])
    if native or (manifest and manifest.get("version", 1) == 1):
        if manifest:
            spec = next((spec for spec in manifest["specs"] if spec["name"] == name), None)
            if spec is None:
                raise PermissionError(f"Tool not enabled for this Agent task: {name}")
        else:
            spec = mcp_wire.spec_for(name)
        problem = agent_mcp._argument_error(name, spec["inputSchema"], args)
        if problem:
            return problem
    target, params = mcp_wire.route(name, args)
    if name in mcp_wire.MULTIPLEXED_WIRE_TOOLS:
        agent_tool_profiles._reject_identity_fields(params)
    schema = next(spec["schema"] for spec in CORE_TOOL_SPECS if spec["name"] == target)
    problem = agent_mcp._argument_error(target, schema, params)
    if problem:
        return problem
    handler = mcp_wire._legacy_function(target)
    view = _CONTEXT_RESULT_VIEW.get()
    receipt = target == "attachment" and str(params.get("ref", "")).startswith("receipt:") and view
    if receipt:
        handler = view.wrap(handler, target, native=True)
    # Preserve each frame's source row until the pipeline applies its global
    # image cap and assigns MCP block indices, including on SDK-free servers.
    token = _PIPELINE_RAW_IMAGES.set(True)
    try:
        result = handler(**params)
    finally:
        _PIPELINE_RAW_IMAGES.reset(token)
    if native:
        result = mcp_wire.project_call(name, args, params, result)
    if receipt and params.get("format") in {"json", "text"}:
        return result
    return _pipeline_collect_images(result, blocks, limit)


def pipeline(steps: list, confirm: bool = False, on_error: str = "abort",
             stop_on_error: bool = True, collect_images: int = 6,
             include_steps: bool = True, actor: str = "") -> dict[str, Any]:
    """一次调用按顺序执行 1–20 个步骤。

    每步使用 {tool, arguments}，arguments 与直接调用相同。例如先调用
    {"tool":"rap","arguments":{"op":"status"}}，再调用
    {"tool":"look","arguments":{"what":"current"}}。兼容 {op,...旧参数}。
    可用 $1.path 或 $1.rows[0].id 引用第一步的结构化输出，用 when 控制执行。
    会驱动机器人的步骤需要确认，实际执行仍遵守子工具自身的确认和授权。
    on_error=continue 继续执行失败步骤之后的步骤。trace 的 image_offset 与
    image_count 标出每步对应的图片块，图片索引从 0 起。collect_images=0 仅返回元数据。
    """
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps 必须是非空数组")
    if len(steps) > _PIPELINE_MAX_STEPS:
        raise ValueError(f"pipeline 最多 {_PIPELINE_MAX_STEPS} 步（收到 {len(steps)}）")
    missing = []
    for index, step in enumerate(steps):
        try:
            name, args = mcp_wire.pipeline_step(step)
        except ValueError:
            continue  # The trace reports malformed steps at their own position.
        if not _pipeline_confirmed(name, args, confirm):
            missing.append(index)
    if missing:
        return {"ok": False, "needs_confirmation": True,
                "error": f"脚本含会动机器人的步骤 {missing}：整条或这些步骤需要 confirm=true",
                "plan": [{k: v for k, v in step.items() if k != "actor"}
                         for step in steps if isinstance(step, dict)],
                "steps_total": len(steps), "steps_completed": 0}

    outputs = []
    trace = []
    image_blocks = []
    failures = skipped = 0
    limit_images = max(0, min(int(collect_images or 0), _PIPELINE_MAX_IMAGES))
    started_all = time.monotonic()
    for index, step in enumerate(steps):
        started = time.monotonic()
        options = step if isinstance(step, dict) else {}
        offset = len(image_blocks)
        entry = {"index": index, "op": options.get("tool", options.get("op")), "ok": False,
                 "image_offset": offset}
        output = None
        try:
            name, args = mcp_wire.pipeline_step(step)
            condition = step.get("when")
            if condition is not None and not _pipeline_truthy(_pipeline_resolve(condition, outputs)):
                entry.update(skipped=True, ok=True, reason="when 条件为假")
                skipped += 1
            else:
                args = _pipeline_resolve(args, outputs)
                if not _pipeline_confirmed(name, args, confirm):
                    raise ValueError("该运动步骤需要 confirm=true")
                output = _pipeline_call(name, args, "tool" in step, image_blocks, limit_images)
                entry["ok"] = not (isinstance(output, dict) and output.get("ok") is False)
                if include_steps:
                    entry["output"] = output
                if not entry["ok"]:
                    entry["error"] = output.get("error") or output.get("code") or "Tool returned ok=false"
        except Exception as exc:  # noqa: BLE001 - return the failing child in the trace
            entry["error"] = f"{type(exc).__name__}: {exc}"
        entry["image_count"] = len(image_blocks) - offset
        entry["latency_ms"] = round((time.monotonic() - started) * 1000, 2)
        outputs.append(output)
        trace.append(entry)
        if not entry["ok"]:
            failures += 1
            if (stop_on_error and str(on_error).lower() != "continue"
                    and str(options.get("on_error", "")).lower() != "continue"):
                break
    payload = {
        "ok": failures == 0, "steps_total": len(steps), "steps_completed": len(trace),
        "steps_failed": failures, "steps_skipped": skipped,
        "elapsed_ms": round((time.monotonic() - started_all) * 1000, 2),
        "trace": trace, "images_returned": len(image_blocks),
        "next": ("查看 trace 中每步的输出" if failures == 0 else "查看 trace 中失败步骤的 error 和 output"),
    }
    return [*image_blocks, payload] if image_blocks else payload


def _core_pipeline(steps: list, confirm: bool = False, on_error: str = "abort",
                   stop_on_error: bool = True, collect_images: int = 6,
                   include_steps: bool = True, actor: str = ""):
    return pipeline(steps=steps or [], confirm=confirm, on_error=on_error,
                    stop_on_error=stop_on_error, collect_images=collect_images,
                    include_steps=include_steps, actor=actor)


def _core_read(sections: str = "overview", detail: str = "summary",
                include_frames: str = "refs", keys: str = "", task_id: str = "",
                since: str = "", wait_s: float = 0, limit: int = 50, offset: int = 0,
                budget_bytes: int = 0, scope: str = "", rap_full: bool = False,
                actor: str = "", owner: str = ""):
    payload = platform_read(sections=sections, detail=detail,
                            include_frames=include_frames, keys=keys, task_id=task_id,
                            since=since, wait_s=wait_s, limit=limit, offset=offset,
                            budget_bytes=budget_bytes, scope=scope,
                            rap_full=rap_full, actor=actor, owner=owner)
    return _with_frame_images(payload)


def _core_write(changes: list, task_id: str = "",
                validate_only: bool = False, expected_revision: int | None = None,
                actor: str = "", owner: str = "", lock_token: str = ""):
    return platform_write(changes or [], task_id=task_id, validate_only=validate_only,
                          expected_revision=expected_revision, actor=actor,
                          owner=owner, lock_token=lock_token)


def _core_control(domain: str, operation: str = "get", payload: dict | None = None,
                  confirm: bool = False, owner: str = "", lock_token: str = "",
                  actor: str = ""):
    return platform_control(domain, operation=operation, payload=payload,
                            confirm=confirm, owner=owner, lock_token=lock_token,
                            actor=actor)


def _core_motion_run(mode: str = "action", instruction: str = "", task: str = "",
                     plan: list | None = None, card_id: str = "", overrides: dict | None = None,
                     execution_scheme: str = "", monitor: str = "", run_mode: str = "",
                     wait_s: float = 0, backend: str = "", rounds: int | None = None,
                     cycles: int | None = None, preview_runs: int = 0,
                     execute: bool = True, collect: list | None = None,
                     return_images: str = "inline", chunks: list | None = None,
                     action_id: str = "", request_id: str = "",
                     control_dt_s: float = 0, interpolation: int = 0,
                     interpolation_mode: str = "linear", dry_run: bool = False,
                     confirm: bool = False, reason: str = "", actor: str = "",
                     watcher_scheme: str = ""):
    payload = motion_run(mode=mode, instruction=instruction, task=task, plan=plan,
                         card_id=card_id, overrides=overrides, wait_s=wait_s,
                         execution_scheme=execution_scheme, monitor=monitor, run_mode=run_mode,
                         backend=backend, rounds=rounds, cycles=cycles,
                         preview_runs=preview_runs,
                         execute=execute, collect=collect,
                         return_images=return_images, chunks=chunks, action_id=action_id,
                         request_id=request_id,
                         control_dt_s=control_dt_s, interpolation=interpolation,
                         interpolation_mode=interpolation_mode, dry_run=dry_run,
                         confirm=confirm, reason=reason, actor=actor,
                         watcher_scheme=watcher_scheme)
    return _with_input_images(_with_round_images(payload))


def _core_motion_action(action: str, params: dict | None = None,
                        dry_run: bool = False, confirm: bool = False, actor: str = ""):
    return motion_action(action, params=params, dry_run=dry_run, confirm=confirm,
                         actor=actor)


def _core_rap(op: str = "profiles", params: dict | None = None, confirm: bool = False,
              dry_run: bool = False, return_mode: str = "refs", actor: str = ""):
    return rap(op, params=params, confirm=confirm, dry_run=dry_run,
               return_mode=return_mode, actor=actor)


def _core_attachment(ref: str, format: str = "meta", inline: bool = False,
                     actor: str = ""):
    payload = attachment(ref, format=format, inline=inline, actor=actor)
    # 图片类附件回 MCP 原生 ImageContent；其余（json/text/zip 元数据）保持 JSON。
    return _with_image(payload)


# 工具描述直接复用内核文档字符串：MCP host 把 description 放进模型上下文，空描述
# 等于让模型盲猜参数语义（实测 tools/list 里 description 为空）。
for _wrapper, _impl in (
    (_core_read, platform_read),
    (_core_write, platform_write),
    (_core_control, platform_control),
    (_core_motion_run, motion_run),
    (_core_motion_action, motion_action),
    (_core_rap, rap),
    (_core_cards, cards),
    (_core_pipeline, pipeline),
    (_core_look, look),
    (_core_attachment, attachment),
):
    _wrapper.__doc__ = _impl.__doc__


#: 历史细粒度实现/别名的唯一声明源（stdio v1 profile 与直接调用兼容层共用）。
#: 默认广告面已迁移到 mcp_wire.WIRE_TOOL_NAMES 的 5 个 compact wire 工具；
#: 这里的 name/schema/实现仍是所有 op 的真实校验与执行来源。
CORE_TOOL_SPECS = (
    {"fn": _core_read, "name": "platform_read",
     "schema": _object_schema({
            "sections": {**_S_STR, "description": "逗号分隔分区；all=全部 20 个（含 frames 轻量取帧、actions 直驱台账）"},
            "detail": {**_S_STR, "description": "summary | full"},
            "include_frames": {**_S_STR, "description": "refs（默认）| inline（逐帧图片块）| none"},
            "keys": {**_S_STR, "description": "精读键，如 cards.tc-xxx"},
            "task_id": _S_STR, "since": _S_STR,
            "wait_s": {**_S_NUM, "description": "订阅长轮询秒数（mail+since 时生效）"},
            "limit": _S_INT, "offset": _S_INT,
            "budget_bytes": {**_S_INT, "description": "超预算自动降级并写 warnings"},
            "scope": {**_S_STR, "description": "邮件作用域 run|all"},
            "rap_full": _S_BOOL, "actor": _S_STR, "owner": _S_STR,
        }),
    },
    {"fn": _core_write, "name": "platform_write",
     "schema": _object_schema({
            "changes": {"type": "array", "minItems": 1, "items": {
                "type": "object",
                "properties": {"path": _S_STR, "value": _S_ANY, "merge": _S_ANY,
                               "task_id": _S_STR},
                "required": ["path"]}},
            "task_id": _S_STR, "validate_only": _S_BOOL,
            # The domain is the CAS authority and reports invalid_revision for
            # fractional/negative tokens; keep the wire schema numeric so that
            # validation produces the stable domain code instead of a generic
            # schema rejection.
            "expected_revision": _S_NUM, "actor": _S_STR, "owner": _S_STR,
            "lock_token": {"type": "string", "description": "一般不需要：适配器自动取租约"},
        }, required=("changes",)),
    },
    {"fn": _core_control, "name": "platform_control",
     "schema": _object_schema({
            "domain": {**_S_STR, "description": "run | human | watcher | ops | policy | lock | cards"},
            "operation": {**_S_STR, "description": (
                "按 domain 取值：run=get|plan|runtime|queue|stop|pause|resume|hold|terminate|takeover|cancel-takeover"
                " | human=verdict|assist|correction|hold|takeover_hold|takeover_reason|dialog"
                " | watcher=observe|judge（judge 需该 run 的 watcher_token）"
                " | ops=health|monitor_now|monitor_series|upload_*|finalize_*|recordings|recordings_encode|"
                "teleop_start|teleop_stop|teleop_status|hand_eye_*|joint_zero|shutdown|tasks_delete|"
                "master_follow|home_judge_calibrate|grounding*|group_close|replay_axis|gripper_zero|"
                "mail_subscribe|mail_unsubscribe|mail_subscribers"
                " | policy=get|set | lock=get|acquire|renew|release | cards=list|get|create|update|dispatch"
                "（完整清单随 platform_read(sections=\"policy\") 的 dangerous_operations 一起下发）")},
            "payload": {**_S_ANY, "description": "该操作的参数对象（形状见 operation 说明；空则 {}）"},
            "confirm": {**_S_BOOL, "description": "危险操作（shutdown/joint_zero/teleop/takeover 等）必须 true"},
            "owner": _S_STR, "lock_token": _S_STR, "actor": _S_STR,
        }, required=("domain",)),
    },
    {"fn": recording_start, "name": "recording_start",
     "schema": _object_schema({
            "recording_mode": {**_S_STR, "enum": ["collection", "log"],
                               "description": "采集录制生成训练 bag，日志录制保存三视角 MP4"},
            "skip_action_wait": {**_S_BOOL, "description": (
                "采集录制默认连续采样；日志和旧模式默认只录动作窗口，显式 false 可连续录制。")},
            "name": {**_S_STR, "description": "可选会话标签（[A-Za-z0-9][A-Za-z0-9._-]{0,63}）"},
            "machine_id": {**_S_STR, "description": "可选；显式 pin 已注册 machine_id；省略时 native next-context default > legacy selected"},
            "actor": _S_STR,
        }),
    },
    {"fn": recording_stop, "name": "recording_stop",
     "schema": _object_schema({
            "session_id": {**_S_STR, "description": "可选；省略=停当前独立录制会话"},
            "machine_id": {**_S_STR, "description": "可选；必须匹配当前 session 的 pinned machine_id"},
            "actor": _S_STR,
        }),
    },
    {"fn": recording_status, "name": "recording_status",
     "schema": _object_schema({
            "machine_id": {**_S_STR, "description": "可选；查询时匹配当前 session target"},
            "actor": _S_STR,
        }),
    },
    {"fn": _core_motion_run, "name": "motion_run",
     "schema": _object_schema({
            "mode": {**_S_STR, "description": "queue | action | infer | execute"},
            "instruction": _S_STR, "task": _S_STR,
            "plan": {"type": "array", "items": _S_STR},
            "card_id": {**_S_STR, "description": "queue 模式配置卡片；省略=平台运行默认"},
            "execution_scheme": {**_S_STR, "description": (
                "model | manual | observe；observe=仅 Watcher/Monitor，不起 VLA/遥操/回零")},
            "monitor": {**_S_STR, "description": "none | mid_term；Monitor 中期观察"},
            "run_mode": {**_S_STR, "description": "仅支持 watcher → observe 旧别名"},
            "overrides": _S_ANY, "wait_s": _S_NUM,
            "watcher_scheme": {**_S_STR, "description": (
                "queue 模式顶层快捷写法（等价 overrides.watcher_scheme）："
                "agent=异步 Agent 判定、none=被动执行；省略=平台默认方案")},
            "backend": {**_S_STR, "description": "Action 模型 id；省略=System0 解析默认"},
            "rounds": {**_S_INT, "description": "action 模式的执行轮数（每轮=观测→推理→执行）；"
                                                 "在 infer/execute=false 下无效（预演次数用 preview_runs）"},
            "preview_runs": {**_S_INT, "description": "只推理时的并行预演次数（1–8，默认 1）："
                                                      "同一份当前信息让 VLA 推理 N 次并全部返回"},
            "execute": {**_S_BOOL, "description": "false = 只推理（不执行任何动作；"
                                                  "推理次数由 preview_runs 控制）"},
            "collect": {"type": "array", "items": {"type": "string", "enum": [
                "chunks", "chunks_stream", "frames_input", "frames_after",
                "pose_start", "pose_end", "state", "timing", "prompts",
                "warnings", "contact"]},
                "description": "只回这些字段（省略=默认集合）；contact=抓夹级接触判定"},
            "return_images": {**_S_STR, "description": "inline | refs | none"},
            "chunks": {"type": "array", "items": {"type": "array",
                                                "items": {"type": "number"}}},
            "action_id": {**_S_STR, "description": "已存储的推理动作；mode=execute 时默认作为幂等键"},
            "request_id": {**_S_STR, "description": "显式执行幂等键（优先于 action_id）；同一 id 重试返回原回执；有意重跑请换新 id"},
            "control_dt_s": _S_NUM, "interpolation": _S_INT,
            "interpolation_mode": _S_STR,
            "dry_run": {**_S_BOOL, "description": "只回预览，不动机械臂"},
            "confirm": {**_S_BOOL, "description": "动机械臂的唯一开关"},
            "reason": _S_STR, "actor": _S_STR,
        }),
    },
    {"fn": _core_motion_action, "name": "motion_action",
     "schema": _object_schema({
            "action": {**_S_STR, "description": "home|grippers|stop|pause|cancel|action_status|"
                                                 "gripper_baseline|record_start|record_stop|"
                                                 "record_status|calibrate_gripper_zero|"
                                                 "set_trajectory_targets"},
            "params": _S_ANY, "dry_run": _S_BOOL, "confirm": _S_BOOL, "actor": _S_STR,
        }, required=("action",)),
    },
    {"fn": _core_rap, "name": "rap",
     "schema": _object_schema({
            "op": {**_S_STR, "description": "profiles|describe|status|state|obs|action_status|call|"
                                          "register|unregister|dynamic_tools|refresh"
                                          "（本工具是 RAP 能力的唯一入口；"
                                          "platform_control(domain=\"rap\") 是等价别名，主要给 CLI/HTTP）"},
            "params": _S_ANY, "confirm": _S_BOOL, "dry_run": _S_BOOL,
            "return_mode": {**_S_STR, "enum": ["refs", "none", "inline"],
                            "description": "obs 的返回口径：refs（默认，只回附件引用）| "
                                           "none（去像素）| inline（原生图片块）"},
            "actor": _S_STR,
        }),
    },
    {"fn": _core_cards, "name": "cards",
     "schema": _object_schema({
            "op": {**_S_STR, "description": "list|get|validate|save|delete|dispatch|"
                                            "dispatch_list|dispatch_get|dispatch_execute|dispatch_cancel"},
            "card_id": {**_S_STR, "description": "卡片 id（tc-…）；get/delete/dispatch 需要"},
            "card": {**_S_ANY, "description": "完整卡片对象（validate/save 需要）"},
            "dispatch_id": {**_S_STR, "description": "派发 id（dispatch_* 需要）"},
            "query": {**_S_STR, "description": "list 的检索词"},
            "tags": _S_STR, "card_type": _S_STR, "purpose": _S_STR,
            "limit": {**_S_INT, "description": "list 条数上限（默认 20）"},
            "auto_execute": {**_S_BOOL, "description": "dispatch 时直接起跑（默认 false=等数采员确认）"},
            "operator_id": _S_STR,
            "instructions": {"type": "array", "items": _S_STR},
            "instruction": _S_STR, "task": _S_STR, "detail": _S_STR,
            "confirm": {**_S_BOOL, "description": "dispatch_execute 会真起任务，必须 true"},
            "actor": _S_STR,
        }),
    },
    {"fn": _core_pipeline, "name": "pipeline",
     "schema": _object_schema({
            "steps": {"type": "array", "minItems": 1, "maxItems": 20,
                      "description": "每步使用 {tool, arguments}，也支持 {op, ...旧工具参数}。用 $1.path 引用第一步的输出。",
                      "items": mcp_wire.pipeline_step_schema()},
            "confirm": {**_S_BOOL, "description": "脚本含 motion_run/motion_action 时必须 true（整条一次确认）"},
            "on_error": {**_S_STR, "description": "abort（默认，遇错停）/ continue（继续跑后续步骤）"},
            "stop_on_error": {**_S_BOOL, "description": "已废弃：等价 on_error=abort，保留兼容"},
            "collect_images": {**_S_INT, "description": "最多返回几张图（默认 6，0=不要像素，上限 24）"},
            "include_steps": {**_S_BOOL, "description": "trace 里是否带每步完整 output（默认 true）"},
            "actor": _S_STR,
        }, required=("steps",)),
    },
    {"fn": _core_look, "name": "look",
     "schema": _object_schema({
            "streams": {**_S_STR, "description": "看哪几路（逗号分隔 stream_id）；缺省=全部相机"},
            "what": {**_S_STR, "description": "current（当前一帧，默认）| recent（最近 N 秒按 fps 抽帧）"
                                             "| window（since_ms/until_ms 区间）| minutes（低帧率缩略）"},
            "last_s": {**_S_NUM, "description": "recent/minutes 的回看秒数（默认 10）"},
            "since_ms": {**_S_INT, "description": "window 的起始毫秒（绝对墙钟）"},
            "until_ms": {**_S_INT, "description": "window 的结束毫秒（默认现在）"},
            "fps": {**_S_NUM, "description": "抽帧率（每路每秒几张；recent 缺省 1）"},
            "max_frames": {**_S_INT, "description": "每路最多回几张（默认 12，上限 120）"},
            "return_images": {**_S_STR, "description": "inline（默认）| refs | none"},
            "actor": _S_STR,
        }),
    },
    {"fn": _core_attachment, "name": "attachment",
     "schema": _object_schema({
            "ref": _S_STR, "format": {**_S_STR, "description": "meta|jpeg|json|text|zip"},
            "inline": _S_BOOL, "actor": _S_STR,
        }, required=("ref",)),
    },)


#: Canonical compact wire surface (five names) shared by HTTP /mcp and stdio.
#: This is intentionally *not* the old CORE_TOOL_SPECS list: the latter remains
#: the validated implementation/alias vocabulary for v1 clients.
WIRE_TOOL_NAMES = mcp_wire.WIRE_TOOL_NAMES
WIRE_TOOL_SPECS = tuple(
    {"fn": {"platform": mcp_wire.platform_tool,
            "motion": mcp_wire.motion_tool,
            "look": _core_look,
            "rap": _core_rap,
            "pipeline": _core_pipeline}[spec["name"]],
     "name": spec["name"], "schema": spec["inputSchema"]}
    for spec in mcp_wire.wire_specs()
)
PLATFORM_WIRE_TOOL_SPECS = WIRE_TOOL_SPECS

#: Public name -> JSON Schema (documentation + tests; FastMCP derives its own).
_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {}





# ------------------------------------------------------- legacy 兼容层 -------

#: 旧工具名 → 新内核调用。compat 模式（--compat）注册这些名字，让既有 MCP host
#: 不用改配置就能继续工作；description 里直接给出新调用，便于逐步迁移。
COMPAT_ALIASES = {
    "platform_snapshot": ("platform_read", "sections=all"),
    "platform_schema": ("platform_read", "sections=policy,lock"),
    "platform_lock_status": ("platform_control", "domain=lock, operation=get"),
    "platform_policy_get": ("platform_control", "domain=policy, operation=get"),
    "platform_policy_set": ("platform_control", "domain=policy, operation=set"),
    "platform_lock": ("platform_control", "domain=lock"),
    "platform_state": ("platform_read", "sections=overview"),
    "platform_config": ("platform_read", "sections=settings"),
    "platform_params": ("platform_read", "sections=params"),
    "platform_page_layout": ("platform_read", "sections=layout"),
    "platform_ui_config": ("platform_read", "sections=ui"),
    "platform_plan_draft_get": ("platform_read", "sections=ui"),
    "platform_plan_draft_set": ("platform_write", "path=ui.draft"),
    "platform_ui_prefs_get": ("platform_read", "sections=ui"),
    "platform_ui_prefs_set": ("platform_write", "path=ui.prefs.<key>"),
    "platform_tasks": ("platform_read", "sections=tasks"),
    "platform_settings_get": ("platform_read", "sections=settings"),
    "platform_settings_set": ("platform_write", "path=settings.<key>"),
    "platform_watcher_list": ("platform_read", "sections=registries"),
    "platform_watcher_install": ("（已退役）", "判定预设层已取消；切换方案写 settings.watcher_scheme"),
    "platform_vla_list": ("platform_read", "sections=registries"),
    "platform_vla_probe": ("platform_write", "path=vla.probe"),
    "platform_vla_upsert": ("platform_write", "path=vla.upsert"),
    "platform_vla_delete": ("platform_write", "path=vla.delete"),
    "platform_system0_get": ("platform_read", "sections=registries"),
    "platform_system0_set": ("platform_write", "path=system0.select"),
    "platform_xr_harness_get": ("platform_read", "sections=registries"),
    "platform_xr_harness_set": ("platform_write", "path=xr.set"),
    "platform_xr_harness_probe": ("platform_write", "path=xr.probe"),
    "platform_system0_selftest": ("platform_control", "domain=system0, operation=selftest"),
    "platform_cards_list": ("platform_read", "sections=cards"),
    "platform_card_search": ("platform_read", "sections=cards"),
    "platform_card_resolve": ("platform_read", "sections=cards, keys=cards.<id>"),
    "platform_card_get": ("platform_read", "sections=cards, keys=cards.<id>"),
    "platform_card_validate": ("platform_write", "path=cards.validate"),
    "platform_card_save": ("platform_write", "path=cards.save"),
    "platform_card_delete": ("platform_write", "path=cards.delete"),
    "platform_run_status": ("platform_read", "sections=overview"),
    "platform_run_control": ("platform_control", "domain=run"),
    "platform_run": ("motion_run", "mode=queue"),
    "platform_gripper_zero_calibrate": ("motion_action", "action=calibrate_gripper_zero"),
    "platform_runtime_plan": ("platform_read", "sections=plan"),
    "xr_run_get": ("platform_read", "sections=runtime, task_id=<id>"),
    "xr_run_events": ("platform_read", "sections=events, task_id=<id>"),
    "xr_run_action": ("platform_control", "domain=run, operation=action"),
    "xr_run_watcher": ("platform_control", "domain=run, operation=watcher"),
    "xr_run_correction": ("platform_control", "domain=human, operation=correction"),
    "xr_run_correction_complete": ("platform_control", "domain=human, operation=correction_complete"),
    "xr_run_takeover": ("platform_control", "domain=run, operation=takeover"),
    "xr_run_release": ("platform_control", "domain=run, operation=release"),
    "platform_runtime_overrides": ("platform_read", "sections=runtime"),
    "platform_runtime_override_edit": ("platform_write", "path=runtime.override"),
    "platform_runtime_plan_edit": ("platform_write", "path=plan.replace"),
    "platform_runtime_plan_append": ("platform_write", "path=plan.append"),
    "platform_logs": ("platform_read", "sections=logs"),
    "action_infer": ("motion_run", "mode=infer"),
    "action_execute": ("motion_run", "mode=execute"),
    "action_record": ("platform_read", "sections=overview（或 attachment act:<id>）"),
    "action_log": ("platform_read", "sections=logs"),
    "ui_snapshot": ("platform_read", "sections=all"),
}


def _compat_description(name: str) -> str:
    target, hint = COMPAT_ALIASES.get(name, ("（无）", ""))
    return (f"[legacy] 已由 {target} 取代：{hint}。此别名仅为兼容保留，"
            "新调用请直接用新工具（见 docs/reference/PLATFORM_MCP.md 迁移表）。")


def _make_compat_proxy(name: str, target: str, hint: str):
    """A zero-argument-visible stub that explains where the old tool went.

    MCP hosts call retired names with their historical arguments; accepting
    ``**kwargs`` keeps that from raising a signature error, and the body never
    touches the platform (nothing is silently re-routed under the old name).
    """

    def proxy(kwargs: dict | None = None, extra: dict | None = None):
        received = dict(kwargs or {})
        received.update(extra or {})
        return {
            "ok": False,
            "code": "migrated",
            "error": f"{name} 已迁移到 {target}（{hint}）；请改用新工具名。",
            "hint": f"调用 {target}，参数为 {hint}",
            "received_arguments": sorted(received)[:20],
        }

    return proxy


def _register_compat_tools(mcp: Any, client: "ControlPlaneClient") -> list[str]:
    """Register the historical tool names, all forwarding to the new core."""
    import inspect

    names: list[str] = []
    for name, (target, hint) in COMPAT_ALIASES.items():
        if target.startswith("（"):
            def unavailable(**kwargs):
                return {"ok": False, "code": "deprecated",
                        "error": f"{name} 已退役：{hint}"}

            function = unavailable
        else:
            function = _make_compat_proxy(name, target, hint)
        function.__name__ = name
        function.__qualname__ = name
        try:
            mcp.add_tool(function, name=name, description=_compat_description(name))
        except TypeError:  # pragma: no cover - older FastMCP signature
            mcp.add_tool(function, name=name)
        names.append(name)
    return names



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="XR Cerebellum platform MCP adapter")
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help="platform HTTP(S) base URL (default: CEREBELLUM_URL or localhost:5006)",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=os.environ.get("CEREBELLUM_MCP_TRANSPORT", "stdio"),
        help="MCP transport",
    )
    parser.add_argument("--host", default=os.environ.get("CEREBELLUM_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CEREBELLUM_MCP_PORT", "8010")))
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, dest="timeout_s")
    parser.add_argument("--owner", default=DEFAULT_OWNER)
    parser.add_argument(
        "--actor",
        default=DEFAULT_ACTOR,
        help="policy actor label (default: agent; use operator only for a trusted operator session)",
    )
    parser.add_argument("--lock-token", default=os.environ.get("XR_CONTROL_LOCK", ""))
    parser.add_argument(
        "--ca-file",
        default=os.environ.get("CEREBELLUM_MCP_CA_FILE", ""),
        help="optional CA bundle for the platform HTTPS certificate",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        default=os.environ.get("CEREBELLUM_MCP_INSECURE", "").lower() in {"1", "true", "yes"},
        help="disable HTTPS certificate verification (needed only for the platform's self-signed dev cert)",
    )
    parser.add_argument(
        "--compat",
        action="store_true",
        default=os.environ.get("CEREBELLUM_MCP_COMPAT", "").lower() in {"1", "true", "yes"},
        help="also register the historical 61 tool names (they return a migration hint)",
    )
    parser.add_argument(
        "--no-rap-tools",
        action="store_true",
        default=os.environ.get("CEREBELLUM_MCP_RAP_TOOLS", "").lower() in {"0", "false", "no"},
        help="skip the device-derived rap_<capability> tools (generic rap(op=call) still works)",
    )
    parser.add_argument(
        "--robot-tools",
        action="store_true",
        default=os.environ.get("CEREBELLUM_MCP_ROBOT_TOOLS", "").lower() in {"1", "true", "yes"},
        help="also proxy the opt-in Robot MCP surface (profile-filtered /mcp is authoritative)",
    )
    parser.add_argument("--result-detail", choices=("full", "compact"), default="full",
                        help="model-visible JSON detail; HTTP/RAP results are unchanged")
    parser.add_argument("--receipt-dir", default="",
                        help="private full-receipt archive required by compact results")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = PlatformMcpConfig(
        url=args.url,
        insecure=args.insecure,
        ca_file=args.ca_file,
        timeout_s=args.timeout_s,
        owner=args.owner,
        actor=args.actor,
        lock_token=args.lock_token,
    )
    client = config.client()
    server = build_mcp(
        client,
        http_host=args.host,
        http_port=args.port,
        compat=bool(args.compat),
        rap_tools=not bool(args.no_rap_tools),
        robot_tools=bool(args.robot_tools),
        result_detail=args.result_detail,
        receipt_dir=args.receipt_dir,
    )
    server.run(transport=args.transport)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised by MCP hosts
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
