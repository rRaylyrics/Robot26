#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""邮件订阅注册表 + 主动推送（平台 → 任意 Agent Harness）。

为什么单独成模块：平台的邮件主通道是「一次一个 brain_url」的 best-effort POST；
一个没有邮件系统的 Agent Harness 想主动收到结果通知，需要的是持久订阅
（URL + 事件过滤 + 可选密钥），而不是每次发车都临时给地址。

设计取舍（与 mail.py 的分工）：
* outbox JSONL 永远是唯一事实源（durable、可按游标拉取）——订阅失败不丢数据；
* 订阅是加法通道：POST 成功即 delivered，失败进 RetryQueue（指数退避、死信留档）；
* 每个订阅带 events 过滤（如 ["task_result"]，空=全部）与 secret
  （作为 X-Cerebellum-Signature 头发送，便于接收方校验来源）；
* 注册表落 <data_root>/mail_subscribers.json，平台重启后仍在。

依赖纪律：stdlib + 同级 json_store / data_root / mail / mail_stream；不 import server。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.request
import uuid

import data_sources.json_store as json_store
import mail_stream
from data_sources.data_root import data_path

__all__ = [
    "SUBSCRIBERS_PATH",
    "list_subscribers",
    "add_subscriber",
    "remove_subscriber",
    "set_enabled",
    "dispatch",
    "start_relay",
    "relay_status",
]

#: 订阅注册表（持久卷）。
SUBSCRIBERS_PATH = data_path("mail_subscribers.json")

#: 单次 POST 超时（不得拖住发件/中继线程）。
POST_TIMEOUT_S = 4.0

#: 事件重试队列根（与主通道 retry 分开，避免串账）。
RETRY_ROOT = data_path("mail_subscriber_retry")

_LOCK = threading.RLock()
_RELAY: dict = {"thread": None, "stop": None, "cursor": 0, "delivered": 0,
                "failed": 0, "last_error": None, "started_at": None}


def _document() -> dict:
    raw = json_store.read_dict(SUBSCRIBERS_PATH) or {}
    items = raw.get("subscribers")
    return {"schema_version": 1,
            "subscribers": [item for item in items if isinstance(item, dict)]
            if isinstance(items, list) else []}


