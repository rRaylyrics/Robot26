"""Durable receiving mailbox for the cerebellum mail node (P0).

Maildir-shaped store: one envelope per JSON file under ``new/`` (received, not
yet consumed by the host) and ``cur/`` (consumed); ``tmp/`` holds in-flight
writes so a crash never leaves a half-written envelope in a visible folder.
Delivery is atomic (write tmp + ``os.replace``) and never raises for envelope
content reasons — validation is the caller's job; this module only persists.

Layout mirrors the sender side's spool-always discipline: the durable copy is
the first hop, business dispatch (long-memory bridge, future whitelist events)
reads ``list('new')`` and moves entries to ``cur`` after applying them.

Design reference only (no code copied): stalwart maildir/write-dispatch ideas
and Python stdlib ``mailbox.Maildir`` two-folder new/cur semantics.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

FOLDERS = ("new", "cur")

_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _entry_name(envelope: dict) -> str:
    """Sortable, collision-free file name: <ts_ms>_<seq>_<id-hash>.json."""
    ts = envelope.get("ts_unix_ms")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        ts = int(time.time() * 1000)
    digest = hashlib.sha1(
        str(envelope.get("message_id") or "").encode("utf-8", "surrogatepass")
    ).hexdigest()[:10]
    return f"{int(ts):013d}_{os.getpid():x}_{digest}.json"


class Mailbox:
    """Durable per-node receiving mailbox with new/cur folders."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        for folder in (*FOLDERS, "tmp"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)

    def deliver(self, envelope: dict) -> str:
        """Atomically persist one envelope into ``new/``; returns the file name."""
        name = _entry_name(envelope)
        if not _SAFE_NAME.match(name.rsplit(".json", 1)[0]):
            raise ValueError(f"unsafe mailbox entry name: {name!r}")
        tmp = self.root / "tmp" / name
        tmp.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.root / "new" / name)
        return name

    def _read_folder(self, folder: str) -> list:
        if folder not in FOLDERS:
            raise ValueError(f"unknown mailbox folder: {folder!r}")
        out = []
        for path in sorted((self.root / folder).glob("*.json")):
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                # A torn/corrupt entry must not blind the audit view: skip it,
                # the sender's spool remains the authoritative copy.
                continue
        return out

    def list(self, folder: str = "new") -> list:
        """All envelopes in one folder, in delivery (file-name) order."""
        return self._read_folder(folder)

    def mark_cur(self, name: str) -> bool:
        """Move one entry from ``new`` to ``cur`` (host consumed it)."""
        base = name.rsplit("/", 1)[-1]
        if not (base.endswith(".json") and _SAFE_NAME.match(base[:-5])):
            return False
        src = self.root / "new" / base
        if not src.exists():
            return False
        os.replace(src, self.root / "cur" / base)
        return True

    def fetch(self, thread_id=None, correlation_id=None) -> list:
        """Audit query across both folders, filtered by thread/correlation."""
        out = []
        for folder in FOLDERS:
            for env in self._read_folder(folder):
                if thread_id is not None and env.get("thread_id") != thread_id:
                    continue
                if correlation_id is not None and env.get("correlation_id") != correlation_id:
                    continue
                out.append(env)
        return out
