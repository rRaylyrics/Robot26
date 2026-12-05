"""Unit tests for the human-verdict stop semantics (判定链路的软停语义).

Run:  python3 -m unittest tests.test_human_verdict_stop -v   (from cerebellum/platform/)

Confirmed human verdicts stop the run through the stop sentinel only: the
watcher's drop poll (≤50ms) touches the sentinel, the motion loop's stop_sentinel
preemption cancels the in-flight chunk RPC and holds the arm in place.  The whole
judgment path — terminal confirmations included — must NEVER call the motion
service soft stop (that stays with the explicit hard-stop entries /stop +
/terminate, and is not a vendor emergency stop either way).
Red lines pinned here: mid-plan completes (advance, not terminal) and shadow-mode
clicks (record-only) must neither SafeStop nor lay the stop/hold sentinels.
"""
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
# JSON 落盘原语已拆到 json_store（Step 1/4 平移）：补丁目标须指新模块——
# server._write_json 只是带哨兵缓存副作用的薄壳，壳体转调 json_store.write_json，
# 补丁打在原语上才能拦住磁盘写入（重绑定补丁不随 re-export 生效）。
json_store = None


def setUpModule():
    global server, json_store
    import server as _server  # noqa: WPS433
    import data_sources.json_store as _json_store  # noqa: WPS433
    server = _server
    json_store = _json_store


def _snap(**over):
    base = {
        "active_task_id": "t-freeze-test",
        "active_watcher_type": "human",
        "active_confirm_n": 1,
        "active_enforce_stop": True,
        "active_plan": None,
    }
    base.update(over)
    return base


class HumanVerdictNoSafeStopTest(unittest.TestCase):
    """判定确认全程不额外调运动服务软停：终局确认靠 watcher 轮询 drop（≤50ms）
    落停止哨兵 → 运动环 stop_sentinel 抢占门把在飞 chunk 取消并原地保持——
    与 mistake/error 的临时悬停共享同一条软停路径（都是我们自己的哨兵+保持，
    与厂商急停无关）。_motion_safe_stop 被 mock 成记录器：任何用例里只要被
    调用一次即红色。"""

    def _verdict(self, verdict, snap, streak_existing=None):
        stop_calls = []

        def fake_stop(reason):
            stop_calls.append(reason)
            return {"ok": True}

        drop_path = f"/tmp/vla_verdict_{snap['active_task_id']}"
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_motion_safe_stop", side_effect=fake_stop), \
             mock.patch.object(json_store, "write_json", lambda *a, **k: None), \
             mock.patch.object(server.os.path, "exists",
                               lambda p: p == drop_path and streak_existing is not None), \
             mock.patch("builtins.open", mock.mock_open(read_data=streak_existing or "")):
            payload, code = server._verdict_payload(verdict, "")
        self.assertEqual(code, 200, payload)
        return payload, stop_calls

    def test_confirmed_error_never_safestops(self):
        payload, calls = self._verdict("error", _snap())
        self.assertEqual(calls, [], "确认失败也不准调 SafeStop（哨兵软停即可）")
        self.assertNotIn("safe_stop", payload)

    def test_confirmed_complete_without_plan_never_safestops(self):
        payload, calls = self._verdict("complete", _snap())
        self.assertEqual(calls, [], "单指令 run 的确认成功也不准调 SafeStop")
        self.assertNotIn("safe_stop", payload)

    def test_mid_plan_complete_advances_without_freeze(self):
        payload, calls = self._verdict(
            "complete", _snap(active_plan={"active": 1, "total": 3}))
        self.assertEqual(calls, [], "中间步 complete = 推进子步，绝不停机械臂")
        self.assertNotIn("safe_stop", payload)

    def test_last_step_complete_never_safestops(self):
        payload, calls = self._verdict(
            "complete", _snap(active_plan={"active": 3, "total": 3}))
        self.assertEqual(calls, [], "末步 complete = 终局，也只走哨兵软停")

    def test_shadow_mode_never_freezes(self):
        payload, calls = self._verdict(
            "error", _snap(active_enforce_stop=False))
        self.assertEqual(calls, [], "影子模式只记录判定，绝不停机械臂")
        self.assertNotIn("safe_stop", payload)

    def test_unconfirmed_click_never_freezes(self):
        payload, calls = self._verdict("error", _snap(active_confirm_n=2))
        self.assertEqual(calls, [], "连击未满（x/N）不是确认，绝不停机械臂")
        self.assertFalse(payload.get("confirmed"))