def _save(document: dict) -> None:
    import os

    document = dict(document or {})
    document["schema_version"] = 1
    document["updated_at_unix_ms"] = int(time.time() * 1000)
    directory = os.path.dirname(SUBSCRIBERS_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    json_store.write_json(SUBSCRIBERS_PATH, document, fsync=True)


def _public(item: dict) -> dict:
    """Never echo the secret back."""
    out = {key: value for key, value in item.items() if key != "secret"}
    out["secret_set"] = bool(item.get("secret"))
    return out


def list_subscribers() -> list:
    with _LOCK:
        return [_public(item) for item in _document()["subscribers"]]


def add_subscriber(*, url: str, name: str = "", events=None,
                   secret: str = "", enabled: bool = True) -> dict:
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("subscriber url 必须是 http(s):// 地址")
    entry = {
        "id": "sub-" + uuid.uuid4().hex[:12],
        "name": str(name or "").strip() or url,
        "url": url,
        "events": [str(item) for item in (events or []) if str(item).strip()],
        "secret": str(secret or ""),
        "enabled": bool(enabled),
        "created_at_unix_ms": int(time.time() * 1000),
        "delivered": 0,
        "failed": 0,
        "last_error": None,
        "last_delivery_unix_ms": None,
    }
    with _LOCK:
        document = _document()
        # 同一 URL 重复注册 = 更新（幂等），避免同一 Harness 收到多份。
        existing = next((item for item in document["subscribers"]
                         if item.get("url") == url), None)
        if existing is not None:
            for key in ("name", "events", "secret", "enabled"):
                existing[key] = entry[key]
            _save(document)
            return _public(existing)
        document["subscribers"].append(entry)
        _save(document)
    return _public(entry)


def remove_subscriber(identifier: str) -> bool:
    target = str(identifier or "").strip()
    with _LOCK:
        document = _document()
        kept = [item for item in document["subscribers"]
                if target not in {item.get("id"), item.get("url")}]
        if len(kept) == len(document["subscribers"]):
            return False
        document["subscribers"] = kept
        _save(document)
        return True


def set_enabled(identifier: str, enabled: bool) -> bool:
    target = str(identifier or "").strip()
    with _LOCK:
        document = _document()
        for item in document["subscribers"]:
            if target in {item.get("id"), item.get("url")}:
                item["enabled"] = bool(enabled)
                _save(document)
                return True
    return False


def _matches(entry: dict, mail: dict) -> bool:
    events = entry.get("events") or []
    if not events:
        return True
    event = str(mail.get("event") or "")
    kind = str(mail.get("kind") or "")
    return event in events or kind in events


def _post(entry: dict, mail: dict) -> None:
    payload = json.dumps(mail, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "User-Agent": "xr-cerebellum-mail-relay/1",
               "X-Cerebellum-Event": str(mail.get("event") or ""),
               "X-Cerebellum-Task": str(mail.get("task_id") or "")}
    secret = str(entry.get("secret") or "")
    if secret:
        digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        headers["X-Cerebellum-Signature"] = "sha256=" + digest
    request = urllib.request.Request(entry["url"], data=payload, method="POST",
                                     headers=headers)
    with urllib.request.urlopen(request, timeout=POST_TIMEOUT_S) as response:
        response.read(16)


def _retry_queue():
    from mail import RetryQueue

    return RetryQueue(RETRY_ROOT, poster=lambda url, mail: _post_by_url(url, mail))


def _post_by_url(url: str, mail: dict) -> None:
    _post({"url": url, "secret": ""}, mail)


def dispatch(mail: dict, *, retry=None) -> dict:
    """Fan one mail out to every enabled subscriber; never raises.

    失败进 RetryQueue（有界重试、死信留档），outbox 本身仍是事实源，
    所以推送失败永远不会导致消息丢失。
    """
    if not isinstance(mail, dict):
        return {"sent": 0, "failed": 0, "targets": []}
    with _LOCK:
        entries = [dict(item) for item in _document()["subscribers"]
                   if item.get("enabled", True)]
    if not entries:
        return {"sent": 0, "failed": 0, "targets": []}
    sent = failed = 0
    targets = []
    for entry in entries:
        if not _matches(entry, mail):
            continue
        try:
            _post(entry, mail)
            sent += 1
            targets.append({"id": entry["id"], "status": "sent"})
            _bump(entry["id"], ok=True)
        except Exception as exc:  # noqa: BLE001 - relay must stay alive
            failed += 1
            targets.append({"id": entry["id"], "status": "failed",
                            "error": f"{type(exc).__name__}: {exc}"})
            _bump(entry["id"], ok=False, error=f"{type(exc).__name__}: {exc}")
            if retry is not None:
                try:
                    retry.enqueue(entry["url"], mail)
                except Exception:  # noqa: BLE001 - spool 不可写时只少一次重试
                    pass
    return {"sent": sent, "failed": failed, "targets": targets}


def _bump(subscriber_id: str, *, ok: bool, error: str = "") -> None:
    with _LOCK:
        document = _document()
        for item in document["subscribers"]:
            if item.get("id") != subscriber_id:
                continue
            if ok:
                item["delivered"] = int(item.get("delivered") or 0) + 1
                item["last_delivery_unix_ms"] = int(time.time() * 1000)
            else:
                item["failed"] = int(item.get("failed") or 0) + 1
                item["last_error"] = error[:300]
        try:
            _save(document)
        except Exception:  # noqa: BLE001 - 计数失败不影响投递
            pass


def start_relay(*, outbox_path: str, interval_s: float = 1.0) -> dict:
    """Start the background relay that tails the outbox and pushes to subscribers.

    Idempotent; the cursor starts at the current end（订阅只对启动后产生的事件生效，
    历史消息用游标拉取接口补读，避免重启后重复推送）。
    """
    with _LOCK:
        if _RELAY["thread"] is not None:
            return relay_status()
        stop = threading.Event()

        def loop():
            reader = mail_stream.RelayCursor(outbox_path)
            cursor = reader.cursor
            _RELAY["cursor"] = cursor
            queue = None
            pending = None
            while not stop.wait(interval_s):
                try:
                    result = pending if pending is not None else reader.poll()
                    pending = result
                    if result.get("reset"):
                        cursor = 0
                    queue = queue or _retry_queue()
                    for row in result.get("rows") or []:
                        mail = row.get("mail") or {}
                        outcome = dispatch(mail, retry=queue)
                        _RELAY["delivered"] += int(outcome.get("sent") or 0)
                        _RELAY["failed"] += int(outcome.get("failed") or 0)
                    cursor = int(result["cursor"])
                    _RELAY["cursor"] = cursor
                    pending = None
                    if queue is not None:
                        try:
                            queue.tick()
                        except Exception:  # noqa: BLE001
                            pass
                except Exception as exc:  # noqa: BLE001 - relay never dies
                    _RELAY["last_error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=loop, name="mail-subscriber-relay", daemon=True)
        _RELAY.update(thread=thread, stop=stop, started_at=int(time.time() * 1000))
        thread.start()
    return relay_status()


def relay_status() -> dict:
    with _LOCK:
        return {
            "running": bool(_RELAY["thread"] and _RELAY["thread"].is_alive()),
            "cursor": _RELAY["cursor"],
            "delivered": _RELAY["delivered"],
            "failed": _RELAY["failed"],
            "last_error": _RELAY["last_error"],
            "started_at_unix_ms": _RELAY["started_at"],
            "subscribers": list_subscribers(),
            "path": SUBSCRIBERS_PATH,
        }
