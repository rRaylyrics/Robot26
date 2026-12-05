#!/usr/bin/env python3
"""收尾让路门（2026-09-11「连续快起快停第二轮开始卡」修复）单测。

现场定位：收尾编码子进程 1.4–2.8 核、8–13 s，操作员 1s 跑/1s 停的手速让下一轮
run 恰好压在它上面。以「上一包 manifest 落盘」为界算 gap：

    gap < 0（下一轮早于上一包收尾）  8 次  → 首 cycle superseded 76–118、capture 54–280ms
    gap ≥ 300s                      13 次 → 1–17、23–40ms

flock 串行闸只保证「不并排编码」，挡不住时间上的重叠，所以补这道门。本文件钉死：

1. _wait_for_finalize_window 的判定：忙则等、闲则走、超时必走、判据坏了必走；
2. _begin/_finish 的在飞计数与 backlog 直跑（收尾绝不许被饿死）；
3. _encode_videos_in_subprocess 真的在 spawn 之前等门，并把账落进 ctx；
4. server._launch_idle_s 的三态（锁被持有 / 有活动 run / 真空闲）。
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
# motion 目录只 append：platform 必须盖住它——两边都有 server.py 同名文件，
# 而 recordings 会在 import 时把自己的依赖路径插到 sys.path[0]。
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import server  # noqa: E402  (先于 recordings：否则 import server 会命中 motion/server.py)
import recordings  # noqa: E402
import record_finalize  # noqa: E402


class WaitForFinalizeWindowTest(unittest.TestCase):
    def test_no_probe_runs_immediately(self):
        report = recordings._wait_for_finalize_window(None)
        self.assertFalse(report["gated"])
        self.assertEqual(report["reason"], "no_probe")
        self.assertEqual(report["waited_s"], 0.0)

    def test_zero_gate_disables_the_wait(self):
        report = recordings._wait_for_finalize_window(
            lambda: 0.0, gate_s=0.0)
        self.assertFalse(report["gated"])
        self.assertEqual(report["reason"], "no_probe")

    def test_idle_platform_returns_at_once(self):
        started = time.monotonic()
        report = recordings._wait_for_finalize_window(
            lambda: 42.0, gate_s=12.0, wait_max_s=5.0)
        self.assertTrue(report["gated"])
        self.assertEqual(report["reason"], "idle_window")
        self.assertEqual(report["quiet_s"], 42.0)
        self.assertLess(time.monotonic() - started, 0.2)

    def test_busy_probe_waits_until_the_window_opens(self):
        quiet = {"value": 0.0}

        def probe():
            value = quiet["value"]
            quiet["value"] = 5.0  # 第二次调用起平台已空闲
            return value

        report = recordings._wait_for_finalize_window(
            probe, gate_s=1.0, wait_max_s=5.0)
        self.assertTrue(report["gated"])
        self.assertEqual(report["reason"], "idle_window")
        self.assertGreater(quiet["value"], 1.0)

    def test_timeout_still_runs_the_finalize(self):
        """收尾绝不许丢：等不到空闲窗也必须开跑。"""
        report = recordings._wait_for_finalize_window(
            lambda: 0.0, gate_s=60.0, wait_max_s=0.05)
        self.assertFalse(report["gated"])
        self.assertEqual(report["reason"], "wait_timeout")
        self.assertGreaterEqual(report["waited_s"], 0.05)

    def test_broken_probe_never_blocks_the_finalize(self):
        def probe():
            raise RuntimeError("state lock poisoned")

        report = recordings._wait_for_finalize_window(
            probe, gate_s=12.0, wait_max_s=5.0)
        self.assertFalse(report["gated"])
        self.assertIn("probe failed", report["reason"])

    def test_infinite_idle_is_not_serialized_as_a_number(self):
        """从没跑过 run 时 quiet=inf：报告里必须是 None（JSON 里 inf 非法）。"""
        report = recordings._wait_for_finalize_window(
            lambda: float("inf"), gate_s=12.0, wait_max_s=1.0)
        self.assertTrue(report["gated"])
        self.assertIsNone(report["quiet_s"])


class FinalizeInflightTest(unittest.TestCase):
    def setUp(self):
        self._saved = recordings._finalize_inflight
        recordings._finalize_inflight = 0
        self.addCleanup(self._restore)

    def _restore(self):
        recordings._finalize_inflight = self._saved

    def test_inflight_counter_is_released(self):
        ctx = {}
        recordings._begin_finalize_window(ctx, None)
        self.assertEqual(recordings._finalize_inflight, 1)
        recordings._finish_finalize_window(ctx, time.monotonic(), None)
        self.assertEqual(recordings._finalize_inflight, 0)
        self.assertIn("finalize_timeline", ctx)

    def test_backlog_skips_the_wait_but_still_runs(self):
        recordings._finalize_inflight = recordings._FINALIZE_BACKLOG_MAX
        ctx = {}
        probe = mock.Mock(return_value=0.0)
        recordings._begin_finalize_window(ctx, probe)
        probe.assert_not_called()  # 队列已深：不再等，直接开跑
        self.assertIn("backlog=", ctx["finalize_gate"]["reason"])
        self.assertFalse(ctx["finalize_gate"]["gated"])


class EncodeWaitsBeforeSpawnTest(unittest.TestCase):
    """子进程启动前必须已经过门，且等待账落进 ctx（落 manifest）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.saved_inflight = recordings._finalize_inflight
        recordings._finalize_inflight = 0
        self.addCleanup(self._restore)
        self.order = []
        self.ctx = {"task_id": "run-gate", "record_video": True,
                    "instruction": "t", "started_ms": 1}

    def _restore(self):
        recordings._finalize_inflight = self.saved_inflight

    def test_gate_runs_before_popen(self):
        result_path = {"value": None}

        class _FakeProc:
            returncode = 0
            pid = 4242

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                with open(result_path["value"], "w", encoding="utf-8") as handle:
                    json.dump({"videos": {"front": "front.mp4"},
                               "native_episode": None, "error": "",
                               "threads": 1}, handle)
                return 0

            def kill(self):
                pass

        def fake_popen(argv, **kwargs):
            self.order.append("spawn")
            result_path["value"] = argv[3]
            self.assertEqual(recordings._finalize_inflight, 1)
            return _FakeProc()

        def probe():
            self.order.append("probe")
            return 99.0

        with (mock.patch.object(recordings, "_finalize_sweep_done", True),
              mock.patch.object(recordings.subprocess, "Popen", fake_popen)):
            videos, native, error = recordings._encode_videos_in_subprocess(
                self.tmp.name, [], self.ctx, 2, idle_probe=probe)

        # 两次探测：①门判「够不够安静」②资源档判「此刻忙不忙」（2026-09-12 解耦：
        # 档位不再跟着门的结论走，否则门一关编码就退回单核串行）。两次都在
        # spawn 之前发生。
        self.assertEqual(self.order, ["probe", "probe", "spawn"])
        self.assertEqual(videos, {"front": "front.mp4"})
        self.assertIsNone(native)
        self.assertEqual(error, "")
        self.assertTrue(self.ctx["finalize_gate"]["gated"])
        self.assertEqual(self.ctx["finalize_timeline"]["rc"], 0)
        # 空闲探针默认不绑核，三路串行。
        self.assertIsNone(self.ctx["finalize_timeline"]["cpuset"])
        self.assertIs(self.ctx["finalize_timeline"]["parallel"], False)


