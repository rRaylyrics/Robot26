"""任务提交表单草稿托管端点(GET/POST /plan-draft、GET /ui-config)语义。

浏览器每次编辑(防抖)把「指令字段 + Plan 队列步骤」同步到数据卷小账本,大脑/
Agent 随时读取回答「页面上现在填了什么」。平台只托管不消费(run 用当次提交车
身);写入清洗:mode 白名单、步骤 ≤20 条各 ≤200 字、空串剔除、unknown 键丢弃。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
# 与 test_takeover.py 同款:仓库内 motion 目录补进搜索路径满足 server 的 import。
sys.path.append(str(ROOT.parent / "motion"))

import server  # noqa: E402


class PlanDraftTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "plan_draft.json")
        patcher = mock.patch.object(server, "PLAN_DRAFT_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sanitize_accepts_both_modes(self):
        for mode in ("single", "instruction-list"):
            draft = server._sanitize_plan_draft({"mode": mode})
            self.assertEqual(draft["mode"], mode)
            self.assertGreater(draft["updated_at_unix_ms"], 0)

    def test_sanitize_rejects_unknown_mode_and_non_dict(self):
        with self.assertRaises(ValueError):
            server._sanitize_plan_draft({"mode": "evil"})
        with self.assertRaises(ValueError):
            server._sanitize_plan_draft(["not", "a", "dict"])
        with self.assertRaises(ValueError):
            server._sanitize_plan_draft({"mode": "plan", "steps": {}})

    def test_sanitize_trims_steps_and_caps_lengths(self):
        steps = [" 抓香蕉 ", "", "x" * 210, *[f"s{i}" for i in range(25)]]
        draft = server._sanitize_plan_draft({"mode": "instruction-list", "steps": steps})
        self.assertEqual(draft["steps"][0], "抓香蕉")
        self.assertEqual(len(draft["steps"]), 20)
        self.assertTrue(all(len(s) <= 200 for s in draft["steps"]))
        # task/instruction 也有长度帽,unknown 键静默丢弃(前向兼容)。
        draft = server._sanitize_plan_draft({"task": "t" * 400, "junk": 1})
        self.assertEqual(len(draft["task"]), 300)
        self.assertNotIn("junk", draft)

    def test_post_and_snapshot_roundtrip(self):
        reply, code = server._post_plan_draft({
            "mode": "instruction-list",
            "task": "收拾桌面",
            "steps": ["把香蕉放到盘子里", "把马克笔放到盒子里"],
        })
        self.assertEqual(code, 200)
        self.assertTrue(reply["ok"])
        snap = server._plan_draft_snapshot()
        self.assertEqual(snap["task"], "收拾桌面")
        self.assertEqual(snap["steps"], ["把香蕉放到盘子里", "把马克笔放到盒子里"])
        # 磁盘文件确实是这份(数据卷托管账本,重启存活)。
        on_disk = json.loads(Path(self.path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["mode"], "instruction-list")

    def test_snapshot_missing_file_is_none(self):
        self.assertIsNone(server._plan_draft_snapshot())

    def test_post_invalid_json_shape_is_400(self):
        reply, code = server._post_plan_draft({"mode": "nope"})
        self.assertEqual(code, 400)
        self.assertFalse(reply["ok"])

    def test_ui_config_aggregates_settings_draft_config(self):
        server._post_plan_draft({"mode": "single", "instruction": "做一个动作"})
        payload = server._ui_config_payload()
        self.assertTrue(payload["ok"])
        self.assertIsInstance(payload["settings"], dict)
        self.assertEqual(payload["plan_draft"]["instruction"], "做一个动作")
        self.assertIn("vla_options", payload["config"])


if __name__ == "__main__":
    unittest.main()
