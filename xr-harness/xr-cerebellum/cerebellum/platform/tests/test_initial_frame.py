# /// <reference path="../watcher.py" />
"""判定首帧来源（judge_initial_frame）三档：off / instruction / task。

正是用户要的那个区分：多步清单里「指令开始帧」随子步边界重锁，「任务开始帧」
是整条 run 的第一帧、全程不变。本文件钉住两档的实际取值差别，以及 /run 的
归一（旧布尔 wire 继续接受）+ watch argv 下发。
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
from watcher_registry import (  # noqa: E402
    INITIAL_FRAME_DEFAULT,
    INITIAL_FRAME_MODES,
    normalize_initial_frame,
)


def _bare(mode="instruction"):
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.args = Namespace(
        instruction="把勺子放进碗里", task="", judge_frame_dir="",
        judge_initial_frame=mode, vlm_base_url="http://x", vlm_model="kimi-k3",
        vlm_api_key="k", judge_timeout=30, robot_address="127.0.0.1:1",
        thinking=False, thinking_judge=None, thinking_mid=None, thinking_long=None,
        capture_hz=10.0,
    )
    w.task = watcher.load_task()
    w.start_time = time.time() - 10
    w._hist_lock = threading.Lock()
    w.history = []
    w.buf_lock = threading.Lock()
    w.buffer = []
    w._state_samples = []
    w._latest_snapshot = None
    w._initial_snapshot = None
    w._task_start_snapshot = None
    w._initial_by_target = {}
    w._initial_active_key = None
    w._initial_capture_pending = None
    w.memory = mock.Mock()
    w.memory.long_term_snapshot.return_value = "(无)"
    w.memory.mid_term_snapshot.return_value = []
    w.mid_terms = []

    class _Vla:
        def prompt_line(self):
            return "VLA loop running"

    w.vla = _Vla()
    w._sample_gripper_state = lambda: None
    return w


class NormalizeTests(unittest.TestCase):
    """wire 归一：旧布尔 / 新枚举 / 别名 / 非法。"""

    def test_legacy_boolean_wire_still_maps(self):
        # 旧前端、旧卡片、旧平台默认带的都是布尔——true 就是历史默认那一档。
        self.assertEqual(normalize_initial_frame(True), "instruction")
        self.assertEqual(normalize_initial_frame(False), "off")

    def test_string_modes_and_aliases(self):
        for raw, expected in (("instruction", "instruction"), ("substep", "instruction"),
                              ("true", "instruction"), ("1", "instruction"),
                              ("task", "task"), ("run", "task"), ("TASK", "task"),
                              ("off", "off"), ("none", "off"), ("0", "off")):
            self.assertEqual(normalize_initial_frame(raw), expected, raw)

    def test_absent_is_none_and_garbage_raises(self):
        for raw in (None, ""):
            self.assertIsNone(normalize_initial_frame(raw))
        for raw in ("whenever", 3, [], "instruct"):
            with self.assertRaises(ValueError, msg=raw):
                normalize_initial_frame(raw)

    def test_modes_and_default_are_pinned(self):
        self.assertEqual(INITIAL_FRAME_MODES, ("off", "instruction", "task"))
        self.assertEqual(INITIAL_FRAME_DEFAULT, "instruction")


class WatcherModeTests(unittest.TestCase):
    def test_mode_reads_strings_booleans_and_absence(self):
        for raw, expected in (("task", "task"), ("off", "off"), ("instruction", "instruction"),
                              (True, "instruction"), (False, "off"), (None, "off"),
                              ("", "off"), ("bogus", "instruction")):
            w = _bare(mode=raw)
            self.assertEqual(w._initial_frame_mode(), expected, raw)

    def test_task_start_frame_falls_back_before_the_first_latch(self):
        w = _bare("task")
        w._initial_snapshot = {"front": "FIRST", "ts": 1.0}
        self.assertEqual(w._task_start_frame()["front"], "FIRST")


class LatchTests(unittest.TestCase):
    """真跑采集循环：task 档锁一次不动，instruction 档随子步边界重锁。"""

    def _drive(self, mode, boundary_front):
        import tempfile

        w = _bare(mode)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w.stop_file = Path(tmp.name) / "stop"
        frames = []

        def fake_grab(_addr):
            frames.append(len(frames) + 1)
            return {"ts": float(len(frames)), "front": "F%d" % len(frames),
                    "left": "L%d" % len(frames), "right": "R%d" % len(frames)}

        th = threading.Thread(target=w.capture_loop, daemon=True)
        with mock.patch.object(watcher, "grab_snapshot", side_effect=fake_grab):
            th.start()
            time.sleep(0.25)
            first = w._task_start_frame()["front"]
            # 子步推进：把首帧游标移到第二个目标，采集侧随即重锁。
            w._set_initial_target(2, None)
            time.sleep(0.25)
            w.stop_file.touch()
            th.join(timeout=5.0)
        self.assertFalse(th.is_alive())
        return w, first, frames

    def test_task_mode_never_moves_off_the_run_start_frame(self):
        w, first, frames = self._drive("task", 2)
        self.assertGreater(len(frames), 2, "采集循环应至少跑了几拍")
        self.assertEqual(w._task_start_frame()["front"], first)
        self.assertEqual(first, "F1", "任务首帧 = 整条 run 的第一帧")

    def test_instruction_mode_relatches_at_the_step_boundary(self):
        w, first, _frames = self._drive("instruction", 2)
        # 子步边界之后，instruction 档的参考帧换成了新目标的首帧；
        # task 档同一时刻仍指向 run 起点。
        self.assertEqual(w._task_start_frame()["front"], first)
        self.assertNotEqual(w._initial()["front"], first,
                            "instruction 档必须随子步边界重锁")

    def test_off_mode_leaves_the_frame_unused(self):
        w = _bare("off")
        self.assertEqual(w._initial_frame_mode(), "off")


class JudgeCallTests(unittest.TestCase):
    """判定调用里带哪一帧、图片标签怎么写。"""

    def _judge(self, mode, initial_snapshot=None, task_start=None):
        w = _bare(mode)
        if initial_snapshot is not None:
            w._initial_snapshot = initial_snapshot
        if task_start is not None:
            w._task_start_snapshot = task_start
        snap = {"ts": 2.0, "front": "F", "left": "L", "right": "R"}
        with mock.patch.object(watcher, "k3_call",
                               return_value=('{"state":"ongoing","reason":"x"}', 0.5, "stop")) as call, \
             mock.patch.object(watcher, "_fetch_robot_state", return_value="t"):
            w._judge_one(1, snap, time.time())
        return call.call_args.args[3]

    @staticmethod
    def _images(content):
        return [part["image_url"]["url"] for part in content
                if part["type"] == "image_url"]

    def test_off_mode_sends_three_images_only(self):
        content = self._judge("off", initial_snapshot={"front": "I", "ts": 1.0})
        self.assertEqual(self._images(content),
                         ["data:image/jpeg;base64,F", "data:image/jpeg;base64,L",
                          "data:image/jpeg;base64,R"])

    def test_task_mode_sends_the_run_start_frame(self):
        content = self._judge("task", initial_snapshot={"front": "INSTRUCTION", "ts": 9.0},
                              task_start={"front": "TASKSTART", "ts": 1.0})
        self.assertEqual(self._images(content)[-1], "data:image/jpeg;base64,TASKSTART")

    def test_label_says_which_kind_of_first_frame(self):
        # 标签写进图片像素；这里拦 judge_one_mixin 里的直接绑定，查它收到的标签
        # ——复盘时要能从判帧看出这一帧是「本指令开始」还是「整条 run 开始」。
        from watcher import judge_one_mixin

        for mode, expected in (("task", "TASK START"), ("instruction", "INSTRUCTION START")):
            with mock.patch.object(judge_one_mixin, "_labeled_img",
                                   side_effect=lambda b64, label, **kw: {"label": label}) as labelled:
                self._judge(mode, initial_snapshot={"front": "I", "ts": 1.0})
            labels = [c.args[1] for c in labelled.call_args_list]
            self.assertTrue(labels, mode)
            self.assertIn(expected, labels[-1], mode)


class LaunchArgvTests(unittest.TestCase):
    """平台发射链的 argv 锚点（与 test_watcher_rules 同款：锚源文本，_launch_run
    需要完整 server 环境，逐条跑不起）。"""

    def _text(self):
        return (Path(__file__).resolve().parent.parent / "launch" /
                "providers" / "watcher" / "automatic.py").read_text(
                    encoding="utf-8")

    def test_mode_is_always_sent_with_its_value(self):
        text = self._text()
        # 三档都显式带值下发（"off" 也照发，否则会被 watcher env 默认顶回来）。
        self.assertIn('watcher_cmd += ["--judge-initial-frame", str(ctx.judge_initial_frame)]', text)
        self.assertIn("if ctx.judge_initial_frame is not None and not rules_head:", text)
        # 旧的布尔形态（--no-judge-initial-frame）不再由平台发送。
        self.assertNotIn('"--no-judge-initial-frame"]', text)

    def test_rules_head_still_skips_it(self):
        text = self._text()
        self.assertIn(
            'elif ctx.judge_initial_frame is not None and not rules_head:\n'
            '        watcher_cmd += ["--judge-initial-frame", str(ctx.judge_initial_frame)]',
            text,
        )


if __name__ == "__main__":
    unittest.main()


def test_reference_ids_follow_only_frames_actually_sent_to_judge():
    current={'ts':3.,'front':'F','left':'L','right':'R','front_frame_id':'c'*32+':3'}
    initial={'ts':1.,'front':'I','front_frame_id':'a'*32+':1'}
    previous={'ts':2.,'front':'P','front_frame_id':'b'*32+':2'}
    for mode in ('instruction','off'):
        w=_bare(mode)
        with mock.patch.object(watcher,'k3_call',return_value=('{"state":"ongoing","reason":"x"}',.5,'stop')), \
             mock.patch.object(watcher,'_fetch_robot_state',return_value='t'):
            result=w._judge_one(1,current,time.time(),initial_snapshot=initial,prev_snapshot=previous)
        assert result['snap_frame_id']==current['front_frame_id']
        assert result['prev_frame_id']==previous['front_frame_id']
        assert result['initial_frame_id']==(initial['front_frame_id'] if mode=='instruction' else None)