class FinalizeResourceTierTest(unittest.TestCase):
    """让路失败时的资源档：单线程 + 绑核，把最坏干扰钉在 ~1 核。

    现场实测：不给空闲窗时收尾进程仍吃 1.4–2.8 核（x264 自开线程，
    cv2.setNumThreads 管不住），于是那几轮首 cycle superseded 又回到 48–68。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.saved_inflight = recordings._finalize_inflight
        recordings._finalize_inflight = 0
        self.addCleanup(self._restore)
        self.ctx = {"task_id": "run-tier", "record_video": True,
                    "instruction": "t", "started_ms": 1}
        self.envs = []

    def _restore(self):
        recordings._finalize_inflight = self.saved_inflight

    def _run_finalize(self, idle_probe):
        result_path = {"value": None, "parallel": True}

        class _FakeProc:
            returncode = 0
            pid = 4242

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                with open(result_path["value"], "w", encoding="utf-8") as handle:
                    json.dump({"videos": {"front": "f.mp4"},
                               "native_episode": None, "error": "",
                               "cpuset": "10", "sched": "idle",
                               # 子进程如实回报父进程给的档位（不是自己编的）。
                               "parallel": result_path["parallel"]}, handle)
                return 0

            def kill(self):
                pass

        def fake_popen(argv, **kwargs):
            env = kwargs.get("env") or {}
            self.envs.append(env)
            result_path["value"] = argv[3]
            result_path["parallel"] = (
                env.get("CEREBELLUM_FINALIZE_PARALLEL_CAMERAS") == "1")
            return _FakeProc()

        with (mock.patch.object(recordings, "_finalize_sweep_done", True),
              mock.patch.object(recordings.subprocess, "Popen", fake_popen)):
            recordings._encode_videos_in_subprocess(
                self.tmp.name, [], self.ctx, 2, idle_probe=idle_probe)

    def test_idle_window_honours_opt_in_parallel_encoding(self):
        with (mock.patch.object(recordings, "_FINALIZE_CPUSET", "10"),
              mock.patch.object(recordings, "_FINALIZE_PARALLEL_CAMERAS", True)):
            self._run_finalize(lambda: 99.0)  # 空闲窗
        env = self.envs[0]
        self.assertEqual(env.get("CEREBELLUM_FINALIZE_THREADS"),
                         str(recordings._FINALIZE_THREADS_IDLE))
        # 空闲档默认不钉核：老的忙档绑核值不得泄漏进门内。
        self.assertNotIn("CEREBELLUM_FINALIZE_CPUSET", env)
        self.assertEqual(env.get("CEREBELLUM_FINALIZE_PARALLEL_CAMERAS"), "1")
        timeline = self.ctx["finalize_timeline"]
        self.assertEqual(timeline["threads"], recordings._FINALIZE_THREADS_IDLE)
        self.assertIsNone(timeline["cpuset"])
        self.assertIs(timeline["parallel"], True)
        self.assertEqual(timeline["scheduler"], "idle")   # SCHED_IDLE 仍生效
        self.assertIn("yield", timeline)

    def test_idle_tier_honours_a_wider_cpuset_when_configured(self):
        """放开不等于失控：想留几颗核给别的进程时，空闲档可以配更宽的绑核。"""
        with mock.patch.object(recordings, "_FINALIZE_CPUSET_IDLE", "2-4"):
            self._run_finalize(lambda: 99.0)
        env = self.envs[0]
        self.assertEqual(env.get("CEREBELLUM_FINALIZE_CPUSET"), "2-4")
        self.assertEqual(self.ctx["finalize_timeline"]["cpuset"], "2-4")

    def test_no_idle_window_pins_to_one_core(self):
        with mock.patch.object(recordings, "_FINALIZE_CPUSET", "10"):
            with mock.patch.object(recordings, "_FINALIZE_BACKLOG_MAX", 0):
                # backlog 超过阀门 → 门被跳过（reason=backlog=…）
                self._run_finalize(lambda: 0.0)
        env = self.envs[0]
        self.assertEqual(env.get("CEREBELLUM_FINALIZE_THREADS"),
                         str(recordings._FINALIZE_THREADS_BUSY))
        self.assertEqual(env.get("CEREBELLUM_FINALIZE_CPUSET"), "10")
        self.assertEqual(env.get("CEREBELLUM_FINALIZE_PARALLEL_CAMERAS"), "0")
        timeline = self.ctx["finalize_timeline"]
        self.assertEqual(timeline["cpuset"], "10")
        self.assertIs(timeline["parallel"], False)

    def test_idle_window_defaults_to_serial_single_thread_encoding(self):
        self._run_finalize(lambda: 99.0)
        self.assertEqual(self.envs[0].get("CEREBELLUM_FINALIZE_THREADS"), "1")
        self.assertEqual(
            self.envs[0].get("CEREBELLUM_FINALIZE_PARALLEL_CAMERAS"), "0")
        self.assertIs(self.ctx["finalize_timeline"]["parallel"], False)


class FinalizeCpusetParseTest(unittest.TestCase):
    """多核绑核写法解析（2026-09-12）：只吃单核的时代结束了。"""

    def test_single_cpu(self):
        self.assertEqual(record_finalize._parse_cpuset("10"), {10})

    def test_range(self):
        self.assertEqual(record_finalize._parse_cpuset("2-5"), {2, 3, 4, 5})

    def test_list_with_range(self):
        self.assertEqual(record_finalize._parse_cpuset("0,2-3,7"),
                         {0, 2, 3, 7})

    def test_garbage_is_ignored(self):
        for raw in ("", "  ", "abc", "5-2", "1,,x"):
            self.assertIsNone(record_finalize._parse_cpuset(raw))

    def test_worker_side_parallel_flag_follows_the_env(self):
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_FINALIZE_PARALLEL_CAMERAS": "0"}):
            self.assertFalse(record_finalize._parallel_cameras())
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_FINALIZE_PARALLEL_CAMERAS": "1"}):
            self.assertTrue(record_finalize._parallel_cameras())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_FINALIZE_PARALLEL_CAMERAS", None)
            self.assertFalse(record_finalize._parallel_cameras())

    def test_apply_is_a_noop_without_the_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_FINALIZE_CPUSET", None)
            self.assertIsNone(record_finalize._apply_cpuset())

    def test_yield_stats_and_active_seconds_land_in_the_timeline(self):
        """挂起时长要从 duration_s 里单列出来：否则「收尾变慢」看着像卡死。"""
        ctx = {"task_id": "run-t"}
        recordings._finish_finalize_window(
            ctx, time.monotonic() - 10.0, None, threads=1, cpuset="10",
            cpuset_applied=10, scheduler="idle",
            yield_stats={"enabled": True, "stops": 3, "resumes": 3,
                         "paused_s": 4.0, "resume_s": 6.0})
        timeline = ctx["finalize_timeline"]
        self.assertGreaterEqual(timeline["duration_s"], 10.0)
        self.assertAlmostEqual(
            timeline["duration_s"] - timeline["active_s"], 4.0, places=1)
        self.assertEqual(timeline["yield"]["stops"], 3)


class EnvFlagTest(unittest.TestCase):
    """env 布尔开关（2026-09-12）。

    现场踩过的坑：常数写成 str(os.environ.get(...)).strip().lower() not in (...)
    时，续行反斜杠一丢就变成 str(bool) —— 恒为真、env 完全失效，而且没有任何
    报错。所以解析本身要有单测，别只测调用方。
    """

    def test_missing_and_blank_take_the_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XR_FLAG", None)
            self.assertFalse(recordings._env_flag("XR_FLAG"))
            self.assertTrue(recordings._env_flag("XR_FLAG", default=True))
            os.environ["XR_FLAG"] = "   "
            self.assertTrue(recordings._env_flag("XR_FLAG", default=True))
            self.assertFalse(recordings._env_flag("XR_FLAG", default=False))

    def test_false_spellings(self):
        for raw in ("0", "false", "False", "NO", "off", "OFF"):
            with mock.patch.dict(os.environ, {"XR_FLAG": raw}):
                self.assertFalse(recordings._env_flag("XR_FLAG", default=True),
                                 raw)

    def test_true_spellings(self):
        for raw in ("1", "true", "yes", "on", "2"):
            with mock.patch.dict(os.environ, {"XR_FLAG": raw}):
                self.assertTrue(recordings._env_flag("XR_FLAG"), raw)

    def test_parallel_constant_is_a_bool_built_from_the_helper(self):
        src = (PLATFORM_DIR / "recordings.py").read_text(encoding="utf-8")
        self.assertIn("_FINALIZE_PARALLEL_CAMERAS = _env_flag(", src)
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_FINALIZE_PARALLEL_CAMERAS": "0"}):
            self.assertFalse(recordings._env_flag(
                "CEREBELLUM_FINALIZE_PARALLEL_CAMERAS", default=True))


class FinalizeYieldTest(unittest.TestCase):
    """活动 run 期间必须把收尾编码子进程挂起，空闲后放行（2026-09-11 四测根因）。

    门拦不住「已开跑的编码」：实测单次收尾 96–298 s（flock 排队 + 编码），操作员
    30–60 s 一轮，于是编码在整个连跑期 100% 在跑。那几轮发布台账：
    publish_p95 0.7→7.5 ms、superseded 2%→27%、发布线程 runqueue 等待
    75→1065 ms/2 s（≈半个 chunk 没拿到 CPU）。机械臂的表现就是「高频率走走停
    停、像掉帧」。本组钉死挂起/放行语义与「绝不留子进程在 STOP 态」。
    """

    class _Proc:
        def __init__(self, rc=None):
            self.pid = 4242
            self.returncode = rc

        def poll(self):
            return self.returncode

    def setUp(self):
        self.kills = []
        patcher = mock.patch.object(
            recordings.os, "kill",
            lambda pid, sig: self.kills.append((pid, sig)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _yielder(self, probe, *, resume_s=6.0, proc=None, enabled=True):
        return recordings._FinalizeYielder(
            proc if proc is not None else self._Proc(), probe,
            poll_s=0.01, resume_s=resume_s, enabled=enabled)

    @staticmethod
    def _eventually(predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def test_busy_run_suspends_the_encoder(self):
        yielder = self._yielder(lambda: 0.0).start()
        self.assertTrue(self._eventually(lambda: yielder.stops == 1))
        self.assertEqual(self.kills, [(4242, recordings.signal.SIGSTOP)])
        self.assertTrue(yielder.paused)
        yielder.stop()

    def test_stop_never_leaves_the_child_suspended(self):
        """父进程退出前必须 SIGCONT：否则子进程永远停在 T 态并攥着 flock。"""
        yielder = self._yielder(lambda: 0.0).start()
        self.assertTrue(self._eventually(lambda: yielder.stops == 1))
        yielder.stop()
        self.assertFalse(yielder.paused)
        self.assertEqual(self.kills[-1], (4242, recordings.signal.SIGCONT))

    def test_idle_platform_is_never_suspended(self):
        yielder = self._yielder(lambda: 99.0).start()
        time.sleep(0.2)
        yielder.stop()
        self.assertEqual(yielder.stops, 0)
        self.assertEqual(yielder.paused_s(), 0.0)

    def test_resume_only_after_the_resume_window(self):
        """迟滞：空闲但不足 resume_s 秒不放行，免得 8–30 s 连跑节奏反复停/放。"""
        quiet = {"value": 0.0}
        yielder = self._yielder(lambda: quiet["value"], resume_s=6.0).start()
        self.assertTrue(self._eventually(lambda: yielder.stops == 1))
        quiet["value"] = 3.0  # 刚停下来 3 s：不够
        time.sleep(0.2)
        self.assertTrue(yielder.paused)
        self.assertEqual(yielder.resumes, 0)
        quiet["value"] = 30.0
        self.assertTrue(self._eventually(lambda: yielder.resumes == 1))
        self.assertFalse(yielder.paused)
        self.assertGreater(yielder.paused_s(), 0.0)
        yielder.stop()

    def test_broken_probe_never_suspends_forever(self):
        """判据坏了就当空闲：不能因为探针异常把收尾永久冻住。"""
        def probe():
            raise RuntimeError("state lock poisoned")

        yielder = self._yielder(probe).start()
        time.sleep(0.2)
        yielder.stop()
        self.assertEqual(yielder.stops, 0)
        self.assertGreater(yielder.probe_errors, 0)

    def test_finished_child_is_not_signalled(self):
        yielder = self._yielder(lambda: 0.0, proc=self._Proc(rc=0)).start()
        time.sleep(0.2)
        yielder.stop()
        self.assertEqual(yielder.stops, 0)

    def test_no_probe_keeps_the_yielder_off(self):
        yielder = recordings._FinalizeYielder(self._Proc(), None, enabled=True)
        yielder.start()
        self.assertFalse(yielder.enabled)
        self.assertFalse(yielder.stats()["enabled"])
        self.assertEqual(yielder.stops, 0)


class FinalizeLockBeforeHeavyInitTest(unittest.TestCase):
    """串行闸必须排在 cv2/线程/绑核之前：等待中的收尾子进程要尽量轻。

    2026-09-11 现场 PSI：finalize 进程数峰值 8（都在子进程里抢 flock），宿主
    14GB 内存只剩 300MB、swap 用满。锁是在子进程里抢的，所以「先排队再 import
    cv2」能把等待者的 RSS 从数百 MB 压到一个裸解释器。
    """

    def test_slot_is_acquired_before_cv2_and_thread_setup(self):
        import record_finalize

        order = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        job_path = os.path.join(tmp.name, "job.json")
        with open(job_path, "w", encoding="utf-8") as handle:
            json.dump({"package_dir": tmp.name, "task_id": "run-lock",
                       "samples": [], "record_video": False}, handle)

        def _slot(package_dir):
            order.append("slot")
            return None, False  # 开不了锁文件：照跑，不因此失败

        with mock.patch.object(record_finalize, "_apply_memory_cap", return_value=None), \
             mock.patch.object(record_finalize, "_renice",
                               lambda: order.append("renice") or "idle"), \
             mock.patch.object(record_finalize, "_acquire_finalize_slot", _slot), \
             mock.patch.object(record_finalize, "_limit_threads",
                               lambda: order.append("threads") or 1), \
             mock.patch.object(record_finalize, "_apply_cpuset",
                               lambda: order.append("cpuset") or None):
            record_finalize.main(["record_finalize.py", job_path,
                                  os.path.join(tmp.name, "result.json")])

        self.assertEqual(order, ["renice", "slot", "threads", "cpuset"])


class AutoHomeAbandonTest(unittest.TestCase):
    """自动归零只在「别的 run 接管了」时放弃——空闲/自己收尾都必须照常归零。

    2026-09-11 回归回顾：判据一度是 _launch_idle_s() == 0，而归零线程恰恰是在
    run 线程 finally、_run_lock 释放**之前**拉起的 → 每次自动归零都被判成「新任务
    接管」，关节归零整体不触发（现场日志连出三行 auto-home abandoned）。
    """

    def setUp(self):
        self._saved_active = server._active.get("task_id")
        self.addCleanup(self._restore)

    def _restore(self):
        server._active["task_id"] = self._saved_active

    def _stub(self, ok=True):
        response = SimpleNamespace(ok=ok, error="", request_id="p")
        return SimpleNamespace(ReturnHome=mock.Mock(return_value=response))

    def _call(self, task_id, stub, **kw):
        with mock.patch.object(server, "_settings_snapshot", return_value={}), \
             mock.patch.object(server.motion_client, "stub", return_value=stub):
            return server._motion_return_home(task_id, **kw)

    def test_homing_runs_while_idle(self):
        server._active["task_id"] = None  # 空闲：上一个 run 已收尾
        stub = self._stub()
        info = self._call("run-x", stub, abandon_on_new_run=True)
        self.assertTrue(info["ok"])
        stub.ReturnHome.assert_called_once()

    def test_homing_runs_while_its_own_run_is_tearing_down(self):
        # 归零是在自己这个 run 的 finally 里拉起的：active 仍是自己 → 不放弃。
        server._active["task_id"] = "run-x"
        stub = self._stub()
        info = self._call("run-x", stub, abandon_on_new_run=True)
        self.assertTrue(info["ok"])
        stub.ReturnHome.assert_called_once()

    def test_homing_yields_when_another_run_took_over(self):
        server._active["task_id"] = "run-next"
        stub = self._stub()
        info = self._call("run-x", stub, abandon_on_new_run=True)
        self.assertFalse(info["ok"])
        self.assertIn("took over", info["error"])
        stub.ReturnHome.assert_not_called()

    def test_manual_home_never_abandons(self):
        server._active["task_id"] = "run-next"
        stub = self._stub()
        info = self._call("manual-abc", stub)  # 手动：不带开关
        self.assertTrue(info["ok"])
        stub.ReturnHome.assert_called_once()

    def test_run_took_over_predicate(self):
        server._active["task_id"] = None
        self.assertFalse(server._run_took_over("run-x"))
        server._active["task_id"] = "run-x"
        self.assertFalse(server._run_took_over("run-x"))
        server._active["task_id"] = "run-y"
        self.assertTrue(server._run_took_over("run-x"))


class LaunchIdleProbeTest(unittest.TestCase):
    """server._launch_idle_s：收尾让路门唯一的空闲判据。"""

    def setUp(self):
        self._saved_release = server._last_run_release_mono
        self._saved_active = server._active.get("task_id")
        self.addCleanup(self._restore)
        server._active["task_id"] = None

    def _restore(self):
        server._last_run_release_mono = self._saved_release
        server._active["task_id"] = self._saved_active
        if server._run_lock.locked():
            server._run_lock.release()

    def test_never_ran_is_infinite_idle(self):
        server._last_run_release_mono = 0.0
        self.assertEqual(server._launch_idle_s(), float("inf"))

    def test_active_run_reads_as_busy(self):
        server._last_run_release_mono = time.monotonic() - 60.0
        server._active["task_id"] = "run-busy"
        self.assertEqual(server._launch_idle_s(), 0.0)

    def test_held_lock_reads_as_busy(self):
        server._last_run_release_mono = time.monotonic() - 60.0
        server._active["task_id"] = None
        self.assertTrue(server._run_lock.acquire(blocking=False))
        self.assertEqual(server._launch_idle_s(), 0.0)
        server._run_lock.release()

    def test_release_helper_stamps_the_clock(self):
        server._last_run_release_mono = 0.0
        server._run_lock.acquire()
        server._release_run_lock()
        self.assertFalse(server._run_lock.locked())
        self.assertGreater(server._last_run_release_mono, 0.0)
        self.assertLess(server._launch_idle_s(), 1.0)


if __name__ == "__main__":
    unittest.main()