class HumanVerdictDoublePressTest(unittest.TestCase):
    """双击即判（2026-10 用户定稿）：confirm=true（页面/手柄 500ms 内同向第二击）
    一击直接达成 active_confirm_n——不再攒连击窗口；模型/规则/人工三判定方式
    按 watcher_type 解耦，本手势只属于人工侧；watcher 门/状态圈选/陈旧护栏
    在强制路径上照旧生效。"""

    def _forced_verdict(self, verdict, snap, **kwargs):
        drop_path = f"/tmp/vla_verdict_{snap['active_task_id']}"
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(json_store, "write_json", lambda *a, **k: None), \
             mock.patch.object(server.os.path, "exists", lambda p: False), \
             mock.patch("builtins.open", mock.mock_open(read_data="")):
            payload, code = server._verdict_payload(verdict, "", force=True, **kwargs)
        self.assertEqual(code, 200, payload)
        return payload

    def test_force_reaches_need_in_one_hit(self):
        payload = self._forced_verdict("complete", _snap(active_confirm_n=3))
        self.assertTrue(payload.get("confirmed"))
        self.assertEqual(payload.get("streak"), 3)
        self.assertEqual(payload.get("need"), 3)

    def test_force_error_also_confirms(self):
        payload = self._forced_verdict("error", _snap(active_confirm_n=2))
        self.assertTrue(payload.get("confirmed"))
        self.assertEqual(payload.get("streak"), 2)

    def test_force_still_obeys_watcher_gate(self):
        # 强制手势不得越过「本 run 不是人工判定」门禁。
        with mock.patch.object(server, "_snapshot",
                               return_value=_snap(active_watcher_type="vlm")):
            payload, code = server._verdict_payload("complete", "", force=True)
        self.assertEqual(code, 409)
        self.assertFalse(payload.get("ok"))


