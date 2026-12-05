"""The optional human-input package through the real trusted input channel.

These tests use fake state/registry on purpose.  They prove the declarative
mapping can only enter through the existing operator-handle edge path
(``_handle_adapter_input`` -> ``_human_button_action`` -> the real
``_verdict_payload`` / ``_human_assist_payload``), that every existing host
gate still runs afterwards, and that anonymous HTTP/WS/MCP payloads cannot
opt into a package by naming a source or channel.  No robot, watcher
subprocess or network is involved.
"""
from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
CEREBELLUM_ROOT = PLATFORM_DIR.parent
sys.path.insert(0, str(PLATFORM_DIR))
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from plugins.extensions import PROFILE_ENV, build_registry  # noqa: E402
from plugins.human_inputs import (  # noqa: E402
    HUMAN_INPUT_PROTOCOL,
    HumanInputTarget,
)

server = None
CHANNEL = "operator_input"


def setUpModule():
    global server
    import server as _server  # noqa: WPS433

    server = _server


class _Registry:
    def __init__(self, *specs):
        self._specs = specs

    def selected(self, kind):
        return tuple(spec for spec in self._specs if spec.kind == kind)

    def resolve(self, kind, extension_id):
        for spec in self._specs:
            if spec.kind == kind and spec.id == extension_id:
                return spec
        return None


def _target(*, aliases=None, extension_id="demo_aliases"):
    return HumanInputTarget(
        id=extension_id, version="1.0.0", protocol=HUMAN_INPUT_PROTOCOL,
        aliases=aliases or {"done": "complete", "ng": "error",
                            "oops": "mistake"})


def _spec(target, *, channel=CHANNEL, enabled=True):
    return SimpleNamespace(kind="human-input", id=target.id,
                           enabled=enabled, target=target, channel=channel)


def _snap(**overrides):
    snap = {
        "active_task_id": "t-human-input",
        "active_watcher_type": "human",
        "active_confirm_n": 1,
        "active_enforce_stop": True,
        "active_plan": None,
        "active_watcher_states": ["complete", "error", "mistake"],
    }
    snap.update(overrides)
    return snap


class HumanInputAdapterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.task_id = "t-human-input"
        self.drop_path = self.root / f"vla_verdict_{self.task_id}"
        self.assist_path = self.root / f"vla_human_assist_{self.task_id}"

    def _patches(self, snap, registry):
        return [
            mock.patch.object(server, "_SENTINEL_TMP", self.temp.name),
            mock.patch.object(server, "_snapshot", side_effect=lambda: snap),
            mock.patch.object(server, "_extensions_registry",
                              return_value=registry),
            mock.patch.object(server, "_fresh_plan_target",
                              return_value=("base", None, None,
                                            ("base", None, None), None)),
            mock.patch.dict(server._active, {"plan_file": None}),
            mock.patch.object(server, "_pending_reason_state",
                              return_value=None),
            mock.patch.object(server, "_runtime_sync_legacy_human",
                              return_value={}),
            mock.patch.object(server, "_set_human_interaction_state"),
            mock.patch.object(server, "_emit_system_event"),
        ]

    def _call(self, function, *args, snap=None, registry=None, **kwargs):
        registry = registry or _Registry(_spec(_target()))
        snap = snap or _snap()
        patches = self._patches(snap, registry)
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return function(*args, **kwargs)

    def _dispatch(self, rising, *, source="right_joystick", registry=None,
                  snap=None):
        """Drive the real serial edge path with a fake InputEdges event."""
        registry = registry or _Registry()
        snap = snap or _snap()
        patches = self._patches(snap, registry)
        recorded = mock.MagicMock()
        patches.extend([
            mock.patch.object(server, "_adapter_input_target",
                              return_value=("stream-key", "adapter", None, ())),
            mock.patch.object(server, "_record_physical_button", recorded),
            mock.patch.object(server.human_interaction,
                              "joystick_dialog_swallows", return_value=False),
        ])
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        server._handle_adapter_input("stream-key", {
            "schema_version": 2,
            "sequence": 1,
            "source": source,
            "buttons": {name: name in rising for name in rising},
            "rising": set(rising),
            "axes": {},
            "timestamp_unix_ms": 1234,
        })
        return recorded

    def _drop(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    # -- trusted edge path -------------------------------------------------
    def test_operator_edge_alias_reaches_real_verdict_entry(self):
        target = _target(aliases={"sw4": "complete"})
        self._dispatch({"sw4"}, registry=_Registry(_spec(target)))
        drop = self._drop(self.drop_path)
        self.assertEqual(drop["verdict"], "complete")
        self.assertEqual(drop["action"], "complete")
        self.assertEqual(drop["note"], "")
        self.assertEqual(drop["source"], "button")
        self.assertIsNone(drop["step"])

    def test_repository_example_profile_reaches_the_edge_path(self):
        registry = build_registry({
            PROFILE_ENV: "plugins/human_inputs/profiles/example.json"})
        self._dispatch({"sw4"}, registry=registry)
        drop = self._drop(self.drop_path)
        self.assertEqual(drop["verdict"], "complete")
        self.assertEqual(drop["action"], "complete")

    def test_operator_edge_alias_reaches_real_assist_entry(self):
        target = _target(aliases={"aux": "mistake"})
        self._dispatch({"aux"}, registry=_Registry(_spec(target)))
        drop = self._drop(self.assist_path)
        self.assertEqual(drop["action"], "mistake")
        self.assertEqual(drop["note"], "")
        self.assertEqual(drop["source"], "button")

    def test_same_edge_never_emits_both_canonical_and_alias(self):
        # An alias that tries to steal a canonical physical field is ignored:
        # SW2 remains one complete edge, not complete+error.
        target = _target(aliases={"sw2": "error"})
        self._dispatch({"sw2"}, registry=_Registry(_spec(target)))
        record = self._dispatch({"sw2"}, registry=_Registry(_spec(target)))
        self.assertEqual(record.call_args_list,
                         [mock.call("complete", source="judgment")])
        self.assertFalse(self.assist_path.exists())

        # One event carrying the canonical and alias field also collapses to
        # one complete action; the canonical field owns it.
        self.drop_path.unlink()
        record = self._dispatch({"sw2", "sw4"}, registry=_Registry(
            _spec(_target(aliases={"sw4": "complete"}))))
        self.assertEqual(record.call_args_list,
                         [mock.call("complete", source="judgment")])
        drop = self._drop(self.drop_path)
        self.assertEqual(drop["clicks"], 1)
        self.assertFalse(self.assist_path.exists())

    def test_takeover_raw_key_is_not_remapped_by_a_package_alias(self):
        # A package alias may claim a real judgment button, but it may not
        # turn the configured takeover raw key into a judgment.  The takeover
        # edge owns that field even though the alias table names it.
        from domains import input_buttons
        target = _target(aliases={"sw4": "complete"})
        with mock.patch.object(input_buttons, "_TAKEOVER_BUTTON_FIELD", "sw4"), \
                mock.patch.object(input_buttons, "_TAKEOVER_BUTTON_ALIASES", {"sw4"}), \
                mock.patch.object(input_buttons,
                                  "_queue_takeover_button_toggle") as queued:
            record = self._dispatch({"sw4"},
                                    registry=_Registry(_spec(target)))
        queued.assert_called_once_with(1234)
        self.assertEqual(record.call_args_list,
                         [mock.call("takeover", source="judgment")])
        self.assertFalse(self.drop_path.exists())
        self.assertFalse(self.assist_path.exists())

    def test_takeover_priority_leaves_other_alias_edges_in_the_sample(self):
        from domains import input_buttons
        target = _target(aliases={"aux": "mistake", "sw4": "complete"})
        with mock.patch.object(input_buttons, "_TAKEOVER_BUTTON_FIELD", "aux"), \
                mock.patch.object(input_buttons, "_TAKEOVER_BUTTON_ALIASES", {"aux"}), \
                mock.patch.object(input_buttons,
                                  "_queue_takeover_button_toggle") as queued:
            record = self._dispatch(
                {"aux", "sw4"}, registry=_Registry(_spec(target)))
        queued.assert_called_once_with(1234)
        self.assertEqual(record.call_args_list, [
            mock.call("takeover", source="judgment"),
            mock.call("sw4", source="judgment"),
        ])
        drop = self._drop(self.drop_path)
        self.assertEqual(drop["action"], "complete")
        self.assertFalse(self.assist_path.exists())

    def test_operator_alias_only_applies_to_judgment_device(self):
        target = _target(aliases={"sw4": "complete"})
        self._dispatch({"sw4"}, source="left_joystick",
                       registry=_Registry(_spec(target)))
        self.assertFalse(self.drop_path.exists())
        self.assertFalse(self.assist_path.exists())

    def test_no_bound_provider_keeps_physical_defaults(self):
        self._dispatch({"sw4"}, registry=_Registry())
        self.assertFalse(self.drop_path.exists())
        self.assertFalse(self.assist_path.exists())
        self._dispatch({"sw2"}, registry=_Registry())
        self.assertEqual(self._drop(self.drop_path)["verdict"], "complete")

    # -- anonymous routes stay canonical ----------------------------------
    def test_http_judgment_payloads_ignore_alias_and_forged_source(self):
        registry = _Registry(_spec(_target(aliases={"sw4": "complete",
                                                    "ng": "error"})))
        for source in ("web", "operator_input", "sw4"):
            with self.subTest(source=source):
                payload, code = self._call(
                    server._verdict_payload, "sw4", "", source=source,
                    registry=registry)
                self.assertEqual(code, 400, payload)
                self.assertFalse(self.drop_path.exists())
                payload, code = self._call(
                    server._human_assist_payload, "ng", "原样理由",
                    source=source, registry=registry)
                self.assertEqual(code, 400, payload)
                self.assertFalse(self.assist_path.exists())

        # Canonical web input is unchanged.
        payload, code = self._call(
            server._verdict_payload, "complete", "", source="web",
            registry=registry)
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["verdict"], "complete")

    # -- host gates still dominate ----------------------------------------
    def test_operator_alias_cannot_bypass_no_task_or_watcher_type(self):
        target = _target(aliases={"sw4": "complete"})
        self._dispatch({"sw4"}, snap=_snap(active_task_id=""),
                       registry=_Registry(_spec(target)))
        self.assertFalse(self.drop_path.exists())

        self._dispatch({"sw4"}, snap=_snap(active_watcher_type="vlm"),
                       registry=_Registry(_spec(target)))
        self.assertFalse(self.drop_path.exists())

    def test_operator_alias_cannot_bypass_enabled_state_or_reason_gate(self):
        target = _target(aliases={"sw1": "error"})
        self._dispatch({"sw1"}, snap=_snap(active_watcher_states=["complete"]),
                       registry=_Registry(_spec(target)))
        self.assertFalse(self.assist_path.exists())

        self._dispatch({"sw1"},
                       snap=_snap(active_watcher_states=["complete", "error"],
                                  active_error_reason_required=True),
                       registry=_Registry(_spec(target)))
        drop = self._drop(self.assist_path)
        self.assertEqual(drop["action"], "error")
        self.assertTrue(drop["pending_reason"])
        # The host placeholder is unchanged; no alias text/reason was injected.
        self.assertEqual(drop["note"], "人工 error 等待说明")

    def test_operator_alias_cannot_bypass_duplicate_confirmation_guard(self):
        target = _target(aliases={"sw4": "complete"})
        registry = _Registry(_spec(target))
        self._dispatch({"sw4"}, registry=registry)
        drop = self._drop(self.drop_path)
        drop["advance_at_unix_ms"] = int(round(time.time() * 1000))
        self.drop_path.write_text(json.dumps(drop), encoding="utf-8")

        self._dispatch({"sw4"}, registry=registry)
        self.assertEqual(self._drop(self.drop_path)["clicks"], 1)

    def test_conflicting_alias_is_isolated_not_channel_wide(self):
        one = _target(aliases={"yes": "complete", "ok": "complete"},
                      extension_id="one")
        two = _target(aliases={"yes": "error", "ng": "error"},
                      extension_id="two")
        registry = _Registry(_spec(one), _spec(two))
        self._dispatch({"ok"}, registry=registry)
        self.assertEqual(self._drop(self.drop_path)["verdict"], "complete")
        self.drop_path.unlink()
        self._dispatch({"yes"}, registry=registry)
        self.assertFalse(self.drop_path.exists())

    # -- target validation -------------------------------------------------
    def test_mistake_alias_is_rejected_by_verdict_with_targeted_error(self):
        payload, code = self._call(
            server._verdict_payload, "mistake", "",
            registry=_Registry(_spec(_target(aliases={"oops": "mistake"}))))
        self.assertEqual(code, 400, payload)
        self.assertIn("mistake 只能用于 /human-assist", payload["error"])



    def test_duplicate_alias_targets_collapse_to_one_edge(self):
        # Two raw fields that resolve to the same judgment action must not emit
        # two clicks from a single event; the first raw token wins.
        target = _target(aliases={"sw4": "complete", "aux": "complete"})
        record = self._dispatch({"sw4", "aux"},
                                registry=_Registry(_spec(target)))
        self.assertEqual(record.call_args_list,
                         [mock.call("aux", source="judgment")])
        self.assertEqual(self._drop(self.drop_path)["clicks"], 1)
        self.assertFalse(self.assist_path.exists())

    # -- websocket / MCP control surfaces never opt into a package ---------
    def test_ws_forged_source_cannot_opt_into_alias(self):
        registry = _Registry(_spec(_target(aliases={"sw4": "complete"})))
        command = {
            "path": "/verdict",
            "client_id": "operator_input",
            "operator_id": "operator_input",
            "body": {"verdict": "sw4", "source": "operator_input",
                     "channel": "operator_input"},
        }
        with mock.patch.object(server, "Handler",
                               SimpleNamespace(_strip_api_prefix=lambda p: p),
                               create=True), \
                mock.patch.object(server.control_plane, "request_guard",
                                  lambda *args, **kwargs: contextlib.nullcontext()), \
                mock.patch.object(server._state_projector, "request_refresh"):
            result = self._call(server._control_command_dispatch, command,
                                registry=registry)
        self.assertEqual(result["status"], 400, result)
        self.assertFalse(self.drop_path.exists())
        self.assertFalse(self.assist_path.exists())

        # Canonical input over the same websocket path is still accepted; the
        # forged source/channel fields are simply not read.
        command["body"] = {"verdict": "complete", "source": "operator_input",
                           "channel": "operator_input"}
        with mock.patch.object(server, "Handler",
                               SimpleNamespace(_strip_api_prefix=lambda p: p),
                               create=True), \
                mock.patch.object(server.control_plane, "request_guard",
                                  lambda *args, **kwargs: contextlib.nullcontext()), \
                mock.patch.object(server._state_projector, "request_refresh"):
            result = self._call(server._control_command_dispatch, command,
                                registry=registry)
        self.assertEqual(result["status"], 200, result)
        self.assertEqual(self._drop(self.drop_path)["verdict"], "complete")

    def test_mcp_control_plane_forged_source_cannot_opt_into_alias(self):
        from domains.control_plane import _control_plane_operation

        registry = _Registry(_spec(_target(aliases={"sw4": "complete"})))
        envelope = {
            "domain": "human",
            "operation": "verdict",
            "payload": {"verdict": "sw4", "source": "operator_input",
                        "channel": "operator_input"},
        }
        payload, code = self._call(_control_plane_operation, envelope,
                                   registry=registry)
        self.assertEqual(code, 400, payload)
        self.assertFalse(self.drop_path.exists())
        self.assertFalse(self.assist_path.exists())

        envelope["payload"] = {"verdict": "complete",
                               "source": "operator_input",
                               "channel": "operator_input"}
        payload, code = self._call(_control_plane_operation, envelope,
                                   registry=registry)
        self.assertEqual(code, 200, payload)
        self.assertEqual(self._drop(self.drop_path)["verdict"], "complete")


if __name__ == "__main__":
    unittest.main()
