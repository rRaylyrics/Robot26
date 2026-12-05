#!/usr/bin/env python3
"""Monitor 启动快照回归（2026-11-11 独立 E2E 复现：managed-wire-smoke 500）。

真实 /run 的 mid_term 落地链：_launch_run 同步段经 provider 构建
monitor_cmd（memory_lane argv）→ 同步发布 _active["monitor"] 操作台快照
→ 起 run 线程 spawn 判定/监视子进程。ce66 拆分把 mp_window_s/
mp_interval_s/mp_layout/mp_details 的默认折算移进了 provider，host 快照
仍引用旧局部量——mid_term 一律 NameError 同步炸出（monitor=none 不触发）
→ /run 500。证据：
var/acceptance-plugin-management-e2e-20261111/runs/ce66/managed-wire-smoke/
run-response-midterm-500.json

本文件走真实 launch 流程（真 provider 构建、真快照发布、真收尾链），
唯一测试缝 = Popen 换成不落盘的假子进程（判定/监视 VLM 的 loopback URL
全程不触网）。钉死三件事：

1. 默认 mid_term：_active["monitor"] 键齐全（UI 直播面不丢），节奏/布局
   值与实际启动 argv 的 --interval-s/--window-s/--layout/--details 一致
   （旧代码走到快照发布点就 NameError——本文件在旧代码必须红）；
2. 自定义 monitor_params：同上，且 watch_rules/report_level/alert_level
   按 host 请求回声；
3. 声明委派 variant：host 请求本身不带 overrides——快照必须等于 argv
   的生效值（overrides 只在 provider 侧合并进 argv，host 侧重算必失配）。

对账按 flag 名取 argv 值（test_launch_providers 的家法），不在测试里
复制 provider 的默认值折算算法。
"""

from __future__ import annotations

