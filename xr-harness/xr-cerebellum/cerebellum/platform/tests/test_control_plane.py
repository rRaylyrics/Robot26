"""Contract tests for the dependency-free unified control-plane lease."""

from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import control_plane
import data_sources.vla_registry as vla_registry


class ControlPlaneContractTests(unittest.TestCase):
    def setUp(self):
        self._policy_path = control_plane.CONTROL_POLICY_PATH
        self._tmp = tempfile.TemporaryDirectory()
        control_plane.CONTROL_POLICY_PATH = str(Path(self._tmp.name) / "policy.json")
        self.addCleanup(self._restore_policy_path)

    def _restore_policy_path(self):
        control_plane.CONTROL_POLICY_PATH = self._policy_path
        self._tmp.cleanup()

    def tearDown(self):
        # Tests are intentionally independent even if an assertion fails before
        # the normal release path.
        state = control_plane.lock_snapshot()
        token = state.get("token")
        if token:
            try:
                control_plane.release_lock(token, force=True)
            except Exception:
                pass

    def test_protocol_has_stable_domains_and_headers(self):
        payload = control_plane.protocol_payload()
        self.assertEqual(payload["control_plane_version"], 1)
        self.assertIn("settings", payload["domains"])
        self.assertIn("cards", payload["domains"])
        self.assertIn("X-Control-Lock", payload["lock"]["headers"])

    def test_official_client_owns_robot_writes(self):
        with patch.dict("os.environ", XR_EX001_CLIENT_URL="http://127.0.0.1:8765"):
            for route in ("/run", "/master_follow", "/system0/rap/action", "/api/v1/runs"):
                with self.subTest(route=route), self.assertRaises(control_plane.ControlPlaneError) as exc:
                    with control_plane.request_guard(control_plane.path_domains(route)):
                        self.fail("Native writer was admitted")
                self.assertEqual(exc.exception.code, "ex001_client_owns_execution")
            with control_plane.request_guard(("run",), safety=True):
                pass
            with control_plane.request_guard(("settings",)):
                pass

    def test_acquire_guard_renew_release(self):
        acquired = control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
        self.assertTrue(acquired["locked"])
        self.assertEqual(acquired["domains"], ["settings"])
        with self.assertRaises(control_plane.LockBusy):
            with control_plane.request_guard(("settings",), owner="other"):
                pass
        with control_plane.request_guard(
            ("settings",), owner="collector-01", token=acquired["token"]
        ):
            pass
        renewed = control_plane.renew_lock(
            acquired["token"], ttl_s=5, owner="collector-01"
        )
        self.assertEqual(renewed["token"], acquired["token"])
        released = control_plane.release_lock(
            acquired["token"], owner="collector-01"
        )
        self.assertFalse(released["locked"])

    def test_card_operation_requires_all_domains_in_lease(self):
        acquired = control_plane.acquire_lock("collector-01", ["cards"], ttl_s=5)
        with self.assertRaises(control_plane.LockBusy):
            with control_plane.request_guard(
                control_plane.CONFIG_DOMAINS,
                owner="collector-01",
                token=acquired["token"],
            ):
                pass

    def test_safety_guard_bypasses_foreign_lease(self):
        control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
        with control_plane.request_guard(("run",), owner="operator-2", safety=True):
            pass

    def test_invalid_token_does_not_mutate_lock(self):
        acquired = control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
        with self.assertRaises(control_plane.LockTokenError):
            control_plane.renew_lock("wrong-token", ttl_s=5)
        self.assertEqual(control_plane.lock_snapshot()["token"], acquired["token"])

    def test_path_map_covers_mutating_legacy_routes_but_not_probes(self):
        # Config/evidence writes must honor the same lease as their unified
        # domain counterparts.  Probe/status endpoints are POST in the legacy
        # API but are read-only and must remain callable while a lease is held.
        self.assertEqual(control_plane.path_domains("/tasks/delete"), ("cards", "run"))
        self.assertEqual(control_plane.path_domains("/groups/g-1/close"), ("run",))
        self.assertEqual(control_plane.path_domains("/groundings/g-1"), ("run",))
        self.assertEqual(control_plane.path_domains("/asr/marker"), ("run",))
        self.assertEqual(control_plane.path_domains("/mail"), ("run",))
        self.assertEqual(control_plane.path_domains("/api/v1/runs/run-1/action"), ("run",))
        self.assertEqual(control_plane.path_domains("/api/v1/config"), ("settings",))
        self.assertEqual(control_plane.path_domains("/calibrate/hand-eye/start"), ("system0",))
        self.assertEqual(control_plane.path_domains("/calibrate/hand-eye/status"), ())
        self.assertEqual(control_plane.path_domains("/vla/test"), ())
        self.assertEqual(control_plane.path_domains("/system0/selftest"), ())
        self.assertEqual(control_plane.path_domains("/system0/configure"), ("system0",))
        self.assertEqual(control_plane.path_domains("/system0/inputs/remove"), ("system0",))
        self.assertEqual(control_plane.path_domains("/system0/inputs/read"), ())

    def test_guard_check_and_critical_section_are_atomic(self):
        # A yielded guard owns the process lock for its full duration.  This
        # keeps a concurrent lease acquisition from slipping into the check /
        # operation gap.
        acquired = control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
        entered = []
        with control_plane.request_guard(
            ("settings",), owner="collector-01", token=acquired["token"]
        ):
            entered.append(True)
            # Same-thread reentrant access is allowed, while another owner is
            # still rejected by the lease metadata.
            with self.assertRaises(control_plane.LockBusy):
                control_plane.acquire_lock("other", ["settings"], ttl_s=5)
        self.assertEqual(entered, [True])

    # ── 按域串行（2026-10 接管链卡死全站按钮修复）────────────────────
    def test_disjoint_domains_run_concurrently(self):
        """run 域在飞不阻塞 settings 域——接管链再慢，设置类请求照常到达。"""
        import threading

        run_entered = threading.Event()
        release_run = threading.Event()
        settings_finished = threading.Event()
        errors = []

        def hold_run_domain():
            try:
                with control_plane.request_guard(("run",)):
                    run_entered.set()
                    release_run.wait(timeout=5)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=hold_run_domain)
        worker.start()
        try:
            self.assertTrue(run_entered.wait(timeout=2), "run 域 guard 未进入")
            self.assertEqual(control_plane.inflight_domains(), {"run": 1})
            with control_plane.request_guard(("settings",), owner="operator"):
                settings_finished.set()
            self.assertTrue(settings_finished.is_set(), "settings 域被 run 域拖住")
        finally:
            release_run.set()
            worker.join(timeout=5)

    def test_same_domain_stays_serial(self):
        """同域仍严格互斥：第二个 run guard 在第一个释放前不得进入。"""
        import threading
        import time

        first_entered = threading.Event()
        release_first = threading.Event()
        second_entered_early = threading.Event()
        errors = []

        def hold_first():
            try:
                with control_plane.request_guard(("run",)):
                    first_entered.set()
                    release_first.wait(timeout=5)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def try_second():
            try:
                with control_plane.request_guard(("run",)):
                    if not release_first.is_set():
                        second_entered_early.set()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        first = threading.Thread(target=hold_first)
        second = threading.Thread(target=try_second)
        first.start()
        try:
            self.assertTrue(first_entered.wait(timeout=2))
            second.start()
            time.sleep(0.2)
            self.assertFalse(second_entered_early.is_set(),
                             "同域 guard 在对方释放前进入了")
        finally:
            release_first.set()
            first.join(timeout=5)
            second.join(timeout=5)
        self.assertFalse(errors, f"guard 线程出错: {errors}")

    def test_acquire_rejected_while_request_inflight(self):
        """台账非空时装租约 = 423 InFlightBusy；请求释放后立即可装。

        旧全局串行天然提供「请求在飞期间无人能装租约」；按域串行后同一
        保证由 in-flight 台账保住——不许在检查/执行之间插进一把新锁。"""
        import threading

        entered = threading.Event()
        allowed_out = threading.Event()
        errors = []

        def slow_request():
            try:
                with control_plane.request_guard(("settings",)):
                    entered.set()
                    allowed_out.wait(timeout=5)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=slow_request)
        worker.start()
        try:
            self.assertTrue(entered.wait(timeout=2))
            with self.assertRaises(control_plane.InFlightBusy) as ctx:
                control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
            self.assertEqual(ctx.exception.status, 423)
            self.assertIn("settings", ctx.exception.domains)
        finally:
            allowed_out.set()
            worker.join(timeout=5)
        self.assertFalse(errors)
        granted = control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
        self.assertTrue(granted["locked"])

    def test_lease_guard_still_works_per_domain(self):
        """租约语义不因按域串行弱化：外域请求仍被 423 拒，持约人照常。"""
        granted = control_plane.acquire_lock("collector-01", ["settings"], ttl_s=5)
        with self.assertRaises(control_plane.LockBusy):
            with control_plane.request_guard(("run",)):
                pass
        with control_plane.request_guard(
            ("settings",), owner="collector-01", token=granted["token"]
        ):
            pass

    def test_empty_vla_registry_has_no_phantom_default(self):
        self.assertEqual(vla_registry._default_vla_backend_id([], "default-vla"), "")
        self.assertEqual(
            vla_registry._default_vla_backend_id(
                [{"id": "alternate-vla"}], "default-vla"
            ),
            "alternate-vla",
        )

    def test_policy_is_durable_and_blocks_model_mutations(self):
        initial = control_plane.get_policy()
        self.assertFalse(initial["agent_mutations_locked"])
        saved = control_plane.set_policy(True, updated_by="operator-1")
        self.assertTrue(saved["agent_mutations_locked"])
        self.assertEqual(control_plane.get_policy()["updated_by"], "operator-1")
        with self.assertRaises(control_plane.AgentMutationLocked):
            with control_plane.request_guard(("settings",), actor="brain"):
                pass
        # Human/operator and emergency safety paths remain available.
        with control_plane.request_guard(("settings",), actor="operator"):
            pass
        with control_plane.request_guard(("run",), actor="agent", safety=True):
            pass

    def test_model_cannot_change_policy_but_operator_can_unlock(self):
        control_plane.set_policy(True, updated_by="operator-1")
        with self.assertRaises(control_plane.ControlPlaneError) as ctx:
            # The HTTP layer uses this same primitive-level classification for
            # its policy endpoint.
            control_plane.ensure_actor_allowed("model")
        self.assertEqual(ctx.exception.code, "agent_mutation_locked")
        # Policy administration is intentionally represented by the server;
        # the primitive itself remains reusable by trusted bootstrap code.
        unlocked = control_plane.set_policy(False, updated_by="operator-1")
        self.assertFalse(unlocked["agent_mutations_locked"])


if __name__ == "__main__":
    unittest.main()
