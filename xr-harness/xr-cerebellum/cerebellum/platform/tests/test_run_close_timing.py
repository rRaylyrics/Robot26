"""run 收尾链的可观测性与终局记账先行（2026-09-16 优化）的回归测试。

背景（实测）：loop 退出后的收割链在 timing.jsonl 里是整段黑箱——
「exit→run.json 关闭」p50 102s、离群 887s 无从归因；且 finished 状态要等
整条链走完才写，任务列表「进行中」拖过百秒，操作员以为没停住。

本文件两层：
- 源码扫描（本仓对 run 线程 finally 的既有手法，见 test_watcher_provenance）：
  分段 span 齐全、顺序正确、终局 patch 在槽释放点先写、末尾刷新不再改写
  ended_at/duration_s；
- 上传配置解析：容器数据卷路径生效。
"""

import os
import tempfile
import unittest
from unittest import mock

_PLATFORM = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LAUNCH_TEXT = os.path.join(
    _PLATFORM, "domains", "run_launch.py")


def _launch_src() -> str:
    with open(_LAUNCH_TEXT, encoding="utf-8") as fh:
        return fh.read()


class RunCloseSpanTests(unittest.TestCase):
    """收尾链每一段都要有 run.close.<stage> span（黑箱即无从优化）。"""

    STAGES = (
        "run.close.control_quiesce",
        "run.close.monitor_signal",
        "run.close.recording_freeze",
        "run.close.runtime_finalize",
        "run.close.slot_release",
        "run.close.terminal_record",
        "run.close.teleop_and_takeover_audit",
        "run.close.lock_release",
        "run.close.monitor_reap",
        "run.close.watcher_reap",
        "run.close.fallback_mail",
        "run.close.recording_finish",
    )

    def test_all_close_stages_instrumented(self):
        src = _launch_src()
        for stage in self.STAGES:
            self.assertIn(f'_close_stage("{stage}"', src,
                          f"收尾链缺 {stage} 打点")

    def test_stage_order_follows_execution_order(self):
        src = _launch_src()
        positions = [src.index(f'_close_stage("{stage}"') for stage in self.STAGES]
        self.assertEqual(positions, sorted(positions),
                         "收尾 span 的源码顺序应与执行顺序一致"
                         f"（got {positions}）")


class AutoHomeGateTests(unittest.TestCase):
    """失败/未确认启动或控制权未释放时，不得排新的归零运动。"""

    def test_auto_home_requires_confirmed_start_or_manual_takeover(self):
        src = _launch_src()
        helper = src.index("def _complete_run_cleanup")
        reset = src.index("srv._takeover_reset(task_id)", helper)
        home = src.index("srv._auto_home_on_run_end(", helper)
        gate = src[reset:home]
        self.assertLess(reset, home)
        self.assertIn("if release_errors:", gate)
        self.assertIn('startup_started is True', gate)
        self.assertIn('execution_scheme == "manual"', gate)
        self.assertIn('takeover_phase == "active"', gate)

    def test_auto_home_registered_before_run_lock_release(self):
        src = _launch_src()
        home = src.index("_complete_run_cleanup(",
                         src.index("def _launch_run"))
        release = src.index("_srv()._release_run_lock()", home)
        self.assertLess(home, release,
                        "归零调度必须在释放 run 锁前完成，避免新 run 空窗")


