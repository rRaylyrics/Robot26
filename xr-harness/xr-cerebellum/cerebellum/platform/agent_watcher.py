#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run-scoped capabilities for the asynchronous Agent watcher.

The platform never starts a built-in judge for ``watcher_scheme="agent"``.
Instead ``/run`` issues one opaque credential bound to that run.  Only the
SHA-256 digest is persisted (mode 0600); the plaintext is returned exactly once
in the run receipt.  This module is deliberately dependency-free so the
admission path, the control plane and tests share one verification rule.

Scopes are narrow by construction:
  * ``observe`` — read-only run_context/look; no credential is required because
    the existing read surface is already available to any caller with read
    permission.
  * ``judge`` — submit ongoing/complete/error/mistake through the run's
    RuntimeCoordinator.  This is the only write the credential grants.

No token ever enters RuntimeCoordinator events, run.json, snapshots, history or
logs.  Revocation deletes the on-disk digest; an ended run therefore cannot be
judged with a late credential even if the token leaked.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Iterable

__all__ = [
    "CREDENTIAL_FILENAME",
    "SCOPE_OBSERVE",
    "SCOPE_JUDGE",
    "issue",
    "verify",
    "revoke",
    "summary",
]

CREDENTIAL_FILENAME = "agent-watcher.json"
SCOPE_OBSERVE = "observe"
SCOPE_JUDGE = "judge"
_DEFAULT_SCOPES = (SCOPE_OBSERVE, SCOPE_JUDGE)


def _digest(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _read(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def issue(path: str, *, task_id: str, scopes: Iterable[str] = _DEFAULT_SCOPES,
          issued_by: str = "") -> dict[str, Any]:
    """Create a fresh credential file and return the one-time public receipt.

    The returned ``credential`` is the only time the plaintext exists outside
    the caller's memory.  Calling this again for the same run rotates the
    credential (the previous token stops working) and is intentionally not
    exposed by a public MCP operation.
    """
    task_id = str(task_id or "").strip()
    if not task_id:
        raise ValueError("task_id is required")
    normalized = []
    for scope in scopes or ():
        scope = str(scope or "").strip().lower()
        if scope and scope not in normalized:
            normalized.append(scope)
    if SCOPE_JUDGE not in normalized and SCOPE_OBSERVE not in normalized:
        raise ValueError("at least one watcher scope is required")
    token = secrets.token_urlsafe(32)
    record = {
        "version": 1,
        "run_id": task_id,
        "token_sha256": _digest(token),
        "scopes": normalized,
        "issued_at": time.time(),
        "issued_by": str(issued_by or ""),
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    temp = f"{path}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(temp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass
    return {
        "mode": "agent",
        "credential": token,
        "credential_type": "run_scoped_bearer",
        "run_id": task_id,
        "scopes": normalized,
        "issued_at": record["issued_at"],
        "header_or_payload": "watcher_token",
        "note": ("仅本回执返回一次凭据；只存摘要，不进快照/事件/日志。"
                 "run 结束或再次签发后旧凭据立即失效。"),
    }


def verify(path: str, token: str, *, task_id: str,
           scope: str = SCOPE_JUDGE) -> dict[str, Any] | None:
    """Return the credential record when token, run and scope all match."""
    token = str(token or "").strip()
    if not token:
        return None
    record = _read(path)
    if not record:
        return None
    if str(record.get("run_id") or "") != str(task_id or ""):
        return None
    if str(scope or "").strip().lower() not in (record.get("scopes") or ()):
        return None
    expected = str(record.get("token_sha256") or "")
    if not expected or not hmac.compare_digest(expected, _digest(token)):
        return None
    return record


def revoke(path: str) -> bool:
    """Delete the credential digest; idempotent."""
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def summary(path: str) -> dict[str, Any] | None:
    """Non-secret metadata for diagnostics (never the token or its digest)."""
    record = _read(path)
    if not record:
        return None
    return {
        "run_id": record.get("run_id"),
        "scopes": list(record.get("scopes") or ()),
        "issued_at": record.get("issued_at"),
        "issued_by": record.get("issued_by") or "",
    }
