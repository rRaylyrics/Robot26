import threading
import time
import unittest
import tempfile

from state_events import CommandArbiter, StateEventHub
import data_sources.settings_store as settings_store


class StateEventHubTests(unittest.TestCase):
    def test_revision_replay_and_gap_snapshot(self):
        hub = StateEventHub(lambda: {"value": hub.revision}, capacity=3)
        hub.publish("one")
        hub.publish("two")
        self.assertEqual([e["revision"] for e in hub.replay(0)], [1, 2])
        for i in range(40):
            hub.publish("x", {"i": i})
        messages = hub.replay(1)
        self.assertEqual(messages[0]["type"], "snapshot")
        self.assertEqual(messages[0]["revision"], hub.revision)

    def test_subscriber_failure_does_not_block_publish(self):
        seen = []
        hub = StateEventHub(lambda: {})
        hub.subscribe(lambda event: (_ for _ in ()).throw(RuntimeError("closed")))
        hub.subscribe(seen.append)
        hub.publish("state.changed")
        self.assertEqual(len(seen), 1)


class CommandArbiterTests(unittest.TestCase):
    def test_duplicate_id_runs_once(self):
        calls = []
        done = threading.Event()
        def dispatch(command):
            calls.append(command["command_id"])
            return {"ok": True}
        arbiter = CommandArbiter(dispatch, on_complete=lambda _: done.set())
        first = arbiter.submit({"command_id": "same", "action": "complete"})
        duplicate = arbiter.submit({"command_id": "same", "action": "complete"})
        self.assertEqual(first, duplicate)
        self.assertTrue(done.wait(1))
        self.assertEqual(calls, ["same"])


    def test_command_id_is_transport_independent(self):
        calls = []
        arbiter = CommandArbiter(lambda command: calls.append(command["command_id"]) or {"ok": True})
        first = arbiter.submit({"command_id": "same-transport", "client_id": "web-a",
                                "path": "/pause", "body": {}})
        second = arbiter.submit({"command_id": "same-transport", "client_id": "http",
                                 "path": "/pause", "body": {}})
        self.assertEqual(first, second)
        self.assertTrue(first.result(timeout=1)["body"]["ok"])
        self.assertEqual(calls, ["same-transport"])

    def test_browser_source_epoch_is_telemetry_not_a_page_lock(self):
        calls = []
        arbiter = CommandArbiter(lambda command: calls.append(command) or {"ok": True},
                                 context=lambda: {"source_epoch": 9, "task_id": "run-1"})
        result = arbiter.submit({"command_id": "stale", "client_id": "web",
                                 "path": "/resume", "source_epoch": 8,
                                 "task_id": "run-1", "body": {}}).result(timeout=1)
        self.assertEqual(result["status"], 200)
        self.assertTrue(result["body"]["ok"])
        self.assertEqual(calls[0]["source_epoch"], 8)


class SettingsRevisionTests(unittest.TestCase):
    def test_compare_and_swap_rejects_stale_writer(self):
        original_path = settings_store.SETTINGS_PATH
        original_values = dict(settings_store._settings)
        original_revision = settings_store._settings_revision
        try:
            with tempfile.NamedTemporaryFile() as handle:
                settings_store.SETTINGS_PATH = handle.name
                settings_store._settings.clear()
                settings_store._settings_revision = 0
                _, first_code = settings_store._post_settings({"execution_scheme": "model"})
                stale, stale_code = settings_store._post_settings({
                    "execution_scheme": "manual", "expected_revision": 0})
                self.assertEqual(first_code, 200)
                self.assertEqual(stale_code, 409)
                self.assertEqual(stale["revision"], 1)
        finally:
            settings_store.SETTINGS_PATH = original_path
            settings_store._settings.clear(); settings_store._settings.update(original_values)
            settings_store._settings_revision = original_revision


if __name__ == "__main__":
    unittest.main()
