# -*- coding: utf-8 -*-
"""watcher_contract 单元测试——两个判定头 + server 兜底共用的契约收尾样板。

重点钉死全契约最敏感的不变量（WATCHER_CONTRACT §1）：终局邮件必须先发、
送达成功（status == "sent"）之后才写 result-marker，顺序绝不可交换；
spooled / send_failed 都不得写 marker（把兜底邮件留给 server）。
集成级验证见 test_watcher.py / test_human_watcher.py 的 subprocess 用例。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from watcher_contract import (  # noqa: E402
    STOP_LABELS,
    attribute_stopped_by,
    build_task_result_envelope,
    env_flag,
    env_int,
    send_task_result,
    shadow_reason,
    stop_sentinel_reason,
)


class AttributionCascadeTests(unittest.TestCase):
    """终局归因级联（最特异优先）：watcher/human > terminate > vla_exit > budget。"""

    def test_judged_and_enforced_wins_with_own_label(self):
        # 判定成立且停机权开——即使哨兵/VLA 也满足更低级条件，最特异者胜。
        vla = {"exited": True, "rc": 1, "error_tail": "boom"}
        self.assertEqual(attribute_stopped_by(judged=True, enforced=True,
                                              cancel_reason="手动终止", vla=vla), "watcher")
        self.assertEqual(attribute_stopped_by(judged=True, enforced=True,
                                              cancel_reason="", vla=None, stopper="human"),
                         "human")

    def test_shadow_verdict_falls_through_to_physical_stop(self):
        # 影子模式（判定成立但停机权关）：归因让位给物理停止。
        self.assertEqual(attribute_stopped_by(judged=True, enforced=False,
                                              cancel_reason="手动终止", vla=None), "terminate")

    def test_terminate_beats_vla_exit(self):
        vla = {"exited": True, "rc": 1, "error_tail": ""}
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False,
                                              cancel_reason="终止原因", vla=vla), "terminate")

    def test_vla_exit_requires_exited_and_abnormal_evidence(self):
        # rc 异常 → vla_exit；rc=0 且无 traceback → 不是 vla_exit。
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False, cancel_reason="",
                                              vla={"exited": True, "rc": 2, "error_tail": ""}),
                         "vla_exit")
        # rc=0 但日志尾有 Traceback（run 死在控制链路上）→ 仍 vla_exit。
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False, cancel_reason="",
                                              vla={"exited": True, "rc": 0,
                                                   "error_tail": "RuntimeError: ..."}),
                         "vla_exit")
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False, cancel_reason="",
                                              vla={"exited": True, "rc": 0, "error_tail": ""}),
                         "budget")
        # 未退出（exit JSON 缺失）时即便有 error_tail 也不算 vla_exit。
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False, cancel_reason="",
                                              vla={"exited": False, "rc": 1,
                                                   "error_tail": "x"}),
                         "budget")

    def test_budget_is_the_default(self):
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False,
                                              cancel_reason="", vla=None), "budget")
        self.assertEqual(attribute_stopped_by(judged=False, enforced=False), "budget")


class SentinelAndReasonTests(unittest.TestCase):
    """哨兵首行读取 + 影子模式 reason 后缀。"""

    def test_stop_sentinel_first_line_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "stop"
            f.write_text("第一行原因\n第二行不该出现\n", encoding="utf-8")
            self.assertEqual(stop_sentinel_reason(f), "第一行原因")
            f.write_text("  \n", encoding="utf-8")
            self.assertEqual(stop_sentinel_reason(f), "", "纯空白哨兵 = 无原因")
            self.assertEqual(stop_sentinel_reason(Path(tmp) / "absent"), "",
                             "哨兵不存在 = 无原因（绝不抛异常）")
            long_reason = "长" * 500
            f.write_text(long_reason, encoding="utf-8")
            self.assertEqual(len(stop_sentinel_reason(f)), 200, "首行截 200 字")

    def test_structured_runtime_exit_is_not_a_terminate_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "stop"
            f.write_text(json.dumps({
                "by": "runtime_authority",
                "reason": "legacy_run_error; loop_rc=2",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertEqual(stop_sentinel_reason(f), "")

    def test_structured_external_termination_keeps_its_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "stop"
            f.write_text(json.dumps({
                "by": "runtime_authority",
                "reason": "操作员按下终止",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertEqual(stop_sentinel_reason(f), "操作员按下终止")

    def test_shadow_reason_uses_shared_labels(self):
        self.assertEqual(shadow_reason("判定成立", "budget"),
                         "判定成立（watcher 仅判定未停机 — cycle 预算跑满）")
        self.assertIn("VLA 循环先行退出", shadow_reason("r", "vla_exit"))
        self.assertIn("手动终止", shadow_reason("r", "terminate"))
        # 未知归因（如 server 兜底专用值）原样透传，不 KeyError。
        self.assertIn("cerebellum_fallback", shadow_reason("r", "cerebellum_fallback"))
        self.assertEqual(set(STOP_LABELS), {"terminate", "vla_exit", "budget"})


class EnvelopeTests(unittest.TestCase):
    """build_task_result_envelope：四个消费方共用的骨架 + extra 差异承载。"""

    BASE = dict(task_id="t-1", instance_id="inst", brain_id="brain",
                instruction="抓红块", verdict="complete", reason="r",
                report="rep", started_at=time.time() - 3.0, stopped_by="watcher")

    def test_core_fields(self):
        env = build_task_result_envelope(**self.BASE, watcher_type="vlm",
                                         watcher_scheme="link", group_id="g1")
        self.assertEqual(env["event"], "task_result")
        self.assertEqual(env["in_reply_to"], "t-1")
        self.assertEqual(env["from"], "cerebellum:inst")
        self.assertEqual(env["to"], "brain")
        self.assertEqual(env["subject"], "Re: task: 抓红块")
        self.assertTrue(env["success"])
        self.assertEqual(env["stopped_by"], "watcher")
        self.assertGreaterEqual(env["elapsed_s"], 3.0)
        self.assertEqual((env["watcher_type"], env["watcher_scheme"], env["group_id"]),
                         ("vlm", "link", "g1"))

    def test_empty_metadata_omitted_and_group_normalized(self):
        # server 兜底邮件没有判定头：watcher_type/watcher_scheme 留空 = 整键不写；
        # group_id 空值规范为 None（无归属）。
        env = build_task_result_envelope(**self.BASE)
        self.assertNotIn("watcher_type", env)
        self.assertNotIn("watcher_scheme", env)
        self.assertIsNone(env["group_id"])

    def test_extra_fields_merged(self):
        env = build_task_result_envelope(**self.BASE, watcher_type="vlm",
                                         extra={"vla": {"rc": 0}, "steps": None})
        self.assertEqual(env["vla"], {"rc": 0})
        self.assertIsNone(env["steps"])


class _FakeMailer:
    """记录调用顺序的假 Mailer：journal 见证「先发邮、后写 marker」的时序。"""

    def __init__(self, status, journal):
        self.status = status
        self.journal = journal

    def send(self, mail):
        self.journal.append(("send", mail))
        return {"status": self.status, "mail": mail}


class SendTaskResultExactlyOnceTests(unittest.TestCase):
    """send_task_result：唯一终局邮件 + watcher_mail 事件 + exactly-once marker。"""

    def _run(self, status, marker=True):
        journal = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marker_path = str(Path(tmp.name) / "marker") if marker else ""
        mailed = send_task_result(
            _FakeMailer(status, journal), lambda e: journal.append(("log", e)),
            task_id="t-1", instance_id="inst", brain_id="brain",
            instruction="抓红块", verdict="error", reason="r", report="rep",
            started_at=time.time(), stopped_by="watcher", watcher_type="vlm",
            watcher_scheme="link", result_marker=marker_path)
        return journal, (Path(marker_path) if marker else None), mailed

    def test_mail_sent_and_logged_before_marker(self):
        # 时序不变量：mailer.send 先于 watcher_mail 事件，marker 只在 sent 后存在。
        journal, marker, mailed = self._run("sent")
        self.assertEqual([j[0] for j in journal], ["send", "log"],
                         "必须先发邮、成功后才进入 marker 阶段")
        self.assertEqual(journal[1][1]["phase"], "watcher_mail")
        self.assertEqual(journal[1][1]["status"], "sent")
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8")),
                         {"verdict": "error", "success": False})
        self.assertEqual(mailed["status"], "sent")

    def test_spooled_never_writes_marker(self):
        journal, marker, _ = self._run("spooled")
        self.assertFalse(marker.exists(), "未配置大脑（spooled）→ 不写 marker")

    def test_send_failed_never_writes_marker(self):
        journal, marker, _ = self._run("send_failed: URLError")
        self.assertFalse(marker.exists(), "投递失败 → 不写 marker（兜底邮件留给 server）")

    def test_no_marker_configured_is_noop(self):
        journal, marker, _ = self._run("sent", marker=False)
        self.assertEqual([j[0] for j in journal], ["send", "log"])


class EnvHelperTests(unittest.TestCase):
    """env_flag / env_int：五个文件原先各持一份逐字副本的共享解析。"""

    def test_env_flag_truthy_falsy_unknown(self):
        with mock.patch.dict(os.environ, {"F1": "1", "F2": "True", "F3": "yes", "F4": "on"}):
            for name in ("F1", "F2", "F3", "F4"):
                self.assertIs(env_flag(name), True)
        with mock.patch.dict(os.environ, {"F1": "0", "F2": "FALSE", "F3": "no", "F4": " off "}):
            for name in ("F1", "F2", "F3", "F4"):
                self.assertIs(env_flag(name), False)
        with mock.patch.dict(os.environ, {"F1": "garbage"}):
            self.assertIsNone(env_flag("F1"), "未知值 = 未设置（回落 default）")
            self.assertTrue(env_flag("F1", True))

    def test_env_int_garbage_means_default(self):
        # compose 的 ${VAR:-} 会导出设了但为空的变量——空串绝不能炸。
        for garbage in ("", " ", "abc"):
            with mock.patch.dict(os.environ, {"N": garbage}):
                self.assertEqual(env_int("N", 3), 3)
        with mock.patch.dict(os.environ, {"N": "5"}):
            self.assertEqual(env_int("N", 3), 5)


if __name__ == "__main__":
    unittest.main()
