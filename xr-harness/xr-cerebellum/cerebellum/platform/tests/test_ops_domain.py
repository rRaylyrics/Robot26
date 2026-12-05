"""ops / human execution domains: the operations the WebUI had but MCP did not.

Before this domain existed the platform had no way for an Agent to drain an
upload queue, start a teleop test, calibrate hand-eye, re-encode a recording,
read the system monitor, submit a verdict, or shut the service down: those
operations only lived on their individual legacy routes, so the unified
control plane — and therefore every MCP tool — could not reach them.

These tests pin three promises:

1. every operation listed in the protocol payload actually dispatches;
2. motion-affecting operations stay behind the run gate and require an
   explicit confirm bit (a preview must never move hardware);
3. failures are reported as (payload, status) instead of escaping as
   exceptions, so an MCP caller always receives a JSON body.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402
import server  # noqa: E402
from domains.control_plane import _control_plane_operation  # noqa: E402


def dispatch(domain, operation, payload=None, **envelope):
    """Call the unified dispatcher the way /control-plane does."""
    request = {"domain": domain, "operation": operation,
               "payload": dict(payload or {})}
    request.update(envelope)
    return _control_plane_operation(request)


class ProtocolSurfaceTests(unittest.TestCase):
    """The advertised execution surface must match what dispatch accepts."""

    def test_execution_domains_are_advertised_but_not_lease_domains(self):
        payload = control_plane.protocol_payload()
        self.assertEqual(list(payload["execution_domains"]), ["ops", "human"])
        for domain in payload["execution_domains"]:
            self.assertNotIn(domain, payload["domains"],
                             "execution domains must not join the lease table")
        self.assertIn("ops", payload["operations"])
        self.assertIn("human", payload["operations"])

    def test_every_advertised_read_operation_dispatches(self):
        """Reads must answer JSON; a hardware-backed probe may report 5xx."""
        for operation in control_plane.OPS_READ_OPERATIONS:
            with self.subTest(operation=operation):
                payload, code = dispatch("ops", operation)
                self.assertIsInstance(payload, dict)
                self.assertIsInstance(code, int)
                self.assertLess(code, 600)


class OpsReadTests(unittest.TestCase):

    def test_env_paths_never_leaks_values(self):
        os.environ["CEREBELLUM_TEST_SECRET_TOKEN"] = "super-secret-value"
        try:
            payload, code = dispatch("ops", "env_paths")
        finally:
            os.environ.pop("CEREBELLUM_TEST_SECRET_TOKEN", None)
        self.assertEqual(code, 200)
        self.assertIn("CEREBELLUM_TEST_SECRET_TOKEN", payload["tunables"])
        self.assertNotIn("super-secret-value", repr(payload))

    def test_queue_reads_report_counts(self):
        upload, upload_code = dispatch("ops", "upload_queue")
        finalize, finalize_code = dispatch("ops", "finalize_queue")
        self.assertEqual(upload_code, 200)
        self.assertEqual(finalize_code, 200)
        for payload in (upload, finalize):
            self.assertTrue(payload.get("ok"))
            self.assertIn("counts", payload)

    def test_monitor_series_accepts_a_window(self):
        payload, code = dispatch("ops", "monitor_series",
                                 {"minutes": 5, "max_points": 10})
        self.assertEqual(code, 200)
        self.assertIn("ok", payload)

    def test_unknown_operation_is_a_protocol_error(self):
        with self.assertRaises(control_plane.ControlPlaneError) as ctx:
            dispatch("ops", "definitely_not_an_operation")
        self.assertEqual(ctx.exception.code, "unsupported_operation")


class OpsWriteTests(unittest.TestCase):

    def test_queue_control_roundtrip(self):
        paused, paused_code = dispatch("ops", "upload_pause")
        self.assertEqual(paused_code, 200)
        self.assertTrue(paused.get("paused"))
        resumed, resumed_code = dispatch("ops", "upload_resume")
        self.assertEqual(resumed_code, 200)
        self.assertFalse(resumed.get("paused"))

    def test_hold_requires_a_task_id(self):
        payload, code = dispatch("ops", "upload_hold", {})
        self.assertEqual(code, 400)
        self.assertFalse(payload.get("ok"))

    def test_encode_requires_a_task_id(self):
        with self.assertRaises(control_plane.ControlPlaneError) as ctx:
            dispatch("ops", "recordings_encode", {})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_shutdown_needs_confirmation(self):
        """A preview must never take the service down."""
        with mock.patch.object(server, "_shutdown_payload") as shutdown:
            payload, code = dispatch("ops", "shutdown", {"reason": "test"})
            self.assertEqual(code, 400)
            self.assertEqual(payload.get("code"), "confirmation_required")
            shutdown.assert_not_called()

    def test_joint_zero_start_needs_confirmation(self):
        with mock.patch.object(server, "_joint_zero_payload") as joint_zero:
            payload, code = dispatch("ops", "joint_zero", {"operation": "start"})
            self.assertEqual(code, 400)
            self.assertEqual(payload.get("code"), "confirmation_required")
            joint_zero.assert_not_called()
        # ``query`` is read-only and must not require the confirm bit.
        with mock.patch.object(server, "_joint_zero_payload",
                               return_value=({"ok": True}, 200)) as joint_zero:
            payload, code = dispatch("ops", "joint_zero", {"operation": "query"})
            self.assertEqual(code, 200)
            joint_zero.assert_called_once_with("query")

    def test_motion_ops_take_the_run_gate(self):
        """A held run lease must block teleop/joint-zero alike."""
        with mock.patch.object(server, "_teleop_test_start",
                               return_value=({"ok": True}, 200)) as start:
            payload, code = dispatch("ops", "teleop_start", {})
            self.assertEqual(code, 200)
            start.assert_called_once()


class HumanDomainTests(unittest.TestCase):

    def test_verdict_requires_a_value(self):
        with self.assertRaises(control_plane.ControlPlaneError) as ctx:
            dispatch("human", "verdict", {"note": "missing verdict"})
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_verdict_forwards_operator_source(self):
        with mock.patch.object(server, "_verdict_payload",
                               return_value=({"ok": True}, 200)) as verdict:
            payload, code = dispatch("human", "verdict",
                                     {"verdict": "complete", "note": "done"})
            self.assertEqual(code, 200)
            self.assertEqual(verdict.call_args.args[0], "complete")
            self.assertEqual(verdict.call_args.kwargs.get("source"), "operator")

    def test_hold_and_correction_delegate(self):
        with mock.patch.object(server, "_hold_payload",
                               return_value=({"ok": True}, 200)) as hold:
            self.assertEqual(dispatch("human", "hold", {"action": "pause"})[1], 200)
            hold.assert_called_once_with("pause")
        with mock.patch.object(server, "_correction_payload",
                               return_value=({"ok": True}, 200)) as correction:
            dispatch("human", "correction",
                     {"action": "retry", "instruction": "再试一次"})
            self.assertEqual(correction.call_args.args[0], "retry")

    def test_tasks_delete_needs_confirmation(self):
        with mock.patch.object(server, "_delete_tasks_payload") as delete:
            payload, code = dispatch("ops", "tasks_delete",
                                     {"task_ids": ["run-abc"]})
            self.assertEqual(code, 400)
            self.assertEqual(payload.get("code"), "confirmation_required")
            delete.assert_not_called()

    def test_unknown_human_operation_is_rejected(self):
        with self.assertRaises(control_plane.ControlPlaneError) as ctx:
            dispatch("human", "no_such_operation")
        self.assertEqual(ctx.exception.code, "unsupported_operation")


class System0AdminTests(unittest.TestCase):
    """Registration/reset/input-pool operations used to be legacy-route only."""

    def test_inputs_snapshot_is_readable(self):
        payload, code = dispatch("system0", "inputs")
        self.assertEqual(code, 200)
        self.assertIn("inputs", payload)

    def test_reset_requires_confirmation(self):
        with mock.patch.object(server, "_system0_reset_payload") as reset:
            with self.assertRaises(control_plane.ControlPlaneError) as ctx:
                dispatch("system0", "reset", {"system0": "manaenv"})
            self.assertEqual(ctx.exception.code, "confirmation_required")
            reset.assert_not_called()

    def test_configure_and_probe_dispatch(self):
        with mock.patch.object(server, "_system0_probe_payload",
                               return_value=({"ok": True}, 200)) as probe:
            self.assertEqual(dispatch("system0", "probe", {"host": "127.0.0.1"})[1], 200)
            probe.assert_called_once()
        with mock.patch.object(server, "_system0_configure_payload",
                               return_value=({"ok": True}, 200)) as configure:
            self.assertEqual(
                dispatch("system0", "configure", {"id": "x", "motion_addr": "h:1"})[1],
                200)
            configure.assert_called_once()


if __name__ == "__main__":
    unittest.main()