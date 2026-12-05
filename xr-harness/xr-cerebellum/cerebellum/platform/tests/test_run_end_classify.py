# -*- coding: utf-8 -*-
"""自动归零门禁的终局归因分类（_classify_run_end）单测。

背景事故（run-5df28c65666b）：watcher 判定 error 闭环后，闸门评估时
哨兵已被「尾巴上的 stop 调用」写入内容——旧口径哨兵优先 → outcome 被
算成 terminate，触发条件只有 terminate 的任务在失败后照样回家。新口径：
watcher判定结论优先，哨兵内容仅作「无判定结论」的兜底。

本地开发机缺 grpc 等重依赖 → server 导入失败时整组 skip（容器里真跑）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

_IMPORT_ERR = None
try:
    import server  # noqa: E402
except Exception as exc:  # noqa: BLE001
    server = None
    _IMPORT_ERR = exc


@unittest.skipIf(server is None, f"server 依赖不可用: {_IMPORT_ERR}")
class RunEndClassifyTests(unittest.TestCase):
    """verdict 认真权威；哨兵内容仅无判定结论时兜底。"""

    def test_verdict_beats_stray_stop_content(self):
        # 事故本体：判定 error + 尾巴上的 stop 写入 → 仍判 error
        self.assertEqual(
            server._classify_run_end("error", "stopped via /stop"), "error")
        self.assertEqual(
            server._classify_run_end("complete", "cancelled via /terminate"),
            "complete")

    def test_sentinel_content_only_without_verdict(self):
        self.assertEqual(
            server._classify_run_end(None, "cancelled via /terminate"),
            "terminate")
        self.assertEqual(
            server._classify_run_end(None, "stopped via /stop"), "terminate")

    def test_empty_sentinel_never_terminate(self):
        # watcher/收割路径的占位 touch（空哨兵）永不判 terminate
        self.assertIsNone(server._classify_run_end(None, ""))
        self.assertIsNone(server._classify_run_end(None, "   \n"))
        self.assertIsNone(server._classify_run_end(None, None))

    def test_non_terminal_verdict_labels_ignore(self):
        # 判道探子/中间态不当终局
        self.assertIsNone(server._classify_run_end("ongoing", ""))
        self.assertIsNone(server._classify_run_end(None, None))

    def test_terminal_verdict_without_sentinel(self):
        # 干净的判定闭环（哨兵空/缺失）= 判定结论本身
        self.assertEqual(server._classify_run_end("error", None), "error")
        self.assertEqual(server._classify_run_end("complete", ""), "complete")


if __name__ == "__main__":
    unittest.main()
