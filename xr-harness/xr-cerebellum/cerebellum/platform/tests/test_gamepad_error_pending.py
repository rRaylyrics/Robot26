"""实体手柄 error 键的「先停再输理由」语义（与网页「✗ 判定失败」同一条通路）。

Run:  python3 -m unittest tests.test_gamepad_error_pending -v   (from cerebellum/platform/)

红线：手柄判 error 不落无说明终局、也不外灌「手柄按钮触发」占位理由——
它与网页按钮共用 /human/assist 空理由路径（没有理由理由栏就是空）：

- 连击未满只是候选；达 confirm_n 后进入 pending_reason（机械臂悬停、
  快照 active_human_interaction.pending_reason=True 通知网页弹失败原因框）；
- 理由随「确认」提交（finalize_pending_reason）才形成终局；
- 「取消」清 drop、解除悬停；
- 换向拦截护栏：armed pending（已确认等理由）期间，任何换向判定点击
  （complete/mistake，网页/手柄同口径）一律 409——已武装的终局判定
  不允许被反向点击静默作废；complete 键照旧走 /verdict（快速切步状态机）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

# server 延迟导入（同 test_asr_relay 的说明）：discovery 扫描阶段不占 sys.modules。
server = None


def setUpModule():
    global server
    import server as _server  # noqa: WPS433
    server = _server


def _snap(**over):
    base = {
        "active_task_id": "t-pad-test",
        "active_watcher_type": "human",
        "active_confirm_n": 1,
        "active_enforce_stop": True,
        "active_plan": None,
        # 矩阵统一后缺省 False（确认击直接终局）；本套件专测「先停再输理由」
        # 通路，故显式钉 True（缺键不再按旧行为 True 兼容）。
        "active_error_reason_required": True,
    }
    base.update(over)
    return base


class GamepadErrorPendingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._root = mock.patch.object(server, "_SENTINEL_TMP", self.tmp.name)
        self._root.start()
        self.addCleanup(self._root.stop)
        self.task_id = "t-pad-test"
        self.assist_path = os.path.join(
            self.tmp.name, f"vla_human_assist_{self.task_id}")
        self.verdict_path = os.path.join(
            self.tmp.name, f"vla_verdict_{self.task_id}")
        self.hold_path = os.path.join(
            self.tmp.name, f"vla_hold_{self.task_id}")
        with server._human_interaction_lock:
            self._interaction_saved = dict(server._human_interaction_state)
        self.addCleanup(self._restore_interaction)

    def _restore_interaction(self):
        with server._human_interaction_lock:
            server._human_interaction_state.clear()
            server._human_interaction_state.update(self._interaction_saved)

    def _fake_paths(self):
        real_exists = os.path.exists
        tmp_dir = self.tmp.name

        def fake_exists(path):
            if isinstance(path, str) and path.startswith(tmp_dir):
                return real_exists(path)
            return False

        return fake_exists

    def _press(self, action, snap):
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_motion_safe_stop",
                               return_value={"ok": True}) as stop_mock, \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            server._human_button_action(action)
        return stop_mock

    def _assist_drop(self):
        with open(self.assist_path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_error_press_enters_pending_reason_not_terminal(self):
        self._press("error", _snap())
        drop = self._assist_drop()
        self.assertEqual(drop.get("action"), "error")
        self.assertTrue(drop.get("confirmed"))
        self.assertTrue(drop.get("pending_reason"),
                        "手柄 error 确认后必须等待理由，不得直接终局")
        self.assertEqual(drop.get("note"), "人工 error 等待说明")
        self.assertFalse(os.path.exists(self.verdict_path),
                         "error 一律走 assist drop，不能再写 verdict 直终局")
        self.assertTrue(os.path.exists(self.hold_path),
                        "pending 期间机械臂必须悬停")
        self.assertTrue(server._pending_error_reason(self.task_id))

    def test_confirm_n_streak_then_pending(self):
        snap = _snap(active_confirm_n=2)
        self._press("error", snap)
        drop = self._assist_drop()
        self.assertEqual((drop.get("streak"), drop.get("confirmed")), (1, False))
        self.assertFalse(server._pending_error_reason(self.task_id),
                         "连击未满只是候选，不许提前弹原因框")
        self.assertFalse(os.path.exists(self.hold_path),
                         "连击未满只是候选，绝不停机械臂（与 mistake 同语义）")
        self._press("error", snap)
        drop = self._assist_drop()
        self.assertEqual((drop.get("streak"), drop.get("confirmed")), (2, True))
        self.assertTrue(server._pending_error_reason(self.task_id))
        self.assertTrue(os.path.exists(self.hold_path),
                        "确认那次点击才悬停，等失败理由输入")

    def test_delayed_duplicate_complete_is_rejected_after_step_advance(self):
        """双击跨越同步切步时，旧步的晚到点击不能给下一步投票。"""
        snap = _snap(active_plan={"active": 2, "total": 3})
        # 模拟第一击已经把计划推进到第 2 步；第二击仍携带页面上第 1
        # 步的盖章，因此服务端必须在写入 streak/drop 前幂等拒绝。
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_fresh_plan_target",
                               return_value=("base", 2, None, ("base", 2, None), None)):
            payload, code = server._human_assist_payload("complete", "", step=1)
        self.assertEqual(code, 409, payload)
        self.assertTrue(payload.get("stale_step"))
        self.assertEqual(payload.get("active_step"), 2)

    def test_reason_submission_finalizes_terminal(self):
        snap = _snap()
        self._press("error", snap)
        self.assertTrue(server._pending_error_reason(self.task_id))
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._human_assist_payload("error", "抓空了")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload.get("confirmed"))
        self.assertFalse(payload.get("pending_reason"))
        drop = self._assist_drop()
        self.assertEqual(drop.get("note"), "抓空了")
        self.assertFalse(server._pending_error_reason(self.task_id),
                         "理由提交后快照信号必须消除")

    def test_cancel_clears_pending_and_hold(self):
        snap = _snap()
        self._press("error", snap)
        self.assertTrue(server._pending_error_reason(self.task_id))
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_pause_release_owner",
                               return_value=None), \
             mock.patch.object(server.os, "remove",
                               side_effect=lambda p: os.path.exists(p) and os.unlink(p)), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._human_assist_payload("cancel", "")
        self.assertEqual(code, 200, payload)
        self.assertFalse(server._pending_error_reason(self.task_id))

    def test_complete_press_rejected_while_error_pending(self):
        """换向拦截护栏：error 已确认、仍在等理由（armed）时，换向 complete
        一律 409——已武装的终局判定绝不允许被误触/第二通道反向点击静默作废。
        出口只有提交理由或弹窗「取消」。"""
        snap = _snap()
        self._press("error", snap)
        self.assertTrue(server._pending_error_reason(self.task_id))
        self.assertTrue(os.path.exists(self.hold_path))
        before = self._assist_drop()
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_motion_safe_stop", return_value={"ok": True}), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._verdict_payload("complete", "")
        self.assertEqual(code, 409, payload)
        drop = self._assist_drop()
        self.assertEqual(drop, before, "已武装的 pending drop 必须原样保留")
        self.assertTrue(server._pending_error_reason(self.task_id),
                        "换向点击不许作废 armed pending")
        self.assertTrue(os.path.exists(self.hold_path),
                        "换向点击不许解除 pending 悬停")
        self.assertFalse(os.path.exists(self.verdict_path),
                         "拦截在记账之前——不写 verdict drop")

    def test_assist_cross_press_rejected_while_error_pending(self):
        """同一护栏的另一入口：assist 端点（手柄 mistake 键 / 网页纠偏按钮）
        在 armed pending 期间同样 409。"""
        snap = _snap()
        self._press("error", snap)
        self.assertTrue(server._pending_error_reason(self.task_id))
        before = self._assist_drop()
        for action in ("mistake", "complete"):
            with mock.patch.object(server, "_snapshot", return_value=snap), \
                 mock.patch.object(server.os.path, "exists",
                                   side_effect=self._fake_paths()):
                payload, code = server._human_assist_payload(action, "")
            self.assertEqual(code, 409, f"{action} 应被换向护栏拦截: {payload}")
        self.assertEqual(self._assist_drop(), before)
        self.assertTrue(server._pending_error_reason(self.task_id))

    def test_same_direction_press_keeps_pending(self):
        """同向再按不作废：armed error pending 期间再按 error 仍 200，
        pending 保持（连击/pending 语义不变）。"""
        snap = _snap()
        self._press("error", snap)
        self.assertTrue(server._pending_error_reason(self.task_id))
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._human_assist_payload("error", "")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload.get("pending_reason"))
        self.assertTrue(server._pending_error_reason(self.task_id),
                        "同向点击必须维持 armed pending，不作废")

    def test_complete_press_still_uses_verdict_path(self):
        self._press("complete", _snap())
        self.assertTrue(os.path.exists(self.verdict_path),
                        "complete 键必须照旧走 /verdict 状态机")
        with open(self.verdict_path, encoding="utf-8") as fh:
            drop = json.load(fh)
        self.assertEqual(drop.get("verdict"), "complete")
        self.assertFalse(os.path.exists(self.assist_path))

    def test_mistake_press_has_no_reason_when_none_said(self):
        # 理由不外灌占位词：没有理由理由栏就是空（事件原因由消费侧按状态回
        # 落标准文案；真人按键/接管等效触发的底稿走 drop 的 source 字段）。
        self._press("mistake", _snap())
        drop = self._assist_drop()
        self.assertEqual(drop.get("action"), "mistake")
        self.assertEqual(drop.get("note"), "")
        self.assertEqual(drop.get("source"), "button")
        self.assertFalse(drop.get("pending_reason"))

    def test_empty_reason_finalize_when_reason_not_required(self):
        # 「失败理由必须填写」关（缺省）：error 确认击直接终局、不进等待理由
        # （关 = 不弹窗、理由按空直接生效）；即便客户端仍带弹窗空提交标记
        # finalize_reason=True，也照旧直接终局，不再等理由。
        snap = _snap(active_error_reason_required=False)
        self._press("error", snap)
        self.assertFalse(server._pending_error_reason(self.task_id),
                         "理由不强制：error 确认击直接终局，不该进入等待理由")
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._human_assist_payload(
                "error", "", finalize_reason=True)
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload.get("confirmed"))
        self.assertFalse(payload.get("pending_reason"),
                         "理由不强制 + finalize 标记必须直接终局，不再等理由")
        drop = self._assist_drop()
        self.assertFalse(drop.get("pending_reason"))

    def test_empty_reason_finalize_ignored_when_reason_required(self):
        # 「理由必须填写」开：finalize 标记不生效，空理由依旧只是 pending 候选。
        snap = _snap(active_error_reason_required=True)
        self._press("error", snap)
        self.assertTrue(server._pending_error_reason(self.task_id))
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._human_assist_payload(
                "error", "", finalize_reason=True)
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload.get("pending_reason"))
        self.assertTrue(server._pending_error_reason(self.task_id))


if __name__ == "__main__":
    unittest.main()