import subprocess
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
PLATFORM_DIR = TESTS_DIR.parent
CEREBELLUM_ROOT = PLATFORM_DIR.parent
for _path in (str(TESTS_DIR), str(PLATFORM_DIR), str(CEREBELLUM_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import server  # noqa: E402 - registers the domains.run_launch host module
from domains import run_launch  # noqa: E402
from launch.providers.variants import DelegatedProvider  # noqa: E402
from test_launch_providers import (  # noqa: E402 - 复用真实注册表夹具
    launch_spec,
    registry_lookup,
    variant_source,
)


class _FakeChild:
    """Popen 替身：不落进程不触网；release 前存活、release 后 rc=0。"""

    def __init__(self, argv, release, pid):
        self.args = argv
        self.pid = pid
        self._release = release
        self.returncode = None

    def poll(self):
        if self._release.is_set():
            self.returncode = 0
        return self.returncode

    def wait(self, timeout=None):
        if not self._release.wait(timeout):
            raise subprocess.TimeoutExpired(cmd=self.args, timeout=timeout)
        self.returncode = 0
        return 0

    def terminate(self):
        self._release.set()

    def kill(self):
        self._release.set()


class MonitorLaunchSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox = Path(self.tmp.name) / "mail_outbox.jsonl"

    def test_run_source_is_published_and_cleared_with_real_lifecycle(self):
        from data_sources.run_source import RunSource

        # Registered before the helper's teardown, so this checks the source
        # only after the real run thread has joined and released its slot.
        self.addCleanup(lambda: self.assertIsNone(server._active.get("_execution_source")))
        self._launch_monitor_run("run-source-lifecycle")
        source = server._active.get("_execution_source")
        self.assertIsInstance(source, RunSource)
        self.assertEqual(source.task_id, "run-source-lifecycle")
        self.assertTrue(source.machine_id)
        self.assertTrue(source.motion_addr)

    def test_launch_preserves_admission_target_pin_in_initial_run_metadata(self):
        task_id = 'native-target-launch-metadata'
        target = {'machine_id': 'original', 'runtime_id': 'original-runtime'}
        pin = {**target, 'rap_addr': 'original:50057', 'source_epoch': None,
               'provider_fingerprint': 'original-provider'}
        server._run_meta_patch(task_id, {'target': target, 'target_pin': pin})
        self._launch_monitor_run(task_id, launch_options={
            'admitted_system0': 'original', 'admitted_motion_addr': 'original:50057',
            'admitted_media_stream_base': '',
            'admitted_profile': {'descriptor': {'runtime_id': 'original-runtime'}},
            'admitted_target': target, 'admitted_pin': pin})
        metadata = json.loads(Path(server._run_file(task_id, 'run.json')).read_text())
        self.assertEqual(metadata['target'], target)
        self.assertEqual(metadata['target_pin'], pin)
        self.assertEqual(metadata['execution_target'], {'task_id': task_id, **target})

    def test_rtc_preference_reaches_worker_with_stale_registry_flag(self):
        claim_args = []
        claimed = threading.Event()

        def claim(**kwargs):
            claim_args.append(kwargs["argv"])
            claimed.set()
            return None

        with mock.patch.object(run_launch.motion_prewarm, "claim", side_effect=claim):
            self._launch_monitor_run(
                "run-rtc-live-handshake",
                launch_options={"rtc": True, "admitted_profile": {}},
                backend={"id": "isolated-fake-vla", "uri": "ws://127.0.0.1:1",
                         "transport": "harrix-msgpack", "rtc": False})
            self.assertTrue(claimed.wait(5))
        self.assertIn("--vla-rtc", claim_args[0])
        metadata = json.loads(Path(server._run_file("run-rtc-live-handshake", "run.json")).read_text())
        self.assertTrue(metadata["rtc"])

    @staticmethod
    def _flag(argv, name):
        return argv[argv.index(name) + 1]

    def _launch_monitor_run(self, task_id, *, monitor_params=None, lookup=None, launch_options=None, backend=None):
        """真实 _launch_run 一次 mid_term watcher-only run，等监视 argv 落地。

        返回 (monitor_argv, _active["monitor"] 快照)。断言读完由 cleanup
        释放假子进程并 join run 线程（收尾链全真跑，含 _active 清理与
        run 锁释放）。旧代码在快照发布点同步抛 NameError——原样上抛。
        """
        release = threading.Event()
        children = []

        def fake_popen(argv, **kwargs):
            argv = list(argv)
            children.append(argv)
            if argv[1:3] == ["-m", "watcher"]:
                kwargs["stdout"].write('{"phase": "watcher_start"}\n')
                kwargs["stdout"].flush()
            elif argv[1].endswith("motion_loop.py"):
                kwargs["stdout"].write('{"phase": "cycle_validated"}\n')
                kwargs["stdout"].flush()
            return _FakeChild(argv, release, pid=9000 + len(children))

        patches = [
            mock.patch.object(server, "_run_lock", threading.Lock()),
            mock.patch.object(server, "MAIL_OUTBOX", str(self.outbox)),
            mock.patch.object(server, "_vla_backends", return_value={
                "default": "sim", "by_id": {backend["id"]: backend} if backend else {},
                "options": [backend] if backend else [],
            }),
            mock.patch.object(run_launch.subprocess, "Popen", fake_popen),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        previous_lookup = run_launch._PROVIDER_LOOKUP
        if lookup is not None:
            run_launch._PROVIDER_LOOKUP = lookup
        self.addCleanup(setattr, run_launch, "_PROVIDER_LOOKUP", previous_lookup)

        server._run_lock.acquire()
        try:
            startup = run_launch._launch_run(
                "把假臂轻推两下（监视快照回归）",
                cycles=1, brain_url="", brain_id="", task_id=task_id,
                vlm_base_url="http://127.0.0.1:1", vlm_model="fake-vlm",
                watcher_scheme="link",
                vla_backend="isolated-fake-vla", home_on_stop=False,
                monitor="mid_term", monitor_params=monitor_params,
                monitor_vlm_base_url="http://127.0.0.1:1",
                monitor_vlm_model="fake-monitor-vlm", **(launch_options or {}))
        except BaseException:
            server._run_lock.release()
            raise
        run_thread = server._active["proc"]

        def _teardown_run():
            release.set()
            run_thread.join(timeout=15)
            self.assertFalse(run_thread.is_alive(),
                             "run 线程收尾链未在限期内退出")
        self.addCleanup(_teardown_run)

        deadline = time.monotonic() + 10
        monitor_argv = None
        while time.monotonic() < deadline:
            if startup["done"].is_set() and startup.get("started") is False:
                self.fail(f"launch 失败：{startup.get('error')}")
            monitor_argv = next(
                (argv for argv in children
                 if str(argv[1]).endswith("memory_lane.py")), None)
            if monitor_argv is not None:
                break
            time.sleep(0.02)
        if monitor_argv is None:
            self.fail("监视进程未在期限内启动（run 线程未 spawn monitor）")
        return monitor_argv, server._active["monitor"]

    def _assert_snapshot_matches_argv(self, snapshot, monitor_argv):
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["scheme"], "mid_term")
        self.assertEqual(
            sorted(snapshot),
            ["alert_level", "details", "interval_s", "layout", "overlap",
             "report_level", "scheme", "watch_rules", "window_s"],
            "_active['monitor'] 的 UI 直播键不能丢")
        # 快照是操作台展示口径（秒取 1 位小数、重叠比 2 位）——钉的是快照
        # 自身的展示契约，不是 provider 的默认折算。
        interval_s = float(self._flag(monitor_argv, "--interval-s"))
        window_s = float(self._flag(monitor_argv, "--window-s"))
        self.assertEqual(snapshot["interval_s"], round(interval_s, 1))
        self.assertEqual(snapshot["window_s"], round(window_s, 1))
        self.assertEqual(snapshot["overlap"], round(window_s / interval_s, 2))
        self.assertEqual(snapshot["layout"], self._flag(monitor_argv, "--layout"))
        self.assertEqual(snapshot["details"],
                         int(self._flag(monitor_argv, "--details")))

    def test_default_mid_term_snapshot_matches_launched_argv(self):
        monitor_argv, snapshot = self._launch_monitor_run(
            "run-monitor-snapshot-default")
        self.assertFalse(snapshot["watch_rules"],
                         "未给监视规则的 run 不该回声规则")
        self._assert_snapshot_matches_argv(snapshot, monitor_argv)

    def test_custom_monitor_params_snapshot_matches_launched_argv(self):
        monitor_argv, snapshot = self._launch_monitor_run(
            "run-monitor-snapshot-custom",
            monitor_params={
                "interval_s": 4, "window_s": 7, "layout": "panels",
                "details": 2, "report_level": 4, "alert_level": 2,
                "watch_rules": "杯子被碰倒就发重要件"})
        self.assertTrue(snapshot["watch_rules"])
        self.assertEqual(snapshot["report_level"], 4)
        self.assertEqual(snapshot["alert_level"], 2)
        self._assert_snapshot_matches_argv(snapshot, monitor_argv)

    def test_delegated_variant_snapshot_matches_variant_argv(self):
        # 与 test_launch_providers 的 wide_monitor 声明同形：registry 里唯一
        # monitor variant 委派到 base="mid_term"，run 固定的 provider id 解析
        # 到它（host 请求不带任何 overrides）。
        lookup = registry_lookup(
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
                    })))])
        monitor_argv, snapshot = self._launch_monitor_run(
            "run-monitor-snapshot-variant", lookup=lookup)
        # 声明值必须真落到 argv（防静默回落内置默认 10/15/grid）——这是
        # 声明里的值，不是测试复算的默认。
        self.assertEqual(self._flag(monitor_argv, "--interval-s"), "20")
        self.assertEqual(self._flag(monitor_argv, "--window-s"), "40")
        self.assertEqual(self._flag(monitor_argv, "--layout"), "panels")
        self._assert_snapshot_matches_argv(snapshot, monitor_argv)


if __name__ == "__main__":
    unittest.main()
