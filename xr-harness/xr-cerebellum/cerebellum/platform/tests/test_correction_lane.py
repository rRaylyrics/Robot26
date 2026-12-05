# /// <reference path="../watcher.py" />
"""纠偏车道（CORRECTION lane）真调用回归。

为什么单独一个文件：纠偏生成以前**从来没被真调用过**——所有既有测试都写
`w._generate_correction = lambda ...`，于是 2026-09 watcher 包拆分时把
`img(...)` 错绑成 `_labeled_img`（少一个 label 参数）没有任何测试发现，
直到现网第一次确认 mistake：TypeError 逃出纠偏函数 → judge collector 线程死
→ 整条 run 后半程再无判定。

这里钉两件事：
1. 纠偏调用真的能跑通（三路 CURRENT 图 + prompt，图上有角色标注）；
2. 纠偏内部的任何异常都只在纠偏车道里消化（返回空串 + 留痕），绝不外溢。
"""
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watcher  # noqa: E402
from watcher import correction_mixin  # noqa: E402


def _lane():
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.args = Namespace(
        instruction="把所有马克笔放到白色盒子里", task="", judge_frame_dir="",
        judge_initial_frame="instruction", vlm_base_url="http://x", vlm_model="m",
        vlm_api_key="k", judge_timeout=20, robot_address="127.0.0.1:1",
        thinking=False, thinking_judge=None, thinking_mid=None, thinking_long=None,
        capture_hz=10.0,
    )
    w.task = watcher.load_task()
    w.start_time = time.time() - 10
    w._hist_lock = threading.Lock()
    w.history = []
    w.buf_lock = threading.Lock()
    w._latest_snapshot = {"ts": 5.0, "front": "F", "left": "L", "right": "R"}
    w._plan = None
    w._plan_lock = threading.Lock()
    w._mistake_latched = False
    return w


class GenerateCorrectionTests(unittest.TestCase):
    def test_correction_call_is_really_made_with_labelled_views(self):
        w = _lane()
        labels = []
        sent = {}

        def fake_call(base, model, key, content, budget=2048, thinking=True, timeout=120):
            sent["content"] = content
            sent["budget"] = budget
            sent["thinking"] = thinking
            return ('{"correction":"把香蕉放回桌面"}', 0.4, "stop")

        with mock.patch.object(correction_mixin, "_labeled_img",
                               side_effect=lambda b64, label, **kw: labels.append(label) or {
                                   "type": "image_url", "image_url": {"url": b64}}), \
             mock.patch.object(watcher.core, "k3_call", side_effect=fake_call):
            out = w._generate_correction("夹爪握着香蕉，而目标马克笔仍在桌面",
                                         {"state": "mistake", "action_match": False})

        self.assertEqual(out, "把香蕉放回桌面", "纠偏指令应原样返回")
        self.assertEqual(labels, ["CURRENT / FRONT / NOW", "CURRENT / LEFT WRIST / NOW",
                                  "CURRENT / RIGHT WRIST / NOW"])
        images = [p for p in sent["content"] if p["type"] == "image_url"]
        texts = [p for p in sent["content"] if p["type"] == "text"]
        self.assertEqual(len(images), 3, "纠偏看当前三路画面")
        self.assertEqual(len(texts), 1)
        self.assertIn("QUICK-CORRECTION", texts[0]["text"])
        self.assertIn("夹爪握着香蕉", sent["content"][-1]["text"],
                      "触发判定给的理由要进纠偏 prompt")
        # 快路径纪律：thinking 关、小预算。
        self.assertFalse(sent["thinking"])
        self.assertEqual(sent["budget"], 512)

    def test_internal_failure_is_contained_and_logged(self):
        # 复现原事故：画面标注这一步炸掉——必须只在纠偏车道里消化。
        w = _lane()
        events = []
        with mock.patch.object(correction_mixin, "_labeled_img",
                               side_effect=TypeError("_labeled_img() missing 1 required "
                                                     "positional argument: 'label'")), \
             mock.patch.object(watcher.core, "log", side_effect=lambda e: events.append(e)):
            out = w._generate_correction("任意理由", {"state": "mistake"})
        self.assertEqual(out, "")
        errors = [e for e in events if e.get("phase") == "watcher_correction_error"]
        self.assertEqual(len(errors), 1, "纠偏失败必须留痕，不能静默")
        self.assertIn("TypeError", errors[0]["error"])

    def test_model_failure_returns_empty_without_raising(self):
        w = _lane()
        with mock.patch.object(watcher.core, "k3_call",
                               side_effect=TimeoutError("slow")):
            self.assertEqual(w._generate_correction("理由", {"state": "mistake"}), "")

    def test_no_action_is_distinct_from_invalid_or_unavailable_model_output(self):
        cases = [
            ('{"correction":""}', "watcher_correction_skipped", "no_applicable_correction"),
            ('{"correction":null}', "watcher_correction_failed", "invalid_correction_response"),
            ('{"correction":', "watcher_correction_failed", "invalid_correction_response"),
            ("", "watcher_correction_failed", "empty_model_response"),
        ]
        for text, phase, code in cases:
            with self.subTest(text=text), mock.patch.object(watcher.core, "k3_call",
                    return_value=(text, 0.4, "stop")), mock.patch.object(watcher.core, "log") as log:
                self.assertEqual(_lane()._generate_correction("reason", {"seq": 6}), "")
                log.assert_called_once()
                event = log.call_args.args[0]
                self.assertEqual((event["phase"], event["reason_code"], event["seq"]), (phase, code, 6))

    def test_missing_snapshot_returns_empty(self):
        w = _lane()
        w._latest_snapshot = None
        self.assertEqual(w._generate_correction("理由", {}), "")

    def test_overlong_correction_is_rejected_by_the_strict_contract(self):
        w = _lane()
        self.assertTrue(w.task.strict_correction)
        with mock.patch.object(watcher.core, "k3_call",
                               return_value=('{"correction":"%s"}' % ("长" * 40), 0.4, "stop")):
            self.assertEqual(w._generate_correction("理由", {}), "",
                             "超过 30 字的纠偏文本不得注入执行器")


if __name__ == "__main__":
    unittest.main()
