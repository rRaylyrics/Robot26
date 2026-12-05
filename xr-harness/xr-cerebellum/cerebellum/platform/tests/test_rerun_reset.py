"""同 task_id 重跑的 audit generation 重置清单（对抗评审修复护航）。

重跑 = 新 audit generation（与 vla.log/watcher.log 发射期 "w" 截断同语义）。
追加式逐 run 台账必须整批清零：takeover.jsonl/takeover_trajectory.jsonl 之外，
asr_markers/asr_used/robot_rpc.jsonl 三档若漏重置，旧代的语音窗口/VLA 事件
会泄入新 run 的回放时间线与录制包（takeover.jsonl 当年正是为防跨代泄漏
进的清单）。monitor_inbox.jsonl 同理——监视进程逐封追加、判定/终报整档尾读
（无代际过滤），旧代中期叙述与 tier=long 压缩邮件会顶成新 run 的首轮判定
证据与「长期记忆」。发射期删除发生在子进程 spawn / 任何 asr 写入之前。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

PLATFORM = Path(__file__).resolve().parent.parent

_ROOTS = tempfile.TemporaryDirectory()
os.environ["CEREBELLUM_RUNS_ROOT"] = str(Path(_ROOTS.name) / "runs")
os.environ["CEREBELLUM_RECORDINGS_ROOT"] = str(Path(_ROOTS.name) / "packages")

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402


class RerunResetAuditFilesTests(unittest.TestCase):
    def test_all_append_ledgers_reset_on_rerun(self):
        with tempfile.TemporaryDirectory() as temp:
            run_dir = Path(temp) / "runs" / "demo-1"
            run_dir.mkdir(parents=True)
            survivors = {}
            for name in server._RERUN_RESET_AUDIT_FILES:
                (run_dir / name).write_text(
                    f'{{"event":"old-generation","file":"{name}"}}\n',
                    encoding="utf-8")
            # 非 audit 档（run.json 等）不属重置清单，必须原样保留。
            keep = run_dir / "run.json"
            keep.write_text("{}", encoding="utf-8")

            server._reset_rerun_audit_files(str(run_dir))

            for name in server._RERUN_RESET_AUDIT_FILES:
                self.assertFalse(
                    (run_dir / name).exists(),
                    msg=f"{name} 未随重跑重置，旧代数据将泄入新 run")
                survivors[name] = True
            self.assertTrue(keep.exists())
            self.assertEqual(len(survivors), 6)
            # 清单必须含四个新档（防未来又有人往回删）。
            self.assertLessEqual(
                {"asr_markers.jsonl", "asr_used.jsonl", "robot_rpc.jsonl",
                 "monitor_inbox.jsonl"},
                set(server._RERUN_RESET_AUDIT_FILES))

    def test_missing_files_are_silent(self):
        with tempfile.TemporaryDirectory() as temp:
            run_dir = Path(temp) / "runs" / "demo-2"
            run_dir.mkdir(parents=True)
            # 首跑（无任何旧档）：删除静默通过。
            server._reset_rerun_audit_files(str(run_dir))
            self.assertEqual(os.listdir(run_dir), [])


if __name__ == "__main__":
    unittest.main()
