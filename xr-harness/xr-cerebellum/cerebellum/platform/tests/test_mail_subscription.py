"""邮件订阅：游标长轮询（pull）+ webhook 推送（push）的契约测试。

两条通路的定位：
* pull  —— 没有邮件系统的 Harness：保存 cursor，带 since 回来；wait_s 长轮询。
* push  —— 能收 HTTP 的 Harness：注册 URL，平台把新邮件 fan-out 过去（带 HMAC 签名）。
两者都是**加法**通道：outbox JSONL 仍是唯一事实源，推送失败不丢消息。
"""
from __future__ import annotations

import json
import pathlib
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import mail_stream  # noqa: E402
import mail_subscribers  # noqa: E402


def _append(path, **fields):
    record = {"message_id": f"<{time.time_ns()}@test>", "from": "cerebellum:cerebellum",
              "to": "agent:test", "ts_unix_ms": int(time.time() * 1000), **fields}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


@pytest.fixture()
def outbox(tmp_path):
    path = tmp_path / "outbox.jsonl"
    path.write_text("", encoding="utf-8")
    return str(path)


def test_cursor_reads_only_new_rows(outbox):
    _append(outbox, event="task_start", subject="one")
    _append(outbox, event="task_result", subject="two")
    cursor = mail_stream.outbox_cursor(outbox)
    assert cursor == 2
    assert mail_stream.tail_rows(outbox, since=cursor, wait_s=0)["rows"] == []
    _append(outbox, event="progress", subject="three")
    window = mail_stream.tail_rows(outbox, since=cursor, wait_s=0)
    assert len(window["rows"]) == 1
    assert window["rows"][0]["mail"]["subject"] == "three"
    assert window["rows"][0]["cursor"] == 2
    assert window["cursor"] == 3


def test_long_poll_returns_as_soon_as_a_mail_arrives(outbox):
    cursor = mail_stream.outbox_cursor(outbox)
    threading.Timer(0.4, lambda: _append(outbox, event="task_result", subject="late")).start()
    started = time.monotonic()
    window = mail_stream.tail_rows(outbox, since=cursor, wait_s=5)
    elapsed = time.monotonic() - started
    assert len(window["rows"]) == 1
    assert elapsed < 3, f"有新件应立即返回，不该等满 5s（实际 {elapsed:.2f}s）"


def test_long_poll_times_out_without_new_mail(outbox):
    started = time.monotonic()
    window = mail_stream.tail_rows(outbox, since=0, wait_s=0.5)
    elapsed = time.monotonic() - started
    assert window["rows"] == []
    assert 0.4 <= elapsed < 3


def test_generation_change_resets_stale_cursor(outbox):
    _append(outbox, event="task_result")
    stale = 5  # 假装客户端拿着一个超过现有行数的游标（文件被重建）
    window = mail_stream.tail_rows(outbox, since=stale, wait_s=0)
    assert window["reset"] is True
    assert window["cursor"] == 1
    assert len(window["rows"]) == 1


class _Hook(BaseHTTPRequestHandler):
    received: list = []
    headers_seen: list = []

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        type(self).received.append(json.loads(body.decode("utf-8")))
        type(self).headers_seen.append(dict(self.headers))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # noqa: D401 - silence
        return


@pytest.fixture()
def hook(monkeypatch, tmp_path):
    _Hook.received = []
    _Hook.headers_seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Hook)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(mail_subscribers, "SUBSCRIBERS_PATH",
                        str(tmp_path / "subscribers.json"))
    monkeypatch.setattr(mail_subscribers, "RETRY_ROOT", str(tmp_path / "retry"))
    yield f"http://127.0.0.1:{server.server_address[1]}/hook"
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


def test_subscriber_registry_is_durable_and_masks_secret(hook, tmp_path):
    entry = mail_subscribers.add_subscriber(url=hook, name="harness",
                                            events=["task_result"], secret="s3cret")
    assert entry["secret_set"] is True and "secret" not in entry
    stored = json.loads((tmp_path / "subscribers.json").read_text())
    assert stored["subscribers"][0]["url"] == hook
    # 同一 URL 再注册 = 更新，不产生第二条
    again = mail_subscribers.add_subscriber(url=hook, name="renamed")
    assert again["id"] == entry["id"]
    assert len(mail_subscribers.list_subscribers()) == 1


def test_dispatch_pushes_matching_events_with_signature(hook):
    mail_subscribers.add_subscriber(url=hook, events=["task_result"], secret="s3cret")
    outcome = mail_subscribers.dispatch({"event": "task_result", "subject": "done"})
    assert outcome["sent"] == 1 and outcome["failed"] == 0
    assert _Hook.received[0]["subject"] == "done"
    signature = _Hook.headers_seen[0].get("X-Cerebellum-Signature", "")
    assert signature.startswith("sha256=")
    # 不匹配的事件不推送
    assert mail_subscribers.dispatch({"event": "progress"})["sent"] == 0


def test_dispatch_failure_never_raises(hook, tmp_path):
    mail_subscribers.add_subscriber(url="http://127.0.0.1:9/dead")
    outcome = mail_subscribers.dispatch({"event": "task_result"})
    assert outcome["failed"] == 1
    assert outcome["targets"][0]["status"] == "failed"


def test_remove_and_disable(hook):
    entry = mail_subscribers.add_subscriber(url=hook)
    assert mail_subscribers.set_enabled(entry["id"], False) is True
    assert mail_subscribers.dispatch({"event": "task_result"})["sent"] == 0
    assert mail_subscribers.remove_subscriber(entry["id"]) is True
    assert mail_subscribers.list_subscribers() == []