class HumanVerdictHoldTest(unittest.TestCase):
    """人工判 error 的临时悬停（与纠偏「先停再输入」同语义，和 mistake 同款门槛）：
    - 「确认那次」error 记账 → 落 hold 哨兵（机械臂取消在飞 chunk、原地保持），
      失败原因输入期间它已停住；连击未满的候选只是计数，绝不停机；
    - 无武装 pending 的换向 complete → 删残留哨兵、恢复运动（兜底清理；
      armed pending 期间的换向点击已被 409 护栏拦截，到不了这条分支）；
    - /hold 端点允许控制台把悬停时机提前到「确认前」（原因框弹出之前）；
    - 影子模式（停机权关）是红线：哨兵不落、/hold 409。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hold_dir = self.tmp.name
        # 把哨兵根目录引到临时目录，避免碰真实 /tmp/vla_*（影响线上/其他测试）。
        self._root = mock.patch.object(server, "_SENTINEL_TMP", self.tmp.name)
        self._root.start()
        self.addCleanup(self._root.stop)
        self.task_id = "t-hold-test"
        self.hold_path = os.path.join(self.tmp.name, f"vla_hold_{self.task_id}")
        self.drop_path = os.path.join(self.tmp.name, f"vla_verdict_{self.task_id}")

    def _hsnap(self, **over):
        # 共享的 _snap() 默认 task_id=t-freeze-test——本类用例的哨兵断言锚在
        # 本类自己的 task_id 上，否则写、读对不上。
        over.setdefault("active_task_id", self.task_id)
        return _snap(**over)

    def _fake_paths(self):
        """os.path.exists 只对临时目录里的文件诚实答复，其余一律不存在——
        server 内部对 /tmp / run_dir 的探询都不会泄漏到本机真实状态。"""
        real_exists = os.path.exists
        hold_dir = self.hold_dir

        def fake_exists(path):
            if isinstance(path, str) and path.startswith(hold_dir):
                return real_exists(path)
            return False

        return fake_exists

    def _verdict(self, verdict, snap):
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_motion_safe_stop", return_value={"ok": True}), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            payload, code = server._verdict_payload(verdict, "")
        self.assertEqual(code, 200, payload)
        return payload

    def _hold(self, action, snap):
        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server.os.path, "exists",
                               side_effect=self._fake_paths()):
            return server._hold_payload(action)

    def test_unconfirmed_error_click_never_lays_hold(self):
        payload = self._verdict("error", self._hsnap(active_confirm_n=3))
        self.assertFalse(payload.get("confirmed"))
        self.assertNotIn("held", payload, "连击未满只是候选，绝不停机械臂")
        self.assertFalse(os.path.exists(self.hold_path),
                         "候选 error 不落悬停哨兵（与 mistake 同语义）")

    def test_confirmed_error_click_lays_hold_sentinel(self):
        payload = self._verdict("error", self._hsnap())
        self.assertTrue(payload.get("held"), "确认那次 error 记账必须落悬停哨兵")
        self.assertTrue(os.path.exists(self.hold_path))
        self.assertIn("临时悬停", payload.get("note") or "")

    def test_complete_click_clears_hold_sentinel(self):
        with open(self.hold_path, "w", encoding="utf-8") as fh:
            fh.write("h")
        self._verdict("complete", self._hsnap(active_plan={"active": 1, "total": 3}))
        self.assertFalse(os.path.exists(self.hold_path),
                         "无武装 pending 的换向 complete = 兜底删残留哨兵恢复运动")

    def test_shadow_mode_never_lays_hold(self):
        payload = self._verdict("error", self._hsnap(active_enforce_stop=False))
        self.assertNotIn("held", payload)
        self.assertFalse(os.path.exists(self.hold_path),
                         "影子模式只记录判定，绝不停机械臂（连临时悬停也不许）")

    def test_hold_endpoint_hold_and_resume(self):
        payload, code = self._hold("hold", self._hsnap())
        self.assertEqual((code, payload.get("held")), (200, True), payload)
        self.assertTrue(os.path.exists(self.hold_path))
        payload, code = self._hold("resume", self._hsnap())
        self.assertEqual((code, payload.get("held")), (200, False), payload)
        self.assertFalse(os.path.exists(self.hold_path))

    def test_hold_endpoint_guards(self):
        payload, code = self._hold("hold", self._hsnap(active_task_id=None))
        self.assertEqual(code, 409, payload)
        payload, code = self._hold("hold", self._hsnap(active_watcher_type="vlm"))
        self.assertEqual(code, 409, payload)
        payload, code = self._hold("hold", self._hsnap(active_enforce_stop=False))
        self.assertEqual(code, 409, f"影子模式下 /hold 必须拒绝: {payload}")
        payload, code = self._hold("bogus", self._hsnap())
        self.assertEqual(code, 400, payload)


class HumanVerdictFastAdvanceTest(unittest.TestCase):
    """快速切步（双击切步路径）：中间步 complete 确认后 /verdict 当场同步推进
    plan，不再等 watcher 50ms 轮询。

    - 推进即回包：响应带 advanced_step/advanced_to/instruction，drop 带
      advance 台账（watcher 据此补事件，不二次 advance）——本体感的「先切
      页面、后做调用」由这个同步推进 + 前端乐观解锁组成；
    - 连击防复计：调用方随 step 报自己页面看到的子步——与服务端当前步不
      一致的晚到点击 = 409 stale_step，幂等丢弃、不重复记账；
    - 末步 / 纠偏 overlay / 影子模式不推进（语义照旧归 watcher）。"""

    def setUp(self):
        import plan as P  # noqa: PLC0415,SC200
        self.P = P
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._root = mock.patch.object(server, "_SENTINEL_TMP", self.tmp.name)
        self._root.start()
        self.addCleanup(self._root.stop)
        self.task_id = "t-fast-test"
        self.drop_path = os.path.join(self.tmp.name, f"vla_verdict_{self.task_id}")
        self.plan_path = os.path.join(self.tmp.name, "plan.json")
        self._active_saved = dict(server._active)
        self.addCleanup(self._restore_active)
        server._active.clear()
        server._active.update({"task_id": self.task_id,
                               "instruction": "总目标",
                               "plan_file": self.plan_path})

    def _restore_active(self):
        server._active.clear()
        server._active.update(self._active_saved)

    def _make_plan(self, steps=("抓香蕉", "放进碗", "摊开手")):
        self.P.create(self.plan_path, task="总目标",
                      instructions=list(steps), has_motion=True)

    def _verdict(self, verdict, step=None, **snap_over):
        over = {"active_task_id": self.task_id}
        over.update(snap_over)
        snap = _snap(**over)
        real_exists = os.path.exists

        def fake_exists(path):
            if isinstance(path, str) and path.startswith(self.tmp.name):
                return real_exists(path)
            return False

        with mock.patch.object(server, "_snapshot", return_value=snap), \
             mock.patch.object(server, "_motion_safe_stop",
                               return_value={"ok": True}) as stop_mock, \
             mock.patch.object(server.os.path, "exists", side_effect=fake_exists):
            payload, code = server._verdict_payload(verdict, "", step=step)
        return payload, code, stop_mock

    def _drop(self):
        import json  # noqa: PLC0415,SC200
        with open(self.drop_path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_mid_step_complete_advances_plan_synchronously(self):
        self._make_plan()
        payload, code, stop_mock = self._verdict(
            "complete", step=1, active_plan={"active": 1, "total": 3})
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["confirmed"])
        self.assertEqual(payload["advanced_step"], 1)
        self.assertEqual(payload["advanced_to"], 2)
        self.assertEqual(payload["instruction"], "放进碗")
        # plan 文件当场被改写——快照/运动环随后读到即是第 2 步。
        plan = self.P.load(self.plan_path)
        self.assertEqual(plan["active"], 2)
        self.assertEqual(plan["steps"][0]["status"], "complete")
        self.assertEqual(plan["steps"][1]["status"], "active")
        # 推进台账写进 drop（watcher 据此补事件，不再二次 advance）。
        adv = self._drop().get("advance")
        self.assertEqual((adv["completed_id"], adv["next_id"]), (1, 2))
        self.assertEqual(adv["next_instruction"], "放进碗")
        self.assertFalse(stop_mock.called, "中间步推进绝不停机械臂")

    def test_rapid_second_click_lands_on_new_step(self):
        # 双击连击：第一击推高到 2 后，第二击带 step=2 立即再推到 3（终局步
        # 的确认不再推进，语义归 watcher 终局）。
        self._make_plan()
        payload, code, _ = self._verdict(
            "complete", step=1, active_plan={"active": 1, "total": 3})
        self.assertEqual((code, payload["advanced_to"]), (200, 2), payload)
        payload, code, _ = self._verdict(
            "complete", step=2, active_plan={"active": 2, "total": 3})
        self.assertEqual((code, payload["advanced_to"]), (200, 3), payload)
        plan = self.P.load(self.plan_path)
        self.assertEqual(plan["active"], 3)

    def test_stale_click_is_idempotent_noop(self):
        # 前一击已同步推进，晚到的重复击（还认得旧步）= 409 stale，不重复记账。
        self._make_plan()
        payload, code, _ = self._verdict(
            "complete", step=1, active_plan={"active": 1, "total": 3})
        self.assertEqual(code, 200, payload)
        payload, code, _ = self._verdict(
            "complete", step=1, active_plan={"active": 2, "total": 3})
        self.assertEqual(code, 409, payload)
        self.assertTrue(payload["stale_step"])
        self.assertEqual(payload["active_step"], 2)
        plan = self.P.load(self.plan_path)
        self.assertEqual(plan["active"], 2, "stale 点击不得再推进一步")

    def test_last_step_complete_does_not_advance(self):
        self._make_plan(steps=("摊开手",))
        payload, code, _ = self._verdict(
            "complete", step=1, active_plan={"active": 1, "total": 1})
        self.assertEqual(code, 200, payload)
        self.assertNotIn("advanced_to", payload)
        plan = self.P.load(self.plan_path)
        self.assertEqual(plan["active"], 1)
        self.assertIsNone(self._drop().get("advance"))

    def test_correction_overlay_complete_does_not_advance(self):
        self._make_plan()
        plan = self.P.load(self.plan_path)
        plan["correction"] = {"instruction": "重新抓", "pending": False}
        self.P.rewrite(self.plan_path, plan)
        payload, code, _ = self._verdict(
            "complete", step=None,
            active_plan={"active": 1, "total": 3,
                         "correction": {"instruction": "重新抓", "pending": False}})
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload.get("correction_resolved"))
        self.assertNotIn("advanced_to", payload)
        plan = self.P.load(self.plan_path)
        self.assertEqual(plan["active"], 1, "纠偏收官不得推进父步骤")

    def test_shadow_mode_does_not_advance(self):
        self._make_plan()
        payload, code, _ = self._verdict(
            "complete", step=1, active_plan={"active": 1, "total": 3},
            active_enforce_stop=False)
        self.assertEqual(code, 200, payload)
        self.assertNotIn("advanced_to", payload)
        plan = self.P.load(self.plan_path)
        self.assertEqual(plan["active"], 1, "影子模式只记录判定")


if __name__ == "__main__":
    unittest.main()
