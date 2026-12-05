# -*- coding: utf-8 -*-
"""human_watcher.py integration tests — subprocess runs over the real CLI.

Focus: the unified 停机权 (enforce-stop) semantics for the human judge layer
(contract §4.1). The watcher process is lightweight (stdlib + local mail.py), so
we spawn it with temp sentinels and inspect the resulting mails / sentinel writes.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLATFORM = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM))
import data_sources.json_store as json_store

HUMAN_WATCHER = PLATFORM / "human_watcher.py"


def _wait(predicate, timeout=8.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class _Run:
    """Spawn human_watcher against a temp working directory."""

    def __init__(self, tc, *extra_args):
        self.tc = tc
        tmp = tempfile.TemporaryDirectory()
        tc.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stop_file = self.root / "stop"
        self.verdict_file = self.root / "verdict.json"
        self.marker = self.root / "marker.json"
        self.log_file = self.root / "watcher.log"
        self.outbox = self.root / "mail.jsonl"
        self.vla_log = self.root / "vla.log"
        self.exit_json = self.root / "exit.json"
        self.assist_file = self.root / "human-assist.json"
        cmd = [
            sys.executable, str(HUMAN_WATCHER), "拿起红球",
            "--task-id", "t-human-test",
            "--stop-file", str(self.stop_file),
            "--verdict-file", str(self.verdict_file),
            "--result-marker", str(self.marker),
            "--vla-exit-file", str(self.exit_json),
            "--vla-log", str(self.vla_log),
            "--mail-outbox", str(self.outbox),
            "--human-assist-file", str(self.assist_file),
            *extra_args,
        ]
        with self.log_file.open("w", encoding="utf-8") as handle:
            self.proc = subprocess.Popen(
                cmd, stdout=handle, stderr=subprocess.STDOUT,
                env={**os.environ, "CEREBELLUM_BRAIN_URL": ""},  # no brain -> outbox is the channel
            )
        tc.addCleanup(self._kill)

    def _kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def wait_exit(self, timeout=8.0):
        self.proc.wait(timeout=timeout)
        return self.proc.returncode

    def drop_verdict(self, state, at=None):
        self.verdict_file.write_text(
            json.dumps({"verdict": state, "note": "",
                        "at": at if at is not None else time.time()}),
            encoding="utf-8")

    def drop_server_verdict(self, state, streak, step=None, at=None, advance=None,
                            correction_episode=None):
        """Mirror the platform's _verdict_payload drop: streak counts consecutive
        same-direction clicks within the SAME plan step; a step change resets it.
        The watcher must trust this bookkeeping instead of recounting locally.
        advance = 服务端快速连击路径已就地同步推进的台账（watcher 据此补事件
        台账、不二次 advance）；correction_episode = 服务端按 plan 文件权威读数
        落的判定目标纠偏章（纠偏目标的点击消费侧据此走陈票门）。"""
        payload = {"verdict": state, "note": "",
                   "at": at if at is not None else time.time(),
                   "clicks": streak, "streak": streak, "step": step}
        if advance is not None:
            payload["advance"] = advance
        if correction_episode is not None:
            payload["correction_episode"] = correction_episode
        json_store.write_json(self.verdict_file, payload)

    def drop_assist(self, action, note="", streak=1, need=1, confirmed=True,
                    correction_episode=None, triggered_at=None, confirmed_at=None,
                    pending_reason=False, cancelled_pending_reason=False,
                    cancelled_action=None, cancelled_at=None):
        payload = {"action": action, "note": note, "at": time.time(),
                   "streak": streak, "need": need, "confirmed": confirmed,
                   "pending_reason": pending_reason}
        if correction_episode is not None:
            payload["correction_episode"] = correction_episode
        if triggered_at is not None:
            payload["triggered_at_unix_ms"] = triggered_at
        if confirmed_at is not None:
            payload["confirmed_at_unix_ms"] = confirmed_at
        if cancelled_pending_reason:
            payload["cancelled_pending_reason"] = True
            payload["cancelled_action"] = cancelled_action
            payload["cancelled_at_unix_ms"] = cancelled_at
        json_store.write_json(self.assist_file, payload)

    def touch_stop(self, reason=""):
        self.stop_file.write_text(reason, encoding="utf-8")

    def mails(self):
        if not self.outbox.exists():
            return []
        return [json.loads(line) for line in self.outbox.read_text(encoding="utf-8").splitlines() if line.strip()]

    def events(self):
        text = self.log_file.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]


class HumanWatcherEnforceTests(unittest.TestCase):
    def test_watcher_states_is_a_declared_platform_argument(self):
        run = _Run(self, "--watcher-states", "complete,mistake,error")
        self.assertTrue(_wait(lambda: any(
            event.get("phase") == "watcher_start" for event in run.events())))
        run.touch_stop("test complete")
        self.assertEqual(run.wait_exit(), 0)
        self.assertFalse(any(
            event.get("phase") == "human_args_ignored" for event in run.events()))

    def test_enforced_click_touches_sentinel_and_reports_human(self):
        run = _Run(self, "--enforce-stop")
        run.drop_verdict("complete")
        self.assertEqual(run.wait_exit(), 0)
        self.assertTrue(run.stop_file.exists(), "停机权开：点击必须落 stop 哨兵")
        [env] = run.mails()
        self.assertEqual(env["event"], "task_result")
        self.assertEqual(env["verdict"], "complete")
        self.assertEqual(env["stopped_by"], "human")
        phases = [e["phase"] for e in run.events()]
        self.assertIn("watcher_stop", phases)
        stop_events = [e for e in run.events() if e["phase"] == "watcher_stop"]
        self.assertTrue(stop_events[0]["enforced"])

    def test_error_click_with_note_records_reason_everywhere(self):
        """「判定失败」弹窗的原因（note）必须穿透到判定记录：watcher_judge /
        watcher_stop 事件的 reason、终局邮件的 reason——和 Link 判定记录同构，
        complete 无需原因（前端只给 error 弹原因框）。"""
        run = _Run(self, "--enforce-stop")
        reason = "抓错了对象：把苹果放进了红色盘子"
        run.verdict_file.write_text(
            json.dumps({"verdict": "error", "note": reason, "at": time.time()}),
            encoding="utf-8")
        self.assertEqual(run.wait_exit(), 0)
        judge_events = [e for e in run.events() if e["phase"] == "watcher_judge"]
        self.assertEqual(len(judge_events), 1)
        self.assertEqual(judge_events[0]["state"], "error")
        self.assertEqual(judge_events[0]["reason"], reason)
        stop_events = [e for e in run.events() if e["phase"] == "watcher_stop"]
        self.assertEqual(stop_events[0]["reason"], reason)
        [env] = run.mails()
        self.assertEqual(env["verdict"], "error")
        self.assertEqual(env["reason"], reason)
        self.assertIn(reason, env["report"])


    def test_shadow_click_records_only_and_run_ends_on_budget(self):
        run = _Run(self, "--no-enforce-stop")
        run.drop_verdict("error")
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_stop" for e in run.events())))
        self.assertFalse(run.stop_file.exists(), "影子模式：点击不得落 stop 哨兵")
        self.assertTrue(run.proc.poll() is None, "影子模式：点击后 watcher 进程继续等待物理收尾")
        # Physical end: sentinel appears (budget reap — empty text).
        run.touch_stop("")
        self.assertEqual(run.wait_exit(), 0)
        [env] = run.mails()
        self.assertEqual(env["verdict"], "error", "邮件携带人工判定")
        self.assertNotEqual(env["stopped_by"], "human")
        self.assertEqual(env["stopped_by"], "budget")
        self.assertIn("仅判定未停机", env["reason"])
        stop_events = [e for e in run.events() if e["phase"] == "watcher_stop"]
        self.assertFalse(stop_events[0]["enforced"])

    def test_terminate_beats_enforced_click(self):
        # Sentinel with reason BEFORE any click: no verdict → incomplete mail,
        # stopped_by=terminate; clicking afterwards must not resurrect.
        run = _Run(self, "--enforce-stop")
        run.touch_stop("手动终止测试")
        self.assertEqual(run.wait_exit(), 0)
        [env] = run.mails()
        self.assertEqual(env["verdict"], "incomplete")
        self.assertEqual(env["stopped_by"], "terminate")
        self.assertEqual(env["reason"], "手动终止测试")


class HumanWatcherConfirmNTests(unittest.TestCase):
    """连判确认（--confirm-n，与 Link/Guard 同一语义）：连续 N 次同向点击才确认，
    换向清零重计。默认 1 = 点击即确认（既有测试覆盖）。"""

    def test_confirm_n_two_requires_two_same_direction_clicks(self):
        run = _Run(self, "--enforce-stop", "--confirm-n", "2")
        run.drop_verdict("complete", at=1.0)
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_candidate" for e in run.events())))
        self.assertFalse(run.stop_file.exists(), "第一次点击只是候选，不得落哨兵")
        self.assertTrue(run.proc.poll() is None, "未满连击：watcher 继续运行")
        run.drop_verdict("complete", at=2.0)
        self.assertEqual(run.wait_exit(), 0)
        self.assertTrue(run.stop_file.exists(), "连击满 2：落实停机权")
        stop_events = [e for e in run.events() if e["phase"] == "watcher_stop"]
        self.assertEqual(stop_events[0]["streak"], 2)
        self.assertEqual(stop_events[0]["need"], 2)
        [env] = run.mails()
        self.assertEqual(env["verdict"], "complete")
        self.assertEqual(env["stopped_by"], "human")

    def test_direction_change_resets_streak(self):
        run = _Run(self, "--enforce-stop", "--confirm-n", "2")
        run.drop_verdict("complete", at=1.0)
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_candidate" for e in run.events())))
        run.drop_verdict("error", at=2.0)
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_streak_reset" for e in run.events())))
        time.sleep(0.5)
        self.assertFalse(run.stop_file.exists(), "换向清零：不允许用旧连击直接确认")
        candidates = [e for e in run.events() if e["phase"] == "watcher_candidate"]
        self.assertEqual(candidates[-1]["state"], "error")
        self.assertEqual(candidates[-1]["streak"], 1)
        run.drop_verdict("error", at=3.0)
        self.assertEqual(run.wait_exit(), 0)
        self.assertTrue(run.stop_file.exists())
        [env] = run.mails()
        self.assertEqual(env["verdict"], "error")

    def test_server_streak_drop_confirms_in_one_click(self):
        # 服务端记账的 drop（streak 已按「同向同子步续击」累计）：watcher 直接采用而
        # 非本地重数——一次投递 streak=2 即满足 confirm_n=2。
        run = _Run(self, "--enforce-stop", "--confirm-n", "2")
        run.drop_server_verdict("complete", streak=2, step=1)
        self.assertEqual(run.wait_exit(), 0)
        self.assertTrue(run.stop_file.exists(), "信任服务端连击记账：streak=2 单次投递即确认")
        stop_events = [e for e in run.events() if e["phase"] == "watcher_stop"]
        self.assertEqual(stop_events[0]["streak"], 2)
        self.assertEqual(stop_events[0]["need"], 2)

    def test_server_step_advance_resets_streak(self):
        # 回归（面板卡死 bug）：plan 推进后服务端对下一步清零重计（drop 的 step 变化、
        # streak 回到 1）。若 watcher 本地重数，两个连续 complete drop 会被误算成凑满
        # 2 连击而确认/推进——信任服务端记账后第二个 drop 只能算新子步的 1/2 候选。
        run = _Run(self, "--enforce-stop", "--confirm-n", "2")
        run.drop_server_verdict("complete", streak=1, step=1, at=1.0)
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_candidate" for e in run.events())))
        run.drop_server_verdict("complete", streak=1, step=2, at=2.0)
        self.assertTrue(_wait(lambda: len(
            [e for e in run.events() if e["phase"] == "watcher_candidate"]) >= 2))
        time.sleep(0.5)
        self.assertFalse(run.stop_file.exists(), "换步清零重计：不得用连续 complete drop 凑出确认")
        candidates = [e for e in run.events() if e["phase"] == "watcher_candidate"]
        self.assertEqual(candidates[-1]["streak"], 1)
        self.assertTrue(run.proc.poll() is None, "未达到新子步的连击数：watcher 必须继续等待")


class HumanWatcherVlaStatusTests(unittest.TestCase):
    """The human head reports the SAME VLA-activity block as watcher.py — cycle
    counts / last phase from the motion_loop log tail, not just the exit rc."""

    def test_mail_vla_block_carries_log_activity(self):
        run = _Run(self, "--enforce-stop")
        # motion_loop-style JSONL phase lines: 3 validated, 2 completed.
        run.vla_log.write_text("".join(
            json.dumps({"phase": ph, "cycle": i}) + "\n"
            for i, ph in enumerate(
                ["cycle_validated", "cycle_complete"] * 2 + ["cycle_validated"], 1)
        ), encoding="utf-8")
        run.drop_verdict("complete")
        self.assertEqual(run.wait_exit(), 0)
        [env] = run.mails()
        vla = env["vla"]
        self.assertTrue(vla["available"])
        self.assertEqual(vla["cycles_validated"], 3)
        self.assertEqual(vla["cycles_completed"], 2)
        self.assertEqual(vla["last_phase"], "cycle_validated")
        self.assertIn("cycle_complete×2", env["report"], "report 同样引用 VLA 活动一行")

    def test_vla_exit_with_error_tail_attributes_vla_exit(self):
        # VLA loop died on the control link (rc=0 but a traceback in the tail);
        # the human never clicked: stopped_by must be vla_exit, not budget.
        run = _Run(self, "--enforce-stop")
        run.vla_log.write_text(
            json.dumps({"phase": "cycle_validated", "cycle": 1}) + "\n"
            "Traceback (most recent call last):\n"
            "  File \"x.py\", line 1, in <module>\n"
            "RuntimeError: No recent end_pose data available\n",
            encoding="utf-8")
        run.exit_json.write_text(
            json.dumps({"rc": 0, "exited_at": time.time()}), encoding="utf-8")
        run.touch_stop("")  # budget reap sentinel — the run ends unjudged
        self.assertEqual(run.wait_exit(), 0)
        [env] = run.mails()
        self.assertEqual(env["stopped_by"], "vla_exit",
                         "rc=0 但日志尾有 traceback:必须归因 VLA/控制链路，而非预算")
        self.assertIn("RuntimeError", env["vla"]["error_tail"])
        self.assertIn("No recent end_pose data available", env["reason"])


class HumanWatcherStepMailTests(unittest.TestCase):
    """逐步复核通道（§4.2.5.1）：人工确认完成非末步 = 推进 + 非终局 task_step 邮件;
    默认关时只有推进事件，没有邮件。"""

    def _make_plan(self, steps=("抓香蕉", "放进碗")):
        import plan as P  # noqa: PLC0415
        plan_root = tempfile.TemporaryDirectory()
        self.addCleanup(plan_root.cleanup)
        plan_path = str(Path(plan_root.name) / "plan.json")
        P.create(plan_path, task="总目标", instructions=list(steps),
                 has_motion=True)
        return plan_path

    def test_confirmed_complete_on_non_last_step_mails_task_step(self):
        run = _Run(self, "--enforce-stop", "--step-mail",
                   "--plan-file", self._make_plan())
        run.drop_verdict("complete")
        # 非末步:推进,不终局 —— 进程仍在跑,然后终局用 stop 哨兵收尾。
        ok = _wait(lambda: any(m.get("event") == "task_step" for m in run.mails()))
        self.assertTrue(ok, "推进点应产生一封 task_step 非终局邮件")
        [step_mail] = [m for m in run.mails() if m.get("event") == "task_step"]
        self.assertEqual(
            (step_mail["completed_step"], step_mail["next_step"], step_mail["total"]),
            (1, 2, 2))
        self.assertEqual(step_mail["completed_instruction"], "抓香蕉")
        self.assertNotIn("verdict", step_mail, "非终局邮件不得带终局 verdict 字段")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_off_by_default_no_step_mail(self):
        run = _Run(self, "--enforce-stop", "--plan-file", self._make_plan())
        run.drop_verdict("complete")
        ok = _wait(lambda: any(
            e["phase"] == "watcher_step_advance" for e in run.events()))
        self.assertTrue(ok, "确认完成应推进子步")
        self.assertEqual(
            [m for m in run.mails() if m.get("event") == "task_step"], [],
            "默认关时不发 task_step")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_server_sync_advanced_drop_skips_local_advance(self):
        """快速连击路径：/verdict 已就地同步推进（plan 文件在投递 drop 前已被
        服务端改写），drop 带 advance 台账——watcher 不得二次 advance（否则
        会步进两步），但要照常补 watcher_step_advance 事件与 task_step 邮件。"""
        import plan as P  # noqa: PLC0415
        plan_path = self._make_plan()
        # 模拟服务端同步推进：plan 文件先行推进（步 1 → 2）。
        plan = P.load(plan_path)
        P.advance(plan_path, plan)
        self.assertEqual(P.load(plan_path)["active"], 2)
        run = _Run(self, "--enforce-stop", "--step-mail",
                   "--plan-file", plan_path)
        run.drop_server_verdict("complete", streak=1, step=1, advance={
            "completed_id": 1, "completed_instruction": "抓香蕉",
            "completed_corrections": 0,
            "next_id": 2, "next_instruction": "放进碗", "total": 2,
        })
        ok = _wait(lambda: any(m.get("event") == "task_step" for m in run.mails()))
        self.assertTrue(ok, "服务端已推进的 drop 也必须有 task_step 邮件")
        [step_mail] = [m for m in run.mails() if m.get("event") == "task_step"]
        self.assertEqual(
            (step_mail["completed_step"], step_mail["next_step"], step_mail["total"]),
            (1, 2, 2))
        self.assertEqual(step_mail["completed_instruction"], "抓香蕉")
        # 红线：watcher 没有二次推进（已经在第 2 步，若再 advance 就变终局）。
        self.assertEqual(P.load(plan_path)["active"], 2)
        adv = [e for e in run.events() if e.get("phase") == "watcher_step_advance"]
        self.assertEqual(len(adv), 1)
        self.assertEqual((adv[0]["completed_step"], adv[0]["step"]), (1, 2))
        self.assertEqual(adv[0]["instruction"], "放进碗")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_lost_ledger_window_no_double_advance(self):
        """两段写窗口事故回放（run-0566bb90b5aa）：服务端 confirmed 裸 drop 与
        advance 台账覆写非原子——50ms 轮询插进窗口时会读到「无台账」版本，但
        此时 plan 文件已被服务端同步推进。watcher 必须带 ledger_lost_recovered
        补事件、绝不二次 advance，否则一条指令吃两条（双击确认 1→3）。3 步
        plan 验证：窗口 drop（step=1）→ 只补 1→2；随后正常判定逐步推进。"""
        import plan as P  # noqa: PLC0415
        plan_path = self._make_plan(("抓香蕉", "放进碗", "回零位"))
        # 模拟服务端同步推进已落（plan 文件：步 1 → 2），但台账丢失的 drop。
        plan = P.load(plan_path)
        P.advance(plan_path, plan)
        self.assertEqual(P.load(plan_path)["active"], 2)
        run = _Run(self, "--enforce-stop", "--step-mail",
                   "--plan-file", plan_path)
        run.drop_server_verdict("complete", streak=1, step=1)  # 无 advance 台账
        ok = _wait(lambda: any(
            e.get("phase") == "watcher_step_advance"
            and e.get("ledger_lost_recovered") for e in run.events()))
        self.assertTrue(ok, "窗口 drop 应经对账防线补 ledger_lost_recovered 事件")
        adv = [e for e in run.events() if e.get("phase") == "watcher_step_advance"]
        self.assertEqual(len(adv), 1)
        self.assertEqual((adv[0]["completed_step"], adv[0]["step"]), (1, 2))
        self.assertEqual(adv[0]["instruction"], "放进碗")
        # 红线：watcher 没有二次推进（否则 active=3，一条指令吃两条）。
        self.assertEqual(P.load(plan_path)["active"], 2)
        # 继续正常判定：步 2 完成 → advance 2→3（末步）；步 3 完成 → 终局。
        run.drop_server_verdict("complete", streak=1, step=2)
        ok = _wait(lambda: any(
            (e.get("phase") == "watcher_step_advance"
             and e.get("completed_step") == 2 and e.get("step") == 3)
            for e in run.events()))
        self.assertTrue(ok, "步 2 确认应推进到步 3")
        self.assertEqual(P.load(plan_path)["active"], 3)
        run.drop_server_verdict("complete", streak=1, step=3)
        self.assertEqual(run.wait_exit(), 0)


class HumanWatcherCorrectionTests(unittest.TestCase):
    """人工纠偏操作台（§4.2）：/correction drop → watcher 写 pending/fill/clear
    overlay（plan 单写者），运动环据此悬停/热切换。"""

    def _make_run(self):
        import plan as P  # noqa: PLC0415
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plan_path = str(Path(tmp.name) / "plan.json")
        self.corr_path = Path(tmp.name) / "corr.json"
        P.create(self.plan_path, task="总目标",
                 instructions=["抓香蕉", "放进碗"], has_motion=True)
        run = _Run(self, "--enforce-stop",
                   "--plan-file", self.plan_path,
                   "--correction-file", self.corr_path)
        return run, P

    def _drop(self, action, instruction=""):
        # Match the platform's atomic publication; a reader must not consume partial JSON.
        json_store.write_json(self.corr_path, {"action": action, "instruction": instruction,
                                              "note": "抓错了", "at": time.time()})

    def _correction(self, P):
        return (P.load(self.plan_path) or {}).get("correction")

    def test_correction_lifecycle_hold_fill_restore(self):
        run, P = self._make_run()
        # start → pending overlay（悬停）+ watcher_correction_start，计一个 episode
        self._drop("start")
        self.assertTrue(_wait(lambda: self._correction(P) is not None))
        self.assertTrue(P.correction_pending(P.load(self.plan_path)))
        ep = self._correction(P)
        self.assertEqual(ep["episode"], 1)
        self.assertIsNone(ep["budget_cycles"], "人工纠偏无 cycle 预算——人工决定何时恢复")
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_correction_start" for e in run.events())))
        # 重复 start（overlay 已存在）不得新增 episode
        self._drop("start")
        time.sleep(0.6)
        self.assertEqual(self._correction(P)["episode"], 1,
                         "进行中的纠偏上再次 start 必须被忽略")
        # apply → 指令填入 overlay + watcher_correction_apply
        self._drop("apply", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        self.assertEqual(self._correction(P)["instruction"], "把苹果放回桌上")
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_correction_apply" for e in run.events())))
        apply_events = [e for e in run.events() if e["phase"] == "watcher_correction_apply"]
        self.assertTrue(apply_events)
        self.assertEqual(apply_events[0]["instruction"], "把苹果放回桌上")
        # clear（恢复）→ overlay 清除 + done(resolved=True)
        self._drop("clear")
        self.assertTrue(_wait(lambda: self._correction(P) is None))
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_correction_done" for e in run.events())))
        done = [e for e in run.events() if e["phase"] == "watcher_correction_done"]
        self.assertTrue(done)
        self.assertTrue(done[-1]["resolved"])
        self.assertEqual(done[-1]["note"], "human_back_on_track")
        self.assertEqual(P.load(self.plan_path)["steps"][0]["corrections"], 1)
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_complete_judges_correction_and_restores_original_step(self):
        """纠偏中的「完成」属于临时指令，不应推进或终结父步骤。"""
        run, P = self._make_run()
        self._drop("start")
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        self._drop("apply", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))

        run.drop_verdict("complete")
        self.assertTrue(_wait(lambda: self._correction(P) is None),
                        "纠偏 complete 应清除 overlay 并恢复原步")
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_correction_done" for e in run.events())))
        done = [e for e in run.events() if e["phase"] == "watcher_correction_done"]
        self.assertTrue(done)
        self.assertTrue(done[-1]["resolved"])
        self.assertEqual(done[-1]["note"], "complete")
        final = P.load(self.plan_path)
        self.assertEqual(final["active"], 1)
        self.assertEqual(final["steps"][0]["status"], "active")
        self.assertFalse(run.stop_file.exists(), "临时纠偏 complete 不得终结任务")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_stale_correction_complete_drop_is_discarded(self):
        """陈票门（事故 run-212953592991）：drop 判的是纠偏 #1，但「点击 → 消费」
        窗口内 overlay 已被先行收口——本次确认幂等丢弃：不推进、不终局，连击
        清零，留 watcher_stale_target 审计事件。"""
        run, P = self._make_run()
        self._drop("start")
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        self._drop("apply", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        self.assertEqual(self._correction(P)["episode"], 1)
        # 模拟「已被先行收口」：纠偏操作台 clear（watcher 单写者自清）——
        # 之后到达的、仍盖纠偏章的 complete 就是陈票。
        self._drop("clear")
        self.assertTrue(_wait(lambda: self._correction(P) is None))

        run.drop_server_verdict("complete", streak=1, step=1, correction_episode=1)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_stale_target" for e in run.events())),
            "陈票点击必须留 watcher_stale_target 审计事件")
        time.sleep(0.3)  # 给一次「若误终局」的落哨兵窗口
        final = P.load(self.plan_path)
        self.assertEqual(final["active"], 1, "陈票不得推进子步")
        self.assertEqual(final["steps"][0]["status"], "active", "陈票不得标记子步")
        self.assertFalse(run.stop_file.exists(), "陈票不得终局停机")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_stale_step_behind_authority_drop_is_audited(self):
        """「权威步落后于判定步」陈票（2026-09-15 生产站点 16:34 事故形态）：
        drop.step=2 而权威 active=1——幂等丢弃且必须留 watcher_stale_drop 审计
        事件（旧行为静默吞掉，操作员看到的就是「按了没反应」且日志无账）。
        注意不能用 _drop("start") 预热：那会注入纠偏 overlay，陈票先被纠偏
        收口分支消费，走不到本分支。"""
        run, P = self._make_run()
        # 权威步仍是 1，直接投一张判 step=2 的陈票 complete。
        run.drop_server_verdict("complete", streak=1, step=2)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_stale_drop" for e in run.events())),
            "陈票点击必须留 watcher_stale_drop 审计事件")
        time.sleep(0.3)  # 给一次「若误终局」的落哨兵窗口
        final = P.load(self.plan_path)
        self.assertEqual(final["active"], 1, "陈票不得推进子步")
        self.assertFalse(run.stop_file.exists(), "陈票不得终局停机")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_stamped_episode_matching_overlay_resolves_normally(self):
        """盖章 #1 与当前 overlay 同号：照旧收口纠偏、恢复原步，不终局。"""
        run, P = self._make_run()
        self._drop("start")
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        self._drop("apply", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        self.assertEqual(self._correction(P)["episode"], 1)

        run.drop_server_verdict("complete", streak=1, step=1, correction_episode=1)
        self.assertTrue(_wait(lambda: self._correction(P) is None))
        final = P.load(self.plan_path)
        self.assertEqual(final["active"], 1)
        self.assertFalse(run.stop_file.exists())
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_stale_episode_never_closes_a_newer_overlay(self):
        """点击章是 #1、当前 overlay 已是 #2（新一轮纠偏）：陈票丢弃——#2
        overlay 必须原样保留，等它的判定。"""
        run, P = self._make_run()
        run.drop_assist("mistake", "第一次纠偏", streak=2, need=2)
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        run.drop_assist("correction", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        run.drop_assist("mistake", "第二次纠偏", streak=2, need=2)
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        run.drop_assist("correction", "把杯子放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        self.assertEqual(self._correction(P)["episode"], 2)

        run.drop_assist("complete", "", streak=1, need=1, correction_episode=1)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_stale_target" for e in run.events())),
            "旧章陈票必须留 watcher_stale_target 审计事件")
        time.sleep(0.3)
        self.assertIsNotNone(self._correction(P),
                             "旧章陈票绝不碰新一轮 overlay #2")
        self.assertEqual(self._correction(P)["episode"], 2)
        self.assertFalse(run.stop_file.exists(), "旧章陈票不得终局停机")
        # 同号章照常收口（episode=2 是当前 overlay）。
        run.drop_assist("complete", "", streak=1, need=1, correction_episode=2)
        self.assertTrue(_wait(lambda: self._correction(P) is None))
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_nested_mistake_replaces_correction_and_complete_restores_original(self):
        """人工按钮在纠偏中再次触发 mistake：原地替换 overlay，完成后直回原步。"""
        run, P = self._make_run()
        run.drop_assist("mistake", "第一次纠偏", streak=2, need=2)
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        first = self._correction(P)
        self.assertEqual(first["episode"], 1)

        run.drop_assist("correction", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        run.drop_assist("mistake", "第二次纠偏", streak=2, need=2)
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        second = self._correction(P)
        self.assertEqual(second["episode"], 2)
        self.assertEqual(second["depth"], 2)
        self.assertEqual(P.load(self.plan_path)["steps"][0]["corrections"], 2)

        run.drop_assist("correction", "把杯子放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(P.load(self.plan_path))))
        run.drop_verdict("complete")
        self.assertTrue(_wait(lambda: self._correction(P) is None))
        final = P.load(self.plan_path)
        self.assertEqual(final["active"], 1)
        self.assertFalse(run.stop_file.exists())
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_cancel_pending_correction_resolves_false(self):
        run, P = self._make_run()
        self._drop("start")
        self.assertTrue(_wait(lambda: P.correction_pending(P.load(self.plan_path))))
        # 悬停态直接 clear（弹框「取消」）→ done(resolved=False, cancelled)
        self._drop("clear")
        self.assertTrue(_wait(lambda: self._correction(P) is None))
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_correction_done" for e in run.events())))
        done = [e for e in run.events() if e["phase"] == "watcher_correction_done"]
        self.assertTrue(done)
        self.assertFalse(done[-1]["resolved"])
        self.assertEqual(done[-1]["note"], "human_cancelled")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)


class HumanWatcherAssistHoldTests(unittest.TestCase):
    """人工辅助五动作（human_assist 统一骨架）在人工头的哨兵/注入门纪律：

    - 悬停语义与 AI 头统一到 hold 哨兵（/tmp/vla_hold_<task_id>，motion_loop
      的 human_hold 只认它）：确认 mistake 落 hold，correction 提交解除；
    - 候选（未确认）只计数：不落 hold、不注入 overlay；
    - 注入门（本头差异）：只需 plan AND enforce_stop——没有 AI 头那层纠错
      开关；影子模式不注入、不悬停，只记录。
    """

    HOLD = Path("/tmp/vla_hold_t-human-test")  # _Run 固定 task-id 的 hold 哨兵

    def setUp(self):
        self.HOLD.unlink(missing_ok=True)
        self.addCleanup(lambda: self.HOLD.unlink(missing_ok=True))

    def test_confirmed_mistake_holds_then_correction_clears(self):
        # 完整悬停周期：确认 mistake → hold 在 + pending overlay 注入（注入门
        # 只需 enforce_stop，无纠错开关）；correction 提交 → hold 清除 + 指令填入。
        import plan as P  # noqa: PLC0415
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plan_path = str(Path(tmp.name) / "plan.json")
        P.create(plan_path, task="总目标", instructions=["抓香蕉", "放进碗"],
                 has_motion=True)
        run = _Run(self, "--enforce-stop", "--plan-file", plan_path)

        def plan():
            return P.load(plan_path) or {}

        run.drop_assist("mistake", "抓错对象", streak=2, need=2)
        self.assertTrue(_wait(lambda: P.correction_pending(plan())),
                        "确认 mistake 应注入 pending 纠偏 overlay")
        self.assertTrue(self.HOLD.exists(), "确认 mistake（enforce 开）应落 hold 悬停哨兵")
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_correction_start" for e in run.events())))
        run.drop_assist("correction", "把苹果放回桌上")
        self.assertTrue(_wait(lambda: not P.correction_pending(plan())),
                        "correction 提交应把指令填进 overlay")
        self.assertTrue(_wait(lambda: not self.HOLD.exists()),
                        "correction 提交必须解除 hold（single-cleaner 唯一通路）")
        self.assertTrue(_wait(lambda: any(e["phase"] == "watcher_correction_apply" for e in run.events())))
        applies = [e for e in run.events() if e["phase"] == "watcher_correction_apply"]
        self.assertTrue(applies)
        self.assertEqual(applies[0]["instruction"], "把苹果放回桌上")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_unconfirmed_mistake_candidate_never_holds(self):
        # 候选（连击未满）只计数：不落 hold、不注入 overlay、不终局。
        import plan as P  # noqa: PLC0415
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plan_path = str(Path(tmp.name) / "plan.json")
        P.create(plan_path, task="总目标", instructions=["抓香蕉", "放进碗"],
                 has_motion=True)
        run = _Run(self, "--enforce-stop", "--plan-file", plan_path)
        run.drop_assist("mistake", "抓错对象", streak=1, need=2, confirmed=False)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_candidate" and e["state"] == "mistake"
            for e in run.events())))
        time.sleep(0.6)
        self.assertFalse(self.HOLD.exists(), "候选不得落 hold 悬停哨兵")
        self.assertFalse((P.load(plan_path) or {}).get("correction"),
                         "候选不得注入纠偏 overlay")
        self.assertFalse(run.stop_file.exists(), "候选绝不终局")
        self.assertTrue(run.proc.poll() is None, "候选后 watcher 继续运行")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_shadow_mode_mistake_records_only(self):
        # 影子模式（--no-enforce-stop）注入门关：确认 mistake 也只记录——不注入
        # overlay、不留 hold（否则没有 correction 清理通路，机械臂被卡住）。
        import plan as P  # noqa: PLC0415
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plan_path = str(Path(tmp.name) / "plan.json")
        P.create(plan_path, task="总目标", instructions=["抓香蕉", "放进碗"],
                 has_motion=True)
        run = _Run(self, "--no-enforce-stop", "--plan-file", plan_path)
        run.drop_assist("mistake", "抓错对象", streak=2, need=2)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_mistake" and e.get("note") for e in run.events())),
            "影子模式确认 mistake 应有 record-only 记录")
        time.sleep(0.6)
        self.assertFalse(P.load(plan_path).get("correction"),
                         "影子模式不得注入纠偏 overlay")
        self.assertFalse(self.HOLD.exists(), "影子模式不得落 hold 悬停哨兵")
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)

    def test_reason_dialog_keeps_trigger_time_and_records_confirm_time(self):
        """A delayed reason submission must not move the replay judgment."""
        run = _Run(self, "--enforce-stop")
        trigger_ms, confirmed_ms = 1_700_000_001_234, 1_700_000_009_876
        run.drop_assist("error", "", streak=2, need=2, confirmed=True,
                        pending_reason=True, triggered_at=trigger_ms)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_candidate" for e in run.events())))
        run.drop_assist("error", "抓取失败", streak=2, need=2, confirmed=True,
                        pending_reason=False, triggered_at=trigger_ms,
                        confirmed_at=confirmed_ms)
        self.assertEqual(run.wait_exit(), 0)
        judge = next(e for e in run.events() if e["phase"] == "watcher_judge")
        stop = next(e for e in run.events() if e["phase"] == "watcher_stop")
        self.assertEqual(judge["triggered_ts_unix_ms"], trigger_ms)
        self.assertEqual(stop["triggered_ts_unix_ms"], trigger_ms)
        self.assertEqual(judge["confirmed_at_unix_ms"], confirmed_ms)
        self.assertEqual(stop["confirmed_at_unix_ms"], confirmed_ms)

    def test_cancelled_reason_dialog_is_false_positive_at_original_trigger(self):
        run = _Run(self, "--enforce-stop")
        trigger_ms, cancelled_ms = 1_700_000_011_234, 1_700_000_019_876
        run.drop_assist("error", "", streak=2, need=2, confirmed=True,
                        pending_reason=True, triggered_at=trigger_ms)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_candidate" for e in run.events())))
        run.drop_assist("cancel", "人工取消", streak=0, need=2, confirmed=True,
                        triggered_at=trigger_ms, cancelled_pending_reason=True,
                        cancelled_action="error", cancelled_at=cancelled_ms)
        self.assertTrue(_wait(lambda: any(
            e["phase"] == "watcher_mistake" and e.get("false_positive")
            for e in run.events())))
        false_positive = next(e for e in run.events()
                              if e["phase"] == "watcher_mistake"
                              and e.get("false_positive"))
        self.assertEqual(false_positive["triggered_ts_unix_ms"], trigger_ms)
        self.assertEqual(false_positive["cancelled_at_unix_ms"], cancelled_ms)
        run.touch_stop("done")
        self.assertEqual(run.wait_exit(), 0)


if __name__ == "__main__":
    unittest.main()
