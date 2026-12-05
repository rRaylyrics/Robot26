"""Cerebellum -> Brain mail protocol.

Async, non-interrupting messages from the cerebellum (VLA loop + watcher) back to
the deliberative brain layer. The brain learns a task ended / erred without polling
and without the cerebellum blocking on a reply — "mail", not a synchronous call.

The watcher sends a `task_result` mail on EVERY terminal condition — a reached
verdict (complete / error) OR budget-exhaustion (incomplete). That also stops the
VLA loop early (the remaining cycle budget is NOT spent). The report is a fast
text-only summarization (long-term + recent mid + recent judges), so the mail always
carries a clean execution report whether the task succeeded, failed, or timed out.

Transport is pluggable and STUBBED by default:
  - every mail is appended to an outbox spool (jsonl) -> always observable, and the
    de-facto channel until the brain has an inbox;
  - if `brain_url` is set, the mail is also POSTed there (the real transport). Until
    then the spool IS the channel. Send failures never raise (mail must not crash the
    cerebellum); they are reported in the returned status.

Real-email semantics: every mail has a unique `message_id` + `date` (stamped by
Mailer.send). The brain's REQUEST mail has its own message_id; the cerebellum's
RESULT mail is a REPLY — its `in_reply_to` = the request's message_id — so the brain
matches "this result replies to my request #X" exactly like a mail client threading
a reply. The cerebellum's `--task-id` IS the request's message_id (the thing it
replies to); auto-generated for standalone runs.

Envelope (one JSON object per line in the spool / one per POST body):
  {
    "message_id":  "<this mail's id>",         # stamped by Mailer.send
    "in_reply_to": "<request mail's id>",       # = --task-id; threads the reply
    "from":        "cerebellum:<instance>",     # who ran it
    "to":          "brain:<agent_id>",          # who issued the task (echoed)
    "subject":     "Re: task: <instruction>",
    "date":        "<iso8601>",                 # stamped by Mailer.send
    "ts_unix_ms":  ...,                         # stamped by Mailer.send
    "event":       "task_result",               # (future: "progress", "anomaly")
    "instruction": "<the task instruction>",
    "verdict":     "complete" | "error" | "incomplete",
    "success":     true | false,                # = (verdict == "complete")
    "report":      "<final text summary>",      # the always-triggered final report
    "reason":      "<short reason>",
    "elapsed_s":   12.3,
    "stopped_by":  "watcher" | "budget"
  }
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path


MAIL_PROTOCOL = "xr-mail"
MAIL_PROTOCOL_VERSION = 1

# 注意力分级（与 XR-Agent mail.ts 同一份三级语义，两侧各自只能落 1/2/3）：
#   1 = 重要——必须唤醒大脑思考反馈；2 = 留意——可思考不强制操作；
#   3 = 常态——阶段汇报的缺省注意力档。收件端可对归属执行会话的
#       progress/告警实施持续监督唤醒，不需篡改邮件优先级。
MAIL_LEVEL_WAKE = 1
MAIL_LEVEL_THINK = 2
MAIL_LEVEL_CONTEXT = 3


def _normalize_cc(value) -> list:
    """规范化抄送列表：[{"name","address"}, ...]。

    宽容输入：dict 单封当单元素列表；str 条目视为 address（name 缺省同地址）。
    无 address 的条目整条丢弃——抄送地址是传输锚点，缺了无处可投。"""
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, str):
            addr = item.strip()
            if addr:
                out.append({"name": addr, "address": addr})
            continue
        if not isinstance(item, dict):
            continue
        addr = str(item.get("address") or "").strip()
        if not addr:
            continue
        name = str(item.get("name") or "").strip() or addr
        out.append({"name": name, "address": addr})
    return out


def normalize_envelope(mail: dict) -> dict:
    """Return the stable v1 envelope while preserving event-specific fields.

    The protocol is intentionally additive: old consumers can keep reading
    ``event``, ``in_reply_to`` and the existing payload fields, while newer UI and
    agents get a deterministic thread/correlation key.  This function does not
    validate event-specific payloads; each endpoint/producer owns that schema.
    """
    if not isinstance(mail, dict):
        raise TypeError("mail must be a JSON object")
    out = dict(mail)
    message_id = out.get("message_id")
    if not isinstance(message_id, str) or not message_id.strip():
        message_id = f"<{uuid.uuid4().hex}@cerebellum>"
    else:
        message_id = message_id.strip()
    out["message_id"] = message_id

    reply = out.get("in_reply_to")
    if not isinstance(reply, str) or not reply.strip():
        reply = None
    else:
        reply = reply.strip()
        out["in_reply_to"] = reply
    thread = out.get("thread_id")
    if not isinstance(thread, str) or not thread.strip():
        candidate = reply or out.get("task_id") or message_id
        thread = candidate if isinstance(candidate, str) else message_id
    out["thread_id"] = thread.strip()

    correlation = out.get("correlation_id")
    if not isinstance(correlation, str) or not correlation.strip():
        correlation = out.get("task_id") or reply or thread
    if correlation not in (None, ""):
        out["correlation_id"] = str(correlation).strip()

    out["protocol"] = MAIL_PROTOCOL
    out["protocol_version"] = MAIL_PROTOCOL_VERSION
    event = out.get("event")
    out["event"] = str(event).strip() if event not in (None, "") else "message"
    if "from" not in out:
        out["from"] = "cerebellum:platform"
    if "to" not in out:
        out["to"] = ""
    if "subject" not in out:
        out["subject"] = f"XR mail: {out['event']}"
    # 规范扩展（v1 加法）：发件人昵称+通讯地址、抄送列表、显式等级。
    # from/to 保持原字符串形状，老接收方零感知；新键老收件箱原样透传存档。
    for key in ("from_name", "from_addr", "to_name", "to_addr"):
        if key in out:
            value = str(out.get(key) or "").strip()
            if value:
                out[key] = value
            else:
                out.pop(key, None)
    cc = _normalize_cc(out.get("cc"))
    if cc:
        out["cc"] = cc
    else:
        out.pop("cc", None)
    level = out.get("level")
    if isinstance(level, bool) or level not in (1, 2, 3):
        # 非法等级不下发（XR-Agent 对未知 level 整封拒收）——静默掉落键，
        # 收件方按事件类型推导缺省等级。
        out.pop("level", None)
    else:
        out["level"] = int(level)

    ts = out.get("ts_unix_ms")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        ts = int(time.time() * 1000)
    out["ts_unix_ms"] = int(ts)
    if not isinstance(out.get("date"), str) or not out["date"].strip():
        out["date"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return out


def post_envelope(url: str, mail: dict, timeout_s: float = 4.0) -> str:
    """One JSON POST of a stamped envelope (carries the X-XR-Mail-Protocol header).

    Raises on transport failure; callers decide their own retry/degradation.
    Module-level so the RetryQueue can re-POST without re-spooling (the outbox
    line was already written by the original send).
    """
    req = urllib.request.Request(
        url,
        data=json.dumps(mail).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-XR-Mail-Protocol": f"{MAIL_PROTOCOL}/{MAIL_PROTOCOL_VERSION}",
        },
    )
    urllib.request.urlopen(req, timeout=timeout_s).read()
    return "sent"


class RetryQueue:
    """Durable outbox retry queue (mail node P0): pending dir + backoff worker.

    A failed primary-recipient POST is enqueued as one JSON file under
    ``<root>/pending`` (atomic tmp + replace) — a restarted process resumes
    retrying from disk. The worker thread re-POSTs when ``next_at`` is due;
    each failure bumps ``attempts`` and pushes ``next_at`` by
    ``base_delay_s * 2**attempts``. After ``max_attempts`` the entry moves to
    ``<root>/dead`` (audit-visible, never silently dropped). Retry supplements
    the spool: the outbox jsonl remains the always-on observable channel.

    Only the primary recipient channel enqueues; cc stays best-effort by
    design. The worker never raises: poster errors only advance the backoff.
    """

    def __init__(self, root, poster, base_delay_s=2.0, max_attempts=5,
                 interval_s=1.0):
        self.root = Path(root)
        (self.root / "pending").mkdir(parents=True, exist_ok=True)
        (self.root / "dead").mkdir(parents=True, exist_ok=True)
        (self.root / "tmp").mkdir(parents=True, exist_ok=True)
        self._poster = poster
        self.base_delay_s = float(base_delay_s)
        self.max_attempts = int(max_attempts)
        self.interval_s = float(interval_s)
        self._stop = threading.Event()
        self._thread = None

    def enqueue(self, url, mail) -> str:
        """Durably queue one failed delivery; returns the pending file name."""
        entry = {"url": url, "mail": mail, "attempts": 0,
                 "next_at": time.time() + self.base_delay_s}
        name = f"{int(time.time() * 1000):013d}_{os.getpid():x}_" \
               f"{uuid.uuid4().hex[:10]}.json"
        tmp = self.root / "tmp" / name
        tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.root / "pending" / name)
        return name

    def pending_count(self) -> int:
        return len(list((self.root / "pending").glob("*.json")))

    def dead_count(self) -> int:
        return len(list((self.root / "dead").glob("*.json")))

    def tick(self):
        """One retry pass over due entries (also callable directly in tests)."""
        now = time.time()
        for path in sorted((self.root / "pending").glob("*.json")):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if float(entry.get("next_at") or 0) > now:
                continue
            try:
                self._poster(entry["url"], entry["mail"])
            except Exception:
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                if entry["attempts"] >= self.max_attempts:
                    os.replace(path, self.root / "dead" / path.name)
                    continue
                entry["next_at"] = now + self.base_delay_s * (2 ** (entry["attempts"] - 1))
                tmp = self.root / "tmp" / path.name
                tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)
                continue
            path.unlink()

    def start(self):
        if self._thread is not None:
            return
        def _loop():
            while not self._stop.wait(self.interval_s):
                self.tick()
        self._thread = threading.Thread(target=_loop, daemon=True,
                                        name="xr-mail-retry")
        self._thread.start()

    def stop(self, timeout_s=5.0):
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=timeout_s)


class Mailer:
    """Spool-always, POST-optional mailer. Never raises on send.

    Each sent mail is stamped with a unique `message_id` and a `date` (real-email
    semantics), so a result mail can reply to a request mail via `in_reply_to`.

    抄送（cc）扇出（2026-09 Monitor 方案）：信封可带 ``cc`` 列表。地址等于
    本机邮箱地址（self_addr，或哨兵地址 ``"self"``）的条目落自留信箱文件
    （self_inbox——watcher 等本机消费者按「最新邮件」读上下文，不过网络）；
    其余地址各发一次 best-effort POST。抄送失败只记不进主状态，永不抛出。"""

    #: 抄送自留哨兵地址：配置缺真实 URL 时，发件方用它指代「抄送我自己」。
    SELF_ADDRESS = "self"

    def __init__(self, outbox: str = "/tmp/cerebellum_mail.jsonl",
                 brain_url: str | None = None, timeout_s: float = 4.0,
                 self_inbox: str | None = None, self_addr: str | None = None,
                 retry: RetryQueue | None = None):
        self.outbox = Path(outbox)
        self.brain_url = (brain_url or "").strip() or None
        self.timeout_s = float(timeout_s)
        self.self_inbox = Path(self_inbox) if self_inbox else None
        self.self_addr = (self_addr or "").strip() or None
        # Optional durable retry for the primary channel (server-hosted mail
        # node); short-lived senders (watcher/run child processes) keep the
        # one-shot best-effort behavior by leaving this None.
        self.retry = retry

    def _post(self, url: str, mail: dict) -> str:
        return post_envelope(url, mail, self.timeout_s)

    def _append_self_inbox(self, mail: dict) -> str:
        if self.self_inbox is None:
            return "no_self_inbox"
        try:
            # Watcher reads a bounded text tail (256 KiB). Copying encoded
            # Monitor pixels here could make even ONE record unreadable. The
            # complete envelope remains in outbox and on all network channels.
            evidence = mail.get("image_evidence")
            if isinstance(evidence, dict) and evidence.get("source") == "monitor_observation":
                mail = {**mail, "attachments": [
                    {key: value for key, value in attachment.items() if key != "data"}
                    for attachment in mail.get("attachments") or [] if isinstance(attachment, dict)],
                    "attachment_storage": {"mode": "metadata_only", "full_envelope": "outbox",
                                           "message_id": mail.get("message_id")}}
            self.self_inbox.parent.mkdir(parents=True, exist_ok=True)
            with self.self_inbox.open("a", encoding="utf-8") as f:
                f.write(json.dumps(mail, ensure_ascii=False) + "\n")
            return "filed"
        except Exception as exc:
            return f"inbox_failed: {type(exc).__name__}: {exc}"

    def send(self, mail: dict) -> dict:
        """Deliver one mail. Returns {'status', 'cc_status', 'mail': <sent>}.

        Stamps the v1 protocol envelope.  An explicit message_id/date/timestamp is
        retained so a caller can safely retry an idempotent message; ordinary
        producers omit them and receive fresh values.  cc_status 逐抄送地址记账
        （无抄送 = 空列表），主 status 语义照旧只看主收件通道。"""
        mail = normalize_envelope(mail)
        status = "spooled"
        retry_queued = False
        # 1) always spool (observable; the stub channel when no brain_url)
        try:
            self.outbox.parent.mkdir(parents=True, exist_ok=True)
            with self.outbox.open("a", encoding="utf-8") as f:
                f.write(json.dumps(mail, ensure_ascii=False) + "\n")
        except Exception as exc:
            status = f"spool_failed: {type(exc).__name__}: {exc}"

        # 2) real transport: POST when a brain inbox URL is configured
        if self.brain_url and not status.startswith("spool_failed"):
            try:
                self._post(self.brain_url, mail)
                status = "sent"
            except Exception as exc:
                status = f"send_failed: {type(exc).__name__}: {exc}"
                # 主收件通道失败 → 持久重试队列（cc 保持 best-effort 不入队）。
                # status 语义不变，重试事实以 retry_queued 键加法外露。
                if self.retry is not None:
                    try:
                        self.retry.enqueue(self.brain_url, mail)
                        retry_queued = True
                    except Exception:
                        # 队列落盘失败（存储故障）：只少一次重试机会，send 仍不抛。
                        retry_queued = False
        # 3) 抄送扇出：本机地址 → 自留信箱文件；其他地址 → best-effort POST。
        cc_status = []
        for entry in mail.get("cc") or []:
            addr = str(entry.get("address") or "").strip()
            name = str(entry.get("name") or addr)
            if not addr:
                continue
            if addr == self.SELF_ADDRESS or (self.self_addr and addr == self.self_addr):
                cc_status.append({"name": name, "address": addr,
                                  "status": self._append_self_inbox(mail)})
                continue
            # 其余地址 = 外部模块收件口：best-effort POST（本迭代平台收件口只
            # 白名单已知事件，跨模块 POST 的接收放宽留给事件白名单扩展）。
            try:
                cc_status.append({"name": name, "address": addr,
                                  "status": self._post(addr, mail)})
            except Exception as exc:
                cc_status.append({"name": name, "address": addr,
                                  "status": f"send_failed: {type(exc).__name__}: {exc}"})
        result = {"status": status, "cc_status": cc_status, "mail": mail}
        if self.retry is not None:
            result["retry_queued"] = retry_queued
        return result
