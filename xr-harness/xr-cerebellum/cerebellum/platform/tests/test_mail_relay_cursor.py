"""Live mail relay reads new image-bearing records without rescanning history."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mail_stream
import mail_subscribers


class RelayCursorTests(unittest.TestCase):
    def test_live_relay_retries_an_interrupted_batch_before_advancing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.jsonl"
            path.write_text('{"message_id":"old"}\n')
            received = threading.Event()
            attempts = []

            def dispatch(mail, **_):
                attempts.append(mail["message_id"])
                if len(attempts) == 1:
                    raise RuntimeError("temporary dispatch interruption")
                received.set()
                return {"sent": 1, "failed": 0}

            state = {"thread": None, "stop": None, "cursor": 0, "delivered": 0,
                     "failed": 0, "last_error": None, "started_at": None}
            with mock.patch.dict(mail_subscribers._RELAY, state), \
                    mock.patch.object(mail_subscribers, "list_subscribers", return_value=[]), \
                    mock.patch.object(mail_subscribers, "_retry_queue", return_value=mock.Mock()), \
                    mock.patch.object(mail_subscribers, "dispatch", side_effect=dispatch):
                mail_subscribers.start_relay(outbox_path=str(path), interval_s=0.01)
                try:
                    deadline = time.monotonic() + 2
                    while mail_subscribers._RELAY["cursor"] != 1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(mail_subscribers._RELAY["cursor"], 1)
                    with path.open("a") as handle:
                        handle.write('{"message_id":"new"}\n')
                    self.assertTrue(received.wait(2))
                    self.assertEqual(attempts, ["new", "new"])
                finally:
                    mail_subscribers._RELAY["stop"].set()
                    mail_subscribers._RELAY["thread"].join(2)

    def test_large_image_history_is_not_reparsed_and_partial_rows_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.jsonl"
            path.write_text(json.dumps({"message_id": "old", "attachments": [{"data": "A" * 400000}]}) + "\n")
            reader = mail_stream.RelayCursor(path)
            self.assertEqual(reader.cursor, 1)
            with mock.patch.object(mail_stream, "_parse_lines", wraps=mail_stream._parse_lines) as parse:
                self.assertEqual(reader.poll()["rows"], [])
                self.assertEqual(parse.call_count, 0)
                with path.open("a") as handle:
                    handle.write('{"message_id":"new"}')
                self.assertEqual(reader.poll()["rows"], [])
                with path.open("a") as handle:
                    handle.write("\n")
                result = reader.poll()
                self.assertEqual(result["cursor"], 2)
                self.assertEqual(result["rows"], [{"cursor": 1, "mail": {"message_id": "new"}}])
                self.assertEqual(parse.call_count, 1)

    def test_truncate_and_replace_restart_cursor_and_do_not_replay_ordinary_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.jsonl"
            path.write_text('{"message_id":"old and long"}\n')
            reader = mail_stream.RelayCursor(path)
            path.write_text('{"message_id":"short"}\n')
            result = reader.poll()
            self.assertTrue(result["reset"])
            self.assertEqual(result["cursor"], 1)
            replacement = path.with_suffix(".new")
            replacement.write_text('{"message_id":"replacement"}\n')
            replacement.replace(path)
            self.assertEqual(reader.poll()["rows"][0]["mail"]["message_id"], "replacement")
            self.assertEqual(reader.poll()["rows"], [])
