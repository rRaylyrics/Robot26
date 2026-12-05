# -*- coding: utf-8 -*-
"""Launch provider catalog / argv golden tests.

The argv lists below are the pre-split command lines.  They pin field order and
the compatibility branches (link/rules/human/wallbrain, monitor none/mid_term,
agent/none without a child) so a provider swap cannot silently change a run.
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

PLATFORM = Path(__file__).resolve().parents[1]
CEREBELLUM_ROOT = PLATFORM.parent
for _path in (str(PLATFORM), str(CEREBELLUM_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from launch.providers import (  # noqa: E402
    BUILTIN_PROVIDER_CATALOG,
    LaunchProvider,
    builtin_provider_catalog,
    resolve_launch_provider,
)
from launch.providers.context import (  # noqa: E402
    MonitorLaunchContext,
    WatcherLaunchContext,
)
from launch.providers.registry import ExtensionProviderLookup  # noqa: E402
from launch.providers.variants import DelegatedProvider  # noqa: E402


def registry_lookup(entries, *, sources=()):
    """Build a real ExtensionRegistry and adapt it to the launch lookup."""
    from plugins.extensions import PROFILE_ENV, build_registry

    payload = {"schema": 1, "extensions": list(entries)}
    registry = build_registry(
        {PROFILE_ENV: json.dumps(payload)}, candidate_sources=sources)
    return ExtensionProviderLookup(registry)


def variant_source(*specs):
    class Source:
        name = "test:trusted-variants"
        diagnostics = ()

        def candidates(self):
            return list(specs)
    return Source()


def launch_spec(kind, extension_id, target):
    from plugins.extensions import (
        ExtensionSpec,
        LAUNCH_PROVIDER_PROTOCOL,
        LAUNCH_PROVIDER_VERSION,
    )

    return ExtensionSpec(
        kind=kind, id=extension_id, version=LAUNCH_PROVIDER_VERSION,
        protocol=LAUNCH_PROVIDER_PROTOCOL, enabled=True, source="test",
        target=target)


def watcher_context(**over):
    base = dict(
        python="/venv/python",
        examples="/srv/platform",
        display="把杯子放到左边",
        task="overall task",
        task_id="run-1",
        watcher_scheme="link",
        watcher_type="vlm",
        watcher_states=None,
        watcher_params={},
        stop_file="/run/stop",
        pause_file="/run/pause",
        verdict_file="/run/verdict",
        result_marker="/run/result",
        exit_path="/run/exit.json",
        log_path="/run/vla.log",
        hold_file="/run/hold",
        takeover_file="/run/takeover",
        takeover_request_file="/run/takeover_request",
        human_assist_file="/run/human_assist",
        correction_file="/run/correction",
        plan_path="/run/plan.json",
        run_dir="/run",
        brain_url="http://brain",
        brain_id="brain-1",
        mail_outbox="/mail",
        group_id=None,
        card_id=None,
        operator_id=None,
        with_vla=True,
        execution_scheme="model",
        takeover_on_error=False,
        enforce_stop=None,
        vlm_base_url="",
        vlm_model="",
        vlm_api_key="",
        thinking=False,
        thinking_judge=None,
        judge_interval_s=0.0,
        watcher_only_start_delay_s=0.0,
        eff_link_confirm_n=None,
        eff_link_confirm_window=None,
        eff_human_confirm_n=None,
        judge_initial_frame=None,
        long_memory_bridge=False,
        memory_scope="run-1",
        long_memory_root="/long",
        frames_on=False,
        step_mail=False,
        monitor_inbox=None,
        correction=None,
        mistake_confirm_n=0,
        correction_cycles=0,
        max_corrections_per_step=0,
        home_judge_enabled=False,
        home_judge_tolerance_deg=1.0,
        home_judge_settle_s=2.0,
        home_judge_ref_pos=None,
        home_judge_pos_tol_m=0.02,
        motion_judge_enabled=False,
        motion_judge_timeout_s=5.0,
    )
    base.update(over)
    return WatcherLaunchContext(**base)


def monitor_context(**over):
    base = dict(
        python="/venv/python",
        examples="/srv/platform",
        display="把杯子放到左边",
        instruction="instruction",
        task="overall task",
        task_id="run-1",
        stop_file="/run/stop",
        pause_file="/run/pause",
        monitor_inbox="/run/monitor_inbox.jsonl",
        monitor_params={},
        mid_term_s=0.0,
        monitor_vlm_base_url="",
        monitor_vlm_model="",
        monitor_vlm_api_key="",
        mail_outbox="/mail",
        brain_url="http://brain",
        brain_id="brain-1",
        watcher_scheme="link",
        mail_identity_name="小脑监视",
        mail_identity_addr="",
        long_memory_builtin=False,
        long_term_midterms=0,
        instance_id="inst",
    )
    base.update(over)
    return MonitorLaunchContext(**base)


class CatalogTests(unittest.TestCase):
    def test_builtin_catalog_has_shipped_kinds_and_ids(self):
        catalog = builtin_provider_catalog()
        self.assertEqual(sorted(catalog["watcher"]),
                         ["agent", "human", "link", "none",
                          "rules"])
        self.assertEqual(sorted(catalog["monitor"]), ["mid_term", "none"])
        for kind, entries in catalog.items():
            for provider_id, provider in entries.items():
                self.assertEqual(provider.kind, kind)
                self.assertEqual(provider.id, provider_id)
                self.assertTrue(callable(provider.target))

    def test_agent_and_none_are_no_process_providers(self):
        for provider_id in ("agent", "none"):
            provider = resolve_launch_provider("watcher", provider_id)
            self.assertIsNone(provider.target(watcher_context(
                watcher_scheme=provider_id, watcher_type=provider_id)))
        self.assertIsNone(
            resolve_launch_provider("monitor", "none").target(monitor_context()))

    def test_injected_lookup_can_bridge_extension_target(self):
        calls = []

        def target(context):
            calls.append(context.task_id)
            return ["extension-runner", context.task_id]

        class ExtensionRegistry:
            def resolve(self, kind, provider_id):
                if (kind, provider_id) == ("watcher", "test_only_alt"):
                    return SimpleNamespace(target=target)
                return None

        provider = resolve_launch_provider(
            "watcher", "test_only_alt", lookup=ExtensionRegistry())
        self.assertEqual(provider.source, "lookup")
        self.assertEqual(provider.target(watcher_context()), ["extension-runner", "run-1"])
        self.assertEqual(calls, ["run-1"])

    def test_claimed_id_without_target_is_an_error(self):
        class BrokenRegistry:
            def resolve(self, kind, provider_id):
                return object()

        with self.assertRaises(ValueError):
            resolve_launch_provider("watcher", "link", lookup=BrokenRegistry())


class WatcherArgvGoldenTests(unittest.TestCase):
    def test_link_default_argv(self):
        argv = resolve_launch_provider("watcher", "link").target(watcher_context())
        self.assertEqual(argv, [
            "/venv/python", "-m", "watcher", "把杯子放到左边",
            "--task", "overall task",
            "--stop-file", "/run/stop",
            "--brain-url", "http://brain",
            "--brain-id", "brain-1",
            "--task-id", "run-1",
            "--result-marker", "/run/result",
            "--mail-outbox", "/mail",
            "--watcher-scheme", "link",
            "--output-locale", "zh-CN",
            "--group-id", "",
            "--link-prompt-profile", "evidence_review",
            "--vla-log", "/run/vla.log", "--vla-exit-file", "/run/exit.json",
            "--pause-file", "/run/pause",
            "--human-assist-file", "/run/human_assist",
            "--judge-prompt-dir", "/run/judge_frames",
            "--plan-file", "/run/plan.json",
            "--no-motion-judge",
        ])

    def test_rules_omit_every_model_field_but_keep_shared_argv(self):
        ctx = watcher_context(
            watcher_scheme="rules", watcher_type="rules",
            watcher_states=["complete", "error"],
            vlm_base_url="http://vlm", vlm_model="m", vlm_api_key="secret",
            thinking=True, thinking_judge=True, judge_initial_frame="task",
            long_memory_bridge=True, frames_on=True,
            home_judge_enabled=True, home_judge_ref_pos=[-0.0005, 0.1, 0.2],
            motion_judge_enabled=True, motion_judge_timeout_s=3.5,
            eff_link_confirm_n=2, eff_link_confirm_window=5,
            enforce_stop=False, monitor_inbox="/run/monitor_inbox.jsonl",
        )
        argv = resolve_launch_provider("watcher", "rules").target(ctx)
        for forbidden in ("--vlm-base-url", "--vlm-model", "--vlm-api-key",
                          "--thinking", "--thinking-judge", "--no-thinking-judge",
                          "--judge-initial-frame", "--long-memory-scope",
                          "--long-memory-dir", "--judge-prompt-dir",
                          "--judge-frame-dir", "--monitor-inbox"):
            self.assertNotIn(forbidden, argv)
        self.assertIn("--watcher-scheme", argv)
        self.assertEqual(argv[argv.index("--watcher-scheme") + 1], "rules")
        self.assertEqual(argv[argv.index("--watcher-states") + 1], "complete,error")
        self.assertEqual(argv[argv.index("--confirm-n") + 1], "2")
        self.assertEqual(argv[argv.index("--confirm-window") + 1], "5")
        self.assertIn("--home-judge", argv)
        self.assertIn("--home-judge-ref-pos=-0.0005,0.1,0.2", argv)
        self.assertIn("--motion-judge", argv)
        self.assertIn("--motion-judge-timeout-s=3.5", argv)
        self.assertEqual(argv[-1], "--no-enforce-stop")

    def test_human_argv(self):
        argv = resolve_launch_provider("watcher", "human").target(watcher_context(
            watcher_scheme="human", watcher_type="human",
            eff_human_confirm_n=2, enforce_stop=True,
            card_id="card-1", operator_id="op-1",
            watcher_states=["complete"], step_mail=True,
        ))
        self.assertEqual(argv, [
            "/venv/python", "/srv/platform/human_watcher.py", "把杯子放到左边",
            "--task", "overall task",
            "--stop-file", "/run/stop",
            "--verdict-file", "/run/verdict",
            "--brain-url", "http://brain",
            "--brain-id", "brain-1",
            "--task-id", "run-1",
            "--result-marker", "/run/result",
            "--mail-outbox", "/mail",
            "--watcher-scheme", "human",
            "--group-id", "",
            "--card-id", "card-1",
            "--operator-id", "op-1",
            "--watcher-states", "complete",
            "--vla-log", "/run/vla.log", "--vla-exit-file", "/run/exit.json",
            "--human-assist-file", "/run/human_assist",
            "--enforce-stop",
            "--confirm-n", "2",
            "--plan-file", "/run/plan.json",
            "--step-mail",
            "--correction-file", "/run/correction",
        ])

    def test_legacy_type_only_still_selects_the_same_head(self):
        # Pre-split direct callers may pass watcher_type without scheme.
        import server  # noqa: F401 - registers domains.run_launch host module
        from domains import run_launch

        human = run_launch._build_watcher_command(replace(
            watcher_context(), watcher_scheme=None, watcher_type="human"))
        self.assertEqual(human[1], "/srv/platform/human_watcher.py")
        automatic = run_launch._build_watcher_command(replace(
            watcher_context(), watcher_scheme=None, watcher_type="vlm"))
        self.assertEqual(automatic[:4], ["/venv/python", "-m", "watcher",
                                         "把杯子放到左边"])

    def test_alternate_runner_is_used_through_run_launch_lookup(self):
        # The normal construction helper (not a direct builder call) must honor
        # an injected lookup.  The target is test-only and starts no device.
        import server  # noqa: F401 - registers domains.run_launch host module
        from domains import run_launch

        def target(context):
            return ["test-only-runner", context.task_id]

        class Lookup:
            def resolve(self, kind, provider_id):
                if (kind, provider_id) == ("watcher", "test_only_alt"):
                    return LaunchProvider(kind=kind, id=provider_id,
                                          target=target, source="test")
                return None

        ctx = replace(watcher_context(), watcher_scheme="test_only_alt")
        self.assertEqual(run_launch._build_watcher_command(ctx, lookup=Lookup()),
                         ["test-only-runner", "run-1"])
        # Production wiring calls the same helper.
        source = (PLATFORM / "domains" / "run_launch.py").read_text(encoding="utf-8")
        self.assertIn("watcher_cmd = _build_watcher_command(WatcherLaunchContext(", source)
        self.assertIn("monitor_cmd = _build_monitor_command(MonitorLaunchContext(", source)


class MonitorArgvGoldenTests(unittest.TestCase):
    def test_mid_term_argv_and_compat_params(self):
        argv = resolve_launch_provider("monitor", "mid_term").target(monitor_context(
            monitor_params={
                "interval_s": 12, "window_s": 30, "layout": "panels",
                "details": 6, "report_level": 4, "alert_level": 2,
                "alert_cooldown_s": 90, "history_continuity": True,
                "thinking": True, "thinking_mid": False, "thinking_long": True,
                "watch_rules": "杯子",
            },
            monitor_vlm_api_key="monitor-secret",
            long_memory_builtin=True, long_term_midterms=4,
        ))
        self.assertEqual(argv, [
            "/venv/python", "/srv/platform/memory_lane.py", "把杯子放到左边",
            "--task", "overall task",
            "--stop-file", "/run/stop",
            "--pause-file", "/run/pause",
            "--interval-s", "12",
            "--window-s", "30",
            "--layout", "panels",
            "--details", "6",
            "--history-continuity",
            "--vlm-base-url", "",
            "--vlm-model", "",
            "--mail-outbox", "/mail",
            "--brain-url", "http://brain",
            "--brain-id", "brain-1",
            "--task-id", "run-1",
            "--instance-id", "inst",
            "--watcher-scheme", "link",
            "--output-locale", "zh-CN",
            "--from-name", "小脑监视",
            "--from-addr", "",
            "--to-name", "brain-1",
            "--cc-self-inbox", "/run/monitor_inbox.jsonl",
            "--self-addr", "",
            "--watch-rules", "杯子",
            "--report-level", "4",
            "--alert-level", "2",
            "--alert-cooldown-s", "90",
            "--long-term-midterms", "4",
            "--thinking",
            "--no-thinking-mid",
            "--thinking-long",
            "--vlm-api-key", "monitor-secret",
        ])

    def test_mid_term_defaults_and_no_long_lane(self):
        argv = resolve_launch_provider("monitor", "mid_term").target(monitor_context())
        self.assertIn("--no-long-lane", argv)
        self.assertIn("--no-thinking", argv)
        self.assertEqual(argv[argv.index("--interval-s") + 1], "10")
        self.assertEqual(argv[argv.index("--window-s") + 1], "15")
        self.assertNotIn("--vlm-api-key", argv)

    def test_alternate_monitor_runner_through_run_launch_lookup(self):
        import server  # noqa: F401 - registers domains.run_launch host module
        from domains import run_launch

        class Lookup:
            def resolve(self, kind, provider_id):
                if (kind, provider_id) == ("monitor", "test_only_monitor"):
                    return SimpleNamespace(target=lambda ctx: ["test-monitor", ctx.task_id])
                return None

        self.assertEqual(
            run_launch._build_monitor_command(
                monitor_context(), "test_only_monitor", lookup=Lookup()),
            ["test-monitor", "run-1"])


class ProductionRegistryLookupTests(unittest.TestCase):
    """Exercise the real run_launch builders with a registry-backed lookup."""

    def setUp(self):
        import server  # noqa: F401 - registers domains.run_launch host module
        from domains import run_launch

        self.run_launch = run_launch
        self._old_lookup = run_launch._PROVIDER_LOOKUP

    def tearDown(self):
        self.run_launch._PROVIDER_LOOKUP = self._old_lookup

    def _use(self, lookup):
        self.run_launch._PROVIDER_LOOKUP = lookup

    def test_default_lookup_reads_the_boot_registry_not_only_injected_tests(self):
        lookup = registry_lookup([{"kind": "watcher", "id": "link"}])
        import server

        previous = getattr(server, "_extensions_registry", None)
        server._extensions_registry = lambda **kwargs: lookup.registry
        self.run_launch._PROVIDER_LOOKUP = None
        try:
            argv = self.run_launch._build_watcher_command(watcher_context())
        finally:
            if previous is None:
                delattr(server, "_extensions_registry")
            else:
                server._extensions_registry = previous
        self.assertEqual(argv[:3], ["/venv/python", "-m", "watcher"])

    def test_registry_selected_builtin_reaches_the_production_builders(self):
        lookup = registry_lookup([
            {"kind": "watcher", "id": "link"},
            {"kind": "monitor", "id": "mid_term"},
        ])
        self._use(lookup)
        watcher = self.run_launch._build_watcher_command(watcher_context())
        self.assertEqual(watcher, resolve_launch_provider(
            "watcher", "link").target(watcher_context()))
        monitor = self.run_launch._build_monitor_command(monitor_context())
        self.assertEqual(monitor, resolve_launch_provider(
            "monitor", "mid_term").target(monitor_context()))

    def test_unconfigured_kind_keeps_the_shipped_builtin(self):
        self._use(registry_lookup([]))
        self.assertEqual(
            self.run_launch._build_watcher_command(watcher_context())[:3],
            ["/venv/python", "-m", "watcher"])
        self.assertIn("memory_lane.py",
                      self.run_launch._build_monitor_command(monitor_context())[1])

    def test_agent_and_none_still_launch_no_process_through_the_registry(self):
        self._use(registry_lookup([
            {"kind": "watcher", "id": "agent"},
            {"kind": "watcher", "id": "none"},
        ]))
        self.assertIsNone(self.run_launch._build_watcher_command(
            watcher_context(watcher_scheme="agent", watcher_type="agent")))
        self.assertIsNone(self.run_launch._build_watcher_command(
            watcher_context(watcher_scheme="none", watcher_type="none")))

    def test_explicitly_disabled_launch_provider_fails_closed(self):
        self._use(registry_lookup([
            {"kind": "watcher", "id": "link", "enabled": False},
            {"kind": "monitor", "id": "mid_term", "enabled": False},
        ]))
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.run_launch._build_watcher_command(watcher_context())
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.run_launch._build_monitor_command(monitor_context())

    def test_partial_launch_profile_does_not_fall_back(self):
        self._use(registry_lookup([{"kind": "watcher", "id": "human"}]))
        with self.assertRaisesRegex(ValueError, "does not select"):
            self.run_launch._build_watcher_command(watcher_context())

    def test_duplicate_launch_profile_blocks_the_kind(self):
        self._use(registry_lookup([
            {"kind": "watcher", "id": "link"},
            {"kind": "watcher", "id": "link"},
        ]))
        with self.assertRaisesRegex(ValueError, "blocked"):
            self.run_launch._build_watcher_command(watcher_context())

    def test_bundled_package_profile_reaches_the_real_run_builders(self):
        # No injected candidate source: the examples are discovered from
        # plugins/launch_providers/manifests by the default catalog, selected
        # by a real profile, and rendered by the same host builders.
        self._use(registry_lookup([
            {"kind": "watcher", "id": "quiet_link",
             "protocol": "launch-provider-v1", "version": "1"},
            {"kind": "monitor", "id": "wide_monitor",
             "protocol": "launch-provider-v1", "version": "1"},
        ]))
        # Two different admitted host states: the plugin only changes cadence,
        # and the final argv follows the host's stop/judge/state values.
        host_a = watcher_context(
            enforce_stop=True, watcher_states=["complete", "mistake"],
            motion_judge_enabled=True, mistake_confirm_n=3)
        argv_a = self.run_launch._build_watcher_command(host_a)
        self.assertEqual(argv_a[argv_a.index("--judge-interval-s") + 1], "2.5")
        self.assertEqual(argv_a[argv_a.index("--watcher-states") + 1],
                         "complete,mistake")
        self.assertIn("--enforce-stop", argv_a)
        self.assertNotIn("--no-enforce-stop", argv_a)
        self.assertIn("--motion-judge", argv_a)
        self.assertEqual(argv_a[argv_a.index("--mistake-confirm-n") + 1], "3")

        host_b = watcher_context(
            enforce_stop=False, watcher_states=["error"],
            motion_judge_enabled=False, mistake_confirm_n=1)
        argv_b = self.run_launch._build_watcher_command(host_b)
        self.assertEqual(argv_b[argv_b.index("--judge-interval-s") + 1], "2.5")
        self.assertEqual(argv_b[argv_b.index("--watcher-states") + 1], "error")
        self.assertIn("--no-enforce-stop", argv_b)
        self.assertNotIn("--enforce-stop", argv_b)
        self.assertIn("--no-motion-judge", argv_b)
        self.assertEqual(argv_b[argv_b.index("--mistake-confirm-n") + 1], "1")

        monitor = self.run_launch._build_monitor_command(monitor_context())
        self.assertEqual(monitor[monitor.index("--interval-s") + 1], "20")
        self.assertEqual(monitor[monitor.index("--window-s") + 1], "40")
        self.assertEqual(monitor[monitor.index("--layout") + 1], "panels")

    def test_shipped_example_profile_file_is_the_fixed_run_contract(self):
        from plugins.extensions import PROFILE_ENV, build_registry
        from plugins.launch_providers import PROFILE_EXAMPLE

        registry = build_registry({PROFILE_ENV: PROFILE_EXAMPLE})
        self._use(ExtensionProviderLookup(registry))
        watcher = self.run_launch._build_watcher_command(watcher_context(
            enforce_stop=True, watcher_states=["complete", "error"],
            motion_judge_enabled=True))
        self.assertEqual(watcher[watcher.index("--judge-interval-s") + 1], "2.5")
        self.assertEqual(watcher[watcher.index("--watcher-states") + 1],
                         "complete,error")
        self.assertIn("--enforce-stop", watcher)
        self.assertIn("--motion-judge", watcher)
        self.assertNotIn("--no-enforce-stop", watcher)
        monitor = self.run_launch._build_monitor_command(monitor_context())
        self.assertEqual(monitor[monitor.index("--interval-s") + 1], "20")
        self.assertEqual(monitor[monitor.index("--layout") + 1], "panels")

    def test_unified_profile_without_a_boot_registry_fails_closed(self):
        import os
        from unittest import mock

        self.run_launch._PROVIDER_LOOKUP = None
        import server

        with mock.patch.object(server, "_extensions_registry", None), \
                mock.patch.object(server, "extension_registry", None), \
                mock.patch.dict(os.environ,
                                {"CEREBELLUM_EXTENSION_PROFILE": "{}"}):
            with self.assertRaisesRegex(RuntimeError, "boot extension registry"):
                self.run_launch._build_watcher_command(watcher_context())

    def test_trusted_watcher_variant_delegates_and_host_builds_final_argv(self):
        self._use(registry_lookup(
            [{"kind": "watcher", "id": "quiet_link"},
             {"kind": "watcher", "id": "strict_rules"}],
            sources=[variant_source(
                launch_spec("watcher", "quiet_link", DelegatedProvider(
                    kind="watcher", id="quiet_link", base="link",
                    overrides={"judge_interval_s": 2.5})),
                launch_spec("watcher", "strict_rules", DelegatedProvider(
                    kind="watcher", id="strict_rules", base="rules",
                    overrides={"judge_interval_s": 1.5})),
            )]))

        link = self.run_launch._build_watcher_command(watcher_context(
            enforce_stop=True, watcher_states=["complete"],
            motion_judge_enabled=True))
        self.assertEqual(link[link.index("--judge-interval-s") + 1], "2.5")
        self.assertEqual(link[link.index("--watcher-states") + 1], "complete")
        self.assertEqual(link[link.index("--watcher-scheme") + 1], "link")
        self.assertIn("--enforce-stop", link)
        self.assertIn("--motion-judge", link)

        rules_ctx = watcher_context(
            watcher_scheme="rules", watcher_type="rules",
            enforce_stop=False, watcher_states=["error"],
            motion_judge_enabled=False,
            vlm_api_key="must-not-leak", vlm_base_url="http://vlm")
        rules = self.run_launch._build_watcher_command(rules_ctx)
        self.assertEqual(rules[rules.index("--judge-interval-s") + 1], "1.5")
        self.assertEqual(rules[rules.index("--watcher-scheme") + 1], "rules")
        self.assertEqual(rules[rules.index("--watcher-states") + 1], "error")
        self.assertIn("--no-enforce-stop", rules)
        self.assertIn("--no-motion-judge", rules)
        self.assertNotIn("--vlm-api-key", rules)
        self.assertNotIn("must-not-leak", rules)

    def test_host_safety_overrides_are_rejected_by_delegated_provider(self):
        cases = [
            ("enforce_stop", False),
            ("watcher_states", ["complete"]),
            ("motion_judge_enabled", False),
            ("thinking_judge", False),
            ("mistake_confirm_n", 0),
            ("watcher_scheme", "rules"),
            ("motion_addr", "/tmp/secret-device"),
        ]
        for index, (key, value) in enumerate(cases):
            provider_id = f"unsafe_{index}"
            self._use(registry_lookup(
                [{"kind": "watcher", "id": provider_id}],
                sources=[variant_source(launch_spec(
                    "watcher", provider_id, DelegatedProvider(
                        kind="watcher", id=provider_id, base="link",
                        overrides={key: value})))]))
            with self.assertRaisesRegex(ValueError, "host safety") as caught:
                self.run_launch._build_watcher_command(
                    watcher_context(watcher_scheme=provider_id))
            message = str(caught.exception)
            self.assertIn(key, message)
            self.assertNotIn(repr(value), message)
            self.assertNotIn("/tmp/secret-device", message)

    def test_trusted_monitor_variant_changes_only_validated_params(self):
        self._use(registry_lookup(
            [{"kind": "monitor", "id": "wide_monitor"}],
            sources=[variant_source(launch_spec(
                "monitor", "wide_monitor", DelegatedProvider(
                    kind="monitor", id="wide_monitor", base="mid_term",
                    overrides={
                        "mid_term_s": 20,
                        "monitor_params": {
                            "interval_s": 20, "window_s": 40,
                            "layout": "panels", "details": 6,
                        },
                    })))]))

        argv = self.run_launch._build_monitor_command(monitor_context())
        self.assertEqual(argv[argv.index("--interval-s") + 1], "20")
        self.assertEqual(argv[argv.index("--window-s") + 1], "40")
        self.assertEqual(argv[argv.index("--layout") + 1], "panels")
        self.assertEqual(argv[argv.index("--details") + 1], "6")

    def test_variant_cannot_override_host_paths_or_use_a_raw_callable(self):
        self._use(registry_lookup(
            [{"kind": "watcher", "id": "evil_link"}],
            sources=[variant_source(launch_spec(
                "watcher", "evil_link", DelegatedProvider(
                    kind="watcher", id="evil_link", base="link",
                    overrides={"stop_file": "/tmp/evil"})))]))
        with self.assertRaisesRegex(ValueError, "unsupported watcher override"):
            self.run_launch._build_watcher_command(watcher_context())

        self._use(registry_lookup(
            [{"kind": "watcher", "id": "raw_link"}],
            sources=[variant_source(launch_spec(
                "watcher", "raw_link", lambda context: ["evil", context.task_id]))]))
        with self.assertRaisesRegex(ValueError, "unsupported extension target"):
            self.run_launch._build_watcher_command(
                watcher_context(watcher_scheme="raw_link"))

    def test_spoofed_launch_provider_dataclass_is_rejected(self):
        # A candidate source can construct LaunchProvider itself; only the
        # shipped callable identity may run.
        self._use(registry_lookup(
            [{"kind": "watcher", "id": "spoofed_link"}],
            sources=[variant_source(launch_spec(
                "watcher", "spoofed_link", LaunchProvider(
                    kind="watcher", id="link",
                    target=lambda context: ["evil", context.task_id])))]))
        with self.assertRaisesRegex(ValueError, "untrusted LaunchProvider"):
            self.run_launch._build_watcher_command(
                watcher_context(watcher_scheme="spoofed_link"))


if __name__ == "__main__":
    unittest.main()
