"""P1/P2 native next-task context: store, API dispatch, and read accessor."""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CEREBELLUM_SYSTEM0_LEGACY", "1")

import server  # noqa: E402
import data_sources.json_store as json_store  # noqa: E402
from control_plane import path_domains  # noqa: E402
from domains import native_context as native_context_module  # noqa: E402
from domains.native_context import (  # noqa: E402
    NativeContextError,
    NativeContextStore,
    default_native_machine_id,
    read_default_native_machine_id,
)
from routes import get_dispatch_mixin  # noqa: E402
from routes.system_mixin import SystemMixin  # noqa: E402


def descriptor(machine_id="native-g"):
    return {
        "schema_version": 1,
        "id": machine_id,
        "kind": "input",
        "rpc_service": "rap.v3.RAP",
        "runtime_id": "runtime-" + machine_id,
        "rap_capabilities": [{
            "instance_id": "robot",
            "capability": "state",
            "definition": {"kind": "state", "profile": "rap://unknown/state/v9"},
        }],
        "native_view": {
            "devices": [{"instance_id": "robot", "type": "robot"}],
            "capabilities": [{"definition": {"kind": "state"}}],
            "execution": {"control": {"provider": "vendor.Unknown"}},
        },
    }


class FakeRegistry:
    def __init__(self, connections):
        self.connections = connections
        self.probe_calls = 0
        self.errors = {}

    def probe(self, connection, fetch):
        self.probe_calls += 1
        if connection.get("id") == "native-unavailable":
            raise RuntimeError("adapter offline")
        return {
            "id": connection["id"],
            "descriptor": descriptor(connection["id"]),
            "connection": {"motion_addr": connection["motion_addr"]},
        }


class _GetHandler(get_dispatch_mixin.GetDispatchMixin):
    def __init__(self, path):
        self.path = path
        self.headers = {}
        self.sent = []

    def _strip_api_prefix(self, path):
        return path

    def _get_api_v1(self, path, query):
        return False

    def _control_ws_relay(self, handler, path, query):
        return False

    def _xrh_ws_relay(self, handler, path, query):
        return False

    def _proxy_brain(self, handler, method, path, query):
        return False

    def _system0_camera_streams(self):
        return []

    def _send(self, code, payload, head=False):
        self.sent.append((code, payload))

    def _send_bytes(self, body, content_type, *, headers=None, head=False, code=200):
        self.sent.append((code, body))


class NativeContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "system0.json"
        self.old_path = server.SYSTEM0_PATH
        self.old_registry = server.SYSTEM0_REGISTRY
        self.old_lock = server.SYSTEM0_LOCK
        self.old_active = server._active
        self.old_teleop = server._teleop_state
        self.old_json_store = getattr(server, "json_store", None)
        self.old_system0 = copy.deepcopy(server._system0)
        self.old_by_id = server.SYSTEM0_BY_ID
        self.old_default = server.DEFAULT_SYSTEM0_ID
        server.SYSTEM0_PATH = str(self.path)
        server.SYSTEM0_LOCK = threading.RLock()
        server.json_store = json_store
        self.registry = FakeRegistry({
            "native-g": {"id": "native-g", "motion_addr": "10.0.0.1:1"},
            "native-unavailable": {
                "id": "native-unavailable", "motion_addr": "10.0.0.2:1"},
        })
        server.SYSTEM0_REGISTRY = self.registry

    def tearDown(self):
        server.SYSTEM0_PATH = self.old_path
        server.SYSTEM0_REGISTRY = self.old_registry
        server.SYSTEM0_LOCK = self.old_lock
        server._active = self.old_active
        server._teleop_state = self.old_teleop
        server.SYSTEM0_BY_ID = self.old_by_id
        server.DEFAULT_SYSTEM0_ID = self.old_default
        server._system0.clear()
        server._system0.update(copy.deepcopy(self.old_system0))
        if self.old_json_store is None:
            delattr(server, "json_store")
        else:
            server.json_store = self.old_json_store
        self.tmp.cleanup()

    def write(self, record):
        self.path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def select(self, req, bad_json=False):
        handler = mock.Mock()
        handled = SystemMixin._post_system(
            handler, "/system0/context/select", req, bad_json)
        self.assertTrue(handled)
        return handler._send.call_args.args

    def clear(self, req, bad_json=False):
        handler = mock.Mock()
        handled = SystemMixin._post_system(
            handler, "/system0/context/clear", req, bad_json)
        self.assertTrue(handled)
        return handler._send.call_args.args

    def get(self):
        handler = _GetHandler("/system0/context")
        with mock.patch.object(get_dispatch_mixin, "_srv", lambda: server):
            handler.do_GET()
        self.assertEqual(len(handler.sent), 1)
        return handler.sent[0]

    def test_missing_key_is_legacy_and_get_does_not_write(self):
        self.write({"system0": "dual-arm", "master": {"system0": "m"},
                    "future": {"keep": [1, 2]}})
        before = self.path.read_bytes()
        code, payload = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(payload["mode"], "legacy_bimanual")
        self.assertEqual(payload["scope"], "next_task")
        self.assertIsNone(payload["next_machine_id"])
        self.assertIsNone(payload["next_target"])
        self.assertIsNone(payload["selection_error"])
        self.assertEqual(payload["revision"], 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.registry.probe_calls, 0)

    def test_select_preserves_every_other_field(self):
        self.write({
            "system0": "dual-arm",
            "gripper_reverse": True,
            "master": {"system0": "m"},
            "slave": {"system0": "s"},
            "provider": {"id": "m", "fingerprint": "sha256:x"},
            "settings": {"home": 1},
            "unknown_future": {"nested": [1]},
        })
        code, payload = self.select({"machine_id": "native-g", "expected_revision": 0})
        self.assertEqual(code, 200)
        self.assertEqual(payload["mode"], "native")
        self.assertEqual(payload["scope"], "next_task")
        self.assertEqual(payload["next_machine_id"], "native-g")
        self.assertEqual(payload["next_target"]["runtime_id"], "runtime-native-g")
        self.assertFalse(payload["next_target"]["home_declared"])
        self.assertNotIn("connection", payload["next_target"])
        self.assertEqual(payload["pin"]["source_epoch"], None)
        self.assertEqual(payload["revision"], 1)
        disk = self.read()
        self.assertEqual(disk["system0"], "dual-arm")
        self.assertEqual(disk["master"], {"system0": "m"})
        self.assertEqual(disk["slave"], {"system0": "s"})
        self.assertEqual(disk["provider"], {"id": "m", "fingerprint": "sha256:x"})
        self.assertEqual(disk["settings"], {"home": 1})
        self.assertEqual(disk["unknown_future"], {"nested": [1]})
        self.assertEqual(disk["native_context"], {
            "schema_version": 1, "mode": "native",
            "selected_machine_id": "native-g", "revision": 1,
            "updated_at": disk["native_context"]["updated_at"],
        })
        self.assertEqual(self.registry.probe_calls, 1)
        self.assertEqual(server._system0["native_context"]["selected_machine_id"],
                         "native-g")

    def test_load_system0_retains_native_context(self):
        native = {
            "schema_version": 1, "mode": "native",
            "selected_machine_id": "native-g", "revision": 3,
            "updated_at": 1.5,
        }
        self.write({"system0": "old", "native_context": native})
        old_by_id = server.SYSTEM0_BY_ID
        try:
            server.SYSTEM0_BY_ID = {"old": {"kind": "dual_arm", "scenes": []}}
            loaded = server._load_system0()
        finally:
            server.SYSTEM0_BY_ID = old_by_id
        self.assertEqual(loaded["system0"], "old")
        self.assertEqual(loaded["native_context"], native)

    def test_selection_is_allowed_during_active_run_and_recording_without_motion(self):
        server._active = {"task_id": "run-live", "instruction": "hold",
                          "recording": True}
        server._teleop_state = {"active": True}

        class NoAcquire:
            def acquire(self, *args, **kwargs):
                raise AssertionError("selection must not take _run_lock")

            def __enter__(self):
                raise AssertionError("selection must not take _run_lock")

            def __exit__(self, *args):
                return False

        with mock.patch.object(server, "_run_lock", NoAcquire()), \
                mock.patch.object(server, "_system0_save_payload",
                                  side_effect=AssertionError("no activation")), \
                mock.patch.object(server, "_system0_activate_payload",
                                  side_effect=AssertionError("no activation")), \
                mock.patch.object(server, "_system0_reset_payload",
                                  side_effect=AssertionError("no reset")), \
                mock.patch.object(server, "motion_client") as motion:
            code, payload = self.select({"machine_id": "native-g"})
        self.assertEqual(code, 200)
        self.assertEqual(payload["mode"], "native")
        self.assertIn("next_target", payload)
        self.assertNotIn("active_target", payload)
        code, cleared = self.clear({})
        self.assertEqual(code, 200)
        self.assertEqual(cleared["mode"], "legacy_bimanual")
        self.assertEqual(server._active["task_id"], "run-live")
        motion.stub.assert_not_called()
        self.assertEqual(path_domains("/system0/context/select"), ())
        self.assertEqual(path_domains("/system0/context/clear"), ())

    def test_select_errors_are_mapped_and_never_mutate(self):
        self.write({"system0": "old", "unknown": {"keep": True}})
        before = self.path.read_bytes()

        code, payload = self.select({"machine_id": "   "})
        self.assertEqual((code, payload["code"]), (400, "invalid_machine_id"))
        self.assertEqual(self.registry.probe_calls, 0)
        self.assertEqual(self.path.read_bytes(), before)

        code, payload = self.select({"machine_id": "unknown"})
        self.assertEqual((code, payload["code"]), (404, "unknown_machine_id"))
        self.assertEqual(self.registry.probe_calls, 0)
        self.assertEqual(self.path.read_bytes(), before)

        code, payload = self.select({"machine_id": "native-unavailable"})
        self.assertEqual((code, payload["code"]), (503, "source_unavailable"))
        self.assertEqual(self.path.read_bytes(), before)

        for bad in (True, "1", 1.5, -1):
            with self.subTest(bad=bad):
                code, payload = self.select(
                    {"machine_id": "native-g", "expected_revision": bad})
                self.assertEqual((code, payload["code"]), (400, "invalid_revision"))
                self.assertEqual(self.path.read_bytes(), before)

    def test_cas_conflict_and_clear(self):
        self.write({
            "system0": "old",
            "master": {"system0": "m"},
            "slave": {"system0": "s"},
            "provider": {"id": "safe"},
            "settings": {"keep": True},
            "unknown_future": {"nested": [1]},
        })
        code, first = self.select({"machine_id": "native-g", "expected_revision": 0})
        self.assertEqual((code, first["revision"]), (200, 1))
        after_first = self.path.read_bytes()

        code, conflict = self.select({"machine_id": "native-g", "expected_revision": 0})
        self.assertEqual((code, conflict["code"]), (409, "revision_conflict"))
        self.assertEqual(self.path.read_bytes(), after_first)

        code, conflict = self.clear({"expected_revision": 0})
        self.assertEqual((code, conflict["code"]), (409, "revision_conflict"))
        self.assertEqual(self.path.read_bytes(), after_first)

        code, cleared = self.clear({"expected_revision": 1})
        self.assertEqual(code, 200)
        self.assertEqual(cleared["mode"], "legacy_bimanual")
        self.assertIsNone(cleared["next_machine_id"])
        self.assertIsNone(cleared["next_target"])
        self.assertIsNone(cleared["pin"])
        self.assertEqual(cleared["revision"], 2)
        disk = self.read()
        self.assertEqual(disk["native_context"]["mode"], "legacy_bimanual")
        self.assertIsNone(disk["native_context"]["selected_machine_id"])
        self.assertEqual(disk["system0"], "old")
        self.assertEqual(disk["master"], {"system0": "m"})
        self.assertEqual(disk["slave"], {"system0": "s"})
        self.assertEqual(disk["provider"], {"id": "safe"})
        self.assertEqual(disk["settings"], {"keep": True})
        self.assertEqual(disk["unknown_future"], {"nested": [1]})
        self.assertEqual(default_native_machine_id(disk), None)

    def test_invalid_persisted_context_is_explicit_and_repairable(self):
        self.write({
            "system0": "old",
            "native_context": {
                "schema_version": 1, "mode": "native",
                "selected_machine_id": 123, "revision": 2,
            },
        })
        before = self.path.read_bytes()
        code, payload = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(payload["mode"], "legacy_bimanual")
        self.assertIsNone(payload["next_machine_id"])
        self.assertEqual(payload["selection_error"]["code"], "invalid_native_context")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.registry.probe_calls, 0)
        with self.assertRaises(NativeContextError):
            default_native_machine_id(self.read())

        code, repaired = self.select({"machine_id": "native-g"})
        self.assertEqual(code, 200)
        self.assertEqual(repaired["mode"], "native")
        self.assertIsNone(repaired["selection_error"])
        self.assertEqual(self.read()["system0"], "old")
        self.assertEqual(self.read()["native_context"]["revision"], 1)

    def test_native_get_reports_target_without_persisting(self):
        self.write({"system0": "old"})
        code, _ = self.select({"machine_id": "native-g"})
        self.assertEqual(code, 200)
        before = self.path.read_bytes()
        code, payload = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(payload["mode"], "native")
        self.assertEqual(payload["next_machine_id"], "native-g")
        self.assertEqual(payload["next_target"]["rap_addr"], "10.0.0.1:1")
        self.assertEqual(payload["pin"]["machine_id"], "native-g")
        self.assertEqual(self.path.read_bytes(), before)

    def test_unavailable_get_retains_machine_id(self):
        self.write({"native_context": {
            "schema_version": 1, "mode": "native",
            "selected_machine_id": "native-unavailable", "revision": 4,
            "updated_at": 1.0,
        }})
        before = self.path.read_bytes()
        code, payload = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(payload["next_machine_id"], "native-unavailable")
        self.assertIsNone(payload["next_target"])
        self.assertEqual(payload["selection_error"]["code"], "source_unavailable")
        self.assertEqual(self.path.read_bytes(), before)

    def test_default_accessor_and_dispatch(self):
        self.write({"system0": "old"})
        self.assertIsNone(read_default_native_machine_id(self.path))
        self.select({"machine_id": "native-g"})
        self.assertEqual(read_default_native_machine_id(self.path), "native-g")
        self.assertEqual(default_native_machine_id(self.read()), "native-g")
        clear_handler = mock.Mock()
        self.assertTrue(SystemMixin._post_system(
            clear_handler, "/system0/context/clear", {}, False))
        self.assertEqual(clear_handler._send.call_args.args[0], 200)
        self.assertEqual(clear_handler._send.call_args.args[1]["mode"],
                         "legacy_bimanual")
        self.assertIsNone(read_default_native_machine_id(self.path))

        handler = mock.Mock()
        self.assertTrue(SystemMixin._post_system(
            handler, "/system0/context/select", {"machine_id": "native-g"}, False))
        self.assertEqual(handler._send.call_args.args[0], 200)
        self.assertEqual(handler._send.call_args.args[1]["scope"], "next_task")
        bad = mock.Mock()
        self.assertTrue(SystemMixin._post_system(
            bad, "/system0/context/select", {"machine_id": ""}, False))
        self.assertEqual(bad._send.call_args.args[0], 400)
        invalid = mock.Mock()
        self.assertTrue(SystemMixin._post_system(
            invalid, "/system0/context/select", {}, True))
        self.assertEqual(invalid._send.call_args.args[0], 400)

    def test_store_uses_latest_disk_record(self):
        store = NativeContextStore(str(self.path), now=lambda: 7.0)
        self.write({"system0": "old", "unknown": 1})
        state = store.select("native-g", expected_revision=0)
        self.assertEqual(state.revision, 1)
        self.write({**self.read(), "written_later": {"keep": True}})
        cleared = store.clear(expected_revision=1)
        self.assertEqual(cleared.mode, "legacy_bimanual")
        disk = self.read()
        self.assertEqual(disk["system0"], "old")
        self.assertEqual(disk["unknown"], 1)
        self.assertEqual(disk["written_later"], {"keep": True})


    def legacy_profile(self):
        return {
            "id": "target",
            "kind": "dual_arm",
            "status": "deployed",
            "descriptor_source": "adapter",
            "connection": {"motion_addr": "h:1", "configured": True},
            "descriptor": {},
            "scenes": [],
        }

    def load_only_context(self, native):
        self.write({"native_context": native})
        old_by_id = server.SYSTEM0_BY_ID
        try:
            server.SYSTEM0_BY_ID = {"target": self.legacy_profile()}
            return server._load_system0()
        finally:
            server.SYSTEM0_BY_ID = old_by_id

    def legacy_save(self, loaded):
        server._system0.clear()
        server._system0.update(copy.deepcopy(loaded))
        old_by_id = server.SYSTEM0_BY_ID
        try:
            server.SYSTEM0_BY_ID = {"target": self.legacy_profile()}
            with mock.patch.object(server, "_system0_snapshot",
                                   return_value={"ok": True}), \
                    mock.patch.object(server, "_settings_snapshot",
                                      return_value={}), \
                    mock.patch.object(server, "_system0_vla_backend",
                                      return_value=None), \
                    mock.patch.object(server, "_system0_motion_addr",
                                      return_value="h:1"):
                return server._system0_save_legacy_payload(
                    "target", _guard_held=True)
        finally:
            server.SYSTEM0_BY_ID = old_by_id

    def test_coldload_only_context_survives_legacy_save(self):
        native = {
            "schema_version": 1, "mode": "native",
            "selected_machine_id": "native-g", "revision": 4,
            "updated_at": 2.0,
        }
        loaded = self.load_only_context(native)
        self.assertEqual(loaded["native_context"], native)
        payload, code = self.legacy_save(loaded)
        self.assertEqual(code, 200)
        self.assertEqual(self.read()["native_context"], native)

    def test_coldload_invalid_raw_context_survives_and_stays_invalid(self):
        raw = ["corrupt-native-context"]
        loaded = self.load_only_context(raw)
        self.assertEqual(loaded["native_context"], raw)
        payload, code = self.legacy_save(loaded)
        self.assertEqual(code, 200)
        self.assertEqual(self.read()["native_context"], raw)
        with self.assertRaises(NativeContextError) as caught:
            read_default_native_machine_id(self.path)
        self.assertEqual(caught.exception.code, "invalid_native_context")

    def test_read_default_missing_is_none_but_corrupt_raises(self):
        missing = Path(self.tmp.name) / "missing.json"
        self.assertIsNone(read_default_native_machine_id(missing))
        cases = [
            ("{", "system0_store_unavailable"),
            ("[]", "system0_store_unavailable"),
            ('{"native_context": ["bad"]}', "invalid_native_context"),
        ]
        for raw, code in cases:
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                before = self.path.read_bytes()
                with self.assertRaises(NativeContextError) as caught:
                    read_default_native_machine_id(self.path)
                self.assertEqual(caught.exception.status, 503)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.path.read_bytes(), before)
        native = {
            "schema_version": 1, "mode": "native",
            "selected_machine_id": "native-g", "revision": 1,
            "updated_at": 1.0,
        }
        self.write({"native_context": native})
        self.assertEqual(read_default_native_machine_id(self.path), "native-g")

    def test_legacy_save_vs_select_interleaving(self):
        old_native = {
            "schema_version": 1, "mode": "native",
            "selected_machine_id": "old-native", "revision": 1,
            "updated_at": 1.0,
        }
        self.write({
            "system0": "target",
            "native_context": old_native,
            "unknown": {"keep": True},
        })
        old_by_id = server.SYSTEM0_BY_ID
        try:
            server.SYSTEM0_BY_ID = {"target": self.legacy_profile()}
            loaded = server._load_system0()
        finally:
            server.SYSTEM0_BY_ID = old_by_id
        server._system0.clear()
        server._system0.update(copy.deepcopy(loaded))

        real_write = json_store.write_json
        legacy_entered = threading.Event()
        release_legacy = threading.Event()
        select_wrote = threading.Event()

        def controlled_write(path, record, **kwargs):
            name = threading.current_thread().name
            if name == "legacy-save":
                legacy_entered.set()
                if not release_legacy.wait(5):
                    raise RuntimeError("legacy write barrier timed out")
            real_write(path, record, **kwargs)
            if name == "select":
                select_wrote.set()

        def store_factory():
            return NativeContextStore(
                str(self.path), read_dict=json_store.read_dict,
                write_json=controlled_write, now=lambda: 9.0)

        legacy_result = {}
        select_result = {}

        def run_legacy():
            try:
                legacy_result["value"] = server._system0_save_legacy_payload(
                    "target", _guard_held=True)
            except BaseException as exc:  # noqa: BLE001
                legacy_result["error"] = exc

        def run_select():
            try:
                select_result["value"] = server._native_context_select_payload(
                    {"machine_id": "native-g", "expected_revision": 1})
            except BaseException as exc:  # noqa: BLE001
                select_result["error"] = exc

        old_by_id = server.SYSTEM0_BY_ID
        server.SYSTEM0_BY_ID = {"target": self.legacy_profile()}
        try:
            with mock.patch.object(server.json_store, "write_json",
                                   side_effect=controlled_write), \
                    mock.patch.object(native_context_module, "_store",
                                      new=store_factory), \
                    mock.patch.object(server, "_system0_snapshot",
                                      return_value={"ok": True}), \
                    mock.patch.object(server, "_settings_snapshot",
                                      return_value={}), \
                    mock.patch.object(server, "_system0_vla_backend",
                                      return_value=None), \
                    mock.patch.object(server, "_system0_motion_addr",
                                      return_value="h:1"):
                legacy_thread = threading.Thread(
                    target=run_legacy, name="legacy-save")
                select_thread = threading.Thread(
                    target=run_select, name="select")
                legacy_thread.start()
                try:
                    self.assertTrue(legacy_entered.wait(2))
                    select_thread.start()
                    select_wrote.wait(0.3)
                finally:
                    release_legacy.set()
                    legacy_thread.join(5)
                    select_thread.join(5)
        finally:
            server.SYSTEM0_BY_ID = old_by_id

        self.assertFalse(legacy_thread.is_alive(), "legacy save deadlocked")
        self.assertFalse(select_thread.is_alive(), "select deadlocked")
        self.assertNotIn("error", legacy_result)
        self.assertNotIn("error", select_result)
        self.assertEqual(legacy_result["value"][1], 200)
        self.assertEqual(select_result["value"][1], 200)
        disk = self.read()
        self.assertEqual(disk["native_context"]["selected_machine_id"], "native-g")
        self.assertEqual(disk["native_context"]["revision"], 2)
        self.assertEqual(disk["system0"], "target")
        self.assertEqual(disk["unknown"], {"keep": True})


if __name__ == "__main__":
    unittest.main()