class AdmissionCutoverTests(unittest.TestCase):
    """The local stop epoch and active publication must be one atomic cutover."""

    def test_epoch_checked_inside_active_publication(self):
        src = _launch_src()
        publish = src.index('_srv()._active["instruction"] = display')
        check = src.rindex("if (admission_epoch is not None", 0, publish)
        lock = src.rindex("with _srv()._state_lock:", 0, check)
        self.assertGreater(check, lock)
        self.assertLess(check, publish)

    def test_admission_checks_epoch_before_launch_call(self):
        path = os.path.join(_PLATFORM, "domains", "run_admission.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        check = src.index("raise RunAdmissionCancelled(")
        launch = src.index("_srv()._launch_run(", check)
        self.assertLess(check, launch)
        self.assertIn("admission_epoch=admission_epoch", src)

    def test_stop_route_bypasses_run_domain_guard(self):
        path = os.path.join(os.path.dirname(_PLATFORM), "client", "http_api.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('domains = () if safety else', src)

    def test_takeover_reset_release_is_guarded_by_finally(self):
        src = _launch_src()
        helper = src.index("def _complete_run_cleanup")
        reset = src.index("srv._takeover_reset(task_id)", helper)
        call = src.index("_complete_run_cleanup(", src.index("def _launch_run"))
        mark = src.index("finally:", call)
        release = src.index("_srv()._release_run_lock()", mark)
        self.assertLess(reset, call)
        self.assertLess(call, mark)
        self.assertLess(mark, release)

    def test_replay_cleanup_uses_platform_contracts(self):
        launch = _launch_src()
        control_path = os.path.join(_PLATFORM, "domains", "run_control.py")
        with open(control_path, encoding="utf-8") as fh:
            control = fh.read()
        for src in (launch, control):
            self.assertIn("_platform_replay_control_stop(", src)
            self.assertIn("_platform_replay_follow(", src)
            self.assertNotIn("_motion_replay_control_stop(", src)
            self.assertNotIn("_motion_replay_follow(", src)


class RunCleanupOrderingTests(unittest.TestCase):
    """Home must not be scheduled until reset proves replay/ownership cleanup."""

    def _srv(self, *, reset_side_effect=None, home_side_effect=None):
        from types import SimpleNamespace
        calls = []
        srv = SimpleNamespace(
            _run_meta_patch=mock.Mock(),
            _takeover_audit_event=mock.Mock(),
            _takeover_reset=mock.Mock(side_effect=lambda task_id: (
                calls.append("reset")
                or (reset_side_effect() if callable(reset_side_effect)
                    else None))),
            _auto_home_on_run_end=mock.Mock(side_effect=lambda *args: (
                calls.append("home")
                or (home_side_effect() if callable(home_side_effect)
                    else None))),
        )
        return srv, calls

    def _run(self, srv, **overrides):
        import server  # noqa: F401 - registers domains.run_launch host module
        from domains.run_launch import _complete_run_cleanup
        kwargs = dict(release_errors=None, startup_started=True,
                      execution_scheme="model", takeover_phase="replay",
                      home_on_stop=True, home_on_stop_triggers=("complete",))
        kwargs.update(overrides)
        return _complete_run_cleanup(srv, "run-cleanup", **kwargs)

    def test_unresolved_replay_never_schedules_home(self):
        srv, calls = self._srv(
            reset_side_effect=lambda: (_ for _ in ()).throw(
                RuntimeError("replay still active")))
        error, home = self._run(srv)
        self.assertIn("replay still active", error or "")
        self.assertFalse(home)
        self.assertEqual(calls, ["reset"])
        self.assertEqual(srv._auto_home_on_run_end.call_count, 0)

    def test_confirmed_cleanup_resets_before_home(self):
        srv, calls = self._srv()
        error, home = self._run(srv)
        self.assertIsNone(error)
        self.assertTrue(home)
        self.assertEqual(calls, ["reset", "home"])
        srv._auto_home_on_run_end.assert_called_once_with(
            "run-cleanup", True, ("complete",))

    def test_release_errors_skip_home_even_after_reset(self):
        srv, calls = self._srv()
        error, home = self._run(
            srv, release_errors={"robot": "stop_unconfirmed"})
        self.assertIsNone(error)
        self.assertFalse(home)
        self.assertEqual(calls, ["reset"])

    def test_home_schedule_exception_is_best_effort(self):
        srv, calls = self._srv(
            home_side_effect=lambda: (_ for _ in ()).throw(
                RuntimeError("home scheduler failed")))
        error, home = self._run(srv)
        self.assertIsNone(error)
        self.assertFalse(home)
        self.assertEqual(calls, ["reset", "home"])


class TerminalRecordFirstTests(unittest.TestCase):
    """终局记账先行：finished/ended_at 在发射槽释放点写，末尾只做更富刷新。"""

    def test_terminal_record_written_before_teleop_stop(self):
        src = _launch_src()
        terminal = src.index('_close_stage("run.close.terminal_record"')
        teleop = src.index("teleop_stopped = _srv()._teleop_stop(")
        self.assertLess(terminal, teleop,
                        "终局 patch 必须先于 teleop_stop（后者可能吃厂商 RPC 秒级）")

    def test_terminal_patch_contains_terminal_fields(self):
        src = _launch_src()
        terminal = src.index('_close_stage("run.close.terminal_record"')
        early = src[src.rindex("_srv()._run_meta_patch(task_id, {", 0, terminal):terminal]
        for field in ('"status": "finished"', '"ended_at": time.time()',
                      '"duration_s"', '"verdict"', '"takeover_summary"'):
            self.assertIn(field, early,
                          f"先行终局 patch 缺 {field}")

    def test_final_refresh_does_not_rewrite_end_times(self):
        """末尾刷新只补 watcher_rc/verdict 等可能变富的值，不改写时间字段。"""
        src = _launch_src()
        final_marker = src.index("Final permanent record refresh")
        final = src[final_marker:src.index("for sentinel in", final_marker)]
        self.assertIn('"status": "finished"', final)
        for field in ('"ended_at"', '"duration_s"'):
            self.assertNotIn(field, final,
                             f"末尾刷新不应再写 {field}（保持「何时真正结束」语义）")


class UploadConfigPathTests(unittest.TestCase):
    """Select a configuration file explicitly when deploying on a data volume."""

    def test_explicit_data_volume_file_resolves(self):
        import standard_bag_upload as sbu
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = os.path.join(tmp, "bags_upload_config")
            os.makedirs(cfg_dir)
            cfg_path = os.path.join(cfg_dir, "standard_bag.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write('{"mode": "oss", "endpoint": "https://e", '
                         '"bucket": "b", "access_key_id": "a", '
                         '"access_key_secret": "s"}')
            with mock.patch.dict(os.environ,
                                 {"CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG": cfg_path}):
                config, path = sbu.resolve_upload_config()
        self.assertEqual(path, cfg_path)
        self.assertEqual(config["bucket"], "b")


if __name__ == "__main__":
    unittest.main()
