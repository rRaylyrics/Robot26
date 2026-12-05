"""Card loading must reuse a live System0 binding without tearing it down.

A card carries the System0 *reference* (id + optional gripper direction), never
an endpoint snapshot.  Loading a card for the already-active, validated RAP
provider is configuration, not a device switch: it must not retire the live
observation/command data plane, must preserve the trusted provider marker, and
must never write a stale address from the card into the registry.  A card for a
different machine still goes through the full activation/Describe path.
"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

_import_server = types.ModuleType("server")
_import_server.RUNS_ROOT = str(ROOT / ".card-binding-runs")
_previous_server = sys.modules.get("server")
sys.modules["server"] = _import_server
try:
    from domains import tasks_cards  # noqa: E402
finally:
    if _previous_server is None:
        sys.modules.pop("server", None)
    else:
        sys.modules["server"] = _previous_server


class _Registry:
    def __init__(self, connections, provider_ids=()):
        self.connections = connections
        self._provider_ids = set(provider_ids)

    def is_provider_owned(self, key):
        return key in self._provider_ids

    def provider_selection_error(self, record):
        return None


class _FakeServer:
    def __init__(self, *, selected="provider", other=False):
        self.SYSTEM0_BY_ID = {
            "provider": {
                "id": "provider", "descriptor_source": "adapter",
                "discovery_error": None,
                "connection": {"configured": True, "motion_addr": "10.0.0.10:50055"},
            },
            "other": {
                "id": "other", "descriptor_source": "adapter",
                "discovery_error": None,
                "connection": {"configured": True, "motion_addr": "10.0.0.20:50055"},
            },
        }
        self.SYSTEM0_REGISTRY = _Registry({
            "provider": {"id": "provider", "motion_addr": "10.0.0.10:50055"},
            "other": {"id": "other", "motion_addr": "10.0.0.20:50055"},
        }, {"provider"})
        self._system0 = {
            "system0": selected, "gripper_reverse": False,
            "provider": {"source": "trusted-rap-provider", "id": selected,
                         "fingerprint": "sha256:live"},
        }
        self.SETTINGS_KEYS = set()
        self.saved = []
        self.legacy_saved = []
        self.activation = []

    def _system0_selected_id(self):
        return self._system0["system0"]

    def _system0_selected_scene(self, selected):
        return None

    def _system0_snapshot(self):
        return {"ok": True, "selected": self._system0["system0"],
                "gripper_reverse": self._system0["gripper_reverse"],
                "provider": dict(self._system0.get("provider") or {})}

    def _system0_save_payload(self, selected, gripper=None, scene=None):
        self.activation.append((selected, gripper, scene))
        if getattr(self, "busy", False):
            return {"ok": False, "error": "busy: system0 control is owned"}, 409
        if selected == "other" and getattr(self, "fail_other", False):
            return {"ok": False, "error": "Describe failed: ObservationError"}, 503
        self._system0["system0"] = selected
        if gripper is not None:
            self._system0["gripper_reverse"] = gripper
        return self._system0_snapshot(), 200

    def _system0_save_legacy_payload(self, selected, gripper=None, scene=None):
        self.legacy_saved.append((selected, gripper))
        if gripper is not None:
            self._system0["gripper_reverse"] = gripper
        return self._system0_snapshot(), 200


def _card(**params):
    return {
        "kind": "xr-cerebellum-task-card", "schema_version": 1,
        "card_id": "tc-0123456789abcdef", "title": "card",
        "purpose": "collection",
        "instruction": {"mode": "single", "instruction": "pick"},
        "groups": [{"panel": "System0执行层", "params": params}],
    }


class CardSystem0BindingTests(unittest.TestCase):
    def _install(self, fake, card):
        with mock.patch.object(tasks_cards, "_srv", lambda: fake):
            return tasks_cards._install_card_dependencies(card)

    def test_same_live_provider_card_does_not_rediscover_or_retire(self):
        fake = _FakeServer(selected="provider")
        marker = dict(fake._system0["provider"])
        runtime = self._install(fake, _card(system0="provider",
                                            gripper_reverse=False))
        self.assertEqual(fake.activation, [])
        self.assertEqual(fake.legacy_saved, [])
        self.assertEqual(fake._system0["provider"], marker)
        self.assertEqual(fake._system0["system0"], "provider")
        self.assertTrue(runtime["system0_installed"]["reused_live_binding"])

    def test_same_live_provider_gripper_change_uses_full_activation(self):
        fake = _FakeServer(selected="provider")
        runtime = self._install(fake, _card(system0="provider",
                                            gripper_reverse=True))
        self.assertEqual(fake.activation, [("provider", True, None)])
        self.assertEqual(fake.legacy_saved, [])
        self.assertTrue(fake._system0["gripper_reverse"])
        self.assertEqual(fake._system0["provider"]["fingerprint"], "sha256:live")
        self.assertFalse(runtime["system0_installed"]["reused_live_binding"])

    def test_same_live_gripper_change_obeys_busy_guard_and_keeps_value(self):
        fake = _FakeServer(selected="provider")
        fake.busy = True
        with self.assertRaises(ValueError) as raised:
            self._install(fake, _card(system0="provider", gripper_reverse=True))
        self.assertIn("busy: system0 control is owned", str(raised.exception))
        self.assertFalse(fake._system0["gripper_reverse"])
        self.assertEqual(fake._system0["provider"]["fingerprint"], "sha256:live")
        self.assertEqual(fake.activation, [("provider", True, None)])

    def test_different_machine_still_uses_full_activation(self):
        fake = _FakeServer(selected="provider")
        runtime = self._install(fake, _card(system0="other"))
        self.assertEqual(fake.activation, [("other", None, None)])
        self.assertEqual(fake._system0["system0"], "other")
        self.assertFalse(runtime["system0_installed"]["reused_live_binding"])

    def test_failed_activation_keeps_old_selection_and_marker(self):
        fake = _FakeServer(selected="provider")
        fake.fail_other = True
        marker = dict(fake._system0["provider"])
        with self.assertRaises(ValueError) as raised:
            self._install(fake, _card(system0="other"))
        self.assertIn("system0 组安装失败", str(raised.exception))
        self.assertEqual(fake._system0["system0"], "provider")
        self.assertEqual(fake._system0["provider"], marker)

    def test_card_snapshot_address_is_never_written_to_live_registry(self):
        fake = _FakeServer(selected="provider")
        original = dict(fake.SYSTEM0_REGISTRY.connections["provider"])
        runtime = self._install(fake, _card(
            system0="provider",
            motion_addr="10.9.9.9:50055",
            snapshot={"connection": {"motion_addr": "10.9.9.9:50055"}},
        ))
        self.assertEqual(fake.SYSTEM0_REGISTRY.connections["provider"], original)
        self.assertEqual(fake.activation, [])
        self.assertEqual(runtime["system0_installed"]["selected"], "provider")


if __name__ == "__main__":
    unittest.main()
